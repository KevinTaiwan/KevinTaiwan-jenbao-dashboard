"""Offline synthetic fixtures; never use these prices as observations."""
import copy
import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from refresh_taiex_close_gap import TZ, plan, apply, official_rows

NOW=dt.datetime(2026,12,1,20,tzinfo=TZ)
OLD={'date':'2026-11-30','open':1000,'high':1020,'low':990,'close':1010,'source':'TWSE'}
NEW={'date':'2026-12-01','open':1010,'high':1030,'low':1005,'close':1020,'source':'TWSE'}
A={'schemaVersion':1,'audience':'public-index-ohlc','cutoff':OLD['date'],'series':{'taiex':{'rows':[OLD],'last':OLD['date'],'count':1},'sp500':{'rows':[],'count':0}}}
H={'rows':[{'date':OLD['date'],'taiex':OLD['close']},{'date':NEW['date'],'taiex':NEW['close']}]}

def source(_):return {NEW['date']:NEW}

class CloseGapTests(unittest.TestCase):
    def test_before_cutoff(self):
        add,r=plan(A,H,NOW.replace(hour=16,minute=59),lambda _:self.fail('premature fetch'))
        self.assertEqual(add,[]);self.assertEqual(r['status'],'PENDING_OHLC')
    def test_at_cutoff(self):
        add,r=plan(A,H,NOW.replace(hour=17),source)
        self.assertEqual(add,[NEW]);self.assertEqual(r['status'],'APPENDED')
    def test_missing(self):
        add,r=plan(A,H,NOW,lambda _: {})
        self.assertFalse(add);self.assertEqual(r['status'],'PENDING_OHLC')
    def test_outage(self):
        def fail(_):raise OSError('synthetic outage')
        add,r=plan(A,H,NOW,fail)
        self.assertFalse(add);self.assertTrue(r['errors'][0].startswith('SOURCE_UNAVAILABLE'))
    def test_close_mismatch(self):
        add,r=plan(A,H,NOW,lambda _: {NEW['date']:{**NEW,'close':1020.01}})
        self.assertFalse(add);self.assertIn('MISMATCH',r['errors'][0])
    def test_provisional(self):
        add,r=plan(A,H,NOW,lambda _: {NEW['date']:{**NEW,'source':'INTRADAY'}})
        self.assertFalse(add);self.assertEqual(r['status'],'PENDING_OHLC')
    def test_overlap_mismatch(self):
        a=copy.deepcopy(A);a['series']['taiex']['rows'][0]['close']=1011
        with self.assertRaises(ValueError):plan(a,H,NOW,source)
    def test_duplicate_history(self):
        h=copy.deepcopy(H);h['rows'].append(h['rows'][-1])
        with self.assertRaises(ValueError):plan(A,h,NOW,source)
    def test_parse(self):
        payload={'fields':['日期','開盤指數','最高指數','最低指數','收盤指數'],'data':[['115/12/01','1,010','1,030','1,005','1,020']]}
        self.assertEqual(official_rows(payload),{NEW['date']:NEW})
        payload['data'][0][2]='1,000'
        with self.assertRaises(ValueError):official_rows(payload)
    def test_append_and_idempotence(self):
        with tempfile.TemporaryDirectory() as t:
            p=pathlib.Path(t);f=p/'index-ohlc-history.json';f.write_text(json.dumps(A));(p/'market-history.json').write_text(json.dumps(H))
            before=f.read_bytes();apply(p,NOW,lambda _: {});self.assertEqual(f.read_bytes(),before)
            r=apply(p,NOW,source);after=json.loads(f.read_bytes());self.assertEqual(r['status'],'APPENDED')
            self.assertEqual(after['series']['taiex']['rows'],[OLD,NEW]);self.assertEqual(after['series']['sp500'],A['series']['sp500'])
            self.assertEqual(after['cutoff'],NEW['date']);self.assertEqual(after['series']['taiex']['count'],2)
            saved=f.read_bytes();r=apply(p,NOW,lambda _:self.fail('duplicate fetch'))
            self.assertEqual(r['status'],'NO_UPDATE');self.assertEqual(f.read_bytes(),saved)

if __name__=='__main__':unittest.main()
