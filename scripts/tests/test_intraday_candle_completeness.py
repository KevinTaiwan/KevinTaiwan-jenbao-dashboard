#!/usr/bin/env python3
"""Offline regression tests: off-grid or still-open OHLC cannot be published."""
import datetime as dt
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from collect_intraday_market import (
    MARKETS, NY, TPE, UTC, completed_bar_boundary, completed_session_rows,
    market_on_date, normalize, sanitize_saved_candles,
)

def bar(stamp):
    return {"time":stamp,"open":100.0,"high":101.0,"low":99.0,"close":100.5}

class CandleCompleteness(unittest.TestCase):
    def test_nasdaq_and_sox_follow_cash_calendar_and_early_close(self):
        for key,symbol in {"nasdaq":"^IXIC","sox":"^SOX"}.items():
            with self.subTest(index=key):
                self.assertEqual(MARKETS[key]["symbol"],symbol)
                self.assertIsNone(market_on_date(MARKETS[key],dt.date(2026,11,26)))
                now=dt.datetime(2026,11,27,13,5,tzinfo=NY)
                market=market_on_date(MARKETS[key],now.date())
                self.assertEqual(market["close"],dt.time(13))
                open_at=now.replace(hour=9,minute=30)
                source=[bar((open_at+dt.timedelta(minutes=5*i)).isoformat()) for i in range(43)]
                self.assertEqual(len(completed_session_rows(source,now,market,now)),42)
                self.assertEqual(completed_session_rows(source[:2]+source[3:],now,market,now),[])

    def test_off_grid_partial_rejected(self):
        self.assertFalse(completed_bar_boundary("2026-11-24T10:50:40+08:00"))
        self.assertFalse(completed_bar_boundary("2026-11-23T15:33:22-05:00"))
        self.assertTrue(completed_bar_boundary("2026-11-24T10:45:00+08:00"))
    def test_normalization_keeps_confirmed_bar_only(self):
        raw=[bar("2026-11-24T10:45:00+08:00"),bar("2026-11-24T10:50:40+08:00")]
        rows=normalize(raw,"2026-11-24",TPE,dt.time(9),dt.time(13,30))
        self.assertEqual([r["time"] for r in rows],["2026-11-24T10:45:00+08:00"])
    def test_legacy_sanitization_preserves_valid_history(self):
        valid=bar("2026-11-24T10:45:00+08:00")
        old={"market":"taiex","date":"2026-11-24","source":"Yahoo 5m","sourceDelayMinutes":15,
             "candles":[valid,bar("2026-11-24T10:50:40+08:00")]}
        clean,changed=sanitize_saved_candles({"taiex":old},dt.datetime(2026,11,24,3,12,tzinfo=UTC))
        self.assertEqual(changed,["taiex"])
        self.assertEqual(len(clean["taiex"]["candles"]),1)
        self.assertEqual(clean["taiex"]["latest"]["lastCandleTime"],valid["time"])
    def test_all_invalid_removes_only_market(self):
        old={"market":"taiex","candles":[bar("2026-11-24T10:50:40+08:00")]}
        clean,changed=sanitize_saved_candles({"taiex":old},dt.datetime(2026,11,24,3,12,tzinfo=UTC))
        self.assertEqual(changed,["taiex"])
        self.assertNotIn("taiex",clean)
if __name__=="__main__":
    unittest.main()
