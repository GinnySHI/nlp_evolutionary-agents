#!/usr/bin/env python3
"""Offline equipment lending application. Python standard library only."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlsplit


SEED_ITEMS = [
    ('CAM-01', 'Canon EOS Camera', 'Camera'),
    ('CAM-02', 'Sony Handycam', 'Camera'),
    ('MIC-01', 'Wireless Microphone', 'Microphone'),
    ('MIC-02', 'Vocal Microphone', 'Microphone'),
    ('PRJ-01', 'Classroom Projector', 'Projector'),
    ('PRJ-02', 'Portable Projector', 'Projector'),
    ('TRP-01', 'Camera Tripod', 'Accessory'),
    ('LGT-01', 'LED Light', 'Lighting'),
    ('REC-01', 'Audio Recorder', 'Audio'),
    ('SPK-01', 'Portable Speaker', 'Audio'),
]


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def day(value=None):
    if value is None:
        return date.today()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ApiError('Date must use YYYY-MM-DD.') from None


def member_name(value):
    if not isinstance(value, str):
        raise ApiError('Enter a member name.')
    name = ' '.join(value.split())
    if not name or len(name) > 80:
        raise ApiError('Member name must contain 1–80 characters.')
    return name


LOAN_SQL = '''SELECT l.id, l.item_id, i.name AS item_name, i.category,
    l.member, l.borrowed_on, l.due_on, l.returned_on
    FROM loans l JOIN items i ON i.id=l.item_id'''


class Store:
    def __init__(self, db_path):
        self.path = str(db_path)
        with sqlite3.connect(self.path, timeout=10) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS items (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'available'
                    CHECK(status IN ('available','borrowed','maintenance')));
                CREATE TABLE IF NOT EXISTS loans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id TEXT NOT NULL REFERENCES items(id),
                    member TEXT NOT NULL, member_key TEXT NOT NULL,
                    borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL, returned_on TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_loan_per_item
                    ON loans(item_id) WHERE returned_on IS NULL;
                CREATE INDEX IF NOT EXISTS member_active_loans
                    ON loans(member_key, returned_on);
            ''')
            conn.executemany('INSERT OR IGNORE INTO items(id,name,category) VALUES(?,?,?)', SEED_ITEMS)
        conn.close()

    @contextmanager
    def _db(self, write=False):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            if write:
                conn.execute('BEGIN IMMEDIATE')
            yield conn
            if write:
                conn.commit()
        except BaseException:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _item(conn, item_id):
        if not isinstance(item_id, str):
            raise ApiError('Choose an equipment item.')
        row = conn.execute('SELECT * FROM items WHERE id=?', (item_id,)).fetchone()
        if row is None:
            raise ApiError('Equipment item does not exist.', 404)
        return row

    @staticmethod
    def _loan_dict(row, today):
        data = dict(row)
        data['overdue'] = data['returned_on'] is None and data['due_on'] < today.isoformat()
        return data

    def list_items(self):
        with self._db() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM items ORDER BY id')]

    def loans(self, member=None, today=None, include_returned=False):
        current = day(today)
        filters, params = [], []
        if not include_returned:
            filters.append('l.returned_on IS NULL')
        if member is not None:
            filters.append('l.member_key=?')
            params.append(member_name(member).casefold())
        sql = LOAN_SQL + (' WHERE ' + ' AND '.join(filters) if filters else '')
        sql += ' ORDER BY l.due_on, l.id'
        with self._db() as conn:
            return [self._loan_dict(r, current) for r in conn.execute(sql, params)]

    def borrow(self, member, item_id, today=None):
        name, current = member_name(member), day(today)
        with self._db(write=True) as conn:
            item = self._item(conn, item_id)
            if item['status'] != 'available':
                raise ApiError('This item is under maintenance.' if item['status'] == 'maintenance'
                               else 'This item is already borrowed.', 409)
            held = conn.execute('SELECT COUNT(*) FROM loans WHERE member_key=? AND returned_on IS NULL',
                                (name.casefold(),)).fetchone()[0]
            if held >= 2:
                raise ApiError('A member may hold at most two items. Return one before borrowing again.', 409)
            cursor = conn.execute('INSERT INTO loans(item_id,member,member_key,borrowed_on,due_on) VALUES(?,?,?,?,?)',
                                  (item_id, name, name.casefold(), current.isoformat(),
                                   (current + timedelta(days=7)).isoformat()))
            conn.execute("UPDATE items SET status='borrowed' WHERE id=?", (item_id,))
            return self._loan_dict(conn.execute(LOAN_SQL + ' WHERE l.id=?', (cursor.lastrowid,)).fetchone(), current)

    def return_loan(self, loan_id, today=None):
        current = day(today)
        if isinstance(loan_id, bool) or not isinstance(loan_id, int) or loan_id <= 0:
            raise ApiError('Choose a valid loan.')
        with self._db(write=True) as conn:
            row = conn.execute(LOAN_SQL + ' WHERE l.id=?', (loan_id,)).fetchone()
            if row is None:
                raise ApiError('Loan does not exist.', 404)
            if row['returned_on'] is not None:
                raise ApiError('This loan has already been returned.', 409)
            if current.isoformat() < row['borrowed_on']:
                raise ApiError('Return date cannot be before the borrowing date.')
            conn.execute('UPDATE loans SET returned_on=? WHERE id=?', (current.isoformat(), loan_id))
            conn.execute("UPDATE items SET status='available' WHERE id=?", (row['item_id'],))
            return self._loan_dict(conn.execute(LOAN_SQL + ' WHERE l.id=?', (loan_id,)).fetchone(), current)

    def set_maintenance(self, item_id, enabled=True):
        if type(enabled) is not bool:
            raise ApiError('Maintenance setting must be true or false.')
        with self._db(write=True) as conn:
            item = self._item(conn, item_id)
            if item['status'] == 'borrowed':
                raise ApiError('Record the return before changing maintenance status.', 409)
            conn.execute('UPDATE items SET status=? WHERE id=?',
                         ('maintenance' if enabled else 'available', item_id))
            return dict(self._item(conn, item_id))


HTML_PAGE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Equipment Lending</title><style>
:root{font-family:system-ui,-apple-system,sans-serif;color:#16312f;background:#f3f5f2;line-height:1.5}
*{box-sizing:border-box}body{margin:0}header{background:#16312f;color:white;padding:24px max(20px,calc((100vw - 1100px)/2))}header p{color:#b7d4c7;margin:5px 0 0;font-size:13px}
h1{font-size:27px;margin:0}h2{font-size:19px;margin:0 0 12px}main{max-width:1140px;padding:22px 20px;margin:auto}
.toolbar,.stats{display:flex;gap:12px;flex-wrap:wrap;align-items:center}.toolbar{justify-content:space-between;margin-bottom:18px}.roles{display:flex;gap:6px}
button,input,select{font:inherit;padding:9px 12px;border-radius:7px;border:1px solid #becac2;background:white;color:#16312f}button{cursor:pointer}button.primary,button.active{background:#176b4f;color:white;border-color:#176b4f}button:disabled{opacity:.45;cursor:default}button:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid #b8d8c8;outline-offset:2px}
label{font-size:13px}input{margin-left:6px;max-width:220px}.card{background:white;border:1px solid #dbe2dc;border-radius:12px;padding:20px;margin-bottom:18px;overflow:auto}
.stats{margin-bottom:18px}.stat{background:#e3ece5;flex:1;min-width:135px;padding:14px 18px;border-radius:9px;font-size:12px}.stat strong{display:block;font-size:25px}.muted{color:#67766f;font-size:13px}.notice{padding:12px 16px;border-radius:7px;background:#e1f1e8;margin:0 0 18px;white-space:pre-wrap}.notice.error{background:#fce6e1;color:#8b2f20}
table{width:100%;border-collapse:collapse;font-size:13px}th{text-align:left;color:#6a7972;font-size:11px;letter-spacing:.06em;text-transform:uppercase}th,td{padding:11px 9px;border-bottom:1px solid #e6ebe7}td:first-child,th:first-child{padding-left:0}.badge{display:inline-block;border-radius:20px;padding:3px 9px;font-size:11px;background:#edf0ed;white-space:nowrap}.available{background:#e2f4e8;color:#176b4f}.borrowed{background:#fff1d3;color:#865a00}.maintenance,.overdue{background:#fde8e1;color:#9a3822}.table-title{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:12px}.table-title h2{margin:0}.small{padding:5px 10px;font-size:12px}footer{text-align:center;color:#6c7b74;font-size:12px;padding:4px 0 18px}[hidden]{display:none!important}@media(max-width:600px){header{padding:20px}.toolbar{align-items:flex-start;gap:16px}input{max-width:180px}table{min-width:590px}.stat{padding:11px;min-width:100px}.card{padding:16px}}
</style></head><body><header><h1>Equipment Lending</h1><p>Student society · 10 mock items · Seven-day loans · Maximum two items per member</p></header>
<main><div class="toolbar"><div class="roles"><button id="memberTab" class="active">Member</button><button id="managerTab">Manager</button></div><label id="nameLabel">Member name <input id="member" value="Demo Member" maxlength="80" autocomplete="off"></label><button id="refresh">Refresh</button></div>
<p class="muted">Offline local application. Member / Manager switches the demonstration view; no login or access control is provided.</p>
<div id="message" class="notice" role="status" hidden></div><div class="stats"><div class="stat">AVAILABLE<strong id="availableCount">—</strong></div><div class="stat">OUTSTANDING<strong id="loanCount">—</strong></div><div class="stat">OVERDUE<strong id="overdueCount">—</strong></div><div class="stat">MAINTENANCE<strong id="maintenanceCount">—</strong></div></div>
<section class="card"><div class="table-title"><h2>Equipment inventory</h2><label><input id="availableOnly" type="checkbox"> Available only</label></div><div id="items"></div></section>
<section class="card"><h2 id="loansTitle">My current loans</h2><p class="muted" id="loanHint">Select an available item to borrow. Returns are recorded by the society manager.</p><div id="loans"></div></section>
<footer>Records are saved in SQLite and remain after restart. Dates use this computer’s local calendar.</footer></main>
<script>
'use strict';
const $=id=>document.getElementById(id);let role='member',busy=false;
const node=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;};
function message(text,error=false){$('message').hidden=!text;$('message').textContent=text;$('message').className='notice'+(error?' error':'');}
async function api(path,body){const r=await fetch(path,body===undefined?{cache:'no-store'}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const data=await r.json();if(!r.ok)throw Error(data.error||'Request failed');return data;}
function table(headers){const t=node('table'),head=node('thead'),tr=node('tr');headers.forEach(x=>tr.append(node('th',x)));head.append(tr);t.append(head);const b=node('tbody');t.append(b);return [t,b];}
function button(text,handler,disabled=false){const b=node('button',text,'small');b.disabled=disabled||busy;b.onclick=handler;return b;}
async function act(path,data,success){if(busy)return;busy=true;document.querySelectorAll('button').forEach(b=>b.disabled=true);try{const result=await api(path,data);message(success(result));}catch(e){message(e.message,true);}finally{busy=false;await load();document.querySelectorAll('.roles button,#refresh').forEach(b=>b.disabled=false);}}
async function load(){try{const [inventory,allLoans]=await Promise.all([api('/api/items'),api('/api/loans')]);const items=inventory.items,loans=allLoans.loans;
$('availableCount').textContent=items.filter(i=>i.status==='available').length;$('maintenanceCount').textContent=items.filter(i=>i.status==='maintenance').length;$('loanCount').textContent=loans.length;$('overdueCount').textContent=loans.filter(l=>l.overdue).length;
const [it,ib]=table(['ID','Equipment','Category','Status','Action']);for(const item of items){if($('availableOnly').checked&&item.status!=='available')continue;const tr=node('tr');[item.id,item.name,item.category].forEach(x=>tr.append(node('td',x)));const status=node('td');status.append(node('span',item.status.replace('_',' '),'badge '+item.status));tr.append(status);const action=node('td');if(role==='member'){action.append(button(item.status==='available'?'Borrow for 7 days':'Unavailable',()=>act('/api/borrow',{member:$('member').value,item_id:item.id},r=>'Borrowed '+r.item_name+'. Return by '+r.due_on+'.'),item.status!=='available'||!$('member').value.trim()));}else{action.append(button(item.status==='maintenance'?'Mark available':item.status==='borrowed'?'Return first':'Set maintenance',()=>act('/api/maintenance',{item_id:item.id,enabled:item.status!=='maintenance'},r=>r.name+' is now '+r.status+'.'),item.status==='borrowed'));}tr.append(action);ib.append(tr);}if(!ib.children.length){const tr=node('tr'),td=node('td','No items match this filter.');td.colSpan=5;tr.append(td);ib.append(tr);}$('items').replaceChildren(it);
const member=$('member').value.trim().replace(/\s+/g,' ').toLocaleLowerCase();const visible=role==='manager'?loans:loans.filter(l=>l.member.toLocaleLowerCase()===member);$('loansTitle').textContent=role==='manager'?'Outstanding loans':'My current loans ('+visible.length+' / 2)';$('loanHint').textContent=role==='manager'?'Overdue means the due date is before today. Record a return to make the item available again.':'Select an available item to borrow. Returns are recorded by the society manager.';
if(!visible.length){$('loans').replaceChildren(node('p','No outstanding loans.','muted'));}else{const [lt,lb]=table(['Item','Member','Borrowed','Due','Status',...(role==='manager'?['Action']:[])]);for(const loan of visible){const tr=node('tr');[loan.item_id+' · '+loan.item_name,loan.member,loan.borrowed_on,loan.due_on].forEach(x=>tr.append(node('td',x)));const st=node('td');st.append(node('span',loan.overdue?'Overdue':'On loan','badge '+(loan.overdue?'overdue':'borrowed')));tr.append(st);if(role==='manager'){const td=node('td');td.append(button('Record return',()=>act('/api/return',{loan_id:loan.id},r=>r.item_name+' returned on '+r.returned_on+'.')));tr.append(td);}lb.append(tr);}$('loans').replaceChildren(lt);}
}catch(e){message('Cannot load records: '+e.message,true);}}
function setRole(next){role=next;$('memberTab').classList.toggle('active',role==='member');$('managerTab').classList.toggle('active',role==='manager');$('nameLabel').hidden=role!=='member';message('');load();}
$('memberTab').onclick=()=>setRole('member');$('managerTab').onclick=()=>setRole('manager');$('refresh').onclick=()=>load();$('availableOnly').onchange=()=>load();$('member').onchange=()=>load();load();
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    store = None

    def log_message(self, *_):
        pass

    def send(self, code, data, html=False):
        body = data.encode('utf-8') if html else json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/html; charset=utf-8' if html else 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self):
        parsed = urlsplit(self.path)
        if self.command == 'GET':
            if parsed.path == '/':
                return self.send(200, HTML_PAGE, html=True)
            if parsed.path == '/api/items':
                return self.send(200, {'items': self.store.list_items()})
            if parsed.path == '/api/loans':
                member = parse_qs(parsed.query).get('member', [None])[0]
                return self.send(200, {'loans': self.store.loans(member=member)})
            if parsed.path == '/api/health':
                return self.send(200, {'ok': True})
        if self.command == 'POST':
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise ApiError('Invalid request size.') from None
            if not 0 < length <= 16384:
                raise ApiError('Request must be 1–16384 bytes.')
            try:
                data = json.loads(self.rfile.read(length))
            except (ValueError, UnicodeError):
                raise ApiError('Send a valid JSON object.') from None
            if not isinstance(data, dict):
                raise ApiError('Send a JSON object.')
            if parsed.path == '/api/borrow':
                return self.send(201, self.store.borrow(data.get('member'), data.get('item_id')))
            if parsed.path == '/api/return':
                return self.send(200, self.store.return_loan(data.get('loan_id')))
            if parsed.path == '/api/maintenance':
                return self.send(200, self.store.set_maintenance(data.get('item_id'), data.get('enabled', True)))
        raise ApiError('Page or endpoint not found.', 404)

    def handle_request(self):
        try:
            self.dispatch()
        except ApiError as exc:
            self.send(exc.status, {'error': exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.send(500, {'error': 'Unable to process the request. Check the local database.'})

    do_GET = do_POST = handle_request


def build_server(db_path, host='127.0.0.1', port=0):
    store = Store(db_path)
    handler = type('EquipmentHandler', (Handler,), {'store': store})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server, store


def main():
    parser = argparse.ArgumentParser(description='Offline equipment lending system')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8770)
    parser.add_argument('--db', default=str(Path(__file__).with_name('lending.db')))
    args = parser.parse_args()
    server, store = build_server(args.db, args.host, args.port)
    print('Equipment Lending: http://%s:%s/' % (args.host, server.server_address[1]), flush=True)
    print('Persistent SQLite records: %s' % Path(store.path).resolve(), flush=True)
    print('Local demo role switch; no authentication. Ctrl+C stops the application.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
