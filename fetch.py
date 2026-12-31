#!/usr/bin/env python3
"""SuMeTra Index price fetcher — runs on GitHub Actions cron.

Fetches the lowest CSFloat listing for each index constituent plus CSFloat
daily sales history, and writes prices.json / history.json for sumetra.org.

Required env: CSFLOAT_API_KEY (repo secret — never committed).
"""
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# NOTE: env var name is CSFLOAT_API_KEY.
API_KEY = os.environ.get("CSFLOAT_API_KEY", "")

ITEMS = [
    "Elite Trapper Solman | Guerrilla Warfare",
    "\u2605 Hand Wraps | Giraffe (Field-Tested)",
    "StatTrak\u2122 AK-47 | Slate (Factory New)",
    "StatTrak\u2122 Galil AR | Eco (Field-Tested)",
    "Markus Delrow | FBI HRT",
    "Souvenir Charm | Austin 2025 Highlight | Strikes Back",
    "Souvenir Charm | Austin 2025 Highlight | Don't Bring A Knife To A Gunfight",
    "M4A1-S | Black Lotus (Factory New)",
]

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}


def http_get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def csfloat_lowest(name):
    """Lowest CSFloat listing in USD, or None."""
    q = urllib.parse.quote(name)
    url = (
        "https://csfloat.com/api/v1/listings?limit=1&sort_by=lowest_price"
        f"&sort_dir=asc&market_hash_name={q}"
    )
    try:
        status, body = http_get(url, {"Authorization": API_KEY})
        if status == 429:
            print(f"  csfloat 429 (throttled) for {name}", file=sys.stderr)
            return None
        if status != 200:
            print(f"  csfloat HTTP {status} for {name}", file=sys.stderr)
            return None
        data = json.loads(body).get("data") or []
        if not data or not isinstance(data[0].get("price"), int):
            return None
        return round(data[0]["price"] / 100, 2)
    except Exception as e:  # noqa: BLE001 - keep the cron green
        print(f"  csfloat error for {name}: {e}", file=sys.stderr)
        return None


def parse_sales_history(rows):
    """Return valid (UTC day, USD sale average, sale count or None) triples."""
    if not isinstance(rows, list):
        raise ValueError("graph response is not a list")
    points = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            raw_price = row["avg_price"]
            if isinstance(raw_price, bool):
                continue
            usd = round(float(raw_price) / 100, 2)
            if not math.isfinite(usd) or usd <= 0:
                continue
            dt = datetime.fromisoformat(row["day"].replace("Z", "+00:00"))
            if dt.tzinfo is None:
                continue
            day = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
            count = row.get("count")
            # A reported zero/negative count cannot establish a sale average.
            # Missing/unknown counts remain null, never invented as zero.
            if isinstance(count, float) and math.isfinite(count) and count.is_integer():
                count = int(count)
            if isinstance(count, int) and not isinstance(count, bool):
                if count <= 0:
                    continue
            else:
                count = None
        except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
            continue
        observation = (usd, count)
        if day in points and points[day] != observation:
            # The API is a daily series. Identical duplicates are benign;
            # conflicting duplicates have no safe order of precedence.
            raise ValueError(f"conflicting graph observations for {day}")
        points[day] = observation
    if rows and not points:
        raise ValueError("graph returned rows but no valid sales observations")
    return [(day, usd, count) for day, (usd, count) in sorted(points.items())]


def csfloat_history(name):
    """CSFloat daily average sale prices and counts; None on fetch/parse failure.

    The public graph endpoint returns count, day, and avg_price (cents).
    An empty list is a successful response with no sale observations.
    """
    q = urllib.parse.quote(name, safe="")
    url = f"https://csfloat.com/api/v1/history/{q}/graph"
    try:
        status, body = http_get(url, timeout=45)
        if status != 200:
            print(f"  csfloat graph HTTP {status} for {name}", file=sys.stderr)
            return None
        return parse_sales_history(json.loads(body))
    except Exception as e:  # noqa: BLE001 - keep the cron green
        print(f"  csfloat graph error for {name}: {e}", file=sys.stderr)
        return None


def merge_history(old, fresh_by_item, now):
    """Keep legacy [day, USD] points readable and attach provenance separately.

    Only graph observations receive sales provenance; old points with unknown
    provenance are retained, not relabelled or deleted. No listing snapshots are
    inserted into the history on failures. Listing data remains in prices.json.
    """
    if not isinstance(old, dict) or not isinstance(old.get("items", {}), dict):
        raise ValueError("existing history items are malformed; refusing to rewrite")
    old_items = old.get("items", {})
    old_meta = old.get("point_meta", {})
    # Invalid optional metadata cannot be trusted. Keep all existing prices.
    if not isinstance(old_meta, dict):
        old_meta = {}
    merged, metadata, coverage, alerts = {}, {}, {}, {}
    for name in ITEMS:
        series = {iso: usd for iso, usd in (old_items.get(name) or [])}
        item_meta = old_meta.get(name)
        if not isinstance(item_meta, dict):
            item_meta = {}
        meta = {iso: value for iso, value in item_meta.items()
                if iso in series and isinstance(value, dict)
                and value.get("source") == "csfloat_sale_average"}
        fresh = fresh_by_item.get(name)
        if fresh is not None:
            for iso, usd, count in fresh:
                prior = meta.get(iso, {})
                prior_count = prior.get("sale_count")
                usable_prior_count = (isinstance(prior_count, int)
                                      and not isinstance(prior_count, bool)
                                      and prior_count > 0)
                if count is None and series.get(iso) == usd and usable_prior_count:
                    # Preserve the last known count for the same quoted average,
                    # but identify it as carried forward, not a new report.
                    count = prior_count
                    count_status = "previous_observation"
                    count_as_of = prior.get("sale_count_as_of")
                elif count is not None:
                    count_status = "reported"
                    count_as_of = now
                else:
                    # A changed price cannot inherit another observation's count.
                    count_status = "not_reported"
                    count_as_of = None
                series[iso] = usd
                meta[iso] = {"source": "csfloat_sale_average", "sale_count": count,
                             "sale_count_status": count_status,
                             "sale_count_as_of": count_as_of}
        merged[name] = sorted(series.items())
        metadata[name] = dict(sorted(meta.items()))
        verified_days = sorted(meta)
        coverage[name] = {
            "fetch_status": "error" if fresh is None else "ok" if fresh else "empty",
            "last_attempt": now,
            "latest_verified_sale_day": verified_days[-1] if verified_days else None,
            "legacy_unknown_points": len(series) - len(verified_days),
        }
        # Explain large changes, do not smooth, replace, or discard them.
        # Compare preceding verified sale days no more than seven days apart;
        # cap the report at the latest 30 days, not the underlying history.
        item_alerts = []
        cutoff = datetime.fromisoformat(now.replace("Z", "+00:00")) - timedelta(days=30)
        for prev, day in zip(verified_days, verified_days[1:]):
            dt = datetime.fromisoformat(day.replace("Z", "+00:00"))
            prior = datetime.fromisoformat(prev.replace("Z", "+00:00"))
            if dt < cutoff or (dt - prior).days > 7:
                continue
            previous, current = series[prev], series[day]
            if previous <= 0 or current <= 0:
                continue
            ratio = current / previous
            if ratio >= 2 or ratio <= 0.5:
                item_alerts.append({
                    "day": day, "previous_day": prev,
                    "ratio": round(ratio, 4),
                    "sale_count": meta[day].get("sale_count"),
                    "previous_sale_count": meta[prev].get("sale_count"),
                    "sale_count_status": meta[day].get("sale_count_status", "unknown"),
                    "previous_sale_count_status": meta[prev].get("sale_count_status", "unknown"),
                    "reason": "large_change_between_verified_sale_days",
                })
        alerts[name] = item_alerts
    return {"schema_version": 2, "updated": now, "items": merged,
            "point_meta": metadata, "coverage": coverage,
            "large_change_flags": alerts}


def load_json(path):
    # A missing file is a clean launch. A present but unreadable or invalid
    # file must stop the job rather than silently discard historical data.
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def main():
    if not API_KEY:
        print("CSFLOAT_API_KEY env var is empty — aborting.", file=sys.stderr)
        sys.exit(1)

    old = load_json("history.json")
    if not isinstance(old, dict) or not isinstance(old.get("items", {}), dict):
        raise ValueError("existing history items are malformed; refusing to rewrite")
    now = datetime.now(timezone.utc).isoformat()
    prices = {}
    for name in ITEMS:
        usd = csfloat_lowest(name)
        print(f"{'OK ' if usd else 'MISS'} csfloat {usd} | {name}")
        prices[name] = {
            "usd": usd,
            "source": "csfloat" if usd is not None else None,
            "asOf": now if usd is not None else None,
        }
        time.sleep(1.2)

    with open("prices.json", "w", encoding="utf-8") as f:
        json.dump(
            {"updated": now, "source": "csfloat", "prices": prices},
            f,
            ensure_ascii=False,
        )

    # Fetch histories separately from listings. Preserve old history on failure;
    # an empty graph is not a reason to insert an asking price as a sale.
    fresh_by_item = {}
    for name in ITEMS:
        fresh = csfloat_history(name)
        print(f"{'ERROR' if fresh is None else 'OK' if fresh else 'EMPTY'} csfloat history | {name}")
        fresh_by_item[name] = fresh
        time.sleep(2)

    # Validate and serialize before opening the output; install atomically.
    updated_history = json.dumps(merge_history(old, fresh_by_item, now), ensure_ascii=False)
    with open("history.json.tmp", "w", encoding="utf-8") as f:
        f.write(updated_history)
    os.replace("history.json.tmp", "history.json")

    print("wrote prices.json + history.json")


if __name__ == "__main__":
    main()
