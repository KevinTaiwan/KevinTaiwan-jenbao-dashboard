#!/usr/bin/env python3
"""Market-only intraday 5-minute OHLC and verified monetary turnover.

Taiwan: Yahoo ^TWII five-minute *price* candles (may be delayed); optional
An optional verified TWD-turnover provider with explicit currency and monetary bars;\nwithout it turnover and projection remain null.
US: Yahoo S&P 500, Nasdaq Composite and PHLX Semiconductor price candles; index volume is never labeled
market turnover value. No fabricated monetary turnover or projections.

The file is a PROVISIONAL intraday layer, not the daily official archive.
"""
import datetime as dt
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import pathlib
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo
from refresh_sp500_close_gap import session as nyse_session

PATH=pathlib.Path("public/intraday-market.json")
TPE=ZoneInfo("Asia/Taipei")
NY=ZoneInfo("America/New_York")
UTC=dt.timezone.utc
UA={"User-Agent":"Mozilla/5.0 (compatible; JenbaoMarket/1.0)","Accept":"application/json"}
MARKETS={
 "taiex":{"tz":TPE,"open":dt.time(9,0),"close":dt.time(13,30),"symbol":"^TWII"},
 "sp500":{"tz":NY,"open":dt.time(9,30),"close":dt.time(16,0),"symbol":"^GSPC"},
 "nasdaq":{"tz":NY,"open":dt.time(9,30),"close":dt.time(16,0),"symbol":"^IXIC"},
 "sox":{"tz":NY,"open":dt.time(9,30),"close":dt.time(16,0),"symbol":"^SOX"},
}

def market_on_date(m,day):
    if m["tz"]!=NY:
        return m if day.weekday()<5 else None
    try:
        close=nyse_session(day)
    except ValueError:
        return None
    return {**m,"close":dt.time(close)} if close is not None else None

def read_json(url,headers=None):
    req=urllib.request.Request(url,headers={**UA,**(headers or {})})
    with urllib.request.urlopen(req,timeout=20) as r:
        return json.loads(r.read().decode("utf-8-sig"))

def number(value):
    try:
        v=float(value)
        return v if math.isfinite(v) else None
    except (ValueError,TypeError):
        return None

def session(m,now):
    local=now.astimezone(m["tz"])
    return (local.weekday()<5 and
            m["open"] <= local.time().replace(tzinfo=None) <=
            (dt.datetime.combine(local.date(),m["close"])+dt.timedelta(minutes=12)).time()),local


def completed_bar_boundary(raw):
    """Allow only source timestamps on explicit five-minute OHLC boundaries."""
    try:
        when=dt.datetime.fromisoformat(str(raw))
        return (when.utcoffset() is not None and when.minute%5==0
                and when.second==0 and when.microsecond==0)
    except (TypeError,ValueError,OverflowError):
        return False

def normalize(raw,day,tz,opens,closes):
    bytime={}
    for b in raw:
        try:
            when=dt.datetime.fromisoformat(str(b["time"]))
            if not completed_bar_boundary(b["time"]):continue
            when=when.astimezone(tz)
            if when.date().isoformat()!=day:continue
            clock=when.time().replace(tzinfo=None)
            if not (opens<=clock<=closes):continue
            op,hi,lo,cl=(number(b.get(x)) for x in ("open","high","low","close"))
            if None in (op,hi,lo,cl) or min(op,hi,lo,cl)<=0 or hi<max(op,cl,lo) or lo>min(op,cl,hi):continue
            item={"time":when.isoformat(timespec="seconds"),"open":round(op,4),
                  "high":round(hi,4),"low":round(lo,4),"close":round(cl,4)}
            vol=number(b.get("turnoverTwd"))
            if vol is not None and vol>=0:item["turnoverYiTwd"]=round(vol/1e8,6)
            bytime[item["time"]]=item
        except (KeyError,ValueError,OverflowError):
            continue
    return [bytime[k] for k in sorted(bytime)]

def yahoo(m,local,host="query1.finance.yahoo.com",interval="5m"):
    symbol=urllib.parse.quote(m["symbol"],safe="")
    url=f"https://{host}/v8/finance/chart/{symbol}?interval={interval}&range=2d&includePrePost=false"
    root=read_json(url)["chart"]
    if root.get("error"):raise ValueError("Yahoo chart error "+str(root["error"]))
    result=root["result"][0]
    meta=result.get("meta",{})
    if meta.get("symbol")!=m["symbol"]:
        raise ValueError("Yahoo index identity mismatch")
    if m["tz"]==NY and (meta.get("instrumentType"),meta.get("exchangeTimezoneName"))!=("INDEX","America/New_York"):
        raise ValueError("Yahoo US cash index metadata mismatch")
    stamps=result.get("timestamp") or []
    q=(result.get("indicators",{}).get("quote") or [{}])[0]
    raw=[]
    for i,t in enumerate(stamps):
        candle={}
        for key in ("open","high","low","close"):
            arr=q.get(key) or []
            candle[key]=arr[i] if i<len(arr) else None
        candle["time"]=dt.datetime.fromtimestamp(t,UTC).isoformat()
        raw.append(candle)
    # Index 'volume' has no trustworthy TWD turnover monetary unit: exclude.
    rows=aggregate_complete_minutes(raw,m,local) if interval=="1m" else raw
    return normalize(rows,local.date().isoformat(),m["tz"],m["open"],m["close"]),int(meta.get("exchangeDataDelayedBy") or 0)

def aggregate_complete_minutes(raw,m,local):
    """Aggregate five actual minute bars; do not interpolate missing minutes."""
    groups={}
    for b in raw:
        try:
            stamp=dt.datetime.fromisoformat(b["time"]).astimezone(m["tz"])
            if stamp.date()!=local.date() or stamp.second or stamp.microsecond:continue
            if not m["open"]<=stamp.time()<m["close"]:continue
            vals=[number(b.get(k)) for k in ("open","high","low","close")]
            if None in vals or min(vals)<=0 or vals[1]<max(vals) or vals[2]>min(vals):continue
            start=stamp.replace(minute=stamp.minute-stamp.minute%5)
            groups.setdefault(start,{})[stamp.minute%5]=vals
        except (KeyError,TypeError,ValueError,OverflowError):continue
    out=[]
    for stamp,mins in sorted(groups.items()):
        if set(mins)!=set(range(5)):continue
        rows=[mins[i] for i in range(5)]
        out.append({"time":stamp.isoformat(),"open":rows[0][0],"high":max(r[1] for r in rows),
                    "low":min(r[2] for r in rows),"close":rows[-1][3]})
    return out

def cnyes_taiex(m,local):
    """Same public index chart source as Dashboard; use actual 5m bars only."""
    start=int(dt.datetime.combine(local.date(),dt.time.min,tzinfo=TPE).timestamp())
    params=urllib.parse.urlencode({"symbol":"TWS:TSE01:INDEX","resolution":"5",
                                  "from":start,"to":int(local.timestamp())})
    doc=read_json("https://ws.api.cnyes.com/ws/api/v1/charting/history?"+params)
    data=doc.get("data") or {}
    if not isinstance(data,dict):raise ValueError("invalid Cnyes chart response")
    raw=[]
    for i,t in enumerate(data.get("t") or []):
        if number(t) is None:continue
        b={"time":dt.datetime.fromtimestamp(float(t),UTC).isoformat()}
        for field,col in (("open","o"),("high","h"),("low","l"),("close","c")):
            a=data.get(col) or []
            b[field]=a[i] if i<len(a) else None
        raw.append(b)
    return normalize(raw,local.date().isoformat(),m["tz"],m["open"],m["close"]),None

def completed_session_rows(rows,now,m,local):
    """Do not use a partial bar, stale date or incomplete opening OHLC."""
    boundary=dt.datetime.combine(local.date(),m["close"],tzinfo=m["tz"])
    latest_end=min(boundary,now) if m["tz"]==NY else now
    result=[b for b in rows if dt.datetime.fromisoformat(b["time"]).astimezone(UTC)
            +dt.timedelta(minutes=5)<=latest_end]
    if not result:return []
    first=dt.datetime.fromisoformat(result[0]["time"]).astimezone(m["tz"])
    last=dt.datetime.fromisoformat(result[-1]["time"]).astimezone(UTC)
    if first.date()!=local.date() or first.time()!=m["open"]:return []
    # A missing intermediate 5m bar would make the daily high/low unreliable.
    if any((dt.datetime.fromisoformat(b["time"])-dt.datetime.fromisoformat(a["time"])).total_seconds()!=300
           for a,b in zip(result,result[1:])):return []
    if not 0<=(now-last).total_seconds()<=55*60:return []
    return result

def select_price_source(name,m,local,now):
    sources=[("Yahoo query1",lambda:yahoo(m,local,"query1.finance.yahoo.com")),
             ("Yahoo query2",lambda:yahoo(m,local,"query2.finance.yahoo.com"))]
    if name=="taiex":sources.append(("Cnyes",lambda:cnyes_taiex(m,local)))
    if m["tz"]==NY:
        sources.extend([("Yahoo query1 1m to 5m",lambda:yahoo(m,local,"query1.finance.yahoo.com","1m")),
                        ("Yahoo query2 1m to 5m",lambda:yahoo(m,local,"query2.finance.yahoo.com","1m"))])
    best=([],None,None)
    for label,fetch in sources:
        try:
            raw,delay=fetch()
            rows=completed_session_rows(raw,now,m,local)
            print(name,label,"same-session raw",len(raw),"eligible",len(rows),
                  "last",rows[-1]["time"] if rows else None,flush=True)
            if rows and (not best[0] or rows[-1]["time"]>best[0][-1]["time"]):
                best=(rows,delay,label+" 5m index quote (delayed/indicative)")
            # No additional source needed when the latest completed bar is fresh.
            if rows and (now-dt.datetime.fromisoformat(rows[-1]["time"]).astimezone(UTC)).total_seconds()<600:break
        except Exception as e:
            print(name,label,"unavailable:",str(e)[:180],flush=True)
    return best

def verified_turnover(local,m):
    """Optional authenticated provider or trusted adapter, requiring explicit TWD currency.

    Expected JSON: {date:'YYYY-MM-DD',currency:'TWD',bars:[{time,open,high,low,close,turnoverTwd}]}.
    No provider configured means monetary turnover remains null.
    """
    url=os.environ.get("JENBAO_VERIFIED_TWD_TURNOVER_URL","").strip()
    if not url or not url.startswith("https://"):
        return [],"no_verified_intraday_TWD_turnover_source"
    headers={}
    if os.environ.get("JENBAO_TURNOVER_API_KEY"):
        headers["Authorization"]="Bearer "+os.environ["JENBAO_TURNOVER_API_KEY"]
    payload=read_json(url,headers)
    if payload.get("currency")!="TWD" or payload.get("date")!=local.date().isoformat():
        raise ValueError("turnover source missing explicit same-day TWD currency")
    raw=payload.get("bars") or []
    if not isinstance(raw,list) or not raw:
        return [],"no_verified_bars"
    if any(number(b.get("turnoverTwd")) is None for b in raw):
        raise ValueError("turnover value not explicitly provided by provider")
    return normalize(raw,local.date().isoformat(),m["tz"],m["open"],m["close"]),"verified_TWD_turnover_provider"

def summarise(rows,now,market,mode,delayed):
    first,last=rows[0],rows[-1]
    day=last["time"][:10]
    price={"open":first["open"],"high":max(r["high"] for r in rows),
           "low":min(r["low"] for r in rows),"close":last["close"],
           "lastCandleTime":last["time"]}
    values=[r.get("turnoverYiTwd") for r in rows]
    monetary=(market=="taiex" and len(values)==len(rows) and all(v is not None for v in values))
    cum=round(sum(values),3) if monetary else None
    estimate=None
    elapsed=None
    if monetary:
        start=dt.datetime.combine(dt.date.fromisoformat(day),MARKETS[market]["open"],tzinfo=MARKETS[market]["tz"])
        nowlocal=now.astimezone(MARKETS[market]["tz"])
        elapsed=max(0,min(270,(nowlocal-start).total_seconds()/60))
        # At least 15min coverage; naive linear volume curve estimate.
        if 15<=elapsed<270:
            estimate=round(cum*270/elapsed,3)
        elif elapsed>=270:estimate=cum
    return {"market":market,"date":day,"status":"provisional",
            "source":mode,"sourceDelayMinutes":delayed,
            "latest":price,"candles":rows,
            "turnoverYiTwd":cum,"projectedTurnoverYiTwd":estimate,
            "projectionMethod":"elapsed_session_linear_extrapolation_v1" if estimate is not None else None,
            "projectionIsEstimate":estimate is not None,
            "turnoverStatus":"verified_index_turnover_TWD" if monetary else "unavailable_not_inferred_from_shares",
            "note":"OHLC are 5-minute provisional candles, not official closing values. Volume is monetary turnover (億元), never index share count."}


def sanitize_saved_candles(markets,now):
    """Remove legacy in-progress off-grid bars while retaining completed bars.

    Do not round a partial quote timestamp into a supposedly verified candle.
    """
    fresh=dict(markets)
    fixed=[]
    for name,old in markets.items():
        if name not in MARKETS or not isinstance(old,dict):
            continue
        bars=old.get("candles")
        if not isinstance(bars,list) or not bars:
            continue
        verified=[b for b in bars if completed_bar_boundary(b.get("time"))]
        if len(verified)==len(bars):
            continue
        if verified:
            fixed_market=summarise(verified,now,name,old.get("source","previous verified source"),old.get("sourceDelayMinutes"))
            last=dt.datetime.fromisoformat(verified[-1]["time"]).astimezone(UTC)
            fixed_market["quoteAgeMinutes"]=round((now-last).total_seconds()/60,1)
            fresh[name]=fixed_market
        else:
            # With no completed bars, don't republish a misleading candle.
            del fresh[name]
        fixed.append(name)
        print("REMOVED INCOMPLETE FIVE-MINUTE CANDLE",name,
              "removed",len(bars)-len(verified),"retained",len(verified),flush=True)
    return fresh,fixed

def main():
    now=dt.datetime.now(UTC)
    existing={}
    if PATH.is_file():
        try:existing=json.loads(PATH.read_text(encoding="utf-8"))
        except ValueError:pass
    latest=existing.get("markets",{}) if isinstance(existing.get("markets"),dict) else {}
    fresh,updated=sanitize_saved_candles(latest,now)
    def collect(item):
        name,default=item
        local=now.astimezone(default["tz"])
        m=market_on_date(default,local.date())
        return (name,m,local,select_price_source(name,m,local,now)) if m and session(m,now)[0] else None
    with ThreadPoolExecutor(max_workers=len(MARKETS)) as pool:
        collected=list(pool.map(collect,MARKETS.items()))
    for result in filter(None,collected):
        name,m,local,(rows,delay,mode)=result
        if name=="taiex":
            try:
                fr,fmode=verified_turnover(local,m)
                fr=completed_session_rows(fr,now,m,local)
                if fr and (not rows or fr[-1]["time"]>=rows[-1]["time"]):
                    rows=fr
                    mode="Verified index 5m OHLC / TWD monetary turnover"
                    delay=0
            except Exception as e:
                print("Verified TWD turnover provider unavailable; shares never used as money:",str(e)[:180])
        if rows:
            # Source timestamps are bar START times; do not publish a still-forming
            # candle even when its timestamp falls precisely on a 5-minute grid.
            rows=[bar for bar in rows
                  if dt.datetime.fromisoformat(bar["time"]).astimezone(UTC)
                     +dt.timedelta(minutes=5)<=now]
        if not rows:
            print(name,"no completed same-session bars; preserved previous valid data")
            continue
        # If provider is delayed or a holiday, never treat stale rows as "live".
        last=dt.datetime.fromisoformat(rows[-1]["time"]).astimezone(UTC)
        age=(now-last).total_seconds()/60
        if age>55 or age<-10:
            print(name,"stale last bar age(minutes):",round(age,1))
            continue
        prior=fresh.get(name,{})
        if prior.get("date")==local.date().isoformat() and prior.get("latest",{}).get("lastCandleTime","")>rows[-1]["time"]:
            print(name,"older candidate rejected; preserving newer same-day snapshot",flush=True)
            continue
        fresh[name]=summarise(rows,now,name,mode,delay)
        fresh[name]["quoteAgeMinutes"]=round(age,1)
        if name not in updated:updated.append(name)
    if not updated:
        print("No verified active market updates; no file change")
        return
    payload={"schemaVersion":1,"audience":"public-market-intraday",
        "generatedAt":now.isoformat(timespec="seconds"),"asOfTaipei":now.astimezone(TPE).isoformat(timespec="seconds"),
        "refreshIntentMinutes":5,"actualQuoteDelayVaries":True,
        "tradingSessions":"TAIEX 09:00-13:30 Asia/Taipei; S&P 500, Nasdaq Composite and SOX use the New York cash session calendar",
        "markets":fresh,"updatedMarkets":updated,
        "safetyNotes":["Quote prices can be delayed; GitHub schedule and GitHub Pages deployment have additional latency.",
                       "Market turnover is 成交金額 (億元), never shares. Missing verified source => null.",
                       "Estimated full-day turnover is a naive linear extrapolation, not a closing forecast.",
                       "Intraday candles are not appended to official closing daily master."]}
    # Ignore acquisition timestamps in equality check: no repeated commits when quotes unchanged.
    def fingerprint(d):
        return {k:{"date":v.get("date"),"candles":v.get("candles"),"turnover":v.get("turnoverYiTwd"),
                   "estimate":v.get("projectedTurnoverYiTwd")}
                for k,v in d.get("markets",{}).items()}
    if fingerprint(existing)==fingerprint(payload):
        print("Market values unchanged, no commit")
        return
    PATH.write_text(json.dumps(payload,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print("Intraday updated",updated,{k:len(fresh[k]["candles"]) for k in updated})

def freshness_status(name,market,now):
    """Regular weekday session expectation, not independent holiday verification."""
    default=MARKETS[name]
    local=now.astimezone(default["tz"])
    m=market_on_date(default,local.date())
    if not m:
        return "NOT_EXPECTED",None
    opening=dt.datetime.combine(local.date(),m["open"],tzinfo=m["tz"])
    closing=dt.datetime.combine(local.date(),m["close"],tzinfo=m["tz"])
    if local.weekday()>=5 or not opening<=local<=closing+dt.timedelta(minutes=12):
        return "NOT_EXPECTED",None
    elapsed=(local-opening).total_seconds()/60
    try:
        last=dt.datetime.fromisoformat(market["latest"]["lastCandleTime"])
        if last.utcoffset() is None or last.astimezone(m["tz"]).date()!=local.date() or market["date"]!=local.date().isoformat():
            raise ValueError("not same session")
        lag=(now-last.astimezone(UTC)-dt.timedelta(minutes=5)).total_seconds()/60
        if lag<0:raise ValueError("not completed")
    except (KeyError,TypeError,ValueError,OverflowError):
        return ("OPENING_WAIT" if elapsed<=15 else "FAIL_NO_CURRENT_SESSION"),None
    if local>=closing and last.astimezone(m["tz"])+dt.timedelta(minutes=5)>=closing:
        return "PASS_FINAL_BAR",round(lag,1)
    return ("PASS" if lag<=5 else "WARN_5_10" if lag<=10 else "WARN_10_15" if lag<=15 else "FAIL_STALE"),round(lag,1)

def check_freshness():
    now=dt.datetime.now(UTC)
    try: markets=json.loads(PATH.read_text(encoding="utf-8")).get("markets",{})
    except (OSError,ValueError):markets={}
    failed=False
    for name in MARKETS:
        status,lag=freshness_status(name,markets.get(name,{}),now)
        detail={"market":name,"expected_date":now.astimezone(MARKETS[name]["tz"]).date().isoformat(),
                "actual_date":markets.get(name,{}).get("date"),"last_bar_start":markets.get(name,{}).get("latest",{}).get("lastCandleTime"),
                "lag_from_bar_end_min":lag,"status":status}
        print("INTRADAY_FRESHNESS "+json.dumps(detail,ensure_ascii=False),flush=True)
        if status.startswith("FAIL"):
            failed=True
            print("::error::"+name+" "+status+"; last valid data retained, not live PASS",flush=True)
        elif status.startswith("WARN") or status=="OPENING_WAIT":
            print("::warning::"+name+" "+status,flush=True)
    return 1 if failed else 0

if __name__=="__main__":
    if "--check-freshness" in sys.argv:sys.exit(check_freshness())
    main()
