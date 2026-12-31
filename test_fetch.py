import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fetch

NOW = "2026-12-31T12:34:03+00:00"
SLATE = next(item for item in fetch.ITEMS if "Slate" in item)
DAY_28 = "2026-12-28T00:00:00Z"
DAY_29 = "2026-12-29T00:00:00Z"
DAY_30 = "2026-12-30T00:00:00Z"
DAY_31 = "2026-12-31T00:00:00Z"


class HistoryTests(unittest.TestCase):
    def test_parse_sales_count_and_normalize_utc_day(self):
        rows = [
            {"day": "2026-12-30T01:00:00+01:00", "avg_price": 21802, "count": 1},
            {"day": DAY_29, "avg_price": 3811, "count": 14},
            {"day": DAY_31, "avg_price": 8422},
        ]
        self.assertEqual(fetch.parse_sales_history(rows), [
            (DAY_29, 38.11, 14), (DAY_30, 218.02, 1), (DAY_31, 84.22, None)])

    def test_malformed_rows_rejected_and_empty_distinct(self):
        rows = [
            {"day": DAY_29, "avg_price": "NaN", "count": 3},
            {"day": DAY_29, "avg_price": 200, "count": 0},
            {"day": "not-a-date", "avg_price": 200, "count": 3},
            {"day": DAY_29, "avg_price": -1, "count": 3},
            {"day": DAY_29, "avg_price": True, "count": 3},
        ]
        with self.assertRaises(ValueError):
            fetch.parse_sales_history(rows)
        self.assertEqual(fetch.parse_sales_history([]), [])
        with self.assertRaises(ValueError):
            fetch.parse_sales_history({"error": "unexpected"})
        self.assertEqual(fetch.parse_sales_history(rows + [
            {"day": DAY_30, "avg_price": 1234, "count": 2}]), [(DAY_30, 12.34, 2)])

    def test_failure_preserves_legacy_without_creating_today_sale(self):
        old = {"items": {SLATE: [[DAY_29, 38.11]]}}
        result = fetch.merge_history(old, {SLATE: None}, NOW)
        self.assertEqual(result["items"][SLATE], [(DAY_29, 38.11)])
        self.assertEqual(result["point_meta"][SLATE], {})
        self.assertEqual(result["coverage"][SLATE]["fetch_status"], "error")
        self.assertEqual(result["coverage"][SLATE]["legacy_unknown_points"], 1)
        self.assertEqual(result["coverage"][SLATE]["latest_verified_sale_day"], None)

    def test_empty_graph_is_not_listing_fallback(self):
        old = {"items": {SLATE: [[DAY_29, 38.11]]}}
        result = fetch.merge_history(old, {SLATE: []}, NOW)
        self.assertEqual(result["items"][SLATE], [(DAY_29, 38.11)])
        self.assertEqual(result["coverage"][SLATE]["fetch_status"], "empty")

    def test_fresh_sale_overwrites_legacy_and_preserves_outlier(self):
        old = {"items": {SLATE: [[DAY_28, 29], [DAY_29, 39], [DAY_30, 22.98]]}}
        result = fetch.merge_history(old, {SLATE: [
            (DAY_29, 38.11, 14), (DAY_30, 218.02, 1), (DAY_31, 84.22, 2)]}, NOW)
        self.assertEqual(dict(result["items"][SLATE])[DAY_30], 218.02)
        self.assertEqual(result["point_meta"][SLATE][DAY_30],
                         {"source": "csfloat_sale_average", "sale_count": 1,
                          "sale_count_status": "reported", "sale_count_as_of": NOW})
        self.assertNotIn(DAY_28, result["point_meta"][SLATE])
        self.assertEqual(result["coverage"][SLATE]["legacy_unknown_points"], 1)
        self.assertEqual(result["coverage"][SLATE]["latest_verified_sale_day"], DAY_31)
        flags = result["large_change_flags"][SLATE]
        self.assertEqual(len(flags), 2)
        self.assertEqual(flags[0]["day"], DAY_30)
        self.assertAlmostEqual(flags[0]["ratio"], 218.02 / 38.11, places=3)
        self.assertEqual(flags[0]["sale_count"], 1)
        self.assertEqual(flags[1]["day"], DAY_31)

    def test_verified_metadata_survives_later_failure(self):
        old = fetch.merge_history({}, {SLATE: [(DAY_30, 218.02, 1)]}, NOW)
        old = json.loads(json.dumps(old))
        new = fetch.merge_history(old, {SLATE: None}, NOW)
        self.assertEqual(new["items"][SLATE], [(DAY_30, 218.02)])
        self.assertEqual(new["point_meta"][SLATE][DAY_30]["sale_count"], 1)
        self.assertEqual(new["coverage"][SLATE]["latest_verified_sale_day"], DAY_30)

    def test_no_alert_for_unknown_legacy_or_old_gaps(self):
        old = {"items": {SLATE: [[DAY_29, 5]]}}
        result = fetch.merge_history(old, {SLATE: [(DAY_30, 218.02, 1)]}, NOW)
        self.assertEqual(result["large_change_flags"][SLATE], [])
        result = fetch.merge_history({}, {SLATE: [
            ("2026-12-01T00:00:00Z", 10, 3), (DAY_30, 218.02, 1)]}, NOW)
        self.assertEqual(result["large_change_flags"][SLATE], [])

    def test_float_integral_count_and_duplicate_days(self):
        row = {"day": DAY_30, "avg_price": 21802, "count": 14.0}
        self.assertEqual(fetch.parse_sales_history([row, dict(row)]), [(DAY_30, 218.02, 14)])
        with self.assertRaisesRegex(ValueError, "conflicting graph"):
            fetch.parse_sales_history([row, dict(row, avg_price=22000)])
        with self.assertRaisesRegex(ValueError, "conflicting graph"):
            fetch.parse_sales_history([row, dict(row, count=15)])

    def test_omitted_count_same_price_preserves_previous_count_and_timestamp(self):
        old = fetch.merge_history({}, {SLATE: [(DAY_30, 218.02, 1)]}, NOW)
        later = "2026-12-31T13:34:03+00:00"
        new = fetch.merge_history(old, {SLATE: [(DAY_30, 218.02, None)]}, later)
        m = new["point_meta"][SLATE][DAY_30]
        self.assertEqual(m["sale_count"], 1)
        self.assertEqual(m["sale_count_status"], "previous_observation")
        self.assertEqual(m["sale_count_as_of"], NOW)
        # A subsequent real count replaces the prior observation.
        refreshed = fetch.merge_history(new, {SLATE: [(DAY_30, 218.02, 2)]}, later)
        self.assertEqual(refreshed["point_meta"][SLATE][DAY_30]["sale_count"], 2)
        self.assertEqual(refreshed["point_meta"][SLATE][DAY_30]["sale_count_as_of"], later)

    def test_omitted_count_changed_average_does_not_transfer_count(self):
        old = fetch.merge_history({}, {SLATE: [(DAY_30, 218.02, 1)]}, NOW)
        new = fetch.merge_history(old, {SLATE: [(DAY_30, 220.17, None)]}, NOW)
        self.assertEqual(dict(new["items"][SLATE])[DAY_30], 220.17)
        self.assertIsNone(new["point_meta"][SLATE][DAY_30]["sale_count"])
        self.assertEqual(new["point_meta"][SLATE][DAY_30]["sale_count_status"], "not_reported")

    def test_malformed_metadata_preserves_points_without_crash(self):
        for malformed in (None, [], 1, "broken", {SLATE: []}, {SLATE: 42}, {SLATE: {DAY_29: "bad"}}):
            with self.subTest(malformed=malformed):
                old = {"items": {SLATE: [[DAY_29, 38.11]]}, "point_meta": malformed}
                new = fetch.merge_history(old, {SLATE: None}, NOW)
                self.assertEqual(new["items"][SLATE], [(DAY_29, 38.11)])
                self.assertEqual(new["point_meta"][SLATE], {})
        with self.assertRaises(ValueError):
            fetch.merge_history({"items": []}, {}, NOW)

    def test_unreadable_legacy_json_is_not_treated_as_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "history.json"
            self.assertEqual(fetch.load_json(target), {})
            target.write_text("{invalid json")
            with self.assertRaises(ValueError):
                fetch.load_json(target)
            self.assertEqual(target.read_text(), "{invalid json")
            target.write_text("null")
            with self.assertRaises(ValueError):
                fetch.merge_history(fetch.load_json(target), {}, NOW)

    def test_main_refuses_malformed_history_before_network_or_overwrite(self):
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                target = Path("history.json")
                target.write_text('{"items":[]}')
                with patch.object(fetch, "API_KEY", "fixture-only"),                      patch.object(fetch, "csfloat_lowest") as mock_listing:
                    with self.assertRaises(ValueError):
                        fetch.main()
                    mock_listing.assert_not_called()
                self.assertEqual(target.read_text(), '{"items":[]}')
                self.assertFalse(Path("prices.json").exists())
            finally:
                os.chdir(original_cwd)

    def test_cron_main_no_live_network_preserves_listing_separation(self):
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                Path("history.json").write_text(json.dumps({"items": {SLATE: [[DAY_29, 38.11]]}}))
                with patch.object(fetch, "API_KEY", "fixture-only"), \
                     patch.object(fetch, "csfloat_lowest", return_value=22.98), \
                     patch.object(fetch, "csfloat_history", return_value=None), \
                     patch.object(fetch.time, "sleep"):
                    fetch.main()
                listing = json.loads(Path("prices.json").read_text())
                history = json.loads(Path("history.json").read_text())
                self.assertEqual(listing["prices"][SLATE]["usd"], 22.98)
                self.assertEqual(history["items"][SLATE], [[DAY_29, 38.11]])
                self.assertEqual(len(history["items"]), len(fetch.ITEMS))
                self.assertEqual(history["schema_version"], 2)
            finally:
                os.chdir(original_cwd)


if __name__ == '__main__':
    unittest.main()
