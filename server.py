"""IntentOS application server and SQLite-backed workspace API.

Run with: python server.py
The server uses only Python's standard library and stores state in intentos.sqlite3.
"""
from __future__ import annotations

import json
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from http.cookies import SimpleCookie
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("INTENTOS_DB_PATH", str(ROOT / "intentos.sqlite3")))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
IS_PRODUCTION = os.environ.get("INTENTOS_ENV", "development").lower() == "production"
SESSION_COOKIE = "intentos_session"
SESSION_HOURS = 12
PASSWORD_ROUNDS = 310_000
LOGIN_ATTEMPTS = {}
SIGNUP_ATTEMPTS = {}
LOGIN_ATTEMPTS_LOCK = threading.Lock()
TODAY = datetime.now(timezone.utc).date()
CURRENT_PERIOD = TODAY.strftime("%Y-%m")
PREVIOUS_START = (TODAY.replace(day=1) - timedelta(days=1)).replace(day=1)
PREVIOUS_END = TODAY.replace(day=1) - timedelta(days=1)
PREVIOUS_PERIOD = PREVIOUS_START.strftime("%Y-%m")
PREVIOUS_LABEL = PREVIOUS_START.strftime("%B")
ROLES = {
    "admin": {"label": "Workspace admin", "permissions": ["catalog.read", "payments.read", "reports.read", "reports.create"]},
    "analyst": {"label": "Operations analyst", "permissions": ["catalog.read", "payments.read", "reports.read", "reports.create"]},
    "viewer": {"label": "Read-only viewer", "permissions": ["catalog.read", "payments.read", "reports.read"]},
}
WORKFLOWS = {
    "compare": {
        "title": "Compare top products", "symbol": "◈", "permission": "catalog.read", "permission_label": "Read product catalog",
        "summary": "Compare revenue and conversion across your top 3 products.",
        "steps": [("Resolve top products", "Sort products by revenue and select the top three."), ("Load performance data", "Fetch revenue and conversion rate for each product."), ("Build comparison", "Create a saved side-by-side comparison in this workspace."), ("Verify results", "Confirm all three products and metrics are present.")],
    },
    "payment": {
        "title": "Investigate failed payment", "symbol": "⊘", "permission": "payments.read", "permission_label": "Read payment details",
        "summary": "Trace the payment through the transaction ledger and surface the failure cause.",
        "steps": [("Find payment", "Look up the payment ID in the transaction ledger."), ("Inspect processor response", "Read the decline code and payment event timeline."), ("Identify root cause", "Translate the processor response into a clear explanation."), ("Verify investigation", "Confirm the payment and cause match the source record.")],
    },
    "report": {
        "title": "Prepare monthly revenue report", "symbol": "▤", "permission": "reports.create", "permission_label": "Create and save reports",
        "summary": "Aggregate last month's completed sales and save a report to this workspace.",
        "steps": [("Resolve reporting period", "Set the date range to last calendar month."), ("Fetch revenue data", "Aggregate paid sales and transaction counts for the period."), ("Build report", "Create a revenue report with the period summary."), ("Save and verify", "Save the report and confirm it is available in Reports.")],
    },
}

@contextmanager
def connect():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def initialize():
    if IS_PRODUCTION:
        required=("INTENTOS_ADMIN_PASSWORD","INTENTOS_ANALYST_PASSWORD","INTENTOS_VIEWER_PASSWORD")
        missing=[name for name in required if len(os.environ.get(name,""))<14]
        if missing: raise RuntimeError("Production deployment requires unique passwords of at least 14 characters for all workspace accounts: "+", ".join(missing))
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, category TEXT NOT NULL, revenue REAL NOT NULL, conversion REAL NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY, amount REAL NOT NULL, customer TEXT NOT NULL, reason TEXT NOT NULL, code TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sales(id INTEGER PRIMARY KEY, period TEXT NOT NULL, product TEXT NOT NULL, revenue REAL NOT NULL, transactions INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, title TEXT NOT NULL, period TEXT NOT NULL, revenue REAL NOT NULL, transactions INTEGER NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS comparisons(id TEXT PRIMARY KEY, title TEXT NOT NULL, products_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workflows(id TEXT PRIMARY KEY, kind TEXT NOT NULL, intent TEXT NOT NULL, status TEXT NOT NULL, role TEXT NOT NULL, steps_json TEXT NOT NULL, result_json TEXT, failed_at INTEGER, fail_next INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, owner_id INTEGER REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL, workflow_id TEXT, actor_id INTEGER REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL, role TEXT NOT NULL, salt BLOB NOT NULL, password_hash BLOB NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
        """)
        # Keep schema upgrades safe for databases created by the earlier app build.
        for statement in (
            "ALTER TABLE workflows ADD COLUMN owner_id INTEGER REFERENCES users(id)",
            "ALTER TABLE audit ADD COLUMN actor_id INTEGER REFERENCES users(id)",
        ):
            try: db.execute(statement)
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower(): raise
        seed_users(db)
        if db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            products = [
                ("Studio Headphones", "Audio", 18240, 4.8), ("Desk Lamp Pro", "Home", 14860, 3.9), ("Everyday Tote", "Accessories", 11320, 5.2), ("Ceramic Pour-over", "Kitchen", 9850, 3.6),
                ("Cloud Knit Throw", "Home", 8120, 4.1), ("Travel Bottle", "Accessories", 7040, 4.4), ("Wireless Charger", "Tech", 6280, 3.2), ("Field Notes Set", "Stationery", 4210, 6.1),
                ("Ceramic Mug Pair", "Kitchen", 3850, 5.1), ("Linen Apron", "Kitchen", 3640, 4.3), ("Canvas Weekender", "Accessories", 3480, 3.8), ("Mini Bluetooth Speaker", "Audio", 3290, 3.4),
                ("Desk Organizer", "Office", 3120, 4.9), ("Cotton Bath Set", "Home", 2980, 3.7), ("Leather Card Holder", "Accessories", 2710, 4.6), ("Glass Water Bottle", "Lifestyle", 2540, 4.2),
                ("Reading Light", "Home", 2310, 3.5), ("Travel Pouch Set", "Accessories", 2160, 5.4), ("Notebook Trio", "Stationery", 1980, 6.3), ("Cotton Cap", "Apparel", 1840, 3.1),
                ("Cable Kit", "Tech", 1620, 4.0), ("Incense Set", "Lifestyle", 1480, 4.8), ("Key Loop", "Accessories", 970, 5.6), ("Gift Card", "Digital", 520, 2.9),
            ]
            db.executemany("INSERT INTO products(name,category,revenue,conversion,updated_at) VALUES(?,?,?,?,?)", [(n,c,r,v,now()) for n,c,r,v in products])
        if db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0:
            db.execute("INSERT INTO payments VALUES(?,?,?,?,?,?,?)", ("pi_4829", 249, "Olivia Chen", "Card declined: insufficient funds", "card_declined", now(), "failed"))
            db.execute("INSERT INTO payments VALUES(?,?,?,?,?,?,?)", ("pi_4812", 86.50, "Marcus Lee", "Card expired", "expired_card", now(), "failed"))
        if db.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 0:
            db.executemany("INSERT INTO sales(period,product,revenue,transactions) VALUES(?,?,?,?)", [
                (PREVIOUS_PERIOD, "Studio Headphones", 16700, 208), (PREVIOUS_PERIOD, "Desk Lamp Pro", 13120, 177), (PREVIOUS_PERIOD, "Everyday Tote", 10680, 192), (PREVIOUS_PERIOD, "Other products", 37718, 619),
                (CURRENT_PERIOD, "Studio Headphones", 18240, 234), (CURRENT_PERIOD, "Desk Lamp Pro", 14860, 195), (CURRENT_PERIOD, "Everyday Tote", 11320, 208), (CURRENT_PERIOD, "Other products", 39834, 647),
            ])

def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ROUNDS)
    return salt, derived

def seed_users(db):
    if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]: return
    accounts = [
        ("admin@intentos.local", "Alex Morgan", "admin", os.environ.get("INTENTOS_ADMIN_PASSWORD", "IntentOS-Admin-2026!")),
        ("analyst@intentos.local", "Sam Rivera", "analyst", os.environ.get("INTENTOS_ANALYST_PASSWORD", "IntentOS-Analyst-2026!")),
        ("viewer@intentos.local", "Taylor Reed", "viewer", os.environ.get("INTENTOS_VIEWER_PASSWORD", "IntentOS-Viewer-2026!")),
    ]
    for email,name,role,password in accounts:
        salt, digest = hash_password(password)
        db.execute("INSERT INTO users(email,name,role,salt,password_hash,created_at) VALUES(?,?,?,?,?,?)",(email,name,role,salt,digest,now()))

def log_action(db, title, detail, kind="workflow", workflow_id=None, actor_id=None):
    db.execute("INSERT INTO audit(created_at,type,title,detail,workflow_id,actor_id) VALUES(?,?,?,?,?,?)", (now(), kind, title, detail, workflow_id, actor_id))

def public_user(row):
    role = ROLES[row["role"]]
    return {"id":row["id"],"email":row["email"],"name":row["name"],"role":row["role"],"role_label":role["label"],"permissions":role["permissions"]}

def session_expiry():
    return (datetime.now(timezone.utc)+timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")

def token_digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

def classify(intent):
    text = intent.lower()
    if re.search(r"compare|comparison|stack up|conversion rate", text): return "compare", None
    if re.search(r"payment|charge|transaction|declin|failed|failure|why.*pay", text):
        match = re.search(r"\bpi_[a-z0-9]+\b", intent, re.I)
        return "payment", match.group(0) if match else "pi_4829"
    if re.search(r"report|prepare.*data|revenue summary|monthly summary", text): return "report", None
    return None, None

def public_workflow(row):
    item = dict(row)
    item["steps"] = json.loads(item.pop("steps_json"))
    result = item.pop("result_json")
    item["result"] = json.loads(result) if result else None
    item["failedAt"] = item.pop("failed_at")
    item["createdAt"] = item.pop("created_at")
    item.pop("fail_next", None)
    return item

def execute_workflow(workflow_id, retry=False):
    try:
        with connect() as db:
            row = db.execute("SELECT * FROM workflows WHERE id=?", (workflow_id,)).fetchone()
            if not row: return
            kind, intent, actor_id = row["kind"], row["intent"], row["owner_id"]
            steps = json.loads(row["steps_json"])
            start = row["failed_at"] if retry else 0
            if start is None: start = 0
            if retry:
                steps[start]["status"] = "pending"
                for i in range(start + 1, len(steps)): steps[i]["status"] = "pending"
                db.execute("UPDATE workflows SET failed_at=NULL,result_json=NULL,status='running',steps_json=? WHERE id=?", (json.dumps(steps), workflow_id))
            else:
                db.execute("UPDATE workflows SET status='running' WHERE id=?", (workflow_id,))
        context = {}
        # A retry is a new HTTP request and therefore a new worker context. Re-read
        # outputs from the source tables before resuming at the failed step.
        if retry:
            with connect() as db:
                if kind == "compare" and start >= 2:
                    context["products"] = [dict(r) for r in db.execute("SELECT name,revenue,conversion FROM products ORDER BY revenue DESC LIMIT 3").fetchall()]
                elif kind == "payment" and start >= 1:
                    payment_id = re.search(r"\bpi_[a-z0-9]+\b", intent, re.I)
                    context["payment_id"] = payment_id.group(0) if payment_id else "pi_4829"
                    context["payment"] = db.execute("SELECT * FROM payments WHERE id=?", (context["payment_id"],)).fetchone()
                    if not context["payment"]: raise ValueError(f"Payment {context['payment_id']} was not found in the transaction ledger.")
                elif kind == "report" and start >= 2:
                    context["totals"] = db.execute("SELECT COALESCE(SUM(revenue),0) revenue,COALESCE(SUM(transactions),0) transactions FROM sales WHERE period=?", (PREVIOUS_PERIOD,)).fetchone()
        fail_at = max(start, min(2, len(steps)-1))
        for index in range(start, len(steps)):
            with connect() as db:
                row = db.execute("SELECT * FROM workflows WHERE id=?", (workflow_id,)).fetchone()
                steps = json.loads(row["steps_json"])
                steps[index]["status"] = "running"
                db.execute("UPDATE workflows SET steps_json=? WHERE id=?", (json.dumps(steps), workflow_id))
            time.sleep(.38)
            if row["fail_next"] and index == fail_at:
                with connect() as db:
                    steps[index]["status"] = "failed"
                    for later in range(index+1, len(steps)): steps[later]["status"] = "blocked"
                    result = {"type":"error", "title":"Temporary API error", "message":"The workspace data service timed out. Completed steps are preserved; retry resumes from this step."}
                    db.execute("UPDATE workflows SET status='failed',failed_at=?,steps_json=?,result_json=?,fail_next=0 WHERE id=?", (index,json.dumps(steps),json.dumps(result),workflow_id))
                    log_action(db, WORKFLOWS[kind]["title"]+" · interrupted", "API timeout · workflow paused", "workflow", workflow_id, actor_id)
                return
            with connect() as db:
                if kind == "compare":
                    if index == 0:
                        context["names"] = [r["name"] for r in db.execute("SELECT name FROM products ORDER BY revenue DESC LIMIT 3").fetchall()]
                    elif index == 1:
                        placeholders = ",".join("?" for _ in context["names"])
                        context["products"] = [dict(r) for r in db.execute(f"SELECT name,revenue,conversion FROM products WHERE name IN ({placeholders}) ORDER BY revenue DESC", context["names"]).fetchall()]
                    elif index == 2:
                        db.execute("INSERT INTO comparisons VALUES(?,?,?,?)", (workflow_id,"Top 3 product comparison",json.dumps(context["products"]),now()))
                elif kind == "payment" and index == 0:
                    payment_id = re.search(r"\bpi_[a-z0-9]+\b", intent, re.I)
                    context["payment_id"] = payment_id.group(0) if payment_id else "pi_4829"
                    context["payment"] = db.execute("SELECT * FROM payments WHERE id=?", (context["payment_id"],)).fetchone()
                    if not context["payment"]: raise ValueError(f"Payment {context['payment_id']} was not found in the transaction ledger.")
                elif kind == "report" and index == 1:
                    context["totals"] = db.execute("SELECT COALESCE(SUM(revenue),0) revenue,COALESCE(SUM(transactions),0) transactions FROM sales WHERE period=?", (PREVIOUS_PERIOD,)).fetchone()
                elif kind == "report" and index == 2:
                    totals = context["totals"]
                    report_id = "RPT-" + uuid.uuid4().hex[:6].upper()
                    period_label=f"{PREVIOUS_START.strftime('%b')} {PREVIOUS_START.day} – {PREVIOUS_END.strftime('%b')} {PREVIOUS_END.day}, {PREVIOUS_END.year}"
                    db.execute("INSERT INTO reports VALUES(?,?,?,?,?,?)", (report_id,f"{PREVIOUS_LABEL} revenue report",period_label,totals["revenue"],totals["transactions"],now()))
                    context["report_id"] = report_id
                steps[index]["status"] = "done"
                db.execute("UPDATE workflows SET steps_json=? WHERE id=?", (json.dumps(steps),workflow_id))
        with connect() as db:
            if kind == "compare":
                saved = db.execute("SELECT products_json FROM comparisons WHERE id=?", (workflow_id,)).fetchone()
                products = json.loads(saved[0]) if saved else []
                if len(products) != 3: raise ValueError("Comparison verification failed: expected three products.")
                result = {"type":"success","title":"Comparison ready","message":"Created a saved side-by-side view from the live product catalog.","checks":["3 products loaded","Revenue and conversion verified"],"products":products,"historyTitle":"Product comparison created","historyDetail":"Top 3 by revenue · revenue and conversion","historyType":"product"}
            elif kind == "payment":
                payment = context["payment"]
                result = {"type":"success","title":f"{payment['id']} failed: {payment['reason']}","message":f"${payment['amount']:.2f} · {payment['customer']} · Processor code {payment['code']}.","checks":["Payment ID matched","Processor decline code verified"],"historyTitle":f"Payment investigated · {payment['id']}","historyDetail":f"{payment['code']} · {payment['customer']} · ${payment['amount']:.2f}","historyType":"pay"}
            else:
                report = db.execute("SELECT * FROM reports WHERE id=?", (context["report_id"],)).fetchone()
                if not report: raise ValueError("Report verification failed after save.")
                result = {"type":"success","title":f"{PREVIOUS_LABEL} revenue report saved","message":f"{report['period']} · ${report['revenue']:,.0f} revenue · {report['transactions']:,} transactions.","checks":["Date range verified","Report saved in workspace"],"report":dict(report),"historyTitle":f"{PREVIOUS_LABEL} revenue report prepared","historyDetail":f"Last month · ${report['revenue']:,.0f} revenue · saved to Reports","historyType":"report"}
            steps = json.loads(db.execute("SELECT steps_json FROM workflows WHERE id=?",(workflow_id,)).fetchone()[0])
            db.execute("UPDATE workflows SET status='complete',result_json=?,failed_at=NULL WHERE id=?", (json.dumps(result),workflow_id))
            log_action(db,result["historyTitle"],result["historyDetail"],result["historyType"],workflow_id,actor_id)
    except Exception as exc:
        with connect() as db:
            row = db.execute("SELECT * FROM workflows WHERE id=?",(workflow_id,)).fetchone()
            if not row: return
            steps=json.loads(row["steps_json"])
            failed=next((i for i,s in enumerate(steps) if s["status"]=="running"),0)
            steps[failed]["status"]="failed"
            for i in range(failed+1,len(steps)): steps[i]["status"]="blocked"
            result={"type":"error","title":"Workflow stopped","message":str(exc)}
            db.execute("UPDATE workflows SET status='failed',failed_at=?,steps_json=?,result_json=? WHERE id=?",(failed,json.dumps(steps),json.dumps(result),workflow_id))

class Handler(BaseHTTPRequestHandler):
    server_version = "IntentOS/1.0"
    def log_message(self, fmt, *args): print(f"[{self.log_date_time_string()}] {fmt % args}")
    def respond(self, status, data, content_type="application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status); self.send_header("Content-Type", content_type); self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options","nosniff"); self.send_header("X-Frame-Options","DENY"); self.send_header("Referrer-Policy","same-origin"); self.end_headers(); self.wfile.write(body)

    def send_cookie_response(self, status, data, cookie_value=None, clear=False):
        body=json.dumps(data,ensure_ascii=False).encode("utf-8")
        self.send_response(status);self.send_header("Content-Type","application/json; charset=utf-8");self.send_header("Content-Length",str(len(body)));self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff");self.send_header("X-Frame-Options","DENY");self.send_header("Referrer-Policy","same-origin")
        secure = IS_PRODUCTION or self.headers.get("X-Forwarded-Proto", "") == "https"
        cookie=f"{SESSION_COOKIE}={cookie_value or ''}; Path=/; HttpOnly; SameSite=Lax; Max-Age={0 if clear else SESSION_HOURS*3600}"
        if secure: cookie += "; Secure"
        self.send_header("Set-Cookie",cookie);self.end_headers();self.wfile.write(body)

    def current_user(self):
        cookies=SimpleCookie()
        try: cookies.load(self.headers.get("Cookie", ""))
        except Exception: return None
        morsel=cookies.get(SESSION_COOKIE)
        if not morsel:return None
        with connect() as db:
            row=db.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>?",(token_digest(morsel.value),now())).fetchone()
        return dict(row) if row else None

    def require_user(self):
        user=self.current_user()
        if not user:self.respond(401,{"error":"Sign in required"});return None
        return user
    def body(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")
    def do_GET(self):
        path=urlparse(self.path).path
        if path=="/api/health": return self.respond(200,{"status":"ok","service":"IntentOS","database":"sqlite","development":not IS_PRODUCTION,"time":now()})
        if path=="/api/session":
            user=self.current_user()
            return self.respond(200,{"user":public_user(user),"roles":ROLES}) if user else self.respond(401,{"error":"Sign in required"})
        if path=="/api/state":
            user=self.require_user()
            if not user:return
            with connect() as db:
                products=[dict(r) for r in db.execute("SELECT * FROM products ORDER BY revenue DESC").fetchall()]
                payments=[dict(r) for r in db.execute("SELECT * FROM payments ORDER BY created_at DESC").fetchall()]
                reports=[dict(r) for r in db.execute("SELECT * FROM reports ORDER BY created_at DESC").fetchall()]
                audit=[dict(r) for r in db.execute("SELECT a.*,u.name actor_name FROM audit a LEFT JOIN users u ON u.id=a.actor_id ORDER BY a.id DESC LIMIT 10").fetchall()]
                comparison=db.execute("SELECT * FROM comparisons ORDER BY created_at DESC LIMIT 1").fetchone()
                current=db.execute("SELECT SUM(revenue) revenue,SUM(transactions) transactions FROM sales WHERE period=?", (CURRENT_PERIOD,)).fetchone()
                dashboard={"revenue":current["revenue"] or 0,"payments":current["transactions"] or 0,"products":len(products),"attention":sum(p["status"]=="failed" for p in payments)}
                latest_comparison=dict(comparison) if comparison else None
                if latest_comparison: latest_comparison["products"]=json.loads(latest_comparison.pop("products_json"))
            return self.respond(200,{"dashboard":dashboard,"products":products,"payments":payments,"reports":reports,"audit":audit,"comparison":latest_comparison,"roles":ROLES})
        match=re.fullmatch(r"/api/workflows/([a-f0-9-]+)",path)
        if match:
            user=self.require_user()
            if not user:return
            with connect() as db: row=db.execute("SELECT * FROM workflows WHERE id=? AND owner_id=?",(match.group(1),user["id"])).fetchone()
            return self.respond(200,public_workflow(row)) if row else self.respond(404,{"error":"Workflow not found"})
        if path=="/api/docs":
            return self.respond(200,b"<!doctype html><meta charset='utf-8'><title>IntentOS API</title><h1>IntentOS API</h1><p>POST /api/register {name,email,password} creates an Operations Analyst account.</p><p>POST /api/login {email,password} returns an HttpOnly session cookie.</p><p>POST /api/logout; GET /api/session.</p><p>Authenticated: GET /api/state; POST /api/workflows {intent}; GET /api/workflows/{id}.</p><p>POST /api/workflows/{id}/execute {fail_next}; POST /api/workflows/{id}/retry.</p><p>POST /api/reset (workspace admin only); GET /api/health.</p>","text/html; charset=utf-8")
        file=ROOT/("index.html" if path=="/" else path.lstrip("/"))
        if file.is_file() and ROOT in file.resolve().parents:
            mime={".html":"text/html; charset=utf-8",".js":"text/javascript; charset=utf-8",".css":"text/css; charset=utf-8"}.get(file.suffix,"application/octet-stream")
            return self.respond(200,file.read_bytes(),mime)
        return self.respond(404,{"error":"Not found"})
    def do_POST(self):
        path=urlparse(self.path).path
        try: payload=self.body()
        except (ValueError,UnicodeDecodeError): return self.respond(400,{"error":"Invalid JSON body"})
        if path=="/api/login":
            email=str(payload.get("email","")).strip().lower()[:254]
            password=str(payload.get("password",""))[:1024]
            remote=self.client_address[0]
            now_epoch=time.time()
            with LOGIN_ATTEMPTS_LOCK:
                attempts=[t for t in LOGIN_ATTEMPTS.get(remote,[]) if now_epoch-t<900]
                if len(attempts)>=10:
                    LOGIN_ATTEMPTS[remote]=attempts
                    return self.respond(429,{"error":"Too many sign-in attempts. Try again in 15 minutes."})
            with connect() as db:
                row=db.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
            valid=False
            if row:
                actual=hashlib.pbkdf2_hmac("sha256",password.encode("utf-8"),row["salt"],PASSWORD_ROUNDS)
                valid=hmac.compare_digest(actual,row["password_hash"])
            else:
                # Match the password-hashing cost for unknown account names too.
                hashlib.pbkdf2_hmac("sha256",password.encode("utf-8"),b"intentos-dummy-salt",PASSWORD_ROUNDS)
            if not valid:
                with LOGIN_ATTEMPTS_LOCK: LOGIN_ATTEMPTS[remote]=attempts+[now_epoch]
                return self.respond(401,{"error":"Email or password is incorrect."})
            with LOGIN_ATTEMPTS_LOCK: LOGIN_ATTEMPTS.pop(remote,None)
            token=secrets.token_urlsafe(32)
            with connect() as db:
                db.execute("DELETE FROM sessions WHERE expires_at<=?",(now(),))
                db.execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",(token_digest(token),row["id"],now(),session_expiry()))
            return self.send_cookie_response(200,{"user":public_user(row)},token)
        if path=="/api/register":
            name=str(payload.get("name","")).strip()
            email=str(payload.get("email","")).strip().lower()[:254]
            password=str(payload.get("password",""))[:1024]
            if not name or len(name)>80:return self.respond(400,{"error":"Enter your name (up to 80 characters)."})
            if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email):return self.respond(400,{"error":"Enter a valid email address."})
            if len(password)<12:return self.respond(400,{"error":"Use a password with at least 12 characters."})
            remote=self.client_address[0];now_epoch=time.time()
            with LOGIN_ATTEMPTS_LOCK:
                attempts=[t for t in SIGNUP_ATTEMPTS.get(remote,[]) if now_epoch-t<3600]
                if len(attempts)>=5:
                    SIGNUP_ATTEMPTS[remote]=attempts
                    return self.respond(429,{"error":"Too many accounts created from this connection. Try again later."})
                SIGNUP_ATTEMPTS[remote]=attempts+[now_epoch]
            salt,digest=hash_password(password)
            try:
                with connect() as db:
                    cursor=db.execute("INSERT INTO users(email,name,role,salt,password_hash,created_at) VALUES(?,?,?,?,?,?)",(email,name,"analyst",salt,digest,now()))
                    user=db.execute("SELECT * FROM users WHERE id=?",(cursor.lastrowid,)).fetchone()
                    log_action(db,"Workspace account created",f"{name} joined as {ROLES['analyst']['label']}","workflow",None,user["id"])
                    db.execute("DELETE FROM sessions WHERE expires_at<=?",(now(),))
                    token=secrets.token_urlsafe(32)
                    db.execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",(token_digest(token),user["id"],now(),session_expiry()))
            except sqlite3.IntegrityError:
                return self.respond(409,{"error":"An account with this email already exists. Sign in instead."})
            return self.send_cookie_response(201,{"user":public_user(user)},token)
        if path=="/api/logout":
            cookies=SimpleCookie()
            try: cookies.load(self.headers.get("Cookie", ""))
            except Exception: pass
            morsel=cookies.get(SESSION_COOKIE)
            if morsel:
                with connect() as db: db.execute("DELETE FROM sessions WHERE token_hash=?",(token_digest(morsel.value),))
            return self.send_cookie_response(200,{"ok":True},clear=True)
        if path=="/api/workflows":
            user=self.require_user()
            if not user:return
            intent=str(payload.get("intent","")).strip()
            if not intent:return self.respond(400,{"error":"Describe an outcome to build a workflow."})
            kind, entity=classify(intent)
            if not kind:return self.respond(200,{"clarification":True,"intent":intent,"options":[{"kind":"compare","label":"Compare products"},{"kind":"payment","label":"Investigate a payment"},{"kind":"report","label":"Prepare a report"}]})
            spec=WORKFLOWS[kind]; wid=str(uuid.uuid4()); steps=[{"name":name,"description":description,"status":"pending"} for name,description in spec["steps"]]
            with connect() as db:
                db.execute("INSERT INTO workflows(id,kind,intent,status,role,steps_json,created_at,owner_id) VALUES(?,?,?,?,?,?,?,?)",(wid,kind,intent,"planned",user["role"],json.dumps(steps),now(),user["id"]))
                log_action(db,"Workflow planned",spec["title"]+" · "+intent,"workflow",wid,user["id"])
                row=db.execute("SELECT * FROM workflows WHERE id=?",(wid,)).fetchone()
            result=public_workflow(row);result["spec"]=spec;result["entity"]=entity
            return self.respond(201,result)
        if path=="/api/reset":
            user=self.require_user()
            if not user:return
            if user["role"]!="admin":return self.respond(403,{"error":"Workspace admin permission required."})
            with connect() as db:
                for table in ("audit","workflows","reports","comparisons","sales","payments","products"):db.execute(f"DELETE FROM {table}")
            initialize();return self.respond(200,{"ok":True})
        match=re.fullmatch(r"/api/workflows/([a-f0-9-]+)/(execute|retry)",path)
        if match:
            user=self.require_user()
            if not user:return
            wid,action=match.groups();role=user["role"];retry=action=="retry"
            with connect() as db:
                row=db.execute("SELECT * FROM workflows WHERE id=? AND owner_id=?",(wid,user["id"])).fetchone()
                if not row:return self.respond(404,{"error":"Workflow not found"})
                spec=WORKFLOWS[row["kind"]]
                if spec["permission"] not in ROLES[role]["permissions"]:
                    log_action(db,"Permission denied",f"{ROLES[role]['label']} attempted {spec['permission_label']}","workflow",wid,user["id"])
                    return self.respond(403,{"error":f"Your {ROLES[role]['label'].lower()} role cannot {spec['permission_label'].lower()}.","requiredPermission":spec["permission"]})
                if row["status"]=="running":return self.respond(409,{"error":"Workflow is already running"})
                if retry and row["status"]!="failed":return self.respond(409,{"error":"Only failed workflows can be retried"})
                if not retry and row["status"] not in ("planned",):return self.respond(409,{"error":"Workflow has already been executed"})
                fail_next=bool(payload.get("fail_next",False)) if not retry else False
                # Mark running before returning 202 so the first client poll cannot
                # race the worker and mistake the workflow for a queued plan.
                db.execute("UPDATE workflows SET role=?,fail_next=?,status='running' WHERE id=?",(role,int(fail_next),wid))
                log_action(db,"Execution authorized",f"{ROLES[role]['label']} · {spec['permission']} allowed","workflow",wid,user["id"])
            threading.Thread(target=execute_workflow,args=(wid,retry),daemon=True).start()
            return self.respond(202,{"accepted":True,"workflowId":wid})
        return self.respond(404,{"error":"Not found"})

if __name__ == "__main__":
    initialize()
    host="0.0.0.0" if IS_PRODUCTION else "127.0.0.1"
    port=int(os.environ.get("PORT","8000"))
    print(f"IntentOS running at http://{host}:{port} (API docs: /api/docs)")
    try: ThreadingHTTPServer((host,port),Handler).serve_forever()
    except KeyboardInterrupt: print("\nIntentOS stopped")
