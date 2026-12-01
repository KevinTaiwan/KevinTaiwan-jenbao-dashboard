"""Offline compatibility checks for the permanent and incremental OHLC collectors."""
import copy
import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import refresh_index_ohlc as archive
import refresh_taiex_close_gap as gap

TZ = ZoneInfo("Asia/Taipei")
DAY = dt.date(2026, 12, 1)
PRIOR = DAY - dt.timedelta(days=1)
ROW = {"date": DAY.isoformat(), "open": 1010, "high": 1030,
       "low": 1005, "close": 1020, "source": "TWSE"}

class CutoffCompatibilityTests(unittest.TestCase):
    def test_taiwan_cutoff_boundary(self):
        for hour, minute, expected in [(0, 0, PRIOR), (16, 59, PRIOR), (17, 0, DAY), (23, 59, DAY)]:
            now = dt.datetime.combine(DAY, dt.time(hour, minute), tzinfo=TZ)
            self.assertEqual(archive.official_taiwan_cutoff(now), expected)

    def test_source_specific_cutoff(self):
        with patch.object(archive, "CUTOFF", PRIOR), patch.object(archive, "TAIEX_CUTOFF", DAY), patch.object(archive, "ARCHIVE", {"taiex": {}, "sp500": {}}):
            vals = (1010, 1030, 1005, 1020)
            self.assertTrue(archive.save_record("taiex", DAY.isoformat(), *vals, "TWSE"))
            self.assertFalse(archive.save_record("taiex", DAY.isoformat(), *vals, "YAHOO_TWII"))
            self.assertFalse(archive.save_record("sp500", DAY.isoformat(), *vals, "YAHOO_GSPC"))
            self.assertFalse(archive.save_record("sp500", DAY.isoformat(), *vals, "CBOE_SPX"))
            self.assertFalse(archive.save_record("taiex", (DAY+dt.timedelta(days=1)).isoformat(), *vals, "TWSE"))

    def test_incremental_then_permanent_readback(self):
        old = {**ROW, "date": PRIOR.isoformat(), "close": 1010}
        obj = {"schemaVersion": 1, "audience": "public-index-ohlc",
               "cutoff": PRIOR.isoformat(), "series": {
                   "taiex": {"rows": [old], "last": old["date"], "count": 1},
                   "sp500": {"rows": [], "count": 0}}}
        h = {"rows": [{"date": old["date"], "taiex": old["close"]},
                      {"date": ROW["date"], "taiex": ROW["close"]}]}
        with tempfile.TemporaryDirectory() as t:
            root = pathlib.Path(t)
            dest = root / "index-ohlc-history.json"
            dest.write_text(json.dumps(obj), encoding="utf-8")
            (root / "market-history.json").write_text(json.dumps(h), encoding="utf-8")
            receipt = gap.apply(root, dt.datetime.combine(DAY, dt.time(20), tzinfo=TZ),
                                lambda _: {ROW["date"]: copy.deepcopy(ROW)})
            self.assertEqual(receipt["status"], "APPENDED")
            raw = dest.read_bytes()
            with patch.object(archive, "DEST", dest), patch.object(archive, "CUTOFF", PRIOR), patch.object(archive, "TAIEX_CUTOFF", DAY), patch.object(archive, "ARCHIVE", {"taiex": {}, "sp500": {}}):
                archive.load_previous()
                self.assertEqual(archive.ARCHIVE["taiex"], {old["date"]: old, ROW["date"]: ROW})
            self.assertEqual(dest.read_bytes(), raw)
            with patch.object(archive, "DEST", dest), patch.object(archive, "CUTOFF", PRIOR), patch.object(archive, "TAIEX_CUTOFF", PRIOR), patch.object(archive, "ARCHIVE", {"taiex": {}, "sp500": {}}):
                with self.assertRaises(ValueError):
                    archive.load_previous()
            self.assertEqual(dest.read_bytes(), raw)

    def test_reject_bad_existing_row_without_writing(self):
        obj = {"schemaVersion": 1, "audience": "public-index-ohlc",
               "series": {"taiex": {"rows": [{**ROW, "high": 900}]}, "sp500": {"rows": []}}}
        with tempfile.TemporaryDirectory() as t:
            dest = pathlib.Path(t) / "index-ohlc-history.json"
            dest.write_text(json.dumps(obj), encoding="utf-8")
            before = dest.read_bytes()
            with patch.object(archive, "DEST", dest), patch.object(archive, "CUTOFF", PRIOR), patch.object(archive, "TAIEX_CUTOFF", DAY), patch.object(archive, "ARCHIVE", {"taiex": {}, "sp500": {}}):
                with self.assertRaises(ValueError):
                    archive.load_previous()
            self.assertEqual(dest.read_bytes(), before)

if __name__ == "__main__":
    unittest.main()
