"""Source metadata and monotone merge rules for official US nominal CMT rates."""
import datetime as dt
import json
import math
import hashlib
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

FRED_URL = "https://fred.stlouisfed.org/series/DGS10"
TREASURY_URL = "https://home.treasury.gov/api/rates/daily_treasury_yield_curve/current.json"
FRED_NAME = "FRED DGS10 daily observations"
TREASURY_NAME = "US Treasury Daily Treasury Par Yield Curve CMT"
COLUMNS = {"us1y":"1 Yr", "us2y":"2 Yr", "us3y":"3 Yr", "us5y":"5 Yr", "us10yYield":"10 Yr", "us30y":"30 Yr"}


def parse_treasury_current(raw, cutoff):
    doc = json.loads(raw)
    if (doc.get("schema_version"), doc.get("complete"), doc.get("rate_type"), doc.get("legacy_type")) != (
            1, True, "par_yield_curve", "daily_treasury_yield_curve"):
        raise ValueError("unexpected official Treasury nominal release")
    day = dt.date.fromisoformat(doc["effective_date"])
    published = dt.datetime.fromisoformat(doc["published_at"].replace("Z", "+00:00"))
    release_day = published.astimezone(ZoneInfo("America/New_York")).date()
    if (published.tzinfo is None or published > dt.datetime.now(dt.timezone.utc)
            or day.weekday() >= 5 or day > cutoff or release_day < day):
        raise ValueError("invalid Treasury observation or publication date")
    current = doc["current"]
    if dt.datetime.strptime(current["Date"], "%m/%d/%Y").date() != day:
        raise ValueError("Treasury row date differs from effective date")
    rates = {key:float(current[column]) for key,column in COLUMNS.items()}
    if any(not math.isfinite(value) or not 0 <= value <= 25 for value in rates.values()):
        raise ValueError("invalid nominal Treasury value")
    return day.isoformat(), doc["published_at"], rates


def stamp_latest_10y(stat, *, fred=None, treasury=None):
    day, value = stat.get("last"), stat.get("lastValue")
    previous = stat.pop("latestObservationSource", None)
    if day is None:
        return
    if fred is not None and fred.get(day) == value:
        source = {"name":FRED_NAME, "url":FRED_URL, "date":day, "value":value,
                  "fredStatus":"confirmed", "publishedAt":None}
    elif treasury and (treasury[0], treasury[2]["us10yYield"]) == (day, value):
        source = {"name":TREASURY_NAME, "url":TREASURY_URL, "date":day, "value":value,
                  "fredStatus":"pending", "publishedAt":treasury[1]}
    elif previous and (previous.get("date"), previous.get("value")) == (day, value):
        source = previous
    else:
        return
    stat["latestObservationSource"] = source
    stat["source"] = {k:source[k] for k in ("name", "url")}


def observed_10y(history):
    """Cross-check the actual last numeric row and its public metadata."""
    rows = [(r["date"],r["us10yYield"]) for r in history["rows"] if "us10yYield" in r]
    stat = history["stats"]["us10yYield"]
    if not rows or (stat["last"],stat["lastValue"],stat["count"]) != (*rows[-1],len(rows)):
        raise ValueError("inconsistent 10Y archive and stats")
    source = stat.get("latestObservationSource")
    if source is not None:
        if (not isinstance(source, dict) or set(source) != {"name","url","date","value","fredStatus","publishedAt"}
                or (source["date"],source["value"]) != rows[-1]):
            raise ValueError("invalid 10Y latest observation metadata")
        details = (source["name"],source["url"],source["fredStatus"])
        if details == (FRED_NAME,FRED_URL,"confirmed"):
            if source["publishedAt"] is not None:
                raise ValueError("unexpected FRED publication timestamp")
        elif details == (TREASURY_NAME,TREASURY_URL,"pending"):
            stamp = dt.datetime.fromisoformat(source["publishedAt"])
            day = dt.date.fromisoformat(source["date"])
            if stamp.tzinfo is None or stamp.astimezone(ZoneInfo("America/New_York")).date() < day:
                raise ValueError("invalid Treasury publication timestamp")
        else:
            raise ValueError("unexpected 10Y source")
    return rows[-1], source


def sync_10y(snapshot, history):
    (day, value), metadata = observed_10y(history)
    previous = next((v for v in snapshot["sources"] if v["label"].startswith("us10y ")), None)
    if previous and (previous.get("date", "") > day or
            (previous.get("date") == day and snapshot["market"].get("us10y") != value)):
        raise ValueError("refuse older or conflicting 10Y snapshot")
    snapshot["market"]["us10y"] = value
    name = "美國財政部 CMT，FRED 待發布" if metadata and metadata["fredStatus"] == "pending" else "FRED DGS10"
    item = {"label":"us10y 觀測日 "+day+"（"+name+"）",
            "date":day, "url":metadata["url"] if metadata else FRED_URL}
    return item


def validate_publish_10y(snapshot, history, upstream):
    (day, value), _ = observed_10y(history)
    (prior_day, prior_value), _ = observed_10y(upstream)
    sources = [v for v in snapshot["sources"] if v["label"].startswith("us10y ")]
    if len(sources) != 1 or sources[0]["date"] != day or snapshot["market"]["us10y"] != value:
        raise ValueError("10Y Pages snapshot/history mismatch")
    if day < prior_day or (day == prior_day and value != prior_value):
        raise ValueError("refuse to deploy an older or conflicting 10Y archive")
    return day, value


def apply_verified_seed(seed_path, root=Path("public")):
    from market_material_write import write_public_if_materially_changed
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    raw = seed["treasuryResponse"].encode()
    if (seed["schemaVersion"] != 1 or seed["fredDaily"] != FRED_URL or
            hashlib.sha256(raw).hexdigest() != seed["treasuryRawSha256"]):
        raise ValueError("invalid verified public CMT seed")
    cutoff = dt.datetime.now(ZoneInfo("Asia/Taipei")).date() - dt.timedelta(days=1)
    treasury = parse_treasury_current(raw, cutoff)
    treasury_day, _, rates = treasury
    fred = seed["fredRows"]
    if not 1 <= len(fred) <= 3:
        raise ValueError("unexpected FRED seed window")
    for day, values in fred.items():
        date = dt.date.fromisoformat(day)
        if (not 0 < (dt.date.fromisoformat(treasury_day)-date).days <= 7 or date.weekday() >= 5
                or set(values) != set(COLUMNS) or any(type(v) not in (float,int) or not 0<=v<=25 for v in values.values())):
            raise ValueError("invalid dated FRED seed observation")
    official = {**fred, treasury_day:rates}
    archive_path, snapshot_path, center_path = (root/n for n in (
        "market-history.json","market-data.json","market-center-history.json"))
    history, snapshot, center = (json.loads(path.read_text(encoding="utf-8")) for path in (
        archive_path, snapshot_path, center_path))
    rows = {r["date"]:r for r in history["rows"]}
    def preserve(target, key, value):
        if target.setdefault(key, value) != value:
            raise ValueError("verified CMT seed conflicts with retained observation "+key)
    for day, values in official.items():
        preserve(rows.setdefault(day, {"date":day}), "us10yYield", values["us10yYield"])
    history["rows"] = [rows[d] for d in sorted(rows)]
    dates = [r for r in history["rows"] if "us10yYield" in r]
    history["stats"]["us10yYield"].update(count=len(dates),first=dates[0]["date"],
        last=dates[-1]["date"],lastValue=dates[-1]["us10yYield"])
    stamp_latest_10y(history["stats"]["us10yYield"],
        fred={d:v["us10yYield"] for d,v in fred.items()},treasury=treasury)
    history["cutoff"] = max(history["cutoff"], treasury_day)
    source = sync_10y(snapshot,history)
    snapshot["sources"] = [v for v in snapshot["sources"] if not v["label"].startswith("us10y ")] + [source]
    snapshot["notes"] = [("us10y 實際觀測日 "+source["date"]+"；不保證等於首頁加權指數收盤日")
        if n.startswith("us10y 實際觀測日 ") else n for n in snapshot["notes"]]
    validate_publish_10y(snapshot,history,history)
    for key in set(COLUMNS)-{"us10yYield"}:
        observations = dict(center[key])
        for day, values in official.items():
            preserve(observations,day,values[key])
        center[key] = [[d, observations[d]] for d in sorted(observations)]
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    history["generatedAt"] = now
    snapshot["updatedAt"] = now
    write_public_if_materially_changed(archive_path,history,kind="market-history")
    write_public_if_materially_changed(snapshot_path,snapshot,kind="market-data")
    center_bytes = json.dumps(center,ensure_ascii=False,indent=2)+"\n"
    if center_path.read_text(encoding="utf-8") != center_bytes:
        temp = center_path.with_suffix(".json.tmp")
        temp.write_text(center_bytes,encoding="utf-8")
        temp.replace(center_path)
    print("VERIFIED_CMT_SEED",source["date"],snapshot["market"]["us10y"])


if __name__ == "__main__":
    apply_verified_seed(Path(sys.argv[1]))
