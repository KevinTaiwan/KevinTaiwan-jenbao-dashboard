"""Offline regressions for cash-session completeness and targeted fallback."""
import datetime as dt
import pathlib
import sys
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import refresh_index_ohlc as a

END=dt.date(2026,12,7)
NY=ZoneInfo("America/New_York")
class SessionTests(unittest.TestCase):
    def test_latest_before_and_after_finality(self):
        for h,m,day in [(15,59,6),(16,44,6),(16,45,7),(18,0,7)]:
            self.assertEqual(a.completed_us_cutoff(dt.datetime(2026,12,7,h,m,tzinfo=NY)),dt.date(2026,12,day))
    def test_taipei_rollover(self):
        now=dt.datetime(2026,12,8,5,55,tzinfo=ZoneInfo("Asia/Taipei"))
        self.assertEqual(a.completed_us_cutoff(now),END)
    def test_thanksgiving_and_early_close(self):
        days=a.expected_us_sessions(END)
        self.assertNotIn("2026-11-26",days)
        self.assertIn("2026-11-27",days)
        self.assertNotIn("2026-12-06",days)
        self.assertEqual(days[-1],"2026-12-07")
    def test_calendar_unknown(self):
        with self.assertRaisesRegex(ValueError,"CALENDAR_OUTSIDE"):
            a.expected_us_sessions(dt.date(2029,2,1))
    def test_all_three_complete(self):
        d=a.expected_us_sessions(END)
        out=a.us_session_audit({k:set(d) for k in a.US_KEYS},END)
        self.assertTrue(all(v["status"]=="PASS" for v in out.values()))
    def test_interior_missing_not_just_latest(self):
        days=a.expected_us_sessions(END)
        src={k:set(days) for k in a.US_KEYS}
        src["sp500"].remove("2026-12-02")
        src["nasdaq"].remove("2026-12-07")
        src["sox"].remove("2026-12-07")
        out=a.us_session_audit(src,END)
        self.assertEqual(out["sp500"]["missing"],["2026-12-02"])
        self.assertEqual(out["nasdaq"]["missing"],["2026-12-07"])
        self.assertEqual(out["sox"]["status"],"WARN")
    def test_missing_series(self):
        out=a.us_session_audit({},END)
        self.assertTrue(all(v["missing"] for v in out.values()))
    def test_unexpected_holiday(self):
        days=set(a.expected_us_sessions(END))
        src={k:set(days) for k in a.US_KEYS}
        src["sox"].add("2026-11-26")
        self.assertEqual(a.us_session_audit(src,END)["sox"]["unexpected"],["2026-11-26"])
    def test_append_only_and_future(self):
        with patch.object(a,"ARCHIVE",{k:{} for k in a.US_KEYS}), patch.object(a,"CUTOFF",END), patch.object(a,"US_CUTOFF",END):
            self.assertTrue(a.save_record("sp500","2026-12-07",1000,1050,990,1020,"CBOE_SPX"))
            self.assertFalse(a.save_record("sp500","2026-12-07",1000,1050,990,1021,"CBOE_SPX"))
            self.assertEqual(a.ARCHIVE["sp500"]["2026-12-07"]["close"],1020)
            self.assertFalse(a.save_record("sp500","2026-12-08",1000,1050,990,1020,"CBOE_SPX"))
            self.assertFalse(a.save_record("sp500","2026-11-26",1000,1050,990,1020,"CBOE_SPX"))
    def test_stale_success_still_falls_back(self):
        days=a.expected_us_sessions(END)
        arch={k:{d:{} for d in days} for k in a.US_KEYS}
        del arch["nasdaq"][days[-1]]
        with patch.object(a,"ARCHIVE",arch),patch.object(a,"CUTOFF",END),patch.object(a,"US_CUTOFF",END),patch.object(a,"load_previous"),patch.object(a,"fetch_nasdaq",return_value=20) as primary,patch.object(a,"fetch_yahoo") as backup,patch.object(a,"fetch_cboe_spx") as spx,patch.object(a,"finish"),patch.object(a,"check_us_archive",return_value=False):
            self.assertFalse(a.repair_us_gaps())
            primary.assert_called_once_with("nasdaq")
            backup.assert_called_once_with("^IXIC","nasdaq","YAHOO_IXIC")
            spx.assert_not_called()
    def test_no_duplicate_source_call_when_complete(self):
        arch={k:{d:{} for d in a.expected_us_sessions(END)} for k in a.US_KEYS}
        with patch.object(a,"ARCHIVE",arch),patch.object(a,"CUTOFF",END),patch.object(a,"US_CUTOFF",END),patch.object(a,"load_previous"),patch.object(a,"fetch_nasdaq") as primary,patch.object(a,"fetch_yahoo") as backup,patch.object(a,"fetch_cboe_spx") as spx,patch.object(a,"finish"),patch.object(a,"check_us_archive",return_value=True):
            self.assertTrue(a.repair_us_gaps())
            primary.assert_not_called(); backup.assert_not_called(); spx.assert_not_called()

if __name__=="__main__":
    unittest.main()
