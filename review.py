import csv, sqlite3, json, unicodedata, hashlib, os, collections, datetime, secrets, webbrowser
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

APP=Path(__file__).resolve().parent
OUT='reviewed.csv'
def check(ok):
    if not ok: raise ValueError('integrity')
def read(p):
    with p.open(encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))
def norm(s):return ''.join(unicodedata.normalize('NFKC',s).split())
def dump(p,items,keys=None):
    tmp=p.with_suffix(p.suffix+'.tmp')
    with tmp.open('w',encoding='utf-8-sig' if keys else 'utf8',newline='') as f:
        if keys:
            w=csv.DictWriter(f,fieldnames=keys)
            w.writeheader()
            w.writerows(items)
        else:json.dump(items,f,ensure_ascii=False,indent=2)
    os.replace(tmp,p)

def classify(rows):
    """Compare OCR outputs for triage only. Preserve both inputs verbatim."""
    ids = [r['record_id'] for r in rows]
    check(len(set(ids)) == len(ids) and all(ids))
    queue = []
    groups = collections.defaultdict(list)
    def context(i, page):
        if 0 <= i < len(rows) and rows[i]['page'] == page:
            r = rows[i]
            return dict(who=r['speaker'], time=r['time'], date=r['date'], text=r['text'])
    for i, r in enumerate(rows):
        if not r['text']:
            continue
        if not r['alternate']:
            reason = 'missing'
        elif norm(r['text']) != norm(r['alternate']):
            reason = 'different'
        elif r['flag'] == '1':
            reason = 'flagged'
        else:
            continue
        groups[reason].append(r['record_id'])
        page = r['page']
        queue.append(dict(id=r['record_id'], text=r['text'], who=r['speaker'],
                          date=r['date'], time=r['time'], file=r['source'],
                          page=page, loc=r['location'], before=context(i-1,page),
                          after=context(i+1,page)))
    if not queue:
        raise ValueError("No review candidates")
    return queue, groups

class Review:
    def __init__(self,root,source):
        self.rows=read(source)
        self.q,self.groups=classify(self.rows)
        root=root/hashlib.sha256(source.read_bytes()).hexdigest()
        if source.resolve()==(root/'corrected'/OUT).resolve():
            raise ValueError("Output would overwrite input")
        self.folder=root/'human-review'
        self.out=root/'corrected'/OUT
        for p in (self.folder,self.out.parent):p.mkdir(exist_ok=True,parents=True)
        dump(self.folder/'classification.json',self.groups)
        self.db=sqlite3.connect(self.folder/'human-review.sqlite3')
        self.db.row_factory=sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS revision_history(
        revision INTEGER PRIMARY KEY,record_id TEXT NOT NULL, original_text TEXT,corrected_text TEXT,
        speaker TEXT,date TEXT,time TEXT,source_file TEXT,source_locator TEXT,
        human_decision TEXT CHECK(human_decision IN ('correct','incorrect','pending')),reviewed_at TEXT);
        CREATE TABLE IF NOT EXISTS position(singleton INTEGER PRIMARY KEY CHECK(singleton=1),idx INTEGER,version INTEGER);
        INSERT OR IGNORE INTO position VALUES(1,0,0);
        CREATE VIEW IF NOT EXISTS answers AS SELECT * FROM revision_history WHERE revision IN
          (SELECT max(revision) FROM revision_history GROUP BY record_id);
        """)
        self.export()
    def state(self):
        i,v=self.db.execute('select idx,version from position').fetchone()
        a={r['record_id']:dict(r) for r in self.db.execute('select * from answers')}
        missing=[j for j,x in enumerate(self.q) if x['id'] not in a]
        pending=[j for j,x in enumerate(self.q) if a.get(x['id'],{}).get('human_decision')=='pending']
        return dict(i=i,v=v,n=len(self.q),done=len(a)-len(pending),pending=len(pending),item=self.q[i],
                    answer=a.get(self.q[i]['id']),remaining=missing+pending)
    def export(self):
        cur=self.db.execute('select * from revision_history order by revision')
        hist=[dict(r) for r in cur]
        a={r['record_id']:r for r in hist}
        def corrected():
            for row in self.rows:
                r=a.get(row['record_id'],{})
                d=r.get('human_decision','')
                yield dict(row,text=r['corrected_text'] if d=='incorrect' else row['text'],
                           human_decision=d,human_verified=int(d in ('correct','incorrect')),reviewed_at=r.get('reviewed_at',''))
        dump(self.out,corrected(),[*self.rows[0],'human_decision','human_verified','reviewed_at'])
        dump(self.folder/'correction-history.csv',hist,[x[0] for x in cur.description])
        s=self.state()
        dump(self.folder/'review-progress.json',dict(total=s['n'],verified=s['done'],remaining=s['n']-s['done'],pending=s['pending'],current=s['item']['id'],revision_count=len(hist)))
    def act(self,p):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            s=self.state();x=s['item'];i=s['i']
            check(p['id']==x['id'] and p['v']==s['v'])
            d=p.get('decision');t=p.get('text') if d=='incorrect' else None
            check(d in (None,'correct','pending','incorrect') and (d!='incorrect' or isinstance(t,str) and len(t)>0))
            a=s['answer'] or {}
            if d and (a.get('human_decision'),a.get('corrected_text'))!=(d,t):
                self.db.execute('insert into revision_history values(NULL,?,?,?,?,?,?,?,?,?,?)',
                    (x['id'],x['text'],t,x['who'],x['date'],x['time'],x['file'],x['loc'],d,datetime.datetime.now().astimezone().isoformat()))
            move=p['move']
            check(move in ('back','next','stay','open','jump'))
            if move=='next':
                check(d or a)
                if i+1<len(self.q):i+=1
                else:i=next((j for j in self.state()['remaining'] if j!=i),i)
            if move=='back':i=max(0,i-1)
            if move=='open':i=next((j for j in self.state()['remaining'] if j!=i),i)
            if move=='jump':
                i=p['target'];check(type(i)==int and 0<=i<len(self.q))
            self.db.execute('update position set idx=?,version=version+1',(i,))
        self.export()
        return self.state()

HOST='127.0.0.1:18420'
TOKEN=secrets.token_urlsafe(32)
class Web(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def send(self,status,body,kind='application/json'):
        data=body.encode('utf8')
        self.send_response(status)
        self.send_header('Content-Type',kind+'; charset=utf-8')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; form-action 'none'")
        self.send_header('X-Content-Type-Options','nosniff')
        self.end_headers();self.wfile.write(data)
    def do_GET(self):
        if self.headers.get('Host')!=HOST:return self.send(403,'{}')
        if self.path=='/':return self.send(200,(APP/'index.html').read_text('utf8').replace('__TOKEN__',TOKEN),'text/html')
        if self.path=='/state' and self.headers.get('X-Review')==TOKEN:
            return self.send(200,json.dumps(store.state()))
        self.send(404,'{}')
    def do_POST(self):
        if self.path!='/save' or self.headers.get('Host')!=HOST or self.headers.get('Origin')!='http://'+HOST or self.headers.get('X-Review')!=TOKEN:return self.send(403,'{}')
        try:
            n=int(self.headers['Content-Length']);check(0<n<1000000)
            result=store.act(json.loads(self.rfile.read(n)))
        except (ValueError,KeyError,TypeError):return self.send(409,'{}')
        except (OSError,sqlite3.Error):return self.send(503,'{}')
        self.send(200,json.dumps(result))

if __name__=='__main__':
    server=HTTPServer(('127.0.0.1',18420),Web)
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('source',type=Path,nargs='?',default=APP/'sample.csv')
    parser.add_argument('--open',action='store_true')
    args=parser.parse_args()
    store=Review(Path.home()/'.ocr-review',args.source)
    print('http://'+HOST,store.out,flush=True)
    if args.open:webbrowser.open('http://'+HOST+'/')
    server.serve_forever()
