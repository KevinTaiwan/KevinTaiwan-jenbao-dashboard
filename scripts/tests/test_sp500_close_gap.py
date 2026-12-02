import datetime as dt
import hashlib
import json
import pathlib
import sys
import tempfile
import unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
import refresh_sp500_close_gap as m

# Synthetic index prices only; no live or private investment data.
VAL={"open":7100.11,"high":7200.22,"low":7000.33,"close":7150.44}
def archive(last="2026-11-30"):
    return {"schemaVersion":1,"audience":"public-index-ohlc","cutoff":last,
      "sourceRegistry":{"CBOE_SPX":{"url":m.CBOE}},
      "series":{"sp500":{"symbol":"^GSPC","count":1,"first":last,"last":last,
      "rows":[{"date":last,**VAL,"source":"CBOE_SPX"}]},"taiex":{"rows":[]}}}
def now(day,hour=18):
    return dt.datetime.combine(dt.date.fromisoformat(day),dt.time(hour),m.NY)
def feeds(days):
    c={"symbol":"SPX","data":[{"date":d,**VAL} for d in days]}
    y={"chart":{"result":[{"meta":{"symbol":"^GSPC","instrumentType":"INDEX",
       "exchangeTimezoneName":"America/New_York","dataGranularity":"1d"},
       "timestamp":[int(now(d,9).timestamp()) for d in days],
       "indicators":{"quote":[{k:[v]*len(days) for k,v in VAL.items()}]}}]}}
    return c,y
class Tests(unittest.TestCase):
    def setUp(self):
        self.o=archive(); self.c,self.y=feeds(["2026-12-01"]); self.calls=[]
    def fetch(self,url):
        self.calls.append(url); obj=self.c if url==m.CBOE else self.y
        return obj,hashlib.sha256(json.dumps(obj).encode()).hexdigest()
    def test_holidays(self):
        for year,dates in m.HOLIDAYS.items():
            for d in dates:
                self.assertIsNone(m.session(dt.date.fromisoformat(f"{year}-{d}")))
    def test_early_closes(self):
        for d in m.EARLY:
            self.assertEqual(m.session(dt.date.fromisoformat(d)),13)
    def test_thanksgiving_skip(self):
        self.o=archive("2026-11-25"); self.c,self.y=feeds(["2026-11-27","2026-11-30"])
        rows,r=m.plan(self.o,now("2026-11-30"),self.fetch)
        self.assertEqual([x["date"] for x in rows],["2026-11-27","2026-11-30"])
        self.assertEqual(r["closed_dates"],["2026-11-26","2026-11-28","2026-11-29"])
    def test_early_close_wait(self):
        self.o=archive("2026-11-25"); self.c,self.y=feeds(["2026-11-27"])
        rows,r=m.plan(self.o,now("2026-11-27",14),self.fetch)
        self.assertEqual(rows,[]); self.assertEqual(self.calls,[])
    def test_christmas_skip(self):
        self.o=archive("2026-12-24"); self.c,self.y=feeds(["2026-12-28"])
        rows,r=m.plan(self.o,now("2026-12-28"),self.fetch)
        self.assertEqual(len(rows),1); self.assertIn("2026-12-25",r["closed_dates"])
    def test_unknown_year(self):
        rows,r=m.plan(archive("2028-12-29"),now("2029-01-02"),self.fetch)
        self.assertEqual(r["status"],"BLOCK_CALENDAR_OUTSIDE_RANGE"); self.assertFalse(self.calls)
    def test_long_gap(self):
        rows,r=m.plan(archive("2026-11-10"),now("2026-12-01"),self.fetch)
        self.assertEqual(r["status"],"BLOCK_GAP_OUTSIDE_WINDOW"); self.assertFalse(self.calls)
    def test_normal(self):
        rows,r=m.plan(self.o,now("2026-12-01"),self.fetch)
        self.assertEqual(len(rows),1); self.assertEqual(r["status"],"STAGED")
    def test_wrong_index(self):
        self.y["chart"]["result"][0]["meta"]["symbol"]="SPY"
        self.assertFalse(m.plan(self.o,now("2026-12-01"),self.fetch)[0])
    def test_wrong_interval(self):
        self.y["chart"]["result"][0]["meta"]["dataGranularity"]="5m"
        self.assertFalse(m.plan(self.o,now("2026-12-01"),self.fetch)[0])
    def test_conflict(self):
        self.c["data"][0]["close"]=7151.44
        self.assertEqual(m.plan(self.o,now("2026-12-01"),self.fetch)[1]["pending"]["2026-12-01"],"SOURCE_OHLC_CONFLICT")
    def test_missing(self):
        self.c["data"]=[]
        self.assertFalse(m.plan(self.o,now("2026-12-01"),self.fetch)[0])
    def test_no_leapfrog(self):
        self.c,self.y=feeds(["2026-12-02"])
        rows,r=m.plan(self.o,now("2026-12-02"),self.fetch)
        self.assertFalse(rows); self.assertEqual(r["pending"]["2026-12-02"],"EARLIER_SESSION_UNRESOLVED")
    def test_invalid_bar(self):
        self.c["data"][0]["high"]=7000
        self.assertFalse(m.plan(self.o,now("2026-12-01"),self.fetch)[0])
    def test_duplicate(self):
        self.c["data"].append({"date":"2026-12-01",**VAL,"close":7159})
        self.assertFalse(m.plan(self.o,now("2026-12-01"),self.fetch)[0])
    def test_offline(self):
        def fail(url): raise OSError("offline")
        self.assertFalse(m.plan(self.o,now("2026-12-01"),fail)[0])
    def test_apply_repeat_preservation(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/"archive.json"; p.write_text(json.dumps(self.o))
            before=p.read_bytes(); r=m.run(p,now("2026-12-01"),self.fetch)
            self.assertEqual(p.read_bytes(),before); self.assertFalse(r["write_performed"])
            r=m.run(p,now("2026-12-01"),self.fetch,True)
            self.assertTrue(r["write_performed"]); j=json.loads(p.read_bytes())
            self.assertEqual(j["series"]["sp500"]["rows"][:-1],self.o["series"]["sp500"]["rows"])
            self.assertEqual(j["series"]["taiex"],self.o["series"]["taiex"])
            before=p.read_bytes(); self.calls=[]
            r=m.run(p,now("2026-12-01"),self.fetch,True)
            self.assertEqual(r["status"],"NO_FORWARD_GAP"); self.assertFalse(self.calls); self.assertEqual(before,p.read_bytes())
    def test_before_finality(self):
        self.assertEqual(m.plan(self.o,now("2026-12-01",17),self.fetch)[1]["status"],"NO_FORWARD_GAP")
        self.assertFalse(self.calls)
if __name__=="__main__": unittest.main()
