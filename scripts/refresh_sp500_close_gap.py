#!/usr/bin/env python3
"""R026: bounded, append-only cash-index daily gap repair.
Published NYSE 2026-2028 calendar, conservative 18:00 ET finality gate.
Unknown dates or unscheduled closure: fail closed. No inferred bars.
"""
import argparse, datetime as dt, hashlib, json, os, pathlib, tempfile
import urllib.request
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
CBOE = "https://cdn.cboe.com/api/global/delayed_quotes/charts/historical/_SPX.json"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?interval=1d&range=1mo"
CALENDAR_URL = "https://ir.theice.com/press/news-details/2025/NYSE-Group-Announces-2026-2027-and-2028-Holiday-and-Early-Closings-Calendar/"
CALENDAR_RELEASE = "2025-12-23"
HOLIDAYS = {
    2026: frozenset("01-01 01-19 02-16 04-03 05-25 06-19 07-03 09-07 11-26 12-25".split()),
    2027: frozenset("01-01 01-18 02-15 03-26 05-31 06-18 07-05 09-06 11-25 12-24".split()),
    2028: frozenset("01-17 02-21 04-14 05-29 06-19 07-04 09-04 11-23 12-25".split()),
}
EARLY = frozenset("2026-11-27 2026-12-24 2027-11-26 2028-07-03 2028-11-24".split())
FIELDS = ("open","high","low","close")
MAX_BYTES = 10_000_000

def session(day):
    if day.year not in HOLIDAYS:
        raise ValueError("CALENDAR_OUTSIDE_VERIFIED_RANGE")
    if day.weekday() >= 5 or day.strftime("%m-%d") in HOLIDAYS[day.year]:
        return None
    return 13 if day.isoformat() in EARLY else 16

def cutoff(now):
    if now.tzinfo is None:
        raise ValueError("timezone required")
    n = now.astimezone(NY)
    return n.date() if n.hour >= 18 else n.date()-dt.timedelta(days=1)

def price(v):
    try:
        d = Decimal(str(v))
        if not d.is_finite() or not Decimal(100) <= d <= Decimal(200000):
            raise ValueError("price out of range")
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError):
        raise ValueError("invalid price")

def bar(r):
    o,h,l,c = (price(r[k]) for k in FIELDS)
    if h < max(o,c,l) or l > min(o,c,h):
        raise ValueError("invalid OHLC range")
    return o,h,l,c

def add(out, day, vals):
    if day in out and out[day] != vals:
        raise ValueError("conflicting duplicate date: "+day)
    out[day] = vals

def cboe_rows(obj, target):
    if not isinstance(obj,dict) or not isinstance(obj.get("data"),list):
        raise ValueError("Cboe schema")
    if obj.get("symbol") not in (None,"SPX","_SPX"):
        raise ValueError("Cboe symbol")
    out = {}
    for r in obj["data"]:
        if not isinstance(r,dict):
            raise ValueError("Cboe row schema")
        day = dt.date.fromisoformat(str(r.get("date",""))[:10]).isoformat()
        if day in target:
            add(out,day,bar(r))
    return out

def yahoo_rows(obj, target):
    chart = obj["chart"]
    if chart.get("error") or len(chart.get("result") or []) != 1:
        raise ValueError("Yahoo chart schema")
    q = chart["result"][0]; meta = q["meta"]
    if meta.get("symbol") != "^GSPC" or meta.get("instrumentType") != "INDEX":
        raise ValueError("Yahoo not cash index")
    if meta.get("exchangeTimezoneName") != "America/New_York" or meta.get("dataGranularity") != "1d":
        raise ValueError("Yahoo timezone or interval")
    quote = q["indicators"]["quote"][0]; ts = q["timestamp"]
    if any(len(quote[k]) != len(ts) for k in FIELDS):
        raise ValueError("Yahoo column lengths")
    out = {}
    for i,t in enumerate(ts):
        day = dt.datetime.fromtimestamp(int(t),NY).date().isoformat()
        if day in target:
            add(out,day,bar({k:quote[k][i] for k in FIELDS}))
    return out

def get(url):
    req = urllib.request.Request(url,headers={"User-Agent":"Mozilla/5.0","Accept":"application/json","Accept-Encoding":"identity"})
    with urllib.request.urlopen(req,timeout=20) as r:
        raw = r.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:
        raise ValueError("source response too large")
    return json.loads(raw),hashlib.sha256(raw).hexdigest()

def plan(obj,now,fetch=get):
    if obj.get("schemaVersion")!=1 or obj.get("audience")!="public-index-ohlc":
        raise ValueError("archive schema")
    s=obj["series"]["sp500"]; rows=s["rows"]; dates=[r["date"] for r in rows]
    if not dates or dates!=sorted(set(dates)) or s["count"]!=len(rows) or s["last"]!=dates[-1] or s["first"]!=dates[0]:
        raise ValueError("archive metadata")
    if s.get("symbol")!="^GSPC" or obj["sourceRegistry"].get("CBOE_SPX",{}).get("url")!=CBOE:
        raise ValueError("archive source contract")
    end=cutoff(now); last=dt.date.fromisoformat(dates[-1])
    receipt={"status":"WARN_SOURCE_PENDING","cutoff":end.isoformat(),"calendar_release":CALENDAR_RELEASE,
             "calendar_source":CALENDAR_URL,"target_sessions":[],"closed_dates":[],"session_close_et":{},
             "source_hashes":{},"errors":{},"accepted":[],"pending":{},"network_calls":0}
    if last>end:
        raise ValueError("archive future session")
    if (end-last).days>10:
        receipt["status"]="BLOCK_GAP_OUTSIDE_WINDOW"; return [],receipt
    target=[]
    for i in range(1,(end-last).days+1):
        day=last+dt.timedelta(days=i)
        try:
            close=session(day)
        except ValueError:
            receipt["status"]="BLOCK_CALENDAR_OUTSIDE_RANGE"; return [],receipt
        if close is None:
            receipt["closed_dates"].append(day.isoformat())
        else:
            target.append(day.isoformat())
            receipt["session_close_et"][day.isoformat()]=close
    receipt["target_sessions"]=target
    if not target:
        receipt["status"]="NO_FORWARD_GAP"; return [],receipt
    feeds={}
    for key,url,parse in [("CBOE_SPX",CBOE,cboe_rows),("YAHOO_GSPC",YAHOO,yahoo_rows)]:
        receipt["network_calls"]+=1
        try:
            raw,sha=fetch(url); receipt["source_hashes"][key]=sha
            feeds[key]=parse(raw,set(target))
        except Exception as exc:
            receipt["errors"][key]=str(exc)[:300]
    new=[]
    for d in target:
        a=feeds.get("CBOE_SPX",{}).get(d); b=feeds.get("YAHOO_GSPC",{}).get(d)
        if a is None or b is None:
            receipt["pending"][d]="SOURCE_MISSING_ON_SCHEDULED_SESSION"; continue
        if a!=b:
            receipt["pending"][d]="SOURCE_OHLC_CONFLICT"; continue
        if receipt["pending"]:
            receipt["pending"][d]="EARLIER_SESSION_UNRESOLVED"; continue
        new.append({"date":d,**dict(zip(FIELDS,map(float,a))),"source":"CBOE_SPX"})
        receipt["accepted"].append(d)
    receipt["status"]="STAGED_PARTIAL" if new and receipt["pending"] else "STAGED" if new else "WARN_SOURCE_PENDING"
    return new,receipt

def run(path,now,fetch=get,apply=False):
    original=path.read_bytes(); obj=json.loads(original); new,r=plan(obj,now,fetch)
    r["before_sha256"]=hashlib.sha256(original).hexdigest(); r["after_sha256"]=r["before_sha256"]; r["write_performed"]=False
    if not new or not apply:
        return r
    s=obj["series"]["sp500"]; s["rows"]+=new; s["count"]=len(s["rows"]); s["last"]=s["rows"][-1]["date"]
    obj["cutoff"]=max(obj["cutoff"],s["last"]); obj["generatedAt"]=now.astimezone(dt.timezone.utc).isoformat()
    payload=(json.dumps(obj,ensure_ascii=False,indent=2)+"\n").encode("utf-8")
    fd,tmp=tempfile.mkstemp(prefix=path.name+".",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        if path.read_bytes()!=original:
            raise RuntimeError("archive changed during staging")
        os.replace(tmp,path)
        if path.read_bytes()!=payload:
            raise RuntimeError("archive readback mismatch")
        r["write_performed"]=True; r["after_sha256"]=hashlib.sha256(payload).hexdigest()
        r["status"]="UPDATED_PARTIAL" if r["pending"] else "UPDATED"
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return r

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--archive",type=pathlib.Path,default=pathlib.Path("public/index-ohlc-history.json"))
    p.add_argument("--apply",action="store_true"); a=p.parse_args()
    print(json.dumps(run(a.archive,dt.datetime.now(dt.timezone.utc),apply=a.apply),ensure_ascii=False),flush=True)
