#!/usr/bin/env python3
"""Append only source-verified TAIEX closes missing from the official OHLC archive.

Run in the existing hourly publication workflow, before summary generation.
No SP500 changes, no intraday aggregation, no new schedule. A source failure
retains prior OHLC and leaves a pending status for the summary generator.
"""
import argparse, datetime as dt, json, math, os, pathlib, re, tempfile
from urllib.request import Request, urlopen
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

TZ=ZoneInfo('Asia/Taipei')
URLS=('https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST','https://www.twse.com.tw/indicesReport/MI_5MINS_HIST')

def parse_date(s):
    p=str(s).strip().split('/')
    if len(p)==3:
        y,m,d=map(int,p)
        return dt.date(y+1911 if y<1911 else y,m,d).isoformat()
    return dt.date.fromisoformat(str(s)).isoformat()

def official_rows(payload):
    fields=[re.sub(r'[\s()（）]','',str(x)) for x in payload['fields']]
    ix=[next(i for i,f in enumerate(fields) if name in f) for name in ('日期','開盤指數','最高指數','最低指數','收盤指數')]
    out={}
    for line in payload['data']:
        day=parse_date(line[ix[0]])
        op,hi,lo,cl=(float(str(line[i]).replace(',','')) for i in ix[1:])
        if not all(math.isfinite(x) and 100<=x<=200000 for x in (op,hi,lo,cl)) or hi<max(op,cl,lo) or lo>min(op,cl,hi):
            raise ValueError('invalid OHLC '+day)
        row=dict(date=day,open=op,high=hi,low=lo,close=cl,source='TWSE')
        if day in out and out[day]!=row: raise ValueError('conflicting duplicate '+day)
        out[day]=row
    return out

class _ReportTables(HTMLParser):
    """Collect table cells only; never infer OHLC from prose or chart data."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables=[]; self.depth=0; self.table=None; self.row=None; self.cell=None
    def handle_starttag(self,tag,attrs):
        if tag=='table':
            self.depth+=1
            if self.depth==1:self.table=[]
        elif self.depth==1 and tag=='tr':self.row=[]
        elif self.depth==1 and self.row is not None and tag in ('th','td'):self.cell=[]
    def handle_data(self,data):
        if self.cell is not None and self.depth==1:self.cell.append(data)
    def handle_endtag(self,tag):
        if self.depth==1 and tag in ('th','td') and self.cell is not None:
            self.row.append(''.join(self.cell).strip());self.cell=None
        elif self.depth==1 and tag=='tr' and self.row is not None:
            self.table.append(self.row);self.row=None;self.cell=None
        elif tag=='table' and self.depth:
            self.depth-=1
            if self.depth==0:self.tables.append(self.table);self.table=None;self.row=None;self.cell=None

def html_rows(raw,month):
    """Accept exactly one matching five-column TWSE history table for requested month."""
    parser=_ReportTables();parser.feed(raw);parser.close()
    headers=['日期','開盤指數','最高指數','最低指數','收盤指數']
    matches=[]
    for table in parser.tables:
        for i,row in enumerate(table):
            if [re.sub(r'\s','',x) for x in row]==headers:
                matches.append({'fields':headers,'data':[r for r in table[i+1:] if any(r)]})
    if len(matches)!=1:raise ValueError('missing or ambiguous official OHLC table')
    rows=official_rows(matches[0])
    if not rows or any(d[:7]!=month for d in rows):raise ValueError('empty or wrong-month official HTML')
    return rows

def _read_url(url,accept):
    req=Request(url,headers={'User-Agent':'Mozilla/5.0','Accept':accept})
    with urlopen(req,timeout=19) as resp:
        raw=resp.read(5_000_001)
    if len(raw)>5_000_000:raise ValueError('response too large')
    return raw.decode('utf-8-sig')

def fetch_month(month,read=_read_url,now=None):
    errors=[]
    now=(now or dt.datetime.now(TZ)).astimezone(TZ)
    if not re.fullmatch(r'\d{4}-\d{2}',month):raise ValueError('invalid requested month')
    dt.date.fromisoformat(month+'-01')
    date=month.replace('-','')+'01'
    for base in URLS:
        try:
            rows=official_rows(json.loads(read(f'{base}?date={date}&response=json','application/json')))
            if rows and all(d[:7]==month for d in rows):return rows
            raise ValueError('empty or wrong-month official JSON')
        except Exception as exc:errors.append(type(exc).__name__+': '+str(exc)[:120])
    # The undated HTML report serves current month only. Never use it for older requests.
    urls=[f'{base}?date={date}&response=html' for base in URLS]
    if month==now.strftime('%Y-%m'):urls.append(URLS[1]+'?response=html')
    for url in urls:
        try:return html_rows(read(url,'text/html'),month)
        except Exception as exc:errors.append(type(exc).__name__+': '+str(exc)[:120])
    raise ValueError('; '.join(errors))

def plan(archive,history,now,fetch=fetch_month):
    now=now.astimezone(TZ)
    if archive.get('audience')!='public-index-ohlc' or archive.get('schemaVersion')!=1:raise ValueError('archive schema mismatch')
    series=archive['series']['taiex']; rows=series['rows']
    if not rows:raise ValueError('empty OHLC archive')
    last=rows[-1]['date']
    if series['last']!=last or series['count']!=len(rows):raise ValueError('archive metadata mismatch')
    known={}
    for r in history['rows']:
        if type(r.get('taiex')) in (float,int):
            if r['date'] in known:raise ValueError('duplicate history date')
            known[r['date']]=r['taiex']
    if last not in known or abs(rows[-1]['close']-known[last])>0.005:raise ValueError('archive/history overlap mismatch')
    maxday=(now.date() if now.hour>=17 else now.date()-dt.timedelta(days=1)).isoformat()
    pending=sorted(d for d in known if d>last)
    eligible=[d for d in pending if d<=maxday]
    receipt={'status':'NO_UPDATE','archive_before':last,'history_latest':max(known),'eligible':eligible,'appended':[],'pending':pending,'errors':[]}
    if not pending:return [],receipt
    receipt['status']='PENDING_OHLC'
    months={}; added=[]
    for day in eligible[:10]:
        month=day[:7]
        if month not in months:
            try:months[month]=fetch(month)
            except Exception as exc:
                receipt['errors'].append('SOURCE_UNAVAILABLE '+month+' '+str(exc)[:200]);break
        row=months[month].get(day)
        if row is None:
            receipt['errors'].append('OFFICIAL_ROW_NOT_AVAILABLE '+day);break
        if row.get('source')!='TWSE' or row.get('date')!=day or abs(row['close']-known[day])>0.005:
            receipt['errors'].append('CLOSE_OR_PROVENANCE_MISMATCH '+day);break
        added.append(row)
    receipt['appended']=[r['date'] for r in added]
    receipt['pending']=[d for d in pending if d not in receipt['appended']]
    receipt['status']='APPENDED' if added and not receipt['pending'] else 'PARTIAL' if added else 'PENDING_OHLC'
    return added,receipt

def apply(root,now,fetch=fetch_month):
    dest=root/'index-ohlc-history.json'; original=dest.read_bytes(); archive=json.loads(original); history=json.loads((root/'market-history.json').read_bytes())
    added,receipt=plan(archive,history,now,fetch)
    if not added:return receipt
    series=archive['series']['taiex'];series['rows'].extend(added);series['count']=len(series['rows']);series['last']=added[-1]['date']
    archive['cutoff']=max(archive['cutoff'],added[-1]['date']);archive['generatedAt']=now.astimezone(dt.timezone.utc).isoformat()
    # Compare-and-swap preflight; existing workflow Git push also rejects concurrent main changes.
    if dest.read_bytes()!=original:raise RuntimeError('OHLC_INPUT_CHANGED')
    fd,tmp=tempfile.mkstemp(prefix='.ohlc-',suffix='.tmp',dir=root)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:json.dump(archive,f,ensure_ascii=False,indent=2);f.write('\n')
        if dest.read_bytes()!=original:raise RuntimeError('OHLC_INPUT_CHANGED')
        os.replace(tmp,dest)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    return receipt

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--public-dir',type=pathlib.Path,default=pathlib.Path(__file__).resolve().parents[1]/'public');args=p.parse_args()
    print(json.dumps(apply(args.public_dir,dt.datetime.now(TZ)),ensure_ascii=False,sort_keys=True))
