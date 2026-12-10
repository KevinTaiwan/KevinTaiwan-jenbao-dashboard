#!/usr/bin/env python3
"""Collect current cash index daily OHLC independently of completed 5m bars."""
import datetime as dt
from concurrent.futures import ThreadPoolExecutor
import json
import pathlib
import sys
import urllib.parse

from collect_intraday_market import MARKETS, NY, UTC, market_on_date, number, read_json, session

PATH = pathlib.Path("public/us-intraday-daily.json")
KEYS = ("sp500", "nasdaq", "sox")
FIELDS = ("open", "high", "low", "close")
AUDIENCE = "public-us-intraday-daily"


def valid_quote(row, key, now):
    if set(row) != {"date", "symbol", "status", "lastCandleTime", *FIELDS}:
        return False
    if row["symbol"] != MARKETS[key]["symbol"] or row["status"] != "provisional":
        return False
    try:
        stamp = dt.datetime.fromisoformat(row["lastCandleTime"])
        local = stamp.astimezone(NY)
        market = market_on_date(MARKETS[key], local.date())
        values = [number(row[field]) for field in FIELDS]
        if any(type(row[field]) not in (int, float) for field in FIELDS):
            return False
        op, hi, lo, cl = values
        return (stamp.utcoffset() is not None and stamp <= now and market is not None
                and row["date"] == local.date().isoformat()
                and market["open"] <= local.time() < market["close"]
                and None not in values and 0 < lo <= min(op, cl) <= max(op, cl) <= hi)
    except (ValueError, TypeError, OverflowError):
        return False


def load_snapshot(now):
    doc = json.loads(PATH.read_text(encoding="utf-8"))
    if (set(doc) != {"schemaVersion", "audience", "generatedAt", "markets"}
            or doc["schemaVersion"] != 1 or doc["audience"] != AUDIENCE
            or not isinstance(doc["markets"], dict) or not doc["markets"]
            or any(k not in KEYS or not isinstance(row, dict) or not valid_quote(row, k, now)
                   for k, row in doc["markets"].items())):
        raise ValueError("Invalid public US daily quote snapshot")
    generated = dt.datetime.fromisoformat(doc["generatedAt"])
    if generated.utcoffset() is None or generated > now or any(
        dt.datetime.fromisoformat(r["lastCandleTime"]) > generated for r in doc["markets"].values()
    ):
        raise ValueError("Invalid public US daily quote generation time")
    return doc


def collect(key, now):
    local = now.astimezone(NY)
    market = market_on_date(MARKETS[key], local.date())
    if market is None or not session(market, now)[0]:
        return None
    symbol = market["symbol"]
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol, safe="") + "?interval=1d&range=1d&includePrePost=false")
    try:
        response = read_json(url)["chart"]
        if response.get("error") or len(response["result"]) != 1:
            raise ValueError("Yahoo chart response")
        payload = response["result"][0]
        meta = payload["meta"]
        if (meta.get("symbol"), meta.get("instrumentType"), meta.get("exchangeTimezoneName"),
                meta.get("dataGranularity")) != (symbol, "INDEX", "America/New_York", "1d"):
            raise ValueError("Yahoo cash index metadata mismatch")
        times = payload["timestamp"]
        if len(times) != 1 or type(meta.get("regularMarketTime")) is not int:
            raise ValueError("Missing independent day observation")
        observed = dt.datetime.fromtimestamp(meta["regularMarketTime"], UTC)
        indexed_date = dt.datetime.fromtimestamp(times[0], UTC).astimezone(NY).date()
        if indexed_date != local.date() or observed.astimezone(NY).date() != local.date():
            raise ValueError("Not the current cash session")
        quote = payload["indicators"]["quote"][0]
        # Yahoo's timestamp and official market time can differ slightly. The
        # session OHLC must agree with the independently timestamped last price.
        if abs(quote["close"][0] - meta["regularMarketPrice"]) > 0.02:
            raise ValueError("OHLC and observation timestamp are not aligned")
        row = {"date": local.date().isoformat(), "symbol": symbol, "status": "provisional",
               "lastCandleTime": observed.isoformat(timespec="seconds"),
               **{field: round(quote[field][0], 4) for field in FIELDS}}
        received = dt.datetime.now(UTC)
        if (received - observed).total_seconds() > 55 * 60 or not valid_quote(row, key, received):
            raise ValueError("Invalid or stale cash OHLC")
        print(key, row["lastCandleTime"], *(row[field] for field in FIELDS), flush=True)
        return row
    except Exception as error:
        print(key, type(error).__name__, str(error)[:140], file=sys.stderr, flush=True)
        return None


def main():
    now = dt.datetime.now(UTC)
    if "--validate" in sys.argv:
        load_snapshot(now)
        return
    previous = load_snapshot(now)["markets"] if PATH.is_file() else {}
    with ThreadPoolExecutor(max_workers=len(KEYS)) as pool:
        quotes = list(pool.map(lambda key: collect(key, now), KEYS))
    markets = dict(previous)
    for key, row in zip(KEYS, quotes):
        if row and row["lastCandleTime"] > previous.get(key, {}).get("lastCandleTime", ""):
            markets[key] = row
    if markets != previous:
        doc = {"schemaVersion": 1, "audience": AUDIENCE,
               "generatedAt": dt.datetime.now(UTC).isoformat(timespec="seconds"), "markets": markets}
        PATH.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
