#!/usr/bin/env python3
"""Maintain a permanent PUBLIC daily OHLC archive for TAIEX and US indices.

TAIEX primary: official TWSE MI_5MINS_HIST (monthly, market index OHLC).
TAIEX optional backup: Yahoo Finance ^TWII (explicitly identified per row).
US indices: Yahoo Finance ^GSPC and Nasdaq historical COMP and SOX.
Yahoo Finance ^IXIC and ^SOX are fallbacks for the same two Nasdaq indices.
Initial backfill verifies >=240 complete trading sessions per index; incremental
updates merge by date and NEVER truncate or discard valid historical records.
"""
import csv
import datetime as dt
import io
import json
import math
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo
from refresh_sp500_close_gap import session as nyse_session
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEST = ROOT / "public" / "index-ohlc-history.json"
TAIPEI_NOW = dt.datetime.now(ZoneInfo("Asia/Taipei"))
TODAY = TAIPEI_NOW.date()
# Preserve the original previous-day gate for every non-official-TWSE source.
CUTOFF = TODAY - dt.timedelta(days=1)
US_KEYS = ("sp500", "nasdaq", "sox")
US_WINDOW_DAYS = 30
# NYSE existing published calendar and Nasdaq 2026/2027 cash-market calendar.
# Unknown year/exceptional closure is not inferred from weekdays.
US_CALENDAR_YEARS = {2026, 2027}

def completed_us_cutoff(now):
    if now.tzinfo is None:
        raise ValueError("timezone required")
    local = now.astimezone(ZoneInfo("America/New_York"))
    # Regular close 16:00 ET; conservative 45-minute finality buffer,
    # including on early-close days. Never use extended-hours bars.
    return local.date() if local.time() >= dt.time(16,45) else local.date()-dt.timedelta(days=1)

US_CUTOFF = completed_us_cutoff(TAIPEI_NOW)

def expected_us_sessions(end):
    days = [end-dt.timedelta(days=i) for i in range(US_WINDOW_DAYS-1,-1,-1)]
    if any(d.year not in US_CALENDAR_YEARS for d in days):
        raise ValueError("US_CALENDAR_OUTSIDE_VERIFIED_RANGE")
    return [d.isoformat() for d in days if nyse_session(d) is not None]

def us_session_audit(archive, end):
    expected = expected_us_sessions(end)
    start = (end-dt.timedelta(days=US_WINDOW_DAYS-1)).isoformat()
    result = {}
    for key in US_KEYS:
        seen = set(archive.get(key, {}))
        missing = [d for d in expected if d not in seen]
        unexpected = sorted(d for d in seen if start <= d <= end.isoformat() and d not in expected)
        result[key] = {"expected_last":expected[-1], "actual_last":max(seen,default=None),
                       "missing":missing, "unexpected":unexpected,
                       "status":"WARN" if missing or unexpected else "PASS"}
    return result

def recent_us_gaps(key):
    return us_session_audit(ARCHIVE,min(CUTOFF,US_CUTOFF))[key]["missing"]

def check_us_archive():
    obj = json.loads(DEST.read_text(encoding="utf-8"))
    archive = {k:{r["date"] for r in v["rows"]} for k,v in obj["series"].items()}
    audit = us_session_audit(archive,min(CUTOFF,US_CUTOFF))
    print("US_SESSION_COMPLETENESS",json.dumps(audit,sort_keys=True),flush=True)
    return all(v["status"]=="PASS" for v in audit.values())

def official_taiwan_cutoff(now):
    local = now.astimezone(ZoneInfo("Asia/Taipei"))
    return local.date() if local.hour >= 17 else local.date() - dt.timedelta(days=1)

TAIEX_CUTOFF = official_taiwan_cutoff(TAIPEI_NOW)
MIN_DAYS = 240
TWSE_URL = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"
TWSE_URL_LEGACY = "https://www.twse.com.tw/indicesReport/MI_5MINS_HIST"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/"
SERIES = {
    "taiex": {"label": "Taiwan Stock Exchange Capitalization Weighted Stock Index", "symbol": "TAIEX", "unit": "index points"},
    "sp500": {"label": "S&P 500 Index", "symbol": "^GSPC", "unit": "index points"},
    "nasdaq": {"label": "Nasdaq Composite Index", "symbol": "^IXIC", "unit": "index points"},
    "sox": {"label": "PHLX Semiconductor Index", "symbol": "^SOX", "unit": "index points"},
}
ADDITIONAL_INDICES = {"nasdaq": "YAHOO_IXIC", "sox": "YAHOO_SOX"}
NASDAQ_INDICES = {"nasdaq": "COMP", "sox": "SOX"}
SOURCE_REGISTRY = {
    "TWSE": {"name": "Taiwan Stock Exchange MI_5MINS_HIST official TAIEX OHLC", "url": TWSE_URL},
    "YAHOO_TWII": {"name": "Yahoo Finance ^TWII TAIEX index OHLC fallback", "url": "https://finance.yahoo.com/quote/%5ETWII/history/"},
    "YAHOO_GSPC": {"name": "Yahoo Finance ^GSPC S&P 500 index OHLC", "url": "https://finance.yahoo.com/quote/%5EGSPC/history/"},
    "YAHOO_IXIC": {"name": "Yahoo Finance ^IXIC Nasdaq Composite index OHLC", "url": "https://finance.yahoo.com/quote/%5EIXIC/history/"},
    "YAHOO_SOX": {"name": "Yahoo Finance ^SOX PHLX Semiconductor index OHLC", "url": "https://finance.yahoo.com/quote/%5ESOX/history/"},
    "NASDAQ_COMP": {"name": "Nasdaq Composite index daily OHLC", "url": "https://www.nasdaq.com/market-activity/index/comp/historical"},
    "NASDAQ_SOX": {"name": "Nasdaq PHLX Semiconductor index daily OHLC", "url": "https://www.nasdaq.com/market-activity/index/sox/historical"},
    "STOOQ_SPX": {"name": "Stooq ^SPX S&P 500 cash index OHLC fallback (not SPY)", "url": "https://stooq.com/q/d/?s=%5Espx&i=d"},
    "GITHUB_SPX_DATASET": {"name": "Public S&P 500 index OHLC historical dataset by jingerzz, based on Stooq ^SPX and Yahoo ^SPX (baseline only)", "url": "https://github.com/jingerzz/historical-index-api/tree/main/data/sp500"},
    "CBOE_SPX": {"name": "Cboe official SPX cash-index delayed historical daily OHLC", "url": "https://cdn.cboe.com/api/global/delayed_quotes/charts/historical/_SPX.json"}
}
ARCHIVE = {k: {} for k in SERIES}
ERRORS = []
FETCHED = {}
def get_json(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36",
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity"
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body=r.read(10_000_000)
    return json.loads(body.decode("utf-8-sig"))

def date_of(v, cutoff=None):
    if not isinstance(v, str):
        return None
    v=v.strip()
    try:
        if re.fullmatch(r"\d{2,3}/\d{1,2}/\d{1,2}",v):
            y,m,d=map(int,v.split("/"))
            result=dt.date(y+1911,m,d)
        elif re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}",v):
            y,m,d=map(int,v.split("/"))
            result=dt.date(y,m,d)
        else:
            result=dt.date.fromisoformat(v[:10])
        return result if result<=(CUTOFF if cutoff is None else cutoff) else None
    except (ValueError,TypeError):
        return None

def parsed_float(v):
    return float(str(v).replace(",","").strip())

def save_record(key,date,op,hi,lo,cl,source,existing=False):
    cutoff = TAIEX_CUTOFF if key=="taiex" and source=="TWSE" else (min(CUTOFF,US_CUTOFF) if key in US_KEYS else CUTOFF)
    d=date if isinstance(date,dt.date) else date_of(date,cutoff)
    if d is None or d>cutoff:
        return False
    if not existing and key in US_KEYS and d.year in US_CALENDAR_YEARS and nyse_session(d) is None:
        return False
    try:
        op,hi,lo,cl=(parsed_float(v) for v in (op,hi,lo,cl))
    except (ValueError,TypeError,OverflowError):
        return False
    vals=(op,hi,lo,cl)
    if not all(math.isfinite(v) and 100<=v<=200000 for v in vals):
        return False
    # reject corrupt candles; small floating-point tolerance for quote feeds
    if hi+0.00001<max(op,cl,lo) or lo-0.00001>min(op,cl,hi):
        return False
    date_key=d.isoformat()
    row={"date":date_key, "open":round(op,4),"high":round(hi,4),"low":round(lo,4),"close":round(cl,4),"source":source}
    old=ARCHIVE[key].get(date_key)
    # Incremental US gap repair never revises an existing archived bar.
    if old and key in US_KEYS:
        return all(old[k]==row[k] for k in ('open','high','low','close'))
    # Prefer the official TWSE value, then the existing verified row.
    if old and old["source"]=="TWSE" and source!="TWSE":
        return False
    if old and old["source"]=="CBOE_SPX" and source!="CBOE_SPX":
        return False
    if old and old["source"]!=source and source not in ("TWSE","CBOE_SPX","YAHOO_GSPC"):
        return False
    ARCHIVE[key][date_key]=row
    return True

def load_previous():
    if not DEST.exists():
        return
    obj=json.loads(DEST.read_text(encoding="utf-8"))
    if obj.get("audience")!="public-index-ohlc" or obj.get("schemaVersion")!=1:
        raise ValueError("Existing OHLC archive schema mismatch: abort without overwriting!")
    for key in SERIES:
        for row in obj.get("series",{}).get(key,{}).get("rows",[]):
            if row.get("source") not in SOURCE_REGISTRY:
                raise ValueError("Unknown source in previously verified OHLC archive")
            if not save_record(key,row.get("date"),row.get("open"),row.get("high"),row.get("low"),row.get("close"),row["source"],existing=True):
                raise ValueError("Existing archive row invalid or conflicting; preserve archive: "+str(row.get("date")))
    print("PREVIOUS", {k:len(v) for k,v in ARCHIVE.items()},flush=True)

def month_start(year,month):
    return dt.date(year+(month-1)//12,(month-1)%12+1,1)

def field_index(fields,term):
    norm=lambda v: re.sub(r"[\s　()（）]", "",str(v))
    target=norm(term)
    return next((i for i,x in enumerate(fields) if target in norm(x)),None)

def fetch_twse_month(year,month):
    date=f"{year}{month:02d}01"
    failures=[]
    for base in (TWSE_URL,TWSE_URL_LEGACY):
        url=f"{base}?date={date}&response=json"
        try:
            doc=get_json(url,timeout=19)
            fields=doc.get("fields") or []
            data=doc.get("data") or []
            if not fields or not isinstance(data,list):
                raise ValueError("No indexed TWSE monthly data")
            indices=[field_index(fields,x) for x in ("日期","開盤指數","最高指數","最低指數","收盤指數")]
            if any(i is None for i in indices):
                raise ValueError(f"TWSE OHLC headers not found: {fields}")
            count=0
            for line in data:
                if not isinstance(line,list) or len(line)<=max(indices):
                    continue
                day=date_of(line[indices[0]],TAIEX_CUTOFF)
                if day and save_record("taiex",day,*[line[i] for i in indices[1:]],"TWSE"):
                    count+=1
            if count:
                return count
            raise ValueError("No valid complete official TAIEX OHLC rows")
        except Exception as exc:
            failures.append(str(exc)[:115])
    raise ValueError(f"TWSE {date}: "+"; ".join(failures))

def fetch_twse():
    # The initial fetch reaches significantly beyond the 1,000-session goal;
    # subsequent runs request the most recent 2 months, not all history again.
    backfill=(not DEST.exists()) or len(ARCHIVE["taiex"])<1000
    months=55 if backfill else 2
    total=0
    for i in range(months):
        target=month_start(TODAY.year,TODAY.month-i)
        try:
            total+=fetch_twse_month(target.year,target.month)
        except Exception as exc:
            ERRORS.append(str(exc)[:200])
            if i<2 or backfill: print("WARN",str(exc)[:200],flush=True)
        time.sleep(.16)
    print("TWSE",total,"valid rows across",months,"months",flush=True)
    FETCHED["TWSE"]=total
    return total

def recent_sp500_weekday_gaps():
    # Compatibility name; now exchange-session aware, not a weekday proxy.
    return recent_us_gaps("sp500")

def fetch_yahoo(symbol,key,source):
    # Fetch five years for the 1,000-session collection target.
    # Every future refresh merges new and revised rows without trimming old dates.
    backfill=(not DEST.exists()) or len(ARCHIVE[key])<1000
    query="range=5y" if backfill else "range=3mo"
    last_error=None
    best_count=0
    hosts=("query1.finance.yahoo.com","query2.finance.yahoo.com")
    requests=[(host,query) for host in hosts]
    if key in US_KEYS and recent_us_gaps(key):
        ny=ZoneInfo("America/New_York")
        p1=int(dt.datetime.combine(min(CUTOFF,US_CUTOFF)-dt.timedelta(days=US_WINDOW_DAYS-1),dt.time.min,tzinfo=ny).timestamp())
        p2=int(dt.datetime.combine(CUTOFF+dt.timedelta(days=1),dt.time.min,tzinfo=ny).timestamp())
        requests.extend((host,f"period1={p1}&period2={p2}") for host in hosts)
    for host,request_query in requests:
        url=f"https://{host}/v8/finance/chart/{urllib.parse.quote(symbol,safe='')}?interval=1d&{request_query}"
        try:
            root=get_json(url)
            chart=root["chart"]
            if chart.get("error"):
                raise ValueError(str(chart["error"]))
            item=chart["result"][0]
            if key in US_KEYS:
                meta=item.get("meta",{})
                if (meta.get("symbol"),meta.get("instrumentType"),meta.get("exchangeTimezoneName")) != (symbol,"INDEX","America/New_York"):
                    raise ValueError(f"Unexpected Yahoo index identity for {symbol}")
            times=item.get("timestamp") or []
            quote=item["indicators"]["quote"][0]
            tz=ZoneInfo("Asia/Taipei" if key=="taiex" else "America/New_York")
            count=0
            for i,ts in enumerate(times):
                try:
                    date=dt.datetime.fromtimestamp(int(ts),tz=tz).date()
                    if save_record(key,date,quote["open"][i],quote["high"][i],quote["low"][i],quote["close"][i],source):
                        count+=1
                except (ValueError,IndexError,TypeError,KeyError):
                    continue
            best_count=max(best_count,count)
            if count>=2 or (count==1 and key in US_KEYS and not recent_us_gaps(key)):
                FETCHED[source]=best_count
                gaps=recent_us_gaps(key) if key in US_KEYS else []
                print("YAHOO",symbol,count,"valid",host,request_query,
                      "last",max(ARCHIVE[key],default="none"),
                      "missing sessions",gaps,flush=True)
                if not gaps:
                    return best_count
                last_error=ValueError(f"Yahoo {symbol} still has missing completed sessions: {gaps}")
            else:
                last_error=ValueError(f"Yahoo {symbol} only {count} valid OHLC")
        except Exception as exc:
            last_error=exc
    ERRORS.append(f"{symbol}: "+str(last_error)[:220])
    print("WARN",symbol,str(last_error)[:220],flush=True)
    FETCHED[source]=best_count
    return best_count

def fetch_nasdaq(key):
    symbol=NASDAQ_INDICES[key]
    source="NASDAQ_"+symbol
    age=1830 if len(ARCHIVE[key])<1000 else 35
    params=urllib.parse.urlencode({
        "assetclass":"index", "fromdate":(CUTOFF-dt.timedelta(days=age)).isoformat(),
        "todate":CUTOFF.isoformat(), "limit":1600,
    })
    url=f"https://api.nasdaq.com/api/quote/{symbol}/historical?{params}"
    try:
        response=get_json(url,timeout=12)
        data=response["data"]
        rows=data["tradesTable"]["rows"]
        if data.get("symbol")!=symbol or data.get("totalRecords")!=len(rows):
            raise ValueError("Unexpected Nasdaq symbol or incomplete response")
        count=0
        for row in rows:
            try:
                day=dt.datetime.strptime(row["date"],"%m/%d/%Y").date()
                if save_record(key,day,*[row[field] for field in ("open","high","low","close")],source):
                    count+=1
            except (ValueError,TypeError,KeyError):
                continue
        if not count:
            raise ValueError("No valid completed trading-session OHLC")
        FETCHED[source]=count
        print("NASDAQ",symbol,count,"valid sessions, last",max(ARCHIVE[key]),flush=True)
        return count
    except Exception as exc:
        ERRORS.append(source+": "+str(exc)[:160])
        print("WARN",source,str(exc)[:160],flush=True)
        return 0

def fetch_stooq_spx():
    """Best-effort backup for true cash S&P 500, never ETFs."""
    d1=(CUTOFF-dt.timedelta(days=900 if len(ARCHIVE["sp500"])<1000 else US_WINDOW_DAYS)).strftime("%Y%m%d")
    d2=CUTOFF.strftime("%Y%m%d")
    url="https://stooq.com/q/d/l/?s=%5Espx&i=d&d1="+d1+"&d2="+d2
    req=urllib.request.Request(url,headers={"User-Agent":"Mozilla/5.0","Accept":"text/csv,text/plain"})
    try:
        with urllib.request.urlopen(req,timeout=28) as response:
            txt=response.read(3_000_000).decode("utf-8-sig")
        count=0
        for row in csv.DictReader(io.StringIO(txt)):
            try:
                if save_record("sp500",row.get("Date"),row.get("Open"),row.get("High"),row.get("Low"),row.get("Close"),"STOOQ_SPX"):
                    count+=1
            except (ValueError,TypeError):
                continue
        FETCHED["STOOQ_SPX"]=count
        print("STOOQ_SPX",count,"valid cash S&P 500 sessions",flush=True)
        return count
    except Exception as exc:
        ERRORS.append("Stooq ^SPX: "+str(exc)[:190])
        print("WARN Stooq",str(exc)[:190],flush=True)
        return 0

def fetch_cboe_spx():
    """Cboe index-level historical SPX cash index OHLC (not SPX options or ETFs)."""
    source="CBOE_SPX"
    try:
        payload=get_json(SOURCE_REGISTRY[source]["url"],timeout=30)
        entries=payload.get("data") if isinstance(payload,dict) else None
        if not isinstance(entries,list):
            raise ValueError("Unexpected Cboe historical daily SPX schema; refusing inferred data")
        count=0
        for row in entries:
            if not isinstance(row,dict):
                continue
            date=row.get("date")
            if save_record("sp500",date,row.get("open"),row.get("high"),row.get("low"),row.get("close"),source):
                count+=1
        if count<1:
            raise ValueError("No valid Cboe daily SPX index OHLC entries")
        FETCHED[source]=count
        print("CBOE_SPX",count,"daily cash-index OHLC, last",
              max(ARCHIVE["sp500"]) if ARCHIVE["sp500"] else "none",flush=True)
        return count
    except Exception as exc:
        ERRORS.append("CBOE_SPX: "+str(exc)[:190])
        print("WARN CBOE_SPX",str(exc)[:190],flush=True)
        FETCHED[source]=0
        return 0

def fetch_public_sp500_duckdb():
    """Transparent archival S&P 500 cash-index baseline, only if live daily sources fail.

    Dataset: https://github.com/jingerzz/historical-index-api
    This is a historical baseline, NOT falsely marketed as an up-to-date feed.
    Its newest date is checked and reported separately.
    """
    if len(ARCHIVE["sp500"])>=MIN_DAYS:
        return 0
    try:
        import duckdb
        url="https://raw.githubusercontent.com/jingerzz/historical-index-api/main/data/sp500/data.duckdb"
        req=urllib.request.Request(url,headers={"User-Agent":"JenbaoPublicMarketHistory/2.0"})
        with urllib.request.urlopen(req,timeout=35) as f:
            raw=f.read(8_000_000)
        if len(raw)<100_000:
            raise ValueError("Public S&P 500 index archive too small or missing")
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            target=pathlib.Path(d)/"sp500.duckdb"
            target.write_bytes(raw)
            connection=duckdb.connect(str(target),read_only=True)
            try:
                rows=connection.execute(
                    "select date, open, high, low, close from indicators "
                    "where date >= DATE '2024-01-01' order by date"
                ).fetchall()
            finally:
                connection.close()
        count=0
        for date,op,hi,lo,cl in rows:
            if save_record("sp500",date,op,hi,lo,cl,"GITHUB_SPX_DATASET"):
                count+=1
        FETCHED["GITHUB_SPX_DATASET"]=count
        print("GITHUB_SPX_DATASET",count,"baseline sessions, last",
              max(ARCHIVE["sp500"]) if ARCHIVE["sp500"] else "none",flush=True)
        return count
    except Exception as exc:
        ERRORS.append("S&P 500 public archive: "+str(exc)[:220])
        print("WARN public S&P 500 archive",str(exc)[:220],flush=True)
        return 0

def finish():
    obj={"schemaVersion":1,"audience":"public-index-ohlc",
         "generatedAt":dt.datetime.now(dt.timezone.utc).isoformat(),
         "cutoff":max(CUTOFF,TAIEX_CUTOFF).isoformat(),"retention":"permanent-no-date-limit",
         "minimumTradingSessions":MIN_DAYS,
         "sourceRegistry":SOURCE_REGISTRY,
         "series":{}}
    for key,meta in SERIES.items():
        rows=sorted(ARCHIVE[key].values(),key=lambda r:r["date"])
        if len(rows)<MIN_DAYS:
            if key in ADDITIONAL_INDICES:
                ERRORS.append(f"{key}: {len(rows)} sessions; waiting for {MIN_DAYS} complete OHLC rows")
                continue
            raise ValueError(f"{key} only {len(rows)} verified complete OHLC trading days; need {MIN_DAYS}; archive NOT overwritten")
        obj["series"][key]={**meta,"count":len(rows),"first":rows[0]["date"],"last":rows[-1]["date"],"rows":rows}
    if DEST.exists():
        previous=json.loads(DEST.read_text(encoding="utf-8"))
        if previous.get("series")==obj["series"] and previous.get("sourceRegistry")==obj["sourceRegistry"]:
            print("OHLC_NO_MATERIAL_CHANGE",flush=True)
            return
    tmp=DEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    os.replace(tmp,DEST)
    print("OHLC_RESULT",json.dumps({k:{"count":v["count"],"first":v["first"],"last":v["last"]} for k,v in obj["series"].items()},ensure_ascii=False),flush=True)
    if ERRORS: print("OHLC_PARTIAL_WARNINGS",json.dumps(ERRORS[:10],ensure_ascii=False),flush=True)

def main():
    load_previous()
    fetch_twse()
    # Official TWSE OHLC is preferred. Fill uncovered dates from ^TWII
    # without overwriting any official observation.
    if len(ARCHIVE["taiex"])<1000:
        fetch_yahoo("^TWII","taiex","YAHOO_TWII")
    fetch_cboe_spx()
    # Unavailable Cboe observations can be augmented from Yahoo; official bars win.
    fetch_yahoo("^GSPC","sp500","YAHOO_GSPC")
    for key,source in ADDITIONAL_INDICES.items():
        count=fetch_nasdaq(key)
        if not count or len(ARCHIVE[key])<MIN_DAYS or recent_us_gaps(key):
            fetch_yahoo(SERIES[key]["symbol"],key,source)
    if len(ARCHIVE["sp500"])<1000 or recent_sp500_weekday_gaps():
        fetch_stooq_spx()
    if len(ARCHIVE["sp500"])<1000:
        fetch_public_sp500_duckdb()
    # Dated manual backfill, independently cross-checked against the published
    # Yahoo ^GSPC, Investing SPX and FT INX historical daily tables on 2026-11-25.
    # Never override a row supplied by the live collection above.
    # https://finance.yahoo.com/quote/%5EGSPC/history/
    # https://www.investing.com/indices/us-spx-500-historical-data
    # https://markets.ft.com/data/indices/tearsheet/historical?s=INX:IOM
    verified_backfill = [
        ("2026-11-23", 7227.41, 7295.60, 7152.66, 7237.17),
        ("2026-11-24", 7172.33, 7223.95, 7138.93, 7201.09),
        # Cross-checked 2026-12-01: Yahoo ^GSPC daily history, YCharts
        # ^SPX (Nov 25/27), ChartExchange SPX (Nov 30). Nov 26 NYSE closed.
        ("2026-11-25", 7060.33, 7199.31, 6970.11, 7182.78),
        ("2026-11-27", 7262.61, 7304.10, 7211.46, 7297.49),
        ("2026-11-30", 7328.27, 7372.70, 7304.94, 7344.73),
        # 2026-12-02: Yahoo ^GSPC and Stocknear ^SPX daily OHLC agree.
        # https://www.stocknear.com/index/%5ESPX/history
        ("2026-12-01", 7368.47, 7417.36, 7350.23, 7404.20),
    ]
    for date, op, hi, lo, cl in verified_backfill:
        if date not in ARCHIVE["sp500"] and date_of(date) is not None:
            if not save_record("sp500", date, op, hi, lo, cl, "YAHOO_GSPC"):
                raise ValueError("Verified SP500 backfill rejected: " + date)
            print("SP500 cross-checked historical backfill", date, op, hi, lo, cl, flush=True)
    gaps=recent_sp500_weekday_gaps()
    if gaps:
        print("WARN SP500 missing completed sessions (never inferred):",
              json.dumps(gaps),flush=True)
    finish()

def repair_us_gaps():
    # Existing hourly workflow: only fetch affected US series. No Taiwan or
    # full-history recollection. Partial verified increments may be retained;
    # report remaining dates explicitly, never claim complete on a gap.
    load_previous()
    if recent_us_gaps("sp500"):
        fetch_cboe_spx()
        if recent_us_gaps("sp500"):
            fetch_yahoo("^GSPC","sp500","YAHOO_GSPC")
        if recent_us_gaps("sp500"):
            fetch_stooq_spx()
    for key, source in ADDITIONAL_INDICES.items():
        if recent_us_gaps(key):
            fetch_nasdaq(key)
            if recent_us_gaps(key):
                fetch_yahoo(SERIES[key]["symbol"],key,source)
    finish()
    return check_us_archive()

if __name__=="__main__":
    if sys.argv[1:]==["--check-us-sessions"]:
        sys.exit(0 if check_us_archive() else 2)
    elif sys.argv[1:]==["--repair-us-gaps"]:
        sys.exit(0 if repair_us_gaps() else 2)
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit("Unknown OHLC mode")

