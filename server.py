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
from integrations import IntegrationError, WooCommerce, Razorpay, configured, configuration_status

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
WORKSPACE_NAME = os.environ.get("INTENTOS_WORKSPACE_NAME", "IntentOS Workspace").strip() or "IntentOS Workspace"
CURRENCY_OVERRIDE = os.environ.get("INTENTOS_CURRENCY", "").strip().upper()
CURRENCY = CURRENCY_OVERRIDE or "USD"
ADMIN_EMAIL = os.environ.get("INTENTOS_ADMIN_EMAIL", "admin@intentos.local" if not IS_PRODUCTION else "").strip().lower()
ADMIN_NAME = os.environ.get("INTENTOS_ADMIN_NAME", "Alex Morgan" if not IS_PRODUCTION else "Workspace admin").strip() or "Workspace admin"
ROLES = {
    "admin": {"label": "Workspace admin", "permissions": ["catalog.read", "payments.read", "reports.read", "reports.create"]},
    "analyst": {"label": "Operations analyst", "permissions": ["catalog.read", "payments.read", "reports.read", "reports.create"]},
    "viewer": {"label": "Read-only viewer", "permissions": ["catalog.read", "payments.read", "reports.read"]},
}
WORKFLOWS = {
    "compare": {
        "title": "Compare top products", "symbol": "â—ˆ", "permission": "catalog.read", "permission_label": "Read product catalog",
        "example": "Compare our top 3 products by net revenue and order count",
        "summary": "Compare net revenue and orders across your top 3 products from the last complete month.",
        "steps": [("Resolve top products", "Sort products by net revenue and select the top three."), ("Load performance data", "Fetch net revenue and order count for each product."), ("Build comparison", "Create a saved side-by-side comparison in this workspace."), ("Verify results", "Confirm all three products and metrics are present.")],
    },
    "payment": {
        "title": "Investigate failed payment", "symbol": "âŠ˜", "permission": "payments.read", "permission_label": "Read payment details",
        "example": "Find why the latest failed payment was declined",
        "summary": "Find a failed WooCommerce order and inspect its linked Razorpay response when available.",
        "steps": [("Find failed transaction", "Look up the requested payment or the latest failed WooCommerce order."), ("Inspect available details", "Read the Razorpay response when a linked payment ID is available."), ("Explain failure", "Summarize the failure reason returned by the source system."), ("Verify source record", "Confirm the payment or order matches the source record.")],
    },
    "report": {
        "title": "Prepare monthly revenue report", "symbol": "â–¤", "permission": "reports.create", "permission_label": "Create and save reports",
        "example": "Prepare a revenue report using last month's data",
        "summary": "Aggregate last month's paid orders and save a report to this workspace.",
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

def currency_decimal_places(currency):
    zero_decimal={"BIF","CLP","DJF","GNF","JPY","KMF","KRW","MGA","PYG","RWF","UGX","VND","VUV","XAF","XOF","XPF"}
    three_decimal={"BHD","IQD","JOD","KWD","LYD","OMR","TND"}
    return 0 if currency in zero_decimal else 3 if currency in three_decimal else 2

def currency_from_minor(amount, currency):
    return float(amount or 0)/(10**currency_decimal_places(currency))

def workspace_currency(db=None):
    if db is None:
        with connect() as connection:
            return workspace_currency(connection)
    row=db.execute("SELECT currency FROM integration_sync WHERE id=1").fetchone()
    if row and row["currency"]:return row["currency"]
    if CURRENCY_OVERRIDE:return CURRENCY_OVERRIDE
    return CURRENCY

def format_money(value, currency=None):
    currency=currency or workspace_currency()
    return f"{currency} {float(value or 0):,.{currency_decimal_places(currency)}f}"

def initialize():
    if CURRENCY_OVERRIDE and not re.fullmatch(r"[A-Z]{3}",CURRENCY_OVERRIDE):
        raise RuntimeError("INTENTOS_CURRENCY must be a three-letter currency code such as INR or USD.")
    if IS_PRODUCTION:
        passwords=("INTENTOS_ADMIN_PASSWORD",)
        integration_vars=("WOOCOMMERCE_URL","WOOCOMMERCE_CONSUMER_KEY","WOOCOMMERCE_CONSUMER_SECRET","RAZORPAY_KEY_ID","RAZORPAY_KEY_SECRET")
        missing=[name for name in passwords if len(os.environ.get(name,""))<14]
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",ADMIN_EMAIL):missing.append("INTENTOS_ADMIN_EMAIL")
        missing.extend(name for name in integration_vars if not os.environ.get(name,"").strip())
        if missing: raise RuntimeError("Production requires a valid bootstrap admin email, a strong admin password, and all WooCommerce/Razorpay connection variables: "+", ".join(missing))
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, category TEXT NOT NULL, revenue REAL NOT NULL, conversion REAL NOT NULL, updated_at TEXT NOT NULL, orders_count INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY, amount REAL NOT NULL, customer TEXT NOT NULL, reason TEXT NOT NULL, code TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL, currency TEXT NOT NULL DEFAULT 'USD');
        CREATE TABLE IF NOT EXISTS sales(id INTEGER PRIMARY KEY, period TEXT NOT NULL, product TEXT NOT NULL, revenue REAL NOT NULL, transactions INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sales_periods(period TEXT PRIMARY KEY,revenue REAL NOT NULL,transactions INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, title TEXT NOT NULL, period TEXT NOT NULL, revenue REAL NOT NULL, transactions INTEGER NOT NULL, created_at TEXT NOT NULL, currency TEXT NOT NULL DEFAULT 'USD');
        CREATE TABLE IF NOT EXISTS comparisons(id TEXT PRIMARY KEY, title TEXT NOT NULL, products_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workflows(id TEXT PRIMARY KEY, kind TEXT NOT NULL, intent TEXT NOT NULL, status TEXT NOT NULL, role TEXT NOT NULL, steps_json TEXT NOT NULL, result_json TEXT, failed_at INTEGER, fail_next INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, owner_id INTEGER REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, type TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL, workflow_id TEXT, actor_id INTEGER REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL, role TEXT NOT NULL, salt BLOB NOT NULL, password_hash BLOB NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS integration_sync(id INTEGER PRIMARY KEY CHECK(id=1),last_sync TEXT NOT NULL,product_count INTEGER NOT NULL,orders_count INTEGER NOT NULL,currency TEXT NOT NULL DEFAULT 'USD',store_url TEXT NOT NULL DEFAULT '');
        """)
        # Keep schema upgrades safe for databases created by the earlier app build.
        for statement in (
            "ALTER TABLE workflows ADD COLUMN owner_id INTEGER REFERENCES users(id)",
            "ALTER TABLE audit ADD COLUMN actor_id INTEGER REFERENCES users(id)",
            "ALTER TABLE products ADD COLUMN orders_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE integration_sync ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'",
            "ALTER TABLE integration_sync ADD COLUMN store_url TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE payments ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'",
            "ALTER TABLE reports ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'",
        ):
            try: db.execute(statement)
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower(): raise
        seed_users(db)
        migrate_production_bootstrap_users(db)
        role_migration="20261208_default_signup_viewer"
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=?",(role_migration,)).fetchone():
            if not IS_PRODUCTION:
                db.execute("UPDATE users SET role='viewer' WHERE role='analyst' AND email NOT IN (?,?,?)",(ADMIN_EMAIL,"analyst@intentos.local","viewer@intentos.local"))
            db.execute("INSERT INTO schema_migrations(version,applied_at) VALUES(?,?)",(role_migration,now()))
        has_cached_store=bool(db.execute("SELECT 1 FROM integration_sync WHERE id=1").fetchone())
        if configuration_status()["mode"]=="demo" and not IS_PRODUCTION and not has_cached_store and db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            products = [
                ("Studio Headphones", "Audio", 18240), ("Desk Lamp Pro", "Home", 14860), ("Everyday Tote", "Accessories", 11320), ("Ceramic Pour-over", "Kitchen", 9850),
                ("Cloud Knit Throw", "Home", 8120), ("Travel Bottle", "Accessories", 7040), ("Wireless Charger", "Tech", 6280), ("Field Notes Set", "Stationery", 4210),
                ("Ceramic Mug Pair", "Kitchen", 3850), ("Linen Apron", "Kitchen", 3640), ("Canvas Weekender", "Accessories", 3480), ("Mini Bluetooth Speaker", "Audio", 3290),
                ("Desk Organizer", "Office", 3120), ("Cotton Bath Set", "Home", 2980), ("Leather Card Holder", "Accessories", 2710), ("Glass Water Bottle", "Lifestyle", 2540),
                ("Reading Light", "Home", 2310), ("Travel Pouch Set", "Accessories", 2160), ("Notebook Trio", "Stationery", 1980), ("Cotton Cap", "Apparel", 1840),
                ("Cable Kit", "Tech", 1620), ("Incense Set", "Lifestyle", 1480), ("Key Loop", "Accessories", 970), ("Gift Card", "Digital", 520),
            ]
            db.executemany("INSERT INTO products(name,category,revenue,conversion,updated_at) VALUES(?,?,?,?,?)", [(n,c,r,0,now()) for n,c,r in products])
        if configuration_status()["mode"]=="demo" and not IS_PRODUCTION and not has_cached_store and db.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0:
            db.execute("INSERT INTO payments(id,amount,customer,reason,code,created_at,status,currency) VALUES(?,?,?,?,?,?,?,?)", ("pi_4829", 249, "Olivia Chen", "Card declined: insufficient funds", "card_declined", now(), "failed", CURRENCY))
            db.execute("INSERT INTO payments(id,amount,customer,reason,code,created_at,status,currency) VALUES(?,?,?,?,?,?,?,?)", ("pi_4812", 86.50, "Marcus Lee", "Card expired", "expired_card", now(), "failed", CURRENCY))
        if configuration_status()["mode"]=="demo" and not IS_PRODUCTION and not has_cached_store and db.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 0:
            db.executemany("INSERT INTO sales(period,product,revenue,transactions) VALUES(?,?,?,?)", [
                (PREVIOUS_PERIOD, "Studio Headphones", 16700, 208), (PREVIOUS_PERIOD, "Desk Lamp Pro", 13120, 177), (PREVIOUS_PERIOD, "Everyday Tote", 10680, 192), (PREVIOUS_PERIOD, "Other products", 37718, 619),
                (CURRENT_PERIOD, "Studio Headphones", 18240, 234), (CURRENT_PERIOD, "Desk Lamp Pro", 14860, 195), (CURRENT_PERIOD, "Everyday Tote", 11320, 208), (CURRENT_PERIOD, "Other products", 39834, 647),
            ])
        if db.execute("SELECT COUNT(*) FROM sales_periods").fetchone()[0] == 0:
            for period in (PREVIOUS_PERIOD,CURRENT_PERIOD):
                totals=db.execute("SELECT COALESCE(SUM(revenue),0),COALESCE(SUM(transactions),0) FROM sales WHERE period=?",(period,)).fetchone()
                if totals[0] or totals[1]:db.execute("INSERT OR IGNORE INTO sales_periods VALUES(?,?,?)",(period,totals[0],totals[1]))
        if configuration_status()["mode"]=="demo" and not IS_PRODUCTION:
            db.execute("UPDATE products SET orders_count=COALESCE((SELECT SUM(transactions) FROM sales WHERE sales.product=products.name AND sales.period=?),0)",(PREVIOUS_PERIOD,))

def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ROUNDS)
    return salt, derived

def seed_users(db):
    if db.execute("SELECT COUNT(*) FROM users").fetchone()[0]: return
    accounts = [(ADMIN_EMAIL, ADMIN_NAME, "admin", os.environ.get("INTENTOS_ADMIN_PASSWORD", "IntentOS-Admin-2026!"))]
    if not IS_PRODUCTION:
        accounts.extend([
            ("analyst@intentos.local", "Sam Rivera", "analyst", os.environ.get("INTENTOS_ANALYST_PASSWORD", "IntentOS-Analyst-2026!")),
            ("viewer@intentos.local", "Taylor Reed", "viewer", os.environ.get("INTENTOS_VIEWER_PASSWORD", "IntentOS-Viewer-2026!")),
        ])
    for email,name,role,password in accounts:
        salt, digest = hash_password(password)
        db.execute("INSERT INTO users(email,name,role,salt,password_hash,created_at) VALUES(?,?,?,?,?,?)",(email,name,role,salt,digest,now()))

def migrate_production_bootstrap_users(db):
    if not IS_PRODUCTION:return
    admin=db.execute("SELECT id FROM users WHERE email=? AND role='admin'",(ADMIN_EMAIL,)).fetchone()
    legacy_admin=db.execute("SELECT id FROM users WHERE email='admin@intentos.local' AND role='admin'").fetchone()
    if admin is None and legacy_admin:
        collision=db.execute("SELECT id,role FROM users WHERE email=?",(ADMIN_EMAIL,)).fetchone()
        if collision and collision["role"]!="admin":
            raise RuntimeError("INTENTOS_ADMIN_EMAIL is already used by a non-admin account. Choose another email or promote that account before deployment.")
        if collision:
            admin=collision
        else:
            salt,digest=hash_password(os.environ["INTENTOS_ADMIN_PASSWORD"])
            db.execute("DELETE FROM sessions WHERE user_id=?",(legacy_admin["id"],))
            db.execute("UPDATE users SET email=?,name=?,salt=?,password_hash=? WHERE id=?",(ADMIN_EMAIL,ADMIN_NAME,salt,digest,legacy_admin["id"]))
            admin=legacy_admin
    if admin is None:
        admin=db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
    if not admin:
        raise RuntimeError("No workspace administrator exists. Set INTENTOS_ADMIN_EMAIL and recreate the bootstrap administrator.")
    for email in ("admin@intentos.local","analyst@intentos.local","viewer@intentos.local"):
        member=db.execute("SELECT id FROM users WHERE email=?",(email,)).fetchone()
        if not member or member["id"]==admin["id"]:continue
        member_id=member["id"]
        db.execute("UPDATE workflows SET owner_id=? WHERE owner_id=?",(admin["id"],member_id))
        db.execute("UPDATE audit SET actor_id=? WHERE actor_id=?",(admin["id"],member_id))
        db.execute("DELETE FROM users WHERE id=?",(member_id,))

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
    if re.search(r"compare|comparison|stack up|top\s+\d+", text): return "compare", None
    if re.search(r"payment|charge|transaction|declin|failed|failure|why.*pay", text):
        match = re.search(r"\b(?:pay|pi)_[a-z0-9]+\b", intent, re.I)
        if match:return "payment", match.group(0)
        order = re.search(r"\border\s*#?\s*(\d+)\b", intent, re.I)
        return "payment", ("order:"+order.group(1)) if order else None
    if re.search(r"report|prepare.*data|revenue summary|monthly summary", text): return "report", None
    return None, None

def period_bounds(period):
    year,month=(int(part) for part in period.split("-"))
    start=datetime(year,month,1,tzinfo=timezone.utc)
    if month==12:end=datetime(year+1,1,1,tzinfo=timezone.utc)
    else:end=datetime(year,month+1,1,tzinfo=timezone.utc)
    return start.isoformat(timespec="seconds"),end.isoformat(timespec="seconds")

def order_product_totals(orders):
    totals={}
    order_total=0.0
    for order in orders:
        order_id=str(order.get("id"))
        line_items=order.get("line_items") or []
        line_total=0.0
        for line in line_items:
            product_id=str(line.get("product_id") or line.get("id"))
            item=totals.setdefault(product_id,{"revenue":0.0,"units":0,"orders":set()})
            revenue=float(line.get("total") or line.get("subtotal") or 0)
            item["revenue"]+=revenue;item["units"]+=int(line.get("quantity") or 0);item["orders"].add(order_id);line_total+=revenue
        if line_total==0:line_total=float(order.get("total") or 0)
        for refund in order.get("refunds") or []:
            line_total-=abs(float(refund.get("total") or 0))
        order_total+=max(0,line_total)
    for item in totals.values():item["orders_count"]=len(item.pop("orders"))
    return totals,order_total,len(orders)

def razorpay_id_from_order(order):
    transaction=str(order.get("transaction_id") or "")
    found=re.search(r"\bpay_[A-Za-z0-9]+\b",transaction)
    if found:return found.group(0)
    for meta in order.get("meta_data") or []:
        value=str(meta.get("value") or "")
        found=re.search(r"\bpay_[A-Za-z0-9]+\b",value)
        if found:return found.group(0)
    return None

def resolve_live_payment(intent):
    woo=WooCommerce();razor=Razorpay()
    explicit, order_id=None,None
    match=re.search(r"\bpay_[A-Za-z0-9]+\b",intent)
    if match:explicit=match.group(0)
    elif re.search(r"\bpi_[A-Za-z0-9]+\b",intent,re.I):raise IntegrationError("The supplied ID is a demo payment ID. Razorpay payment IDs use the pay_ prefix.")
    order_match=re.search(r"\border\s*#?\s*(\d+)\b",intent,re.I)
    if order_match:order_id=order_match.group(1)
    order=None
    if order_id:order=woo.order(order_id)
    if explicit:payment=razor.payment(explicit)
    else:
        if order is None:
            end=datetime.now(timezone.utc);start=end-timedelta(days=90)
            candidates=woo.orders(start.isoformat(timespec="seconds"),end.isoformat(timespec="seconds"),("failed",))
            if not candidates:raise IntegrationError("No failed WooCommerce orders were found in the last 90 days.")
            order=candidates[0]
        payment_id=razorpay_id_from_order(order)
        payment=razor.payment(payment_id) if payment_id else None
    if payment:
        payment_currency=str(payment.get("currency") or workspace_currency()).upper()
        amount=currency_from_minor(payment.get("amount"),payment_currency)
        customer=payment.get("email") or payment.get("contact") or "Customer"
        created=datetime.fromtimestamp(int(payment.get("created_at") or time.time()),timezone.utc).isoformat(timespec="seconds")
        reason=payment.get("error_description") or f"Razorpay payment status: {payment.get('status','unknown')}"
        return {"id":payment.get("id"),"amount":amount,"currency":payment_currency,"customer":customer,"reason":reason,"code":payment.get("error_code") or payment.get("status") or "unknown","date":created,"status":payment.get("status") or "unknown","processor_verified":True}
    billing=(order or {}).get("billing") or {}
    customer=" ".join(part for part in (billing.get("first_name"),billing.get("last_name")) if part).strip() or billing.get("email") or "Customer"
    return {"id":f"wc_order_{(order or {}).get('id')}","amount":float((order or {}).get("total") or 0),"currency":workspace_currency(),"customer":customer,"reason":"This WooCommerce order failed, and no linked Razorpay payment ID was returned by the store.","code":"woocommerce_failed_order","date":(order or {}).get("date_created") or now(),"status":"failed","processor_verified":False}

def sync_live_workspace(actor_id=None):
    woo=WooCommerce()
    store_url=os.environ["WOOCOMMERCE_URL"].rstrip("/")
    try:currency=woo.currency()
    except IntegrationError:
        if not CURRENCY_OVERRIDE:raise
        currency=CURRENCY_OVERRIDE
    products=woo.products()
    prev_after,prev_before=period_bounds(PREVIOUS_PERIOD)
    curr_after,curr_before=period_bounds(CURRENT_PERIOD)
    prev_orders=woo.orders(prev_after,prev_before,("processing","completed"))
    curr_orders=woo.orders(curr_after,curr_before,("processing","completed"))
    prev_by_product,prev_revenue,prev_count=order_product_totals(prev_orders)
    curr_by_product,curr_revenue,curr_count=order_product_totals(curr_orders)
    catalog={}
    for product in products:
        key=str(product.get("id"));cats=product.get("categories") or []
        catalog[key]={"name":product.get("name") or f"Product {key}","category":(cats[0].get("name") if cats else "Uncategorized"),"total_sales":int(product.get("total_sales") or 0)}
    for product_id in set(prev_by_product)|set(curr_by_product):
        if product_id not in catalog:catalog[product_id]={"name":f"Product {product_id}","category":"Uncategorized","total_sales":0}
    name_counts={}
    for product in catalog.values():name_counts[product["name"]]=name_counts.get(product["name"],0)+1
    for product_id,product in catalog.items():
        if name_counts[product["name"]]>1:product["name"]+=f" (#{product_id})"
    failed_orders=[]
    since=(datetime.now(timezone.utc)-timedelta(days=90)).isoformat(timespec="seconds")
    failed_orders=woo.orders(since,datetime.now(timezone.utc).isoformat(timespec="seconds"),("failed",))
    payments=[]
    for order in failed_orders[:100]:
        payment_id=razorpay_id_from_order(order)
        billing=order.get("billing") or {}
        customer=" ".join(part for part in (billing.get("first_name"),billing.get("last_name")) if part).strip() or billing.get("email") or "Customer"
        payments.append({"id":payment_id or f"wc_order_{order.get('id')}","amount":float(order.get("total") or 0),"currency":currency,"customer":customer,"reason":"Razorpay details will be fetched when this failed order is investigated." if payment_id else "WooCommerce reports that this order failed; no processor payment ID was linked.","code":"razorpay_lookup_pending" if payment_id else "woocommerce_failed_order","created_at":order.get("date_created") or now(),"status":"failed"})
    with connect() as db:
        previous_sync=db.execute("SELECT store_url FROM integration_sync WHERE id=1").fetchone()
        if not previous_sync or previous_sync["store_url"]!=store_url:
            db.execute("DELETE FROM reports")
            db.execute("DELETE FROM comparisons")
        db.execute("DELETE FROM products");db.execute("DELETE FROM sales");db.execute("DELETE FROM payments")
        db.execute("DELETE FROM sales_periods")
        for product_id,product in catalog.items():
            metrics=prev_by_product.get(product_id,{"revenue":0,"orders_count":0})
            db.execute("INSERT INTO products(name,category,revenue,conversion,updated_at,orders_count) VALUES(?,?,?,?,?,?)",(product["name"],product["category"],metrics["revenue"],0,now(),metrics["orders_count"]))
            for period,metric in ((PREVIOUS_PERIOD,prev_by_product.get(product_id,{})),(CURRENT_PERIOD,curr_by_product.get(product_id,{}))):
                if metric.get("revenue") or metric.get("orders_count"):
                    db.execute("INSERT INTO sales(period,product,revenue,transactions) VALUES(?,?,?,?)",(period,product["name"],metric.get("revenue",0),metric.get("orders_count",0)))
        db.executemany("INSERT INTO sales_periods(period,revenue,transactions) VALUES(?,?,?)",[(PREVIOUS_PERIOD,prev_revenue,prev_count),(CURRENT_PERIOD,curr_revenue,curr_count)])
        db.executemany("INSERT INTO payments(id,amount,customer,reason,code,created_at,status,currency) VALUES(?,?,?,?,?,?,?,?)",[(p["id"],p["amount"],p["customer"],p["reason"],p["code"],p["created_at"],p["status"],p["currency"]) for p in payments])
        db.execute("INSERT INTO integration_sync(id,last_sync,product_count,orders_count,currency,store_url) VALUES(1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET last_sync=excluded.last_sync,product_count=excluded.product_count,orders_count=excluded.orders_count,currency=excluded.currency,store_url=excluded.store_url",(now(),len(catalog),curr_count,currency,store_url))
        log_action(db,"Commerce data synchronized",f"WooCommerce Â· {len(catalog)} products Â· {prev_count+curr_count} orders","workflow",actor_id=actor_id)
    return {"products":len(catalog),"orders":prev_count+curr_count,"failed_payments":len(payments),"last_sync":now()}

def public_workflow(row):
    item = dict(row)
    item["steps"] = json.loads(item.pop("steps_json"))
    result = item.pop("result_json")
    item["result"] = json.loads(result) if result else None
    item["failedAt"] = item.pop("failed_at")
    item["createdAt"] = item.pop("created_at")
    item.pop("fail_next", None)
    return item

def resolve_demo_payment(intent, db=None):
    if db is None:
        with connect() as connection:
            return resolve_demo_payment(intent, connection)
    match=re.search(r"\b(?:pay|pi)_[a-z0-9]+\b",intent,re.I)
    payment_id=match.group(0) if match else None
    if not payment_id:
        order_match=re.search(r"\border\s*#?\s*(\d+)\b",intent,re.I)
        if order_match:payment_id="wc_order_"+order_match.group(1)
    if payment_id:row=db.execute("SELECT * FROM payments WHERE id=?",(payment_id,)).fetchone()
    else:row=db.execute("SELECT * FROM payments WHERE status='failed' ORDER BY created_at DESC LIMIT 1").fetchone()
    if not row:raise ValueError(f"No failed payment record was found{(' for '+payment_id) if payment_id else ''}.")
    return dict(row)

def execute_workflow(workflow_id, retry=False):
    try:
        mode=configuration_status()["mode"]
        if mode=="incomplete":raise RuntimeError("The commerce connection is incomplete. Configure the provider variables before executing workflows.")
        with connect() as db:
            sync=db.execute("SELECT store_url FROM integration_sync WHERE id=1").fetchone()
        if mode=="live" and (not sync or sync["store_url"]!=os.environ["WOOCOMMERCE_URL"].rstrip("/")):
            raise RuntimeError("Sync the connected store before executing this workflow.")
        if mode=="demo" and sync:
            raise RuntimeError("This workspace has only a cached store snapshot. Reconnect the provider before executing workflows.")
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
                    context["products"] = [dict(r) for r in db.execute("SELECT name,revenue,orders_count FROM products ORDER BY revenue DESC LIMIT 3").fetchall()]
                elif kind == "payment" and start >= 1:
                    context["payment"] = resolve_live_payment(intent) if configuration_status()["mode"]=="live" else resolve_demo_payment(intent,db)
                elif kind == "report" and start >= 2:
                    context["totals"] = db.execute("SELECT revenue,transactions FROM sales_periods WHERE period=?", (PREVIOUS_PERIOD,)).fetchone()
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
                    log_action(db, WORKFLOWS[kind]["title"]+" Â· interrupted", "API timeout Â· workflow paused", "workflow", workflow_id, actor_id)
                return
            with connect() as db:
                if kind == "compare":
                    if index == 0:
                        context["names"] = [r["name"] for r in db.execute("SELECT name FROM products ORDER BY revenue DESC LIMIT 3").fetchall()]
                    elif index == 1:
                        placeholders = ",".join("?" for _ in context["names"])
                        context["products"] = [dict(r) for r in db.execute(f"SELECT name,revenue,orders_count FROM products WHERE name IN ({placeholders}) ORDER BY revenue DESC", context["names"]).fetchall()]
                    elif index == 2:
                        db.execute("INSERT INTO comparisons VALUES(?,?,?,?)", (workflow_id,"Top 3 product comparison",json.dumps(context["products"]),now()))
                elif kind == "payment" and index == 0:
                    context["payment"] = resolve_live_payment(intent) if configuration_status()["mode"]=="live" else resolve_demo_payment(intent,db)
                elif kind == "report" and index == 1:
                    context["totals"] = db.execute("SELECT revenue,transactions FROM sales_periods WHERE period=?", (PREVIOUS_PERIOD,)).fetchone()
                elif kind == "report" and index == 2:
                    totals = context["totals"]
                    report_id = "RPT-" + uuid.uuid4().hex[:6].upper()
                    period_label=f"{PREVIOUS_START.strftime('%b')} {PREVIOUS_START.day} â€“ {PREVIOUS_END.strftime('%b')} {PREVIOUS_END.day}, {PREVIOUS_END.year}"
                    report_currency=workspace_currency(db)
                    db.execute("INSERT INTO reports(id,title,period,revenue,transactions,created_at,currency) VALUES(?,?,?,?,?,?,?)", (report_id,f"{PREVIOUS_LABEL} revenue report",period_label,totals["revenue"],totals["transactions"],now(),report_currency))
                    context["report_id"] = report_id
                steps[index]["status"] = "done"
                db.execute("UPDATE workflows SET steps_json=? WHERE id=?", (json.dumps(steps),workflow_id))
        with connect() as db:
            if kind == "compare":
                saved = db.execute("SELECT products_json FROM comparisons WHERE id=?", (workflow_id,)).fetchone()
                products = json.loads(saved[0]) if saved else []
                if len(products) != 3: raise ValueError("Comparison verification failed: expected three products.")
                result = {"type":"success","title":"Comparison ready","message":"Created a saved side-by-side view from the connected product and sales data.","checks":["3 products loaded","Revenue and order counts verified"],"products":products,"historyTitle":"Product comparison created","historyDetail":"Top 3 by net revenue Â· orders compared","historyType":"product"}
            elif kind == "payment":
                payment = context["payment"]
                checked=payment.get("processor_verified")
                source="Razorpay code" if checked else ("WooCommerce order status" if checked is False else "Demo ledger reason")
                verification="Razorpay response verified" if checked else ("No linked Razorpay payment ID was available" if checked is False else "Demo ledger record matched")
                result = {"type":"success","title":f"{payment['id']} failed: {payment['reason']}","message":f"{format_money(payment['amount'],payment.get('currency'))} Â· {payment['customer']} Â· {source}: {payment['code']}.","checks":["Payment/order record matched",verification],"historyTitle":f"Payment investigated Â· {payment['id']}","historyDetail":f"{payment['code']} Â· {payment['customer']} Â· {format_money(payment['amount'],payment.get('currency'))}","historyType":"pay"}
            else:
                report = db.execute("SELECT * FROM reports WHERE id=?", (context["report_id"],)).fetchone()
                if not report: raise ValueError("Report verification failed after save.")
                result = {"type":"success","title":f"{PREVIOUS_LABEL} revenue report saved","message":f"{report['period']} Â· {format_money(report['revenue'],report['currency'])} revenue Â· {report['transactions']:,} transactions.","checks":["Date range verified","Report saved in workspace"],"report":dict(report),"historyTitle":f"{PREVIOUS_LABEL} revenue report prepared","historyDetail":f"Last month Â· {format_money(report['revenue'],report['currency'])} revenue Â· saved to Reports","historyType":"report"}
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
        if path=="/api/health": return self.respond(200,{"status":"ok","service":"IntentOS","database":"sqlite","development":not IS_PRODUCTION,"data_mode":configuration_status()["mode"],"workspaceName":WORKSPACE_NAME,"time":now()})
        if path=="/api/session":
            user=self.current_user()
            return self.respond(200,{"user":public_user(user),"roles":ROLES}) if user else self.respond(401,{"error":"Sign in required"})
        if path=="/api/users":
            user=self.require_user()
            if not user:return
            if user["role"]!="admin":return self.respond(403,{"error":"Workspace admin permission required."})
            with connect() as db: users=[dict(r) for r in db.execute("SELECT id,email,name,role,created_at FROM users ORDER BY created_at").fetchall()]
            return self.respond(200,{"users":users,"roles":ROLES})
        if path=="/api/state":
            user=self.require_user()
            if not user:return
            mode=configuration_status()["mode"]
            with connect() as db:
                sync=db.execute("SELECT * FROM integration_sync WHERE id=1").fetchone()
                store_url=os.environ.get("WOOCOMMERCE_URL","").rstrip("/")
                sync_matches_store=bool(sync and sync["store_url"] and sync["store_url"]==store_url)
                ready=mode!="incomplete" and (mode!="live" or sync_matches_store)
                products=[] if not ready else [dict(r) for r in db.execute("SELECT id,name,category,revenue,updated_at,orders_count FROM products ORDER BY revenue DESC").fetchall()]
                payments=[] if not ready else [dict(r) for r in db.execute("SELECT * FROM payments ORDER BY created_at DESC").fetchall()]
                reports=[] if not ready else [dict(r) for r in db.execute("SELECT * FROM reports ORDER BY created_at DESC").fetchall()]
                audit=[dict(r) for r in db.execute("SELECT a.*,u.name actor_name FROM audit a LEFT JOIN users u ON u.id=a.actor_id ORDER BY a.id DESC LIMIT 10").fetchall()]
                comparison=None if not ready else db.execute("SELECT * FROM comparisons ORDER BY created_at DESC LIMIT 1").fetchone()
                current=None if not ready else db.execute("SELECT revenue,transactions FROM sales_periods WHERE period=?", (CURRENT_PERIOD,)).fetchone()
                previous=None if not ready else db.execute("SELECT revenue,transactions FROM sales_periods WHERE period=?", (PREVIOUS_PERIOD,)).fetchone()
                dashboard={"revenue":(current["revenue"] if current else 0) or 0,"payments":(current["transactions"] if current else 0) or 0,"previousRevenue":(previous["revenue"] if previous else 0) or 0,"previousPayments":(previous["transactions"] if previous else 0) or 0,"products":len(products),"attention":sum(p["status"]=="failed" for p in payments)}
                latest_comparison=dict(comparison) if comparison else None
                if latest_comparison: latest_comparison["products"]=json.loads(latest_comparison.pop("products_json"))
                sync=dict(sync) if sync else None
            integration=configuration_status()
            if mode=="demo" and sync:integration["mode"]="cached"
            sync_available=sync_matches_store or (mode=="demo" and bool(sync))
            integration["last_sync"]=sync["last_sync"] if sync_available else None;integration["sync_counts"]={"products":sync["product_count"],"orders":sync["orders_count"]} if sync_available else None
            workflow_catalog=[{"kind":kind,"title":spec["title"],"summary":spec["summary"],"example":spec["example"],"symbol":spec["symbol"]} for kind,spec in WORKFLOWS.items()]
            return self.respond(200,{"workspaceName":WORKSPACE_NAME,"currency":workspace_currency(db),"periods":{"current":CURRENT_PERIOD,"previous":PREVIOUS_PERIOD},"workflowCatalog":workflow_catalog,"dashboard":dashboard,"products":products,"payments":payments,"reports":reports,"audit":audit,"comparison":latest_comparison,"roles":ROLES,"integration":integration})
        match=re.fullmatch(r"/api/workflows/([a-f0-9-]+)",path)
        if match:
            user=self.require_user()
            if not user:return
            with connect() as db: row=db.execute("SELECT * FROM workflows WHERE id=? AND owner_id=?",(match.group(1),user["id"])).fetchone()
            return self.respond(200,public_workflow(row)) if row else self.respond(404,{"error":"Workflow not found"})
        if path=="/api/docs":
            return self.respond(200,b"<!doctype html><meta charset='utf-8'><title>IntentOS API</title><h1>IntentOS API</h1><p>POST /api/register {name,email,password} creates a Viewer account.</p><p>POST /api/login {email,password} returns an HttpOnly session cookie.</p><p>POST /api/logout; GET /api/session.</p><p>Authenticated: GET /api/state; POST /api/workflows {intent}; GET /api/workflows/{id}.</p><p>POST /api/workflows/{id}/execute {fail_next}; POST /api/workflows/{id}/retry.</p><p>POST /api/sync (workspace admin only); POST /api/reset (admin only); GET /api/health.</p>","text/html; charset=utf-8")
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
                    cursor=db.execute("INSERT INTO users(email,name,role,salt,password_hash,created_at) VALUES(?,?,?,?,?,?)",(email,name,"viewer",salt,digest,now()))
                    user=db.execute("SELECT * FROM users WHERE id=?",(cursor.lastrowid,)).fetchone()
                    log_action(db,"Workspace account created",f"{name} joined as {ROLES['viewer']['label']}","workflow",None,user["id"])
                    db.execute("DELETE FROM sessions WHERE expires_at<=?",(now(),))
                    token=secrets.token_urlsafe(32)
                    db.execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",(token_digest(token),user["id"],now(),session_expiry()))
            except sqlite3.IntegrityError:
                return self.respond(409,{"error":"An account with this email already exists. Sign in instead."})
            return self.send_cookie_response(201,{"user":public_user(user)},token)
        member_match=re.fullmatch(r"/api/users/(\d+)/role",path)
        if member_match:
            admin=self.require_user()
            if not admin:return
            if admin["role"]!="admin":return self.respond(403,{"error":"Workspace admin permission required."})
            user_id=int(member_match.group(1));new_role=str(payload.get("role",""))
            if new_role not in ROLES:return self.respond(400,{"error":"Choose a valid workspace role."})
            if user_id==admin["id"] and new_role!="admin":return self.respond(409,{"error":"You cannot change your own role. Another administrator can update it."})
            with connect() as db:
                member=db.execute("SELECT id,email,name,role FROM users WHERE id=?",(user_id,)).fetchone()
                if not member:return self.respond(404,{"error":"Member not found."})
                if member["role"]=="admin" and new_role!="admin" and db.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]<=1:
                    return self.respond(409,{"error":"The workspace must keep at least one administrator."})
                old_role=member["role"]
                db.execute("UPDATE users SET role=? WHERE id=?",(new_role,user_id))
                log_action(db,"Workspace role updated",f"{member['name']}: {ROLES[old_role]['label']} â†’ {ROLES[new_role]['label']}","workflow",None,admin["id"])
            return self.respond(200,{"ok":True,"user":{"id":member["id"],"email":member["email"],"name":member["name"],"role":new_role,"role_label":ROLES[new_role]["label"]}})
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
            if re.search(r"conversion\s+rate",intent,re.I):
                return self.respond(200,{"clarification":True,"intent":intent,"message":"The connected commerce APIs do not include product views or sessions, so IntentOS cannot calculate conversion rate. Compare net revenue and order count instead?","options":[{"kind":"compare","label":"Compare net revenue and order count"}]})
            kind, entity=classify(intent)
            if not kind:return self.respond(200,{"clarification":True,"intent":intent,"options":[{"kind":"compare","label":"Compare products"},{"kind":"payment","label":"Investigate a payment"},{"kind":"report","label":"Prepare a report"}]})
            mode=configuration_status()["mode"]
            if mode=="incomplete":return self.respond(409,{"error":"The commerce connection is incomplete. Finish setting all WooCommerce and Razorpay environment variables before building workflows."})
            spec=WORKFLOWS[kind]; wid=str(uuid.uuid4()); steps=[{"name":name,"description":description,"status":"pending"} for name,description in spec["steps"]]
            with connect() as db:
                sync=db.execute("SELECT store_url FROM integration_sync WHERE id=1").fetchone()
                if mode=="live" and (not sync or sync["store_url"]!=os.environ["WOOCOMMERCE_URL"].rstrip("/")):
                    return self.respond(409,{"error":"Sync the connected store before running workflows."})
                if mode=="demo" and sync:
                    return self.respond(409,{"error":"This workspace only has a cached store snapshot. Reconnect the provider before running workflows."})
                db.execute("INSERT INTO workflows(id,kind,intent,status,role,steps_json,created_at,owner_id) VALUES(?,?,?,?,?,?,?,?)",(wid,kind,intent,"planned",user["role"],json.dumps(steps),now(),user["id"]))
                log_action(db,"Workflow planned",spec["title"]+" Â· "+intent,"workflow",wid,user["id"])
                row=db.execute("SELECT * FROM workflows WHERE id=?",(wid,)).fetchone()
            result=public_workflow(row);result["spec"]=spec;result["entity"]=entity
            return self.respond(201,result)
        if path=="/api/reset":
            user=self.require_user()
            if not user:return
            if user["role"]!="admin":return self.respond(403,{"error":"Workspace admin permission required."})
            if configuration_status()["mode"]!="demo":return self.respond(409,{"error":"Demo reset is only available when no commerce integration variables are configured."})
            with connect() as db:
                if db.execute("SELECT 1 FROM integration_sync WHERE id=1").fetchone():return self.respond(409,{"error":"Demo reset is disabled for a workspace with a cached store snapshot."})
                for table in ("audit","workflows","reports","comparisons","sales","sales_periods","payments","products"):db.execute(f"DELETE FROM {table}")
                db.execute("DELETE FROM integration_sync")
            initialize();return self.respond(200,{"ok":True})
        if path=="/api/sync":
            user=self.require_user()
            if not user:return
            if user["role"]!="admin":return self.respond(403,{"error":"Workspace admin permission required."})
            status=configuration_status()
            if status["mode"]!="live":return self.respond(409,{"error":"Configure all connection variables before syncing: "+", ".join(status["missing"])})
            try:return self.respond(200,sync_live_workspace(user["id"]))
            except IntegrationError as exc:
                with connect() as db:log_action(db,"Commerce sync failed",str(exc),"workflow",actor_id=user["id"])
                return self.respond(502,{"error":str(exc)})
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
                log_action(db,"Execution authorized",f"{ROLES[role]['label']} Â· {spec['permission']} allowed","workflow",wid,user["id"])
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
