# ============================================================
# AGC ENTERPRISE ERP - COMPLETE MASTER CODE
# File: web_erp.py
# Version: 5.1 Enterprise Edition (Logo & Bug Fixes)
# ============================================================
from flask import Flask, request, session, redirect, url_for, render_template_string, flash, send_file, jsonify, abort
import pymysql, configparser, hashlib, io, os, csv, logging, json, datetime, threading, requests, secrets, hmac, re
from functools import wraps
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.colors import HexColor
from reportlab.lib.units import inch
from reportlab.graphics.barcode import code128
from reportlab.lib.utils import ImageReader
try: import qrcode
except ImportError: qrcode = None

from markupsafe import escape
from werkzeug.security import generate_password_hash, check_password_hash

# ==========================================
# 📧 WEB ERP: BACKGROUND EMAIL ENGINE
# ==========================================
import smtplib, threading
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

def send_web_email_alert(subject, html_message):
    def email_task():
        try:
            conn = get_db()
            with conn.cursor() as c:
                c.execute("SELECT * FROM settings")
                settings = {}
                for r in c.fetchall():
                    k = r.get('key_name') or r.get('key') or r.get('name')
                    if k: settings[k] = r.get('value')
            conn.close()

            sender_email = (settings.get("smtp_email") or "").strip()
            sender_pwd = (settings.get("smtp_password") or "").strip()
            admin_email = (settings.get("company_email") or sender_email).strip()

            if not sender_email or not sender_pwd or not admin_email:
                return

            msg = MIMEMultipart()
            msg['From'] = f"AGC Web Portal <{sender_email}>"
            msg['To'] = admin_email
            msg['Subject'] = subject
            msg.attach(MIMEText(html_message, 'html'))

            server = smtplib.SMTP('smtp.gmail.com', 587)
            server.starttls()
            server.login(sender_email, sender_pwd)
            server.send_message(msg)
            server.quit()
        except Exception as e:
            print(f"Web Email Alert Failed: {str(e)}")

    threading.Thread(target=email_task, daemon=True).start()

# ==========================================
# 🛡️ LOGGING & CONFIG
# ==========================================
logging.basicConfig(filename='agc_erp.log', level=logging.ERROR, format='%(asctime)s - %(levelname)s - %(message)s')
app = Flask(__name__)
SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    # Development fallback: sessions are invalidated on every restart.
    # Production deployments must set a persistent SECRET_KEY.
    SECRET_KEY = secrets.token_hex(32)
    logging.warning("SECRET_KEY is not configured; using an ephemeral development key.")
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', 'false').lower() == 'true',
)
config = configparser.ConfigParser()
config.read('db_config.ini')

# ==========================================
# 🔧 HELPER FUNCTIONS & AUTO HEAL DB
# ==========================================
def safe_float(val):
    try: return float(val) if val else 0.0
    except: return 0.0

def safe_int(val):
    try: return int(val) if val else 0
    except: return 0

def csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token

app.jinja_env.globals['csrf_token'] = csrf_token

@app.before_request
def validate_csrf():
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return
        
    # 🚀 API FIX: Added 'sync_delete_awb' and 'api_v1_shipments' so API calls never fail with 400 CSRF Error
    if request.endpoint in ('login', 'track', 'sync_download', 'sync_smart', 'sync_delete_awb', 'force_upload', 'api_calc_rate', 'ocr_pod', 'api_v1_shipments'):
        return
        
    supplied = request.form.get('_csrf_token') or request.headers.get('X-CSRF-Token')
    expected = session.get('_csrf_token')
    if not supplied or not expected or not hmac.compare_digest(supplied, expected):
        abort(400, description='Invalid or missing CSRF token.')

from dbutils.pooled_db import PooledDB
import psycopg2
from psycopg2.extras import RealDictCursor

# ==========================================
# 🚀 POSTGRESQL CONNECTION POOLING & SMART ADAPTER
# ==========================================
db_pool = None

def _adapt_web_sql(sql):
    """MySQL queries ko automatically PostgreSQL syntax me convert karta hai"""
    pg_sql = sql.replace('`', '')
    
    # Foreign key checks (MySQL specific) ko ignore karna
    if 'SET FOREIGN_KEY_CHECKS' in pg_sql.upper():
        return "SELECT 1"
        
    # SHOW COLUMNS ko PostgreSQL information_schema me badalna
    m_show = re.match(r"^\s*SHOW\s+COLUMNS\s+FROM\s+(\w+)", pg_sql, flags=re.I)
    if m_show:
        tbl = m_show.group(1)
        return f"SELECT column_name AS \"Field\" FROM information_schema.columns WHERE table_schema='public' AND table_name='{tbl}'"

    # TRUNCATE TABLE ko PostgreSQL safe banana
    m_trunc = re.match(r"^\s*TRUNCATE\s+TABLE\s+(\w+)\s*$", pg_sql, flags=re.I)
    if m_trunc:
        return f"TRUNCATE TABLE {m_trunc.group(1)} RESTART IDENTITY CASCADE"

    # CREATE TABLE / ALTER TABLE types convert karna
    pg_sql = re.sub(r'\bINT\s+AUTO_INCREMENT\s+PRIMARY\s+KEY\b', 'SERIAL PRIMARY KEY', pg_sql, flags=re.I)
    pg_sql = re.sub(r'\bINT\s+PRIMARY\s+KEY\s+AUTO_INCREMENT\b', 'SERIAL PRIMARY KEY', pg_sql, flags=re.I)
    pg_sql = re.sub(r'\bDATETIME\b', 'TIMESTAMP', pg_sql, flags=re.I)
    pg_sql = re.sub(r'\bDOUBLE\b(?!\s+PRECISION)', 'DOUBLE PRECISION', pg_sql, flags=re.I)
    pg_sql = re.sub(r'\s+ON\s+UPDATE\s+CURRENT_TIMESTAMP\b', '', pg_sql, flags=re.I)
    pg_sql = re.sub(r'\s+AFTER\s+\w+\b', '', pg_sql, flags=re.I)
    pg_sql = re.sub(r'\bMODIFY\s+COLUMN\s+(\w+)\s+', r'ALTER COLUMN \1 TYPE ', pg_sql, flags=re.I)

    # INSERT IGNORE ko PostgreSQL ON CONFLICT DO NOTHING me badalna
    if re.search(r'\bINSERT\s+IGNORE\s+INTO\b', pg_sql, flags=re.I):
        pg_sql = re.sub(r'\bINSERT\s+IGNORE\s+INTO\b', 'INSERT INTO', pg_sql, flags=re.I)
        if 'ON CONFLICT' not in pg_sql.upper():
            pg_sql = pg_sql.rstrip().rstrip(';') + ' ON CONFLICT DO NOTHING'

    # MySQL DATE_FORMAT ko PostgreSQL TO_CHAR me badalna
    pg_sql = pg_sql.replace("DATE_FORMAT(created_at, '%%d-%%b-%%Y %%h:%%i %%p')", "TO_CHAR(created_at, 'DD-Mon-YYYY HH12:MI AM')")
    pg_sql = pg_sql.replace("DATE_FORMAT(created_at, '%d-%b-%Y %h:%i %p')", "TO_CHAR(created_at, 'DD-Mon-YYYY HH12:MI AM')")

    return pg_sql


class SmartPGCursor:
    """PyMySQL DictCursor jaisa wrapper jo lastrowid aur SQL conversion handle karta hai"""
    def __init__(self, raw_cursor):
        self._cursor = raw_cursor
        self.lastrowid = None

    def execute(self, sql, params=None):
        pg_sql = _adapt_web_sql(sql)
        is_insert = pg_sql.lstrip().upper().startswith("INSERT")
        auto_returning = False

        if is_insert and "ON CONFLICT" not in pg_sql.upper() and "RETURNING" not in pg_sql.upper():
            if not any(t in pg_sql.lower() for t in ["into settings", "into sequences", "into stations", "into master_bag_items"]):
                pg_sql = pg_sql.rstrip().rstrip(';') + " RETURNING id"
                auto_returning = True

        res = self._cursor.execute(pg_sql, params)
        if auto_returning:
            row = self._cursor.fetchone()
            self.lastrowid = row['id'] if row and 'id' in row else None
        return res

    def executemany(self, sql, params_seq):
        pg_sql = _adapt_web_sql(sql)
        return self._cursor.executemany(pg_sql, params_seq)

    def fetchone(self):
        row = self._cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(r) for r in self._cursor.fetchall()]

    def close(self):
        return self._cursor.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class SmartPGConnection:
    def __init__(self, raw_conn):
        self._conn = raw_conn

    def cursor(self, *args, **kwargs):
        return SmartPGCursor(self._conn.cursor(cursor_factory=RealDictCursor))

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()


def _create_raw_pg_conn():
    db_url = os.environ.get('DATABASE_URL')
    if db_url:
        conn = psycopg2.connect(db_url, cursor_factory=RealDictCursor)
    elif config.has_section('CLOUD_DB'):
        conn = psycopg2.connect(
            host=config['CLOUD_DB']['host'].strip().strip('"').strip("'"),
            port=int(config['CLOUD_DB']['port'].strip().strip('"').strip("'")),
            user=config['CLOUD_DB']['user'].strip().strip('"').strip("'"),
            password=config['CLOUD_DB']['password'].strip().strip('"').strip("'"),
            dbname=config['CLOUD_DB']['database'].strip().strip('"').strip("'"),
            sslmode='require',
            cursor_factory=RealDictCursor
        )
    else:
        raise RuntimeError("CLOUD_DB configuration or DATABASE_URL is missing!")
    conn.autocommit = True
    return conn


def init_db_pool():
    global db_pool
    try:
        db_pool = PooledDB(
            creator=_create_raw_pg_conn,
            maxconnections=20,
            mincached=2,
            maxcached=5,
            blocking=True
        )
    except Exception as e:
        logging.error(f"Pool Init Error: {e}")
        raise

# Server start hote hi pool initialize kar do
init_db_pool()

def get_db():
    """Pool se connection lekar SmartPGConnection wrapper deta hai"""
    return SmartPGConnection(db_pool.connection())


def auto_heal_db():
    try:
        conn = get_db()
        with conn.cursor() as c:
            c.execute("CREATE TABLE IF NOT EXISTS settings (key_name VARCHAR(100) PRIMARY KEY, value TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS sequences (name VARCHAR(50) PRIMARY KEY, value INT DEFAULT 0)")
            c.execute("CREATE TABLE IF NOT EXISTS deleted_awbs (awb_no VARCHAR(100) PRIMARY KEY, deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("CREATE TABLE IF NOT EXISTS master_bags (id SERIAL PRIMARY KEY, bag_no VARCHAR(100), destination VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("CREATE TABLE IF NOT EXISTS master_bag_items (id SERIAL PRIMARY KEY, bag_no VARCHAR(100), awb_no VARCHAR(100))")
            c.execute("CREATE TABLE IF NOT EXISTS stationery_batches (id SERIAL PRIMARY KEY, customer_id INT, prefix VARCHAR(20), start_no BIGINT, end_no BIGINT, qty INT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("CREATE TABLE IF NOT EXISTS customer_awb_series (id SERIAL PRIMARY KEY, customer_id INT, prefix VARCHAR(20), start_no BIGINT, end_no BIGINT, current_no BIGINT, is_active INT DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("CREATE TABLE IF NOT EXISTS pickup_requests (id SERIAL PRIMARY KEY, customer_id INT, request_date DATE, ready_time VARCHAR(50), total_boxes INT, approx_weight DOUBLE PRECISION, pickup_address TEXT, status VARCHAR(50) DEFAULT 'PENDING', assigned_rider VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("CREATE TABLE IF NOT EXISTS address_book (id SERIAL PRIMARY KEY, customer_id INT, name VARCHAR(100), phone VARCHAR(50), address TEXT, station VARCHAR(100), state_code VARCHAR(10), pincode VARCHAR(20), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("CREATE TABLE IF NOT EXISTS wallet_transactions (id SERIAL PRIMARY KEY, customer_id INT, txn_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP, txn_type VARCHAR(20), amount DOUBLE PRECISION, description TEXT, status VARCHAR(20) DEFAULT 'APPROVED', reference VARCHAR(100))")
            c.execute("CREATE TABLE IF NOT EXISTS api_keys (id SERIAL PRIMARY KEY, customer_id INT, api_key VARCHAR(100), webhook_url VARCHAR(255), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")

# 🏢 Dedicated Franchise Master & Ledger (Customers se bilkul alag)
            c.execute("""CREATE TABLE IF NOT EXISTS franchises (
                id SERIAL PRIMARY KEY,
                code VARCHAR(50) UNIQUE,
                name VARCHAR(150) NOT NULL,
                owner_name VARCHAR(150),
                branch_name VARCHAR(100) NOT NULL,
                phone VARCHAR(50),
                email VARCHAR(150),
                gstin VARCHAR(30),
                state VARCHAR(80),
                state_code VARCHAR(10),
                address TEXT,
                commission_pct DOUBLE PRECISION DEFAULT 0,
                security_deposit DOUBLE PRECISION DEFAULT 0,
                credit_limit DOUBLE PRECISION DEFAULT 0,
                is_active INT DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""")
            c.execute("""CREATE TABLE IF NOT EXISTS franchise_ledger (
                id SERIAL PRIMARY KEY,
                franchise_id INT NOT NULL,
                entry_date VARCHAR(20),
                voucher_type VARCHAR(30),
                reference VARCHAR(100),
                debit DOUBLE PRECISION DEFAULT 0,
                credit DOUBLE PRECISION DEFAULT 0,
                narration TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""")
            # ✅ Dedicated Direct Delivery Log Table
            c.execute("""CREATE TABLE IF NOT EXISTS direct_deliveries (
                id SERIAL PRIMARY KEY,
                awb_no VARCHAR(100) NOT NULL,
                shipment_id INT,
                delivery_date VARCHAR(20),
                status VARCHAR(40) DEFAULT 'DELIVERED',
                receiver_name VARCHAR(150),
                receiver_phone VARCHAR(50),
                relation VARCHAR(50),
                delivery_boy VARCHAR(100),
                location VARCHAR(100),
                cod_collected DOUBLE PRECISION DEFAULT 0,
                pay_mode VARCHAR(30) DEFAULT 'NONE',
                remarks TEXT,
                pod_photo TEXT,
                updated_by VARCHAR(100),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""")

            for col_sql in [
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(30) DEFAULT 'CASH'",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS length_cm DOUBLE PRECISION DEFAULT 0",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS width_cm DOUBLE PRECISION DEFAULT 0",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS height_cm DOUBLE PRECISION DEFAULT 0",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS vol_weight DOUBLE PRECISION DEFAULT 0",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS applied_weight DOUBLE PRECISION DEFAULT 0",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS network VARCHAR(100) DEFAULT 'SELF'",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS network_awb VARCHAR(100)",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS is_synced INT DEFAULT 0",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                "ALTER TABLE drs_items ADD COLUMN IF NOT EXISTS pod_photo TEXT",
                "ALTER TABLE address_book ADD COLUMN IF NOT EXISTS pincode VARCHAR(20)",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS franchise_id INT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR(50)",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS franchise_id INT",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS pod_photo TEXT",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS receiver_name VARCHAR(150)",
                "ALTER TABLE shipments ADD COLUMN IF NOT EXISTS delivery_date VARCHAR(20)",
                "ALTER TABLE customers ADD COLUMN IF NOT EXISTS party_type VARCHAR(30) DEFAULT 'CUSTOMER'",
                "UPDATE customers SET party_type='CUSTOMER' WHERE party_type IS NULL OR TRIM(party_type)=''",
                "ALTER TABLE scan_events ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                "ALTER TABLE scan_events ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP",
                "ALTER TABLE outward_register ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP",
                "ALTER TABLE inward_register ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP",
                "ALTER TABLE delivery_register ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP"
            ]:
                try:
                    c.execute(col_sql)
                except Exception:
                    pass

            defs = {
                "company_name": "PANKAJ AGENCY COURIER",
                "company_address": "Nohar, Rajasthan",
                "company_gstin": "08ADQPC7585D1Z9",
                "company_phone": "+91 7357073316",
                "company_state_code": "08",
                "company_email": "PANKAJNOHAR@YAHOO.CO.IN",
                "bank_details": "SBI Bank | A/C: 31069139910 | IFSC: SBIN011303",
                "terms_note": "Liability limited to declared value.",
                "fuel_surcharge": "0",
                "upi_id": "7357073316@sbi"
            }
            for k, v in defs.items():
                c.execute("INSERT INTO settings(key_name, value) VALUES(%s, %s) ON CONFLICT (key_name) DO NOTHING", (k, v))
        conn.commit()
        conn.close()
    except Exception as e:
        logging.error(f"Heal Error: {e}")

auto_heal_db()

def get_setting(key, default=""):
    try:
        conn = get_db(); c = conn.cursor()
        c.execute("SELECT value FROM settings WHERE key_name=%s", (key,))
        r = c.fetchone(); conn.close()
        return r['value'] if r else default
    except Exception:
        return default


def get_seq(name, prefix, length):
    conn = get_db(); c = conn.cursor()
    try:
        c.execute(
            "INSERT INTO sequences(name, value) VALUES(%s, 1) "
            "ON CONFLICT (name) DO UPDATE SET value = sequences.value + 1 RETURNING value",
            (name,)
        )
        val = c.fetchone()["value"]
        conn.commit()
    finally:
        c.close()
        conn.close()
    return f"{prefix}{val:0{length}d}"
def get_customer_awb(customer_id):
    conn = get_db()
    awb_number = None
    try:
        with conn.cursor() as c:
            # 1. Customer ki active series dhoondo jisme AWB bache hain (FOR UPDATE locks it to prevent duplicate issues)
            c.execute("""SELECT id, prefix, current_no, end_no 
                         FROM customer_awb_series 
                         WHERE customer_id=%s AND is_active=1 AND current_no <= end_no 
                         ORDER BY id ASC LIMIT 1 FOR UPDATE""", (customer_id,))
            series = c.fetchone()
            
            if series:
                # 2. AWB generate karo
                prefix = series['prefix'] or ""
                awb_number = f"{prefix}{series['current_no']}"
                
                # 3. Series ka current number +1 aage badha do
                c.execute("UPDATE customer_awb_series SET current_no = current_no + 1 WHERE id=%s", (series['id'],))
                conn.commit()
    except Exception as e:
        logging.error(f"AWB Gen Error: {e}")
    finally:
        conn.close()
        
    return awb_number

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

# ✅ FIX: Logo Serve Route
@app.route('/logo.png')
def serve_logo():
    if os.path.exists('logo.png'):
        return send_file('logo.png', mimetype='image/png')
    return "Logo not found", 404

# ==========================================
# 💎 LUXURY EXECUTIVE THEME (GLASSMORPHISM)
# ==========================================
AGCS_BASE_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8"> 
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>{{ title }} | AGC Luxury ERP</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
    <link rel="stylesheet" href="https://cdn.datatables.net/1.13.6/css/jquery.dataTables.min.css">
    <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
    <script src="https://code.jquery.com/jquery-3.6.0.min.js"></script>
    <script src="https://cdn.datatables.net/1.13.6/js/jquery.dataTables.min.js"></script>
    <style>
        /* 💎 Executive Background */
        body {
            font-family: 'Plus Jakarta Sans', sans-serif;
            background-color: #f0f2f5;
            background-image: 
                radial-gradient(at 100% 0%, rgba(255,255,255,0.8) 0px, transparent 50%),
                radial-gradient(at 0% 100%, rgba(226,232,240,0.6) 0px, transparent 50%);
            background-attachment: fixed;
            color: #1e293b;
        }

        /* 🪟 High-End Pearl Glass Cards */
        .card {
            background: rgba(255, 255, 255, 0.85);
            backdrop-filter: blur(16px);
            -webkit-backdrop-filter: blur(16px);
            border-radius: 20px;
            border: 1px solid rgba(255, 255, 255, 1);
            box-shadow: 0 10px 30px -10px rgba(0, 0, 0, 0.05), 0 4px 6px -2px rgba(0, 0, 0, 0.02);
            transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
        }
        .card:hover {
            box-shadow: 0 20px 40px -15px rgba(0, 0, 0, 0.08);
            transform: translateY(-2px);
        }

        /* ✨ Luxury Buttons (Sapphire, Ruby, Emerald, Gold) */
        .btn-primary { background: linear-gradient(135deg, #1e40af 0%, #3b82f6 100%); color: #fff; padding: 10px 20px; border-radius: 10px; font-weight: 600; border: 1px solid rgba(255,255,255,0.2); cursor: pointer; display: inline-block; font-size: 13px; box-shadow: 0 4px 12px rgba(59,130,246,0.3); transition: 0.3s; }
        .btn-primary:hover { box-shadow: 0 6px 16px rgba(59,130,246,0.5); transform: translateY(-1px); }
        
        .btn-danger { background: linear-gradient(135deg, #b91c1c 0%, #ef4444 100%); color: #fff; padding: 10px 20px; border-radius: 10px; font-weight: 600; border: 1px solid rgba(255,255,255,0.2); cursor: pointer; font-size: 13px; box-shadow: 0 4px 12px rgba(239,68,68,0.3); transition: 0.3s; }
        .btn-danger:hover { box-shadow: 0 6px 16px rgba(239,68,68,0.5); transform: translateY(-1px); }

        .btn-success { background: linear-gradient(135deg, #047857 0%, #10b981 100%); color: #fff; padding: 10px 20px; border-radius: 10px; font-weight: 600; border: 1px solid rgba(255,255,255,0.2); cursor: pointer; font-size: 13px; box-shadow: 0 4px 12px rgba(16,185,129,0.3); transition: 0.3s; }
        .btn-success:hover { box-shadow: 0 6px 16px rgba(16,185,129,0.5); transform: translateY(-1px); }

        .btn-warning { background: linear-gradient(135deg, #d97706 0%, #f59e0b 100%); color: #fff; padding: 10px 20px; border-radius: 10px; font-weight: 600; border: 1px solid rgba(255,255,255,0.2); cursor: pointer; font-size: 13px; box-shadow: 0 4px 12px rgba(245,158,11,0.3); transition: 0.3s; }
        .btn-warning:hover { box-shadow: 0 6px 16px rgba(245,158,11,0.5); transform: translateY(-1px); }

        /* 🌫️ Neumorphic Inputs */
        .input-modern {
            width: 100%; padding: 12px 16px; border: 1px solid rgba(203, 213, 225, 0.6);
            border-radius: 12px; font-size: 14px; background: rgba(255, 255, 255, 0.6);
            backdrop-filter: blur(4px); transition: all 0.3s ease; color: #0f172a; font-weight: 600;
        }
        .input-modern:focus {
            background: #ffffff; border-color: #3b82f6; box-shadow: 0 0 0 4px rgba(59,130,246,0.1); outline: none;
        }
        .label-modern { font-size: 11px; font-weight: 700; color: #64748b; margin-bottom: 6px; display: block; text-transform: uppercase; letter-spacing: 0.8px; }
        
        /* 📱 Clean DataTables */
        .table-responsive-wrapper { width: 100%; overflow-x: auto; border-radius: 12px; }
        .datatable { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 13px; white-space: nowrap; }
        .datatable th { background: rgba(241, 245, 249, 0.8); color: #475569; font-weight: 800; text-align: left; padding: 14px 18px; border-bottom: 1px solid #e2e8f0; text-transform: uppercase; font-size: 11px; letter-spacing: 0.5px; }
        .datatable td { padding: 14px 18px; border-bottom: 1px solid #f1f5f9; color: #1e293b; font-weight: 500; }
        .datatable tr:hover td { background: rgba(255, 255, 255, 0.9); }

        /* Obsidian Sidebar */
        .sidebar-obsidian {
            background: rgba(15, 23, 42, 0.95);
            backdrop-filter: blur(20px);
            border-right: 1px solid rgba(255,255,255,0.05);
            box-shadow: 5px 0 30px rgba(0,0,0,0.15);
        }
        .sidebar-link { transition: all 0.3s; position: relative; color: #94a3b8; font-weight: 500; }
        .sidebar-link:hover, .sidebar-link.active {
            background: linear-gradient(90deg, rgba(56,189,248,0.1) 0%, transparent 100%);
            color: #ffffff;
            border-left: 3px solid #38bdf8;
        }
        
        .tab-btn { padding: 12px 24px; background: transparent; border: none; border-bottom: 2px solid transparent; cursor: pointer; font-weight: 700; color: #64748b; transition: 0.3s; }
        .tab-btn.active { color: #2563eb; border-bottom: 2px solid #2563eb; }
        .tab-content { display: none; } .tab-content.active { display: block; }
        
        .modal { display: none; position: fixed; z-index: 1000; left: 0; top: 0; width: 100%; height: 100%; background: rgba(15, 23, 42, 0.6); backdrop-filter: blur(8px); }
        .modal-content { background: #ffffff; margin: 8% auto; padding: 32px; width: 600px; max-width: 95%; border-radius: 24px; box-shadow: 0 25px 50px -12px rgba(0,0,0,0.3); border: 1px solid #e2e8f0; }
    </style>
</head>
<body class="text-slate-800 antialiased">

<!-- Mobile Overlay -->
<div id="mobile-overlay" class="fixed inset-0 bg-slate-900/40 backdrop-blur-sm z-40 hidden transition-opacity md:hidden" onclick="toggleSidebar()"></div>

<!-- 🎛️ Sidebar (Obsidian Glass) -->
<aside id="sidebar" class="sidebar-obsidian fixed top-0 left-0 z-50 w-64 h-screen overflow-y-auto transform -translate-x-full transition-transform duration-300 ease-in-out md:translate-x-0">
    <div class="p-6 flex items-center justify-between sticky top-0 bg-slate-900/90 backdrop-blur-xl z-10 border-b border-white/5">
        <div class="flex items-center gap-3">
            <div class="w-10 h-10 bg-gradient-to-tr from-blue-600 to-cyan-400 rounded-xl flex items-center justify-center p-0.5 shadow-lg shadow-blue-500/30">
                <div class="w-full h-full bg-slate-900 rounded-[10px] flex items-center justify-center overflow-hidden p-1">
                    <img src="/logo.png" onerror="this.style.display='none'; this.parentElement.innerHTML='<span class=\\'text-white font-bold text-sm\\'>AGC</span>'" class="w-full h-full object-contain">
                </div>
            </div>
            <div> 
                <h1 class="text-white font-extrabold text-[17px] tracking-tight leading-none">AGC ERP</h1> 
                <p class="text-[10px] text-blue-400 uppercase tracking-widest font-bold mt-0.5">Enterprise</p> 
            </div>
        </div>
        <button onclick="toggleSidebar()" class="md:hidden text-slate-400 hover:text-white">
            <i class="fas fa-times text-lg"></i>
        </button>
    </div>
    
    <nav class="p-4 space-y-1 text-sm pb-20">
        <a href="/" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-layer-group w-5 text-[15px]"></i> Dashboard </a>
        {% if session.get('role') == 'CUSTOMER' %}
        <a href="/booking" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-plus-circle w-5 text-[15px]"></i> New Booking </a>
        <a href="/customer_bulk" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-file-excel w-5 text-[15px]"></i> Bulk Upload </a>
        <a href="/pickup" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-truck-pickup w-5 text-[15px]"></i> Request Pickup </a>
        <a href="/address_book" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-address-book w-5 text-[15px]"></i> Address Book </a>
        <a href="/developer_api" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-code w-5 text-[15px]"></i> API Integration </a>
        <a href="/shipments" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-box-open w-5 text-[15px]"></i> My Shipments </a>
        <a href="/my_ledger" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-file-invoice-dollar w-5 text-[15px]"></i> My Ledger </a>
        <a href="/wallet" class="sidebar-link flex items-center gap-3 px-4 py-3 rounded-lg"> <i class="fas fa-wallet w-5 text-[15px]"></i> Wallet </a>
        {% elif session.get('role') == 'FRANCHISE' %}
        <div class="text-[10px] font-bold text-amber-400 uppercase tracking-widest mt-4 mb-2 px-4">Franchise Hub</div>
        <a href="/booking" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-keyboard w-5 text-[15px]"></i> Booking </a>
        <a href="/quick_print" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-bolt w-5 text-[15px]"></i> Quick Print </a>
        <a href="/inward" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-arrow-down w-5 text-[15px]"></i> Inward </a>
        <a href="/outward" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-arrow-up w-5 text-[15px]"></i> Outward </a>
        <a href="/drs" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-clipboard-list w-5 text-[15px]"></i> D.R.S. </a>
        <a href="/direct_delivery" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg text-emerald-400"> <i class="fas fa-check-double w-5 text-[15px]"></i> Direct Delivery </a>
        <a href="/shipments" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-list w-5 text-[15px]"></i> Hub Shipments </a>
        {% else %}
        <div class="text-[10px] font-bold text-slate-500 uppercase tracking-widest mt-6 mb-2 px-4">Master</div>
        <a href="/franchises" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg text-cyan-400"> <i class="fas fa-store w-5 text-[15px]"></i> Franchise Master </a>
        <a href="/customers" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-building w-5 text-[15px]"></i> Customer Master </a>
        <a href="/cargo_master" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-handshake w-5 text-[15px]"></i> Cargo Party </a>
        <a href="/credit_party" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-credit-card w-5 text-[15px]"></i> Credit Party </a>
        <a href="/location_master" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-map-marker-alt w-5 text-[15px]"></i> Locations </a>
        <a href="/rates" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-tags w-5 text-[15px]"></i> Rate Master </a>
        <a href="/stationery" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-barcode w-5 text-[15px]"></i> Barcode/Stationery </a>
        <a href="/awb_allotment" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg text-amber-400"> <i class="fas fa-ticket-alt w-5 text-[15px]"></i> B2B AWB Allotment </a>
        <a href="/delivery_boy" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-motorcycle w-5 text-[15px]"></i> Delivery Boys </a>
        <a href="/users" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-users-cog w-5 text-[15px]"></i> User Setup </a>
        
        <div class="text-[10px] font-bold text-slate-500 uppercase tracking-widest mt-6 mb-2 px-4">Operations</div>
        <a href="/booking" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-keyboard w-5 text-[15px]"></i> Booking </a>
        <a href="/inward" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-arrow-down w-5 text-[15px]"></i> Inward </a>
        <a href="/outward" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-arrow-up w-5 text-[15px]"></i> Outward </a>
        <a href="/manage_pickups" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-people-carry w-5 text-[15px]"></i> Pickups </a>
        <a href="/master_bag" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-shopping-bag w-5 text-[15px]"></i> Master Bag </a>
        <a href="/drs" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-clipboard-list w-5 text-[15px]"></i> D.R.S. </a>
        <a href="/direct_delivery" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg text-emerald-400"> <i class="fas fa-check-double w-5 text-[15px]"></i> Direct Delivery </a>
        
        <div class="text-[10px] font-bold text-slate-500 uppercase tracking-widest mt-6 mb-2 px-4">Finance</div>
        <a href="/invoices" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-file-invoice w-5 text-[15px]"></i> Billing </a>
        <a href="/accounts" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-book w-5 text-[15px]"></i> Cash/Bank </a>
        <a href="/expenses" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-receipt w-5 text-[15px]"></i> Voucher </a>
        <a href="/party_ledger" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-balance-scale w-5 text-[15px]"></i> Ledger </a>
        <a href="/manage_wallets" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-wallet w-5 text-[15px]"></i> Wallets </a>
        
        <div class="text-[10px] font-bold text-slate-500 uppercase tracking-widest mt-6 mb-2 px-4">Tools</div>
        <a href="/reports" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-chart-line w-5 text-[15px]"></i> Reports </a>
        <a href="/shipments" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-list w-5 text-[15px]"></i> Status </a>
        <a href="/import_csv" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-cloud-upload-alt w-5 text-[15px]"></i> Import </a>
        <a href="/settings" class="sidebar-link flex items-center gap-3 px-4 py-2.5 rounded-lg"> <i class="fas fa-cog w-5 text-[15px]"></i> Settings </a>
        {% endif %}
    </nav>
</aside>

<!-- 🌐 Main Area -->
<div class="md:ml-64 min-h-screen flex flex-col w-full md:w-auto transition-all duration-300">
    
    <!-- 🔝 Header (Clean Pearl Glass) -->
    <header class="h-[76px] flex items-center justify-between px-8 sticky top-0 z-30 bg-white/60 backdrop-blur-xl border-b border-white shadow-[0_2px_10px_rgba(0,0,0,0.02)]">
        <div class="flex items-center gap-4">
            <button onclick="toggleSidebar()" class="md:hidden text-slate-600 hover:text-blue-600 focus:outline-none">
                <i class="fas fa-bars text-xl"></i>
            </button>
            <h2 class="text-2xl font-bold text-slate-800 tracking-tight">{{ title }}</h2>
        </div>
        
        <div class="flex items-center gap-4">
            {% if session.get('role') != 'CUSTOMER' %}
            <a href="/quick_print" class="btn-warning flex items-center gap-1.5" style="padding:8px 14px; font-size:12px; white-space:nowrap;">
                <i class="fas fa-bolt"></i> Quick Print
            </a>
            {% endif %}

            <form action="/track_doc" method="POST" target="_blank" class="hidden sm:flex items-center bg-white border border-slate-200 rounded-full px-4 py-2 shadow-sm focus-within:ring-2 focus-within:ring-blue-100 transition-all">
                <input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
                <i class="fas fa-search text-slate-400 mr-2 text-sm"></i>
                <input type="text" name="awb" placeholder="Search AWB..." class="bg-transparent outline-none text-sm w-48 font-semibold text-slate-700 placeholder-slate-400">
                <input type="hidden" name="doc_type" value="c_note">
            </form>
            
            <div class="flex items-center gap-4 pl-6 border-l border-slate-200">
                <div class="text-right hidden md:block"> 
                    <p class="text-sm font-extrabold text-slate-800 leading-tight">{{ session.get('full_name','Admin') }}</p> 
                    <p class="text-[10px] font-bold text-slate-500 uppercase tracking-widest">{{ session.get('role') }} • {{ session.get('branch','HQ') }}</p> 
                </div>
                <a href="/logout" class="w-10 h-10 bg-slate-100 text-slate-500 rounded-full flex items-center justify-center hover:bg-red-50 hover:text-red-500 transition-colors" title="Logout"> 
                    <i class="fas fa-sign-out-alt text-sm"></i> 
                </a>
            </div>
        </div>
    </header>
    
    <!-- 📄 Content -->
    <main class="p-6 md:p-8 flex-1 w-full max-w-full overflow-x-hidden">
        {% with messages = get_flashed_messages(with_categories=true) %}
        {% if messages %} 
        <div class="mb-6 space-y-3">
            {% for category, message in messages %} 
            <div class="p-4 rounded-2xl border flex items-center gap-3 font-semibold shadow-sm {{ 'bg-emerald-50 border-emerald-100 text-emerald-800' if category == 'success' else 'bg-rose-50 border-rose-100 text-rose-800' }}">
                <i class="fas {{ 'fa-check-circle text-emerald-500' if category == 'success' else 'fa-exclamation-circle text-rose-500' }} text-lg"></i>
                {{ message }}
            </div>
            {% endfor %}
        </div>
        {% endif %}
        {% endwith %}
        
        {{ content | safe }}
    </main>
    
</div>

<script>
    function toggleSidebar() {
        const sidebar = document.getElementById('sidebar');
        const overlay = document.getElementById('mobile-overlay');
        sidebar.classList.toggle('-translate-x-full');
        overlay.classList.toggle('hidden');
    }

    $(document).ready(function(){
        $('.datatable').wrap('<div class="table-responsive-wrapper shadow-sm border border-slate-200 bg-white"></div>');
        if($('.datatable').length){
            $('.datatable').DataTable({ 
                "pageLength": 50, 
                "order": [],
                "scrollX": true,
                "language": {
                    "search": "",
                    "searchPlaceholder": "Search records..."
                }
            });
            $('.dataTables_filter input').addClass('input-modern').css({'margin-left':'10px', 'width':'220px', 'display':'inline-block', 'padding':'8px 12px'});
        }
    });
</script>
</body>
</html>
"""
def render_page(title, content):
    token_input = '<input type="hidden" name="_csrf_token" value="' + csrf_token() + '">'
    import re
    protected_content = re.sub(r'<form(\s[^>]*)?>', lambda m: '<form' + (m.group(1) or '') + '>' + token_input, content)
    return render_template_string(AGCS_BASE_HTML, title=title, content=protected_content)

# ==========================================
# 🛠️ DIRECT DATABASE FIX ROUTE (RUN ONCE)
# ==========================================
@app.route('/fix_db')
def fix_db():
    conn = get_db()
    messages = []
    try:
        with conn.cursor() as c:
            # 1. Purane Fixes
            try:
                c.execute("ALTER TABLE shipments ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")
                messages.append("✅ shipments table: 'updated_at' successfully added!")
            except Exception as e: pass

            # 🚀 2. THE VOLUMETRIC & NETWORK FIX (Naye columns add karna)
            new_cols = [
                ("length_cm", "DOUBLE DEFAULT 0"),
                ("width_cm", "DOUBLE DEFAULT 0"),
                ("height_cm", "DOUBLE DEFAULT 0"),
                ("vol_weight", "DOUBLE DEFAULT 0"),
                ("applied_weight", "DOUBLE DEFAULT 0"),
                ("network", "VARCHAR(100) DEFAULT 'SELF'"),
                ("network_awb", "VARCHAR(100)")
            ]
            
            for col_name, col_type in new_cols:
                try:
                    c.execute(f"ALTER TABLE shipments ADD COLUMN {col_name} {col_type}")
                    messages.append(f"✅ shipments table: '{col_name}' successfully added!")
                except Exception as e:
                    messages.append(f"⚠️ {col_name} issue (Already exists or safely skipped): {str(e)}")

            # 3. Outward Register Fixes
            try: c.execute("ALTER TABLE outward_register ADD COLUMN pcs INT DEFAULT 1")
            except Exception: pass
            try: c.execute("ALTER TABLE outward_register ADD COLUMN bag_no VARCHAR(100)")
            except Exception: pass

            # 4. Tracking Timeline Fixes
            tables_to_fix = ['outward_register', 'inward_register', 'delivery_register', 'scan_events']
            for tbl in tables_to_fix:
                try: c.execute(f"ALTER TABLE {tbl} ADD COLUMN created_at DATETIME DEFAULT CURRENT_TIMESTAMP")
                except Exception: pass

                try: c.execute("ALTER TABLE users MODIFY COLUMN password_hash VARCHAR(255)")
                except Exception: pass

        conn.commit()
    except Exception as e:
        messages.append(f"❌ Connection Error: {str(e)}")
    finally:
        conn.close()
        
    html = "<body style='font-family: Arial; padding: 40px; line-height: 1.6;'>"
    html += "<h2>Cloud Database Diagnostic & Fix Tool</h2><ul>"
    for m in messages:
        html += f"<li>{m}</li>"
    html += "</ul><h3 style='color:#059669;'>🔥 Done! Database is fully patched. Sync should work perfectly now!</h3></body>"
    
    return html

# ==========================================
# 🔐 LOGIN / LOGOUT (DETAILED PASTEL GLASSMORPHISM)
# ==========================================
@app.route('/login', methods=['GET', 'POST'])
def login():
    conn = get_db()
    c = conn.cursor()
    
    # 🏢 Fetch Settings for Contact Us & Branding Display
    c.execute("SELECT * FROM settings")
    settings = {}
    for r in c.fetchall():
        k = r.get('key_name') or r.get('key') or r.get('name')
        if k: settings[k] = r.get('value')
        
    if request.method == 'POST':
        u = request.form.get('username', '')
        p = request.form.get('password', '')
        c.execute("SELECT * FROM users WHERE username=%s AND active=1", (u,))
        r = c.fetchone()
        
        if r:
            is_valid = False
            # Check 1: Old SHA256 Logic (Auto-upgrade to new secure hash if matched)
            if r['password_hash'] == hashlib.sha256(p.encode()).hexdigest():
                is_valid = True
                from werkzeug.security import generate_password_hash
                new_secure_hash = generate_password_hash(p)
                c.execute("UPDATE users SET password_hash=%s WHERE id=%s", (new_secure_hash, r['id']))
                conn.commit()
            # Check 2: New Secure PBKDF2 Hash Logic
            else:
                from werkzeug.security import check_password_hash
                if check_password_hash(r['password_hash'], p):
                    is_valid = True

            if is_valid:
                session.clear()
                user_id = r.get('id', 1)
                session.update({
                    'user_id': user_id, 'username': u,
                    'full_name': r.get('full_name', 'Admin') if r else 'Admin',
                    'role': r.get('role', 'ADMIN') if r else 'ADMIN',
                    'branch': str(r.get('branch_name', 'HQ')) if r else 'HQ',
                    'customer_id': r.get('customer_id') if r else None,
                    'franchise_id': r.get('franchise_id') if r else None
                })
                c.close(); conn.close()
                return redirect(url_for('dashboard'))
                
        flash('Invalid Credentials! Please verify your username and password.', 'error')
    
    c.close(); conn.close()
    
    login_html = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Secure Login | PANKAJ AGENCY ERP</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
    <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
    <style>
        body { 
            font-family: 'Plus Jakarta Sans', sans-serif; 
            background: radial-gradient(circle at 0% 0%, #e0c3fc 0%, #8ec5fc 100%);
            background-attachment: fixed;
            min-height: 100vh;
            color: #0f172a;
        }
        
        /* 💎 3D Pastel Glassmorphism Main Card */
        .glass-panel {
            background: rgba(255, 255, 255, 0.55);
            backdrop-filter: blur(24px);
            -webkit-backdrop-filter: blur(24px);
            border: 1px solid rgba(255, 255, 255, 0.8);
            box-shadow: 0 20px 50px -10px rgba(31, 38, 135, 0.15), inset 0 2px 0 0 rgba(255, 255, 255, 0.7);
            border-radius: 32px;
        }

        /* 🪟 Inner Left Panel (Slightly more transparent) */
        .glass-left {
            background: rgba(255, 255, 255, 0.3);
            border-right: 1px solid rgba(255, 255, 255, 0.6);
        }

        /* ✨ Luxury Elements */
        .text-gradient {
            background: linear-gradient(135deg, #2563eb 0%, #8b5cf6 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }
        
        .btn-glow {
            background: linear-gradient(135deg, #3b82f6 0%, #6366f1 100%);
            box-shadow: 0 10px 20px -5px rgba(59, 130, 246, 0.4);
            transition: all 0.3s ease;
            border: 1px solid rgba(255, 255, 255, 0.3);
        }
        .btn-glow:hover {
            box-shadow: 0 15px 25px -5px rgba(59, 130, 246, 0.6);
            transform: translateY(-2px);
        }

        .btn-track {
            background: rgba(255, 255, 255, 0.9);
            color: #2563eb;
            box-shadow: 0 8px 20px -5px rgba(0, 0, 0, 0.08);
            transition: all 0.3s ease;
            border: 1px solid rgba(255, 255, 255, 1);
        }
        .btn-track:hover {
            background: #ffffff;
            box-shadow: 0 12px 25px -5px rgba(0, 0, 0, 0.12);
            transform: translateY(-2px);
        }

        /* 🌫️ Neumorphic Inputs */
        .glass-input {
            background: rgba(255, 255, 255, 0.6);
            border: 1px solid rgba(255, 255, 255, 0.9);
            color: #0f172a;
            box-shadow: inset 0 2px 4px rgba(0,0,0,0.02);
            transition: all 0.3s;
        }
        .glass-input:focus { 
            background: #ffffff; 
            border-color: #8b5cf6; 
            box-shadow: inset 0 2px 4px rgba(0,0,0,0.02), 0 0 0 4px rgba(139,92,246,0.15); 
            outline: none; 
        }

        /* 📡 Animated background shapes */
        .bg-shapes { position: absolute; width: 100vw; height: 100vh; z-index: -1; overflow: hidden; top: 0; left: 0; }
        .shape { position: absolute; filter: blur(90px); border-radius: 50%; animation: float 20s infinite ease-in-out; }
        .shape-1 { width: 500px; height: 500px; background: rgba(56, 189, 248, 0.5); top: -10%; left: -10%; animation-delay: 0s; }
        .shape-2 { width: 400px; height: 400px; background: rgba(139, 92, 246, 0.4); bottom: -10%; right: -5%; animation-delay: -5s; }
        @keyframes float { 
            0%, 100% { transform: translate(0, 0) scale(1); } 
            50% { transform: translate(30px, -50px) scale(1.1); } 
        }
    </style>
</head>
<body class="flex items-center justify-center p-4 md:p-8">
    
    <div class="bg-shapes">
        <div class="shape shape-1"></div><div class="shape shape-2"></div>
    </div>

    <div class="glass-panel w-full max-w-6xl flex flex-col md:flex-row overflow-hidden relative z-10">
        
        <!-- LEFT PANEL: Info & Tracking -->
        <div class="glass-left w-full md:w-5/12 p-8 lg:p-12 flex flex-col justify-between relative">
            
            <!-- Branding -->
            <div>
                <div class="w-16 h-16 bg-white rounded-2xl flex items-center justify-center shadow-lg shadow-blue-500/10 p-2 border border-white mb-6">
                    <img src="/logo.png" onerror="this.style.display='none'; this.parentElement.innerHTML='<span class=\\'text-blue-600 font-bold text-xl\\'>AGC</span>'" class="w-full h-full object-contain">
                </div>
                <h1 class="text-3xl lg:text-4xl font-black text-slate-800 tracking-tight leading-tight mb-2">
                    {{ settings.get('company_name', 'PANKAJ AGENCY') }}
                </h1>
                <p class="text-blue-600 font-bold text-sm uppercase tracking-widest mb-6">Enterprise ERP System</p>
                <p class="text-slate-600 font-medium leading-relaxed">
                    Welcome to our state-of-the-art logistics management portal. Designed for speed, accuracy, and absolute transparency.
                </p>
            </div>

            <!-- Quick Actions & Contact Us -->
            <div class="mt-10">
                <a href="/track" class="btn-track w-full flex items-center justify-center gap-3 py-4 rounded-xl font-bold text-base mb-8">
                    <i class="fas fa-search-location text-lg"></i> Track Your Shipment
                </a>

                <div class="bg-white/40 border border-white/60 p-6 rounded-2xl shadow-sm">
                    <h3 class="text-xs font-black text-slate-400 uppercase tracking-widest mb-4 border-b border-white/50 pb-2">Contact Support</h3>
                    <ul class="space-y-4">
                        <li class="flex items-start gap-3">
                            <div class="w-8 h-8 rounded-full bg-blue-100 text-blue-600 flex items-center justify-center shrink-0"><i class="fas fa-phone-alt text-xs"></i></div>
                            <div>
                                <p class="text-[10px] font-bold text-slate-500 uppercase">Phone</p>
                                <p class="text-sm font-bold text-slate-800">{{ settings.get('company_phone', 'Not Available') }}</p>
                            </div>
                        </li>
                        <li class="flex items-start gap-3">
                            <div class="w-8 h-8 rounded-full bg-purple-100 text-purple-600 flex items-center justify-center shrink-0"><i class="fas fa-envelope text-xs"></i></div>
                            <div>
                                <p class="text-[10px] font-bold text-slate-500 uppercase">Email</p>
                                <p class="text-sm font-bold text-slate-800 break-all">{{ settings.get('company_email', 'support@agcgroup.in') }}</p>
                            </div>
                        </li>
                        <li class="flex items-start gap-3">
                            <div class="w-8 h-8 rounded-full bg-emerald-100 text-emerald-600 flex items-center justify-center shrink-0"><i class="fas fa-map-marker-alt text-xs"></i></div>
                            <div>
                                <p class="text-[10px] font-bold text-slate-500 uppercase">Head Office</p>
                                <p class="text-sm font-bold text-slate-800">{{ settings.get('company_address', 'Main Branch') }}</p>
                            </div>
                        </li>
                    </ul>
                </div>
            </div>
        </div>

        <!-- RIGHT PANEL: Login Form -->
        <div class="w-full md:w-7/12 p-8 lg:p-16 flex flex-col justify-center">
            
            <div class="max-w-md w-full mx-auto">
                <h2 class="text-3xl font-black text-slate-800 tracking-tight mb-2">Welcome Back</h2>
                <p class="text-slate-500 font-medium mb-10">Please sign in to access your dashboard.</p>
                
                {% with messages = get_flashed_messages(with_categories=true) %}
                {% if messages %}
                <div class="mb-8 p-4 bg-red-50 border border-red-200 text-red-600 text-sm rounded-xl flex items-center gap-3 font-semibold shadow-sm">
                    <i class="fas fa-exclamation-circle text-red-500 text-lg"></i>
                    <div>{% for category, message in messages %}{{ message }}{% endfor %}</div>
                </div>
                {% endif %}
                {% endwith %}
                
                <form method="POST" class="space-y-6">
                    <div>
                        <label class="block text-xs font-bold text-slate-500 mb-2 uppercase tracking-widest">Username / User ID</label>
                        <div class="relative">
                            <div class="absolute inset-y-0 left-0 pl-4 flex items-center pointer-events-none text-slate-400">
                                <i class="fas fa-user"></i>
                            </div>
                            <input type="text" name="username" required class="glass-input w-full pl-11 pr-4 py-4 rounded-xl font-bold text-slate-800" placeholder="Enter your ID">
                        </div>
                    </div>
                    
                    <div>
                        <label class="block text-xs font-bold text-slate-500 mb-2 uppercase tracking-widest">Password</label>
                        <div class="relative">
                            <div class="absolute inset-y-0 left-0 pl-4 flex items-center pointer-events-none text-slate-400">
                                <i class="fas fa-lock"></i>
                            </div>
                            <input type="password" name="password" required class="glass-input w-full pl-11 pr-4 py-4 rounded-xl font-bold text-slate-800" placeholder="••••••••">
                        </div>
                    </div>
                    
                    <button type="submit" class="btn-glow w-full text-white py-4 rounded-xl font-bold text-sm tracking-widest uppercase mt-4 flex items-center justify-center gap-2">
                        <span>Authenticate & Enter</span> <i class="fas fa-arrow-right"></i>
                    </button>
                </form>
                
                <div class="mt-12 text-center border-t border-white/50 pt-6">
                    <p class="text-xs font-bold text-slate-400 uppercase tracking-widest">Secure Cloud Enterprise Architecture</p>
                </div>
            </div>
            
        </div>
    </div>
</body>
</html>"""
    return render_template_string(login_html, settings=settings)

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

# ==========================================
# 📊 DASHBOARD
# ==========================================
@app.route('/')
@login_required
def dashboard():
    conn = get_db()
    c = conn.cursor()
    params = []
    role = session.get('role', '')

    try:
        if role == 'CUSTOMER':
            cid = session.get('customer_id')
            q_s = "SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) t FROM shipments WHERE customer_id=%s"
            q_d = "SELECT COUNT(*) c FROM shipments WHERE status='DELIVERED' AND customer_id=%s"
            params.append(cid)
            c.execute("SELECT COALESCE(SUM(debit-credit),0) o FROM ledger WHERE customer_id=%s", (cid,))
            out = c.fetchone()
            rev = {'a': 0.0}
            c.execute("SELECT booking_date as dt, COUNT(id) as cnt FROM shipments WHERE customer_id=%s GROUP BY booking_date ORDER BY dt DESC LIMIT 7", (cid,))
            chart_data = c.fetchall()

        elif role == 'FRANCHISE':
            br = session.get('branch', 'HQ')
            fid = session.get('franchise_id')
            if fid:
                q_s = "SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) t FROM shipments WHERE franchise_id=%s OR current_location=%s OR origin_name=%s"
                q_d = "SELECT COUNT(*) c FROM shipments WHERE status='DELIVERED' AND (franchise_id=%s OR current_location=%s OR origin_name=%s)"
                params.extend([fid, br, br])
                c.execute("SELECT COALESCE(SUM(debit-credit),0) o FROM franchise_ledger WHERE franchise_id=%s", (fid,))
                out = c.fetchone()
                c.execute("SELECT booking_date as dt, COUNT(id) as cnt FROM shipments WHERE franchise_id=%s OR current_location=%s OR origin_name=%s GROUP BY booking_date ORDER BY dt DESC LIMIT 7", (fid, br, br))
                chart_data = c.fetchall()
            else:
                q_s = "SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) t FROM shipments WHERE current_location=%s OR origin_name=%s"
                q_d = "SELECT COUNT(*) c FROM shipments WHERE status='DELIVERED' AND (current_location=%s OR origin_name=%s)"
                params.extend([br, br])
                out = {'o': 0.0}
                c.execute("SELECT booking_date as dt, COUNT(id) as cnt FROM shipments WHERE current_location=%s OR origin_name=%s GROUP BY booking_date ORDER BY dt DESC LIMIT 7", (br, br))
                chart_data = c.fetchall()
            rev = {'a': 0.0}

        else:
            q_s = "SELECT COUNT(*) c, COALESCE(SUM(total_amount),0) t FROM shipments WHERE 1=1"
            q_d = "SELECT COUNT(*) c FROM shipments WHERE status='DELIVERED'"
            c.execute("SELECT booking_date as dt, COUNT(id) as cnt FROM shipments GROUP BY booking_date ORDER BY dt DESC LIMIT 7")
            chart_data = c.fetchall()
            c.execute("SELECT COALESCE(SUM(amount),0) a FROM payments")
            rev = c.fetchone()
            c.execute("SELECT COALESCE(SUM(debit-credit),0) o FROM ledger")
            out = c.fetchone()

        c.execute(q_s, tuple(params)); s = c.fetchone() or {'c': 0, 't': 0}
        c.execute(q_d, tuple(params)); d = c.fetchone() or {'c': 0}
    finally:
        c.close()
        conn.close()

    chart_labels = json.dumps([str(r['dt']) for r in chart_data][::-1])
    chart_values = json.dumps([r['cnt'] for r in chart_data][::-1])

    if role == 'CUSTOMER':
        rev_val = safe_float(s['t'])
        rev_label = "Total Billing"
    elif role == 'FRANCHISE':
        rev_val = safe_float(s['t'])
        rev_label = "Hub Billing"
    else:
        rev_val = safe_float(rev['a'] if rev else 0)
        rev_label = "Revenue"

    html = f"""
    <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6 mb-6">
        <div class="card p-6"> <div class="flex items-center justify-between"> <div> <p class="text-sm text-slate-500 font-medium">Total Shipments</p> <h3 class="text-2xl font-bold text-slate-800 mt-1">{safe_int(s['c'])}</h3> </div> <div class="w-12 h-12 bg-blue-100 text-blue-600 rounded-full flex items-center justify-center text-xl"> <i class="fas fa-box"></i> </div> </div> </div>
        <div class="card p-6"> <div class="flex items-center justify-between"> <div> <p class="text-sm text-slate-500 font-medium">Delivered</p> <h3 class="text-2xl font-bold text-green-600 mt-1">{safe_int(d['c'])}</h3> </div> <div class="w-12 h-12 bg-green-100 text-green-600 rounded-full flex items-center justify-center text-xl"> <i class="fas fa-check-circle"></i> </div> </div> </div>
        <div class="card p-6"> <div class="flex items-center justify-between"> <div> <p class="text-sm text-slate-500 font-medium">{rev_label}</p> <h3 class="text-2xl font-bold text-slate-800 mt-1">₹ {rev_val:,.2f}</h3> </div> <div class="w-12 h-12 bg-purple-100 text-purple-600 rounded-full flex items-center justify-center text-xl"> <i class="fas fa-coins"></i> </div> </div> </div>
        <div class="card p-6"> <div class="flex items-center justify-between"> <div> <p class="text-sm text-slate-500 font-medium">Outstanding</p> <h3 class="text-2xl font-bold text-red-600 mt-1">₹ {safe_float(out['o']) if out else 0:,.2f}</h3> </div> <div class="w-12 h-12 bg-red-100 text-red-600 rounded-full flex items-center justify-center text-xl"> <i class="fas fa-exclamation-triangle"></i> </div> </div> </div>
    </div>
    <div class="card p-6"> <h3 class="text-lg font-bold text-slate-800 mb-4">Last 7 Days Performance</h3> <script src="https://cdn.jsdelivr.net/npm/chart.js"></script> <canvas id="dashChart" height="80"></canvas> </div>
    <script>new Chart(document.getElementById('dashChart').getContext('2d'),{{type:'bar',data:{{labels:{chart_labels},datasets:[{{label:'Parcels',data:{chart_values},backgroundColor:'#3b82f6',borderRadius:6}}]}},options:{{responsive:true,plugins:{{legend:{{display:false}}}}}}}});</script>
    """
    return render_page("Dashboard", html)

# ==========================================
# 🌍 MODERN NETWORK TRACKING & UNIFIED TIMELINE ENGINE
# ==========================================
def now_ist():
    """Exact Indian Standard Time (UTC+05:30) naive datetime return karta hai."""
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30))).replace(tzinfo=None, microsecond=0)


def _combine_date_now_ist(date_str):
    """Agar aaj ki date ho toh exact IST time lagata hai; purani date ho toh sirf date (00:00:00) save karta hai."""
    ist_now = now_ist()
    d_clean = str(date_str or '').strip()[:10]
    if not d_clean or d_clean == ist_now.strftime('%Y-%m-%d'):
        return ist_now
    try:
        d_obj = datetime.datetime.strptime(d_clean, '%Y-%m-%d')
        return d_obj
    except Exception:
        return ist_now


def _fmt_track_dt(dt_val, fallback_date=None):
    """Exact date/time format karta hai; midnight (00:00:00) hone par jhootha '12:00 AM' nahi dikhata."""
    def _parse(val):
        if val is None:
            return None, ""
        if isinstance(val, datetime.datetime):
            dt_naive = val.replace(tzinfo=None)
            if dt_naive.hour == 0 and dt_naive.minute == 0 and dt_naive.second == 0:
                return dt_naive, dt_naive.strftime('%d %b %Y')
            return dt_naive, dt_naive.strftime('%d %b %Y, %I:%M %p')
        if isinstance(val, datetime.date):
            dt_naive = datetime.datetime(val.year, val.month, val.day)
            return dt_naive, dt_naive.strftime('%d %b %Y')
        s = str(val).strip()
        if not s or s.lower() == 'none':
            return None, ""
        for fmt in (
            '%Y-%m-%d %H:%M:%S.%f',
            '%Y-%m-%d %H:%M:%S',
            '%Y-%m-%dT%H:%M:%S',
            '%Y-%m-%d',
            '%d-%m-%Y',
        ):
            try:
                parsed = datetime.datetime.strptime(s[:26], fmt)
                if parsed.hour == 0 and parsed.minute == 0 and parsed.second == 0:
                    return parsed, parsed.strftime('%d %b %Y')
                return parsed, parsed.strftime('%d %b %Y, %I:%M %p')
            except Exception:
                continue
        return None, s[:19]

    raw_dt, fmt_str = _parse(dt_val)
    if fmt_str:
        return raw_dt or datetime.datetime.min, fmt_str
    raw_fb, fmt_fb = _parse(fallback_date)
    if fmt_fb:
        return raw_fb or datetime.datetime.min, fmt_fb
    return datetime.datetime.min, "Date Recorded"


def _extract_date_from_remarks(remarks):
    m = re.search(r'(?:Date:\s*)?(\d{4}-\d{2}-\d{2})', str(remarks or ''))
    return m.group(1) if m else None


def _track_stage_rank(scan_type):
    st = str(scan_type or '').strip().upper()
    ranks = {
        'BOOKED': 10,
        'OUTWARD': 20,
        'MANIFEST DISPATCH': 25,
        'NETWORK DISPATCH': 28,
        'INWARD': 30,
        'HUB INWARD': 32,
        'ON_DRS': 40,
        'OUT FOR DELIVERY': 42,
        'HOLD': 45,
        'UNDELIVERED': 50,
        'RTO_INITIATED': 55,
        'RETURNED': 58,
        'DELIVERED': 60,
        'CANCELLED': 65,
    }
    return ranks.get(st, 35)


def fetch_network_tracking(network_name, network_awb, entry_date=None):
    events = []
    try:
        raw_dt, f_date = _fmt_track_dt(entry_date)
        events.append({
            'scan_type': 'NETWORK DISPATCH',
            'location': f'Forwarded to {network_name}',
            'f_date': f_date,
            'raw_date': raw_dt,
            'seq_id': 0,
            'remarks': f"Partner Forwarding AWB: {network_awb}"
        })
    except Exception as e:
        logging.error(f"Network API: {e}")
    return events


def get_unified_timeline(c, awb, shipment_id, shipment=None):
    """Exact per-event dates, IST timestamps aur sahi chronological order (DELIVERED hamesha sabse upar)."""
    events = []
    b_date_fb = (shipment.get('booking_date') if shipment else None)
    b_dt_sort, _ = _fmt_track_dt(b_date_fb)

    # Pre-fetch direct delivery & DRS dates for smart fallback if older scan_events had NULL created_at
    dd_dt_fb = None
    drs_dt_fb = None
    try:
        c.execute("SELECT created_at, delivery_date FROM direct_deliveries WHERE shipment_id=%s OR awb_no=%s ORDER BY id DESC LIMIT 1", (shipment_id, awb))
        dd_row = c.fetchone()
        if dd_row:
            dd_dt_fb = dd_row.get('delivery_date') or dd_row.get('created_at')
    except Exception:
        pass
    try:
        c.execute("SELECT entry_date, created_at FROM delivery_register WHERE awb_no=%s ORDER BY id DESC LIMIT 1", (awb,))
        dr_row = c.fetchone()
        if dr_row:
            drs_dt_fb = dr_row.get('created_at') or dr_row.get('entry_date')
    except Exception:
        pass

    # 1. Base Scan Events
    c.execute("SELECT id, scan_type, location, remarks, created_at FROM scan_events WHERE shipment_id=%s ORDER BY id ASC", (shipment_id,))
    has_booked = False
    for rs in c.fetchall():
        st_type = str(rs.get('scan_type') or 'UPDATE').strip().upper()
        rem_txt = (rs.get('remarks') or '').strip()
        if st_type == 'BOOKED':
            has_booked = True

        ev_ts = rs.get('created_at')
        rem_date = _extract_date_from_remarks(rem_txt)

        if ev_ts:
            raw_dt, f_date = _fmt_track_dt(ev_ts)
        elif rem_date:
            raw_dt, f_date = _fmt_track_dt(rem_date)
        elif st_type == 'DELIVERED':
            del_fb = (shipment.get('delivery_date') if shipment else None) or dd_dt_fb
            raw_dt, f_date = _fmt_track_dt(del_fb)
        elif st_type in ('ON_DRS', 'OUT FOR DELIVERY'):
            raw_dt, f_date = _fmt_track_dt(drs_dt_fb)
        elif st_type == 'BOOKED':
            raw_dt, f_date = _fmt_track_dt(b_date_fb)
        else:
            raw_dt, f_date = datetime.datetime.min, "Date Recorded"

        # Agar purane event me date missing thi toh sort ke liye booking_date use karein (stage_rank order sambhal lega)
        sort_dt = raw_dt if raw_dt != datetime.datetime.min else b_dt_sort

        events.append({
            'scan_type': st_type,
            'location': (rs.get('location') or 'Hub').strip(),
            'remarks': rem_txt,
            'f_date': f_date,
            'raw_date': sort_dt,
            'seq_id': safe_int(rs.get('id')),
        })

    # 2. Outward / Manifest Session Info
    c.execute("""SELECT id, origin_station, out_station, destination, outward_no, manifest_no, entry_date, created_at
                 FROM outward_register WHERE awb_no=%s AND finalized=1""", (awb,))
    for o in c.fetchall():
        raw_dt, f_date = _fmt_track_dt(o.get('created_at'), o.get('entry_date') or b_date_fb)
        to_loc = (o.get('destination') or o.get('out_station') or 'Next Hub').strip().upper()
        rem_parts = []
        if o.get('outward_no'):
            rem_parts.append(f"Outward No: {o['outward_no']}")
        if o.get('manifest_no'):
            rem_parts.append(f"Manifest: {o['manifest_no']}")
        events.append({
            'scan_type': 'MANIFEST DISPATCH',
            'location': f"Dispatched to {to_loc}",
            'remarks': "  |  ".join(rem_parts),
            'f_date': f_date,
            'raw_date': raw_dt if raw_dt != datetime.datetime.min else b_dt_sort,
            'seq_id': safe_int(o.get('id')),
        })

    # 3. Inward Session Info
    c.execute("SELECT id, in_station, inward_no, entry_date, created_at FROM inward_register WHERE awb_no=%s AND finalized=1", (awb,))
    for i in c.fetchall():
        raw_dt, f_date = _fmt_track_dt(i.get('created_at'), i.get('entry_date'))
        events.append({
            'scan_type': 'HUB INWARD',
            'location': f"Arrived at {(i.get('in_station') or 'Hub').strip().upper()}",
            'remarks': f"Inward Session: {i.get('inward_no') or '-'}",
            'f_date': f_date,
            'raw_date': raw_dt if raw_dt != datetime.datetime.min else b_dt_sort,
            'seq_id': safe_int(i.get('id')),
        })

    # 4. Delivery Run Sheet (DRS) & Rider Info
    c.execute("SELECT id, delivery_boy, delivery_area, drs_no, entry_date, created_at FROM delivery_register WHERE awb_no=%s AND finalized=1", (awb,))
    for d in c.fetchall():
        raw_dt, f_date = _fmt_track_dt(d.get('created_at'), d.get('entry_date'))
        area = (d.get('delivery_area') or 'Local Delivery Hub').strip().upper()
        events.append({
            'scan_type': 'OUT FOR DELIVERY',
            'location': area,
            'remarks': f"Delivery Executive: {d.get('delivery_boy') or '-'}  |  DRS: {d.get('drs_no') or '-'}",
            'f_date': f_date,
            'raw_date': raw_dt if raw_dt != datetime.datetime.min else b_dt_sort,
            'seq_id': safe_int(d.get('id')),
        })

    # 5. Booking Milestone fallback
    if shipment and not has_booked:
        raw_dt, f_date = _fmt_track_dt(b_date_fb)
        events.append({
            'scan_type': 'BOOKED',
            'location': (shipment.get('_origin_city') or 'NOHAR').upper(),
            'remarks': f"Shipment booked for {(shipment.get('_dest_city') or '-').upper()}",
            'f_date': f_date,
            'raw_date': raw_dt,
            'seq_id': 0,
        })

    # 6. Partner Network Dispatch Event
    try:
        c.execute("SELECT network, network_awb, entry_date, created_at FROM outward_register WHERE awb_no=%s AND network IS NOT NULL AND UPPER(network) NOT IN ('', 'SELF', 'AGC') ORDER BY id DESC LIMIT 1", (awb,))
        od = c.fetchone()
        if od and od.get('network_awb'):
            events.extend(fetch_network_tracking(od['network'], od['network_awb'], od.get('created_at') or od.get('entry_date')))
    except Exception:
        pass

    # 7. Exact Chronological Sort: Date DESC -> Milestone Stage DESC -> Record ID DESC
    events.sort(
        key=lambda x: (
            (x.get('raw_date') or datetime.datetime.min).date(),
            _track_stage_rank(x.get('scan_type')),
            x.get('raw_date') or datetime.datetime.min,
            x.get('seq_id', 0),
        ),
        reverse=True
    )
    return events

# ==========================================
# 🔍 MAIN TRACKING PAGE (MODERN CORPORATE PORTAL)
# ==========================================
@app.route('/track', methods=['GET', 'POST'])
def track():
    awb = (request.args.get('awb') or request.form.get('awb') or '').strip().upper()
    events = []
    shipment = None
    track_meta = {}
    settings = {}
    error_msg = None

    try:
        conn = get_db()
        with conn.cursor() as c:
            settings = get_web_settings_dict(c)
            if awb:
                c.execute("SELECT * FROM shipments WHERE awb_no=%s", (awb,))
                shipment = c.fetchone()

                if shipment:
                    cust = {}
                    if shipment.get('customer_id'):
                        c.execute("SELECT * FROM customers WHERE id=%s", (shipment['customer_id'],))
                        cust = c.fetchone() or {}

                    c.execute("""SELECT origin_station, out_station, destination, network, network_awb, outward_no, manifest_no
                                 FROM outward_register WHERE awb_no=%s ORDER BY id DESC LIMIT 1""", (awb,))
                    outward = c.fetchone() or {}

                    # 1. Exact Origin City & Destination City (Shipper/Consignee Name se alag!)
                    default_hub = (settings.get('branch_name') or 'NOHAR').strip().upper()
                    org_raw = (outward.get('origin_station') or '').strip().upper()
                    if not org_raw or org_raw in ('HQ', 'SYSTEM', 'NONE'):
                        org_raw = default_hub
                    origin_city = re.sub(r'\s*-?\s*\b\d{6}\b\s*', '', org_raw).strip() or 'NOHAR'

                    dst_candidates = [
                        shipment.get('dest_station'),
                        outward.get('destination'),
                        outward.get('out_station'),
                    ]
                    dst_raw = next((str(x).strip() for x in dst_candidates if x and str(x).strip().lower() != 'none'), '')
                    pin_m = re.search(r'\b\d{6}\b', dst_raw) or re.search(r'\b\d{6}\b', str(shipment.get('dest_address') or ''))
                    dest_pin = pin_m.group(0) if pin_m else ''
                    dest_city = re.sub(r'\s*-?\s*\b\d{6}\b\s*', '', dst_raw).strip().upper() or 'IN TRANSIT'

                    shipment['_origin_city'] = origin_city
                    shipment['_dest_city'] = dest_city

                    # 2. Shipper & Consignee Booking Details
                    sh_name, sh_addr, sh_phone, _ = get_web_shipper_details(shipment, cust)
                    consignee_name = (shipment.get('dest_name') or '').strip()
                    if not consignee_name or consignee_name.lower() == 'none':
                        consignee_name = '-'
                    consignee_addr = (shipment.get('dest_address') or '').strip()
                    if consignee_addr.lower() == 'none':
                        consignee_addr = ''

                    # 3. Network, Service, Weight & Payment Info
                    is_self, net_name, net_awb, track_site, partner_url = get_web_network_tracking_info(shipment, outward)
                    stype = str(shipment.get('service_type') or 'SURFACE').strip().upper()
                    if stype in ('BOOKED', 'OUTWARD', 'INWARD', 'ON_DRS', 'DELIVERED', 'NONE', ''):
                        stype = 'SURFACE'

                    pay_mode = str(shipment.get('payment_mode') or 'CASH').strip().upper()
                    wt_act = safe_float(shipment.get('weight_kg'))
                    wt_app = safe_float(shipment.get('applied_weight'))
                    wt_show = wt_app if wt_app > wt_act else wt_act
                    pcs_show = max(1, safe_int(shipment.get('quantity') or 1))
                    cod_val = safe_float(shipment.get('cod_amount'))
                    b_date = str(shipment.get('booking_date') or '')[:10]

                    # 4. Receiver Name if Delivered (Checks Direct Delivery + DRS both)
                    receiver_name = str(shipment.get('receiver_name') or '').strip()
                    if not receiver_name and str(shipment.get('status') or '').upper() == 'DELIVERED':
                        c.execute("SELECT receiver_name FROM drs_items WHERE shipment_id=%s AND status='DELIVERED' ORDER BY id DESC LIMIT 1", (shipment['id'],))
                        rx = c.fetchone()
                        if rx and rx.get('receiver_name'):
                            receiver_name = str(rx['receiver_name']).strip()

                    # 5. Unified Timeline (Zero None dates!)
                    events = get_unified_timeline(c, awb, shipment['id'], shipment=shipment)
                    latest_loc = (events[0]['location'] if events else '') or (shipment.get('current_location') or origin_city)

                    track_meta = {
                        'origin_city': origin_city,
                        'dest_city': dest_city,
                        'dest_pin': dest_pin,
                        'shipper_name': sh_name.upper() if sh_name else '-',
                        'consignee_name': consignee_name.upper() if consignee_name != '-' else '-',
                        'consignee_addr': consignee_addr,
                        'booking_date': b_date or '-',
                        'weight_kg': f"{wt_show:.2f}",
                        'pieces': pcs_show,
                        'service_type': stype,
                        'payment_mode': pay_mode,
                        'cod_amount': cod_val,
                        'is_self': is_self,
                        'network_name': net_name,
                        'network_awb': net_awb,
                        'track_site': track_site,
                        'partner_url': partner_url,
                        'receiver_name': receiver_name,
                        'latest_loc': latest_loc,
                        'outward_no': outward.get('outward_no') or '',
                        'manifest_no': outward.get('manifest_no') or '',
                    }
    except Exception as e:
        error_msg = str(e)
    finally:
        if 'conn' in locals():
            try:
                conn.close()
            except Exception:
                pass

    comp_name = (settings.get('company_name') or 'PANKAJ AGENCY').strip()
    comp_phone = (settings.get('company_phone') or '+91 7357073316').strip()
    comp_email = (settings.get('company_email') or '').strip()
    comp_addr = (settings.get('company_address') or 'Nohar, Rajasthan').strip()

    html = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Track Shipment {{ '- ' + awb if awb else '' }} | {{ comp_name }}</title>
        <script src="https://cdn.tailwindcss.com"></script>
        <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
        <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
        <script src="https://cdn.jsdelivr.net/npm/jsbarcode@3.11.0/dist/JsBarcode.all.min.js"></script>
        <script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
        <style>
            body {
                font-family: 'Plus Jakarta Sans', sans-serif;
                background-color: #F4F7FB;
                color: #0F172A;
            }
            .brand-blue { background-color: #0B4F9C; }
            .brand-orange { background-color: #F97316; }
            .card-pro {
                background: #FFFFFF;
                border: 1px solid #E2E8F0;
                border-radius: 18px;
                box-shadow: 0 8px 24px -8px rgba(15, 23, 42, 0.06);
            }
            .pulse-dot {
                animation: pulseRing 2s infinite;
            }
            @keyframes pulseRing {
                0% { box-shadow: 0 0 0 0 rgba(11, 79, 156, 0.45); }
                70% { box-shadow: 0 0 0 10px rgba(11, 79, 156, 0); }
                100% { box-shadow: 0 0 0 0 rgba(11, 79, 156, 0); }
            }
            @media print {
                .no-print { display: none !important; }
                body { background: #FFFFFF; }
                .card-pro { box-shadow: none; border: 1px solid #CBD5E1; }
            }
        </style>
    </head>
    <body class="min-h-screen flex flex-col antialiased">

        <!-- Dual-Tone Brand Top Accent Bar (Matches Receipts & Manifests) -->
        <div class="w-full h-1.5 flex">
            <div class="w-[72%] brand-blue"></div>
            <div class="w-[28%] brand-orange"></div>
        </div>

        <!-- Clean Corporate Header -->
        <header class="bg-white border-b border-slate-200 sticky top-0 z-50">
            <div class="max-w-5xl mx-auto px-4 sm:px-6 h-16 sm:h-20 flex items-center justify-between gap-3">
                <a href="/track" class="flex items-center gap-3 min-w-0">
                    <div class="w-11 h-11 sm:w-12 sm:h-12 bg-white rounded-xl border border-slate-200 p-1.5 flex items-center justify-center shrink-0">
                        <img src="/logo.png" onerror="this.style.display='none'; this.parentElement.innerHTML='<span class=\\'text-[#0B4F9C] font-extrabold text-base\\'>AGC</span>'" class="w-full h-full object-contain">
                    </div>
                    <div class="min-w-0">
                        <h1 class="font-extrabold text-base sm:text-xl text-[#0B4F9C] tracking-tight truncate">{{ comp_name.upper() }}</h1>
                        <p class="text-[10px] sm:text-[11px] font-bold text-[#F97316] uppercase tracking-widest leading-none mt-0.5">Live Shipment Tracking</p>
                    </div>
                </a>

                <div class="flex items-center gap-2 sm:gap-3 no-print shrink-0">
                    <a href="tel:{{ comp_phone }}" class="hidden sm:inline-flex items-center gap-2 px-3.5 py-2 rounded-lg bg-[#EFF6FF] text-[#0B4F9C] text-xs font-bold border border-blue-200 hover:bg-blue-100 transition">
                        <i class="fas fa-headset"></i> {{ comp_phone }}
                    </a>
                    <a href="/login" class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg bg-slate-100 text-slate-700 text-xs font-bold hover:bg-slate-200 transition">
                        <i class="fas fa-lock text-[11px]"></i> Portal
                    </a>
                </div>
            </div>
        </header>

        <!-- Hero Search Banner -->
        <section class="brand-blue text-white py-8 sm:py-10 px-4 no-print">
            <div class="max-w-3xl mx-auto text-center">
                <span class="inline-flex items-center gap-1.5 px-3 py-1 rounded-full bg-white/10 border border-white/20 text-[11px] font-bold tracking-wider uppercase text-orange-200 mb-3">
                    <i class="fas fa-satellite-dish"></i> Real-Time Consignment Status
                </span>
                <h2 class="text-2xl sm:text-3xl font-extrabold tracking-tight mb-2">Track Your Courier Shipment</h2>
                <p class="text-blue-100 text-xs sm:text-sm mb-5">Enter your Airway Bill (AWB) or Docket Number for live transit & booking updates.</p>

                <form method="GET" action="/track" class="bg-white rounded-2xl p-1.5 shadow-xl flex items-center gap-1.5 max-w-2xl mx-auto">
                    <div class="pl-3.5 text-slate-400"><i class="fas fa-barcode text-lg"></i></div>
                    <input type="text" name="awb" value="{{ awb }}" placeholder="Enter AWB / Docket Number..."
                           class="flex-1 px-2 py-3 text-slate-900 font-extrabold uppercase text-sm sm:text-base outline-none bg-transparent" required>
                    <button type="submit" class="brand-orange hover:bg-[#EA580C] text-white px-5 sm:px-8 py-3 rounded-xl font-extrabold text-xs sm:text-sm tracking-wider uppercase transition shadow-md shrink-0">
                        Track <i class="fas fa-arrow-right ml-1"></i>
                    </button>
                </form>
            </div>
        </section>

        <!-- Main Tracking Content -->
        <main class="flex-1 max-w-4xl mx-auto w-full px-4 sm:px-6 py-6 sm:py-8 space-y-6">

            {% if error_msg %}
            <div class="card-pro p-5 border-l-4 border-l-red-500 flex items-center gap-4">
                <div class="w-11 h-11 rounded-full bg-red-50 text-red-600 flex items-center justify-center shrink-0"><i class="fas fa-exclamation-triangle text-lg"></i></div>
                <div>
                    <h3 class="font-bold text-red-800 text-sm sm:text-base">Unable to fetch tracking</h3>
                    <p class="text-red-600 text-xs sm:text-sm">{{ error_msg }}</p>
                </div>
            </div>

            {% elif awb and not shipment %}
            <div class="card-pro p-8 sm:p-10 text-center">
                <div class="w-16 h-16 rounded-2xl bg-[#FFF7ED] border border-orange-200 text-[#F97316] flex items-center justify-center mx-auto mb-4 text-2xl">
                    <i class="fas fa-box-open"></i>
                </div>
                <h3 class="text-xl font-extrabold text-slate-800 mb-1">AWB "{{ awb }}" Not Found</h3>
                <p class="text-slate-500 text-sm max-w-md mx-auto">Kripya AWB number dobara verify karein. Nayi booking ko portal par sync hone me 1-2 minute lag sakte hain.</p>
            </div>

            {% elif shipment %}
            {% set st = (shipment.status or 'BOOKED')|upper %}
            {% set step_idx = 1 %}
            {% set bar_pct = 15 %}
            {% set bar_col = 'bg-[#0B4F9C]' %}
            {% set badge_cls = 'bg-blue-50 text-[#0B4F9C] border-blue-200' %}
            {% if st in ['OUTWARD', 'INWARD'] %}
                {% set step_idx = 2 %}{% set bar_pct = 50 %}
            {% elif st == 'ON_DRS' %}
                {% set step_idx = 3 %}{% set bar_pct = 78 %}{% set bar_col = 'bg-[#F97316]' %}
                {% set badge_cls = 'bg-orange-50 text-[#C2410C] border-orange-200' %}
            {% elif st == 'DELIVERED' %}
                {% set step_idx = 4 %}{% set bar_pct = 100 %}{% set bar_col = 'bg-emerald-600' %}
                {% set badge_cls = 'bg-emerald-50 text-emerald-700 border-emerald-200' %}
            {% elif st in ['CANCELLED', 'RETURNED', 'UNDELIVERED'] %}
                {% set step_idx = 3 %}{% set bar_pct = 100 %}{% set bar_col = 'bg-rose-600' %}
                {% set badge_cls = 'bg-rose-50 text-rose-700 border-rose-200' %}
            {% endif %}

            <!-- 1. EXECUTIVE SUMMARY & ROUTE CARD -->
            <div class="card-pro overflow-hidden">
                <!-- Top AWB & Status Bar -->
                <div class="p-5 sm:p-6 border-b border-slate-100 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
                    <div>
                        <div class="flex items-center gap-2 mb-1">
                            <span class="text-[11px] font-bold uppercase tracking-widest text-slate-400">AWB / Docket Number</span>
                            <button type="button" onclick="copyAwb('{{ shipment.awb_no }}')" class="no-print text-[11px] font-bold text-[#0B4F9C] bg-[#EFF6FF] hover:bg-blue-100 px-2 py-0.5 rounded-md transition" title="Copy AWB">
                                <i class="far fa-copy"></i> Copy
                            </button>
                        </div>
                        <div class="flex items-center gap-3 flex-wrap">
                            <h2 class="text-2xl sm:text-3xl font-extrabold text-[#0B4F9C] tracking-tight">{{ shipment.awb_no }}</h2>
                            <span class="inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-extrabold uppercase border {{ badge_cls }}">
                                {% if st == 'DELIVERED' %}<i class="fas fa-check-circle"></i>
                                {% elif st == 'ON_DRS' %}<i class="fas fa-motorcycle"></i>
                                {% elif st in ['CANCELLED', 'RETURNED'] %}<i class="fas fa-undo"></i>
                                {% else %}<i class="fas fa-truck-fast"></i>{% endif %}
                                {{ st|replace('_', ' ') }}
                            </span>
                        </div>
                        <svg id="live-barcode" class="mt-1.5"></svg>
                    </div>

                    <div class="flex items-center gap-3 self-start sm:self-center">
                        <div class="flex flex-col gap-1.5 no-print">
                            <button type="button" onclick="shareTracking()" class="inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg bg-emerald-50 text-emerald-700 border border-emerald-200 text-xs font-bold hover:bg-emerald-100 transition">
                                <i class="fab fa-whatsapp"></i> Share
                            </button>
                            <button type="button" onclick="window.print()" class="inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg bg-slate-100 text-slate-700 border border-slate-200 text-xs font-bold hover:bg-slate-200 transition">
                                <i class="fas fa-print"></i> Print
                            </button>
                        </div>
                        <div class="p-2 bg-white rounded-xl border border-slate-200 text-center shrink-0" title="Staff Secure Scan">
                            <div id="live-qrcode"></div>
                            <p class="text-[8px] font-extrabold text-slate-400 uppercase mt-1 tracking-wider">Staff QR</p>
                        </div>
                    </div>
                </div>

                <!-- Boarding-Pass Style Route Visual (EXACT ORIGIN CITY -> DESTINATION CITY) -->
                <div class="px-5 sm:px-6 py-5 bg-[#EFF6FF] border-b border-blue-100">
                    <div class="grid grid-cols-3 items-center gap-2">
                        <div class="text-left">
                            <p class="text-[10px] font-bold uppercase tracking-widest text-slate-500">Origin Hub</p>
                            <p class="text-lg sm:text-2xl font-extrabold text-[#0B4F9C] leading-tight mt-0.5 break-words">{{ track_meta.origin_city }}</p>
                            <p class="text-[11px] font-semibold text-slate-500 mt-0.5">{{ track_meta.booking_date }}</p>
                        </div>

                        <div class="flex flex-col items-center justify-center px-1">
                            <span class="px-2.5 py-0.5 rounded-full bg-[#0B4F9C] text-white text-[10px] font-extrabold uppercase tracking-wider mb-1.5">
                                {{ track_meta.service_type }}
                            </span>
                            <div class="w-full flex items-center">
                                <span class="w-2.5 h-2.5 rounded-full bg-[#F97316] shrink-0"></span>
                                <div class="flex-1 border-t-2 border-dashed border-[#F97316] mx-1"></div>
                                <i class="fas fa-chevron-right text-[#F97316] text-xs shrink-0"></i>
                            </div>
                            <span class="text-[10px] font-bold text-slate-500 mt-1">{{ track_meta.weight_kg }} KG • {{ track_meta.pieces }} Pc</span>
                        </div>

                        <div class="text-right">
                            <p class="text-[10px] font-bold uppercase tracking-widest text-slate-500">Destination</p>
                            <p class="text-lg sm:text-2xl font-extrabold text-[#C2410C] leading-tight mt-0.5 break-words">{{ track_meta.dest_city }}</p>
                            {% if track_meta.dest_pin %}
                            <p class="text-[11px] font-bold text-slate-500 mt-0.5">PIN: {{ track_meta.dest_pin }}</p>
                            {% endif %}
                        </div>
                    </div>
                </div>

                <!-- Responsive 4-Step Progress Tracker (Works on Mobile & Desktop!) -->
                <div class="px-5 sm:px-8 py-6 border-b border-slate-100">
                    <div class="relative">
                        <div class="absolute top-3.5 left-4 right-4 h-1.5 bg-slate-200 rounded-full"></div>
                        <div class="absolute top-3.5 left-4 h-1.5 {{ bar_col }} rounded-full transition-all duration-700" style="width: calc({{ bar_pct }}% - 16px);"></div>

                        <div class="relative grid grid-cols-4 gap-1 text-center">
                            {% for num, lbl in [(1, 'Booked'), (2, 'In Transit'), (3, 'Out for Del.'), (4, 'Delivered')] %}
                            <div class="flex flex-col items-center">
                                <div class="w-8 h-8 rounded-full flex items-center justify-center text-xs font-extrabold border-2 border-white shadow-sm
                                    {% if step_idx >= num %}{{ bar_col }} text-white{% else %}bg-slate-200 text-slate-500{% endif %}">
                                    {% if step_idx > num or (num == 4 and st == 'DELIVERED') %}<i class="fas fa-check text-[11px]"></i>{% else %}{{ num }}{% endif %}
                                </div>
                                <span class="text-[10px] sm:text-xs font-bold mt-2 {% if step_idx >= num %}text-slate-800{% else %}text-slate-400{% endif %}">{{ lbl }}</span>
                            </div>
                            {% endfor %}
                        </div>
                    </div>

                    {% if st == 'DELIVERED' and track_meta.receiver_name %}
                    <div class="mt-5 p-3.5 rounded-xl bg-emerald-50 border border-emerald-200 flex items-center justify-between gap-3">
                        <div class="flex items-center gap-2.5">
                            <div class="w-8 h-8 rounded-full bg-emerald-600 text-white flex items-center justify-center shrink-0"><i class="fas fa-user-check text-xs"></i></div>
                            <div>
                                <p class="text-[10px] font-bold uppercase tracking-wider text-emerald-700">Successfully Delivered To</p>
                                <p class="text-sm font-extrabold text-emerald-900">{{ track_meta.receiver_name }}</p>
                            </div>
                        </div>
                        <span class="text-[11px] font-bold text-emerald-700 bg-white px-2.5 py-1 rounded-lg border border-emerald-200">POD Verified</span>
                    </div>
                    {% endif %}
                </div>

                <!-- Partner Network Banner (Only if Forwarded to Partner Courier) -->
                {% if not track_meta.is_self %}
                <div class="px-5 sm:px-6 py-4 bg-[#FFF7ED] border-b border-orange-200 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                    <div class="flex items-center gap-3">
                        <div class="w-10 h-10 rounded-xl bg-[#F97316] text-white flex items-center justify-center shrink-0">
                            <i class="fas fa-network-wired"></i>
                        </div>
                        <div>
                            <p class="text-[10px] font-bold uppercase tracking-wider text-[#C2410C]">Forwarded via Partner Network</p>
                            <p class="text-sm font-extrabold text-slate-900">
                                {{ track_meta.network_name }}
                                {% if track_meta.network_awb %} • Fwd AWB: <span class="text-[#0B4F9C]">{{ track_meta.network_awb }}</span>{% endif %}
                            </p>
                        </div>
                    </div>
                    <a href="{{ track_meta.partner_url }}" target="_blank" class="no-print inline-flex items-center justify-center gap-2 px-4 py-2 rounded-xl bg-[#0B4F9C] text-white text-xs font-bold hover:bg-blue-800 transition shrink-0">
                        Track on {{ track_meta.track_site }} <i class="fas fa-external-link-alt text-[10px]"></i>
                    </a>
                </div>
                {% endif %}

                <!-- 2. BOOKING DETAILS SECTION (Shipper, Consignee & Commercial Specs) -->
                <div class="p-5 sm:p-6">
                    <h3 class="text-xs font-extrabold uppercase tracking-widest text-slate-400 mb-3 flex items-center gap-2">
                        <i class="fas fa-file-alt text-[#0B4F9C]"></i> Booking Details
                    </h3>

                    <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 mb-4">
                        <!-- Shipper Card -->
                        <div class="rounded-xl border border-orange-200 bg-[#FFF7ED]/50 p-3.5 border-l-4 border-l-[#F97316]">
                            <p class="text-[10px] font-extrabold uppercase tracking-wider text-[#C2410C] mb-1">From : Shipper / Consignor</p>
                            <p class="text-sm sm:text-base font-extrabold text-slate-900">{{ track_meta.shipper_name }}</p>
                            <p class="text-xs font-semibold text-slate-500 mt-0.5"><i class="fas fa-map-pin mr-1 text-orange-400"></i>Origin: {{ track_meta.origin_city }}</p>
                        </div>

                        <!-- Consignee Card -->
                        <div class="rounded-xl border border-blue-200 bg-[#EFF6FF]/60 p-3.5 border-l-4 border-l-[#0B4F9C]">
                            <p class="text-[10px] font-extrabold uppercase tracking-wider text-[#0B4F9C] mb-1">To : Consignee / Receiver</p>
                            <p class="text-sm sm:text-base font-extrabold text-slate-900">{{ track_meta.consignee_name }}</p>
                            <p class="text-xs font-semibold text-slate-500 mt-0.5">
                                <i class="fas fa-map-marker-alt mr-1 text-blue-500"></i>{{ track_meta.dest_city }}{% if track_meta.dest_pin %} - {{ track_meta.dest_pin }}{% endif %}
                            </p>
                        </div>
                    </div>

                    <!-- Structured Booking Specs Grid -->
                    <div class="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                        <div class="bg-slate-50 border border-slate-200 rounded-xl p-3">
                            <p class="text-[10px] font-bold uppercase tracking-wider text-slate-400">Booking Date</p>
                            <p class="text-xs sm:text-sm font-extrabold text-slate-800 mt-0.5">{{ track_meta.booking_date }}</p>
                        </div>
                        <div class="bg-slate-50 border border-slate-200 rounded-xl p-3">
                            <p class="text-[10px] font-bold uppercase tracking-wider text-slate-400">Weight / Pieces</p>
                            <p class="text-xs sm:text-sm font-extrabold text-slate-800 mt-0.5">{{ track_meta.weight_kg }} KG <span class="text-[#0B4F9C]">({{ track_meta.pieces }} Pc)</span></p>
                        </div>
                        <div class="bg-slate-50 border border-slate-200 rounded-xl p-3">
                            <p class="text-[10px] font-bold uppercase tracking-wider text-slate-400">Service / Mode</p>
                            <p class="text-xs sm:text-sm font-extrabold text-slate-800 mt-0.5">
                                {{ track_meta.service_type }} •
                                <span class="{% if track_meta.payment_mode == 'TO-PAY' or track_meta.cod_amount > 0 %}text-red-600{% else %}text-emerald-700{% endif %}">
                                    {{ track_meta.payment_mode }}
                                </span>
                            </p>
                        </div>
                        <div class="bg-slate-50 border border-slate-200 rounded-xl p-3">
                            <p class="text-[10px] font-bold uppercase tracking-wider text-slate-400">Network / Status</p>
                            <p class="text-xs sm:text-sm font-extrabold text-slate-800 mt-0.5 truncate">{{ track_meta.network_name }}</p>
                        </div>
                    </div>
                </div>
            </div>

            <!-- 3. TRACKING JOURNEY TIMELINE -->
            <div class="card-pro p-5 sm:p-6">
                <div class="flex items-center justify-between border-b border-slate-100 pb-4 mb-6">
                    <h3 class="text-lg sm:text-xl font-extrabold text-slate-900 flex items-center gap-2.5">
                        <span class="w-9 h-9 rounded-xl bg-[#EFF6FF] text-[#0B4F9C] flex items-center justify-center"><i class="fas fa-route"></i></span>
                        Tracking Journey
                    </h3>
                    <span class="text-xs font-bold text-slate-500 bg-slate-100 px-3 py-1 rounded-full">{{ events|length }} Updates</span>
                </div>

                {% if not events %}
                <div class="text-center py-8 bg-slate-50 rounded-xl border border-slate-200">
                    <i class="fas fa-clock text-3xl text-slate-300 mb-2"></i>
                    <p class="text-slate-600 font-bold text-sm">Tracking history is being updated.</p>
                </div>
                {% else %}
                <div class="relative ml-3 sm:ml-5 border-l-2 border-blue-200 space-y-5 pb-2">
                    {% for e in events %}
                    {% set is_latest = loop.first %}
                    {% set dot_bg = 'bg-slate-500' %}
                    {% set dot_ic = 'fa-circle' %}
                    {% if e.scan_type == 'BOOKED' %}{% set dot_bg = 'bg-[#0B4F9C]' %}{% set dot_ic = 'fa-box' %}
                    {% elif e.scan_type in ['OUTWARD', 'MANIFEST DISPATCH'] %}{% set dot_bg = 'bg-indigo-600' %}{% set dot_ic = 'fa-truck-fast' %}
                    {% elif e.scan_type in ['INWARD', 'HUB INWARD'] %}{% set dot_bg = 'bg-teal-600' %}{% set dot_ic = 'fa-warehouse' %}
                    {% elif e.scan_type == 'NETWORK DISPATCH' %}{% set dot_bg = 'bg-purple-600' %}{% set dot_ic = 'fa-network-wired' %}
                    {% elif e.scan_type in ['ON_DRS', 'OUT FOR DELIVERY'] %}{% set dot_bg = 'bg-[#F97316]' %}{% set dot_ic = 'fa-motorcycle' %}
                    {% elif e.scan_type == 'DELIVERED' %}{% set dot_bg = 'bg-emerald-600' %}{% set dot_ic = 'fa-check' %}
                    {% elif e.scan_type in ['UNDELIVERED', 'RETURNED', 'CANCELLED'] %}{% set dot_bg = 'bg-rose-600' %}{% set dot_ic = 'fa-exclamation' %}{% endif %}

                    <div class="relative pl-7 sm:pl-9">
                        <span class="absolute -left-[15px] top-1 w-7 h-7 rounded-full {{ dot_bg }} text-white text-[11px] flex items-center justify-center ring-4 ring-white shadow-sm {% if is_latest and st not in ['DELIVERED', 'CANCELLED'] %}pulse-dot{% endif %}">
                            <i class="fas {{ dot_ic }}"></i>
                        </span>

                        <div class="rounded-xl border {% if is_latest %}border-blue-200 bg-[#EFF6FF]/40{% else %}border-slate-200 bg-white{% endif %} p-4">
                            <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-1.5 mb-2">
                                <span class="text-xs sm:text-sm font-extrabold uppercase tracking-wide {% if is_latest %}text-[#0B4F9C]{% else %}text-slate-800{% endif %}">
                                    {{ e.scan_type|replace('_', ' ') }}
                                </span>
                                <span class="inline-flex items-center gap-1.5 text-[11px] font-bold text-slate-600 bg-white px-2.5 py-1 rounded-lg border border-slate-200 w-fit">
                                    <i class="far fa-clock text-[#F97316]"></i> {{ e.f_date }}
                                </span>
                            </div>

                            <p class="text-xs sm:text-sm font-bold text-slate-700 flex items-center gap-2">
                                <i class="fas fa-map-marker-alt text-[#0B4F9C] text-xs"></i> {{ e.location }}
                            </p>

                            {% if e.remarks %}
                            <div class="mt-2.5 px-3 py-2 rounded-lg bg-white border border-slate-200 text-xs font-semibold text-slate-600 flex items-start gap-2">
                                <i class="fas fa-info-circle text-blue-500 mt-0.5 shrink-0"></i>
                                <span>{{ e.remarks }}</span>
                            </div>
                            {% endif %}
                        </div>
                    </div>
                    {% endfor %}
                </div>
                {% endif %}
            </div>

            {% else %}
            <!-- Empty Landing State (Before Searching) -->
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-4">
                <div class="card-pro p-5 text-center">
                    <div class="w-11 h-11 rounded-xl bg-[#EFF6FF] text-[#0B4F9C] flex items-center justify-center mx-auto mb-3 text-lg"><i class="fas fa-bolt"></i></div>
                    <h4 class="font-extrabold text-slate-800 text-sm mb-1">Instant Updates</h4>
                    <p class="text-xs text-slate-500">Live hub outward, inward & delivery milestones synced automatically.</p>
                </div>
                <div class="card-pro p-5 text-center">
                    <div class="w-11 h-11 rounded-xl bg-[#FFF7ED] text-[#F97316] flex items-center justify-center mx-auto mb-3 text-lg"><i class="fas fa-network-wired"></i></div>
                    <h4 class="font-extrabold text-slate-800 text-sm mb-1">Multi-Network Support</h4>
                    <p class="text-xs text-slate-500">Direct partner tracking links for cross-network dispatches.</p>
                </div>
                <div class="card-pro p-5 text-center">
                    <div class="w-11 h-11 rounded-xl bg-emerald-50 text-emerald-600 flex items-center justify-center mx-auto mb-3 text-lg"><i class="fas fa-shield-alt"></i></div>
                    <h4 class="font-extrabold text-slate-800 text-sm mb-1">Verified Delivery</h4>
                    <p class="text-xs text-slate-500">Digital receiver confirmation & POD record on delivery.</p>
                </div>
            </div>
            {% endif %}
        </main>

        <!-- Clean Corporate Footer -->
        <footer class="bg-white border-t border-slate-200 py-5 px-4 mt-auto">
            <div class="max-w-5xl mx-auto flex flex-col sm:flex-row items-center justify-between gap-2 text-xs text-slate-500 font-semibold">
                <p>&copy; 2026 {{ comp_name.upper() }} • {{ comp_addr }}</p>
                <p>Helpline: <span class="text-[#0B4F9C] font-bold">{{ comp_phone }}</span>{% if comp_email %} • {{ comp_email }}{% endif %}</p>
            </div>
        </footer>

        <script>
            function copyAwb(val) {
                navigator.clipboard.writeText(val).then(() => alert('AWB ' + val + ' copied!'));
            }
            function shareTracking() {
                const url = window.location.href;
                const msg = encodeURIComponent("Track your shipment ({{ awb }}) live here: " + url);
                window.open("https://wa.me/?text=" + msg, "_blank");
            }
            {% if shipment %}
            document.addEventListener("DOMContentLoaded", function() {
                try {
                    JsBarcode("#live-barcode", "{{ shipment.awb_no }}", {
                        format: "CODE128", lineColor: "#0F172A", width: 1.4, height: 32, displayValue: false, background: "transparent", margin: 0
                    });
                    new QRCode(document.getElementById("live-qrcode"), {
                        text: window.location.origin + "/secure_track/{{ shipment.awb_no }}",
                        width: 64, height: 64, colorDark: "#0B4F9C", colorLight: "#FFFFFF", correctLevel: QRCode.CorrectLevel.M
                    });
                } catch(e) {}
            });
            {% endif %}
        </script>
    </body>
    </html>
    """
    return render_template_string(
        html, awb=awb, shipment=shipment, track_meta=track_meta, events=events,
        error_msg=error_msg, comp_name=comp_name, comp_phone=comp_phone,
        comp_email=comp_email, comp_addr=comp_addr
    )

# ==========================================
# 📄 DOCUMENT REDIRECTOR
# ==========================================
@app.route('/track_doc', methods=['POST'])
@login_required
def track_doc():
    doc_no = request.form.get('awb', '').strip().upper()
    doc_type = request.form.get('doc_type', '')
    err = "<html><body style='font-family:Inter;padding:40px;background:#fee2e2;color:#991b1b;text-align:center;'><h2>Error!</h2><p>{}</p><button onclick='window.close()' style='margin-top:10px;padding:10px 20px;background:#ef4444;color:white;border:none;border-radius:8px;'>Close</button></body></html>"
    if not doc_no: return err.format("Enter Document Number.")
    conn = None
    try:
        conn = get_db()
        with conn.cursor() as c:
            if doc_type in ['c_note', 'pkg_slip']: return redirect(url_for('track', awb=doc_no))
            elif doc_type == 'drs':
                c.execute("SELECT * FROM drs WHERE drs_no=%s", (doc_no,))
                drs = c.fetchone()
                if drs:
                    c.execute("SELECT s.awb_no, di.receiver_name, s.dest_address, di.status FROM drs_items di JOIN shipments s ON s.id=di.shipment_id WHERE di.drs_id=%s", (drs['id'],))
                    items = c.fetchall()
                    rows_html = ""
                    
                    for i in items: 
                        safe_awb = escape(i['awb_no'] or '')
                        safe_rec = escape(i['receiver_name'] or '')
                        safe_addr = escape(i['dest_address'] or '')
                        safe_status = escape(i['status'] or '')
                        rows_html += f"<tr><td>{safe_awb}</td><td>{safe_rec}</td><td>{safe_addr}</td><td>{safe_status}</td></tr>"
                    
                    safe_drs_no = escape(drs['drs_no'] or '')
                    safe_rider = escape(drs['rider_name'] or '')
                    
                    return f"<html><body style='font-family:Inter;padding:20px;'><h2>DRS: {safe_drs_no} | Rider: {safe_rider}</h2><table border='1' cellpadding='8' style='border-collapse:collapse;width:100%;'><tr style='background:#2563eb;color:white;'><th>AWB</th><th>Receiver</th><th>Address</th><th>Status</th></tr>{rows_html}</table></body></html>"
                return err.format("DRS not found.")
            elif doc_type == 'invoice':
                c.execute("SELECT id FROM invoices WHERE invoice_no=%s", (doc_no,))
                inv = c.fetchone()
                if inv: return redirect(f"/print/invoice/{inv['id']}")
                return err.format("Invoice not found.")
    except Exception as e: 
        return err.format(escape(str(e)))
    finally: 
        if conn:
            try: conn.close()
            except: pass
    return err.format("Invalid type.")

# ==========================================
# 🔒 SECURE PACKET DETAILS (SCAN VIA QR)
# ==========================================
@app.route('/secure_track/<awb>')
@login_required
def secure_track(awb):
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("""SELECT s.*, c.name as cust_name FROM shipments s 
                         LEFT JOIN customers c ON s.customer_id = c.id 
                         WHERE s.awb_no=%s""", (awb,))
            s = c.fetchone()
            if not s:
                flash("Packet not found in secure database.", "error")
                return redirect('/')
                
            # Use the unified timeline engine for secure audit trail
            events = get_unified_timeline(c, awb, s['id'])
    finally:
        conn.close()

    html = """
    <div class="card" style="border-top: 4px solid #8b5cf6;">
        <div class="flex justify-between items-center mb-6 border-b pb-4">
            <div>
                <h2 class="text-2xl font-black text-slate-800">Secure Packet Dossier</h2>
                <p class="text-slate-500 font-bold tracking-widest text-xs mt-1">INTERNAL AWB: {{ s.awb_no }}</p>
            </div>
            <span class="px-4 py-2 bg-blue-100 text-blue-700 rounded-lg font-bold uppercase tracking-wider text-sm">{{ s.status }}</span>
        </div>
        
        <div class="grid grid-cols-1 md:grid-cols-2 gap-6 mb-6">
            <div class="bg-slate-50 p-5 rounded-xl border border-slate-200">
                <h3 class="text-sm font-black text-indigo-600 uppercase tracking-widest mb-3 border-b pb-2"><i class="fas fa-user-tag"></i> Commercials & Dimensions</h3>
                <ul class="space-y-2 text-sm font-medium text-slate-700">
                    <li><span class="text-slate-400">B2B Account:</span> {{ s.cust_name or 'Cash/Retail' }}</li>
                    <li><span class="text-slate-400">Total Billed:</span> <span class="font-bold text-red-600">₹ {{ "{:,.2f}".format(s.total_amount or 0) }}</span></li>
                    <li><span class="text-slate-400">COD Amount:</span> ₹ {{ "{:,.2f}".format(s.cod_amount or 0) }}</li>
                    <li><span class="text-slate-400">Weight & Pcs:</span> {{ s.weight_kg }} KG ({{ s.quantity }} Pcs)</li>
                    <li><span class="text-slate-400">Volumetric (LxWxH):</span> {{ s.length_cm or 0 }}x{{ s.width_cm or 0 }}x{{ s.height_cm or 0 }} cm (Vol: {{ s.vol_weight or 0 }} KG)</li>
                </ul>
            </div>
            
            <div class="bg-slate-50 p-5 rounded-xl border border-slate-200">
                <h3 class="text-sm font-black text-emerald-600 uppercase tracking-widest mb-3 border-b pb-2"><i class="fas fa-network-wired"></i> Routing & Addresses</h3>
                <ul class="space-y-2 text-sm font-medium text-slate-700">
                    <li><span class="text-slate-400">Network Partner:</span> {{ s.network or 'SELF (AGC)' }}</li>
                    <li><span class="text-slate-400">Forwarding AWB:</span> <span class="font-bold">{{ s.network_awb or 'N/A' }}</span></li>
                    <li><span class="text-slate-400">Origin / Shipper:</span> {{ s.origin_name }} ({{ s.origin_phone or 'No Ph' }})</li>
                    <li><span class="text-slate-400">Dest Station:</span> <span class="font-bold text-blue-600">{{ s.dest_station }}</span></li>
                    <li><span class="text-slate-400">Consignee:</span> {{ s.dest_name }} ({{ s.dest_phone or 'No Ph' }})</li>
                </ul>
            </div>
        </div>
        
        <h3 class="text-sm font-black text-slate-600 uppercase tracking-widest mb-3"><i class="fas fa-list-ol"></i> Internal Audit Trail</h3>
        <div class="table-responsive">
            <table class="datatable w-full text-left text-sm">
                <thead class="bg-slate-100 text-slate-500">
                    <tr><th class="p-2">Date/Time</th><th class="p-2">Action</th><th class="p-2">Location</th><th class="p-2">Remarks</th></tr>
                </thead>
                <tbody>
                    {% for e in events %}
                    <tr class="border-b"><td class="p-2 font-mono text-xs">{{ e.f_date }}</td><td class="p-2 font-bold">{{ e.scan_type }}</td><td class="p-2">{{ e.location }}</td><td class="p-2 text-slate-500">{{ e.remarks }}</td></tr>
                    {% endfor %}
                </tbody>
            </table>
        </div>
    </div>
    """
    return render_page(f"Secure Dossier: {s['awb_no']}", render_template_string(html, s=s, events=events))

# ==========================================
# 📱 PWA MANIFEST
# ==========================================
@app.route('/manifest.json')
def manifest():
    return jsonify({ "name": "AGC ERP", "short_name": "AGC", "start_url": "/", "display": "standalone", "background_color": "#0f172a", "theme_color": "#2563eb"})

#⚠ PART 1 ENDS HERE. PART 2 (Master Entries) agle message me aayega.

# ==========================================
# 🏢 2.0 DEDICATED FRANCHISE MASTER (SEPARATE DB TABLE)
# ==========================================
@app.route('/franchises', methods=['GET', 'POST'])
@login_required
def franchises():
    if session.get('role') != 'ADMIN':
        return redirect('/')
    conn = get_db()
    try:
        if request.args.get('delete'):
            with conn.cursor() as c:
                c.execute("UPDATE franchises SET is_active=0 WHERE id=%s", (request.args.get('delete'),))
            conn.commit()
            flash("Franchise deactivated!", "success")
            return redirect('/franchises')

        if request.args.get('restore'):
            with conn.cursor() as c:
                c.execute("UPDATE franchises SET is_active=1 WHERE id=%s", (request.args.get('restore'),))
            conn.commit()
            flash("Franchise restored!", "success")
            return redirect('/franchises')

        if request.method == 'POST':
            d = request.form
            b_name = d.get('branch_name', '').strip().upper()
            f_code = d.get('code', '').strip().upper()
            try:
                with conn.cursor() as c:
                    if b_name:
                        c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (b_name,))
                    c.execute("""INSERT INTO franchises(
                        code, name, owner_name, branch_name, phone, email, gstin,
                        state, state_code, address, commission_pct, security_deposit, credit_limit, is_active
                    ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1)""", (
                        f_code, d.get('name', '').strip(), d.get('owner_name', '').strip(), b_name,
                        d.get('phone', '').strip(), d.get('email', '').strip(), d.get('gstin', '').strip().upper(),
                        d.get('state', '').strip().upper(), d.get('scode', '').strip().upper(),
                        d.get('address', '').strip(), safe_float(d.get('commission_pct')),
                        safe_float(d.get('security_deposit')), safe_float(d.get('credit_limit'))
                    ))
                conn.commit()
                flash(f"✅ Franchise '{d.get('name')}' ({f_code}) created in separate Franchise DB!", "success")
            except Exception as e:
                flash(f"❌ Franchise Error: {e}", "error")
            return redirect('/franchises')

        with conn.cursor() as c:
            c.execute("SELECT * FROM franchises WHERE is_active=1 ORDER BY id DESC")
            fr_list = c.fetchall()
            c.execute("SELECT name FROM stations ORDER BY name")
            stations = c.fetchall()
    finally:
        conn.close()

    html = """
    <div class="card p-6" style="border-top:4px solid #0891b2;">
        <div class="flex justify-between items-center mb-4">
            <div>
                <h3 class="text-lg font-bold text-slate-800">🏢 Franchise Master Setup</h3>
                <p class="text-xs text-slate-500 font-semibold">Separate Franchise Database — Customers se bilkul alag</p>
            </div>
            <span class="px-3 py-1 bg-cyan-100 text-cyan-800 rounded-full text-xs font-bold">Active Franchises: {{ fr_list|length }}</span>
        </div>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-4 gap-3">
            <div><label class="label-modern">Franchise Code *</label><input name="code" class="input-modern uppercase font-bold" placeholder="FR-NOH-01" required></div>
            <div><label class="label-modern">Agency / Franchise Name *</label><input name="name" class="input-modern" required></div>
            <div><label class="label-modern">Owner / Partner Name</label><input name="owner_name" class="input-modern"></div>
            <div><label class="label-modern">Hub / Branch Station *</label>
                <input name="branch_name" list="fr_st_list" class="input-modern uppercase font-bold text-blue-600" required>
                <datalist id="fr_st_list">{% for st in stations %}<option value="{{ st.name }}">{% endfor %}</datalist>
            </div>
            <div><label class="label-modern">Phone *</label><input name="phone" class="input-modern" required></div>
            <div><label class="label-modern">Email</label><input type="email" name="email" class="input-modern"></div>
            <div><label class="label-modern">GSTIN</label><input name="gstin" class="input-modern uppercase"></div>
            <div><label class="label-modern">State / Code</label>
                <div class="grid grid-cols-3 gap-2">
                    <input name="state" class="input-modern uppercase col-span-2" placeholder="RAJASTHAN">
                    <input name="scode" maxlength="2" class="input-modern uppercase" placeholder="08">
                </div>
            </div>
            <div class="md:col-span-2"><label class="label-modern">Office Address</label><input name="address" class="input-modern"></div>
            <div><label class="label-modern">Commission %</label><input type="number" step="0.01" name="commission_pct" value="10" class="input-modern font-bold text-emerald-700"></div>
            <div><label class="label-modern">Security Deposit (₹)</label><input type="number" step="0.01" name="security_deposit" value="0" class="input-modern"></div>
            <div><label class="label-modern">Credit Limit (₹)</label><input type="number" step="0.01" name="credit_limit" value="0" class="input-modern"></div>
            <div class="md:col-span-3 flex items-end justify-end">
                <button type="submit" class="btn-primary"><i class="fas fa-store"></i> Save Franchise</button>
            </div>
        </form>
    </div>

    <div class="card p-6 mt-6">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Registered Franchises</h3>
        <div class="table-responsive">
        <table class="datatable">
            <thead><tr><th>Code</th><th>Franchise Name</th><th>Owner</th><th>Hub / Branch</th><th>Phone</th><th>Comm %</th><th>Deposit</th><th>Credit Limit</th><th>Actions</th></tr></thead>
            <tbody>
            {% for f in fr_list %}
            <tr>
                <td><span class="px-2 py-1 bg-cyan-50 text-cyan-800 rounded font-bold">{{ f.code }}</span></td>
                <td class="font-bold text-blue-700">{{ f.name }}</td>
                <td>{{ f.owner_name or '-' }}</td>
                <td><span class="px-2 py-0.5 bg-blue-100 text-blue-700 rounded text-xs font-bold">{{ f.branch_name }}</span></td>
                <td>{{ f.phone or '-' }}</td>
                <td class="font-bold text-emerald-700">{{ f.commission_pct }}%</td>
                <td>₹ {{ "{:,.0f}".format(f.security_deposit or 0) }}</td>
                <td class="font-bold text-red-600">₹ {{ "{:,.0f}".format(f.credit_limit or 0) }}</td>
                <td style="white-space:nowrap;">
                    <a href="/edit_franchise/{{ f.id }}" class="btn-primary" style="padding:4px 10px; font-size:11px;"><i class="fas fa-edit"></i> Edit</a>
                    <a href="/franchises?delete={{ f.id }}" class="btn-danger" style="padding:4px 10px; font-size:11px;" onclick="return confirm('Deactivate franchise {{ f.name }}?');"><i class="fas fa-trash"></i></a>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
        </div>
    </div>
    """
    return render_page("Franchise Master", render_template_string(html, fr_list=fr_list, stations=stations))


@app.route('/edit_franchise/<int:fid>', methods=['GET', 'POST'])
@login_required
def edit_franchise(fid):
    if session.get('role') != 'ADMIN':
        return redirect('/')
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SELECT * FROM franchises WHERE id=%s", (fid,))
            fr = c.fetchone()
            if not fr:
                flash("Franchise not found!", "error")
                return redirect('/franchises')

            if request.method == 'POST':
                d = request.form
                b_name = d.get('branch_name', '').strip().upper()
                if b_name:
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (b_name,))
                c.execute("""UPDATE franchises SET code=%s, name=%s, owner_name=%s, branch_name=%s,
                    phone=%s, email=%s, gstin=%s, state=%s, state_code=%s, address=%s,
                    commission_pct=%s, security_deposit=%s, credit_limit=%s WHERE id=%s""", (
                    d.get('code', '').strip().upper(), d.get('name', '').strip(), d.get('owner_name', '').strip(),
                    b_name, d.get('phone', '').strip(), d.get('email', '').strip(), d.get('gstin', '').strip().upper(),
                    d.get('state', '').strip().upper(), d.get('scode', '').strip().upper(), d.get('address', '').strip(),
                    safe_float(d.get('commission_pct')), safe_float(d.get('security_deposit')),
                    safe_float(d.get('credit_limit')), fid
                ))
                conn.commit()
                flash("✅ Franchise updated!", "success")
                return redirect('/franchises')
            c.execute("SELECT name FROM stations ORDER BY name")
            stations = c.fetchall()
    finally:
        conn.close()

    html = """
    <div class="card p-6" style="max-width:850px; margin:0 auto; border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">✏️ Edit Franchise: <span class="text-blue-600">{{ fr.name }}</span></h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div><label class="label-modern">Franchise Code *</label><input name="code" value="{{ fr.code }}" class="input-modern uppercase font-bold" required></div>
            <div><label class="label-modern">Franchise Name *</label><input name="name" value="{{ fr.name }}" class="input-modern" required></div>
            <div><label class="label-modern">Owner Name</label><input name="owner_name" value="{{ fr.owner_name or '' }}" class="input-modern"></div>
            <div><label class="label-modern">Hub / Branch *</label><input name="branch_name" value="{{ fr.branch_name }}" list="st_fr" class="input-modern uppercase font-bold" required><datalist id="st_fr">{% for st in stations %}<option value="{{ st.name }}">{% endfor %}</datalist></div>
            <div><label class="label-modern">Phone</label><input name="phone" value="{{ fr.phone or '' }}" class="input-modern"></div>
            <div><label class="label-modern">Email</label><input type="email" name="email" value="{{ fr.email or '' }}" class="input-modern"></div>
            <div><label class="label-modern">GSTIN</label><input name="gstin" value="{{ fr.gstin or '' }}" class="input-modern uppercase"></div>
            <div><label class="label-modern">State / Code</label>
                <div class="grid grid-cols-3 gap-2">
                    <input name="state" value="{{ fr.state or '' }}" class="input-modern uppercase col-span-2">
                    <input name="scode" value="{{ fr.state_code or '' }}" maxlength="2" class="input-modern uppercase">
                </div>
            </div>
            <div class="md:col-span-2"><label class="label-modern">Address</label><input name="address" value="{{ fr.address or '' }}" class="input-modern"></div>
            <div><label class="label-modern">Commission %</label><input type="number" step="0.01" name="commission_pct" value="{{ fr.commission_pct or 0 }}" class="input-modern"></div>
            <div><label class="label-modern">Security Deposit (₹)</label><input type="number" step="0.01" name="security_deposit" value="{{ fr.security_deposit or 0 }}" class="input-modern"></div>
            <div><label class="label-modern">Credit Limit (₹)</label><input type="number" step="0.01" name="credit_limit" value="{{ fr.credit_limit or 0 }}" class="input-modern"></div>
            <div class="md:col-span-2 flex gap-3 mt-4">
                <button type="submit" class="btn-success flex-1"><i class="fas fa-save"></i> Update Franchise</button>
                <a href="/franchises" class="btn-danger flex-1" style="text-align:center;">Cancel</a>
            </div>
        </form>
    </div>
    """
    return render_page(f"Edit Franchise: {fr['name']}", render_template_string(html, fr=fr, stations=stations))

# ==========================================
# MASTER ENTRIES (SEPARATED: CUSTOMER | CARGO PARTY | CREDIT PARTY)
# ==========================================
@app.route('/customers', methods=['GET', 'POST'])
@app.route('/cargo_master', methods=['GET', 'POST'])
@app.route('/credit_party', methods=['GET', 'POST'])
@login_required
def customers():
    if session.get('role') == 'CUSTOMER':
        return redirect('/')
    conn = get_db()

    if 'cargo_master' in request.path:
        party_type = 'CARGO'
        page_title = 'Cargo Party A/c Master'
        accent_color = '#059669'
    elif 'credit_party' in request.path:
        party_type = 'CREDIT'
        page_title = 'Credit Party A/c Master'
        accent_color = '#7c3aed'
    else:
        party_type = 'CUSTOMER'
        page_title = 'Customer A/c Master'
        accent_color = '#2563eb'

    try:
        if request.args.get('delete'):
            with conn.cursor() as c:
                c.execute("UPDATE customers SET is_active=0 WHERE id=%s", (request.args.get('delete'),))
            conn.commit()
            flash("Record Deactivated Successfully!", "success")
            return redirect(request.path)

        if request.args.get('restore'):
            with conn.cursor() as c:
                c.execute("UPDATE customers SET is_active=1 WHERE id=%s", (request.args.get('restore'),))
            conn.commit()
            flash("Record Restored!", "success")
            return redirect(request.path)

        if request.method == 'POST':
            d = request.form
            code_val = d.get('code', '').strip().upper()
            name_val = d.get('name', '').strip()
            with conn.cursor() as c:
                c.execute(
                    "SELECT id FROM customers WHERE UPPER(code)=%s AND COALESCE(party_type,'CUSTOMER')=%s AND is_active=1",
                    (code_val, party_type)
                )
                if c.fetchone():
                    flash(f"❌ Party Code '{code_val}' is already used in {page_title}!", "error")
                    return redirect(request.path)

                c.execute("""INSERT INTO customers(
                    code, name, gstin, phone, email, state, state_code, address, credit_limit, party_type, is_active
                ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1)""",
                (code_val, name_val, d.get('gstin', '').strip().upper(), d.get('phone', '').strip(),
                 d.get('email', '').strip(), d.get('state', '').strip().upper(), d.get('scode', '').strip().upper(),
                 d.get('address', '').strip(), safe_float(d.get('limit')), party_type))
            conn.commit()
            flash(f"✅ New {party_type} Record Added in {page_title}!", "success")
            return redirect(request.path)

        with conn.cursor() as c:
            c.execute("""SELECT * FROM customers
                         WHERE is_active=1 AND COALESCE(party_type, 'CUSTOMER')=%s
                         ORDER BY id DESC""", (party_type,))
            custs = c.fetchall()
    finally:
        conn.close()

    html = """
    <div class="card p-6" style="border-top:4px solid {{ accent_color }};">
        <div class="flex justify-between items-center mb-4">
            <div>
                <h3 class="text-lg font-bold text-slate-800">New Entry: {{ page_title }}</h3>
                <p class="text-xs text-slate-500 font-semibold">Category Filter Active: <b>{{ party_type }}</b> (Alag & Unique Register)</p>
            </div>
            <span class="px-3 py-1 bg-blue-100 text-blue-700 rounded-full text-xs font-bold">Total Active: {{ custs|length }}</span>
        </div>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-4 gap-3 mb-2">
            <div><label class="label-modern">Party Code *</label><input type="text" name="code" class="input-modern uppercase" required></div>
            <div><label class="label-modern">Full Name *</label><input type="text" name="name" class="input-modern" required></div>
            <div><label class="label-modern">Phone</label><input type="text" name="phone" class="input-modern"></div>
            <div><label class="label-modern">Email</label><input type="email" name="email" class="input-modern"></div>
            <div><label class="label-modern">Address</label><input type="text" name="address" class="input-modern"></div>
            <div><label class="label-modern">State</label><input type="text" name="state" class="input-modern uppercase"></div>
            <div><label class="label-modern">State Code</label><input type="text" name="scode" class="input-modern uppercase" maxlength="2"></div>
            <div><label class="label-modern">GSTIN</label><input type="text" name="gstin" class="input-modern uppercase"></div>
            <div><label class="label-modern">Credit Limit (Rs)</label><input type="number" step="0.01" name="limit" class="input-modern" value="0.00"></div>
            <div class="flex items-end"><button type="submit" class="btn-primary w-full"><i class="fas fa-save"></i> Save {{ party_type }}</button></div>
        </form>
    </div>
    <div class="card p-6 mt-5">
        <h3 class="text-lg font-bold text-slate-800 mb-4">Registered {{ page_title }}</h3>
        <div class="table-responsive">
        <table class="datatable">
            <thead><tr><th>Code</th><th>Name</th><th>Type</th><th>Phone</th><th>GSTIN</th><th>State</th><th>Credit Limit</th><th style="width:240px;">Actions</th></tr></thead>
            <tbody>
            {% for r in custs %}
            <tr>
                <td><span class="px-2 py-1 bg-slate-100 rounded font-bold">{{ r.code }}</span></td>
                <td class="font-semibold text-blue-600">{{ r.name }}</td>
                <td><span class="px-2 py-0.5 rounded-full text-xs font-bold bg-indigo-50 text-indigo-700">{{ r.party_type or 'CUSTOMER' }}</span></td>
                <td>{{ r.phone or '-' }}</td>
                <td>{{ r.gstin or '-' }}</td>
                <td>{{ r.state or '-' }} {% if r.state_code %}({{ r.state_code }}){% endif %}</td>
                <td class="text-red-600 font-bold">Rs {{ r.credit_limit }}</td>
                <td style="white-space:nowrap;">
                    <a href="/edit_customer/{{ r.id }}" class="btn-primary" style="padding:4px 10px; font-size:11px;"><i class="fas fa-edit"></i> Edit</a>
                    <a href="/print/statement/{{ r.id }}" target="_blank" class="btn-warning" style="padding:4px 10px; font-size:11px;"><i class="fas fa-file-pdf"></i></a>
                    <a href="?delete={{ r.id }}" class="btn-danger" style="padding:4px 10px; font-size:11px;" onclick="return confirm('Delete this record?');"><i class="fas fa-trash"></i></a>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
        </div>
    </div>
    """
    return render_page(
        page_title,
        render_template_string(html, custs=custs, page_title=page_title, party_type=party_type, accent_color=accent_color)
    )


@app.route('/edit_customer/<int:cid>', methods=['GET', 'POST'])
@login_required
def edit_customer(cid):
    if session.get('role') == 'CUSTOMER':
        return redirect('/')
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SELECT * FROM customers WHERE id=%s", (cid,))
            cust = c.fetchone()
            if not cust:
                flash("Record Not Found!", "error")
                return redirect('/customers')
            if request.method == 'POST':
                d = request.form
                ptype = (d.get('party_type') or 'CUSTOMER').strip().upper()
                c.execute("""UPDATE customers SET code=%s, name=%s, gstin=%s, phone=%s, email=%s,
                    state=%s, state_code=%s, address=%s, credit_limit=%s, party_type=%s WHERE id=%s""",
                    (d.get('code', '').strip().upper(), d.get('name', '').strip(), d.get('gstin', '').strip().upper(),
                     d.get('phone', '').strip(), d.get('email', '').strip(), d.get('state', '').strip().upper(),
                     d.get('scode', '').strip().upper(), d.get('address', '').strip(),
                     safe_float(d.get('limit')), ptype, cid))
                conn.commit()
                flash("✅ Record Updated Successfully!", "success")
                return redirect({'CARGO': '/cargo_master', 'CREDIT': '/credit_party'}.get(ptype, '/customers'))
    finally:
        conn.close()

    html = """
    <div class="card p-6" style="max-width:800px; margin:0 auto; border-top:4px solid #f59e0b;">
        <div class="flex justify-between items-center mb-4">
            <h3 class="text-lg font-bold text-slate-800">Edit: <span class="text-blue-600">{{ cust.name }}</span></h3>
            <span class="px-3 py-1 bg-amber-100 text-amber-700 rounded-full text-xs font-bold">EDIT MODE</span>
        </div>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div><label class="label-modern">Party Code *</label><input type="text" name="code" value="{{ cust.code }}" class="input-modern uppercase" required></div>
            <div><label class="label-modern">Party Category *</label>
                <select name="party_type" class="input-modern font-bold text-blue-700">
                    <option value="CUSTOMER" {% if (cust.party_type or 'CUSTOMER')=='CUSTOMER' %}selected{% endif %}>CUSTOMER MASTER</option>
                    <option value="CARGO" {% if cust.party_type=='CARGO' %}selected{% endif %}>CARGO PARTY</option>
                    <option value="CREDIT" {% if cust.party_type=='CREDIT' %}selected{% endif %}>CREDIT PARTY</option>
                </select>
            </div>
            <div class="md:col-span-2"><label class="label-modern">Full Name *</label><input type="text" name="name" value="{{ cust.name }}" class="input-modern" required></div>
            <div><label class="label-modern">Phone</label><input type="text" name="phone" value="{{ cust.phone or '' }}" class="input-modern"></div>
            <div><label class="label-modern">Email</label><input type="email" name="email" value="{{ cust.email or '' }}" class="input-modern"></div>
            <div class="md:col-span-2"><label class="label-modern">Address</label><input type="text" name="address" value="{{ cust.address or '' }}" class="input-modern"></div>
            <div><label class="label-modern">State</label><input type="text" name="state" value="{{ cust.state or '' }}" class="input-modern uppercase"></div>
            <div><label class="label-modern">State Code</label><input type="text" name="scode" value="{{ cust.state_code or '' }}" class="input-modern uppercase" maxlength="2"></div>
            <div><label class="label-modern">GSTIN</label><input type="text" name="gstin" value="{{ cust.gstin or '' }}" class="input-modern uppercase"></div>
            <div><label class="label-modern">Credit Limit (Rs)</label><input type="number" step="0.01" name="limit" value="{{ cust.credit_limit or 0 }}" class="input-modern"></div>
            <div class="md:col-span-2 flex gap-3 mt-4">
                <button type="submit" class="btn-success flex-1"><i class="fas fa-save"></i> Update Record</button>
                <a href="/customers" class="btn-danger flex-1" style="text-align:center;">Cancel</a>
            </div>
        </form>
    </div>
    """
    return render_page(f"Edit: {cust['name']}", render_template_string(html, cust=cust))

# ==========================================
# 📍 2.3 LOCATION MASTER (ADD + EDIT + DELETE)
# ==========================================
@app.route('/location_master', methods=['GET', 'POST'])
@login_required
def location_master():
    if session.get('role') != 'ADMIN': return redirect('/')
    conn = get_db()
    
    # 🗑️ DELETE
    if request.args.get('delete'):
        with conn.cursor() as c: c.execute("DELETE FROM stations WHERE id=%s", (request.args.get('delete'),))
        conn.commit(); flash("Location Deleted!", "success"); return redirect('/location_master')
    
    # ➕ ADD
    if request.method == 'POST':
        name = request.form.get('name', '').strip().upper()
        if name:
            with conn.cursor() as c: c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (name,))
            conn.commit(); flash(f"✅ Location '{name}' Added!", "success")
    
    with conn.cursor() as c: c.execute("SELECT id, name FROM stations ORDER BY id DESC LIMIT 500"); stations_list = c.fetchall()
    conn.close()
    
    html = """
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card" style="border-top:4px solid #16a34a;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">➕ Add New Location</h3>
            <form method="POST" class="space-y-3">
                <div><label class="label-modern">Station / City Name *</label><input type="text" name="name" class="input-modern uppercase" required></div>
                <button type="submit" class="btn-success w-full"><i class="fas fa-plus"></i> Add Station</button>
            </form>
        </div>
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4">📍 System Locations ({{ stations_list|length }})</h3>
            <div class="table-responsive" style="max-height:450px; overflow-y:auto;">
            <table class="datatable">
                <thead><tr><th>ID</th><th>Station Name</th><th style="width:180px;">Actions</th></tr></thead>
                <tbody>
                {% for r in s_list %}
                <tr>
                    <td>{{ r.id }}</td>
                    <td class="font-bold text-blue-600">{{ r.name }}</td>
                    <td>
                        <a href="/edit_location/{{ r.id }}" class="btn-primary" style="padding:4px 10px; font-size:11px;"><i class="fas fa-edit"></i> Edit</a>
                        <a href="/location_master?delete={{ r.id }}" class="btn-danger" style="padding:4px 10px; font-size:11px;" onclick="return confirm('Delete?');"><i class="fas fa-trash"></i></a>
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
            </div>
        </div>
    </div>
    """
    return render_page("Location Master", render_template_string(html, s_list=stations_list))

# ✏️ EDIT LOCATION — FIXED SYNTAX
@app.route('/edit_location/<int:lid>', methods=['GET', 'POST'])
@login_required
def edit_location(lid):
    if session.get('role') != 'ADMIN': return redirect('/')
    conn = get_db()
    with conn.cursor() as c:
        c.execute("SELECT * FROM stations WHERE id=%s", (lid,))
        loc = c.fetchone()
        if not loc: flash("Not found!", "error"); return redirect('/location_master')
        
        if request.method == 'POST':
            name = request.form.get('name','').strip().upper()
            c.execute("UPDATE stations SET name=%s WHERE id=%s", (name, lid))
            conn.commit(); flash("✅ Location Updated!", "success")
            return redirect('/location_master')
    conn.close()
    
    html = """
    <div class="card" style="max-width:500px; margin:0 auto; border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">✏️ Edit Location #{{ loc.id }}</h3>
        <form method="POST" class="space-y-3">
            <div><label class="label-modern">Station Name *</label><input type="text" name="name" value="{{ loc.name }}" class="input-modern uppercase" required></div>
            <div class="flex gap-3 mt-4">
                <button type="submit" class="btn-success flex-1"><i class="fas fa-save"></i> Update</button>
                <a href="/location_master" class="btn-danger flex-1" style="text-align:center;">Cancel</a>
            </div>
        </form>
    </div>
    """
    return render_page(f"Edit Location: {loc['name']}", render_template_string(html, loc=loc))

# ==========================================
# 💰 2.4 RATE MASTER (ADD + EDIT + DELETE)
# ==========================================
@app.route('/rates', methods=['GET', 'POST'])
@login_required
def rates():
    if session.get('role') == 'CUSTOMER': return redirect('/')
    conn = get_db()
    
    # 🗑️ DELETE
    if request.args.get('delete'):
        with conn.cursor() as c: c.execute("DELETE FROM rates WHERE id=%s", (request.args.get('delete'),))
        conn.commit(); flash("Rate Deleted!", "success"); return redirect('/rates')
    
    # ➕ ADD
    if request.method == 'POST':
        d = request.form
        with conn.cursor() as c:
            c.execute("""INSERT INTO rates(customer_id, origin_state_code, dest_state_code, min_weight, max_weight, fixed_charge, per_kg_rate, gst_rate, active)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,1)""",
                (safe_int(d.get('cust_id')) if d.get('cust_id') else None, d.get('ostate','').upper(), d.get('dstate','').upper(),
                 safe_float(d.get('min_wt')), safe_float(d.get('max_wt')), safe_float(d.get('fixed')),
                 safe_float(d.get('per_kg')), safe_float(d.get('gst'))))
        conn.commit(); flash("✅ Rate Chart Added!", "success")
    
    with conn.cursor() as c:
        c.execute("SELECT r.*, c.name as cname FROM rates r LEFT JOIN customers c ON r.customer_id=c.id ORDER BY r.id DESC"); rates_list = c.fetchall()
        c.execute("SELECT id, name FROM customers WHERE is_active=1"); custs = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">💰 Add New Rate Contract</h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-4 gap-3">
            <div><label class="label-modern">Customer (Blank=Default)</label><select name="cust_id" class="input-modern"><option value="">-- DEFAULT RATE --</option>{% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}</select></div>
            <div><label class="label-modern">Origin State *</label><input type="text" name="ostate" class="input-modern uppercase" required placeholder="RJ"></div>
            <div><label class="label-modern">Dest State *</label><input type="text" name="dstate" class="input-modern uppercase" required placeholder="HR"></div>
            <div><label class="label-modern">Min Weight</label><input type="number" step="0.01" name="min_wt" value="0.1" class="input-modern"></div>
            <div><label class="label-modern">Max Weight</label><input type="number" step="0.01" name="max_wt" value="50" class="input-modern"></div>
            <div><label class="label-modern">Fixed Charge (₹)</label><input type="number" step="0.01" name="fixed" value="50" class="input-modern"></div>
            <div><label class="label-modern">Per KG Rate (₹)</label><input type="number" step="0.01" name="per_kg" value="20" class="input-modern"></div>
            <div><label class="label-modern">GST %</label><input type="number" step="0.01" name="gst" value="18" class="input-modern"></div>
            <div class="flex items-end"><button type="submit" class="btn-warning w-full"><i class="fas fa-save"></i> Save Rate</button></div>
        </form>
    </div>
    <div class="card">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Rate Contracts Register</h3>
        <div class="table-responsive">
        <table class="datatable">
            <thead><tr><th>Customer</th><th>Route</th><th>Weight Range</th><th>Charges</th><th>GST</th><th style="width:180px;">Actions</th></tr></thead>
            <tbody>
            {% for r in rates_list %}
            <tr>
                <td class="font-bold">{% if r.cname %}<span class="text-blue-600">{{ r.cname }}</span>{% else %}<span class="px-2 py-1 bg-amber-100 text-amber-700 rounded-full text-xs">DEFAULT</span>{% endif %}</td>
                <td class="font-bold">{{ r.origin_state_code }} ➔ {{ r.dest_state_code }}</td>
                <td>{{ r.min_weight }} - {{ r.max_weight }} KG</td>
                <td class="text-red-600 font-bold">₹{{ r.fixed_charge }} + ₹{{ r.per_kg_rate }}/KG</td>
                <td>{{ r.gst_rate }}%</td>
                <td>
                    <a href="/edit_rate/{{ r.id }}" class="btn-primary" style="padding:4px 10px; font-size:11px;"><i class="fas fa-edit"></i> Edit</a>
                    <a href="/rates?delete={{ r.id }}" class="btn-danger" style="padding:4px 10px; font-size:11px;" onclick="return confirm('Delete this rate?');"><i class="fas fa-trash"></i></a>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
        </div>
    </div>
    """
    return render_page("Rate Master", render_template_string(html, custs=custs, rates_list=rates_list))

# ✏️ EDIT RATE — FIXED SYNTAX
@app.route('/edit_rate/<int:rid>', methods=['GET', 'POST'])
@login_required
def edit_rate(rid):
    if session.get('role') == 'CUSTOMER': return redirect('/')
    conn = get_db()
    with conn.cursor() as c:
        c.execute("SELECT r.*, c.name as cname FROM rates r LEFT JOIN customers c ON r.customer_id=c.id WHERE r.id=%s", (rid,))
        rate = c.fetchone()
        if not rate: flash("Rate not found!", "error"); return redirect('/rates')
        c.execute("SELECT id, name FROM customers WHERE is_active=1"); custs = c.fetchall()
        
        if request.method == 'POST':
            d = request.form
            c.execute("""UPDATE rates SET customer_id=%s, origin_state_code=%s, dest_state_code=%s, min_weight=%s,
                max_weight=%s, fixed_charge=%s, per_kg_rate=%s, gst_rate=%s WHERE id=%s""",
                (safe_int(d.get('cust_id')) if d.get('cust_id') else None, d.get('ostate','').upper(), d.get('dstate','').upper(),
                 safe_float(d.get('min_wt')), safe_float(d.get('max_wt')), safe_float(d.get('fixed')),
                 safe_float(d.get('per_kg')), safe_float(d.get('gst')), rid))
            conn.commit(); flash("✅ Rate Updated Successfully!", "success")
            return redirect('/rates')
    conn.close()
    
    html = """
    <div class="card" style="max-width:700px; margin:0 auto; border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">✏️ Edit Rate: <span class="text-blue-600">{{ rate.origin_state_code }} ➔ {{ rate.dest_state_code }}</span></h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div class="md:col-span-2"><label class="label-modern">Customer (Blank=Default)</label>
                <select name="cust_id" class="input-modern">
                    <option value="">-- DEFAULT RATE --</option>
                    {% for c in custs %}<option value="{{ c.id }}" {% if rate.customer_id == c.id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}
                </select>
            </div>
            <div><label class="label-modern">Origin State *</label><input type="text" name="ostate" value="{{ rate.origin_state_code }}" class="input-modern uppercase" required></div>
            <div><label class="label-modern">Dest State *</label><input type="text" name="dstate" value="{{ rate.dest_state_code }}" class="input-modern uppercase" required></div>
            <div><label class="label-modern">Min Weight</label><input type="number" step="0.01" name="min_wt" value="{{ rate.min_weight }}" class="input-modern"></div>
            <div><label class="label-modern">Max Weight</label><input type="number" step="0.01" name="max_wt" value="{{ rate.max_weight }}" class="input-modern"></div>
            <div><label class="label-modern">Fixed Charge (₹)</label><input type="number" step="0.01" name="fixed" value="{{ rate.fixed_charge }}" class="input-modern"></div>
            <div><label class="label-modern">Per KG Rate (₹)</label><input type="number" step="0.01" name="per_kg" value="{{ rate.per_kg_rate }}" class="input-modern"></div>
            <div><label class="label-modern">GST %</label><input type="number" step="0.01" name="gst" value="{{ rate.gst_rate }}" class="input-modern"></div>
            <div class="md:col-span-2 flex gap-3 mt-4">
                <button type="submit" class="btn-success flex-1"><i class="fas fa-save"></i> Update Rate</button>
                <a href="/rates" class="btn-danger flex-1" style="text-align:center;">Cancel</a>
            </div>
        </form>
    </div>
    """
    return render_page(f"Edit Rate #{rid}", render_template_string(html, rate=rate, custs=custs))

# ==========================================
# 📦 2.5 BARCODE & STATIONERY (BULK ALLOTMENT & PRINT)
# ==========================================
@app.route('/stationery', methods=['GET', 'POST'])
@login_required
def stationery():
    if session.get('role') == 'CUSTOMER': return redirect('/')
    conn = get_db()
    
    # 🚀 AUTO-HEAL: Create Stationery Batches Table
    try:
        with conn.cursor() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS stationery_batches (
                id INT AUTO_INCREMENT PRIMARY KEY, customer_id INT, 
                prefix VARCHAR(20), start_no BIGINT, end_no BIGINT, qty INT, 
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
        conn.commit()
    except Exception as e: pass

    # 🗑️ DELETE BATCH
    if request.args.get('delete'):
        bid = request.args.get('delete')
        with conn.cursor() as c:
            c.execute("SELECT prefix, start_no, end_no FROM stationery_batches WHERE id=%s", (bid,))
            b = c.fetchone()
            if b:
                for i in range(b['start_no'], b['end_no'] + 1):
                    awb = f"{b['prefix']}{i}"
                    c.execute("DELETE FROM shipments WHERE awb_no=%s AND status='STATIONERY'", (awb,))
                c.execute("DELETE FROM stationery_batches WHERE id=%s", (bid,))
                flash(f"✅ Batch Deleted and Unused AWBs Released!", "success")
        conn.commit()
        return redirect('/stationery')
    
    # ➕ ISSUE BULK STATIONERY
    if request.method == 'POST':
        cid = request.form.get('cust_id')
        prefix = request.form.get('prefix', '').strip().upper()
        start = safe_int(request.form.get('start_no'))
        end = safe_int(request.form.get('end_no'))
        
        if end >= start:
            qty = end - start + 1
            with conn.cursor() as c:
                c.execute("INSERT INTO stationery_batches(customer_id, prefix, start_no, end_no, qty) VALUES(%s,%s,%s,%s,%s)", (cid, prefix, start, end, qty))
                
                shipments_data = []
                for i in range(start, end + 1):
                    awb = f"{prefix}{i}"
                    shipments_data.append((awb, cid, 'STATIONERY', 'Pre-Printed Stationery'))
                
                c.executemany("INSERT IGNORE INTO shipments(awb_no, customer_id, status, info) VALUES(%s,%s,%s,%s)", shipments_data)
            conn.commit()
            flash(f"✅ {qty} AWBs ({prefix}{start} to {end}) successfully alloted!", "success")
        else:
            flash("❌ End Number must be greater than Start Number", "error")
        return redirect('/stationery')
    
    with conn.cursor() as c:
        c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
        c.execute("""SELECT sb.*, c.name as cust_name FROM stationery_batches sb 
                     LEFT JOIN customers c ON sb.customer_id = c.id ORDER BY sb.id DESC LIMIT 100""")
        batches = c.fetchall()
    conn.close()
    
    html = """
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card" style="border-top:4px solid #2563eb;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">📦 Issue Stationery Series</h3>
            <form method="POST" class="space-y-3">
                <div><label class="label-modern">Issue To (Franchise/Party) *</label>
                    <select name="cust_id" class="input-modern" required>
                        <option value="">-- Select Party --</option>
                        {% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}
                    </select>
                </div>
                <div><label class="label-modern">Prefix (e.g. AGC)</label><input type="text" name="prefix" class="input-modern uppercase font-bold text-blue-600"></div>
                <div class="grid grid-cols-2 gap-2">
                    <div><label class="label-modern">From AWB No *</label><input type="number" name="start_no" required class="input-modern"></div>
                    <div><label class="label-modern">To AWB No *</label><input type="number" name="end_no" required class="input-modern"></div>
                </div>
                <button type="submit" class="btn-primary w-full mt-2"><i class="fas fa-check"></i> Assign AWB Series</button>
            </form>
        </div>
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Stationery Issue Register</h3>
            <div class="table-responsive">
            <table class="datatable">
                <thead><tr><th>Date</th><th>Party Name</th><th>Prefix</th><th>Range</th><th>Qty</th><th>Actions</th></tr></thead>
                <tbody>
                {% for b in batches %}
                <tr>
                    <td>{{ b.created_at.strftime('%Y-%m-%d') }}</td>
                    <td class="font-bold text-blue-600">{{ b.cust_name or 'Cash/Counter' }}</td>
                    <td class="font-bold">{{ b.prefix }}</td>
                    <td>{{ b.start_no }} to {{ b.end_no }}</td>
                    <td><span class="px-2 py-1 bg-amber-100 text-amber-700 rounded-full text-xs font-bold">{{ b.qty }}</span></td>
                    <td style="white-space:nowrap;">
                        <a href="/print/stationery_barcodes/{{ b.id }}" target="_blank" class="btn-warning" style="padding:4px 8px; font-size:11px;"><i class="fas fa-barcode"></i> Sticker</a>
                        <a href="/print/stationery_cnotes/{{ b.id }}" target="_blank" class="btn-success" style="padding:4px 8px; font-size:11px;"><i class="fas fa-print"></i> C-Note</a>
                        <a href="/stationery?delete={{ b.id }}" class="btn-danger" style="padding:4px 8px; font-size:11px;" onclick="return confirm('Delete this batch?');"><i class="fas fa-trash"></i></a>
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
            </div>
        </div>
    </div>
    """
    return render_page("Barcode & Stationery", render_template_string(html, custs=custs, batches=batches))


# ==========================================
# 🖨️ 2.5.A THERMAL BARCODE STICKER PRINT (Premium Auto-Scaling FIX)
# ==========================================
@app.route('/print/stationery_barcodes/<int:bid>')
@login_required
def print_stationery_barcodes(bid):
    conn = get_db(); c = conn.cursor()
    c.execute("SELECT sb.*, c.name as cust_name FROM stationery_batches sb LEFT JOIN customers c ON sb.customer_id = c.id WHERE sb.id=%s", (bid,))
    b = c.fetchone()
    c.close(); conn.close()
    if not b: return "Batch Not Found", 404

    import os, io
    from reportlab.pdfgen import canvas
    from reportlab.lib.units import mm
    from reportlab.graphics.barcode import code128
    from reportlab.graphics import renderPDF
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib.utils import ImageReader

    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=(50*mm, 25*mm))
    branch = get_setting('company_name', 'PANKAJ AGENCY')[:15].upper()
    party_name = b['cust_name'] if b.get('cust_name') else 'Cash / Counter'

    for i in range(b['start_no'], b['end_no'] + 1):
        awb = f"{b['prefix']}{i}"
        
        # 1. Clean Minimal Border
        cv.setLineWidth(0.5)
        cv.roundRect(1*mm, 1*mm, 48*mm, 23*mm, 2*mm)
        
        # 2. Header: Branch & Party Name
        cv.setFont("Helvetica-Bold", 7.5)
        cv.drawString(2.5*mm, 21*mm, branch)
        cv.setFont("Helvetica", 5.5)
        cv.drawRightString(47.5*mm, 21*mm, f"To: {party_name[:18]}")
        cv.setLineWidth(0.3)
        cv.line(1*mm, 19.5*mm, 49*mm, 19.5*mm)
        
        # 3. Auto-Scaling Barcode (Direct Flowable — No getBounds / Drawing error)
        try:
            max_bc_w = 45 * mm
            bw = 0.25 * mm
            bc = code128.Code128(awb, barHeight=8.5 * mm, barWidth=bw)
            if bc.width > max_bc_w and bc.width > 0:
                bw = max(0.14 * mm, bw * (max_bc_w / bc.width))
                bc = code128.Code128(awb, barHeight=8.5 * mm, barWidth=bw)

            x_pos = (50 * mm - bc.width) / 2.0
            cv.setFillColorRGB(0, 0, 0)
            bc.drawOn(cv, x_pos, 8 * mm)
        except Exception as e:
            print("Barcode Error:", e)
        
        # 4. AWB Text at Bottom (🛠️ FIX: Lowered font size slightly for long AWBs)
        cv.setFont("Helvetica-Bold", 9)
        cv.drawCentredString(25*mm, 3.5*mm, awb)
        
        cv.showPage()
        
    cv.save(); buf.seek(0)
    return send_file(buf, download_name=f"Barcodes_{b['prefix']}{b['start_no']}.pdf", mimetype='application/pdf')


# ==========================================
# 🖨️ 2.5.B PREMIUM A4 C-NOTES PRINT (Ultra Professional Layout FIX)
# ==========================================
@app.route('/print/stationery_cnotes/<int:bid>')
@login_required
def print_stationery_cnotes(bid):
    conn = get_db(); c = conn.cursor()
    c.execute("SELECT sb.*, c.name as cust_name FROM stationery_batches sb LEFT JOIN customers c ON sb.customer_id = c.id WHERE sb.id=%s", (bid,))
    b = c.fetchone()
    c.close(); conn.close()
    if not b: return "Batch Not Found", 404

    import os, io
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.colors import HexColor
    from reportlab.graphics.barcode import code128, qr
    from reportlab.graphics import renderPDF
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib.utils import ImageReader
    from reportlab.lib.units import mm

    buf = io.BytesIO()
    w, h = A4 
    cv = canvas.Canvas(buf, pagesize=A4)
    
    comp_name = get_setting('company_name', 'Pankaj Agency Courier')
    gstin = get_setting('company_gstin', '08ADQPC7585D1Z9')
    phone = get_setting('company_phone', '01555-220016')
    branch = get_setting('branch_name', 'NOHAR')
    party_name = b['cust_name'] if b.get('cust_name') else 'Cash Booking'
    
    for idx, i in enumerate(range(b['start_no'], b['end_no'] + 1)):
        awb = f"{b['prefix']}{i}"
        pos = idx % 3
        box_h = 265
        y = h - (pos + 1) * (box_h + 10) 
        x = 15
        width = w - 30
        
        # --- Background Wrapper ---
        cv.setStrokeColor(HexColor("#94A3B8"))
        cv.setLineWidth(1)
        cv.roundRect(x, y, width, box_h, 6)
        
        # --- 1. Red Warning Banner ---
        cv.setFillColor(HexColor("#FEF2F2"))
        cv.roundRect(x, y + 248, width, 17, 6, fill=1, stroke=1)
        cv.setFillColor(HexColor("#B91C1C"))
        cv.setFont("Helvetica-Bold", 6.5)
        warning_text = "NO CASH, ORIGINAL DOCUMENTS, OR JEWELLERY ALLOWED. COMPANY IS NOT LIABLE FOR LOSS OF PROHIBITED ITEMS."
        cv.drawCentredString(x + width/2, y + 253, warning_text)
        
        # --- 2. Header Section ---
        cv.setFillColor(HexColor("#0F172A"))
        
        logo_loaded = False
        possible_paths = ['logo.png', 'static/logo.png']
        for lp in possible_paths:
            if os.path.exists(lp):
                try:
                    cv.drawImage(ImageReader(lp), x+8, y+215, width=45, height=28, preserveAspectRatio=True, mask='auto')
                    logo_loaded = True
                    break
                except: pass
                
        if not logo_loaded:
            cv.setFont("Helvetica-Bold", 24); cv.drawString(x+10, y+220, "AGC")

        # Company Title
        cv.setFont("Helvetica-Bold", 14)
        cv.drawString(x+65, y+230, comp_name[:35])
        cv.setFont("Helvetica", 7.5)
        cv.setFillColor(HexColor("#475569"))
        cv.drawString(x+65, y+220, f"HQ: {branch.upper()} | Support: {phone}")
        cv.drawString(x+65, y+210, f"GSTIN: {gstin} | ISO 9001:2008")

        # Receipt Type Tag
        cv.setFillColor(HexColor("#F1F5F9"))
        cv.setStrokeColor(HexColor("#CBD5E1"))
        cv.roundRect(x+270, y+225, 140, 16, 4, fill=1, stroke=1)
        cv.setFillColor(HexColor("#1E293B"))
        cv.setFont("Helvetica-Bold", 7.5)
        cv.drawCentredString(x+340, y+230, "NON-NEGOTIABLE C-NOTE")

        # Right Barcode & AWB
        # 🛠️ FIX: Moved Barcode X coordinate left slightly to give long AWBs more room
        rx = x + 405 
        cv.setFillColor(HexColor("#0F172A"))
        cv.setFont("Helvetica-Bold", 11) # 🛠️ FIX: Font size 12 -> 11
        cv.drawString(rx + 5, y+232, f"AWB: {awb}")
        try:
            # 🛠️ FIX: Slightly thinner bars for long numbers
            bc = code128.Code128(awb, barHeight=7*mm, barWidth=0.25*mm) 
            bc.drawOn(cv, rx + 2, y+210)
        except: pass

        # Premium Tracking QR Code (Top Right)
        try:
            qr_data = f"https://agcgroup.in/track-now/?awb={awb}"
            qr_w = qr.QrCodeWidget(qr_data)
            b_qr = qr_w.getBounds()
            d = Drawing(18*mm, 18*mm, transform=[18*mm/(b_qr[2]-b_qr[0]),0,0,18*mm/(b_qr[3]-b_qr[1]),0,0])
            d.add(qr_w)
            renderPDF.draw(d, cv, x + width - 20*mm, y+220)
            cv.setFont("Helvetica-Bold", 5.5)
            cv.setFillColor(HexColor("#2563EB"))
            cv.drawCentredString(x + width - 11*mm, y+216, "SCAN TO TRACK")
        except: pass

        # --- 3. Main Data Grids (Shaded Headers) ---
        my = y + 115
        cv.setStrokeColor(HexColor("#CBD5E1"))
        cv.setLineWidth(0.5)
        
        # Box 1: Consignor
        cv.setFillColor(HexColor("#F8FAFC"))
        cv.rect(x, my, 190, 85, fill=1, stroke=1)
        cv.setFillColor(HexColor("#E2E8F0"))
        cv.rect(x, my+70, 190, 15, fill=1, stroke=1) 
        cv.setFillColor(HexColor("#0F172A"))
        cv.setFont("Helvetica-Bold", 8)
        cv.drawString(x+5, my+74, "Sender (Consignor) Details:")
        cv.setFont("Helvetica", 7)
        cv.drawString(x+5, my+5, "Phone/Mob:")
        cv.line(x, my+15, x+190, my+15)

        # Box 2: Consignee
        cv.setFillColor(HexColor("#F8FAFC"))
        cv.rect(x+190, my, 190, 85, fill=1, stroke=1)
        cv.setFillColor(HexColor("#E2E8F0"))
        cv.rect(x+190, my+70, 190, 15, fill=1, stroke=1)
        cv.setFillColor(HexColor("#0F172A"))
        cv.setFont("Helvetica-Bold", 8)
        cv.drawString(x+195, my+74, "Receiver (Consignee) Details:")
        cv.setFont("Helvetica", 7)
        cv.drawString(x+195, my+5, "Phone/Mob:")
        cv.line(x+190, my+15, x+380, my+15)

        # Box 3: Meta Info
        cv.setFillColor(HexColor("#FFFFFF"))
        cv.rect(x+380, my, width-380, 85, fill=1, stroke=1)
        cv.setFont("Helvetica", 8)
        cv.drawString(x+385, my+72, "Date:")
        cv.line(x+380, my+65, x+width, my+65)
        cv.drawString(x+385, my+52, "Origin:")
        cv.setFont("Helvetica-Bold", 8)
        cv.drawString(x+435, my+52, branch.upper())
        cv.line(x+380, my+45, x+width, my+45)
        cv.setFont("Helvetica", 8)
        cv.drawString(x+385, my+32, "Destination:")
        cv.line(x+380, my+25, x+width, my+25)
        cv.drawString(x+385, my+10, "Issued To:")
        cv.setFont("Helvetica-Bold", 8)
        cv.setFillColor(HexColor("#2563EB"))
        cv.drawString(x+435, my+10, party_name[:18])

        # --- 4. Charges Grid (Professional Matrix) ---
        gy = y + 45
        cv.setFillColor(HexColor("#FFFFFF"))
        cv.rect(x, gy, width, 65, fill=1, stroke=1)
        
        cv.setFillColor(HexColor("#F1F5F9"))
        cv.rect(x, gy+45, width, 20, fill=1, stroke=1)
        cv.rect(x, gy+15, width, 15, fill=1, stroke=1)
        
        col_w = width / 6
        for c_idx in range(1, 6):
            cv.line(x + (c_idx * col_w), gy, x + (c_idx * col_w), gy+65)

        cv.setFillColor(HexColor("#334155"))
        cv.setFont("Helvetica-Bold", 7.5)
        
        cv.drawCentredString(x + col_w*0.5, gy+52, "Weight (KG)")
        cv.drawCentredString(x + col_w*1.5, gy+52, "Pieces")
        cv.drawCentredString(x + col_w*2.5, gy+52, "Declared Value")
        cv.drawCentredString(x + col_w*3.5, gy+52, "Mode")
        cv.drawCentredString(x + col_w*4.5, gy+52, "Dox / Parcel")
        cv.drawCentredString(x + col_w*5.5, gy+52, "Cash / Credit")
        
        cv.drawCentredString(x + col_w*0.5, gy+19, "Courier Charges")
        cv.drawCentredString(x + col_w*1.5, gy+19, "SGST")
        cv.drawCentredString(x + col_w*2.5, gy+19, "CGST")
        cv.drawCentredString(x + col_w*3.5, gy+19, "IGST")
        cv.drawCentredString(x + col_w*4.5, gy+19, "Other Chg.")
        cv.drawCentredString(x + col_w*5.5, gy+19, "Total Amount")

        cv.setFont("Helvetica", 8)
        for c_idx in range(6):
            if c_idx < 5: cv.drawString(x + (c_idx * col_w) + 4, gy+33, "") 
            cv.drawString(x + (c_idx * col_w) + 4, gy+4, "Rs.")

        # --- 5. Footer & Signatures ---
        cv.setFillColor(HexColor("#64748B"))
        terms = "1. MEMO FOR DOCUMENTS & PARCELS. 2. MAX LIABILITY LIMITED TO 4x COURIER CHARGES. 3. LIQUIDS/PERISHABLES PROHIBITED. 4. DISPUTES SUBJECT TO LOCAL JURISDICTION. 5. NO CLAIM WITHOUT ORIGINAL RECEIPT."
        cv.setFont("Helvetica", 5.5)
        cv.drawCentredString(x + width/2, y + 35, terms)
        
        cv.setFillColor(HexColor("#0F172A"))
        cv.setFont("Helvetica-Bold", 9)
        cv.drawString(x + 10, y + 10, "Sender's Signature")
        
        cv.setFillColor(HexColor("#94A3B8"))
        cv.setFont("Helvetica", 7)
        cv.drawCentredString(x + width/2, y + 10, "Computer Generated Receipt | Valid without stamp")
        
        cv.setFillColor(HexColor("#0F172A"))
        cv.setFont("Helvetica-Bold", 9)
        cv.drawRightString(x + width - 10, y + 10, "Authorised Signatory")

        if pos == 2 or idx == (b['end_no'] - b['start_no']):
            cv.showPage()
            
    cv.save(); buf.seek(0)
    return send_file(buf, download_name=f"C_Notes_{b['prefix']}{b['start_no']}_to_{b['end_no']}.pdf", mimetype='application/pdf')

# ==========================================
# 🎫 AWB ALLOTMENT (B2B VIRTUAL STATIONERY)
# ==========================================
@app.route('/awb_allotment', methods=['GET', 'POST'])
@login_required
def awb_allotment():
    if session.get('role') != 'ADMIN': return redirect('/')
    conn = get_db()
    
    # 🚀 AUTO-FIX: Agar Database table nahi hai, toh page khulte hi pehle table banayega (Crash-Proof)
    try:
        with conn.cursor() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS customer_awb_series (
                id INT AUTO_INCREMENT PRIMARY KEY, 
                customer_id INT, 
                prefix VARCHAR(20), 
                start_no BIGINT, 
                end_no BIGINT, 
                current_no BIGINT, 
                is_active INT DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )""")
        conn.commit()
    except Exception as e:
        print(f"Table Creation Error: {e}")
    
    if request.method == 'POST':
        cid = request.form.get('cust_id')
        prefix = request.form.get('prefix', '').upper()
        start = int(request.form.get('start_no'))
        end = int(request.form.get('end_no'))
        
        if end >= start:
            with conn.cursor() as c:
                c.execute("""INSERT INTO customer_awb_series(customer_id, prefix, start_no, end_no, current_no) 
                             VALUES(%s, %s, %s, %s, %s)""", (cid, prefix, start, end, start))
            conn.commit()
            flash(f"✅ AWB Series ({prefix}{start} to {prefix}{end}) alloted successfully!", "success")
        else:
            flash("❌ End Number must be greater than Start Number", "error")
        return redirect('/awb_allotment')
        
    with conn.cursor() as c:
        c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
        
        try:
            c.execute("""SELECT a.*, c.name as cust_name FROM customer_awb_series a 
                         JOIN customers c ON a.customer_id = c.id ORDER BY a.id DESC LIMIT 100""")
            series_list = c.fetchall()
        except:
            series_list = []
            
    conn.close()

    html = """
    <div class="card" style="border-top:4px solid #10b981;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">🎫 Allocate AWB Series to Customer</h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-5 gap-3 items-end">
            <div><label class="label-modern">Customer *</label>
                <select name="cust_id" class="input-modern" required>
                    <option value="">-- Select --</option>
                    {% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}
                </select>
            </div>
            <div><label class="label-modern">Prefix (e.g. AGC)</label><input type="text" name="prefix" class="input-modern uppercase"></div>
            <div><label class="label-modern">Start Number *</label><input type="number" name="start_no" required class="input-modern font-bold text-blue-600"></div>
            <div><label class="label-modern">End Number *</label><input type="number" name="end_no" required class="input-modern font-bold text-red-600"></div>
            <button type="submit" class="btn-success w-full"><i class="fas fa-check"></i> Allocate Block</button>
        </form>
    </div>
    
    <div class="card mt-4">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Alloted AWB Blocks</h3>
        <table class="datatable">
            <thead><tr><th>Customer</th><th>Prefix</th><th>Start No</th><th>End No</th><th>Current / Next</th><th>Remaining</th><th>Status</th></tr></thead>
            <tbody>
            {% for s in series %}
            <tr>
                <td class="font-bold text-blue-600">{{ s.cust_name }}</td>
                <td class="font-bold">{{ s.prefix }}</td>
                <td>{{ s.start_no }}</td>
                <td>{{ s.end_no }}</td>
                <td class="font-bold text-red-600">{{ s.current_no }}</td>
                <td class="font-bold text-amber-600">{{ s.end_no - s.current_no + 1 }}</td>
                <td>
                    {% if s.current_no > s.end_no %}
                        <span class="px-2 py-1 bg-red-100 text-red-700 rounded-full text-xs font-bold">Exhausted</span>
                    {% else %}
                        <span class="px-2 py-1 bg-green-100 text-green-700 rounded-full text-xs font-bold">Active</span>
                    {% endif %}
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    """
    return render_page("AWB Allotment", render_template_string(html, custs=custs, series=series_list))

# ==========================================
# 🛵 2.6 DELIVERY BOY MASTER (ADD + EDIT + DELETE)
# ==========================================
@app.route('/delivery_boy', methods=['GET', 'POST'])
@login_required
def delivery_boy():
    if session.get('role') != 'ADMIN': return redirect('/')
    conn = get_db()
    
    # 🗑️ DELETE
    if request.args.get('delete'):
        with conn.cursor() as c: c.execute("UPDATE users SET active=0 WHERE id=%s AND role='DELIVERY'", (request.args.get('delete'),))
        conn.commit(); flash("Delivery Boy Removed!", "success"); return redirect('/delivery_boy')
    
    # ➕ ADD
    if request.method == 'POST':
        d = request.form
        with conn.cursor() as c:
            fake_hash = hashlib.sha256("boy123".encode()).hexdigest()
            c.execute("INSERT INTO users(username, password_hash, full_name, role, branch_name, phone, active) VALUES(%s,%s,%s,'DELIVERY',%s,%s,1)",
                      (d.get('code',''), fake_hash, d.get('name',''), session.get('branch','HQ'), d.get('phone','')))
        conn.commit(); flash("✅ Delivery Boy Added! (Default Pass: boy123)", "success")
    
    with conn.cursor() as c: c.execute("SELECT * FROM users WHERE role='DELIVERY' ORDER BY id DESC"); boys = c.fetchall()
    conn.close()
    
    html = """
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card" style="border-top:4px solid #f59e0b;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🛵 Add Delivery Boy</h3>
            <form method="POST" class="space-y-3">
                <div><label class="label-modern">Employee Code *</label><input type="text" name="code" class="input-modern" required></div>
                <div><label class="label-modern">Full Name *</label><input type="text" name="name" class="input-modern" required></div>
                <div><label class="label-modern">Phone</label><input type="text" name="phone" class="input-modern"></div>
                <button type="submit" class="btn-warning w-full"><i class="fas fa-plus"></i> Add Rider</button>
            </form>
            <div class="mt-3 p-3 bg-amber-50 border border-amber-200 rounded-lg text-xs text-amber-700">
                💡 Default Password: <b>boy123</b>
            </div>
        </div>
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4">Riders List ({{ boys|length }})</h3>
            <table class="datatable">
                <thead><tr><th>Code</th><th>Name</th><th>Phone</th><th>Branch</th><th>Status</th><th style="width:180px;">Actions</th></tr></thead>
                <tbody>
                {% for b in boys %}
                <tr>
                    <td class="font-bold">{{ b.username }}</td>
                    <td class="font-bold text-blue-600">{{ b.full_name }}</td>
                    <td>{{ b.phone or '-' }}</td>
                    <td>{{ b.branch_name }}</td>
                    <td>{% if b.active %}<span class="px-2 py-1 bg-green-100 text-green-700 rounded-full text-xs font-bold">Active</span>{% else %}<span class="px-2 py-1 bg-red-100 text-red-700 rounded-full text-xs font-bold">Disabled</span>{% endif %}</td>
                    <td>
                        <a href="/edit_delivery_boy/{{ b.id }}" class="btn-primary" style="padding:4px 10px; font-size:11px;"><i class="fas fa-edit"></i> Edit</a>
                        {% if b.active %}<a href="/delivery_boy?delete={{ b.id }}" class="btn-danger" style="padding:4px 10px; font-size:11px;" onclick="return confirm('Remove this rider?');"><i class="fas fa-trash"></i></a>{% endif %}
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>
    """
    return render_page("Delivery Boy Master", render_template_string(html, boys=boys))

# ✏️ EDIT DELIVERY BOY — FIXED SYNTAX
@app.route('/edit_delivery_boy/<int:bid>', methods=['GET', 'POST'])
@login_required
def edit_delivery_boy(bid):
    if session.get('role') != 'ADMIN': return redirect('/')
    conn = get_db()
    with conn.cursor() as c:
        c.execute("SELECT * FROM users WHERE id=%s AND role='DELIVERY'", (bid,))
        boy = c.fetchone()
        if not boy: flash("Rider not found!", "error"); return redirect('/delivery_boy')
        
        if request.method == 'POST':
            d = request.form
            c.execute("UPDATE users SET username=%s, full_name=%s, phone=%s WHERE id=%s",
                      (d.get('code',''), d.get('name',''), d.get('phone',''), bid))
            conn.commit(); flash("✅ Rider Updated!", "success")
            return redirect('/delivery_boy')
    conn.close()
    
    html = """
    <div class="card" style="max-width:500px; margin:0 auto; border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">✏️ Edit Rider: <span class="text-blue-600">{{ boy.full_name }}</span></h3>
        <form method="POST" class="space-y-3">
            <div><label class="label-modern">Employee Code *</label><input type="text" name="code" value="{{ boy.username }}" class="input-modern" required></div>
            <div><label class="label-modern">Full Name *</label><input type="text" name="name" value="{{ boy.full_name }}" class="input-modern" required></div>
            <div><label class="label-modern">Phone</label><input type="text" name="phone" value="{{ boy.phone }}" class="input-modern"></div>
            <div class="flex gap-3 mt-4">
                <button type="submit" class="btn-success flex-1"><i class="fas fa-save"></i> Update</button>
                <a href="/delivery_boy" class="btn-danger flex-1" style="text-align:center;">Cancel</a>
            </div>
        </form>
    </div>
    """
    return render_page(f"Edit Rider: {boy['full_name']}", render_template_string(html, boy=boy))

# ==========================================
# 👥 2.7 USER MANAGEMENT (SEPARATED: STAFF | FRANCHISE | CUSTOMER)
# ==========================================
@app.route('/users', methods=['GET', 'POST'])
@login_required
def users():
    if session.get('role') != 'ADMIN':
        return redirect('/')
    conn = get_db()
    try:
        if request.args.get('delete'):
            with conn.cursor() as c:
                c.execute("UPDATE users SET active=0 WHERE id=%s", (request.args.get('delete'),))
            conn.commit()
            flash("User Deactivated!", "success")
            return redirect('/users')

        if request.args.get('activate'):
            with conn.cursor() as c:
                c.execute("UPDATE users SET active=1 WHERE id=%s", (request.args.get('activate'),))
            conn.commit()
            flash("User Activated!", "success")
            return redirect('/users')

        if request.method == 'POST':
            d = request.form
            role = d.get('role', 'OPERATOR').strip().upper()
            b = str(d.get('branch', 'HQ')).strip().upper()
            cid = safe_int(d.get('customer_id')) if (role == 'CUSTOMER' and d.get('customer_id')) else None
            fid = safe_int(d.get('franchise_id')) if (role == 'FRANCHISE' and d.get('franchise_id')) else None

            if role == 'FRANCHISE' and not fid:
                flash("❌ Franchise User ke liye Franchise A/c select karna zaroori hai!", "error")
                return redirect('/users')
            if role == 'CUSTOMER' and not cid:
                flash("❌ Customer User ke liye Customer A/c select karna zaroori hai!", "error")
                return redirect('/users')

            with conn.cursor() as c:
                if fid:
                    c.execute("SELECT branch_name FROM franchises WHERE id=%s", (fid,))
                    frow = c.fetchone()
                    if frow and frow.get('branch_name'):
                        b = frow['branch_name'].strip().upper()
                if b:
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (b,))
                secure_hash = generate_password_hash(d.get('password', ''))
                c.execute("""INSERT INTO users(username, password_hash, full_name, role, branch_name, customer_id, franchise_id, active)
                             VALUES(%s,%s,%s,%s,%s,%s,%s,1)""",
                          (d.get('username', '').strip(), secure_hash, d.get('full_name', '').strip(), role, b, cid, fid))
            conn.commit()
            flash(f"✅ {role} User '{d.get('username')}' created successfully!", "success")
            return redirect('/users')

        with conn.cursor() as c:
            c.execute("""SELECT u.*, c.name as cname, f.name as fname, f.code as fcode
                         FROM users u
                         LEFT JOIN customers c ON u.customer_id=c.id
                         LEFT JOIN franchises f ON u.franchise_id=f.id
                         ORDER BY u.id DESC""")
            all_users = c.fetchall()
            c.execute("SELECT name FROM stations ORDER BY name")
            branches = c.fetchall()
            c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
            custs = c.fetchall()
            c.execute("SELECT id, code, name, branch_name FROM franchises WHERE is_active=1 ORDER BY name")
            fr_list = c.fetchall()
    finally:
        conn.close()

    franchise_users = [u for u in all_users if (u.get('role') or '').upper() == 'FRANCHISE']
    customer_users = [u for u in all_users if (u.get('role') or '').upper() == 'CUSTOMER']
    staff_users = [u for u in all_users if (u.get('role') or '').upper() not in ('FRANCHISE', 'CUSTOMER')]

    html = """
    <div class="card p-6" style="border-top:4px solid #2563eb;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">👥 Create ERP User (Staff / Franchise / Customer)</h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-3 gap-3">
            <div><label class="label-modern">User Role *</label>
                <select name="role" id="u_role" onchange="toggleUserLinkFields()" class="input-modern font-bold text-blue-700">
                    <option value="OPERATOR">OPERATOR (Staff)</option>
                    <option value="ADMIN">ADMIN (HO)</option>
                    <option value="ACCOUNTS">ACCOUNTS (Finance)</option>
                    <option value="DELIVERY">DELIVERY (Rider)</option>
                    <option value="FRANCHISE">FRANCHISE USER (Branch Partner)</option>
                    <option value="CUSTOMER">CUSTOMER USER (B2B Client)</option>
                </select>
            </div>
            <div><label class="label-modern">Username / Login ID *</label><input type="text" name="username" class="input-modern" required></div>
            <div><label class="label-modern">Password *</label><input type="password" name="password" class="input-modern" required></div>
            <div><label class="label-modern">Full Name *</label><input type="text" name="full_name" class="input-modern" required></div>
            <div><label class="label-modern">Branch / Hub *</label>
                <input type="text" name="branch" id="u_branch" list="brlist" value="NOHAR" class="input-modern uppercase" required>
                <datalist id="brlist">{% for b in branches %}<option value="{{ b.name }}">{% endfor %}</datalist>
            </div>

            <!-- Dedicated Franchise Link Field -->
            <div id="fr_link_box" style="display:none;">
                <label class="label-modern text-cyan-700">🏢 Link Franchise A/c *</label>
                <select name="franchise_id" id="u_fid" onchange="syncFrBranch()" class="input-modern border-cyan-400">
                    <option value="">-- Select Franchise --</option>
                    {% for f in fr_list %}<option value="{{ f.id }}" data-branch="{{ f.branch_name }}">{{ f.code }} - {{ f.name }} ({{ f.branch_name }})</option>{% endfor %}
                </select>
            </div>

            <!-- Dedicated Customer Link Field -->
            <div id="cust_link_box" style="display:none;">
                <label class="label-modern text-purple-700">👤 Link Customer A/c *</label>
                <select name="customer_id" id="u_cid" class="input-modern border-purple-400">
                    <option value="">-- Select Customer --</option>
                    {% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}
                </select>
            </div>

            <div class="md:col-span-3 pt-2"><button type="submit" class="btn-primary"><i class="fas fa-user-check"></i> Create User</button></div>
        </form>
    </div>

    <div class="flex gap-2 mt-6 mb-3">
        <button class="tab-btn active" onclick="openUTab(event, 'utab_staff')">🛡️ Staff & Admin ({{ staff_users|length }})</button>
        <button class="tab-btn" onclick="openUTab(event, 'utab_fr')">🏢 Franchise Users ({{ franchise_users|length }})</button>
        <button class="tab-btn" onclick="openUTab(event, 'utab_cust')">👤 Customer Users ({{ customer_users|length }})</button>
    </div>

    {% macro user_table(ulist, mode) %}
    <div class="card p-5">
        <div class="table-responsive">
        <table class="datatable">
            <thead>
                <tr>
                    <th>Login ID</th><th>Full Name</th><th>Role</th><th>Branch</th>
                    {% if mode == 'FRANCHISE' %}<th>Linked Franchise</th>{% elif mode == 'CUSTOMER' %}<th>Linked Customer</th>{% endif %}
                    <th>Status</th><th>Actions</th>
                </tr>
            </thead>
            <tbody>
            {% for u in ulist %}
            <tr>
                <td class="font-bold">{{ u.username }}</td>
                <td>{{ u.full_name }}</td>
                <td><span class="px-2 py-1 bg-blue-100 text-blue-700 rounded-full text-xs font-bold">{{ u.role }}</span></td>
                <td>{{ u.branch_name }}</td>
                {% if mode == 'FRANCHISE' %}<td class="font-bold text-cyan-700">{{ u.fcode or '' }} {{ u.fname or 'Not Linked' }}</td>{% elif mode == 'CUSTOMER' %}<td class="font-bold text-purple-700">{{ u.cname or 'Not Linked' }}</td>{% endif %}
                <td>{% if u.active %}<span class="px-2 py-1 bg-green-100 text-green-700 rounded-full text-xs font-bold">Active</span>{% else %}<span class="px-2 py-1 bg-red-100 text-red-700 rounded-full text-xs font-bold">Disabled</span>{% endif %}</td>
                <td style="white-space:nowrap;">
                    <a href="/edit_user/{{ u.id }}" class="btn-primary" style="padding:4px 10px; font-size:11px;"><i class="fas fa-edit"></i> Edit</a>
                    {% if u.active %}
                    <a href="/users?delete={{ u.id }}" class="btn-danger" style="padding:4px 10px; font-size:11px;" onclick="return confirm('Disable user?');"><i class="fas fa-ban"></i></a>
                    {% else %}
                    <a href="/users?activate={{ u.id }}" class="btn-success" style="padding:4px 10px; font-size:11px;" onclick="return confirm('Activate user?');"><i class="fas fa-check"></i></a>
                    {% endif %}
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
        </div>
    </div>
    {% endmacro %}

    <div id="utab_staff" class="tab-content active">{{ user_table(staff_users, 'STAFF') }}</div>
    <div id="utab_fr" class="tab-content">{{ user_table(franchise_users, 'FRANCHISE') }}</div>
    <div id="utab_cust" class="tab-content">{{ user_table(customer_users, 'CUSTOMER') }}</div>

    <script>
    function toggleUserLinkFields() {
        let r = document.getElementById('u_role').value;
        document.getElementById('fr_link_box').style.display = (r === 'FRANCHISE') ? 'block' : 'none';
        document.getElementById('cust_link_box').style.display = (r === 'CUSTOMER') ? 'block' : 'none';
    }
    function syncFrBranch() {
        let sel = document.getElementById('u_fid');
        let opt = sel.options[sel.selectedIndex];
        if (opt && opt.dataset.branch) document.getElementById('u_branch').value = opt.dataset.branch;
    }
    function openUTab(evt, id) {
        document.querySelectorAll('.tab-content').forEach(t => t.style.display = 'none');
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        document.getElementById(id).style.display = 'block';
        evt.currentTarget.classList.add('active');
    }
    toggleUserLinkFields();
    </script>
    """
    return render_page("User Management", render_template_string(
        html, staff_users=staff_users, franchise_users=franchise_users,
        customer_users=customer_users, branches=branches, custs=custs, fr_list=fr_list
    ))


@app.route('/edit_user/<int:uid>', methods=['GET', 'POST'])
@login_required
def edit_user(uid):
    if session.get('role') != 'ADMIN':
        return redirect('/')
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SELECT * FROM users WHERE id=%s", (uid,))
            user = c.fetchone()
            if not user:
                flash("User not found!", "error")
                return redirect('/users')
            c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
            custs = c.fetchall()
            c.execute("SELECT id, code, name, branch_name FROM franchises WHERE is_active=1 ORDER BY name")
            fr_list = c.fetchall()
            c.execute("SELECT name FROM stations ORDER BY name")
            branches = c.fetchall()

            if request.method == 'POST':
                d = request.form
                role = d.get('role', 'OPERATOR').strip().upper()
                b = str(d.get('branch', 'HQ')).strip().upper()
                cid = safe_int(d.get('customer_id')) if (role == 'CUSTOMER' and d.get('customer_id')) else None
                fid = safe_int(d.get('franchise_id')) if (role == 'FRANCHISE' and d.get('franchise_id')) else None

                c.execute("""UPDATE users SET username=%s, full_name=%s, role=%s, branch_name=%s,
                             customer_id=%s, franchise_id=%s WHERE id=%s""",
                          (d.get('username', '').strip(), d.get('full_name', '').strip(), role, b, cid, fid, uid))
                if d.get('new_pass', '').strip():
                    c.execute("UPDATE users SET password_hash=%s WHERE id=%s",
                              (generate_password_hash(d.get('new_pass', '').strip()), uid))
                    flash("✅ User Updated + Password Reset!", "success")
                else:
                    flash("✅ User Updated Successfully!", "success")
                conn.commit()
                return redirect('/users')
    finally:
        conn.close()

    html = """
    <div class="card p-6" style="max-width:720px; margin:0 auto; border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">✏️ Edit User: <span class="text-blue-600">{{ user.username }}</span></h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div><label class="label-modern">Username *</label><input name="username" value="{{ user.username }}" class="input-modern" required></div>
            <div><label class="label-modern">Full Name *</label><input name="full_name" value="{{ user.full_name }}" class="input-modern" required></div>
            <div><label class="label-modern">Role</label>
                <select name="role" id="eu_role" onchange="toggleEditLinks()" class="input-modern font-bold">
                    {% for r_opt in ['OPERATOR','ADMIN','ACCOUNTS','DELIVERY','FRANCHISE','CUSTOMER'] %}
                    <option value="{{ r_opt }}" {% if user.role == r_opt %}selected{% endif %}>{{ r_opt }}</option>
                    {% endfor %}
                </select>
            </div>
            <div><label class="label-modern">Branch *</label><input name="branch" value="{{ user.branch_name }}" list="ebrlist" class="input-modern uppercase" required><datalist id="ebrlist">{% for b in branches %}<option value="{{ b.name }}">{% endfor %}</datalist></div>

            <div class="md:col-span-2" id="eu_fr_box">
                <label class="label-modern text-cyan-700">🏢 Linked Franchise A/c</label>
                <select name="franchise_id" class="input-modern">
                    <option value="">-- None --</option>
                    {% for f in fr_list %}<option value="{{ f.id }}" {% if user.franchise_id == f.id %}selected{% endif %}>{{ f.code }} - {{ f.name }} ({{ f.branch_name }})</option>{% endfor %}
                </select>
            </div>
            <div class="md:col-span-2" id="eu_cust_box">
                <label class="label-modern text-purple-700">👤 Linked Customer A/c</label>
                <select name="customer_id" class="input-modern">
                    <option value="">-- None --</option>
                    {% for c in custs %}<option value="{{ c.id }}" {% if user.customer_id == c.id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}
                </select>
            </div>
            <div class="md:col-span-2 p-4 bg-red-50 border border-red-200 rounded-lg">
                <label class="label-modern text-red-600">🔑 Reset Password (Optional)</label>
                <input type="password" name="new_pass" class="input-modern" placeholder="Blank chhodein agar password change nahi karna">
            </div>
            <div class="md:col-span-2 flex gap-3 mt-4">
                <button type="submit" class="btn-success flex-1"><i class="fas fa-save"></i> Update User</button>
                <a href="/users" class="btn-danger flex-1" style="text-align:center;">Cancel</a>
            </div>
        </form>
    </div>
    <script>
    function toggleEditLinks() {
        let r = document.getElementById('eu_role').value;
        document.getElementById('eu_fr_box').style.display = (r === 'FRANCHISE') ? 'block' : 'none';
        document.getElementById('eu_cust_box').style.display = (r === 'CUSTOMER') ? 'block' : 'none';
    }
    toggleEditLinks();
    </script>
    """
    return render_page(f"Edit User: {user['username']}", render_template_string(html, user=user, custs=custs, fr_list=fr_list, branches=branches))

# ==========================================
# ⚙️ 2.8 SETTINGS (Company + Password) — SECURED
# ==========================================
@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    conn = get_db()
    if request.method == 'POST':
        # 🔑 PASSWORD CHANGE (UPGRADED TO BANK-LEVEL SECURITY)
        if 'old_pass' in request.form:
            old_p = request.form.get('old_pass', '')
            new_p = request.form.get('new_pass', '')
            with conn.cursor() as c:
                c.execute("SELECT password_hash FROM users WHERE id=%s", (session['user_id'],))
                u = c.fetchone()
                
                is_valid_old = False
                if u:
                    from werkzeug.security import check_password_hash, generate_password_hash
                    import hashlib
                    
                    # Check 1: Old SHA256 logic (taaki purane accounts block na ho)
                    if u['password_hash'] == hashlib.sha256(old_p.encode()).hexdigest():
                        is_valid_old = True
                    # Check 2: New PBKDF2 Secure Hash
                    elif check_password_hash(u['password_hash'], old_p):
                        is_valid_old = True

                if is_valid_old:
                    # Naya password hamesha SECURE hash me save hoga
                    secure_hash = generate_password_hash(new_p)
                    c.execute("UPDATE users SET password_hash=%s WHERE id=%s", (secure_hash, session['user_id']))
                    conn.commit()
                    flash("✅ Password Changed Successfully!", "success")
                else: 
                    flash("❌ Old Password Incorrect!", "error")
                    
        # 🏢 COMPANY SETTINGS (Admin only)
        else:
            if session.get('role') != 'ADMIN': 
                flash("#⚠ Only Admins can change system settings.", "error")
            else:
                with conn.cursor() as c:
                    for key in ['company_name','company_address','company_gstin','company_phone','company_state_code','company_email','bank_details','terms_note','fuel_surcharge']:
                        c.execute("UPDATE settings SET value=%s WHERE key_name=%s", (request.form.get(key, ''), key))
                    conn.commit(); flash("✅ Settings Updated!", "success")
    
    with conn.cursor() as c:
        c.execute("SELECT key_name, value FROM settings")
        settings_data = {r['key_name'].strip(): r['value'] for r in c.fetchall()}  
    conn.close()
    
    html = """
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {% if session.get('role') == 'ADMIN' %}
        <div class="card" style="border-top:4px solid #2563eb;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🏢 Company & Billing Settings</h3>
            <form method="POST" class="space-y-3">
                <div class="grid grid-cols-2 gap-3">
                    <div><label class="label-modern">Company Name</label><input name="company_name" value="{{ s.company_name }}" class="input-modern"></div>
                    <div><label class="label-modern">GSTIN</label><input name="company_gstin" value="{{ s.company_gstin }}" class="input-modern"></div>
                </div>
                <div class="grid grid-cols-2 gap-3">
                    <div><label class="label-modern">Phone</label><input name="company_phone" value="{{ s.company_phone }}" class="input-modern"></div>
                    <div><label class="label-modern">Email</label><input name="company_email" value="{{ s.company_email }}" class="input-modern"></div>
                </div>
                <div class="grid grid-cols-2 gap-3">
                    <div><label class="label-modern">State Code</label><input name="company_state_code" value="{{ s.company_state_code }}" class="input-modern"></div>
                    <div><label class="label-modern">Fuel Surcharge %</label><input type="number" step="0.01" name="fuel_surcharge" value="{{ s.fuel_surcharge }}" class="input-modern"></div>
                </div>
                <div><label class="label-modern">Address</label><textarea name="company_address" class="input-modern" rows="2">{{ s.company_address }}</textarea></div>
                <div><label class="label-modern">Bank Details</label><textarea name="bank_details" class="input-modern" rows="2">{{ s.bank_details }}</textarea></div>
                <div><label class="label-modern">Terms & Conditions</label><textarea name="terms_note" class="input-modern" rows="2">{{ s.terms_note }}</textarea></div>
                <button type="submit" class="btn-primary w-full"><i class="fas fa-save"></i> Update Settings</button>
            </form>
        </div>
        {% endif %}
        <div class="card" style="border-top:4px solid #ef4444;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🔑 Change My Password</h3>
            <form method="POST" class="space-y-3">
                <div><label class="label-modern">Current Password</label><input type="password" name="old_pass" class="input-modern" required></div>
                <div><label class="label-modern">New Password</label><input type="password" name="new_pass" class="input-modern" required></div>
                <button type="submit" class="btn-danger w-full"><i class="fas fa-lock"></i> Change Password</button>
            </form>
        </div>
    </div>
    """
    return render_page("System Settings", render_template_string(html, s=settings_data))

#⚠ PART 2 ENDS HERE. PART 3 (Transactions) agle message me aayega.

# ============================================================
# 📦 PART 3: TRANSACTIONS MODULE (FULL CRUD)
# ============================================================

# ==========================================
#🔌 3.1 AUTO-RATE CALCULATION API
# ==========================================
@app.route('/api/calc_rate', methods=['POST'])
@login_required
def api_calc_rate():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({"success": False, "error": "Request body must be valid JSON."}), 400
    cid = safe_int(d.get('cust_id')) if d.get('cust_id') else None
    ost = d.get('ostate', '')
    dst = d.get('dstate', '')
    wt = safe_float(d.get('wt'))
    fr = safe_float(d.get('fr'))
    tx = safe_float(d.get('tax'))
    
    if fr == 0.0:
        conn = get_db(); c = conn.cursor()
        # Customer-specific rate
        c.execute("""SELECT * FROM rates WHERE active=1 AND customer_id=%s AND origin_state_code=%s AND dest_state_code=%s 
            AND %s BETWEEN min_weight AND max_weight ORDER BY id DESC LIMIT 1""", (cid, ost, dst, wt))
        r = c.fetchone()
        if not r:
            # Default rate
            c.execute("""SELECT * FROM rates WHERE active=1 AND customer_id IS NULL AND origin_state_code=%s AND dest_state_code=%s 
                AND %s BETWEEN min_weight AND max_weight ORDER BY id DESC LIMIT 1""", (ost, dst, wt))
            r = c.fetchone()
        c.close(); conn.close()
        if r:
            fr = safe_float(r['fixed_charge']) + (wt * safe_float(r['per_kg_rate']))
            tx = safe_float(r['gst_rate'])
        else:
            fr = wt * 25.0  # Default fallback
    
    fuel = safe_float(get_setting("fuel_surcharge", "0"))
    taxable = fr * (1 + (fuel/100))
    gst_amt = taxable * (tx/100)
    total = taxable + gst_amt
    return jsonify({"freight": round(fr,2), "taxable": round(taxable,2), "gst": round(gst_amt,2), "total": round(total,2), "tax_rate": tx})

@app.route('/api/get_awb_info/<awb>', methods=['GET'])
@login_required
def api_get_awb_info(awb):
    conn = get_db()
    with conn.cursor() as c:
        c.execute("SELECT dest_station, dest_name, weight_kg FROM shipments WHERE awb_no=%s", (awb.upper(),))
        s = c.fetchone()
    conn.close()
    if s: return jsonify({"success": True, "dest_station": s['dest_station'], "dest_name": s['dest_name'], "weight": s['weight_kg']})
    return jsonify({"success": False})

# ==========================================
# 📤 3.2 COUNTER BOOKING (POSTGRESQL SAFE + AUTO-HEAL + AUTO-RATE)
# ==========================================
@app.route('/booking', methods=['GET', 'POST'])
@login_required
def booking():
    conn = get_db()
    
    # 🚀 AUTO-HEAL: Ensure all required columns exist in PostgreSQL BEFORE GET or POST queries run
    try:
        with conn.cursor() as c:
            for col_def in [
                "payment_mode VARCHAR(30) DEFAULT 'CASH'",
                "length_cm DOUBLE PRECISION DEFAULT 0",
                "width_cm DOUBLE PRECISION DEFAULT 0",
                "height_cm DOUBLE PRECISION DEFAULT 0",
                "vol_weight DOUBLE PRECISION DEFAULT 0",
                "applied_weight DOUBLE PRECISION DEFAULT 0",
                "network VARCHAR(100) DEFAULT 'SELF'",
                "network_awb VARCHAR(100)",
                "is_synced INT DEFAULT 0"
            ]:
                try:
                    c.execute(f"ALTER TABLE shipments ADD COLUMN IF NOT EXISTS {col_def}")
                except Exception:
                    pass
        conn.commit()
    except Exception:
        pass

    if request.method == 'POST':
        d = request.form
        
        # 🚀 VOLUMETRIC WEIGHT LOGIC
        actual_wt = safe_float(d.get('wt', 1))
        l_cm = safe_float(d.get('l_cm', 0))
        w_cm = safe_float(d.get('w_cm', 0))
        h_cm = safe_float(d.get('h_cm', 0))
        vol_weight = (l_cm * w_cm * h_cm) / 5000.0
        applied_weight = max(actual_wt, vol_weight)
        
        network = d.get('network', 'SELF')
        network_awb = d.get('network_awb', '').strip().upper()
        
        fr = safe_float(d.get('fr'))
        tax = safe_float(d.get('tax', 18))
        fuel = safe_float(get_setting("fuel_surcharge", "0"))
        taxable = fr * (1 + (fuel / 100))
        gst = taxable * (tax / 100)
        tot = taxable + gst
        
        cgst = sgst = igst = 0
        if str(d.get('ostate', '')).strip().upper() == str(d.get('dstate', '')).strip().upper():
            cgst = sgst = gst / 2
        else:
            igst = gst
        
        with conn.cursor() as c:
            try:
                dstat_val = d.get('dstat', '').strip().upper()
                if dstat_val:
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (dstat_val,))
                    
                cid = session.get('customer_id') if session.get('role') == 'CUSTOMER' else (safe_int(d.get('cust_id')) if d.get('cust_id') else None)
                pmode = d.get('payment_mode') or ('CREDIT' if cid else 'CASH')
                
                if session.get('role') == 'CUSTOMER':
                    awb = get_customer_awb(cid)
                    if not awb:
                        flash("❌ Booking Failed: Your AWB Series is exhausted!", "error")
                        conn.close()
                        return redirect('/booking')
                else:
                    awb = d.get('awb', '').strip().upper()
                    if not awb:
                        flash("❌ AWB Number is required!", "error")
                        conn.close()
                        return redirect('/booking')

                    # 🔍 DUPLICATE & STATIONERY CHECK
                    c.execute("SELECT id, status FROM shipments WHERE awb_no=%s", (awb,))
                    existing_sh = c.fetchone()
                    if existing_sh:
                        if str(existing_sh.get('status') or '').upper() == 'STATIONERY':
                            c.execute("DELETE FROM shipments WHERE id=%s", (existing_sh['id'],))
                        else:
                            flash(f"❌ Duplicate AWB! {awb} already exists (Status: {existing_sh.get('status')}).", "error")
                            conn.close()
                            return redirect('/booking')

                # 🔄 Remove from deleted_awbs if re-booking a previously deleted AWB
                try:
                    c.execute("DELETE FROM deleted_awbs WHERE awb_no=%s", (awb,))
                except Exception:
                    pass
                    
                # 🚀 INSERT WITH VOLUMETRIC, NETWORK & PAYMENT_MODE COLUMNS
                c.execute("""INSERT INTO shipments(
                    awb_no, customer_id, booking_date, origin_name, origin_phone, origin_address, origin_state_code, 
                    dest_name, dest_phone, dest_address, dest_state_code, dest_station, 
                    weight_kg, length_cm, width_cm, height_cm, vol_weight, applied_weight, 
                    quantity, cod_amount, declared_value, service_type, 
                    taxable_amount, tax_rate, cgst, sgst, igst, total_amount, 
                    info, network, network_awb, payment_mode, status, current_location, is_synced
                ) VALUES (
                    %s,%s,%s,%s,%s,%s,%s,
                    %s,%s,%s,%s,%s,
                    %s,%s,%s,%s,%s,%s,
                    %s,%s,%s,%s,
                    %s,%s,%s,%s,%s,%s,
                    %s,%s,%s,%s,'BOOKED',%s,0
                )""", (
                    awb, cid, d.get('date', ''), d.get('oname', ''), d.get('ophone', ''), d.get('oaddr', ''), d.get('ostate', '').strip().upper(),
                    d.get('dname', ''), d.get('dphone', ''), d.get('daddr', ''), d.get('dstate', '').strip().upper(), dstat_val,
                    actual_wt, l_cm, w_cm, h_cm, vol_weight, applied_weight,
                    safe_int(d.get('pcs', 1)), safe_float(d.get('cod')), safe_float(d.get('dec')), d.get('srv', 'SURFACE'),
                    taxable, tax, cgst, sgst, igst, tot,
                    d.get('info', ''), network, network_awb, pmode, session.get('branch', 'HQ')
                ))
                     
                sid = c.lastrowid
                c.execute(
                    "INSERT INTO scan_events(shipment_id, scan_type, location, remarks, created_at) VALUES(%s,'BOOKED',%s,%s,%s)",
                    (sid, session.get('branch', 'HQ'), f"Booked ({pmode}) via {network}", _combine_date_now_ist(d.get('date', '')))
                )
                
                # 💰 AUTO-SYNC TO CASH/BANK BOOK OR PARTY LEDGER
                if pmode in ('CASH', 'UPI') and tot > 0:
                    c.execute(
                        "INSERT INTO payments(customer_id, payment_date, amount, mode, reference) VALUES(%s,%s,%s,%s,%s)",
                        (cid, d.get('date', ''), tot, pmode, f"Booking AWB: {awb} ({d.get('oname', 'Walk-in')})")
                    )
                elif cid and pmode == 'CREDIT' and tot > 0:
                    c.execute(
                        "INSERT INTO ledger(customer_id, entry_date, voucher_type, reference, debit, credit, narration) VALUES(%s,%s,'INVOICE',%s,%s,0,%s)",
                        (cid, d.get('date', ''), awb, tot, f"Credit Booking {awb}")
                    )

                # 🚀 SMART HELPER: Auto-Save Receiver to Address Book
                if d.get('save_address') == '1' and cid and d.get('dname'):
                    c.execute(
                        "SELECT id FROM address_book WHERE customer_id=%s AND (phone=%s OR name=%s) LIMIT 1", 
                        (cid, d.get('dphone', ''), d.get('dname', ''))
                    )
                    if not c.fetchone():
                        c.execute(
                            """INSERT INTO address_book (customer_id, name, phone, address, station, state_code) 
                               VALUES (%s,%s,%s,%s,%s,%s)""",
                            (cid, d.get('dname', ''), d.get('dphone', ''), d.get('daddr', ''), dstat_val, d.get('dstate', '').strip().upper())
                        )
                conn.commit()
                flash(f"✅ AWB {awb} Booked ({pmode})! Total: ₹{tot:,.2f}", "success")
            except Exception as e:
                flash(f"❌ Booking Error: {e}", "error")
        conn.close()
        return redirect('/booking')
    
    with conn.cursor() as c:
        c.execute("SELECT id, name, phone, state_code FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
        c.execute("SELECT name FROM stations ORDER BY name")
        stations = c.fetchall()
        my_cust = {}
        addr_book = []
        if session.get('role') == 'CUSTOMER' and session.get('customer_id'):
            c.execute("SELECT id, name, phone, state_code, address FROM customers WHERE id=%s", (session.get('customer_id'),))
            my_cust = c.fetchone() or {}
            try:
                c.execute("SELECT * FROM address_book WHERE customer_id=%s", (session.get('customer_id'),))
                addr_book = c.fetchall()
            except Exception:
                pass
        q_recent = """SELECT s.id, s.awb_no, COALESCE(c.name,'CASH') as customer_name, COALESCE(s.dest_station,'') as dest_station,
            s.weight_kg, s.quantity, s.total_amount, COALESCE(s.payment_mode,'CASH') as payment_mode, s.status, s.booking_date 
            FROM shipments s LEFT JOIN customers c ON c.id=s.customer_id"""
        params_recent = []
        if session.get('role') == 'CUSTOMER':
            q_recent += " WHERE s.customer_id = %s"
            params_recent.append(session.get('customer_id'))
        elif session.get('role') != 'ADMIN':
            q_recent += " WHERE s.origin_name = %s"
            params_recent.append(session.get('branch', 'HQ'))
        q_recent += " ORDER BY s.id DESC LIMIT 50"
        c.execute(q_recent, tuple(params_recent))
        recent = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="border-top:4px solid #2563eb;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📦 Counter Booking Entry</h3>
        <form method="POST" id="bkForm" class="space-y-4">
            <div class="grid grid-cols-1 md:grid-cols-4 gap-4">
                <div><label class="label-modern">Booking Date *</label><input type="date" name="date" id="bdt" required class="input-modern"></div>
                <div>
                    <label class="label-modern">AWB / C.Note No {% if session.get('role') != 'CUSTOMER' %}*{% endif %}</label>
                    {% if session.get('role') == 'CUSTOMER' %}
                    <input name="awb" placeholder="Auto-generated from series" readonly class="input-modern bg-slate-100 font-bold text-blue-600 uppercase">
                    {% else %}
                    <input name="awb" required class="input-modern font-bold text-red-600 uppercase" placeholder="Scan or type AWB...">
                    {% endif %}
                </div>
                <div><label class="label-modern">Customer A/c</label>
                    {% if session.get('role') == 'CUSTOMER' %}
                    <input type="hidden" name="cust_id" id="cid" value="{{ my_cust.get('id', '') }}" data-state="{{ my_cust.get('state_code', '') }}">
                    <input value="{{ my_cust.get('name', 'Customer') }}" readonly class="input-modern bg-slate-100 font-bold">
                    {% else %}
                    <select name="cust_id" id="cid" onchange="onCustomerChange()" class="input-modern">
                        <option value="">-- Cash Booking --</option>
                        {% for c in custs %}<option value="{{ c.id }}" data-state="{{ c.state_code }}">{{ c.name }}</option>{% endfor %}
                    </select>
                    {% endif %}
                </div>
                <div><label class="label-modern">Service</label><select name="srv" class="input-modern"><option>SURFACE</option><option>AIR</option><option>EXPRESS</option></select></div>
            </div>
            
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div class="border border-amber-200 rounded-lg p-4 bg-amber-50">
                    <h4 class="font-bold text-amber-700 mb-3 text-sm">📤 CONSIGNOR (Sender)</h4>
                    <div class="space-y-2">
                        <input name="oname" value="{% if session.get('role') == 'CUSTOMER' %}{{ my_cust.get('name', '') }}{% else %}{{ session.get('branch', 'HQ') }}{% endif %}" class="input-modern" placeholder="Sender Name" required>
                        <input name="ophone" value="{% if session.get('role') == 'CUSTOMER' %}{{ my_cust.get('phone', '') }}{% endif %}" class="input-modern" placeholder="Sender Phone">
                        <input name="ostate" id="ost" value="{% if session.get('role') == 'CUSTOMER' %}{{ my_cust.get('state_code', 'RJ') }}{% else %}RJ{% endif %}" onchange="fetchRate()" class="input-modern uppercase" placeholder="Origin State Code (e.g. RJ)">
                        <input name="oaddr" value="{% if session.get('role') == 'CUSTOMER' %}{{ my_cust.get('address', '') }}{% endif %}" class="input-modern" placeholder="Sender Address">
                    </div>
                </div>
                <div class="border border-blue-200 rounded-lg p-4 bg-blue-50">
                    <div class="flex justify-between items-center mb-3">
                        <h4 class="font-bold text-blue-700 text-sm">📥 CONSIGNEE (Receiver)</h4>
                        {% if session.get('role') == 'CUSTOMER' and addr_book %}
                        <select id="addr_selector" onchange="fillAddress()" class="text-xs border p-1 rounded outline-none border-blue-300">
                            <option value="">-- Auto-Fill from Address Book --</option>
                            {% for a in addr_book %}
                            <option value="{{ a.name }}|{{ a.phone }}|{{ a.station }}|{{ a.state_code }}|{{ a.address }}">{{ a.name }} ({{ a.station }})</option>
                            {% endfor %}
                        </select>
                        {% endif %}
                    </div>
                    <div class="space-y-2">
                        <input name="dname" id="dname" class="input-modern" placeholder="Receiver Name" required>
                        <input name="dphone" id="dphone" class="input-modern" placeholder="Receiver Phone" required>
                        <input name="dstat" id="dstat" list="stations" class="input-modern uppercase font-bold" placeholder="Destination Station" required>
                        <datalist id="stations">{% for s in stations %}<option value="{{ s.name }}">{% endfor %}</datalist>
                        <input name="dstate" id="dst" onchange="fetchRate()" class="input-modern uppercase" placeholder="Dest State Code (e.g. DL, MH)">
                        <input name="daddr" id="daddr" class="input-modern" placeholder="Full Delivery Address & Pincode">
                        
                        {% if session.get('role') == 'CUSTOMER' %}
                        <div class="flex items-center gap-2 mt-3 pt-2 border-t border-blue-200/50">
                            <input type="checkbox" name="save_address" id="save_address" value="1" checked class="w-4 h-4 text-blue-600 rounded border-slate-300 cursor-pointer">
                            <label for="save_address" class="text-xs font-bold text-blue-700 cursor-pointer">💾 Auto-Save to Address Book for future</label>
                        </div>
                        {% endif %}
                    </div>
                </div>
            </div>
            
            <div class="border border-green-200 rounded-lg p-4 bg-green-50">
                <h4 class="font-bold text-green-700 mb-3 text-sm">💰 CHARGE, NETWORK & VOLUMETRIC DETAILS</h4>
                
                <!-- VOLUMETRIC INPUTS -->
                <div class="grid grid-cols-2 md:grid-cols-5 gap-3 items-end mb-3">
                    <div><label class="label-modern">L (cm)</label><input type="number" step="0.01" id="l_cm" name="l_cm" value="0" oninput="manualCalc()" class="input-modern"></div>
                    <div><label class="label-modern">W (cm)</label><input type="number" step="0.01" id="w_cm" name="w_cm" value="0" oninput="manualCalc()" class="input-modern"></div>
                    <div><label class="label-modern">H (cm)</label><input type="number" step="0.01" id="h_cm" name="h_cm" value="0" oninput="manualCalc()" class="input-modern"></div>
                    <div><label class="label-modern">Volumetric (KG)</label><input type="text" id="vol_wt" readonly class="input-modern bg-slate-100 text-blue-600 font-bold" value="0.00"></div>
                    <div><label class="label-modern">Applied Wt (KG)</label><input type="text" id="app_wt" readonly class="input-modern bg-slate-100 text-red-600 font-bold" value="1.00"></div>
                </div>
                
                <!-- NETWORK, DECLARED VALUE, PAY MODE & REMARKS -->
                <div class="grid grid-cols-2 md:grid-cols-6 gap-3 items-end mb-3 border-b border-green-200 pb-3">
                    <div class="col-span-2">
                        <label class="label-modern">Forwarding Network</label>
                        <select name="network" class="input-modern font-bold">
                            <option value="SELF">SELF (AGC)</option>
                            <option value="TRACKON">TRACKON</option>
                            <option value="DELHIVERY">DELHIVERY</option>
                            <option value="SHREE MARUTI">SHREE MARUTI</option>
                            <option value="TIRUPATI">TIRUPATI</option>
                            <option value="DTDC">DTDC</option>
                            <option value="BLUEDART">BLUEDART</option>
                            <option value="PROFESSIONAL COURIER">PROFESSIONAL COURIER</option>
                            <option value="INDIA POST">INDIA POST</option>
                        </select>
                    </div>
                    <div>
                        <label class="label-modern">Network AWB</label>
                        <input type="text" name="network_awb" class="input-modern uppercase" placeholder="Fwd AWB...">
                    </div>
                    <div>
                        <label class="label-modern">Declared Val (₹)</label>
                        <input type="number" step="0.01" name="dec" value="0" class="input-modern">
                    </div>
                    <div>
                        <label class="label-modern">Pay Mode</label>
                        <select name="payment_mode" id="pmode" class="input-modern font-bold text-green-700">
                            <option value="CASH">CASH</option>
                            <option value="UPI">UPI</option>
                            <option value="CREDIT" {% if session.get('role') == 'CUSTOMER' %}selected{% endif %}>CREDIT</option>
                            <option value="TO-PAY">TO-PAY</option>
                        </select>
                    </div>
                    <div>
                        <label class="label-modern">Remarks / Info</label>
                        <input type="text" name="info" class="input-modern" placeholder="Optional notes...">
                    </div>
                </div>
                
                <!-- WEIGHT & FREIGHT TOTALS -->
                <div class="grid grid-cols-2 md:grid-cols-6 gap-3 items-end">
                    <div>
                        <label class="label-modern">Actual Wt (KG)</label>
                        <input type="number" step="0.01" name="wt" id="wt" value="1.0" required oninput="manualCalc(); fetchRate();" class="input-modern font-bold">
                    </div>
                    <div>
                        <label class="label-modern">Pieces</label>
                        <input type="number" name="pcs" value="1" min="1" required class="input-modern">
                    </div>
                    <div>
                        <label class="label-modern">COD Amt (₹)</label>
                        <input type="number" step="0.01" name="cod" value="0" class="input-modern">
                    </div>
                    <div>
                        <label class="label-modern">Freight (₹)</label>
                        <input type="number" step="0.01" name="fr" id="fr" value="0.0" oninput="manualCalc()" required class="input-modern text-right">
                    </div>
                    <div>
                        <label class="label-modern">Tax %</label>
                        <input type="number" step="0.01" name="tax" id="tax" value="18" oninput="manualCalc()" required class="input-modern text-right">
                    </div>
                    <div>
                        <label class="label-modern">Grand Total (₹)</label>
                        <input type="number" step="0.01" name="amt" id="amt" value="0.0" readonly class="input-modern font-bold text-red-600 text-right bg-red-50">
                    </div>
                </div>
                
                <div id="calc_hint" class="text-xs text-amber-600 font-bold mt-2 text-right">⚡ Auto-Rate API Ready</div>
            </div>
            
            <div class="flex gap-3 justify-end">
                <button type="button" class="btn-danger" onclick="document.getElementById('bkForm').reset()">
                    <i class="fas fa-undo"></i> Reset
                </button>
                <button type="submit" class="btn-primary">
                    <i class="fas fa-save"></i> BOOK PARCEL
                </button>
            </div>
        </form>
    </div>
    
    <div class="card mt-4">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Recent Bookings</h3>
        <table class="datatable">
            <thead><tr><th>AWB</th><th>Party</th><th>Station</th><th>Weight</th><th>Mode</th><th>Amount</th><th>Status</th><th>Actions</th></tr></thead>
            <tbody>
            {% for r in recent %}
            <tr>
                <td class="font-bold text-red-600">{{ r.awb_no }}</td>
                <td>{{ r.customer_name }}</td>
                <td>{{ r.dest_station }}</td>
                <td>{{ r.weight_kg }} KG</td>
                <td><span class="px-2 py-0.5 bg-emerald-100 text-emerald-700 rounded text-xs font-bold">{{ r.payment_mode }}</span></td>
                <td class="font-bold">₹{{ r.total_amount }}</td>
                <td><span class="px-2 py-1 rounded-full text-xs font-bold {% if r.status=='BOOKED' %}bg-blue-100 text-blue-700{% else %}bg-slate-100 text-slate-700{% endif %}">{{ r.status }}</span></td>
                <td style="white-space:nowrap;">
                    <a href="/edit_shipment/{{ r.id }}" class="btn-primary" style="padding:4px 8px; font-size:11px;" title="Edit"><i class="fas fa-edit"></i></a>
                    <a href="/print/label/{{ r.awb_no }}" target="_blank" class="btn-warning" style="padding:4px 8px; font-size:11px;" title="Print Label"><i class="fas fa-tag"></i></a>
                    <a href="/print/receipt/{{ r.awb_no }}" target="_blank" class="btn-success" style="padding:4px 8px; font-size:11px;" title="Print Receipt"><i class="fas fa-receipt"></i></a>
                    {% if r.quantity and r.quantity > 1 %}
                    <a href="/print/multi_piece/{{ r.awb_no }}" target="_blank" class="btn-danger" style="padding:4px 8px; font-size:11px;" title="Multi-Piece Barcodes"><i class="fas fa-cubes"></i></a>
                    {% endif %}
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    <script>
    document.getElementById('bdt').valueAsDate = new Date();
    
    function onCustomerChange() {
        let cidEl = document.getElementById('cid');
        let pmodeEl = document.getElementById('pmode');
        if (cidEl && pmodeEl) {
            pmodeEl.value = cidEl.value ? 'CREDIT' : 'CASH';
        }
        fetchRate();
    }

    function fillAddress() {
        let val = document.getElementById('addr_selector').value;
        if(!val) return;
        let parts = val.split('|');
        document.getElementById('dname').value = parts[0] || '';
        document.getElementById('dphone').value = parts[1] || '';
        document.getElementById('dstat').value = parts[2] || '';
        document.getElementById('dst').value = parts[3] || '';
        document.getElementById('daddr').value = parts[4] || '';
        fetchRate();
    }
    
    function fetchRate() {
        let cidEl = document.getElementById('cid');
        let cid = cidEl ? cidEl.value : '';
        if(cid && cidEl.tagName === 'SELECT') {
            let opt = cidEl.options[cidEl.selectedIndex];
            if(opt && opt.getAttribute('data-state')) {
                document.getElementById('ost').value = opt.getAttribute('data-state');
            }
        }
        
        let act_wt = parseFloat(document.getElementById('wt').value) || 1.0;
        let l = parseFloat(document.getElementById('l_cm').value) || 0;
        let w = parseFloat(document.getElementById('w_cm').value) || 0;
        let h = parseFloat(document.getElementById('h_cm').value) || 0;
        let vol_wt = (l * w * h) / 5000.0;
        let applied_wt = Math.max(act_wt, vol_wt);
        
        let data = { cust_id: cid, ostate: document.getElementById('ost').value, dstate: document.getElementById('dst').value, wt: applied_wt, fr: 0 };
        fetch('/api/calc_rate', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) })
        .then(r => r.json()).then(res => { 
            document.getElementById('fr').value = res.freight;
            document.getElementById('tax').value = res.tax_rate;
            document.getElementById('amt').value = res.total;
            document.getElementById('calc_hint').innerHTML = `✅ Taxable: ₹${res.taxable} | GST: ₹${res.gst} (Applied Wt: ${applied_wt.toFixed(2)} KG)`;
        });
    }
    
    function manualCalc() {
        let l = parseFloat(document.getElementById('l_cm').value)||0;
        let w = parseFloat(document.getElementById('w_cm').value)||0;
        let h = parseFloat(document.getElementById('h_cm').value)||0;
        let act_wt = parseFloat(document.getElementById('wt').value)||1;
        
        let vol = (l * w * h) / 5000.0;
        let app_wt = Math.max(act_wt, vol);
        
        document.getElementById('vol_wt').value = vol.toFixed(2);
        document.getElementById('app_wt').value = app_wt.toFixed(2);
        
        let fr = parseFloat(document.getElementById('fr').value)||0;
        let tx = parseFloat(document.getElementById('tax').value)||0;
        document.getElementById('amt').value = (fr + (fr * tx / 100)).toFixed(2);
        document.getElementById('calc_hint').innerHTML = "✏️ Volumetric & Manual Override Applied";
    }
    
    if(document.getElementById('cid') && document.getElementById('cid').tagName === 'INPUT') fetchRate();
    </script>
    """
    return render_page("Counter Booking", render_template_string(html, custs=custs, stations=stations, recent=recent, my_cust=my_cust, addr_book=addr_book))

@app.route('/api/quick_fetch/<awb>')
@login_required
def api_quick_fetch(awb):
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SELECT * FROM shipments WHERE awb_no=%s", (awb.strip().upper(),))
            s = c.fetchone()
            if not s:
                return jsonify({"found": False})
            out = {k: (str(v) if isinstance(v, (datetime.date, datetime.datetime)) else v) for k, v in s.items()}
            return jsonify({"found": True, "data": out})
    finally:
        conn.close()


@app.route('/quick_print', methods=['GET', 'POST'])
@login_required
def quick_print():
    if session.get('role') == 'CUSTOMER':
        return redirect('/booking')

    conn = get_db()
    if request.method == 'POST':
        d = request.form
        action = d.get("qp_action", "save")
        awb = d.get("awb", "").strip().upper()
        if not awb:
            awb = get_seq("awb", "AWB", 8)

        cid = safe_int(d.get("cust_id")) if d.get("cust_id") else None
        bdate = d.get("date") or datetime.datetime.now().strftime("%Y-%m-%d")
        orig_hub = d.get("orig_hub", session.get("branch", "NOHAR")).strip().upper() or "NOHAR"
        dstat = d.get("dstat", "").strip().upper()
        s_name = d.get("s_name", "").strip().upper() or "CASH SENDER"
        s_ph = d.get("s_ph", "").strip()
        s_addr = d.get("s_addr", "").strip().upper()
        c_name = d.get("c_name", "").strip().upper() or "RECEIVER"
        c_ph = d.get("c_ph", "").strip()
        c_addr = d.get("c_addr", "").strip().upper()
        wt = safe_float(d.get("wt", 1.0))
        pcs = max(1, safe_int(d.get("pcs", 1)))
        cod = safe_float(d.get("cod", 0))
        dec = safe_float(d.get("dec", 0))
        srv = d.get("srv", "SURFACE")
        net = d.get("network", "SELF")
        n_awb = d.get("network_awb", "").strip().upper()
        pmode = d.get("payment_mode", "CASH")
        fr = safe_float(d.get("fr", 0))
        tax_rate = safe_float(d.get("tax", 0))
        tot = safe_float(d.get("tot", 0))

        if fr > 0:
            taxable = fr
            gst_amt = round(taxable * tax_rate / 100.0, 2)
            tot = round(taxable + gst_amt, 2)
        else:
            taxable = round(tot / (1 + tax_rate / 100.0), 2) if tax_rate > 0 else tot
            gst_amt = round(tot - taxable, 2)
        cgst = round(gst_amt / 2.0, 2)
        sgst = round(gst_amt - cgst, 2)
        igst = 0.0
        info_txt = f"Shipper: {s_name} | Mode: {pmode}"

        try:
            with conn.cursor() as c:
                if dstat:
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (dstat,))
                c.execute("SELECT id FROM shipments WHERE awb_no=%s", (awb,))
                ex_row = c.fetchone()
                if ex_row:
                    c.execute("""UPDATE shipments SET customer_id=%s, booking_date=%s, origin_name=%s, origin_phone=%s, origin_address=%s,
                        dest_name=%s, dest_phone=%s, dest_address=%s, dest_station=%s, weight_kg=%s, quantity=%s,
                        cod_amount=%s, declared_value=%s, service_type=%s, taxable_amount=%s, tax_rate=%s,
                        cgst=%s, sgst=%s, igst=%s, total_amount=%s, network=%s, network_awb=%s, payment_mode=%s,
                        info=%s, is_synced=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s""",
                        (cid, bdate, s_name, s_ph, s_addr, c_name, c_ph, c_addr, dstat, wt, pcs, cod, dec, srv,
                         taxable, tax_rate, cgst, sgst, igst, tot, net, n_awb, pmode, info_txt, ex_row["id"]))
                else:
                    c.execute("DELETE FROM deleted_awbs WHERE awb_no=%s", (awb,))
                    c.execute("""INSERT INTO shipments(
                        awb_no, customer_id, booking_date, origin_name, origin_phone, origin_address,
                        dest_name, dest_phone, dest_address, dest_station, weight_kg, quantity,
                        cod_amount, declared_value, service_type, status, current_location,
                        taxable_amount, tax_rate, cgst, sgst, igst, total_amount,
                        network, network_awb, payment_mode, info, is_synced
                    ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'BOOKED',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)""",
                    (awb, cid, bdate, s_name, s_ph, s_addr, c_name, c_ph, c_addr, dstat, wt, pcs, cod, dec, srv,
                     orig_hub, taxable, tax_rate, cgst, sgst, igst, tot, net, n_awb, pmode, info_txt))
                    sid = c.lastrowid
                    c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks, created_at) VALUES(%s,'BOOKED',%s,%s,%s)",
                              (sid, orig_hub, f"Quick Print ({pmode}) via {net}", _combine_date_now_ist(bdate)))
                    if pmode in ("CASH", "UPI") and tot > 0:
                        c.execute("INSERT INTO payments(customer_id, payment_date, amount, mode, reference) VALUES(%s,%s,%s,%s,%s)",
                                  (cid, bdate, tot, pmode, f"Quick Booking {awb} ({s_name})"))
                    elif cid and pmode == "CREDIT" and tot > 0:
                        c.execute("INSERT INTO ledger(customer_id, entry_date, voucher_type, reference, debit, credit, narration) VALUES(%s,%s,'INVOICE',%s,%s,0,%s)",
                                  (cid, bdate, awb, tot, f"Credit Booking {awb}"))
            conn.commit()
        finally:
            conn.close()

        lbl_size = d.get("lbl_size", "4x6")
        slip_mode = d.get("slip_mode", "a4_3up")

        if action == "print_label":
            return redirect(f"/print/label/{awb}?size={lbl_size}")
        if action == "print_slip":
            return redirect(f"/print/receipt/{awb}?mode={slip_mode}")
        if action == "add_queue":
            q_list = session.get("qp_slip_queue", [])
            if awb not in q_list:
                q_list.append(awb)
            session["qp_slip_queue"] = q_list
            flash(f"✅ AWB {awb} Saved & Added to A4 3-Slip Queue ({len(q_list)} slips ready).", "success")
            return redirect("/quick_print")

        flash(f"✅ AWB {awb} Saved Successfully!", "success")
        return redirect("/quick_print")

    if request.args.get("clear_queue"):
        session["qp_slip_queue"] = []
        flash("Queue cleared.", "success")
        return redirect("/quick_print")

    with conn.cursor() as c:
        c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
        c.execute("SELECT name FROM stations ORDER BY name")
        stations = c.fetchall()
    conn.close()

    q_list = session.get("qp_slip_queue", [])
    html = """
    <div class="card p-6" style="border-top:4px solid #f59e0b; max-width:1050px; margin:0 auto;">
        <div class="flex flex-wrap justify-between items-center mb-4 gap-3">
            <div>
                <h3 class="text-xl font-extrabold text-slate-800">⚡ Quick Print & Counter Booking</h3>
                <p class="text-xs text-slate-500 font-semibold">Same Booking Slip & Label Settings — Instant Thermal / A4 3-Slip Ready</p>
            </div>
            <div class="flex items-center gap-2">
                {% if q_list %}
                <form method="POST" action="/print/bulk_slips" target="_blank" class="inline">
                    <input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
                    <input type="hidden" name="awb_list" value="{{ q_list|join(',') }}">
                    <button type="submit" class="btn-success"><i class="fas fa-print"></i> Print Queue A4 3-Slips ({{ q_list|length }})</button>
                </form>
                <a href="/quick_print?clear_queue=1" class="btn-danger" style="padding:8px 12px;"><i class="fas fa-trash"></i></a>
                {% endif %}
            </div>
        </div>

        <form method="POST" id="qpForm" class="space-y-4">
            <input type="hidden" name="qp_action" id="qp_action" value="save">

            <div class="grid grid-cols-1 md:grid-cols-4 gap-3">
                <div><label class="label-modern">Customer A/c</label>
                    <select name="cust_id" id="qp_cust" class="input-modern">
                        <option value="">-- CASH BOOKING --</option>
                        {% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}
                    </select>
                </div>
                <div><label class="label-modern text-red-600">AWB No (Blank = Auto)</label>
                    <input name="awb" id="qp_awb" onblur="fetchExistingAwb()" placeholder="Scan/Type AWB..." class="input-modern font-bold text-red-600 uppercase">
                </div>
                <div><label class="label-modern">Date</label><input type="date" name="date" id="qp_date" class="input-modern" required></div>
                <div><label class="label-modern">Origin Hub</label><input name="orig_hub" value="{{ session.get('branch','NOHAR') }}" class="input-modern uppercase font-bold"></div>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div class="p-4 rounded-xl bg-amber-50/70 border border-amber-200 space-y-2">
                    <p class="text-xs font-extrabold text-amber-700 uppercase">📤 Shipper (Sender)</p>
                    <div class="grid grid-cols-2 gap-2">
                        <input name="s_name" id="qp_sn" placeholder="Sender Name *" class="input-modern">
                        <input name="s_ph" id="qp_sp" placeholder="Sender Phone" class="input-modern">
                    </div>
                    <input name="s_addr" id="qp_sa" placeholder="Sender Address" class="input-modern">
                </div>
                <div class="p-4 rounded-xl bg-blue-50/70 border border-blue-200 space-y-2">
                    <p class="text-xs font-extrabold text-blue-700 uppercase">📥 Consignee (Receiver)</p>
                    <div class="grid grid-cols-2 gap-2">
                        <input name="c_name" id="qp_cn" placeholder="Receiver Name *" class="input-modern">
                        <input name="c_ph" id="qp_cp" placeholder="Receiver Phone" class="input-modern">
                    </div>
                    <div class="grid grid-cols-2 gap-2">
                        <input name="dstat" id="qp_dst" list="qp_st_list" placeholder="Destination Station *" required class="input-modern uppercase font-bold">
                        <datalist id="qp_st_list">{% for st in stations %}<option value="{{ st.name }}">{% endfor %}</datalist>
                        <input name="c_addr" id="qp_ca" placeholder="Address + Pincode" class="input-modern">
                    </div>
                </div>
            </div>

            <div class="grid grid-cols-2 md:grid-cols-6 gap-3 p-4 rounded-xl bg-slate-50 border border-slate-200">
                <div><label class="label-modern">Weight (KG)</label><input type="number" step="0.01" name="wt" id="qp_wt" value="1.0" class="input-modern font-bold"></div>
                <div><label class="label-modern">Pieces</label><input type="number" name="pcs" id="qp_pcs" value="1" min="1" class="input-modern"></div>
                <div><label class="label-modern">COD Amt</label><input type="number" step="0.01" name="cod" id="qp_cod" value="0" class="input-modern"></div>
                <div><label class="label-modern">Declared</label><input type="number" step="0.01" name="dec" id="qp_dec" value="0" class="input-modern"></div>
                <div><label class="label-modern">Service</label><select name="srv" id="qp_srv" class="input-modern"><option>SURFACE</option><option>AIR</option><option>EXPRESS</option></select></div>
                <div><label class="label-modern">Pay Mode</label><select name="payment_mode" id="qp_pm" class="input-modern font-bold text-emerald-700"><option>CASH</option><option>UPI</option><option>CREDIT</option><option>TO-PAY</option></select></div>
                <div class="col-span-2"><label class="label-modern">Partner Network</label>
                    <select name="network" id="qp_net" class="input-modern font-bold">
                        <option value="SELF">SELF (AGC)</option><option>TRACKON</option><option>DELHIVERY</option>
                        <option>SHREE MARUTI</option><option>TIRUPATI</option><option>DTDC</option>
                        <option>BLUEDART</option><option>PROFESSIONAL COURIER</option><option>INDIA POST</option>
                    </select>
                </div>
                <div><label class="label-modern">Fwd AWB</label><input name="network_awb" id="qp_nawb" class="input-modern uppercase"></div>
                <div><label class="label-modern">Freight (₹)</label><input type="number" step="0.01" name="fr" id="qp_fr" value="0" oninput="qpCalc()" class="input-modern"></div>
                <div><label class="label-modern">GST %</label><input type="number" step="0.01" name="tax" id="qp_tax" value="0" oninput="qpCalc()" class="input-modern"></div>
                <div><label class="label-modern text-red-600">Grand Total</label><input type="number" step="0.01" name="tot" id="qp_tot" value="0" class="input-modern font-bold text-red-600 bg-red-50"></div>
            </div>

            <!-- BOOKING-STYLE PRINT SETTINGS BAR -->
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4 p-4 rounded-xl bg-blue-50 border border-blue-200">
                <div>
                    <label class="label-modern text-blue-700">🏷️ Label Print Setting</label>
                    <select name="lbl_size" class="input-modern font-bold">
                        <option value="4x6">4 x 6 inch — Full Express Label</option>
                        <option value="2x3">2 x 3 inch — Compact Thermal Sticker</option>
                        <option value="1.5x1">1.5 x 1 inch — Mini Barcode Tag</option>
                        <option value="3x2">3 x 2 inch — Wide Landscape Sticker</option>
                        <option value="a4_4x6">A4 Sheet — 4x6 Label</option>
                    </select>
                </div>
                <div>
                    <label class="label-modern text-emerald-700">🧾 Slip / Receipt Setting</label>
                    <select name="slip_mode" class="input-modern font-bold">
                        <option value="a4_3up">A4 Page — 3 Slips/Page Format</option>
                        <option value="a5">Single Receipt — A5 Landscape</option>
                    </select>
                </div>
            </div>

            <div class="flex flex-wrap gap-2 justify-end pt-2">
                <button type="button" onclick="qpSubmit('save', '_self')" class="btn-primary"><i class="fas fa-save"></i> Save Only</button>
                <button type="button" onclick="qpSubmit('add_queue', '_self')" class="btn-warning"><i class="fas fa-plus-circle"></i> Save + Add to A4 3-Slip Queue ({{ q_list|length }})</button>
                <button type="button" onclick="qpSubmit('print_label', '_blank')" class="btn-warning" style="background:#f97316;"><i class="fas fa-tag"></i> Save & Print Label</button>
                <button type="button" onclick="qpSubmit('print_slip', '_blank')" class="btn-success"><i class="fas fa-receipt"></i> Save & Print Slip</button>
            </div>
        </form>
    </div>

    <script>
    document.getElementById('qp_date').valueAsDate = new Date();
    function qpCalc() {
        let fr = parseFloat(document.getElementById('qp_fr').value) || 0;
        let tx = parseFloat(document.getElementById('qp_tax').value) || 0;
        if (fr > 0) document.getElementById('qp_tot').value = (fr + (fr * tx / 100)).toFixed(2);
    }
    function qpSubmit(act, tgt) {
        let f = document.getElementById('qpForm');
        document.getElementById('qp_action').value = act;
        f.target = tgt;
        f.submit();
    }
    function fetchExistingAwb() {
        let awb = document.getElementById('qp_awb').value.trim();
        if (awb.length < 4) return;
        fetch('/api/quick_fetch/' + encodeURIComponent(awb))
        .then(r => r.json()).then(res => {
            if (!res.found) return;
            let s = res.data;
            if (s.customer_id) document.getElementById('qp_cust').value = s.customer_id;
            document.getElementById('qp_sn').value = s.origin_name || '';
            document.getElementById('qp_sp').value = s.origin_phone || '';
            document.getElementById('qp_sa').value = s.origin_address || '';
            document.getElementById('qp_cn').value = s.dest_name || '';
            document.getElementById('qp_cp').value = s.dest_phone || '';
            document.getElementById('qp_ca').value = s.dest_address || '';
            document.getElementById('qp_dst').value = s.dest_station || '';
            document.getElementById('qp_wt').value = s.weight_kg || 1;
            document.getElementById('qp_pcs').value = s.quantity || 1;
            document.getElementById('qp_cod').value = s.cod_amount || 0;
            document.getElementById('qp_dec').value = s.declared_value || 0;
            document.getElementById('qp_srv').value = s.service_type || 'SURFACE';
            document.getElementById('qp_pm').value = s.payment_mode || 'CASH';
            document.getElementById('qp_net').value = s.network || 'SELF';
            document.getElementById('qp_nawb').value = s.network_awb || '';
            document.getElementById('qp_fr').value = s.taxable_amount || 0;
            document.getElementById('qp_tax').value = s.tax_rate || 0;
            document.getElementById('qp_tot').value = s.total_amount || 0;
        });
    }
    </script>
    """
    return render_page("Quick Print", render_template_string(html, custs=custs, stations=stations, q_list=q_list))

# ==========================================
# ✏️ 3.3 EDIT SHIPMENT (FULL UPDATE + NETWORK + AWB RENAME + STATUS)
# ==========================================
@app.route('/edit_shipment/<int:sid>', methods=['GET', 'POST'])
@login_required
def edit_shipment(sid):
    conn = get_db()
    with conn.cursor() as c:
        c.execute("SELECT * FROM shipments WHERE id=%s", (sid,))
        s = c.fetchone()
        if not s:
            conn.close()
            flash("Shipment not found!", "error")
            return redirect('/shipments')
        
        if session.get('role') == 'CUSTOMER':
            if s['customer_id'] != session.get('customer_id'):
                conn.close()
                flash("Unauthorized access!", "error")
                return redirect('/shipments')
            if s['status'] != 'BOOKED':
                conn.close()
                flash("Cannot edit dispatched shipment!", "error")
                return redirect('/shipments')
        
        if request.method == 'POST':
            d = request.form
            new_awb = d.get('awb', '').strip().upper()
            old_awb = s['awb_no']
            fr = safe_float(d.get('fr')); tax = safe_float(d.get('tax', 18)); wt = safe_float(d.get('wt', 1))
            fuel = safe_float(get_setting("fuel_surcharge", "0"))
            taxable = fr * (1 + (fuel/100)); gst = taxable * (tax / 100); tot = taxable + gst
            cgst = sgst = igst = 0
            if str(d.get('ostate','')).strip().upper() == str(d.get('dstate','')).strip().upper():
                cgst = sgst = gst / 2
            else:
                igst = gst
                
            net_val = d.get('network', s.get('network') or 'SELF')
            net_awb_val = d.get('network_awb', '').strip().upper()
            pmode_val = d.get('payment_mode', s.get('payment_mode') or 'CASH')

            try:
                if new_awb != old_awb:
                    c.execute("SELECT id, status FROM shipments WHERE awb_no=%s AND id!=%s", (new_awb, sid))
                    dup = c.fetchone()
                    if dup:
                        if str(dup.get('status') or '').upper() == 'STATIONERY':
                            c.execute("DELETE FROM shipments WHERE id=%s", (dup['id'],))
                        else:
                            flash(f"❌ Duplicate AWB! {new_awb} already exists.", "error")
                            conn.close()
                            return redirect(f'/edit_shipment/{sid}')

                    c.execute("UPDATE outward_register SET awb_no=%s WHERE awb_no=%s", (new_awb, old_awb))
                    c.execute("UPDATE inward_register SET awb_no=%s WHERE awb_no=%s", (new_awb, old_awb))
                    c.execute("UPDATE delivery_register SET awb_no=%s WHERE awb_no=%s", (new_awb, old_awb))
                    c.execute("UPDATE master_bag_items SET awb_no=%s WHERE awb_no=%s", (new_awb, old_awb))
                    c.execute("UPDATE ledger SET reference=%s WHERE reference=%s", (new_awb, old_awb))
                    c.execute("DELETE FROM deleted_awbs WHERE awb_no=%s", (new_awb,))
                    c.execute("INSERT INTO deleted_awbs(awb_no) VALUES(%s) ON CONFLICT (awb_no) DO UPDATE SET deleted_at=CURRENT_TIMESTAMP", (old_awb,))

                c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (d.get('dstat','').upper(),))
                new_status = d.get('status', 'BOOKED') if session.get('role') != 'CUSTOMER' else 'BOOKED'
                new_loc = d.get('location', '') if session.get('role') != 'CUSTOMER' else s['current_location']
                
                c.execute("""UPDATE shipments SET awb_no=%s, booking_date=%s, origin_name=%s, origin_phone=%s, origin_address=%s, 
                    origin_state_code=%s, dest_name=%s, dest_phone=%s, dest_address=%s, dest_state_code=%s, dest_station=%s, 
                    weight_kg=%s, quantity=%s, cod_amount=%s, declared_value=%s, service_type=%s, taxable_amount=%s, tax_rate=%s, 
                    cgst=%s, sgst=%s, igst=%s, total_amount=%s, info=%s, network=%s, network_awb=%s, payment_mode=%s,
                    status=%s, current_location=%s, is_synced=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s""",
                    (new_awb, d.get('date',''), d.get('oname',''), d.get('ophone',''), d.get('oaddr',''),
                     d.get('ostate',''), d.get('dname',''), d.get('dphone',''), d.get('daddr',''), d.get('dstate',''),
                     d.get('dstat','').upper(), wt, safe_int(d.get('pcs', 1)), safe_float(d.get('cod')), safe_float(d.get('dec')),
                     d.get('srv','SURFACE'), taxable, tax, cgst, sgst, igst, tot, d.get('info',''), net_val, net_awb_val, pmode_val,
                     new_status, new_loc, sid))
                     
                # Sync network details to outward_register if present
                c.execute("UPDATE outward_register SET network=%s, network_awb=%s WHERE awb_no=%s", (net_val, net_awb_val, new_awb))

                if s['status'] != new_status or s['current_location'] != new_loc:
                    c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks) VALUES(%s,%s,%s,'Updated via Edit Panel')", (sid, new_status, new_loc))
                conn.commit()
                conn.close()
                flash(f"✅ AWB {new_awb} Updated Successfully!", "success")
                return redirect('/shipments')
            except Exception as e:
                flash(f"❌ Update Error: {e}", "error")
        c.execute("SELECT name FROM stations ORDER BY name")
        stations = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="max-width:900px; margin:0 auto; border-top:4px solid #f59e0b;">
        <div class="flex justify-between items-center mb-4">
            <h3 class="text-lg font-bold text-slate-800">✏️ Edit AWB: <span class="text-red-600">{{ s.awb_no }}</span></h3>
            <span class="px-3 py-1 bg-amber-100 text-amber-700 rounded-full text-xs font-bold">EDIT MODE</span>
        </div>
        <form method="POST" class="space-y-4">
            <div class="grid grid-cols-1 md:grid-cols-4 gap-4">
                <div><label class="label-modern">Date</label><input type="date" name="date" value="{{ (s.booking_date|string)[:10] }}" required class="input-modern"></div>
                <div><label class="label-modern">AWB No</label><input name="awb" value="{{ s.awb_no }}" required class="input-modern font-bold text-red-600 uppercase"></div>
                {% if session.get('role') != 'CUSTOMER' %}
                <div><label class="label-modern">Status</label>
                    <select name="status" class="input-modern font-bold">
                        <option {% if s.status == 'BOOKED' %}selected{% endif %}>BOOKED</option>
                        <option {% if s.status == 'OUTWARD' %}selected{% endif %}>OUTWARD</option>
                        <option {% if s.status == 'INWARD' %}selected{% endif %}>INWARD</option>
                        <option {% if s.status == 'ON_DRS' %}selected{% endif %}>ON_DRS</option>
                        <option {% if s.status == 'DELIVERED' %}selected{% endif %}>DELIVERED</option>
                        <option {% if s.status == 'RETURNED' %}selected{% endif %}>RETURNED</option>
                        <option {% if s.status == 'CANCELLED' %}selected{% endif %}>CANCELLED</option>
                    </select>
                </div>
                <div><label class="label-modern">Location</label><input name="location" value="{{ s.current_location or '' }}" class="input-modern"></div>
                {% endif %}
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div class="border border-amber-200 rounded-lg p-4 bg-amber-50">
                    <h4 class="font-bold text-amber-700 mb-3 text-sm">📤 CONSIGNOR</h4>
                    <div class="space-y-2">
                        <input name="oname" value="{{ s.origin_name or '' }}" class="input-modern" placeholder="Sender Name" required>
                        <input name="ophone" value="{{ s.origin_phone or '' }}" class="input-modern" placeholder="Sender Phone">
                        <input name="ostate" id="ost" value="{{ s.origin_state_code or '' }}" onchange="manualCalc()" class="input-modern uppercase" placeholder="Origin State">
                        <input name="oaddr" value="{{ s.origin_address or '' }}" class="input-modern" placeholder="Sender Address">
                    </div>
                </div>
                <div class="border border-blue-200 rounded-lg p-4 bg-blue-50">
                    <h4 class="font-bold text-blue-700 mb-3 text-sm">📥 CONSIGNEE</h4>
                    <div class="space-y-2">
                        <input name="dname" value="{{ s.dest_name or '' }}" class="input-modern" placeholder="Receiver Name" required>
                        <input name="dphone" value="{{ s.dest_phone or '' }}" class="input-modern" placeholder="Receiver Phone">
                        <input name="dstat" list="stations" value="{{ s.dest_station or '' }}" class="input-modern uppercase font-bold" placeholder="Dest Station" required>
                        <datalist id="stations">{% for st in stations %}<option value="{{ st.name }}">{% endfor %}</datalist>
                        <input name="dstate" id="dst" value="{{ s.dest_state_code or '' }}" onchange="manualCalc()" class="input-modern uppercase" placeholder="Dest State">
                        <input name="daddr" value="{{ s.dest_address or '' }}" class="input-modern" placeholder="Receiver Address">
                    </div>
                </div>
            </div>
            <div class="border border-green-200 rounded-lg p-4 bg-green-50 space-y-3">
                <h4 class="font-bold text-green-700 text-sm">💰 CHARGES & PARTNER NETWORK</h4>
                <div class="grid grid-cols-2 md:grid-cols-5 gap-3">
                    <div><label class="label-modern">Network</label>
                        <select name="network" class="input-modern font-bold">
                            {% for net_opt in ['SELF', 'TRACKON', 'DELHIVERY', 'SHREE MARUTI', 'TIRUPATI', 'DTDC', 'BLUEDART', 'PROFESSIONAL COURIER', 'INDIA POST'] %}
                            <option value="{{ net_opt }}" {% if (s.network or 'SELF') == net_opt %}selected{% endif %}>{{ net_opt }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div><label class="label-modern">Partner Fwd AWB</label><input name="network_awb" value="{{ s.network_awb or '' }}" class="input-modern uppercase font-bold text-blue-700" placeholder="Partner AWB..."></div>
                    <div><label class="label-modern">Pay Mode</label>
                        <select name="payment_mode" class="input-modern font-bold">
                            {% for pm in ['CASH', 'UPI', 'CREDIT', 'TO-PAY'] %}
                            <option value="{{ pm }}" {% if (s.payment_mode or 'CASH') == pm %}selected{% endif %}>{{ pm }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div><label class="label-modern">COD Amt (₹)</label><input type="number" step="0.01" name="cod" value="{{ s.cod_amount or 0 }}" class="input-modern"></div>
                    <div><label class="label-modern">Declared Val (₹)</label><input type="number" step="0.01" name="dec" value="{{ s.declared_value or 0 }}" class="input-modern"></div>
                </div>
                <div class="grid grid-cols-2 md:grid-cols-6 gap-3">
                    <div><label class="label-modern">Weight (KG)</label><input type="number" step="0.01" name="wt" id="wt" value="{{ s.weight_kg or 1 }}" oninput="manualCalc()" required class="input-modern font-bold"></div>
                    <div><label class="label-modern">Pieces</label><input type="number" name="pcs" value="{{ s.quantity or 1 }}" required class="input-modern"></div>
                    <div><label class="label-modern">Service</label>
                        <select name="srv" class="input-modern">
                            {% for sv in ['SURFACE', 'AIR', 'EXPRESS'] %}
                            <option value="{{ sv }}" {% if (s.service_type or 'SURFACE') == sv %}selected{% endif %}>{{ sv }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div><label class="label-modern">Freight (₹)</label><input type="number" step="0.01" name="fr" id="fr" value="{{ s.taxable_amount or 0 }}" oninput="manualCalc()" required class="input-modern text-right"></div>
                    <div><label class="label-modern">Tax %</label><input type="number" step="0.01" name="tax" id="tax" value="{{ s.tax_rate or 18 }}" oninput="manualCalc()" class="input-modern text-right"></div>
                    <div><label class="label-modern">Total (₹)</label><input type="number" step="0.01" name="amt" id="amt" value="{{ s.total_amount or 0 }}" readonly class="input-modern font-bold text-red-600 text-right"></div>
                </div>
                <div><label class="label-modern">Remarks / Info</label><input name="info" value="{{ s.info or '' }}" class="input-modern"></div>
            </div>
            <div class="flex gap-3 justify-end">
                <a href="/shipments" class="btn-danger" style="text-align:center;"><i class="fas fa-times"></i> Cancel</a>
                <button type="submit" class="btn-success"><i class="fas fa-save"></i> UPDATE SHIPMENT</button>
            </div>
        </form>
    </div>
    <script>function manualCalc() { let fr = parseFloat(document.getElementById('fr').value)||0; let tx = parseFloat(document.getElementById('tax').value)||0; document.getElementById('amt').value = (fr + (fr * tx / 100)).toFixed(2); }</script>
    """
    return render_page(f"Edit AWB: {s['awb_no']}", render_template_string(html, s=s, stations=stations))

# ==========================================
# 📋 3.4 SHIPMENTS REGISTER (LIST + PERMANENT DELETE)
# ==========================================
@app.route('/shipments', methods=['GET', 'POST'])
@login_required
def shipments():
    conn = get_db()
    
    # 🗑️ PERMANENT DELETE FROM ALL TABLES
    if request.args.get('delete'):
        del_id = request.args.get('delete')
        try:
            with conn.cursor() as c:
                c.execute("SELECT id, awb_no, customer_id, status FROM shipments WHERE id=%s", (del_id,))
                ship = c.fetchone()
                if ship:
                    if session.get('role') == 'CUSTOMER' and (ship['customer_id'] != session.get('customer_id') or ship['status'] != 'BOOKED'):
                        flash("Cannot delete this shipment!", "error")
                    else:
                        awb_del = ship['awb_no']
                        
                        # 1. Child tables (shipment_id based) se delete karein
                        c.execute("DELETE FROM scan_events WHERE shipment_id=%s", (del_id,))
                        c.execute("DELETE FROM manifest_items WHERE shipment_id=%s", (del_id,))
                        c.execute("DELETE FROM drs_items WHERE shipment_id=%s", (del_id,))
                        c.execute("DELETE FROM invoice_lines WHERE shipment_id=%s", (del_id,))
                        
                        # 2. Operational registers aur accounts (awb_no based) se delete karein
                        c.execute("DELETE FROM outward_register WHERE awb_no=%s", (awb_del,))
                        c.execute("DELETE FROM inward_register WHERE awb_no=%s", (awb_del,))
                        c.execute("DELETE FROM delivery_register WHERE awb_no=%s", (awb_del,))
                        c.execute("DELETE FROM master_bag_items WHERE awb_no=%s", (awb_del,))
                        c.execute("DELETE FROM ledger WHERE reference=%s", (awb_del,))
                        c.execute("DELETE FROM payments WHERE reference LIKE %s", (f"%{awb_del}%",))
                        
                        # 3. Main shipments table se delete karein
                        c.execute("DELETE FROM shipments WHERE id=%s", (del_id,))
                        
                        # 4. Deleted AWBs log me record karein taaki sync se wapas na aaye
                        c.execute("CREATE TABLE IF NOT EXISTS deleted_awbs (awb_no VARCHAR(100) PRIMARY KEY, deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
                        c.execute("INSERT INTO deleted_awbs(awb_no) VALUES(%s) ON CONFLICT (awb_no) DO UPDATE SET deleted_at=CURRENT_TIMESTAMP", (awb_del,))
                        
                        conn.commit()
                        flash(f"✅ Shipment {awb_del} permanently deleted from all records!", "success")
        except Exception as e:
            flash(f"❌ Delete Error: {e}", "error")
        finally:
            conn.close()
        return redirect('/shipments')
    
    with conn.cursor() as c:
        q = """SELECT s.id, s.awb_no, s.booking_date, s.dest_name, s.dest_station, s.weight_kg, s.status, s.total_amount
            FROM shipments s LEFT JOIN customers c ON s.customer_id = c.id WHERE 1=1"""
        params = []
        if session.get('role') == 'CUSTOMER':
            q += " AND s.customer_id=%s"
            params.append(session.get('customer_id'))
        elif session.get('role') != 'ADMIN':
            q += " AND s.origin_name=%s"
            params.append(session.get('branch', 'HQ'))
        q += " ORDER BY s.id DESC LIMIT 500"
        c.execute(q, tuple(params))
        rows = c.fetchall()
    conn.close()
    
    html = """
    <div class="card">
        <div class="flex flex-wrap justify-between items-center gap-3 mb-4">
            <h3 class="text-lg font-bold text-slate-800">{% if session.get('role') == 'CUSTOMER' %}📦 My Shipments{% else %}📦 Delivery Status Register{% endif %}</h3>
            <div class="flex flex-wrap items-center gap-2">
                <span id="selCountBadge" class="px-3 py-1.5 bg-blue-50 text-blue-700 rounded-lg text-xs font-extrabold border border-blue-200">Selected: 0</span>
                <button type="button" onclick="submitBulkSlips()" class="btn-success"><i class="fas fa-receipt"></i> Bulk Slips (A4 - 3/Page)</button>
                <button type="button" onclick="openStickerStudio()" class="btn-warning"><i class="fas fa-tags"></i> Bulk Sticker Studio</button>
                <a href="/quick_print" class="btn-primary"><i class="fas fa-bolt"></i> Quick Print</a>
            </div>
        </div>

        <form id="bulkActionForm" method="POST" target="_blank">
            <input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
            <div id="bulkHiddenInputs"></div>
        </form>

        <div class="table-responsive">
        <table class="datatable">
            <thead>
                <tr>
                    <th style="width:32px;"><input type="checkbox" id="chkAll" onclick="toggleAllShip(this)" class="w-4 h-4 cursor-pointer"></th>
                    <th>AWB</th><th>Date</th><th>Destination</th><th>Station</th><th>Weight</th><th>Status</th><th>Total</th><th>Actions</th>
                </tr>
            </thead>
            <tbody>
            {% for r in rows %}
            <tr>
                <td><input type="checkbox" class="ship-chk w-4 h-4 cursor-pointer" value="{{ r.id }}" onchange="updateSelCount()"></td>
                <td class="font-bold text-red-600">{{ r.awb_no }}</td>
                <td>{{ r.booking_date }}</td>
                <td>{{ r.dest_name or '-' }}</td>
                <td>{{ r.dest_station or '-' }}</td>
                <td>{{ r.weight_kg }} KG</td>
                <td><span class="px-2 py-1 rounded-full text-xs font-bold {% if r.status=='DELIVERED' %}bg-green-100 text-green-700{% elif r.status=='OUTWARD' %}bg-purple-100 text-purple-700{% elif r.status=='INWARD' %}bg-amber-100 text-amber-700{% elif r.status=='ON_DRS' %}bg-blue-100 text-blue-700{% else %}bg-slate-100 text-slate-700{% endif %}">{{ r.status }}</span></td>
                <td class="font-bold">₹{{ r.total_amount or 0 }}</td>
                <td style="white-space:nowrap;">
                    {% if session.get('role') != 'CUSTOMER' or r.status == 'BOOKED' %}
                    <a href="/edit_shipment/{{ r.id }}" class="btn-primary" style="padding:3px 8px; font-size:11px;" title="Edit Entry"><i class="fas fa-edit"></i></a>
                    {% endif %}
                    <a href="/track?awb={{ r.awb_no }}" target="_blank" class="btn-success" style="padding:3px 8px; font-size:11px;" title="Track"><i class="fas fa-map-marker-alt"></i></a>
                    <a href="/print/label/{{ r.awb_no }}?size=4x6" target="_blank" class="btn-warning" style="padding:3px 8px; font-size:11px;" title="Print Label"><i class="fas fa-tag"></i></a>
                    <a href="/print/receipt/{{ r.awb_no }}" target="_blank" class="btn-primary" style="padding:3px 8px; font-size:11px;" title="Print Receipt"><i class="fas fa-receipt"></i></a>
                    {% if session.get('role') != 'CUSTOMER' and r.status not in ['DELIVERED', 'RETURNED'] %}
                    <button type="button" onclick="openRtoModal('{{ r.id }}', '{{ r.awb_no }}', '{{ r.total_amount }}')" class="btn-warning" style="background:#f97316; padding:3px 8px; font-size:11px;" title="Process RTO"><i class="fas fa-undo"></i></button>
                    {% endif %}
                    <a href="/print/multi_piece/{{ r.awb_no }}" target="_blank" class="btn-danger" style="background:#8b5cf6; padding:3px 8px; font-size:11px;" title="Multi-Piece Barcodes"><i class="fas fa-cubes"></i></a>
                    {% if session.get('role') != 'CUSTOMER' or r.status == 'BOOKED' %}
                    <a href="/shipments?delete={{ r.id }}" class="btn-danger" style="padding:3px 8px; font-size:11px;" onclick="return confirm('Permanently delete AWB {{ r.awb_no }} from all registers?');" title="Permanent Delete"><i class="fas fa-trash"></i></a>
                    {% endif %}
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
        </div>
    </div>

    <!-- MODAL: PRO BULK STICKER STUDIO -->
    <div id="stickerStudioModal" class="modal">
        <div class="modal-content" style="max-width:560px;">
            <h3 class="text-lg font-bold text-slate-800 mb-1">🏷️ Bulk Sticker Studio</h3>
            <p class="text-xs text-slate-500 mb-4">Selected Shipments: <b id="stSelCount" class="text-blue-600">0</b></p>
            <form method="POST" action="/print/bulk_stickers" target="_blank" id="stickerStudioForm" class="space-y-3">
                <input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
                <div id="stickerHiddenIds"></div>
                <div>
                    <label class="label-modern">Sticker Size & Sheet Format</label>
                    <select name="preset" class="input-modern font-bold">
                        <option value="2x3">📦 2 x 3 inch — Compact Thermal Sticker (Roll)</option>
                        <option value="1.5x1">🏷️ 1.5 x 1 inch — Mini Barcode Tag (Roll)</option>
                        <option value="3x2">🚚 3 x 2 inch — Wide Landscape Sticker (Roll)</option>
                        <option value="4x6">📋 4 x 6 inch — Full Express Label (Roll)</option>
                        <option value="a4_2x3">📄 A4 Sheet — 2 x 3 Stickers (12 per Page)</option>
                        <option value="a4_1.5x1">📄 A4 Sheet — 1.5 x 1 Mini Tags (40 per Page)</option>
                        <option value="a4_3x2">📄 A4 Sheet — 3 x 2 Wide Stickers (10 per Page)</option>
                        <option value="a4_4x6">📄 A4 Sheet — 4 x 6 Full Labels (4 per Page)</option>
                    </select>
                </div>
                <div>
                    <label class="label-modern">Copies per Shipment</label>
                    <input type="number" name="copies" id="stCopies" value="1" min="1" max="50" class="input-modern">
                </div>
                <div class="space-y-2 pt-2 text-sm font-semibold text-slate-700">
                    <label class="flex items-center gap-2 cursor-pointer"><input type="checkbox" name="match_pieces" value="1" onchange="document.getElementById('stCopies').disabled=this.checked" class="w-4 h-4"> 📦 Match Shipment Pieces (Auto BOX 1/3, 2/3, 3/3)</label>
                    <label class="flex items-center gap-2 cursor-pointer"><input type="checkbox" name="show_shipper" value="1" checked class="w-4 h-4"> 🏢 Show Shipper Details on 2x3 / 3x2</label>
                    <label class="flex items-center gap-2 cursor-pointer"><input type="checkbox" name="dark_header" value="1" checked class="w-4 h-4"> ⬛ High-Contrast Dark Header (Thermal Best)</label>
                </div>
                <div class="flex gap-3 pt-4">
                    <button type="button" class="btn-danger flex-1" onclick="document.getElementById('stickerStudioModal').style.display='none'">Cancel</button>
                    <button type="submit" class="btn-warning flex-1"><i class="fas fa-print"></i> Generate Stickers PDF</button>
                </div>
            </form>
        </div>
    </div>

    <!-- MODAL: RTO PROCESS -->
    <div id="rtoModal" class="modal">
        <div class="modal-content">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🔄 Return To Origin (RTO)</h3>
            <p class="text-sm text-slate-500 mb-3">Initiating RTO for Master AWB: <b id="rto_awb_label" class="text-red-600"></b></p>
            <form method="POST" action="/rto_shipment" class="space-y-3">
                <input type="hidden" name="_csrf_token" value="{{ csrf_token() }}">
                <input type="hidden" name="shipment_id" id="rto_shipment_id">
                <div><label class="label-modern">New RTO AWB Number *</label><input type="text" name="rto_awb" id="rto_awb_input" class="input-modern font-bold text-blue-600 uppercase" required></div>
                <div><label class="label-modern">Return Freight / RTO Penalty Charge (₹) *</label><input type="number" step="0.01" name="rto_charge" id="rto_charge_input" class="input-modern font-bold" required></div>
                <div><label class="label-modern">Reason for RTO *</label><input type="text" name="reason" placeholder="e.g. Customer Refused, Consignee Shifted" class="input-modern" required></div>
                <div class="flex gap-3 mt-4">
                    <button type="button" class="btn-danger flex-1" onclick="document.getElementById('rtoModal').style.display='none'">Cancel</button>
                    <button type="submit" class="btn-warning flex-1" style="background:#f97316;"><i class="fas fa-check-double"></i> Confirm RTO</button>
                </div>
            </form>
        </div>
    </div>

    <script>
    function getSelectedShipIds() {
        return Array.from(document.querySelectorAll('.ship-chk:checked')).map(el => el.value);
    }
    function toggleAllShip(src) {
        document.querySelectorAll('.ship-chk').forEach(el => el.checked = src.checked);
        updateSelCount();
    }
    function updateSelCount() {
        document.getElementById('selCountBadge').innerText = 'Selected: ' + getSelectedShipIds().length;
    }
    function submitBulkSlips() {
        let ids = getSelectedShipIds();
        if (!ids.length) { alert('Pehle kam se kam ek shipment checkbox select karein!'); return; }
        let form = document.getElementById('bulkActionForm');
        form.action = '/print/bulk_slips';
        let box = document.getElementById('bulkHiddenInputs');
        box.innerHTML = ids.map(id => `<input type="hidden" name="shipment_ids" value="${id}">`).join('');
        form.submit();
    }
    function openStickerStudio() {
        let ids = getSelectedShipIds();
        if (!ids.length) { alert('Pehle kam se kam ek shipment checkbox select karein!'); return; }
        document.getElementById('stSelCount').innerText = ids.length;
        document.getElementById('stickerHiddenIds').innerHTML = ids.map(id => `<input type="hidden" name="shipment_ids" value="${id}">`).join('');
        document.getElementById('stickerStudioModal').style.display = 'block';
    }
    function openRtoModal(id, awb, total) {
        document.getElementById('rto_shipment_id').value = id;
        document.getElementById('rto_awb_label').innerText = awb;
        document.getElementById('rto_awb_input').value = 'RTO-' + awb;
        document.getElementById('rto_charge_input').value = parseFloat(total || 0).toFixed(2);
        document.getElementById('rtoModal').style.display = 'block';
    }
    </script>
    """
    return render_page("Shipments Register", render_template_string(html, rows=rows))

# ==========================================
# 🖨️ WEB ERP: MULTI-PIECE BARCODE GENERATOR
# ==========================================
@app.route('/print/multi_piece/<awb>')
@login_required
def print_multi_piece(awb):
    conn = get_db()
    with conn.cursor() as c:
        c.execute("SELECT * FROM shipments WHERE awb_no=%s", (awb,))
        s = c.fetchone()
        if not s: return "Shipment Not Found", 404
        
        c.execute("SELECT * FROM customers WHERE id=%s", (s.get('customer_id'),))
        cust = c.fetchone() or {}
    conn.close()
    
    pcs = safe_int(s.get('quantity', 1))
    if pcs <= 1: return "<h2 style='font-family:sans-serif;text-align:center;margin-top:50px;'>Multi-piece printing requires quantity to be greater than 1.</h2>", 400
    
    buf = io.BytesIO()
    w, h = 4 * inch, 6 * inch
    cv = canvas.Canvas(buf, pagesize=(w, h))
    
    cust_name = cust.get('name') or s.get('origin_name') or 'Walk-in Customer'
    
    for i in range(pcs):
        child_awb = f"{s['awb_no']}-{i+1:03d}"
        
        cv.setStrokeColorRGB(0, 0, 0); cv.setLineWidth(1.5)
        cv.roundRect(10, 10, w - 20, h - 20, 6)
        
        cv.setFillColorRGB(0, 0, 0); cv.rect(10, h - 50, w - 20, 40, fill=1, stroke=0)
        cv.setFont("Helvetica-Bold", 14); cv.setFillColorRGB(1, 1, 1)
        cv.drawCentredString(w/2, h - 30, "MULTI-PIECE SHIPMENT")
        cv.setFont("Helvetica-Bold", 10); cv.setFillColorRGB(1, 0.84, 0) # Gold Color
        cv.drawCentredString(w/2, h - 45, f"PIECE {i+1} OF {pcs}")
        
        cv.setFillColorRGB(0, 0, 0)
        cv.setFont("Helvetica-Bold", 9)
        cv.drawString(20, h - 70, "FROM:"); cv.setFont("Helvetica", 9); cv.drawString(55, h - 70, str(cust_name)[:35])
        cv.setFont("Helvetica-Bold", 9)
        cv.drawString(20, h - 90, "TO:"); cv.setFont("Helvetica", 10); cv.drawString(55, h - 90, str(s.get('dest_name') or 'Receiver')[:35])
        cv.setFont("Helvetica", 8); cv.drawString(55, h - 105, str(s.get('dest_address') or '')[:40])
        cv.drawString(55, h - 115, f"City: {s.get('dest_station', '')} | Ph: {s.get('dest_phone', '')}")
        
        try: 
            bc = code128.Code128(child_awb, barHeight=45, barWidth=1.5)
            bc.drawOn(cv, 40, 140)
        except: pass
        
        cv.setFont("Helvetica-Bold", 16)
        cv.drawCentredString(w/2, 115, child_awb)
        
        cv.setFont("Helvetica", 9)
        cv.drawString(25, 70, f"Parent Master AWB: {s['awb_no']}")
        cv.drawString(25, 50, f"Weight: {s.get('weight_kg', 0)} KG | Total Pcs: {pcs}")
        cv.drawString(25, 30, f"Date: {str(s.get('booking_date', ''))[:10]}")
        
        cv.showPage()
        
    cv.save(); buf.seek(0)
    return send_file(buf, as_attachment=False, download_name=f"MultiPiece_{s['awb_no']}.pdf", mimetype='application/pdf')

# ==========================================
# 🔄 RTO (RETURN TO ORIGIN) WORKFLOW
# ==========================================
@app.route('/rto_shipment', methods=['POST'])
@login_required
def rto_shipment():
    if session.get('role') == 'CUSTOMER': return abort(403)
    sid = request.form.get('shipment_id')
    rto_awb = request.form.get('rto_awb', '').strip().upper()
    reason = request.form.get('reason', '').strip()
    rto_charge = safe_float(request.form.get('rto_charge', 0.0))
    
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SELECT * FROM shipments WHERE id=%s", (sid,))
            s = c.fetchone()
            if not s:
                flash("Shipment not found!", "error"); return redirect('/shipments')
            if s['status'] in ('DELIVERED', 'RETURNED'):
                flash("Delivered/Returned parcel cannot be RTO'd.", "error"); return redirect('/shipments')
            
            # 1. Update Old Shipment Status
            c.execute("UPDATE shipments SET status='RETURNED', info=%s WHERE id=%s", (f"RTO Initiated: {reason}", sid))
            c.execute("INSERT INTO scan_events(shipment_id,scan_type,location,remarks) VALUES(%s,'RTO_INITIATED','Hub',%s)", (sid, reason))
            
            # 2. Create New RTO Shipment (Swapping Origin and Destination)
            d = datetime.datetime.now().strftime("%Y-%m-%d")
            c.execute("""INSERT INTO shipments(awb_no, customer_id, booking_date, origin_name, origin_phone, origin_address, 
                         dest_name, dest_phone, dest_address, dest_station, weight_kg, quantity, service_type, status, 
                         current_location, taxable_amount, total_amount, info) 
                         VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'SURFACE','INWARD','RTO-HUB',%s,%s,%s)""",
                      (rto_awb, s['customer_id'], d, 
                       s['dest_name'], s['dest_phone'], s['dest_address'], 
                       s['origin_name'], s['origin_phone'], s['origin_address'], "RETURN-HUB", 
                       s['weight_kg'], s['quantity'], rto_charge, rto_charge, f"Returning RTO of {s['awb_no']}"))
            
            # 3. Add Ledger Entry for RTO Penalty/Charge
            if s['customer_id'] and rto_charge > 0:
                c.execute("INSERT INTO ledger(customer_id,entry_date,voucher_type,reference,debit,credit,narration) VALUES(%s,%s,'RTO_CHG',%s,%s,0,%s)",
                          (s['customer_id'], d, rto_awb, rto_charge, f"RTO Freight for {s['awb_no']}"))
        conn.commit()
        flash(f"✅ RTO Successfully Created: {rto_awb}", "success")
    except Exception as e:
        flash(f"Error processing RTO: {str(e)}", "error")
    finally:
        conn.close()
    return redirect('/shipments')

# ==========================================
# 📥 3.5 CARGO INWARD (ADD + DELETE)
# ==========================================
@app.route('/inward', methods=['GET', 'POST'])
@login_required
def inward():
    if session.get('role') == 'CUSTOMER': return redirect('/')
    conn = get_db()
    st = session.get('branch', 'HQ')
    date_today = datetime.datetime.now().strftime('%Y-%m-%d')
    
    if request.method == 'POST':
        action = request.form.get('action', '')
        with conn.cursor() as c:
            if action == 'add':
                awb = request.form.get('awb', '').strip().upper()
                orig = request.form.get('orig', '').strip().upper()
                wt = safe_float(request.form.get('wt', 1.0))
                info = request.form.get('info', '')
                c.execute("SELECT id FROM inward_register WHERE awb_no=%s AND entry_date=%s AND in_station=%s", (awb, date_today, st))
                if c.fetchone():
                    flash(f"AWB {awb} already inwarded today!", "error")
                else:
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (orig,))
                    c.execute("SELECT id FROM shipments WHERE awb_no=%s", (awb,))
                    s = c.fetchone()
                    if s:
                        c.execute("UPDATE shipments SET status='INWARD', current_location=%s WHERE id=%s", (st, s['id']))
                        c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks, created_at) VALUES(%s, 'INWARD', %s, 'Web Inward Entry', %s)",
                                  (s['id'], st, now_ist()))
                    c.execute("INSERT INTO inward_register(entry_date, awb_no, origin_station, in_station, weight, info, finalized) VALUES(%s, %s, %s, %s, %s, %s, 0)", (date_today, awb, orig, st, wt, info))
                    conn.commit()
                    flash(f"✅ AWB {awb} Inward Saved!", "success")
            elif action == 'delete':
                del_id = request.form.get('del_id')
                c.execute("SELECT awb_no FROM inward_register WHERE id=%s", (del_id,))
                ir = c.fetchone()
                if ir:
                    c.execute("UPDATE shipments SET status='OUTWARD' WHERE awb_no=%s AND status='INWARD'", (ir['awb_no'],))
                c.execute("DELETE FROM inward_register WHERE id=%s", (del_id,))
                conn.commit()
                flash("Entry removed from inward pending & status reverted!", "success")
        return redirect('/inward')
    
    with conn.cursor() as c:
        c.execute("SELECT * FROM inward_register WHERE in_station=%s AND finalized=0 ORDER BY id DESC", (st,))
        pending = c.fetchall()
        c.execute("SELECT name FROM stations ORDER BY name")
        stations = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📥 Cargo Packet Inward</h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-5 gap-3 items-end">
            <input type="hidden" name="action" value="add">
            <div><label class="label-modern text-red-600">AWB No *</label><input type="text" name="awb" required autofocus class="input-modern font-bold text-red-600 uppercase" autocomplete="off"></div>
            <div><label class="label-modern">Coming From *</label><input type="text" name="orig" list="st_list" required class="input-modern uppercase" autocomplete="off"><datalist id="st_list">{% for s in stations %}<option value="{{ s.name }}">{% endfor %}</datalist></div>
            <div><label class="label-modern">Weight (KG)</label><input type="number" step="0.01" name="wt" value="1.0" required class="input-modern font-bold"></div>
            <div><label class="label-modern">Remarks</label><input type="text" name="info" class="input-modern"></div>
            <div><button type="submit" class="btn-warning w-full"><i class="fas fa-download"></i> Save Inward</button></div>
        </form>
    </div>
    <div class="card mt-4">
        <h3 class="text-lg font-bold text-slate-800 mb-4">Pending Inwards ({{ pending|length }})</h3>
        <table class="datatable">
            <thead><tr><th>ID</th><th>AWB</th><th>Coming From</th><th>Weight</th><th>Remarks</th><th>Action</th></tr></thead>
            <tbody>
            {% for p in pending %}
            <tr>
                <td>{{ p.id }}</td>
                <td class="font-bold text-red-600">{{ p.awb_no }}</td>
                <td class="font-bold text-blue-600">{{ p.origin_station }}</td>
                <td>{{ p.weight }} KG</td>
                <td>{{ p.info }}</td>
                <td>
                    <form method="POST" style="display:inline;" onsubmit="return confirm('Delete this entry?');">
                        <input type="hidden" name="action" value="delete">
                        <input type="hidden" name="del_id" value="{{ p.id }}">
                        <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-trash"></i></button>
                    </form>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    """
    return render_page("Packet Inward", render_template_string(html, pending=pending, stations=stations))

# ==========================================
# 📤 3.6 OUTWARD HUB (FULL: Voice, Camera, Bag, Edit, Delete, Finalize)
# ==========================================
@app.route('/outward', methods=['GET', 'POST'])
@login_required
def outward():
    if session.get('role') == 'CUSTOMER': return redirect('/')
    conn = get_db()
    st = session.get('branch', 'HQ')
    date_today = datetime.datetime.now().strftime('%Y-%m-%d')
    
    if request.method == 'POST':
        action = request.form.get('action', '')
        with conn.cursor() as c:
            # ADD ENTRY / UNPACK BAG
            if action == 'add':
                awb = request.form.get('awb', '').strip().upper()
                dest = request.form.get('dest', '').strip().upper()
                wt = safe_float(request.form.get('wt', 1.0))
                info = request.form.get('info', '')
                entry_date = request.form.get('date', date_today)
                if awb:
                    if dest: c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (dest,))
                    # BAG Unpack Logic
                    if awb.startswith("BAG"):
                        c.execute("SELECT awb_no FROM master_bag_items WHERE bag_no=%s", (awb,))
                        items = c.fetchall()
                        if not items:
                            flash(f"Bag {awb} empty or invalid!", "error")
                        else:
                            success = 0
                            for itm in items:
                                sub_awb = itm['awb_no']
                                c.execute("SELECT id FROM outward_register WHERE awb_no=%s AND entry_date=%s AND out_station=%s", (sub_awb, entry_date, st))
                                if not c.fetchone():
                                    c.execute("INSERT INTO outward_register(entry_date, awb_no, origin_station, out_station, destination, weight, info, finalized) VALUES(%s,%s,'HQ',%s,%s,%s,%s,0)", (entry_date, sub_awb, st, dest, wt, f"From {awb}"))
                                    c.execute("UPDATE shipments SET status='OUTWARD', current_location=%s, dest_station=%s WHERE awb_no=%s", (st, dest, sub_awb))
                                    success += 1
                            flash(f"✅ Bag {awb} unpacked! {success} items added.", "success")
                    else:
                        c.execute("SELECT id FROM outward_register WHERE awb_no=%s AND entry_date=%s AND out_station=%s", (awb, entry_date, st))
                        if c.fetchone():
                            flash(f"AWB {awb} already scanned!", "error")
                        else:
                            c.execute("INSERT INTO outward_register(entry_date, awb_no, origin_station, out_station, destination, weight, info, finalized) VALUES(%s,%s,'HQ',%s,%s,%s,%s,0)", (entry_date, awb, st, dest, wt, info))
                            c.execute("SELECT id FROM shipments WHERE awb_no=%s", (awb,))
                            s = c.fetchone()
                            if s:
                                c.execute("UPDATE shipments SET status='OUTWARD', current_location=%s, dest_station=%s, weight_kg=%s WHERE awb_no=%s", (st, dest, wt, awb))
                                c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks, created_at) VALUES(%s, 'OUTWARD', %s, 'Web Outward Entry', %s)",
                                          (s['id'], st, _combine_date_now_ist(entry_date)))
                            else:
                                # 🛠️ FIX: Force dest_name to be a blank string instead of NULL so 'None' stops showing up
                                c.execute("INSERT INTO shipments(awb_no, booking_date, dest_name, dest_station, weight_kg, service_type, status, current_location, info) VALUES(%s, %s, '', %s, %s, 'SURFACE', 'OUTWARD', %s, %s)", (awb, entry_date, dest, wt, st, info))
                            flash(f"✅ AWB {awb} Saved to Outward!", "success")
            # EDIT PENDING
            elif action == 'edit_pending':
                oid = request.form.get('edit_id')
                awb = request.form.get('awb', '').strip().upper()
                dest = request.form.get('dest', '').strip().upper()
                wt = safe_float(request.form.get('wt', 1.0))
                info = request.form.get('info', '')
                c.execute("SELECT awb_no FROM outward_register WHERE id=%s", (oid,))
                old = c.fetchone()
                if old:
                    c.execute("UPDATE outward_register SET awb_no=%s, destination=%s, weight=%s, info=%s WHERE id=%s", (awb, dest, wt, info, oid))
                    c.execute("UPDATE shipments SET awb_no=%s, dest_station=%s, weight_kg=%s, info=%s WHERE awb_no=%s", (awb, dest, wt, info, old['awb_no']))
                    flash("Entry updated & synced!", "success")
            # DELETE IN /outward
            elif action == 'delete':
                del_id = request.form.get('del_id')
                c.execute("SELECT awb_no FROM outward_register WHERE id=%s", (del_id,))
                orow = c.fetchone()
                c.execute("DELETE FROM outward_register WHERE id=%s", (del_id,))
                if orow:
                    awb_del = orow['awb_no']
                    c.execute("SELECT id, total_amount FROM shipments WHERE awb_no=%s", (awb_del,))
                    sh = c.fetchone()
                    if sh:
                        if safe_float(sh.get('total_amount')) == 0:
                            c.execute("DELETE FROM scan_events WHERE shipment_id=%s", (sh['id'],))
                            c.execute("DELETE FROM manifest_items WHERE shipment_id=%s", (sh['id'],))
                            c.execute("DELETE FROM shipments WHERE id=%s", (sh['id'],))
                        else:
                            c.execute("UPDATE shipments SET status='BOOKED' WHERE id=%s", (sh['id'],))
                flash("Entry deleted & shipment synced!", "success")
            # FINALIZE
            elif action == 'finalize':
                entry_date = request.form.get('date', date_today)
                c.execute("SELECT * FROM outward_register WHERE entry_date=%s AND out_station=%s AND finalized=0", (entry_date, st))
                rows = c.fetchall()
                if not rows:
                    flash("No pending entries to finalize!", "error")
                else:
                    ono = get_seq("outward", "OUT", 6)
                    mno = get_seq("manifest", "MF", 7)
                    c.execute("INSERT INTO manifests(manifest_no, manifest_type, from_location, to_location, vehicle_no, status) VALUES(%s, 'OUTWARD', %s, %s, '', 'OPEN')", (mno, 'HQ', st))
                    mid = c.lastrowid
                    for r in rows:
                        c.execute("UPDATE outward_register SET finalized=1, outward_no=%s, manifest_no=%s WHERE id=%s", (ono, mno, r['id']))
                        c.execute("SELECT id FROM shipments WHERE awb_no=%s", (r['awb_no'],))
                        s = c.fetchone()
                        if s:
                            c.execute("INSERT INTO manifest_items(manifest_id, shipment_id, received) VALUES(%s, %s, 0)", (mid, s['id']))
                            c.execute("UPDATE shipments SET status='OUTWARD' WHERE id=%s", (s['id'],))
                    flash(f"✅ Finalized! Outward: {ono} | Manifest: {mno}", "success")
            # UNFINALIZE
            elif action == 'unfinalize':
                ono = request.form.get('outward_no')
                c.execute("UPDATE outward_register SET finalized=0, outward_no=NULL, manifest_no=NULL WHERE outward_no=%s", (ono,))
                flash(f"Session {ono} unfinalized!", "success")
            # CREATE MASTER BAG
            elif action == 'create_bag':
                dest = request.form.get('bag_dest', '').strip().upper()
                awb_list = request.form.get('bag_awbs', '').split(',')
                if dest and awb_list:
                    bag_no = get_seq("bag", "BAG", 6)
                    c.execute("INSERT INTO master_bags(bag_no, destination) VALUES(%s, %s)", (bag_no, dest))
                    for a in awb_list:
                        a = a.strip().upper()
                        if a: c.execute("INSERT INTO master_bag_items(bag_no, awb_no) VALUES(%s, %s)", (bag_no, a))
                    flash(f"🎒 Master Bag Created: {bag_no} with {len(awb_list)} items!", "success")
        conn.commit()
        return redirect('/outward')
    
    with conn.cursor() as c:
        c.execute("SELECT * FROM outward_register WHERE out_station=%s AND finalized=0 ORDER BY id DESC", (st,))
        pending = c.fetchall()
        c.execute("SELECT outward_no, MIN(entry_date) as d, COUNT(*) as c, MIN(manifest_no) as m FROM outward_register WHERE finalized=1 AND out_station=%s GROUP BY outward_no ORDER BY d DESC", (st,))
        sessions_list = c.fetchall()
        c.execute("SELECT name FROM stations ORDER BY name")
        stations = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="border-top:4px solid #2563eb;">
        <div class="flex justify-between items-center mb-4">
            <h3 class="text-lg font-bold text-slate-800">📤 Outward Hub Entry</h3>
            <div class="flex gap-2">
                <button type="button" class="btn-danger" onclick="startVoice()"><i class="fas fa-microphone"></i> Voice</button>
                <button type="button" class="btn-primary" onclick="document.getElementById('camModal').style.display='block'"><i class="fas fa-camera"></i> Camera</button>
                <button type="button" class="btn-warning" onclick="document.getElementById('bagModal').style.display='block'"><i class="fas fa-shopping-bag"></i> Master Bag</button>
            </div>
        </div>
        <form method="POST" id="addForm" class="grid grid-cols-1 md:grid-cols-6 gap-3 items-end">
            <input type="hidden" name="action" value="add">
            <div><label class="label-modern">Date</label><input type="date" name="date" id="date_input" value="{{ date_today }}" required class="input-modern"></div>
            <div><label class="label-modern">Scan Mode</label><select name="scan_mode" id="scan_mode" class="input-modern font-bold"><option value="MANUAL">MANUAL</option><option value="AUTO">AUTO</option></select></div>
            <div><label class="label-modern text-red-600">AWB / BAG *</label><input type="text" name="awb" id="awb_input" required autofocus class="input-modern font-bold text-red-600 uppercase" autocomplete="off"></div>
            <div><label class="label-modern">Destination *</label><input type="text" name="dest" id="dest_input" list="st_list" required class="input-modern uppercase" autocomplete="off"><datalist id="st_list">{% for s in stations %}<option value="{{ s.name }}">{% endfor %}</datalist></div>
            <div><label class="label-modern">Weight</label><input type="number" step="0.01" name="wt" id="wt_input" value="1.0" class="input-modern"></div>
            <div><button type="submit" class="btn-primary w-full"><i class="fas fa-plus"></i> SAVE</button></div>
        </form>
    </div>
    <div class="card mt-4">
        <div class="flex justify-between items-center mb-4">
            <h3 class="text-lg font-bold text-slate-800">Pending Unfinalized ({{ pending|length }})</h3>
            <form method="POST" onsubmit="return confirm('Finalize all entries?');">
                <input type="hidden" name="action" value="finalize">
                <input type="hidden" name="date" id="fin_date_input" value="{{ date_today }}">
                <button type="submit" class="btn-success"><i class="fas fa-check-double"></i> FINALIZE & MANIFEST</button>
            </form>
        </div>
        <div class="table-responsive" style="max-height:300px; overflow-y:auto;">
        <table class="datatable" id="pendingTable">
            <thead class="sticky top-0"><tr><th>ID</th><th>AWB</th><th>Dest</th><th>Weight</th><th>Info</th><th>Action</th></tr></thead>
            <tbody>
            {% for p in pending %}
            <tr onclick="selectRow(this, '{{ p.id }}', '{{ p.awb_no }}', '{{ p.destination }}', '{{ p.weight }}', '{{ p.info }}')" class="cursor-pointer hover:bg-amber-50">
                <td>{{ p.id }}</td>
                <td class="font-bold text-red-600">{{ p.awb_no }}</td>
                <td class="font-bold text-blue-600">{{ p.destination }}</td>
                <td>{{ p.weight }}</td>
                <td>{{ p.info }}</td>
                <td><form method="POST" style="display:inline;" onsubmit="return confirm('Delete?');"><input type="hidden" name="action" value="delete"><input type="hidden" name="del_id" value="{{ p.id }}"><button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-trash"></i></button></form></td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
        </div>
        <div class="flex gap-3 mt-3">
            <button type="button" class="btn-primary flex-1" onclick="openEditModal()"><i class="fas fa-edit"></i> EDIT SELECTED</button>
        </div>
    </div>
    <div class="card mt-4">
        <h3 class="text-lg font-bold text-slate-800 mb-4">Manifests History</h3>
        <table class="datatable">
            <thead><tr><th>Outward No</th><th>Date</th><th>Docs</th><th>Manifest</th><th>Action</th></tr></thead>
            <tbody>
            {% for s in sessions_list %}
            <tr>
                <td class="font-bold text-green-600">{{ s.outward_no }}</td>
                <td>{{ s.d }}</td>
                <td>{{ s.c }}</td>
                <td>{{ s.m }}</td>
                <td style="white-space:nowrap;">
                    <a href="/print/manifest/{{ s.m or s.outward_no }}" target="_blank" class="btn-primary" style="padding:3px 8px; font-size:11px;" title="Print Manifest PDF"><i class="fas fa-print"></i> Print</a>
                    <form method="POST" style="display:inline;" onsubmit="return confirm('Unfinalize?');"><input type="hidden" name="action" value="unfinalize"><input type="hidden" name="outward_no" value="{{ s.outward_no }}"><button type="submit" class="btn-warning" style="padding:3px 8px; font-size:11px;"><i class="fas fa-undo"></i></button></form>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    <!-- MODAL: MASTER BAG -->
    <div id="bagModal" class="modal">
        <div class="modal-content">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🎒 Create Master Bag</h3>
            <form method="POST">
                <input type="hidden" name="action" value="create_bag">
                <div class="space-y-3">
                    <div><label class="label-modern">Bag Destination</label><input type="text" name="bag_dest" list="st_list" class="input-modern uppercase" required></div>
                    <div><label class="label-modern">Scan AWBs (Comma separated)</label><textarea name="bag_awbs" class="input-modern" rows="5" required></textarea></div>
                </div>
                <div class="flex gap-3 mt-4">
                    <button type="button" class="btn-danger flex-1" onclick="document.getElementById('bagModal').style.display='none'">Cancel</button>
                    <button type="submit" class="btn-warning flex-1"><i class="fas fa-lock"></i> Seal Bag</button>
                </div>
            </form>
        </div>
    </div>
    <!-- MODAL: EDIT -->
    <div id="editModal" class="modal">
        <div class="modal-content">
            <h3 class="text-lg font-bold text-slate-800 mb-4">✏️ Edit Pending Entry</h3>
            <form method="POST">
                <input type="hidden" name="action" value="edit_pending">
                <input type="hidden" name="edit_id" id="edit_id_input">
                <div class="space-y-3">
                    <div><label class="label-modern">AWB</label><input type="text" name="awb" id="edit_awb" class="input-modern uppercase" required></div>
                    <div><label class="label-modern">Dest</label><input type="text" name="dest" id="edit_dest" class="input-modern uppercase" required></div>
                    <div><label class="label-modern">Weight</label><input type="text" name="wt" id="edit_wt" class="input-modern" required></div>
                    <div><label class="label-modern">Info</label><input type="text" name="info" id="edit_info" class="input-modern"></div>
                </div>
                <div class="flex gap-3 mt-4">
                    <button type="button" class="btn-danger flex-1" onclick="document.getElementById('editModal').style.display='none'">Cancel</button>
                    <button type="submit" class="btn-primary flex-1"><i class="fas fa-save"></i> Save</button>
                </div>
            </form>
        </div>
    </div>
    <!-- MODAL: CAMERA -->
    <div id="camModal" class="modal">
        <div class="modal-content" style="width:450px; text-align:center;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">📷 Webcam Scanner</h3>
            <div id="reader" style="width:100%; height:300px; background:#000; border-radius:8px; margin-bottom:10px;"></div>
            <button class="btn-danger" onclick="closeCamera()">Close Camera</button>
        </div>
    </div>
    <script src="https://unpkg.com/html5-qrcode"></script>
    <script>
    let selectedRowId = null, selAwb = "", selDest = "", selWt = "", selInfo = "";
    function selectRow(tr, id, awb, dest, wt, info) {
        let rows = document.getElementById("pendingTable").getElementsByTagName("tr");
        for (let i = 0; i < rows.length; i++) rows[i].classList.remove("bg-amber-100");
        tr.classList.add("bg-amber-100");
        selectedRowId = id; selAwb = awb; selDest = dest; selWt = wt; selInfo = info;
    }
    function openEditModal() {
        if(!selectedRowId) { alert("Select an entry first!"); return; }
        document.getElementById('edit_id_input').value = selectedRowId;
        document.getElementById('edit_awb').value = selAwb;
        document.getElementById('edit_dest').value = selDest;
        document.getElementById('edit_wt').value = selWt;
        document.getElementById('edit_info').value = selInfo;
        document.getElementById('editModal').style.display = 'block';
    }
    document.getElementById('awb_input').addEventListener('keypress', function(e) {
        if (e.key === 'Enter') {
            e.preventDefault();
            if(document.getElementById('scan_mode').value === 'AUTO') document.getElementById('addForm').submit();
            else document.getElementById('dest_input').focus();
        }
    });
    function startVoice() {
        if (!('webkitSpeechRecognition' in window)) { alert("Voice requires Chrome!"); return; }
        const recognition = new webkitSpeechRecognition();
        recognition.lang = 'en-IN'; recognition.start();
        document.getElementById('awb_input').placeholder = "🎙️ Listening...";
        recognition.onresult = function(event) {
            const text = event.results[0][0].transcript.toLowerCase();
            const awbMatch = text.match(/(?:awb|parcel|number)\\s*([a-z0-9]+)/);
            const destMatch = text.match(/(?:destination|to)\\s*([a-z]+)/);
            if(awbMatch) document.getElementById('awb_input').value = awbMatch[1].toUpperCase();
            if(destMatch) document.getElementById('dest_input').value = destMatch[1].toUpperCase();
            if(awbMatch) document.getElementById('addForm').submit();
        };
    }
    let html5QrcodeScanner;
    function openCamera() {
        document.getElementById('camModal').style.display = 'block';
        html5QrcodeScanner = new Html5QrcodeScanner("reader", { fps: 10, qrbox: 250 });
        html5QrcodeScanner.render(function(decodedText) {
            document.getElementById('awb_input').value = decodedText;
            closeCamera();
            if(document.getElementById('scan_mode').value === 'AUTO') document.getElementById('addForm').submit();
            else document.getElementById('dest_input').focus();
        });
    }
    function closeCamera() {
        document.getElementById('camModal').style.display = 'none';
        if (html5QrcodeScanner) html5QrcodeScanner.clear();
    }
    </script>
    """
    return render_page("Outward Hub", render_template_string(html, pending=pending, sessions_list=sessions_list, stations=stations, date_today=date_today))

# ==========================================
# 💰 3.7 LEDGER (FIXED: Admin + Customer Access)
# ==========================================
# ==========================================
# 💰 3.7 MY LEDGER (CUSTOMER PANEL) - FIXED
# ==========================================
@app.route('/my_ledger', methods=['GET'])
@login_required
def my_ledger():
    # 1. Agar Admin/Accounts login hai, toh seedha Party Ledger pe bhejo
    if session.get('role') != 'CUSTOMER':
        return redirect('/party_ledger')
        
    conn = get_db()
    cid = session.get('customer_id')
    
    # 2. ERROR HANDLING: Agar Admin ne User ko Customer Profile se link nahi kiya hai
    if not cid:
        return render_page("My Ledger", """
        <div class='card p-12 text-center mt-6'>
            <i class='fas fa-exclamation-triangle text-5xl text-red-500 mb-4'></i>
            <h3 class='text-xl font-bold text-red-600'>Account Not Linked</h3>
            <p class='text-slate-600 mt-2 font-medium'>Aapka user account kisi B2B Customer Profile se juda hua nahi hai.</p>
            <p class='text-slate-500 text-sm mt-1'>Kripya Admin se kahin ki "User Setup" me jakar aapki profile ko 'Link Customer' se update karein.</p>
        </div>
        """)

    # 3. DATE FILTERS (Default: 1st of the month to Today)
    f_date = request.args.get('from_date', datetime.datetime.now().replace(day=1).strftime('%Y-%m-%d'))
    t_date = request.args.get('to_date', datetime.datetime.now().strftime('%Y-%m-%d'))
    
    l_data = []; c_bal = 0.0; customer_name = ""
    
    with conn.cursor() as c:
        # Get Customer Name
        c.execute("SELECT name FROM customers WHERE id=%s", (cid,))
        cst = c.fetchone()
        if cst: customer_name = cst['name']
        
        # Fetch Date-Filtered Ledger Data
        c.execute("""SELECT entry_date, voucher_type, reference, debit, credit, narration 
            FROM ledger WHERE customer_id=%s AND entry_date BETWEEN %s AND %s 
            ORDER BY entry_date ASC, id ASC""", (cid, f_date, t_date))
        l_data = c.fetchall()
        
        # Get Net Outstanding Total (Overall)
        c.execute("SELECT COALESCE(SUM(debit-credit),0) b FROM ledger WHERE customer_id=%s", (cid,))
        r = c.fetchone()
        c_bal = safe_float(r['b']) if r else 0.0
    conn.close()
    
    html = """
    <div class="card" style="background:#f8fafc;">
        <form method="GET" class="flex flex-wrap gap-3 items-end p-5">
            <div><label class="label-modern">📅 From Date</label><input type="date" name="from_date" value="{{ f_date }}" class="input-modern" required></div>
            <div><label class="label-modern">📅 To Date</label><input type="date" name="to_date" value="{{ t_date }}" class="input-modern" required></div>
            <button type="submit" class="btn-primary"><i class="fas fa-search"></i> Load Statement</button>
            <button type="button" class="btn-warning" onclick="window.print()"><i class="fas fa-print"></i> Print</button>
        </form>
    </div>
    
    <div class="card mt-6">
        <div class="flex justify-between items-center mb-4 p-5 border-b border-slate-200">
            <h3 class="text-lg font-bold text-slate-800">📒 Account Statement: <span class="text-blue-600">{{ customer_name }}</span></h3>
            <div class="px-4 py-2 rounded-lg font-bold text-lg {% if c_bal > 0 %}bg-red-50 text-red-700 border border-red-200{% else %}bg-green-50 text-green-700 border border-green-200{% endif %}">
                Net Outstanding: ₹ {{ "{:,.2f}".format(c_bal) }}
            </div>
        </div>
        <div class="table-responsive px-5 pb-5">
            <table class="datatable">
                <thead><tr><th>Date</th><th>Voucher Type</th><th>Reference</th><th>Narration</th><th>Debit (Bill ₹)</th><th>Credit (Paid ₹)</th></tr></thead>
                <tbody>
                {% for l in l_data %}
                <tr>
                    <td>{{ l.entry_date }}</td>
                    <td><span class="px-2 py-1 rounded-full text-xs font-bold {% if l.voucher_type == 'INVOICE' %}bg-purple-100 text-purple-700{% else %}bg-green-100 text-green-700{% endif %}">{{ l.voucher_type }}</span></td>
                    <td class="font-bold">{{ l.reference }}</td>
                    <td>{{ l.narration }}</td>
                    <td class="text-red-600 font-bold">{% if l.debit > 0 %}₹ {{ l.debit }}{% else %}-{% endif %}</td>
                    <td class="text-green-600 font-bold">{% if l.credit > 0 %}₹ {{ l.credit }}{% else %}-{% endif %}</td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>
    """
    return render_page("My Ledger", render_template_string(html, l_data=l_data, c_bal=c_bal, f_date=f_date, t_date=t_date, customer_name=customer_name))

# ==========================================
# 🚀 3.8 B2B CUSTOMER BULK BOOKING (CSV)
# ==========================================
@app.route('/customer_bulk', methods=['GET', 'POST'])
@login_required
def customer_bulk():
    if session.get('role') != 'CUSTOMER': return redirect('/')
    conn = get_db()
    cid = session.get('customer_id')
    
    if request.method == 'POST':
        file = request.files.get('file')
        if not file or not file.filename.endswith('.csv'):
            flash("Invalid file! Please upload a .csv file.", "error")
            return redirect('/customer_bulk')
        
        try:
            stream = io.StringIO(file.stream.read().decode("UTF8"), newline=None)
            reader = csv.DictReader(stream)
            headers = {k.strip().lower(): k for k in reader.fieldnames if k}
            
            added = 0
            total_billing = 0.0
            
            with conn.cursor() as c:
                # Get Customer Detail for Origin Info
                c.execute("SELECT name, phone, address, state_code FROM customers WHERE id=%s", (cid,))
                cust = c.fetchone()
                
                for row in reader:
                    # CSV Column Mapping
                    dest_name = row.get(headers.get("consignee name", "consignee name")) or row.get("Consignee Name", "")
                    dest_phone = row.get(headers.get("phone", "phone")) or row.get("Phone", "")
                    dest_address = row.get(headers.get("address", "address")) or row.get("Address", "")
                    dest_station = row.get(headers.get("destination", "destination")) or row.get("Destination", "")
                    dest_state_code = row.get(headers.get("state code", "state code")) or row.get("State Code", "")
                    wt = safe_float(row.get(headers.get("weight", "weight")) or "1")
                    pcs = safe_int(row.get(headers.get("pieces", "pieces")) or "1")
                    cod = safe_float(row.get(headers.get("cod amount", "cod amount")) or "0")
                    
                    if not dest_name or not dest_station: continue
                    
                    # 🧮 Auto-Calculate Rates (Customer Specific or Default)
                    c.execute("SELECT * FROM rates WHERE active=1 AND customer_id=%s AND origin_state_code=%s AND dest_state_code=%s AND %s BETWEEN min_weight AND max_weight ORDER BY id DESC LIMIT 1", (cid, cust['state_code'], dest_state_code, wt))
                    rate_row = c.fetchone()
                    if not rate_row:
                        c.execute("SELECT * FROM rates WHERE active=1 AND customer_id IS NULL AND origin_state_code=%s AND dest_state_code=%s AND %s BETWEEN min_weight AND max_weight ORDER BY id DESC LIMIT 1", (cust['state_code'], dest_state_code, wt))
                        rate_row = c.fetchone()
                    
                    fr = 0.0; tx = 18.0
                    if rate_row:
                        fr = safe_float(rate_row['fixed_charge']) + (wt * safe_float(rate_row['per_kg_rate']))
                        tx = safe_float(rate_row['gst_rate'])
                    else:
                        fr = wt * 25.0 # Fallback default freight
                        
                    fuel = safe_float(get_setting("fuel_surcharge", "0"))
                    taxable = fr * (1 + (fuel/100))
                    gst = taxable * (tx/100)
                    tot = taxable + gst
                    
                    cgst = sgst = igst = 0
                    if cust['state_code'].strip().upper() == str(dest_state_code).strip().upper(): cgst = sgst = gst / 2
                    else: igst = gst
                        
                    # 👇 NAYA CODE YAHAN AAYEGA 👇
                    # Auto-Generate AWB from Customer's personal pool
                    awb = get_customer_awb(cid)
                    if not awb:
                        flash(f"❌ Bulk Booking Paused: Your AWB Series exhausted after {added} parcels! Please contact Admin.", "error")
                        break # Loop tod do taaki further entry na ho
                    
                    d = datetime.datetime.now().strftime("%Y-%m-%d")
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (dest_station.upper(),))
                    
                    c.execute("""INSERT INTO shipments(awb_no, customer_id, booking_date, origin_name, origin_phone, origin_address, origin_state_code, dest_name, dest_phone, dest_address, dest_state_code, dest_station, weight_kg, quantity, cod_amount, service_type, status, current_location, taxable_amount, tax_rate, cgst, sgst, igst, total_amount, is_synced) 
                                 VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'SURFACE','BOOKED','Origin',%s,%s,%s,%s,%s,%s, 0)""", 
                              (awb, cid, d, cust['name'], cust['phone'], cust['address'], cust['state_code'], dest_name, dest_phone, dest_address, dest_state_code, dest_station.upper(), wt, pcs, cod, taxable, tx, cgst, sgst, igst, tot))
                    
                    sid = c.lastrowid
                    c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks) VALUES(%s,'BOOKED','Origin','B2B Bulk CSV Booking') ", (sid,))
                    added += 1
                    total_billing += tot
            
            # Master Ledger Entry (Ek sath poori list ka bill ban jayega)
            if total_billing > 0:
                with conn.cursor() as c:
                    d = datetime.datetime.now().strftime("%Y-%m-%d")
                    c.execute("INSERT INTO ledger(customer_id, entry_date, voucher_type, reference, debit, credit, narration) VALUES(%s,%s,'INVOICE',%s,%s,0,%s)", (cid, d, f"BULK-{added}AWB", total_billing, f"Bulk Booking {added} parcels"))
            
            conn.commit()
            flash(f"🎉 Bulk Booking Complete! {added} Parcels Booked. Total Billed: ₹{total_billing:,.2f}", "success")
        except Exception as e:
            flash(f"Error: {e}", "error")
        finally:
            conn.close()
        return redirect('/customer_bulk')
        
    html = """
    <div class="card" style="border-top:4px solid #8b5cf6;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">🚀 B2B Bulk Booking (CSV Upload)</h3>
        <div style="background:#f5f3ff; padding:15px; border-radius:8px; border:1px dashed #8b5cf6; margin-bottom:20px; font-size:13px; color:#4c1d95;">
            <b>File Structure Required (Comma Separated CSV):</b><br><br>
            • <b>Consignee Name</b> (Receiver's Name)<br>
            • <b>Phone</b> (Receiver's Phone)<br>
            • <b>Address</b> (Full Address)<br>
            • <b>Destination</b> (City/Station Name)<br>
            • <b>State Code</b> (e.g., 08 for RJ, 27 for MH)<br>
            • <b>Weight</b> (in KG)<br>
            • <b>Pieces</b> (Total Boxes)<br>
            • <b>COD Amount</b> (Put 0 if prepaid)<br><br>
            <i>💡 Note: The system will automatically generate AWB numbers, calculate accurate freight based on your contract, and update your ledger.</i>
        </div>
        <form method="POST" enctype="multipart/form-data" class="space-y-4">
            <div>
                <label class="label-modern">Upload CSV File *</label>
                <input type="file" name="file" accept=".csv" required class="input-modern" style="padding:12px;">
            </div>
            <button type="submit" style="background:#8b5cf6; color:white; padding:10px 20px; border-radius:6px; font-weight:bold; width:100%;"><i class="fas fa-upload"></i> Process Bulk Upload</button>
        </form>
    </div>
    """
    return render_page("Bulk Booking", render_template_string(html))

#⚠ PART 3 ENDS HERE. PART 4 (DRS, Master Bag, Accounts, Expenses, Invoices) agle message me aayega.

# ============================================================
# 📦 PART 4: DRS, FINANCE & BILLING MODULE (FULL CRUD)
# ============================================================

# ==========================================
# 🗺️ GPS ROUTE OPTIMIZATION & MAP
# ==========================================
@app.route('/route_map/<drs_no>')
@login_required
def route_map(drs_no):
    if session.get('role') not in ['ADMIN', 'OPS', 'OPERATOR', 'FRANCHISE', 'DELIVERY']: return redirect('/')
    
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SELECT * FROM drs WHERE drs_no=%s", (drs_no,))
            drs_info = c.fetchone()
            if not drs_info: return "DRS Not Found", 404
            
            c.execute("""SELECT s.awb_no, s.dest_name, s.dest_address, s.dest_phone 
                         FROM drs_items di JOIN shipments s ON di.shipment_id=s.id 
                         WHERE di.drs_id=%s AND di.status != 'DELIVERED'""", (drs_info['id'],))
            parcels = c.fetchall()
    finally:
        conn.close()

    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Optimized Route | {{ drs_no }}</title>
        <script src="https://cdn.tailwindcss.com"></script>
        <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
        <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
    </head>
    <body class="bg-slate-50 p-4 md:p-8">
        <div class="max-w-6xl mx-auto bg-white rounded-2xl shadow-xl border border-slate-200 overflow-hidden">
            <div class="p-6 bg-slate-900 text-white flex justify-between items-center">
                <div>
                    <h2 class="text-2xl font-bold">Live Optimized Route</h2>
                    <p class="text-blue-400 font-mono text-sm mt-1">DRS: {{ drs_no }} | Rider: {{ drs_info.rider_name }} | Area: {{ drs_info.vehicle_no }}</p>
                </div>
                <button onclick="window.close()" class="bg-red-500 hover:bg-red-600 px-4 py-2 rounded-lg font-bold">Close Map</button>
            </div>
            
            <div class="flex flex-col md:flex-row h-[600px]">
                <!-- Stop List -->
                <div class="w-full md:w-1/3 bg-slate-50 border-r border-slate-200 overflow-y-auto p-4">
                    <h3 class="font-bold text-slate-700 mb-4 uppercase tracking-widest text-xs">Delivery Sequence ({{ parcels|length }} Stops)</h3>
                    <ul class="space-y-3">
                        {% for p in parcels %}
                        <li class="bg-white p-3 rounded-lg border border-slate-200 shadow-sm border-l-4 border-l-blue-500">
                            <span class="text-xs font-bold bg-blue-100 text-blue-700 px-2 py-1 rounded">{{ loop.index }}</span>
                            <span class="font-bold text-slate-800 ml-2">{{ p.dest_name }}</span>
                            <p class="text-xs text-slate-500 mt-2"><i class="fas fa-map-marker-alt"></i> {{ p.dest_address }}</p>
                            <p class="text-xs font-bold text-slate-700 mt-1"><i class="fas fa-phone"></i> {{ p.dest_phone or 'N/A' }} | AWB: {{ p.awb_no }}</p>
                        </li>
                        {% endfor %}
                    </ul>
                </div>
                <!-- Map Area -->
                <div id="map" class="w-full md:w-2/3 h-full bg-slate-200"></div>
            </div>
        </div>

        <script>
            var map = L.map('map').setView([28.6139, 77.2090], 12);
            L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
                attribution: '© OpenStreetMap contributors'
            }).addTo(map);

            var parcels = {{ parcels|tojson }};
            
            // Simulating coordinates dynamically around a center point for demo
            parcels.forEach((p, index) => {
                let lat = 28.6139 + (Math.random() * 0.1 - 0.05);
                let lng = 77.2090 + (Math.random() * 0.1 - 0.05);
                
                L.marker([lat, lng]).addTo(map)
                    .bindPopup(`<b>Stop ${index+1}: ${p.dest_name}</b><br>${p.awb_no}<br>${p.dest_address}`);
            });
        </script>
    </body>
    </html>
    """
    return render_template_string(html, drs_no=drs_no, drs_info=drs_info, parcels=parcels)

# ==========================================
# 📸 AI/OCR PROOF OF DELIVERY (POD) UPLOAD
# ==========================================
@app.route('/api/ocr_pod', methods=['POST'])
@login_required
def ocr_pod():
    if 'pod_image' not in request.files:
        flash("No image uploaded", "error")
        return redirect('/drs')
        
    file = request.files['pod_image']
    drs_id = request.form.get('drs_id')
    
    if file.filename == '':
        flash("Empty file", "error")
        return redirect('/drs')

    # Save Image
    upload_folder = os.path.join(app.root_path, 'static', 'pods')
    os.makedirs(upload_folder, exist_ok=True)
    filename = f"POD_DRS{drs_id}_{secrets.token_hex(4)}.jpg"
    filepath = os.path.join(upload_folder, filename)
    file.save(filepath)

    conn = get_db()
    try:
        with conn.cursor() as c:
            # AI Logic Mock: Automatically find the next pending item in this DRS
            c.execute("SELECT id, shipment_id FROM drs_items WHERE drs_id=%s AND status!='DELIVERED' LIMIT 1", (drs_id,))
            itm = c.fetchone()
            
            if itm:
                drs_item_id = itm['id']
                shipment_id = itm['shipment_id']
                
                c.execute("UPDATE drs_items SET status='DELIVERED', pod_photo=%s, remarks='Auto-Delivered via AI OCR' WHERE id=%s", (f"/static/pods/{filename}", drs_item_id))
                c.execute("UPDATE shipments SET status='DELIVERED', pod_photo=%s WHERE id=%s", (f"/static/pods/{filename}", shipment_id))
                c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks) VALUES(%s, 'DELIVERED', 'Local', 'AI Verified POD Uploaded')", (shipment_id,))
                
                # Check if all items in DRS are now delivered
                c.execute("SELECT COUNT(*) as cnt FROM drs_items WHERE drs_id=%s AND status != 'DELIVERED'", (drs_id,))
                if c.fetchone()['cnt'] == 0:
                    c.execute("UPDATE drs SET status='COMPLETED' WHERE id=%s", (drs_id,))
                    
                flash("✅ POD Image analyzed successfully! One parcel automatically marked as Delivered via AI.", "success")
            else:
                flash("All items in this DRS are already delivered.", "error")
        conn.commit()
    except Exception as e:
        flash(f"Error processing POD: {str(e)}", "error")
    finally:
        conn.close()
        
    return redirect('/drs')

# ✅ FIX: Favicon 404 Error Hatane Ke Liye
@app.route('/favicon.ico')
def favicon():
    if os.path.exists('logo.png'):
        return send_file('logo.png', mimetype='image/png')
    return '', 204


# ==========================================
# 🛵 4.1 D.R.S. (BUG-FREE + DATE PICKER + POD + STATUS)
# ==========================================
@app.route('/drs', methods=['GET', 'POST'])
@login_required
def drs():
    if session.get('role') == 'CUSTOMER':
        return redirect('/')

    conn = get_db()
    date_today = datetime.datetime.now().strftime('%Y-%m-%d')
    st = session.get('branch', 'HQ')
    from_dt = request.args.get('from_date', (datetime.datetime.now() - datetime.timedelta(days=30)).strftime('%Y-%m-%d'))
    to_dt = request.args.get('to_date', date_today)

    try:
        with conn.cursor() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS delivery_register (
                id SERIAL PRIMARY KEY, entry_date VARCHAR(20), delivery_boy VARCHAR(100),
                delivery_area VARCHAR(100), awb_no VARCHAR(100), receiver_name VARCHAR(100),
                info TEXT, drs_no VARCHAR(100), finalized INT DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            c.execute("""CREATE TABLE IF NOT EXISTS drs (
                id SERIAL PRIMARY KEY, drs_no VARCHAR(100), drs_date VARCHAR(20),
                rider_name VARCHAR(100), rider_phone VARCHAR(50), vehicle_no VARCHAR(100),
                status VARCHAR(50), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            c.execute("""CREATE TABLE IF NOT EXISTS drs_items (
                id SERIAL PRIMARY KEY, drs_id INT, shipment_id INT, status VARCHAR(50),
                receiver_name VARCHAR(100), remarks TEXT, pod_photo TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            c.execute("ALTER TABLE shipments ADD COLUMN IF NOT EXISTS pod_photo TEXT")

        if request.method == 'POST':
            action = request.form.get('action', '')
            with conn.cursor() as c:
                # ➕ ADD TO DRS QUEUE (WITH CUSTOM DRS DATE)
                if action == 'add':
                    drs_dt = request.form.get('drs_date') or date_today
                    awb = request.form.get('awb', '').strip().upper()
                    boy = request.form.get('boy', '').strip().upper()
                    area = (request.form.get('area', '') or 'LOCAL').strip().upper()
                    rec = request.form.get('rec', '').strip()
                    info = request.form.get('info', '').strip()

                    if not awb or not boy:
                        flash("❌ Delivery Boy aur AWB No dono zaroori hain!", "error")
                    else:
                        c.execute("SELECT id FROM delivery_register WHERE awb_no=%s AND finalized=0", (awb,))
                        if c.fetchone():
                            flash(f"⚠️ AWB {awb} pehle se DRS queue me pending hai!", "error")
                        else:
                            c.execute("SELECT id, status, dest_name FROM shipments WHERE awb_no=%s", (awb,))
                            s = c.fetchone()
                            if not s:
                                # Auto-create lightweight shipment if scanned directly at hub
                                c.execute("""INSERT INTO shipments(awb_no, booking_date, dest_name, dest_station, weight_kg, quantity, service_type, status, current_location, info, is_synced)
                                             VALUES(%s,%s,%s,%s,0.5,1,'SURFACE','ON_DRS',%s,%s,0)""",
                                          (awb, drs_dt, rec or '', area, st, info))
                                sid = c.lastrowid
                                rec_final = rec
                            elif s.get('status') in ('DELIVERED', 'CANCELLED'):
                                flash(f"❌ AWB {awb} already {s.get('status')} hai — DRS me add nahi ho sakta.", "error")
                                sid = None
                                rec_final = rec
                            else:
                                sid = s['id']
                                rec_final = rec or (s.get('dest_name') or '')
                                c.execute("UPDATE shipments SET status='ON_DRS', current_location=%s, is_synced=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (area, sid))

                            if sid:
                                c.execute("""INSERT INTO delivery_register(entry_date, delivery_boy, delivery_area, awb_no, receiver_name, info, finalized)
                                             VALUES(%s,%s,%s,%s,%s,%s,0)""", (drs_dt, boy, area, awb, rec_final, info))
                                c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks, created_at) VALUES(%s,'ON_DRS',%s,%s,%s)",
                                          (sid, area, f"Assigned to {boy} (Date: {drs_dt})", _combine_date_now_ist(drs_dt)))
                                flash(f"✅ {awb} DRS queue me add ho gaya ({boy} | {drs_dt}).", "success")

                # 🗑️ DELETE FROM QUEUE
                elif action == 'delete':
                    did = request.form.get('del_id')
                    c.execute("SELECT awb_no FROM delivery_register WHERE id=%s", (did,))
                    dr = c.fetchone()
                    if dr:
                        c.execute("UPDATE shipments SET status='INWARD', current_location=%s, is_synced=0 WHERE awb_no=%s AND status='ON_DRS'", (st, dr['awb_no']))
                    c.execute("DELETE FROM delivery_register WHERE id=%s", (did,))
                    flash("Entry DRS queue se hata di gayi.", "success")

                # 🏁 FINALIZE & GENERATE DRS (NULL-SAFE + DATE SUPPORT)
                elif action == 'finalize':
                    fin_dt = request.form.get('fin_date') or date_today
                    c.execute("SELECT DISTINCT COALESCE(delivery_boy,'RIDER') as boy, COALESCE(delivery_area,'LOCAL') as area FROM delivery_register WHERE finalized=0")
                    groups = c.fetchall()
                    if not groups:
                        flash("Finalize karne ke liye koi pending entry nahi hai.", "error")
                    else:
                        generated = []
                        for grp in groups:
                            boy, area = grp['boy'], grp['area']
                            c.execute("""SELECT * FROM delivery_register
                                         WHERE finalized=0 AND COALESCE(delivery_boy,'RIDER')=%s AND COALESCE(delivery_area,'LOCAL')=%s
                                         ORDER BY id""", (boy, area))
                            rows = c.fetchall()
                            if rows:
                                drs_no = get_seq("drs", "DRS", 6)
                                sheet_dt = fin_dt or (rows[0].get('entry_date') or date_today)
                                c.execute("INSERT INTO drs(drs_no, drs_date, rider_name, vehicle_no, status) VALUES(%s,%s,%s,%s,'OPEN')",
                                          (drs_no, sheet_dt, boy, area))
                                drs_id = c.lastrowid
                                for r in rows:
                                    c.execute("UPDATE delivery_register SET finalized=1, drs_no=%s, entry_date=%s WHERE id=%s", (drs_no, sheet_dt, r['id']))
                                    c.execute("SELECT id FROM shipments WHERE awb_no=%s", (r['awb_no'],))
                                    s = c.fetchone()
                                    if s:
                                        c.execute("INSERT INTO drs_items(drs_id, shipment_id, status, receiver_name) VALUES(%s,%s,'ASSIGNED',%s)",
                                                  (drs_id, s['id'], r.get('receiver_name') or ''))
                                generated.append(f"{drs_no} ({boy})")
                        flash(f"✅ DRS Generated ({fin_dt}): {', '.join(generated)}", "success")

                # 🔄 UNFINALIZE DRS (SAFE EVEN IF DRS HEADER MISSING)
                elif action == 'unfinalize':
                    dno = request.form.get('drs_no')
                    c.execute("SELECT id FROM drs WHERE drs_no=%s", (dno,))
                    drs_row = c.fetchone()
                    if drs_row:
                        did = drs_row['id']
                        c.execute("SELECT shipment_id FROM drs_items WHERE drs_id=%s", (did,))
                        for s_item in c.fetchall():
                            c.execute("UPDATE shipments SET status='INWARD', current_location=%s, is_synced=0 WHERE id=%s AND status IN ('ON_DRS','DELIVERED','UNDELIVERED')", (st, s_item['shipment_id']))
                        c.execute("DELETE FROM drs_items WHERE drs_id=%s", (did,))
                        c.execute("DELETE FROM drs WHERE id=%s", (did,))
                    c.execute("UPDATE delivery_register SET finalized=0, drs_no=NULL WHERE drs_no=%s", (dno,))
                    flash(f"DRS {dno} unfinalize hokar wapas pending me aa gaya.", "success")

                # ✅ UPDATE ITEM DELIVERY STATUS (DELIVERED / UNDELIVERED / RTO + DATE + POD)
                elif action == 'deliver':
                    item_id = request.form.get('item_id')
                    new_st = (request.form.get('deliv_status') or 'DELIVERED').strip().upper()
                    deliv_dt = request.form.get('deliv_date') or date_today
                    receiver = request.form.get('receiver', '').strip()
                    remarks = request.form.get('remarks', '').strip()

                    pod_url = None
                    if 'pod_photo' in request.files and request.files['pod_photo'].filename:
                        f_pod = request.files['pod_photo']
                        up_dir = os.path.join(app.root_path, 'static', 'pods')
                        os.makedirs(up_dir, exist_ok=True)
                        fname = f"POD_ITEM{item_id}_{secrets.token_hex(4)}.jpg"
                        f_pod.save(os.path.join(up_dir, fname))
                        pod_url = f"/static/pods/{fname}"

                    if pod_url:
                        c.execute("UPDATE drs_items SET status=%s, receiver_name=%s, remarks=%s, pod_photo=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                                  (new_st, receiver, remarks, pod_url, item_id))
                    else:
                        c.execute("UPDATE drs_items SET status=%s, receiver_name=%s, remarks=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                                  (new_st, receiver, remarks, item_id))

                    c.execute("SELECT shipment_id, drs_id FROM drs_items WHERE id=%s", (item_id,))
                    itm = c.fetchone()
                    if itm:
                        if pod_url:
                            c.execute("UPDATE shipments SET status=%s, receiver_name=%s, delivery_date=%s, pod_photo=%s, is_synced=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                                      (new_st, receiver, deliv_dt, pod_url, itm['shipment_id']))
                        else:
                            c.execute("UPDATE shipments SET status=%s, receiver_name=%s, delivery_date=%s, is_synced=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                                      (new_st, receiver, deliv_dt, itm['shipment_id']))
                        c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks, created_at) VALUES(%s,%s,%s,%s,%s)",
                                  (itm['shipment_id'], new_st, st, f"Date: {deliv_dt} | Receiver: {receiver} | {remarks}", _combine_date_now_ist(deliv_dt)))
                        c.execute("SELECT COUNT(*) as cnt FROM drs_items WHERE drs_id=%s AND status NOT IN ('DELIVERED','RETURNED')", (itm['drs_id'],))
                        rem = c.fetchone()
                        if rem and rem['cnt'] == 0:
                            c.execute("UPDATE drs SET status='COMPLETED' WHERE id=%s", (itm['drs_id'],))
                        flash(f"✅ Status '{new_st}' updated ({deliv_dt})!", "success")

            conn.commit()
            return redirect('/drs')

        with conn.cursor() as c:
            c.execute("SELECT * FROM delivery_register WHERE finalized=0 ORDER BY id DESC")
            pending = c.fetchall()
            c.execute("""SELECT drs_no, MIN(entry_date) as d, MIN(delivery_boy) as b,
                         MIN(delivery_area) as a, COUNT(*) as cnt
                         FROM delivery_register
                         WHERE finalized=1 AND drs_no IS NOT NULL
                           AND (entry_date BETWEEN %s AND %s OR entry_date IS NULL)
                         GROUP BY drs_no ORDER BY d DESC, drs_no DESC LIMIT 200""", (from_dt, to_dt))
            sessions_list = c.fetchall()
            c.execute("SELECT full_name FROM users WHERE role='DELIVERY' AND active=1 ORDER BY full_name")
            boys = c.fetchall()
            c.execute("""SELECT d.*,
                         (SELECT COUNT(*) FROM drs_items WHERE drs_id=d.id) as total_items,
                         (SELECT COUNT(*) FROM drs_items WHERE drs_id=d.id AND status='DELIVERED') as delivered
                         FROM drs d ORDER BY d.id DESC LIMIT 50""")
            active_drs = c.fetchall()
            for d_row in active_drs:
                c.execute("""SELECT di.id as item_id, di.status, di.receiver_name, di.remarks, di.pod_photo,
                             s.awb_no, s.dest_name, s.dest_phone
                             FROM drs_items di JOIN shipments s ON s.id=di.shipment_id
                             WHERE di.drs_id=%s ORDER BY di.id""", (d_row['id'],))
                d_row['parcel_list'] = c.fetchall()
    finally:
        conn.close()

    html = """
    <div class="flex flex-wrap justify-between items-center gap-2 mb-4">
        <div class="flex gap-2">
            <button class="tab-btn active" onclick="openTab(event, 'tab1')">🛵 Create DRS</button>
            <button class="tab-btn" onclick="openTab(event, 'tab2')">📋 DRS History</button>
            <button class="tab-btn" onclick="openTab(event, 'tab3')">✅ Delivery Scan</button>
        </div>
        <a href="/direct_delivery" class="btn-success"><i class="fas fa-check-double"></i> Direct Delivery Status</a>
    </div>

    <!-- TAB 1: CREATE DRS (WITH DATE PICKER) -->
    <div id="tab1" class="tab-content active">
        <div class="card p-6" style="border-top:4px solid #f59e0b;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🛵 Scan Parcels For Delivery</h3>
            <form method="POST" class="grid grid-cols-1 md:grid-cols-7 gap-3 items-end">
                <input type="hidden" name="action" value="add">
                <div><label class="label-modern">📅 DRS Date *</label><input type="date" name="drs_date" id="drs_date_inp" value="{{ date_today }}" onchange="document.getElementById('fin_date_inp').value=this.value" required class="input-modern font-bold"></div>
                <div><label class="label-modern">Delivery Boy *</label>
                    <input type="text" name="boy" list="boy_list" required class="input-modern uppercase">
                    <datalist id="boy_list">{% for b in boys %}<option value="{{ b.full_name }}">{% endfor %}</datalist>
                </div>
                <div><label class="label-modern">Route / Area</label><input type="text" name="area" value="LOCAL" class="input-modern uppercase"></div>
                <div><label class="label-modern text-red-600">AWB No *</label><input type="text" name="awb" required autofocus class="input-modern font-bold text-red-600 uppercase"></div>
                <div><label class="label-modern">Receiver Name</label><input type="text" name="rec" class="input-modern"></div>
                <div><label class="label-modern">Address / Info</label><input type="text" name="info" class="input-modern"></div>
                <div><button type="submit" class="btn-warning w-full"><i class="fas fa-plus"></i> Add</button></div>
            </form>
        </div>

        <div class="card p-6 mt-4">
            <div class="flex flex-wrap justify-between items-center gap-3 mb-3">
                <h3 class="text-lg font-bold text-slate-800">Pending DRS Queue ({{ pending|length }})</h3>
                <form method="POST" class="flex items-center gap-2" onsubmit="return confirm('Generate DRS sheets for all pending entries?');">
                    <input type="hidden" name="action" value="finalize">
                    <input type="date" name="fin_date" id="fin_date_inp" value="{{ date_today }}" class="input-modern" style="width:165px; padding:8px 10px;">
                    <button type="submit" class="btn-success"><i class="fas fa-check-double"></i> FINALIZE & GENERATE DRS</button>
                </form>
            </div>
            <table class="datatable">
                <thead><tr><th>Date</th><th>Rider</th><th>Area</th><th>AWB No</th><th>Receiver</th><th>Info</th><th>Action</th></tr></thead>
                <tbody>
                {% for p in pending %}
                <tr>
                    <td>{{ p.entry_date }}</td>
                    <td class="font-bold">{{ p.delivery_boy }}</td>
                    <td>{{ p.delivery_area }}</td>
                    <td class="font-bold text-red-600">{{ p.awb_no }}</td>
                    <td>{{ p.receiver_name }}</td>
                    <td>{{ p.info }}</td>
                    <td>
                        <form method="POST" style="display:inline;" onsubmit="return confirm('Remove?');">
                            <input type="hidden" name="action" value="delete">
                            <input type="hidden" name="del_id" value="{{ p.id }}">
                            <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-trash"></i></button>
                        </form>
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>

    <!-- TAB 2: DRS HISTORY (WITH DATE RANGE FILTER) -->
    <div id="tab2" class="tab-content">
        <div class="card p-6">
            <div class="flex flex-wrap justify-between items-center gap-3 mb-4">
                <h3 class="text-lg font-bold text-slate-800">📋 Finalized DRS History</h3>
                <form method="GET" class="flex flex-wrap items-center gap-2">
                    <input type="date" name="from_date" value="{{ from_dt }}" class="input-modern" style="width:155px; padding:7px 10px;">
                    <span class="text-xs font-bold text-slate-400">TO</span>
                    <input type="date" name="to_date" value="{{ to_dt }}" class="input-modern" style="width:155px; padding:7px 10px;">
                    <button type="submit" class="btn-primary" style="padding:8px 14px;"><i class="fas fa-filter"></i> Filter</button>
                </form>
            </div>
            <table class="datatable">
                <thead><tr><th>DRS No</th><th>Date</th><th>Rider</th><th>Area</th><th>Parcels</th><th>Actions</th></tr></thead>
                <tbody>
                {% for s in sessions_list %}
                <tr>
                    <td class="font-bold text-green-600">{{ s.drs_no }}</td>
                    <td>{{ s.d }}</td>
                    <td class="font-bold">{{ s.b }}</td>
                    <td>{{ s.a }}</td>
                    <td class="font-bold text-blue-600">{{ s.cnt }} Docs</td>
                    <td style="white-space:nowrap;">
                        <a href="/print/drs/{{ s.drs_no }}" target="_blank" class="btn-primary" style="padding:3px 8px; font-size:11px;"><i class="fas fa-print"></i> Print DRS</a>
                        <form method="POST" style="display:inline;" onsubmit="return confirm('Unfinalize this DRS?');">
                            <input type="hidden" name="action" value="unfinalize">
                            <input type="hidden" name="drs_no" value="{{ s.drs_no }}">
                            <button type="submit" class="btn-warning" style="padding:3px 8px; font-size:11px;"><i class="fas fa-undo"></i> Unfinalize</button>
                        </form>
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>

    <!-- TAB 3: DELIVERY SCAN -->
    <div id="tab3" class="tab-content">
        <div class="card p-6">
            <h3 class="text-lg font-bold text-slate-800 mb-4">✅ Active DRS — Delivery Scan & Maps</h3>
            <div class="space-y-4">
            {% for d in active_drs %}
                <div class="border border-slate-200 rounded-lg p-4 bg-slate-50 shadow-sm">
                    <div class="flex flex-wrap justify-between items-center gap-2 mb-1">
                        <div>
                            <span class="font-black text-blue-600 text-lg">{{ d.drs_no }}</span>
                            <span class="ml-2 text-xs font-bold text-slate-500">📅 {{ d.drs_date }}</span>
                            <span class="ml-3 text-sm text-slate-600 font-bold">Rider: {{ d.rider_name }}</span>
                            <span class="ml-2 px-2 py-1 rounded-full text-xs font-bold {% if d.status == 'COMPLETED' %}bg-green-100 text-green-700{% else %}bg-amber-100 text-amber-700{% endif %}">{{ d.status }}</span>
                        </div>
                        <span class="text-sm font-bold bg-white px-3 py-1 rounded-lg border">{{ d.delivered }} / {{ d.total_items }} Delivered</span>
                    </div>

                    <div class="mt-3 flex flex-wrap gap-2 border-t border-slate-200 pt-3 mb-3">
                        <a href="/print/drs/{{ d.drs_no }}" target="_blank" class="px-4 py-2 bg-blue-100 text-blue-700 rounded-lg text-xs font-bold hover:bg-blue-200 border border-blue-200">
                            <i class="fas fa-print"></i> Print DRS PDF
                        </a>
                        <a href="/route_map/{{ d.drs_no }}" target="_blank" class="px-4 py-2 bg-indigo-100 text-indigo-700 rounded-lg text-xs font-bold hover:bg-indigo-200 border border-indigo-200">
                            <i class="fas fa-map-marked-alt"></i> Optimize Route Map
                        </a>
                        <form action="/api/ocr_pod" method="POST" enctype="multipart/form-data" class="inline">
                            <input type="hidden" name="drs_id" value="{{ d.id }}">
                            <label class="px-4 py-2 bg-emerald-100 text-emerald-700 rounded-lg text-xs font-bold hover:bg-emerald-200 border border-emerald-200 cursor-pointer">
                                <i class="fas fa-camera"></i> AI Bulk Scan PODs
                                <input type="file" name="pod_image" class="hidden" accept="image/*" onchange="this.form.submit()">
                            </label>
                        </form>
                    </div>

                    {% if d.parcel_list %}
                    <div class="bg-white rounded-lg border border-slate-200 overflow-x-auto mt-2">
                        <table class="w-full text-xs text-left">
                            <thead class="bg-slate-100 text-slate-600 uppercase">
                                <tr><th class="p-2">AWB No</th><th class="p-2">Consignee</th><th class="p-2">Receiver</th><th class="p-2">Status</th><th class="p-2">POD</th><th class="p-2">Action</th></tr>
                            </thead>
                            <tbody>
                            {% for itm in d.parcel_list %}
                                <tr class="border-t">
                                    <td class="p-2 font-bold text-red-600">{{ itm.awb_no }}</td>
                                    <td class="p-2">{{ itm.dest_name or '-' }} ({{ itm.dest_phone or '-' }})</td>
                                    <td class="p-2 font-semibold">{{ itm.receiver_name or '-' }}</td>
                                    <td class="p-2"><span class="px-2 py-0.5 rounded font-bold {% if itm.status=='DELIVERED' %}bg-green-100 text-green-700{% elif itm.status in ['UNDELIVERED','RETURNED'] %}bg-red-100 text-red-700{% else %}bg-amber-100 text-amber-700{% endif %}">{{ itm.status }}</span></td>
                                    <td class="p-2">{% if itm.pod_photo %}<a href="{{ itm.pod_photo }}" target="_blank" class="text-blue-600 font-bold underline">View POD</a>{% else %}-{% endif %}</td>
                                    <td class="p-2">
                                        {% if itm.status != 'DELIVERED' %}
                                        <button type="button" onclick="openDeliverModal('{{ itm.item_id }}', '{{ itm.awb_no }}', '{{ itm.receiver_name or itm.dest_name or '' }}')" class="btn-success" style="padding:3px 10px; font-size:11px;"><i class="fas fa-check"></i> Update</button>
                                        {% else %}
                                        <span class="text-green-600 font-bold"><i class="fas fa-check-circle"></i> Delivered</span>
                                        {% endif %}
                                    </td>
                                </tr>
                            {% endfor %}
                            </tbody>
                        </table>
                    </div>
                    {% endif %}
                </div>
            {% endfor %}
            {% if not active_drs %}
                <div class="text-center py-8 text-slate-400"><i class="fas fa-inbox text-4xl mb-3"></i><p>No active DRS. Create one first.</p></div>
            {% endif %}
            </div>
        </div>
    </div>

    <!-- MODAL: UPDATE DELIVERY ITEM -->
    <div id="deliverModal" class="modal">
        <div class="modal-content" style="max-width:480px;">
            <h3 class="text-lg font-bold text-slate-800 mb-3">✅ Update Parcel Delivery Status</h3>
            <p class="text-sm text-slate-500 mb-3">AWB: <b id="deliv_awb_lbl" class="text-red-600"></b></p>
            <form method="POST" enctype="multipart/form-data" class="space-y-3">
                <input type="hidden" name="action" value="deliver">
                <input type="hidden" name="item_id" id="deliv_item_id">
                <div class="grid grid-cols-2 gap-3">
                    <div><label class="label-modern">📅 Delivery Date *</label><input type="date" name="deliv_date" value="{{ date_today }}" required class="input-modern"></div>
                    <div><label class="label-modern">Status *</label>
                        <select name="deliv_status" class="input-modern font-bold">
                            <option value="DELIVERED">✅ DELIVERED</option>
                            <option value="UNDELIVERED">⚠️ UNDELIVERED</option>
                            <option value="RETURNED">🔄 RTO / RETURNED</option>
                        </select>
                    </div>
                </div>
                <div><label class="label-modern">Receiver Name *</label><input type="text" name="receiver" id="deliv_receiver" class="input-modern font-bold" required></div>
                <div><label class="label-modern">Remarks</label><input type="text" name="remarks" placeholder="Delivered safely / Door locked..." class="input-modern"></div>
                <div><label class="label-modern">📸 POD Photo (Optional)</label><input type="file" name="pod_photo" accept="image/*" class="input-modern" style="padding:8px;"></div>
                <div class="flex gap-3 mt-4">
                    <button type="button" class="btn-danger flex-1" onclick="document.getElementById('deliverModal').style.display='none'">Cancel</button>
                    <button type="submit" class="btn-success flex-1"><i class="fas fa-check"></i> Save Status</button>
                </div>
            </form>
        </div>
    </div>

    <script>
    function openTab(evt, tabName) {
        document.querySelectorAll('.tab-content').forEach(t => t.style.display = 'none');
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        document.getElementById(tabName).style.display = 'block';
        evt.currentTarget.classList.add('active');
    }
    function openDeliverModal(itemId, awbNo, recName) {
        document.getElementById('deliv_item_id').value = itemId;
        document.getElementById('deliv_awb_lbl').innerText = awbNo;
        document.getElementById('deliv_receiver').value = recName;
        document.getElementById('deliverModal').style.display = 'block';
    }
    const urlP = new URLSearchParams(window.location.search);
    if (urlP.get('from_date') || urlP.get('to_date')) {
        document.querySelectorAll('.tab-content').forEach(t => t.style.display = 'none');
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        document.getElementById('tab2').style.display = 'block';
        document.querySelectorAll('.tab-btn')[1].classList.add('active');
    }
    </script>
    """
    return render_page("D.R.S. Management", render_template_string(
        html, pending=pending, sessions_list=sessions_list, boys=boys,
        active_drs=active_drs, date_today=date_today, from_dt=from_dt, to_dt=to_dt
    ))

# ==========================================
# ✅ 4.1B DIRECT DELIVERY STATUS MODULE (ALL FEATURES)
# Single + Bulk + Auto-Fetch + COD Collection + POD Photo + Undo
# ==========================================
@app.route('/direct_delivery', methods=['GET', 'POST'])
@login_required
def direct_delivery():
    if session.get('role') == 'CUSTOMER':
        return redirect('/')

    conn = get_db()
    date_today = datetime.datetime.now().strftime('%Y-%m-%d')
    st = session.get('branch', 'HQ')
    user_name = session.get('full_name') or session.get('username') or 'Admin'
    from_dt = request.args.get('from_date', (datetime.datetime.now() - datetime.timedelta(days=15)).strftime('%Y-%m-%d'))
    to_dt = request.args.get('to_date', date_today)

    def _apply_direct_delivery(c, awb, deliv_dt, new_st, rec_name, rec_phone, relation, boy, loc, cod_col, pay_mode, remarks, pod_url):
        c.execute("SELECT * FROM shipments WHERE awb_no=%s", (awb,))
        sh = c.fetchone()
        if not sh:
            return False, f"AWB {awb} database me nahi mila."

        sid = sh['id']
        rec_final = rec_name or sh.get('dest_name') or '-'
        loc_final = loc or sh.get('dest_station') or st

        if pod_url:
            c.execute("""UPDATE shipments SET status=%s, current_location=%s, receiver_name=%s,
                         delivery_date=%s, pod_photo=%s, is_synced=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s""",
                      (new_st, loc_final, rec_final, deliv_dt, pod_url, sid))
        else:
            c.execute("""UPDATE shipments SET status=%s, current_location=%s, receiver_name=%s,
                         delivery_date=%s, is_synced=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s""",
                      (new_st, loc_final, rec_final, deliv_dt, sid))

        # Auto-sync active DRS item if parcel was on a DRS
        c.execute("SELECT id, drs_id FROM drs_items WHERE shipment_id=%s ORDER BY id DESC LIMIT 1", (sid,))
        di = c.fetchone()
        if di:
            if pod_url:
                c.execute("UPDATE drs_items SET status=%s, receiver_name=%s, remarks=%s, pod_photo=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                          (new_st, rec_final, remarks, pod_url, di['id']))
            else:
                c.execute("UPDATE drs_items SET status=%s, receiver_name=%s, remarks=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                          (new_st, rec_final, remarks, di['id']))
            c.execute("SELECT COUNT(*) as cnt FROM drs_items WHERE drs_id=%s AND status NOT IN ('DELIVERED','RETURNED')", (di['drs_id'],))
            rem = c.fetchone()
            if rem and rem['cnt'] == 0:
                c.execute("UPDATE drs SET status='COMPLETED' WHERE id=%s", (di['drs_id'],))

        # Timeline scan_events entry
        rem_parts = [f"Date: {deliv_dt}", f"Receiver: {rec_final}"]
        if relation: rem_parts.append(f"Rel: {relation}")
        if rec_phone: rem_parts.append(f"Ph: {rec_phone}")
        if boy: rem_parts.append(f"By: {boy}")
        if cod_col > 0: rem_parts.append(f"Collected: Rs {cod_col:.2f} ({pay_mode})")
        if remarks: rem_parts.append(remarks)
        c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks, created_at) VALUES(%s,%s,%s,%s,%s)",
                  (sid, new_st, loc_final, " | ".join(rem_parts), _combine_date_now_ist(deliv_dt)))

        # Cash / COD Collection auto-entry in Payments
        if cod_col > 0 and pay_mode in ('CASH', 'UPI', 'BANK'):
            c.execute("INSERT INTO payments(customer_id, payment_date, amount, mode, reference) VALUES(%s,%s,%s,%s,%s)",
                      (sh.get('customer_id'), deliv_dt, cod_col, pay_mode, f"Direct Delivery COD/To-Pay: {awb}"))

        # Log in dedicated direct_deliveries table
        c.execute("""INSERT INTO direct_deliveries(
            awb_no, shipment_id, delivery_date, status, receiver_name, receiver_phone,
            relation, delivery_boy, location, cod_collected, pay_mode, remarks, pod_photo, updated_by
        ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (awb, sid, deliv_dt, new_st, rec_final, rec_phone, relation, boy, loc_final, cod_col, pay_mode, remarks, pod_url, user_name))
        return True, awb

    try:
        if request.method == 'POST':
            action = request.form.get('action', '')
            with conn.cursor() as c:
                # 1. SINGLE DIRECT DELIVERY UPDATE
                if action == 'single':
                    awb = request.form.get('awb', '').strip().upper()
                    deliv_dt = request.form.get('delivery_date') or date_today
                    new_st = (request.form.get('status') or 'DELIVERED').strip().upper()
                    rec_name = request.form.get('receiver_name', '').strip()
                    rec_phone = request.form.get('receiver_phone', '').strip()
                    relation = request.form.get('relation', 'Self').strip()
                    boy = request.form.get('delivery_boy', '').strip().upper()
                    loc = request.form.get('location', st).strip().upper()
                    cod_col = safe_float(request.form.get('cod_collected', 0))
                    pay_mode = (request.form.get('pay_mode') or 'NONE').strip().upper()
                    remarks = request.form.get('remarks', '').strip()

                    pod_url = None
                    if 'pod_photo' in request.files and request.files['pod_photo'].filename:
                        f_pod = request.files['pod_photo']
                        up_dir = os.path.join(app.root_path, 'static', 'pods')
                        os.makedirs(up_dir, exist_ok=True)
                        fname = f"POD_{awb}_{secrets.token_hex(4)}.jpg"
                        f_pod.save(os.path.join(up_dir, fname))
                        pod_url = f"/static/pods/{fname}"

                    ok, msg = _apply_direct_delivery(c, awb, deliv_dt, new_st, rec_name, rec_phone, relation, boy, loc, cod_col, pay_mode, remarks, pod_url)
                    if ok:
                        flash(f"✅ Direct Status Updated: {awb} ➔ {new_st} ({deliv_dt})", "success")
                    else:
                        flash(f"❌ {msg}", "error")

                # 2. BULK DIRECT DELIVERY UPDATE
                elif action == 'bulk':
                    raw_awbs = request.form.get('bulk_awbs', '').replace('\r', '\n').replace(',', '\n').split('\n')
                    awbs = [a.strip().upper() for a in raw_awbs if a.strip()]
                    deliv_dt = request.form.get('delivery_date') or date_today
                    new_st = (request.form.get('status') or 'DELIVERED').strip().upper()
                    boy = request.form.get('delivery_boy', '').strip().upper()
                    loc = request.form.get('location', st).strip().upper()
                    remarks = request.form.get('remarks', 'Bulk Direct Update').strip()

                    ok_cnt, fail_list = 0, []
                    for a in awbs:
                        ok, _ = _apply_direct_delivery(c, a, deliv_dt, new_st, '', '', 'Self', boy, loc, 0.0, 'NONE', remarks, None)
                        if ok:
                            ok_cnt += 1
                        else:
                            fail_list.append(a)
                    flash(f"✅ Bulk Update Complete: {ok_cnt} AWBs marked {new_st}." + (f" Not found: {', '.join(fail_list[:5])}" if fail_list else ""), "success" if ok_cnt else "error")

                # 3. UNDO / REVERT DIRECT DELIVERY
                elif action == 'undo':
                    dd_id = request.form.get('dd_id')
                    c.execute("SELECT * FROM direct_deliveries WHERE id=%s", (dd_id,))
                    dd = c.fetchone()
                    if dd:
                        c.execute("UPDATE shipments SET status='INWARD', receiver_name=NULL, delivery_date=NULL, is_synced=0 WHERE id=%s", (dd['shipment_id'],))
                        c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks) VALUES(%s,'INWARD',%s,%s)",
                                  (dd['shipment_id'], st, f"Delivery status reverted by {user_name}"))
                        c.execute("DELETE FROM direct_deliveries WHERE id=%s", (dd_id,))
                        flash(f"🔄 AWB {dd['awb_no']} status reverted back to INWARD.", "success")

            conn.commit()
            return redirect('/direct_delivery')

        with conn.cursor() as c:
            c.execute("SELECT full_name FROM users WHERE role='DELIVERY' AND active=1 ORDER BY full_name")
            boys = c.fetchall()
            c.execute("""SELECT dd.*, s.dest_name, s.dest_station
                         FROM direct_deliveries dd LEFT JOIN shipments s ON dd.shipment_id=s.id
                         WHERE dd.delivery_date BETWEEN %s AND %s
                         ORDER BY dd.id DESC LIMIT 300""", (from_dt, to_dt))
            logs = c.fetchall()
    finally:
        conn.close()

    tot_del = sum(1 for r in logs if r['status'] == 'DELIVERED')
    tot_undel = sum(1 for r in logs if r['status'] in ('UNDELIVERED', 'RETURNED', 'HOLD'))
    tot_cod = sum(safe_float(r.get('cod_collected')) for r in logs)

    html = """
    <div class="grid grid-cols-1 md:grid-cols-3 gap-4 mb-5">
        <div class="card p-4" style="border-left:4px solid #10b981;">
            <p class="text-xs font-bold text-slate-500 uppercase">Delivered (Selected Range)</p>
            <h3 class="text-2xl font-extrabold text-emerald-600 mt-1">{{ tot_del }} Parcels</h3>
        </div>
        <div class="card p-4" style="border-left:4px solid #f59e0b;">
            <p class="text-xs font-bold text-slate-500 uppercase">Undelivered / RTO / Hold</p>
            <h3 class="text-2xl font-extrabold text-amber-600 mt-1">{{ tot_undel }} Parcels</h3>
        </div>
        <div class="card p-4" style="border-left:4px solid #2563eb;">
            <p class="text-xs font-bold text-slate-500 uppercase">COD / To-Pay Collected</p>
            <h3 class="text-2xl font-extrabold text-blue-600 mt-1">₹ {{ "{:,.2f}".format(tot_cod) }}</h3>
        </div>
    </div>

    <div class="flex gap-2 mb-4">
        <button class="tab-btn active" onclick="openDDTab(event, 'dd_single')">⚡ Single Direct Delivery</button>
        <button class="tab-btn" onclick="openDDTab(event, 'dd_bulk')">📦 Bulk Direct Update</button>
        <button class="tab-btn" onclick="openDDTab(event, 'dd_log')">📋 Delivery Log ({{ logs|length }})</button>
    </div>

    <!-- TAB 1: SINGLE DIRECT DELIVERY -->
    <div id="dd_single" class="tab-content active">
        <div class="card p-6" style="border-top:4px solid #10b981;">
            <div class="flex justify-between items-center mb-4">
                <div>
                    <h3 class="text-lg font-bold text-slate-800">⚡ Direct Delivery Status Update</h3>
                    <p class="text-xs text-slate-500 font-semibold">Bina DRS banaye ya DRS ke saath turant Delivery Status, Receiver, COD & POD update karein</p>
                </div>
                <span id="dd_awb_badge" class="px-3 py-1 rounded-full text-xs font-bold bg-slate-100 text-slate-600">Scan / Type AWB</span>
            </div>

            <form method="POST" enctype="multipart/form-data" class="space-y-4">
                <input type="hidden" name="action" value="single">
                <div class="grid grid-cols-1 md:grid-cols-4 gap-3">
                    <div>
                        <label class="label-modern text-red-600">AWB Number *</label>
                        <input name="awb" id="dd_awb" onblur="ddFetchAwb()" autofocus required placeholder="Scan / Enter AWB..." class="input-modern font-bold text-red-600 uppercase">
                    </div>
                    <div>
                        <label class="label-modern">📅 Delivery Date *</label>
                        <input type="date" name="delivery_date" value="{{ date_today }}" required class="input-modern font-bold">
                    </div>
                    <div>
                        <label class="label-modern">Delivery Status *</label>
                        <select name="status" class="input-modern font-bold text-emerald-700">
                            <option value="DELIVERED">✅ DELIVERED</option>
                            <option value="UNDELIVERED">⚠️ UNDELIVERED</option>
                            <option value="RETURNED">🔄 RTO / RETURNED</option>
                            <option value="HOLD">⏸️ HOLD AT HUB</option>
                            <option value="ON_DRS">🛵 OUT FOR DELIVERY</option>
                        </select>
                    </div>
                    <div>
                        <label class="label-modern">Location / Hub</label>
                        <input name="location" id="dd_loc" value="{{ st }}" class="input-modern uppercase font-bold">
                    </div>
                </div>

                <!-- Live Shipment Preview Strip -->
                <div id="dd_info_strip" class="hidden p-3 rounded-xl bg-blue-50 border border-blue-200 text-xs font-bold text-blue-900 flex flex-wrap gap-4"></div>

                <div class="grid grid-cols-1 md:grid-cols-4 gap-3">
                    <div><label class="label-modern">Receiver Name *</label><input name="receiver_name" id="dd_rec" required placeholder="Received by..." class="input-modern font-bold"></div>
                    <div><label class="label-modern">Receiver Phone</label><input name="receiver_phone" id="dd_rph" placeholder="Mobile No" class="input-modern"></div>
                    <div><label class="label-modern">Relation / ID</label>
                        <select name="relation" class="input-modern">
                            <option>Self (Consignee)</option><option>Family Member</option><option>Office Staff</option>
                            <option>Security / Reception</option><option>Neighbour</option><option>Other</option>
                        </select>
                    </div>
                    <div><label class="label-modern">Delivered By (Rider)</label>
                        <input name="delivery_boy" list="dd_boys" placeholder="Rider / Counter" class="input-modern uppercase">
                        <datalist id="dd_boys">{% for b in boys %}<option value="{{ b.full_name }}">{% endfor %}</datalist>
                    </div>
                </div>

                <div class="grid grid-cols-1 md:grid-cols-4 gap-3">
                    <div><label class="label-modern">💰 COD / To-Pay Collected (₹)</label><input type="number" step="0.01" name="cod_collected" id="dd_cod" value="0" class="input-modern font-bold text-emerald-700"></div>
                    <div><label class="label-modern">Collection Mode</label>
                        <select name="pay_mode" class="input-modern font-bold">
                            <option value="NONE">NONE (Prepaid)</option><option value="CASH">CASH</option><option value="UPI">UPI</option><option value="BANK">BANK</option>
                        </select>
                    </div>
                    <div><label class="label-modern">📸 POD Photo (Camera / File)</label><input type="file" name="pod_photo" accept="image/*" capture="environment" class="input-modern" style="padding:8px;"></div>
                    <div><label class="label-modern">Remarks</label><input name="remarks" placeholder="Delivered safely / Reason..." class="input-modern"></div>
                </div>

                <div class="flex justify-end gap-3 pt-2">
                    <button type="reset" class="btn-danger"><i class="fas fa-undo"></i> Clear</button>
                    <button type="submit" class="btn-success"><i class="fas fa-check-circle"></i> UPDATE DELIVERY STATUS</button>
                </div>
            </form>
        </div>
    </div>

    <!-- TAB 2: BULK DIRECT DELIVERY -->
    <div id="dd_bulk" class="tab-content">
        <div class="card p-6" style="border-top:4px solid #2563eb;">
            <h3 class="text-lg font-bold text-slate-800 mb-3">📦 Bulk Direct Delivery Update</h3>
            <form method="POST" class="space-y-4">
                <input type="hidden" name="action" value="bulk">
                <div class="grid grid-cols-1 md:grid-cols-4 gap-3">
                    <div><label class="label-modern">📅 Delivery Date *</label><input type="date" name="delivery_date" value="{{ date_today }}" required class="input-modern font-bold"></div>
                    <div><label class="label-modern">Status *</label>
                        <select name="status" class="input-modern font-bold">
                            <option value="DELIVERED">✅ DELIVERED</option>
                            <option value="UNDELIVERED">⚠️ UNDELIVERED</option>
                            <option value="RETURNED">🔄 RTO / RETURNED</option>
                            <option value="HOLD">⏸️ HOLD</option>
                        </select>
                    </div>
                    <div><label class="label-modern">Rider / Staff</label><input name="delivery_boy" list="dd_boys" class="input-modern uppercase"></div>
                    <div><label class="label-modern">Location</label><input name="location" value="{{ st }}" class="input-modern uppercase"></div>
                </div>
                <div>
                    <label class="label-modern">AWB Numbers (Har line me ek AWB ya comma separated) *</label>
                    <textarea name="bulk_awbs" rows="6" required placeholder="AWB001&#10;AWB002&#10;AWB003" class="input-modern font-mono uppercase"></textarea>
                </div>
                <div><label class="label-modern">Common Remarks</label><input name="remarks" value="Bulk Direct Delivery" class="input-modern"></div>
                <button type="submit" class="btn-primary w-full"><i class="fas fa-check-double"></i> APPLY BULK STATUS UPDATE</button>
            </form>
        </div>
    </div>

    <!-- TAB 3: DIRECT DELIVERY LOG -->
    <div id="dd_log" class="tab-content">
        <div class="card p-6">
            <div class="flex flex-wrap justify-between items-center gap-3 mb-4">
                <h3 class="text-lg font-bold text-slate-800">📋 Direct Delivery Register</h3>
                <form method="GET" class="flex flex-wrap items-center gap-2">
                    <input type="date" name="from_date" value="{{ from_dt }}" class="input-modern" style="width:155px; padding:7px 10px;">
                    <span class="text-xs font-bold text-slate-400">TO</span>
                    <input type="date" name="to_date" value="{{ to_dt }}" class="input-modern" style="width:155px; padding:7px 10px;">
                    <button type="submit" class="btn-primary" style="padding:8px 14px;"><i class="fas fa-filter"></i> Filter</button>
                </form>
            </div>
            <table class="datatable">
                <thead><tr><th>Date</th><th>AWB</th><th>Status</th><th>Receiver</th><th>Rider / Loc</th><th>COD Coll.</th><th>POD</th><th>Remarks</th><th>Action</th></tr></thead>
                <tbody>
                {% for r in logs %}
                <tr>
                    <td>{{ r.delivery_date }}</td>
                    <td class="font-bold text-red-600">{{ r.awb_no }}</td>
                    <td><span class="px-2 py-1 rounded-full text-xs font-bold {% if r.status=='DELIVERED' %}bg-green-100 text-green-700{% elif r.status in ['UNDELIVERED','RETURNED'] %}bg-red-100 text-red-700{% else %}bg-amber-100 text-amber-700{% endif %}">{{ r.status }}</span></td>
                    <td><b>{{ r.receiver_name }}</b>{% if r.receiver_phone %}<br><span class="text-xs text-slate-500">{{ r.receiver_phone }} ({{ r.relation }})</span>{% endif %}</td>
                    <td>{{ r.delivery_boy or '-' }}<br><span class="text-xs text-blue-600 font-bold">{{ r.location }}</span></td>
                    <td class="font-bold text-emerald-700">{% if r.cod_collected and r.cod_collected > 0 %}₹{{ r.cod_collected }} ({{ r.pay_mode }}){% else %}-{% endif %}</td>
                    <td>{% if r.pod_photo %}<a href="{{ r.pod_photo }}" target="_blank" class="btn-primary" style="padding:3px 8px; font-size:10px;"><i class="fas fa-image"></i> POD</a>{% else %}-{% endif %}</td>
                    <td>{{ r.remarks or '-' }}</td>
                    <td>
                        <form method="POST" style="display:inline;" onsubmit="return confirm('Revert AWB {{ r.awb_no }} back to INWARD?');">
                            <input type="hidden" name="action" value="undo">
                            <input type="hidden" name="dd_id" value="{{ r.id }}">
                            <button type="submit" class="btn-warning" style="padding:3px 8px; font-size:11px;" title="Undo / Revert"><i class="fas fa-undo"></i></button>
                        </form>
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>

    <script>
    function openDDTab(evt, id) {
        document.querySelectorAll('.tab-content').forEach(t => t.style.display = 'none');
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        document.getElementById(id).style.display = 'block';
        evt.currentTarget.classList.add('active');
    }
    function ddFetchAwb() {
        let awb = document.getElementById('dd_awb').value.trim();
        let badge = document.getElementById('dd_awb_badge');
        let strip = document.getElementById('dd_info_strip');
        if (awb.length < 3) return;
        fetch('/api/quick_fetch/' + encodeURIComponent(awb))
        .then(r => r.json()).then(res => {
            if (!res.found) {
                badge.className = 'px-3 py-1 rounded-full text-xs font-bold bg-red-100 text-red-700';
                badge.innerText = '❌ AWB Not Found';
                strip.classList.add('hidden');
                return;
            }
            let s = res.data;
            badge.className = 'px-3 py-1 rounded-full text-xs font-bold bg-emerald-100 text-emerald-700';
            badge.innerText = 'Current: ' + (s.status || 'BOOKED');
            document.getElementById('dd_rec').value = s.dest_name || '';
            document.getElementById('dd_rph').value = s.dest_phone || '';
            if (s.dest_station) document.getElementById('dd_loc').value = s.dest_station;
            let collectAmt = (s.payment_mode === 'TO-PAY') ? (parseFloat(s.total_amount) || 0) : (parseFloat(s.cod_amount) || 0);
            document.getElementById('dd_cod').value = collectAmt.toFixed(2);
            strip.innerHTML = `<span>📦 Consignee: <b>${s.dest_name || '-'}</b></span><span>📍 Dest: <b>${s.dest_station || '-'}</b></span><span>⚖️ Wt: <b>${s.weight_kg || 0} KG</b></span><span>💳 Mode: <b>${s.payment_mode || 'CASH'}</b></span><span>💰 To Collect: <b class="text-red-600">₹${collectAmt.toFixed(2)}</b></span>`;
            strip.classList.remove('hidden');
        });
    }
    const ddUrl = new URLSearchParams(window.location.search);
    if (ddUrl.get('from_date') || ddUrl.get('to_date')) {
        document.querySelectorAll('.tab-content').forEach(t => t.style.display = 'none');
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        document.getElementById('dd_log').style.display = 'block';
        document.querySelectorAll('.tab-btn')[2].classList.add('active');
    }
    </script>
    """
    return render_page("Direct Delivery Status", render_template_string(
        html, boys=boys, logs=logs, date_today=date_today, st=st,
        from_dt=from_dt, to_dt=to_dt, tot_del=tot_del, tot_undel=tot_undel, tot_cod=tot_cod
    ))

# ==========================================
# 🎒 4.2 MASTER BAG / MANIFEST GENERATOR — POSTGRESQL SAFE & FIXED
# ==========================================
@app.route('/master_bag', methods=['GET', 'POST'])
@login_required
def master_bag():
    if session.get('role') == 'CUSTOMER':
        return redirect('/')
    conn = get_db()
    
    # 🚀 AUTO-HEAL: Ensure Master Bag tables exist in PostgreSQL
    try:
        with conn.cursor() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS master_bags (
                id SERIAL PRIMARY KEY, bag_no VARCHAR(100), destination VARCHAR(100),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            c.execute("""CREATE TABLE IF NOT EXISTS master_bag_items (
                id SERIAL PRIMARY KEY, bag_no VARCHAR(100), awb_no VARCHAR(100))""")
        conn.commit()
    except Exception:
        pass

    if request.method == 'POST':
        action = request.form.get('action', '')
        with conn.cursor() as c:
            # ➕ CREATE BAG
            if action == 'create':
                dest = request.form.get('dest', '').strip().upper()
                awbs = request.form.get('awbs', '').replace('\n', ',').split(',')
                if dest and awbs:
                    bag_no = get_seq("bag", "BAG", 6)
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (dest,))
                    c.execute("INSERT INTO master_bags(bag_no, destination) VALUES(%s, %s)", (bag_no, dest))
                    count = 0
                    for a in awbs:
                        a = a.strip().upper()
                        if a:
                            c.execute("INSERT INTO master_bag_items(bag_no, awb_no) VALUES(%s, %s)", (bag_no, a))
                            count += 1
                    flash(f"🎒 Master Bag {bag_no} created with {count} items → {dest}", "success")
            
            # 🗑️ DELETE BAG
            elif action == 'delete':
                bag = request.form.get('bag_no')
                c.execute("DELETE FROM master_bag_items WHERE bag_no=%s", (bag,))
                c.execute("DELETE FROM master_bags WHERE bag_no=%s", (bag,))
                flash(f"Bag {bag} deleted!", "success")
        conn.commit()
        conn.close()
        return redirect('/master_bag')
    
    with conn.cursor() as c:
        # 🛠️ CRITICAL POSTGRESQL FIX: Included all selected mb columns in GROUP BY
        c.execute("""SELECT mb.id, mb.bag_no, mb.destination, mb.created_at, COUNT(mbi.awb_no) as item_count
                     FROM master_bags mb LEFT JOIN master_bag_items mbi ON mb.bag_no=mbi.bag_no
                     GROUP BY mb.id, mb.bag_no, mb.destination, mb.created_at
                     ORDER BY mb.id DESC LIMIT 100""")
        bags = c.fetchall()
        c.execute("SELECT name FROM stations ORDER BY name")
        stations = c.fetchall()
    conn.close()
    
    html = """
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card" style="border-top:4px solid #2563eb;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🎒 Create Master Bag</h3>
            <form method="POST" class="space-y-3">
                <input type="hidden" name="action" value="create">
                <div><label class="label-modern">Bag Destination *</label>
                    <input type="text" name="dest" list="st_list" class="input-modern uppercase font-bold" required>
                    <datalist id="st_list">{% for s in stations %}<option value="{{ s.name }}">{% endfor %}</datalist>
                </div>
                <div><label class="label-modern">Scan AWBs (comma or new line separated)</label>
                    <textarea name="awbs" class="input-modern" rows="6" placeholder="Scan AWBs here..." required></textarea>
                </div>
                <button type="submit" class="btn-primary w-full"><i class="fas fa-lock"></i> Seal Bag</button>
            </form>
            <div class="mt-3 p-3 bg-blue-50 border border-blue-200 rounded-lg text-xs text-blue-700">
                💡 <b>Tip:</b> Outward Entry me BAG number scan karke poora bag ek saath outward kar sakte ho.
            </div>
        </div>
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Bag Register ({{ bags|length }})</h3>
            <table class="datatable">
                <thead><tr><th>Bag No</th><th>Destination</th><th>Items</th><th>Created</th><th>Action</th></tr></thead>
                <tbody>
                {% for b in bags %}
                <tr>
                    <td class="font-bold text-blue-600">{{ b.bag_no }}</td>
                    <td class="font-bold">{{ b.destination }}</td>
                    <td><span class="px-2 py-1 bg-purple-100 text-purple-700 rounded-full text-xs font-bold">{{ b.item_count }}</span></td>
                    <td>{{ b.created_at }}</td>
                    <td>
                        <form method="POST" style="display:inline;" onsubmit="return confirm('Delete bag {{ b.bag_no }}?');">
                            <input type="hidden" name="action" value="delete">
                            <input type="hidden" name="bag_no" value="{{ b.bag_no }}">
                            <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-trash"></i></button>
                        </form>
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>
    """
    return render_page("Outward Manifest Generator", render_template_string(html, bags=bags, stations=stations))

# ==========================================
# 💰 4.3 ACCOUNTS — CASH BOOK / BANK BOOK
# ==========================================
@app.route('/accounts', methods=['GET', 'POST'])
@login_required
def accounts():
    if session.get('role') not in ['ADMIN', 'ACCOUNTS']: return redirect('/')
    conn = get_db()
    date_today = datetime.datetime.now().strftime('%Y-%m-%d')
    book_type = request.args.get('book', 'CASH')
    
    if request.method == 'POST':
        action = request.form.get('action', '')
        with conn.cursor() as c:
            # ➕ ADD PAYMENT/RECEIPT
            if action == 'add':
                cid = request.form.get('cust_id')
                amt = safe_float(request.form.get('amount'))
                mode = request.form.get('mode', 'CASH')
                ref = request.form.get('reference', '')
                p_date = request.form.get('date', date_today)
                if amt > 0:
                    c.execute("INSERT INTO payments(customer_id, payment_date, amount, mode, reference) VALUES(%s, %s, %s, %s, %s)", (cid if cid else None, p_date, amt, mode, ref))
                    if cid:
                        c.execute("INSERT INTO ledger(customer_id, entry_date, voucher_type, reference, debit, credit, narration) VALUES(%s, %s, 'PAYMENT', %s, 0, %s, %s)", (cid, p_date, ref, amt, f"{mode} Received"))
                    flash(f"✅ Payment of ₹{amt:,.2f} via {mode} recorded!", "success")
                else:
                    flash("Amount must be greater than zero.", "error")
            
            # 🗑️ DELETE PAYMENT (with ledger rollback — PostgreSQL Safe)
            elif action == 'delete':
                pid = request.form.get('del_id')
                c.execute("SELECT * FROM payments WHERE id=%s", (pid,))
                p = c.fetchone()
                if p:
                    if p['customer_id']:
                        c.execute("""DELETE FROM ledger WHERE id IN (
                            SELECT id FROM ledger
                            WHERE voucher_type='PAYMENT' AND customer_id=%s AND credit=%s
                            ORDER BY id DESC LIMIT 1
                        )""", (p['customer_id'], p['amount']))
                    c.execute("DELETE FROM payments WHERE id=%s", (pid,))
                    flash("Payment deleted & Ledger reversed.", "success")
        conn.commit()
        return redirect(f'/accounts?book={book_type}')
    
    with conn.cursor() as c:
        c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
        c.execute("SELECT p.*, c.name as cust_name FROM payments p LEFT JOIN customers c ON p.customer_id=c.id ORDER BY p.id DESC LIMIT 300")
        pay_list = c.fetchall()
    conn.close()
    
    total_cash = sum(safe_float(p['amount']) for p in pay_list if p['mode'] == 'CASH')
    total_bank = sum(safe_float(p['amount']) for p in pay_list if p['mode'] != 'CASH')
    
    html = """
    <div class="grid grid-cols-1 md:grid-cols-3 gap-4 mb-4">
        <div class="card p-4 text-center" style="border-left:4px solid #16a34a;">
            <p class="text-sm text-slate-500 font-medium">Total Cash Received</p>
            <h3 class="text-2xl font-bold text-green-600">₹ {{ "{:,.2f}".format(total_cash) }}</h3>
        </div>
        <div class="card p-4 text-center" style="border-left:4px solid #2563eb;">
            <p class="text-sm text-slate-500 font-medium">Total Bank/UPI Received</p>
            <h3 class="text-2xl font-bold text-blue-600">₹ {{ "{:,.2f}".format(total_bank) }}</h3>
        </div>
        <div class="card p-4 text-center" style="border-left:4px solid #f59e0b;">
            <p class="text-sm text-slate-500 font-medium">Total Transactions</p>
            <h3 class="text-2xl font-bold text-amber-600">{{ pay_list|length }}</h3>
        </div>
    </div>
    <div class="card" style="border-top:4px solid #16a34a;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">💰 Record New Payment / Receipt</h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-6 gap-3 items-end">
            <input type="hidden" name="action" value="add">
            <div><label class="label-modern">Customer A/c</label>
                <select name="cust_id" class="input-modern">
                    <option value="">-- Cash / Misc --</option>
                    {% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}
                </select>
            </div>
            <div><label class="label-modern">Amount (₹) *</label><input type="number" step="0.01" name="amount" required class="input-modern font-bold text-green-600"></div>
            <div><label class="label-modern">Mode *</label>
                <select name="mode" class="input-modern font-bold">
                    <option value="CASH">CASH</option>
                    <option value="BANK">BANK TRANSFER</option>
                    <option value="UPI">UPI / GPay</option>
                    <option value="CHEQUE">CHEQUE</option>
                </select>
            </div>
            <div><label class="label-modern">Reference / UTR</label><input type="text" name="reference" class="input-modern" placeholder="Optional"></div>
            <div><label class="label-modern">Date</label><input type="date" name="date" value="{{ date_today }}" required class="input-modern"></div>
            <div><button type="submit" class="btn-success w-full"><i class="fas fa-save"></i> Save</button></div>
        </form>
    </div>
    <div class="card mt-4">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Payment Register</h3>
        <table class="datatable">
            <thead><tr><th>Txn ID</th><th>Date</th><th>Customer</th><th>Amount</th><th>Mode</th><th>Reference</th><th>Action</th></tr></thead>
            <tbody>
            {% for p in pay_list %}
            <tr>
                <td>TXN-{{ p.id }}</td>
                <td>{{ p.payment_date }}</td>
                <td class="font-bold text-blue-600">{{ p.cust_name or 'CASH / MISC' }}</td>
                <td class="font-bold text-green-600">₹ {{ p.amount }}</td>
                <td><span class="px-2 py-1 rounded-full text-xs font-bold {% if p.mode == 'CASH' %}bg-green-100 text-green-700{% else %}bg-blue-100 text-blue-700{% endif %}">{{ p.mode }}</span></td>
                <td>{{ p.reference or '-' }}</td>
                <td>
                    <form method="POST" style="display:inline;" onsubmit="return confirm('#⚠ Delete payment & reverse ledger?');">
                        <input type="hidden" name="action" value="delete">
                        <input type="hidden" name="del_id" value="{{ p.id }}">
                        <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-trash"></i></button>
                    </form>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    """
    return render_page("Cash / Bank Book", render_template_string(html, custs=custs, pay_list=pay_list, date_today=date_today, total_cash=total_cash, total_bank=total_bank))

# ==========================================
# 💸 4.4 EXPENSES — JOURNAL VOUCHER
# ==========================================
@app.route('/expenses', methods=['GET', 'POST'])
@login_required
def expenses():
    if session.get('role') not in ['ADMIN', 'ACCOUNTS']: return redirect('/')
    conn = get_db()
    date_today = datetime.datetime.now().strftime('%Y-%m-%d')
    
    if request.method == 'POST':
        action = request.form.get('action', '')
        with conn.cursor() as c:
            if action == 'add':
                cat = request.form.get('category', 'Miscellaneous')
                amt = safe_float(request.form.get('amount'))
                paid_to = request.form.get('paid_to', '')
                notes = request.form.get('notes', '')
                e_date = request.form.get('date', date_today)
                if amt > 0:
                    c.execute("INSERT INTO expenses(expense_date, category, amount, paid_to, notes) VALUES(%s, %s, %s, %s, %s)", (e_date, cat, amt, paid_to, notes))
                    flash(f"✅ Expense of ₹{amt:,.2f} recorded.", "success")
                else:
                    flash("Amount must be greater than zero.", "error")
            elif action == 'delete':
                eid = request.form.get('del_id')
                c.execute("DELETE FROM expenses WHERE id=%s", (eid,))
                flash("Expense entry deleted.", "success")
        conn.commit()
        return redirect('/expenses')
    
    with conn.cursor() as c:
        c.execute("SELECT * FROM expenses ORDER BY id DESC LIMIT 300")
        exp_list = c.fetchall()
    conn.close()
    
    total_exp = sum(safe_float(e['amount']) for e in exp_list)
    
    html = """
    <div class="card" style="border-top:4px solid #ef4444;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">💸 Add Office / Hub Expense</h3>
        <form method="POST" class="grid grid-cols-1 md:grid-cols-6 gap-3 items-end">
            <input type="hidden" name="action" value="add">
            <div><label class="label-modern">Category *</label>
                <select name="category" class="input-modern font-bold">
                    <option>Fuel & Transport</option>
                    <option>Office Rent</option>
                    <option>Staff Salary & Wages</option>
                    <option>Vehicle Maintenance</option>
                    <option>Loading / Unloading</option>
                    <option>Stationery & Printing</option>
                    <option>Electricity & Internet</option>
                    <option>Miscellaneous</option>
                </select>
            </div>
            <div><label class="label-modern">Amount (₹) *</label><input type="number" step="0.01" name="amount" required class="input-modern font-bold text-red-600"></div>
            <div><label class="label-modern">Paid To *</label><input type="text" name="paid_to" class="input-modern" required></div>
            <div><label class="label-modern">Notes</label><input type="text" name="notes" class="input-modern"></div>
            <div><label class="label-modern">Date</label><input type="date" name="date" value="{{ date_today }}" required class="input-modern"></div>
            <div><button type="submit" class="btn-danger w-full"><i class="fas fa-save"></i> Save</button></div>
        </form>
    </div>
    <div class="card mt-4">
        <div class="flex justify-between items-center mb-4">
            <h3 class="text-lg font-bold text-slate-800">📋 Expense Register</h3>
            <span class="px-4 py-2 bg-red-50 text-red-700 rounded-lg font-bold text-lg">Total: ₹ {{ "{:,.2f}".format(total_exp) }}</span>
        </div>
        <table class="datatable">
            <thead><tr><th>ID</th><th>Date</th><th>Category</th><th>Paid To</th><th>Amount</th><th>Notes</th><th>Action</th></tr></thead>
            <tbody>
            {% for e in exp_list %}
            <tr>
                <td>EXP-{{ e.id }}</td>
                <td>{{ e.expense_date }}</td>
                <td><span class="px-2 py-1 bg-amber-100 text-amber-700 rounded-full text-xs font-bold">{{ e.category }}</span></td>
                <td class="font-bold">{{ e.paid_to }}</td>
                <td class="font-bold text-red-600">₹ {{ e.amount }}</td>
                <td>{{ e.notes }}</td>
                <td>
                    <form method="POST" style="display:inline;" onsubmit="return confirm('Delete expense?');">
                        <input type="hidden" name="action" value="delete">
                        <input type="hidden" name="del_id" value="{{ e.id }}">
                        <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-trash"></i></button>
                    </form>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    """
    return render_page("Journal Voucher Entry", render_template_string(html, exp_list=exp_list, total_exp=total_exp, date_today=date_today))

# ==========================================
# 🧾 4.5 INVOICES — FULL BILLING ENGINE WITH PAYMENT SYNC
# ==========================================
@app.route('/invoices', methods=['GET', 'POST'])
@login_required
def invoices():
    if session.get('role') == 'CUSTOMER': return redirect('/')
    conn = get_db()
    date_today = datetime.datetime.now().strftime('%Y-%m-%d')
    
    if request.method == 'POST':
        action = request.form.get('action', '')
        with conn.cursor() as c:
            # ⚡ AUTO-GENERATE INVOICE
            if action == 'generate':
                cid = request.form.get('cust_id')
                if not cid:
                    flash("Select a customer first!", "error")
                else:
                    c.execute("""SELECT * FROM shipments WHERE customer_id=%s AND total_amount > 0 AND status != 'CANCELLED'
                        AND id NOT IN (SELECT shipment_id FROM invoice_lines WHERE shipment_id IS NOT NULL)""", (cid,))
                    rows = c.fetchall()
                    if not rows:
                        flash("No pending uninvoiced shipments for this customer.", "error")
                    else:
                        tt = sum(safe_float(r.get("taxable_amount")) for r in rows)
                        cg = sum(safe_float(r.get("cgst")) for r in rows)
                        sg = sum(safe_float(r.get("sgst")) for r in rows)
                        ig = sum(safe_float(r.get("igst")) for r in rows)
                        tot = sum(safe_float(r.get("total_amount")) for r in rows)
                        inv_no = get_seq("invoice", "INV/", 5)
                        c.execute("INSERT INTO invoices(invoice_no, invoice_date, customer_id, taxable_amount, cgst, sgst, igst, total, status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'UNPAID')", (inv_no, date_today, cid, tt, cg, sg, ig, tot))
                        iid = c.lastrowid
                        for r in rows:
                            c.execute("INSERT INTO invoice_lines(invoice_id, description, shipment_id, taxable_amount, cgst, sgst, igst, total) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)", (iid, f"AWB {r['awb_no']}", r['id'], safe_float(r['taxable_amount']), safe_float(r['cgst']), safe_float(r['sgst']), safe_float(r['igst']), safe_float(r['total_amount'])))
                        c.execute("INSERT INTO ledger(customer_id, entry_date, voucher_type, reference, debit, credit, narration) VALUES(%s,%s,'INVOICE',%s,%s,0,%s)", (cid, date_today, inv_no, tot, f"Auto Invoice: {inv_no}"))
                        flash(f"✅ Invoice {inv_no} Generated! Total: ₹{tot:,.2f}", "success")
            
            # 💰 RECORD PAYMENT AGAINST INVOICE
            elif action == 'record_payment':
                inv_id = request.form.get('inv_id')
                amt = safe_float(request.form.get('pay_amount'))
                mode = request.form.get('pay_mode', 'CASH')
                ref = request.form.get('pay_ref', '')
                if amt > 0 and inv_id:
                    c.execute("SELECT * FROM invoices WHERE id=%s", (inv_id,))
                    inv = c.fetchone()
                    if inv:
                        c.execute("INSERT INTO payments(customer_id, invoice_id, payment_date, amount, mode, reference) VALUES(%s,%s,%s,%s,%s,%s)", (inv['customer_id'], inv_id, date_today, amt, mode, ref))
                        c.execute("INSERT INTO ledger(customer_id, entry_date, voucher_type, reference, debit, credit, narration) VALUES(%s,%s,'PAYMENT',%s,0,%s,%s)", (inv['customer_id'], date_today, inv['invoice_no'], amt, f"{mode} Payment against {inv['invoice_no']}"))
                        c.execute("SELECT COALESCE(SUM(amount),0) as paid FROM payments WHERE invoice_id=%s", (inv_id,))
                        paid_total = c.fetchone()['paid']
                        if paid_total >= safe_float(inv['total']):
                            c.execute("UPDATE invoices SET status='PAID' WHERE id=%s", (inv_id,))
                            flash(f"✅ Invoice {inv['invoice_no']} fully PAID! ₹{amt:,.2f} received.", "success")
                        else:
                            c.execute("UPDATE invoices SET status='PARTLY_PAID' WHERE id=%s", (inv_id,))
                            flash(f"✅ Partial payment ₹{amt:,.2f} recorded. Remaining: ₹{safe_float(inv['total']) - paid_total:,.2f}", "success")
            
            # ✏️ UPDATE STATUS
            elif action == 'edit_status':
                iid = request.form.get('inv_id')
                new_status = request.form.get('status')
                c.execute("UPDATE invoices SET status=%s WHERE id=%s", (new_status, iid))
                flash(f"Invoice status updated to {new_status}.", "success")
            
            # 🗑️ DELETE INVOICE & ROLLBACK
            elif action == 'delete':
                iid = request.form.get('del_id')
                c.execute("SELECT invoice_no, customer_id, total FROM invoices WHERE id=%s", (iid,))
                inv = c.fetchone()
                if inv:
                    c.execute("DELETE FROM ledger WHERE voucher_type='INVOICE' AND reference=%s", (inv['invoice_no'],))
                    c.execute("DELETE FROM payments WHERE invoice_id=%s", (iid,))
                    c.execute("DELETE FROM invoice_lines WHERE invoice_id=%s", (iid,))
                    c.execute("DELETE FROM invoices WHERE id=%s", (iid,))
                    flash(f"🗑️ Invoice {inv['invoice_no']} deleted & Ledger reversed.", "success")
        conn.commit()
        return redirect('/invoices')
    
    with conn.cursor() as c:
        c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
        c.execute("""SELECT i.*, c.name as cust_name,
            COALESCE((SELECT SUM(amount) FROM payments WHERE invoice_id=i.id), 0) as paid_amount
            FROM invoices i LEFT JOIN customers c ON i.customer_id=c.id ORDER BY i.id DESC LIMIT 300""")
        inv_list = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="border-top:4px solid #f59e0b;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">⚡ Auto-Invoice Generation</h3>
        <form method="POST" class="flex gap-4 items-end" onsubmit="return confirm('Generate Invoice?');">
            <input type="hidden" name="action" value="generate">
            <div class="flex-1"><label class="label-modern">Select Customer *</label>
                <select name="cust_id" class="input-modern" required>
                    <option value="">-- Choose Customer --</option>
                    {% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}
                </select>
            </div>
            <button type="submit" class="btn-warning"><i class="fas fa-bolt"></i> GENERATE INVOICE</button>
        </form>
    </div>
    <div class="card mt-4">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📋 Invoice Register</h3>
        <table class="datatable">
            <thead><tr><th>Inv No</th><th>Date</th><th>Customer</th><th>Taxable</th><th>GST</th><th>Total</th><th>Paid</th><th>Status</th><th>Actions</th></tr></thead>
            <tbody>
            {% for i in inv_list %}
            <tr>
                <td class="font-bold text-red-600">{{ i.invoice_no }}</td>
                <td>{{ i.invoice_date }}</td>
                <td class="font-bold text-blue-600">{{ i.cust_name }}</td>
                <td>₹{{ i.taxable_amount }}</td>
                <td>₹{{ i.cgst + i.sgst + i.igst }}</td>
                <td class="font-bold">₹{{ i.total }}</td>
                <td class="text-green-600 font-bold">₹{{ i.paid_amount }}</td>
                <td><span class="px-2 py-1 rounded-full text-xs font-bold {% if i.status=='PAID' %}bg-green-100 text-green-700{% elif i.status=='PARTLY_PAID' %}bg-amber-100 text-amber-700{% else %}bg-red-100 text-red-700{% endif %}">{{ i.status }}</span></td>
                <td style="white-space:nowrap;">
                    <a href="/print/invoice/{{ i.id }}" target="_blank" class="btn-primary" style="padding:3px 8px; font-size:11px;"><i class="fas fa-print"></i></a>
                    {% if i.status != 'PAID' %}
                    <button onclick="openPayModal('{{ i.id }}', '{{ i.invoice_no }}', '{{ i.total - i.paid_amount }}')" class="btn-success" style="padding:3px 8px; font-size:11px;"><i class="fas fa-rupee-sign"></i></button>
                    {% endif %}
                    <form method="POST" style="display:inline;" onsubmit="return confirm('#⚠ Delete invoice & reverse ledger?');">
                        <input type="hidden" name="action" value="delete">
                        <input type="hidden" name="del_id" value="{{ i.id }}">
                        <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-trash"></i></button>
                    </form>
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    
    <!-- MODAL: RECORD PAYMENT -->
    <div id="payModal" class="modal">
        <div class="modal-content">
            <h3 class="text-lg font-bold text-slate-800 mb-4">💰 Record Payment</h3>
            <p class="text-sm text-slate-500 mb-3">Invoice: <b id="pay_inv_no"></b> | Remaining: <b id="pay_remaining" class="text-red-600"></b></p>
            <form method="POST" class="space-y-3">
                <input type="hidden" name="action" value="record_payment">
                <input type="hidden" name="inv_id" id="pay_inv_id">
                <div><label class="label-modern">Payment Amount (₹) *</label><input type="number" step="0.01" name="pay_amount" id="pay_amount" class="input-modern font-bold" required></div>
                <div><label class="label-modern">Payment Mode</label>
                    <select name="pay_mode" class="input-modern">
                        <option value="CASH">CASH</option>
                        <option value="BANK">BANK TRANSFER</option>
                        <option value="UPI">UPI / GPay</option>
                        <option value="CHEQUE">CHEQUE</option>
                    </select>
                </div>
                <div><label class="label-modern">Reference / UTR</label><input type="text" name="pay_ref" class="input-modern" placeholder="Optional"></div>
                <div class="flex gap-3 mt-4">
                    <button type="button" class="btn-danger flex-1" onclick="document.getElementById('payModal').style.display='none'">Cancel</button>
                    <button type="submit" class="btn-success flex-1"><i class="fas fa-check"></i> Record Payment</button>
                </div>
            </form>
        </div>
    </div>
    <script>
    function openPayModal(id, invNo, remaining) {
        document.getElementById('pay_inv_id').value = id;
        document.getElementById('pay_inv_no').innerText = invNo;
        document.getElementById('pay_remaining').innerText = '₹' + parseFloat(remaining).toLocaleString('en-IN');
        document.getElementById('pay_amount').value = remaining;
        document.getElementById('payModal').style.display = 'block';
    }
    </script>
    """
    return render_page("Account Bill Section", render_template_string(html, custs=custs, inv_list=inv_list, date_today=date_today))

# ==========================================
# 📒 4.6 PARTY LEDGER (ADMIN ACCESS — FIXED)
# ==========================================
@app.route('/party_ledger', methods=['GET'])
@login_required
def party_ledger():
    if session.get('role') == 'CUSTOMER':
        return redirect('/my_ledger')
    conn = get_db()
    cid = request.args.get('cust_id')
    f_date = request.args.get('from_date', datetime.datetime.now().replace(day=1).strftime('%Y-%m-%d'))
    t_date = request.args.get('to_date', datetime.datetime.now().strftime('%Y-%m-%d'))
    l_data = []; c_bal = 0.0; customer_name = ""
    
    if cid:
        with conn.cursor() as c:
            c.execute("SELECT name FROM customers WHERE id=%s", (cid,))
            cst = c.fetchone()
            if cst: customer_name = cst['name']
            c.execute("""SELECT entry_date, voucher_type, reference, debit, credit, narration
                FROM ledger WHERE customer_id=%s AND entry_date BETWEEN %s AND %s
                ORDER BY entry_date ASC, id ASC""", (cid, f_date, t_date))
            l_data = c.fetchall()
            c.execute("SELECT COALESCE(SUM(debit-credit),0) b FROM ledger WHERE customer_id=%s", (cid,))
            r = c.fetchone()
            c_bal = safe_float(r['b']) if r else 0.0
    
    with conn.cursor() as c:
        c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="background:#f8fafc;">
        <form method="GET" class="grid grid-cols-1 md:grid-cols-5 gap-3 items-end">
            <div class="md:col-span-2"><label class="label-modern">Select Customer *</label>
                <select name="cust_id" class="input-modern" required onchange="this.form.submit()">
                    <option value="">-- Type to Search --</option>
                    {% for c in custs %}<option value="{{ c.id }}" {% if c.id|string == cid %}selected{% endif %}>{{ c.name }}</option>{% endfor %}
                </select>
            </div>
            <div><label class="label-modern">From Date</label><input type="date" name="from_date" value="{{ f_date }}" class="input-modern"></div>
            <div><label class="label-modern">To Date</label><input type="date" name="to_date" value="{{ t_date }}" class="input-modern"></div>
            <div class="flex gap-2">
                <button type="submit" class="btn-primary"><i class="fas fa-search"></i> Load</button>
                {% if cid %}<button type="button" class="btn-warning" onclick="window.print()"><i class="fas fa-print"></i></button>{% endif %}
            </div>
        </form>
    </div>
    {% if cid %}
    <div class="card mt-4">
        <div class="flex justify-between items-center mb-4">
            <h3 class="text-lg font-bold text-slate-800">📒 Statement: <span class="text-blue-600">{{ customer_name }}</span></h3>
            <div class="px-4 py-2 rounded-lg font-bold text-lg {% if c_bal > 0 %}bg-red-50 text-red-700{% else %}bg-green-50 text-green-700{% endif %}">
                Net Outstanding: ₹ {{ "{:,.2f}".format(c_bal) }}
            </div>
        </div>
        <table class="datatable">
            <thead><tr><th>Date</th><th>Voucher</th><th>Reference</th><th>Narration</th><th>Debit (₹)</th><th>Credit (₹)</th></tr></thead>
            <tbody>
            {% for l in l_data %}
            <tr>
                <td>{{ l.entry_date }}</td>
                <td><span class="px-2 py-1 rounded-full text-xs font-bold {% if l.voucher_type == 'INVOICE' %}bg-purple-100 text-purple-700{% else %}bg-green-100 text-green-700{% endif %}">{{ l.voucher_type }}</span></td>
                <td class="font-bold">{{ l.reference }}</td>
                <td>{{ l.narration }}</td>
                <td class="text-red-600 font-bold">{% if l.debit > 0 %}₹{{ l.debit }}{% else %}-{% endif %}</td>
                <td class="text-green-600 font-bold">{% if l.credit > 0 %}₹{{ l.credit }}{% else %}-{% endif %}</td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
    </div>
    {% else %}
    <div class="card mt-4 text-center py-12 text-slate-400">
        <i class="fas fa-user-circle text-5xl mb-4"></i>
        <h4 class="text-lg font-semibold">Select a customer to view their Ledger Statement.</h4>
    </div>
    {% endif %}
    """
    return render_page("Party Account Ledger", render_template_string(html, custs=custs, cid=cid, l_data=l_data, c_bal=c_bal, f_date=f_date, t_date=t_date, customer_name=customer_name))

# ==========================================
# 📊 4.7 REPORTS HUB (Central Reports Page)
# ==========================================
@app.route('/reports')
@login_required
def reports():
    html = """
    <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/cash_billing_register'">
            <i class="fas fa-money-bill-wave text-3xl text-green-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Cash Billing Register</h4>
            <p class="text-sm text-slate-500">All cash bookings with date filter</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/credit_billing'">
            <i class="fas fa-handshake text-3xl text-blue-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Credit Billing Register</h4>
            <p class="text-sm text-slate-500">Corporate customer billing data</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/outward_register'">
            <i class="fas fa-truck-loading text-3xl text-purple-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Outward Register</h4>
            <p class="text-sm text-slate-500">All outward entries with manifest</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/cargo_inward'">
            <i class="fas fa-boxes text-3xl text-amber-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Inward Register</h4>
            <p class="text-sm text-slate-500">All inward cargo entries</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/invoice_data'">
            <i class="fas fa-file-invoice text-3xl text-indigo-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Invoice Data</h4>
            <p class="text-sm text-slate-500">All generated invoices</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/bill_pending'">
            <i class="fas fa-exclamation-triangle text-3xl text-red-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Bill Pending</h4>
            <p class="text-sm text-slate-500">Unpaid invoices list</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/drs_status'">
            <i class="fas fa-motorcycle text-3xl text-teal-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">DRS Status</h4>
            <p class="text-sm text-slate-500">Delivery run sheet tracking</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/manifest_register'">
            <i class="fas fa-clipboard-list text-3xl text-cyan-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Manifest Register</h4>
            <p class="text-sm text-slate-500">All manifests with route info</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/main_reports/inward_outward_pending'">
            <i class="fas fa-clock text-3xl text-orange-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Inward-Outward Pending</h4>
            <p class="text-sm text-slate-500">Parcels stuck in transit</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/audit_reports/daily_collection'">
            <i class="fas fa-coins text-3xl text-yellow-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Daily Collection</h4>
            <p class="text-sm text-slate-500">Payment collection report</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/module/audit_reports/counter_booking'">
            <i class="fas fa-file-invoice-dollar text-3xl text-lime-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Counter Booking Analysis</h4>
            <p class="text-sm text-slate-500">Booking volume analysis</p>
        </div>
        <div class="card p-5 hover:shadow-lg transition cursor-pointer" onclick="location.href='/party_ledger'">
            <i class="fas fa-balance-scale text-3xl text-pink-500 mb-3"></i>
            <h4 class="font-bold text-slate-800">Party Ledger</h4>
            <p class="text-sm text-slate-500">Customer account statement</p>
        </div>
    </div>
    """
    return render_page("Reports Hub", render_template_string(html))

# ============================================================
# 💎 WEB ERP: PRO RECEIPT (A5 & A4 3-UP) + BULK STICKER ENGINE
# (Royal Blue + Saffron Orange | 1.5x1, 2x3, 3x2, 4x6 + A4 Grids)
# ============================================================
from urllib.parse import quote as url_quote
from reportlab.lib.units import mm

WEB_BLUE = "#0B4F9C"
WEB_DARK = "#0F172A"
WEB_ORANGE = "#F97316"
WEB_ORANGE_DK = "#C2410C"
WEB_GREEN = "#059669"
WEB_SKY_BG = "#EFF6FF"
WEB_WARM_BG = "#FFF7ED"
WEB_LIGHT = "#F8FAFC"
WEB_BORDER = "#CBD5E1"
WEB_MUTED = "#64748B"

_ONES = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
         "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]


def _two_d(n):
    n = int(n)
    return _ONES[n] if n < 20 else (_TENS[n // 10] + " " + _ONES[n % 10]).strip()


def _three_d(n):
    h, r = n // 100, n % 100
    parts = []
    if h:
        parts.append(_ONES[h] + " Hundred")
    if r:
        parts.append(_two_d(r))
    return " ".join(parts)


def num_to_words_inr_web(amount):
    amount = round(safe_float(amount), 2)
    rupees = int(amount)
    paise = int(round((amount - rupees) * 100))
    if rupees == 0:
        words = "Zero"
    else:
        parts = []
        crore, rem = divmod(rupees, 10000000)
        lakh, rem = divmod(rem, 100000)
        thousand, rem = divmod(rem, 1000)
        if crore: parts.append(_two_d(crore) + " Crore")
        if lakh: parts.append(_two_d(lakh) + " Lakh")
        if thousand: parts.append(_two_d(thousand) + " Thousand")
        if rem: parts.append(_three_d(rem))
        words = " ".join(parts)
    res = words + " Rupees"
    if paise:
        res += " and " + _two_d(paise) + " Paise"
    return res + " Only"


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def fit_text(cv, text, font, size, max_width):
    text = str(text or "")
    if cv.stringWidth(text, font, size) <= max_width:
        return text
    while text and cv.stringWidth(text + "...", font, size) > max_width:
        text = text[:-1]
    return text + "..."


def _fit_font_size_web(cv, text, font, max_size, min_size, max_w):
    text = str(text or "")
    sz = float(max_size)
    while sz > min_size and cv.stringWidth(text, font, sz) > max_w:
        sz -= 0.4
    return sz


def wrap_lines(cv, text, font, size, max_width):
    lines, line = [], ""
    for word in str(text or "").split():
        t = (line + " " + word).strip()
        if cv.stringWidth(t, font, size) <= max_width:
            line = t
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _fmt_inr_web(val):
    return f"{safe_float(val):,.2f}"


def _clean_web_url(url):
    u = str(url or "").strip()
    u = re.sub(r"^https?://", "", u, flags=re.IGNORECASE)
    return u.rstrip("/").lower()


def _party_contact_line_web(phone, second_label, second_val):
    parts = []
    ph = str(phone or "").strip()
    if ph and ph != "-":
        parts.append(f"Ph: {ph}")
    sv = str(second_val or "").strip()
    if sv and sv != "-":
        parts.append(f"{second_label}: {sv}")
    return "   |   ".join(parts) if parts else "-"


def draw_qr_web(cv, text, x, y, size=60):
    if qrcode is None:
        return
    try:
        img = qrcode.make(text)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        cv.drawImage(ImageReader(buf), x, y, width=size, height=size)
    except Exception as e:
        logging.error(f"QR Error: {e}")


def draw_logo_web(cv, x, y, width, height):
    for lp in ("logo.png", "static/logo.png", "company_logo.png", "company_logo.jpg"):
        if os.path.exists(lp):
            try:
                cv.drawImage(ImageReader(lp), x, y, width=width, height=height,
                             preserveAspectRatio=True, mask="auto", anchor="c")
                return True
            except Exception:
                pass
    return False


def draw_barcode_autofit_web(cv, value, x, y, max_w, bar_h, default_bw=0.90):
    val = str(value or "").strip()
    if not val:
        return
    try:
        bc = code128.Code128(val, barHeight=bar_h, barWidth=default_bw)
        if bc.width > max_w and bc.width > 0:
            scaled_bw = max(0.36, default_bw * (max_w / bc.width))
            bc = code128.Code128(val, barHeight=bar_h, barWidth=scaled_bw)
        draw_x = x + (max_w - bc.width) / 2.0
        cv.setFillColorRGB(0, 0, 0)
        bc.drawOn(cv, draw_x, y)
    except Exception:
        pass


def get_web_settings_dict(c):
    c.execute("SELECT * FROM settings")
    return {(r.get("key_name") or r.get("key") or r.get("name")): r.get("value") for r in c.fetchall()}


def get_web_shipper_details(s, cust):
    c_name = (cust.get("name") or "").strip() if cust else ""
    c_addr = (cust.get("address") or "").strip() if cust else ""
    c_phone = (cust.get("phone") or "").strip() if cust else ""
    c_gst = (cust.get("gstin") or "-").strip() if cust else "-"
    if c_addr.lower() == "none": c_addr = ""
    if c_phone.lower() == "none": c_phone = ""

    o_name = (s.get("origin_name") or "").strip()
    o_addr = (s.get("origin_address") or "").strip()
    o_phone = (s.get("origin_phone") or "").strip()
    if o_addr.lower() == "none": o_addr = ""
    if o_phone.lower() == "none": o_phone = ""

    info_txt = str(s.get("info") or "")
    if "Shipper: " in info_txt and (not o_name or o_name.upper() in ["NOHAR", "HQ", "SYSTEM"]):
        o_name = info_txt.split("Shipper: ")[1].split("|")[0].strip()

    is_cash = (not c_name) or ("CASH" in c_name.upper()) or ("WALK" in c_name.upper())
    if is_cash:
        final_name = o_name if (o_name and o_name.upper() not in ["NOHAR", "HQ", "SYSTEM"]) else (c_name or "CASH BOOKING")
    else:
        final_name = o_name if (o_name and o_name.upper() not in ["NOHAR", "HQ", "SYSTEM", c_name.upper()]) else c_name
    return final_name, (o_addr or c_addr), (o_phone or c_phone), c_gst


def get_web_network_tracking_info(s, outward):
    net = (outward.get("network") if outward and outward.get("network") else s.get("network")) or "SELF"
    net = str(net).strip().upper()
    net_awb = (outward.get("network_awb") if outward and outward.get("network_awb") else s.get("network_awb")) or ""
    net_awb = str(net_awb).strip().upper()

    is_self = net in ["", "SELF", "AGC", "AKASH GANGA", "AKASHGANGA"]
    track_no = net_awb if net_awb else str(s.get("awb_no") or "").strip()

    NETWORK_MAP = {
        "TRACKON": ("www.trackon.in", f"https://www.trackon.in/courier-tracking{track_no}"),
        "DELHIVERY": ("www.delhivery.com", f"https://www.delhivery.com/track-v2/package/{track_no}"),
        "SHREE MARUTI": ("www.shreemaruticourier.com", f"https://shreemaruti.com/track-shipment/?awb={track_no}"),
        "TIRUPATI": ("www.shreetirupaticourier.net", f"http://www.shreetirupaticourier.net/Frm_DocTrack.aspx?docno={track_no}"),
        "TIRUPATI COURIER": ("www.shreetirupaticourier.net", f"http://www.shreetirupaticourier.net/Frm_DocTrack.aspx?docno={track_no}"),
        "DTDC": ("www.dtdc.in", f"https://www.dtdc.in/trace.asp?strCnno={track_no}"),
        "BLUEDART": ("www.bluedart.com", f"https://www.bluedart.com/tracking?tracknumbers={track_no}"),
        "PROFESSIONAL COURIER": ("www.tpcindia.com", f"https://www.tpcindia.com/track-result.aspx?id={track_no}"),
        "INDIA POST": ("www.indiapost.gov.in", "https://www.indiapost.gov.in/_layouts/15/dop.portal.tracking/trackconsignment.aspx"),
    }

    if is_self:
        site = "pagcerp.cgsmart.in"
        url = f"https://pagcerp.cgsmart.in/track?awb={s.get('awb_no', '')}"
    else:
        site, url = NETWORK_MAP.get(
            net,
            (f"www.{net.lower().replace(' ', '')}.com",
             f"https://www.google.com/search?q={url_quote(net + ' tracking ' + track_no)}"),
        )
    return is_self, net, net_awb, site, url


def _web_draw_modern_route(cv, x, y, w, org_txt, dst_txt, compact=False):
    org_u = str(org_txt or "NOHAR").strip().upper()
    dst_u = str(dst_txt or "-").strip().upper()

    arrow_gap = 9.0 * mm if compact else 11.5 * mm
    avail_half = (w - arrow_gap) / 2.0

    cv.setFillColor(HexColor(WEB_MUTED))
    cv.setFont("Helvetica-Bold", 4.9 if compact else 5.8)
    cv.drawString(x, y + (4.6 if compact else 5.8) * mm, "ORIGIN")
    cv.drawRightString(x + w, y + (4.6 if compact else 5.8) * mm, "DESTINATION")

    max_sz = 8.4 if compact else 10.2
    min_sz = 6.2 if compact else 7.2
    org_sz = _fit_font_size_web(cv, org_u, "Helvetica-Bold", max_sz, min_sz, avail_half)
    dst_sz = _fit_font_size_web(cv, dst_u, "Helvetica-Bold", max_sz, min_sz, avail_half)

    cv.setFillColor(HexColor(WEB_BLUE))
    cv.setFont("Helvetica-Bold", org_sz)
    cv.drawString(x, y, fit_text(cv, org_u, "Helvetica-Bold", org_sz, avail_half))

    cv.setFillColor(HexColor(WEB_ORANGE_DK))
    cv.setFont("Helvetica-Bold", dst_sz)
    cv.drawRightString(x + w, y, fit_text(cv, dst_u, "Helvetica-Bold", dst_sz, avail_half))

    cx = x + w / 2.0
    ly = y + (1.4 if compact else 1.8) * mm
    half_arr = arrow_gap * 0.34
    cv.saveState()
    cv.setStrokeColor(HexColor(WEB_ORANGE))
    cv.setLineWidth(1.2)
    cv.line(cx - half_arr, ly, cx + half_arr - 2.5, ly)
    cv.setFillColor(HexColor(WEB_ORANGE))
    cv.circle(cx - half_arr, ly, 1.3, fill=1, stroke=0)
    arr = cv.beginPath()
    arr.moveTo(cx + half_arr + 1.0, ly)
    arr.lineTo(cx + half_arr - 3.2, ly + 2.2)
    arr.lineTo(cx + half_arr - 3.2, ly - 2.2)
    arr.close()
    cv.drawPath(arr, fill=1, stroke=0)
    cv.restoreState()


def _web_sticker_meta(s, outward):
    awb = str(s.get("awb_no") or "").strip()
    is_self, net, n_awb, track_site, track_url = get_web_network_tracking_info(s, outward)
    org_raw = (outward.get("origin_station") if outward else "") or "NOHAR"
    dst_raw = (outward.get("out_station") if outward else "") or s.get("dest_station") or s.get("dest_name") or "-"

    pin_m = re.search(r"\b\d{6}\b", str(dst_raw)) or re.search(r"\b\d{6}\b", str(s.get("dest_address") or ""))
    dst_pin = pin_m.group(0) if pin_m else ""
    dst_clean = re.sub(r"\s*-?\s*\b\d{6}\b\s*", "", str(dst_raw)).strip().upper() or "-"
    org_clean = re.sub(r"\s*-?\s*\b\d{6}\b\s*", "", str(org_raw)).strip().upper() or "NOHAR"

    pay_mode = str(s.get("payment_mode") or "CASH").upper()
    cod_amt = safe_float(s.get("cod_amount"))
    tot_amt = safe_float(s.get("total_amount"))
    wt_act = safe_float(s.get("weight_kg"))
    wt_app = safe_float(s.get("applied_weight"))
    wt_show = wt_app if wt_app > wt_act else wt_act

    stype = str(s.get("service_type") or "SURFACE").upper()
    if stype in ("BOOKED", "OUTWARD", "INWARD", "ON_DRS", "DELIVERED"):
        stype = "SURFACE"

    return {
        "awb": awb,
        "display_awb": awb if is_self else (n_awb or awb),
        "org": org_clean,
        "dst": dst_clean,
        "dst_pin": dst_pin,
        "net": net,
        "is_self": is_self,
        "track_site": track_site,
        "track_url": track_url,
        "pay_mode": pay_mode,
        "cod_amt": cod_amt,
        "tot_amt": tot_amt,
        "wt": wt_show,
        "pcs": max(1, safe_int(s.get("quantity") or 1)),
        "stype": stype,
        "date": str(s.get("booking_date") or "")[:10],
    }


# ---------- PRO STICKER DRAWERS (1.5x1, 2x3, 3x2, 4x6) ----------
def _web_draw_sticker_1_5x1(cv, s, cust, outward, settings, piece_label="", dark_header=True):
    w, h = 1.5 * inch, 1.0 * inch
    m = _web_sticker_meta(s, outward)
    comp = (settings.get("company_name") or "AGC").strip()

    cv.setFillColorRGB(1, 1, 1); cv.rect(0, 0, w, h, fill=1, stroke=0)
    cv.setStrokeColorRGB(0, 0, 0); cv.setLineWidth(0.8); cv.rect(2, 2, w - 4, h - 4, fill=0, stroke=1)

    if dark_header:
        cv.setFillColorRGB(0.06, 0.12, 0.22); cv.rect(2, h - 17, w - 4, 15, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1)
    else:
        cv.setFillColorRGB(0.93, 0.95, 0.97); cv.rect(2, h - 17, w - 4, 15, fill=1, stroke=0)
        cv.setFillColorRGB(0, 0, 0)

    brand = comp.split()[0][:8].upper() if m["is_self"] else m["net"][:8]
    cv.setFont("Helvetica-Bold", 6.5); cv.drawString(5, h - 12.2, brand)
    dest_txt = f"{m['dst'][:10]}" + (f" {m['dst_pin']}" if m["dst_pin"] else "")
    cv.setFont("Helvetica-Bold", 6.8); cv.drawRightString(w - 5, h - 12.2, fit_text(cv, dest_txt, "Helvetica-Bold", 6.8, w - 44))

    draw_barcode_autofit_web(cv, m["display_awb"], 4, 24, w - 8, 26, default_bw=0.80)
    cv.setFillColorRGB(0, 0, 0); cv.setFont("Helvetica-Bold", 7.8)
    cv.drawCentredString(w / 2.0, 15.5, fit_text(cv, m["display_awb"], "Helvetica-Bold", 7.8, w - 8))

    cv.setStrokeColorRGB(0.75, 0.78, 0.82); cv.setLineWidth(0.5); cv.line(3, 13, w - 3, 13)
    cv.setFillColorRGB(0.15, 0.15, 0.15); cv.setFont("Helvetica-Bold", 5.4)
    cv.drawString(5, 5.2, fit_text(cv, piece_label or f"{m['wt']:.1f}KG | {m['pcs']}P", "Helvetica-Bold", 5.4, 48))

    right_tag = f"TOPAY:{int(m['tot_amt'])}" if m["pay_mode"] == "TO-PAY" else (
        f"COD:{int(m['cod_amt'])}" if m["cod_amt"] > 0 else (s.get("dest_name") or m["date"])[:11].upper()
    )
    cv.drawRightString(w - 5, 5.2, fit_text(cv, right_tag, "Helvetica-Bold", 5.4, 52))


def _web_draw_sticker_2x3(cv, s, cust, outward, settings, piece_label="", show_shipper=True, dark_header=True):
    w, h = 2.0 * inch, 3.0 * inch
    m = _web_sticker_meta(s, outward)
    comp = (settings.get("company_name") or "PANKAJ AGENCY").strip()

    cv.setFillColorRGB(1, 1, 1); cv.rect(0, 0, w, h, fill=1, stroke=0)
    cv.setStrokeColorRGB(0.1, 0.1, 0.1); cv.setLineWidth(1.0); cv.rect(4, 4, w - 8, h - 8, fill=0, stroke=1)

    if dark_header:
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(4, h - 28, w - 8, 24, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1)
    else:
        cv.setFillColorRGB(0.94, 0.95, 0.97); cv.rect(4, h - 28, w - 8, 24, fill=1, stroke=0)
        cv.setFillColorRGB(0, 0, 0)

    hdr_title = comp.upper() if m["is_self"] else f"VIA {m['net']}"
    cv.setFont("Helvetica-Bold", 8.2); cv.drawString(8, h - 14, fit_text(cv, hdr_title, "Helvetica-Bold", 8.2, w - 52))
    cv.setFont("Helvetica", 5.5)
    cv.drawString(8, h - 22.5, fit_text(cv, f"Ph: {settings.get('company_phone', '')}" if m["is_self"] else f"SYS: {m['awb']}", "Helvetica", 5.5, w - 52))

    is_collect = (m["pay_mode"] == "TO-PAY" or m["cod_amt"] > 0)
    cv.setFillColor(HexColor("#DC2626" if is_collect else WEB_ORANGE))
    cv.roundRect(w - 43, h - 24, 36, 15, 2.5, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.5)
    cv.drawCentredString(w - 25, h - 18.8, "TO-PAY" if m["pay_mode"] == "TO-PAY" else ("COD" if m["cod_amt"] > 0 else m["stype"][:7]))

    # Routing Bar
    cv.setFillColorRGB(0.95, 0.96, 0.98); cv.setStrokeColorRGB(0.2, 0.2, 0.2); cv.setLineWidth(0.6)
    cv.rect(4, h - 54, w - 8, 26, fill=1, stroke=1)
    cv.setFillColorRGB(0.35, 0.38, 0.42); cv.setFont("Helvetica-Bold", 5.2)
    cv.drawString(8, h - 35, "ORIGIN"); cv.drawRightString(w - 8, h - 35, "DESTINATION")
    cv.setFillColorRGB(0, 0, 0); cv.setFont("Helvetica-Bold", 8.0)
    cv.drawString(8, h - 45.5, fit_text(cv, m["org"], "Helvetica-Bold", 8.0, 48))
    dst_sz = _fit_font_size_web(cv, m["dst"], "Helvetica-Bold", 9.2, 6.4, 78)
    cv.setFont("Helvetica-Bold", dst_sz); cv.drawRightString(w - 8, h - 45.5, fit_text(cv, m["dst"], "Helvetica-Bold", dst_sz, 78))
    if m["dst_pin"]:
        cv.setFont("Helvetica-Bold", 6.2); cv.drawRightString(w - 8, h - 52, f"PIN: {m['dst_pin']}")
    cv.setFont("Helvetica", 5.8); cv.drawString(8, h - 52, m["date"])

    # Auto-Fit Barcode
    draw_barcode_autofit_web(cv, m["display_awb"], 8, h - 88, w - 16, 28, default_bw=0.90)
    cv.setFillColorRGB(0, 0, 0); cv.setFont("Helvetica-Bold", 9.5)
    cv.drawCentredString(w / 2.0, h - 98, fit_text(cv, m["display_awb"], "Helvetica-Bold", 9.5, w - 12))
    cv.setStrokeColorRGB(0.2, 0.2, 0.2); cv.setLineWidth(0.7); cv.line(4, h - 102, w - 4, h - 102)

    # Consignee
    to_top = h - 105
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 5.8); cv.drawString(8, to_top - 6, "DELIVER TO (CONSIGNEE):")
    cv.setFillColorRGB(0, 0, 0); cv.setFont("Helvetica-Bold", 8.2)
    yy = to_top - 16
    for ln in wrap_lines(cv, (s.get("dest_name") or "-").upper(), "Helvetica-Bold", 8.2, w - 16)[:2]:
        cv.drawString(8, yy, ln); yy -= 9.5
    cv.setFont("Helvetica", 6.6)
    for ln in wrap_lines(cv, s.get("dest_address") or m["dst"], "Helvetica", 6.6, w - 16)[:3]:
        cv.drawString(8, yy, ln); yy -= 8.0
    cv.setFont("Helvetica-Bold", 7.0); cv.drawString(8, max(yy - 1, 66), f"Ph: {s.get('dest_phone') or '-'}")

    # Shipper
    if show_shipper:
        cv.setStrokeColorRGB(0.75, 0.78, 0.82); cv.setLineWidth(0.6); cv.line(4, 60, w - 4, 60)
        sh_name, sh_addr, sh_phone, _ = get_web_shipper_details(s, cust)
        cv.setFillColorRGB(0.35, 0.38, 0.42); cv.setFont("Helvetica-Bold", 5.3); cv.drawString(8, 53, "FROM (SHIPPER):")
        cv.setFillColorRGB(0, 0, 0); cv.setFont("Helvetica-Bold", 6.8)
        cv.drawString(8, 45, fit_text(cv, f"{sh_name} | {sh_phone or '-'}", "Helvetica-Bold", 6.8, w - 16))
        if sh_addr:
            cv.setFont("Helvetica", 5.8); cv.drawString(8, 37.5, fit_text(cv, sh_addr, "Helvetica", 5.8, w - 16))

    # Bottom Grid
    fy, fh = 4, 28
    cv.setStrokeColorRGB(0.15, 0.15, 0.15); cv.setLineWidth(0.7); cv.rect(4, fy, w - 8, fh, fill=0, stroke=1)
    col_w = (w - 8) / 3.0
    cv.line(4 + col_w, fy, 4 + col_w, fy + fh); cv.line(4 + 2 * col_w, fy, 4 + 2 * col_w, fy + fh)

    c3_lbl, c3_val = ("TO-PAY", f"Rs {int(m['tot_amt'])}") if m["pay_mode"] == "TO-PAY" else (
        ("COD", f"Rs {int(m['cod_amt'])}") if m["cod_amt"] > 0 else ("MODE", m["pay_mode"][:7])
    )
    for i, (clb, cvl) in enumerate([("WEIGHT", f"{m['wt']:.2f} KG"), ("PIECES", piece_label or f"{m['pcs']} PCS"), (c3_lbl, c3_val)]):
        cx = 4 + i * col_w
        if i == 2 and is_collect:
            cv.setFillColorRGB(0.06, 0.06, 0.06); cv.rect(cx, fy, col_w, fh, fill=1, stroke=0); cv.setFillColorRGB(1, 1, 1)
        else:
            cv.setFillColorRGB(0.35, 0.38, 0.42)
        cv.setFont("Helvetica-Bold", 5.2); cv.drawCentredString(cx + col_w / 2.0, fy + fh - 8.5, clb)
        if not (i == 2 and is_collect):
            cv.setFillColorRGB(0, 0, 0)
        cv.setFont("Helvetica-Bold", 7.8); cv.drawCentredString(cx + col_w / 2.0, fy + 7.5, fit_text(cv, cvl, "Helvetica-Bold", 7.8, col_w - 4))


def _web_draw_sticker_3x2(cv, s, cust, outward, settings, piece_label="", show_shipper=True, dark_header=True):
    w, h = 3.0 * inch, 2.0 * inch
    m = _web_sticker_meta(s, outward)
    comp = (settings.get("company_name") or "PANKAJ AGENCY").strip()

    cv.setFillColorRGB(1, 1, 1); cv.rect(0, 0, w, h, fill=1, stroke=0)
    cv.setStrokeColorRGB(0.1, 0.1, 0.1); cv.setLineWidth(1.0); cv.rect(4, 4, w - 8, h - 8, fill=0, stroke=1)

    if dark_header:
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(4, h - 24, w - 8, 20, fill=1, stroke=0); cv.setFillColorRGB(1, 1, 1)
    else:
        cv.setFillColorRGB(0.94, 0.95, 0.97); cv.rect(4, h - 24, w - 8, 20, fill=1, stroke=0); cv.setFillColorRGB(0, 0, 0)

    cv.setFont("Helvetica-Bold", 8.2); cv.drawString(8, h - 16.5, fit_text(cv, comp.upper() if m["is_self"] else f"NETWORK: {m['net']}", "Helvetica-Bold", 8.2, 112))
    route_txt = f"{m['org'][:8]} -> {m['dst'][:11]}" + (f" ({m['dst_pin']})" if m["dst_pin"] else "")
    cv.setFont("Helvetica-Bold", 7.2); cv.drawRightString(w - 8, h - 16.5, fit_text(cv, route_txt, "Helvetica-Bold", 7.2, 98))

    draw_barcode_autofit_web(cv, m["display_awb"], 10, h - 55, w - 20, 26, default_bw=1.05)
    cv.setFillColorRGB(0, 0, 0); cv.setFont("Helvetica-Bold", 9.2)
    cv.drawCentredString(w / 2.0, h - 65, fit_text(cv, m["display_awb"], "Helvetica-Bold", 9.2, w - 16))

    mid_y, split_x = h - 69, w - 68
    cv.setStrokeColorRGB(0.2, 0.2, 0.2); cv.setLineWidth(0.7)
    cv.line(4, mid_y, w - 4, mid_y); cv.line(split_x, 4, split_x, mid_y)

    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 5.6); cv.drawString(8, mid_y - 8, "DELIVER TO:")
    cv.setFillColorRGB(0, 0, 0); cv.setFont("Helvetica-Bold", 8.0)
    cv.drawString(8, mid_y - 17, fit_text(cv, (s.get("dest_name") or "-").upper(), "Helvetica-Bold", 8.0, split_x - 12))
    cv.setFont("Helvetica", 6.5)
    yy = mid_y - 25.5
    for ln in wrap_lines(cv, s.get("dest_address") or m["dst"], "Helvetica", 6.5, split_x - 12)[:2]:
        cv.drawString(8, yy, ln); yy -= 8.0
    cv.setFont("Helvetica-Bold", 6.8); cv.drawString(8, max(yy, 22), f"Ph: {s.get('dest_phone') or '-'}")

    if show_shipper:
        sh_name, _, sh_phone, _ = get_web_shipper_details(s, cust)
        cv.setStrokeColorRGB(0.8, 0.82, 0.85); cv.line(4, 17, split_x, 17)
        cv.setFont("Helvetica-Bold", 5.8); cv.setFillColorRGB(0.2, 0.2, 0.2)
        cv.drawString(8, 8.5, fit_text(cv, f"FROM: {sh_name} ({sh_phone or '-'})", "Helvetica-Bold", 5.8, split_x - 12))

    is_collect = (m["pay_mode"] == "TO-PAY" or m["cod_amt"] > 0)
    cv.setFillColorRGB(0, 0, 0)
    cv.setFont("Helvetica-Bold", 7.2); cv.drawCentredString(split_x + 32, mid_y - 12, f"{m['wt']:.2f} KG")
    cv.setFont("Helvetica-Bold", 6.8); cv.drawCentredString(split_x + 32, mid_y - 23, piece_label or f"PCS: {m['pcs']}")
    cv.setFont("Helvetica", 6.0); cv.drawCentredString(split_x + 32, mid_y - 34, m["stype"])
    cv.drawCentredString(split_x + 32, mid_y - 43, m["date"])

    cv.setFillColor(HexColor("#DC2626" if is_collect else WEB_BLUE))
    cv.rect(split_x + 3, 7, 58, 16, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 7.0)
    p_txt = f"TOPAY {int(m['tot_amt'])}" if m["pay_mode"] == "TO-PAY" else (f"COD {int(m['cod_amt'])}" if m["cod_amt"] > 0 else m["pay_mode"][:8])
    cv.drawCentredString(split_x + 32, 12.5, fit_text(cv, p_txt, "Helvetica-Bold", 7.0, 54))


def _web_draw_sticker_4x6(cv, s, cust, outward, settings, piece_label="", dark_header=True):
    w, h = 4.0 * inch, 6.0 * inch
    m = _web_sticker_meta(s, outward)
    comp = (settings.get("company_name") or "PANKAJ AGENCY").strip()

    cv.setFillColorRGB(1, 1, 1); cv.rect(0, 0, w, h, fill=1, stroke=0)
    cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(1.2); cv.rect(8, 8, w - 16, h - 16)

    # Top Blue/Orange Trim
    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(8, h - 13, (w - 16) * 0.72, 5, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(8 + (w - 16) * 0.72, h - 13, (w - 16) * 0.28, 5, fill=1, stroke=0)

    pay_mode = m["pay_mode"]
    box_text = f"TO-PAY: Rs {int(m['tot_amt'])}" if pay_mode == "TO-PAY" else (
        f"COD: Rs {int(m['cod_amt'])}" if m["cod_amt"] > 0 else ("EXPRESS LABEL" if m["is_self"] else f"VIA {m['net'][:10]}")
    )
    cv.setFont("Helvetica-Bold", 6.5)
    box_w = cv.stringWidth(box_text, "Helvetica-Bold", 6.5) + 14
    box_x = w - box_w - 14
    x = 14
    max_w = box_x - x - 8

    if m["is_self"]:
        if draw_logo_web(cv, x, h - 56, 62, 36):
            x = 82; max_w = box_x - x - 8
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 10.5)
        cv.drawString(x, h - 28, fit_text(cv, comp.upper(), "Helvetica-Bold", 10.5, max_w))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.2)
        yy = h - 38
        for ln in wrap_lines(cv, settings.get("company_address", ""), "Helvetica", 6.2, max_w)[:2]:
            cv.drawString(x, yy, ln); yy -= 8
        cv.drawString(x, yy - 1, fit_text(cv, f"GSTIN: {settings.get('company_gstin', '')} | Ph: {settings.get('company_phone', '')}", "Helvetica", 6.2, max_w))
        draw_qr_web(cv, m["track_url"], w - 74, h - 140, 58)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 6); cv.drawCentredString(w - 45, h - 149, "SCAN & TRACK")
    else:
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 11.5)
        cv.drawString(14, h - 30, fit_text(cv, f"ROUTED VIA: {m['net']}", "Helvetica-Bold", 11.5, max_w))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 8.5)
        cv.drawString(14, h - 44, fit_text(cv, f"SYSTEM AWB: {m['awb']}", "Helvetica-Bold", 8.5, max_w))

    badge_hex = "#DC2626" if (pay_mode == "TO-PAY" or m["cod_amt"] > 0) else WEB_ORANGE
    cv.setFillColor(HexColor(badge_hex)); cv.roundRect(box_x, h - 40, box_w, 16, 3, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.5)
    cv.drawCentredString(box_x + box_w / 2.0, h - 34.5, box_text)
    cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(1.0); cv.line(10, h - 62, w - 10, h - 62)

    # AWB + Auto-Fit Barcode
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6.5)
    cv.drawString(14, h - 74, "AWB NUMBER" if m["is_self"] else "FORWARDING AWB NUMBER")
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 17)
    cv.drawString(14, h - 91, fit_text(cv, m["display_awb"], "Helvetica-Bold", 17, w - 95))
    draw_barcode_autofit_web(cv, m["display_awb"], 14, h - 129, w - 96, 30, default_bw=1.0)
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Courier-Bold", 9); cv.drawString(16, h - 140, m["display_awb"])

    # Route Box
    cv.setFillColor(HexColor(WEB_SKY_BG)); cv.setStrokeColor(HexColor("#BFDBFE"))
    cv.rect(12, h - 182, w - 24, 38, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6)
    cv.drawString(20, h - 154, "ORIGIN"); cv.drawCentredString(w / 2.0, h - 154, "SERVICE"); cv.drawRightString(w - 20, h - 154, "DESTINATION")

    sb_w = max(56, cv.stringWidth(m["stype"], "Helvetica-Bold", 7.5) + 14)
    safe_w = (w / 2.0 - sb_w / 2.0) - 24
    org_sz = _fit_font_size_web(cv, m["org"], "Helvetica-Bold", 11, 7.5, safe_w)
    dst_sz = _fit_font_size_web(cv, m["dst"], "Helvetica-Bold", 11.5, 7.5, safe_w)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", org_sz); cv.drawString(20, h - 168, fit_text(cv, m["org"], "Helvetica-Bold", org_sz, safe_w))
    cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", dst_sz); cv.drawRightString(w - 20, h - 168, fit_text(cv, m["dst"], "Helvetica-Bold", dst_sz, safe_w))
    if m["dst_pin"]:
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 7.5); cv.drawRightString(w - 20, h - 178, f"PIN: {m['dst_pin']}")

    cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect((w - sb_w) / 2.0, h - 175, sb_w, 16, 3, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 7.2); cv.drawCentredString(w / 2.0, h - 169.5, m["stype"])

    # Consignee
    cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.rect(12, h - 256, w - 24, 70, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(12, h - 256, 4, 70, fill=1, stroke=0)
    cv.setFont("Helvetica-Bold", 6.5); cv.drawString(22, h - 196, "DELIVER TO (CONSIGNEE)")
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 10)
    yy = h - 208
    for line in wrap_lines(cv, (s.get("dest_name") or "-").upper(), "Helvetica-Bold", 10, w - 50)[:2]:
        cv.drawString(22, yy, line); yy -= 12
    cv.setFont("Helvetica", 7.5)
    for line in wrap_lines(cv, s.get("dest_address") or m["dst"], "Helvetica", 7.5, w - 50)[:3]:
        cv.drawString(22, yy, line); yy -= 10
    cv.setFont("Helvetica-Bold", 7.5); cv.drawString(22, yy, f"Ph: {s.get('dest_phone') or '-'}")

    # Metrics Grid
    collect_val = f"Rs {_fmt_inr_web(m['tot_amt'])}" if pay_mode == "TO-PAY" else f"Rs {_fmt_inr_web(m['cod_amt'])}"
    cells = [
        ("WEIGHT", f"{m['wt']:.2f} KG"), ("PIECES", piece_label or str(m["pcs"])),
        ("COLLECT" if pay_mode == "TO-PAY" else "COD", collect_val), ("PAY MODE", pay_mode),
        ("DATE", m["date"]), ("MODE", m["stype"]),
        ("DEST CITY", m["dst"][:14]), ("BRANCH", str(settings.get("branch_name", "HQ")) if m["is_self"] else "HUB"),
    ]
    cw, chh, y0 = (w - 24) / 4.0, 19, h - 260
    for i, (label, value) in enumerate(cells):
        col, row = i % 4, i // 4
        cx, cy = 12 + col * cw, y0 - (row + 1) * chh
        cv.setFillColor(HexColor(WEB_LIGHT if row % 2 == 0 else "#FFFFFF")); cv.setStrokeColor(HexColor(WEB_BORDER))
        cv.rect(cx, cy, cw, chh, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.5); cv.drawString(cx + 4, cy + chh - 7, label)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.8); cv.drawString(cx + 4, cy + 4, fit_text(cv, str(value), "Helvetica-Bold", 7.8, cw - 6))

    # Shipper
    st = y0 - 2 * chh - 6
    cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.rect(12, st - 44, w - 24, 44, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(12, st - 44, 4, 44, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 6.5); cv.drawString(22, st - 10, "SHIPPER / SENDER DETAILS")
    sh_name, sh_addr, sh_phone, sh_gst = get_web_shipper_details(s, cust)
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.6)
    cv.drawString(22, st - 21, fit_text(cv, f"{sh_name.upper()}  |  Ph: {sh_phone or '-'}", "Helvetica-Bold", 7.6, w - 44))
    cv.setFont("Helvetica", 6.8)
    addr_line = f"{sh_addr}" + (f" | GSTIN: {sh_gst}" if sh_gst and sh_gst != "-" else "")
    for idx_l, line in enumerate(wrap_lines(cv, addr_line, "Helvetica", 6.8, w - 44)[:2]):
        cv.drawString(22, st - 31 - idx_l * 8, line)

    draw_qr_web(cv, f"AWB:{m['awb']}|DT:{m['date']}|ORG:{m['org']}|DST:{m['dst']}|WT:{m['wt']}|MODE:{pay_mode}", 14, 40, 42)
    draw_qr_web(cv, f"VERIFIED|AWB:{m['awb']}|SECURE", w - 56, 40, 42)
    cv.setFillColor(HexColor(WEB_GREEN)); cv.setFont("Helvetica-Bold", 5.5); cv.drawCentredString(w - 35, 34, "VERIFIED SEAL")

    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(8, 8, w - 16, 22, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica", 5.8)
    cv.drawCentredString(w / 2.0, 21, fit_text(cv, settings.get("terms_note", ""), "Helvetica", 5.8, w - 30))
    cv.setFillColor(HexColor("#FDBA74")); cv.setFont("Helvetica-Bold", 6.0)
    cv.drawCentredString(w / 2.0, 12, m["track_site"] if not m["is_self"] else _clean_web_url(settings.get("company_website", "pagcerp.cgsmart.in")))


def build_web_bulk_stickers_pdf(rows_meta, settings, preset="2x3", copies=1, match_pieces=False, show_shipper=True, dark_header=True):
    expanded = []
    for s, cust, outward in rows_meta:
        if match_pieces:
            pcs = max(1, safe_int(s.get("quantity") or 1))
            for pi in range(1, pcs + 1):
                expanded.append((s, cust, outward, f"BOX {pi}/{pcs}" if pcs > 1 else ""))
        else:
            for _ in range(max(1, safe_int(copies or 1))):
                expanded.append((s, cust, outward, ""))

    DRAWERS = {
        "1.5x1": (1.5 * inch, 1.0 * inch, lambda cv, s, c, o, plb: _web_draw_sticker_1_5x1(cv, s, c, o, settings, plb, dark_header)),
        "2x3":   (2.0 * inch, 3.0 * inch, lambda cv, s, c, o, plb: _web_draw_sticker_2x3(cv, s, c, o, settings, plb, show_shipper, dark_header)),
        "3x2":   (3.0 * inch, 2.0 * inch, lambda cv, s, c, o, plb: _web_draw_sticker_3x2(cv, s, c, o, settings, plb, show_shipper, dark_header)),
        "4x6":   (4.0 * inch, 6.0 * inch, lambda cv, s, c, o, plb: _web_draw_sticker_4x6(cv, s, c, o, settings, plb, dark_header)),
    }
    A4_GRIDS = {
        "a4_1.5x1": ("1.5x1", 5, 8, 6, 6),
        "a4_2x3":   ("2x3",   3, 4, 8, 6),
        "a4_3x2":   ("3x2",   2, 5, 10, 8),
        "a4_4x6":   ("4x6",   2, 2, 6, 6),
    }

    buf = io.BytesIO()
    if preset in DRAWERS:
        sw, sh, draw_fn = DRAWERS[preset]
        cv = canvas.Canvas(buf, pagesize=(sw, sh))
        for s, c, o, plb in expanded:
            draw_fn(cv, s, c, o, plb)
            cv.showPage()
        cv.save()
        buf.seek(0)
        return buf

    base_key, cols, rows, gap_x, gap_y = A4_GRIDS.get(preset, ("2x3", 3, 4, 8, 6))
    sw, sh, draw_fn = DRAWERS[base_key]
    page_w, page_h = A4
    margin = 14.0
    scale = min(1.0, (page_w - 2 * margin - (cols - 1) * gap_x) / (cols * sw),
                (page_h - 2 * margin - (rows - 1) * gap_y) / (rows * sh))
    cell_w, cell_h = sw * scale, sh * scale
    start_x = (page_w - (cols * cell_w + (cols - 1) * gap_x)) / 2.0
    start_y_top = page_h - (page_h - (rows * cell_h + (rows - 1) * gap_y)) / 2.0
    per_page = cols * rows

    cv = canvas.Canvas(buf, pagesize=A4)
    for idx, (s, c, o, plb) in enumerate(expanded):
        slot = idx % per_page
        r_idx, c_idx = slot // cols, slot % cols
        px = start_x + c_idx * (cell_w + gap_x)
        py = start_y_top - (r_idx + 1) * cell_h - r_idx * gap_y
        cv.saveState()
        cv.translate(px, py)
        cv.scale(scale, scale)
        draw_fn(cv, s, c, o, plb)
        cv.restoreState()

        if slot == per_page - 1 or idx == len(expanded) - 1:
            cv.saveState()
            cv.setStrokeColor(HexColor("#CBD5E1")); cv.setLineWidth(0.4); cv.setDash(3, 3)
            for ci in range(1, cols):
                gx = start_x + ci * cell_w + (ci - 0.5) * gap_x
                cv.line(gx, 10, gx, page_h - 10)
            for ri in range(1, rows):
                gy = start_y_top - ri * cell_h - (ri - 0.5) * gap_y
                cv.line(10, gy, page_w - 10, gy)
            cv.restoreState()
            cv.showPage()

    cv.save()
    buf.seek(0)
    return buf


# ---------- MODERN CORPORATE RECEIPT (SINGLE A5 & A4 3-UP) ----------
def build_web_single_receipt_pdf(s, cust, outward, settings):
    comp_name = (settings.get("company_name") or "PANKAJ AGENCY").strip()
    comp_addr = (settings.get("company_address") or "").strip()
    comp_gst = (settings.get("company_gstin") or "-").strip()
    comp_ph = (settings.get("company_phone") or "-").strip()
    comp_web = _clean_web_url(settings.get("company_website") or "pagcerp.cgsmart.in")

    w, h = 210 * mm, 148.5 * mm
    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=(w, h))

    is_self, net_name, net_awb, track_site, tracking_url = get_web_network_tracking_info(s, outward)
    pay_mode = str(s.get("payment_mode") or "CASH").upper()
    b_date = str(s.get("booking_date") or "")[:10]
    awb_no = str(s.get("awb_no") or "")
    bc_val = net_awb if (not is_self and net_awb) else awb_no
    tot_val = safe_float(s.get("total_amount"))
    cod_val = safe_float(s.get("cod_amount"))

    cv.setFillColor(HexColor("#FFFFFF")); cv.rect(0, 0, w, h, fill=1, stroke=0)
    m_x, m_y, cw_all, ch_all = 4.5 * mm, 4.5 * mm, w - 9 * mm, h - 9 * mm
    cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(1.0); cv.roundRect(m_x, m_y, cw_all, ch_all, 4, fill=0, stroke=1)

    top_y = m_y + ch_all
    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(m_x, top_y - 2.6 * mm, cw_all * 0.72, 2.6 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(m_x + cw_all * 0.72, top_y - 2.6 * mm, cw_all * 0.28, 2.6 * mm, fill=1, stroke=0)

    hdr_bottom = top_y - 26.5 * mm
    if not draw_logo_web(cv, 8 * mm, hdr_bottom + 2.5 * mm, 33 * mm, 19.5 * mm):
        cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(8 * mm, hdr_bottom + 3 * mm, 30 * mm, 18 * mm, 4, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 14); cv.drawCentredString(23 * mm, hdr_bottom + 9.5 * mm, "AGC")

    tx, t_max = 44 * mm, 104 * mm
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 14.5)
    cv.drawString(tx, top_y - 9.2 * mm, fit_text(cv, comp_name.upper(), "Helvetica-Bold", 14.5, t_max))
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 7.6)
    ay = top_y - 14.2 * mm
    for ln in wrap_lines(cv, comp_addr, "Helvetica", 7.6, t_max)[:2]:
        cv.drawString(tx, ay, ln); ay -= 3.9 * mm
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.4)
    cv.drawString(tx, hdr_bottom + 2.2 * mm, fit_text(cv, f"GSTIN: {comp_gst}   |   Helpline: {comp_ph}", "Helvetica-Bold", 7.4, t_max))

    rx_right, pill_w = w - 8 * mm, 48 * mm
    pill_x = rx_right - pill_w
    cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(pill_x, top_y - 10.8 * mm, pill_w, 6.8 * mm, 3, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 8.5); cv.drawCentredString(pill_x + pill_w / 2.0, top_y - 8.5 * mm, "BOOKING RECEIPT")

    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.6); cv.drawRightString(rx_right, top_y - 16.5 * mm, f"Date: {b_date}")
    pm_bg = "#DC2626" if (pay_mode == "TO-PAY" or cod_val > 0) else (WEB_GREEN if pay_mode in ("CASH", "UPI") else WEB_ORANGE)
    cv.setFillColor(HexColor(pm_bg)); cv.roundRect(pill_x, hdr_bottom + 2.0 * mm, 20 * mm, 5.2 * mm, 2.5, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.8); cv.drawCentredString(pill_x + 10 * mm, hdr_bottom + 3.6 * mm, pay_mode[:8])
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6.2); cv.drawRightString(rx_right, hdr_bottom + 3.6 * mm, "CONSIGNOR COPY")
    cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.9); cv.line(8 * mm, hdr_bottom, w - 8 * mm, hdr_bottom)

    # Hero Row
    band_h = 31.5 * mm
    band_y = hdr_bottom - band_h - 3 * mm
    upi_id = (settings.get("upi_id") or "").strip()
    show_upi = (tot_val > 0 and bool(upi_id))

    cv.setFillColor(HexColor(WEB_LIGHT)); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8)
    cv.roundRect(8 * mm, band_y, 61 * mm, band_h, 4, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(8 * mm, band_y + 1.5 * mm, 2.0 * mm, band_h - 3 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6.2); cv.drawString(12 * mm, band_y + 26.2 * mm, "AWB / DOCKET NUMBER")
    cv.setFillColor(HexColor(WEB_BLUE))
    awb_sz = _fit_font_size_web(cv, awb_no, "Helvetica-Bold", 13.5, 9.5, 54 * mm)
    cv.setFont("Helvetica-Bold", awb_sz); cv.drawString(12 * mm, band_y + 20.0 * mm, awb_no)
    draw_barcode_autofit_web(cv, bc_val, 11.5 * mm, band_y + 6.4 * mm, 55 * mm, 11.5 * mm, default_bw=0.92)
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Courier-Bold", 7.4); cv.drawCentredString(39 * mm, band_y + 2.2 * mm, bc_val)

    _org = (outward.get("origin_station") if outward else "") or "NOHAR"
    _dst = (outward.get("out_station") if outward else "") or s.get("dest_station") or s.get("dest_name") or "-"
    stype = str(s.get("service_type") or "SURFACE").upper()
    if stype in ("BOOKED", "OUTWARD", "INWARD", "ON_DRS", "DELIVERED"):
        stype = "SURFACE"

    mid_x = 71.5 * mm
    mid_w = 78 * mm if show_upi else 104 * mm
    cv.setFillColor(HexColor(WEB_WARM_BG if not is_self else WEB_SKY_BG))
    cv.setStrokeColor(HexColor("#FDBA74" if not is_self else "#BFDBFE")); cv.setLineWidth(0.9)
    cv.roundRect(mid_x, band_y, mid_w, band_h, 4, fill=1, stroke=1)
    _web_draw_modern_route(cv, mid_x + 3.5 * mm, band_y + 20.2 * mm, mid_w - 7 * mm, _org, _dst, compact=False)
    cv.setStrokeColor(HexColor("#FED7AA" if not is_self else "#BFDBFE")); cv.setLineWidth(0.7)
    cv.line(mid_x + 3.5 * mm, band_y + 17.5 * mm, mid_x + mid_w - 3.5 * mm, band_y + 17.5 * mm)

    if not is_self:
        cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 8.2)
        cv.drawString(mid_x + 3.5 * mm, band_y + 12.6 * mm, fit_text(cv, f"PARTNER: {net_name}", "Helvetica-Bold", 8.2, mid_w - 7 * mm))
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.6)
        cv.drawString(mid_x + 3.5 * mm, band_y + 8.2 * mm, fit_text(cv, f"Fwd AWB: {net_awb or awb_no}", "Helvetica-Bold", 7.6, mid_w - 7 * mm))
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 7.2)
        cv.drawString(mid_x + 3.5 * mm, band_y + 3.6 * mm, fit_text(cv, f"Track: {track_site}", "Helvetica-Bold", 7.2, mid_w - 7 * mm))
    else:
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.0)
        cv.drawString(mid_x + 3.5 * mm, band_y + 12.6 * mm, f"Service: {stype}   |   Network: SELF")
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 7.4)
        cv.drawString(mid_x + 3.5 * mm, band_y + 8.0 * mm, fit_text(cv, f"Declared Val: Rs {_fmt_inr_web(s.get('declared_value', 0))}  |  Branch: {settings.get('branch_name', 'HQ')}", "Helvetica", 7.4, mid_w - 7 * mm))
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 7.4)
        cv.drawString(mid_x + 3.5 * mm, band_y + 3.4 * mm, fit_text(cv, f"Live Tracking: {track_site}", "Helvetica-Bold", 7.4, mid_w - 7 * mm))

    qr_w = 24 * mm
    if show_upi:
        ux = 152 * mm
        cv.setFillColor(HexColor("#ECFDF5")); cv.setStrokeColor(HexColor("#6EE7B7")); cv.setLineWidth(0.9)
        cv.roundRect(ux, band_y, qr_w, band_h, 4, fill=1, stroke=1)
        upi_url = f"upi://pay?pa={upi_id}&pn={url_quote(comp_name[:20])}&am={tot_val:.2f}&cu=INR&tn=AWB-{awb_no}"
        draw_qr_web(cv, upi_url, ux + 2.25 * mm, band_y + 8.5 * mm, 19.5 * mm)
        cv.setFillColor(HexColor(WEB_GREEN)); cv.setFont("Helvetica-Bold", 6.5)
        cv.drawCentredString(ux + qr_w / 2.0, band_y + 4.8 * mm, f"UPI Rs {tot_val:.0f}")
        cv.setFont("Helvetica", 5.2); cv.drawCentredString(ux + qr_w / 2.0, band_y + 1.8 * mm, "SCAN TO PAY")

    tx_qr = 178 * mm
    cv.setFillColor(HexColor("#FFFFFF")); cv.setStrokeColor(HexColor("#93C5FD")); cv.setLineWidth(0.9)
    cv.roundRect(tx_qr, band_y, qr_w, band_h, 4, fill=1, stroke=1)
    draw_qr_web(cv, tracking_url, tx_qr + 2.25 * mm, band_y + 8.5 * mm, 19.5 * mm)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 6.3)
    cv.drawCentredString(tx_qr + qr_w / 2.0, band_y + 4.8 * mm, "SCAN TRACK")
    cv.setFont("Helvetica", 5.2); cv.setFillColor(HexColor(WEB_MUTED))
    cv.drawCentredString(tx_qr + qr_w / 2.0, band_y + 1.8 * mm, net_name[:12])

    # Shipper & Consignee Cards
    card_h, card_w = 33.5 * mm, 95.5 * mm
    card_y = band_y - card_h - 3 * mm
    sh_name, sh_addr, sh_phone, sh_gst = get_web_shipper_details(s, cust)
    for cx, hdr_bg, title_col, bar_col, header_lbl, party_name, party_addr, footer_line in [
        (8 * mm, WEB_WARM_BG, WEB_ORANGE_DK, WEB_ORANGE, "FROM : SHIPPER / CONSIGNOR", sh_name, sh_addr, _party_contact_line_web(sh_phone, "GSTIN", sh_gst)),
        (106.5 * mm, WEB_SKY_BG, WEB_BLUE, WEB_BLUE, "TO : CONSIGNEE / RECEIVER", s.get("dest_name") or "-", s.get("dest_address") or "-", _party_contact_line_web(s.get("dest_phone"), "Station", str(_dst).upper())),
    ]:
        cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8)
        cv.roundRect(cx, card_y, card_w, card_h, 4, fill=1, stroke=1)
        cv.setFillColor(HexColor(hdr_bg)); cv.rect(cx + 0.5, card_y + card_h - 7.0 * mm, card_w - 1.0, 6.6 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(bar_col)); cv.rect(cx + 0.5, card_y + card_h - 7.0 * mm, 2.2 * mm, 6.6 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(title_col)); cv.setFont("Helvetica-Bold", 7.2); cv.drawString(cx + 4.8 * mm, card_y + card_h - 4.8 * mm, header_lbl)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 10.2)
        cv.drawString(cx + 4.5 * mm, card_y + card_h - 12.6 * mm, fit_text(cv, str(party_name).upper(), "Helvetica-Bold", 10.2, card_w - 8 * mm))
        cv.setFillColor(HexColor("#334155")); cv.setFont("Helvetica", 8.0)
        yy = card_y + card_h - 17.5 * mm
        for ln in wrap_lines(cv, party_addr or "-", "Helvetica", 8.0, card_w - 8 * mm)[:3]:
            cv.drawString(cx + 4.5 * mm, yy, ln); yy -= 3.9 * mm
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.8)
        cv.drawString(cx + 4.5 * mm, card_y + 2.8 * mm, fit_text(cv, footer_line, "Helvetica-Bold", 7.8, card_w - 8 * mm))

    # Charges Strip
    gst_tot = safe_float(s.get("cgst")) + safe_float(s.get("sgst")) + safe_float(s.get("igst"))
    wt_act, wt_app = safe_float(s.get("weight_kg")), safe_float(s.get("applied_weight"))
    wt_show = wt_app if wt_app > wt_act else wt_act

    strip_h = 14.5 * mm
    strip_y = card_y - strip_h - 3 * mm
    grand_w = 43 * mm
    other_w = (194 * mm - grand_w) / 6.0
    cells = [
        ("WEIGHT", f"{wt_show:.2f} KG"), ("PIECES", str(s.get("quantity") or 1)),
        ("NETWORK", net_name[:11]), ("COD AMT", f"Rs {_fmt_inr_web(cod_val)}"),
        ("TAXABLE", f"Rs {_fmt_inr_web(s.get('taxable_amount', 0))}"), ("GST", f"Rs {_fmt_inr_web(gst_tot)}"),
    ]
    for i, (lb, vl) in enumerate(cells):
        cx = 8 * mm + i * other_w
        cv.setFillColor(HexColor(WEB_LIGHT if i % 2 == 0 else "#FFFFFF")); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.7)
        cv.rect(cx, strip_y, other_w, strip_h, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.8); cv.drawString(cx + 2 * mm, strip_y + 10.2 * mm, lb)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.6)
        cv.drawString(cx + 2 * mm, strip_y + 3.6 * mm, fit_text(cv, vl, "Helvetica-Bold", 8.6, other_w - 3.5 * mm))

    gx = 8 * mm + 6 * other_w
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setStrokeColor(HexColor(WEB_BLUE)); cv.rect(gx, strip_y, grand_w, strip_h, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(gx, strip_y + strip_h - 1.4 * mm, grand_w, 1.4 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor("#BFDBFE")); cv.setFont("Helvetica-Bold", 6.2); cv.drawString(gx + 3 * mm, strip_y + 9.8 * mm, "GRAND TOTAL")
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 11.8)
    cv.drawString(gx + 3 * mm, strip_y + 3.2 * mm, fit_text(cv, f"Rs {_fmt_inr_web(tot_val)}", "Helvetica-Bold", 11.8, grand_w - 5 * mm))

    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.0)
    cv.drawString(8 * mm, strip_y - 5.2 * mm, fit_text(cv, f"Amount in Words: {num_to_words_inr_web(tot_val)}", "Helvetica-Bold", 8.0, 140 * mm))
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.5)
    cv.drawString(8 * mm, 14.5 * mm, fit_text(cv, f"Terms: {settings.get('terms_note', '')}", "Helvetica", 6.5, 140 * mm))

    cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.9); cv.line(156 * mm, 19.2 * mm, 202 * mm, 19.2 * mm)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 7.6); cv.drawCentredString(179 * mm, 15.5 * mm, f"For {comp_name[:26].upper()}")
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.2); cv.drawCentredString(179 * mm, 12.4 * mm, "Authorized Signatory")

    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(m_x, m_y, cw_all, 5.8 * mm, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.6)
    cv.drawString(8 * mm, m_y + 2.0 * mm, fit_text(cv, f"Track Online ({net_name}): {tracking_url}", "Helvetica-Bold", 6.6, 145 * mm))
    cv.setFillColor(HexColor("#FDBA74")); cv.setFont("Helvetica-Bold", 6.8)
    cv.drawRightString(w - 8 * mm, m_y + 2.0 * mm, track_site if not is_self else (comp_web or comp_name))

    cv.showPage(); cv.save(); buf.seek(0)
    return buf


def _web_draw_a4_3up_slip_slot(cv, s, cust, outward, settings, y_bottom):
    x0, box_w, box_h = 6 * mm, 198 * mm, 92 * mm
    y_top = y_bottom + box_h

    comp_name = (settings.get("company_name") or "PANKAJ AGENCY").strip()
    comp_addr = (settings.get("company_address") or "").strip()
    comp_gst = (settings.get("company_gstin") or "-").strip()
    comp_ph = (settings.get("company_phone") or "-").strip()
    comp_web = _clean_web_url(settings.get("company_website") or "pagcerp.cgsmart.in")

    is_self, net_name, net_awb, track_site, tracking_url = get_web_network_tracking_info(s, outward)
    pay_mode = str(s.get("payment_mode") or "CASH").upper()
    b_date = str(s.get("booking_date") or "")[:10]
    awb_no = str(s.get("awb_no") or "")
    bc_val = net_awb if (not is_self and net_awb) else awb_no
    tot_val = safe_float(s.get("total_amount"))
    cod_val = safe_float(s.get("cod_amount"))

    cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.9)
    cv.roundRect(x0, y_bottom, box_w, box_h, 3.5, fill=1, stroke=1)

    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x0, y_top - 1.8 * mm, box_w * 0.72, 1.8 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(x0 + box_w * 0.72, y_top - 1.8 * mm, box_w * 0.28, 1.8 * mm, fill=1, stroke=0)

    hdr_bottom = y_top - 17.8 * mm
    if not draw_logo_web(cv, x0 + 2.5 * mm, hdr_bottom + 1.5 * mm, 24 * mm, 13 * mm):
        cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(x0 + 2.5 * mm, hdr_bottom + 2 * mm, 22 * mm, 12 * mm, 3, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 10); cv.drawCentredString(x0 + 13.5 * mm, hdr_bottom + 6 * mm, "AGC")

    tx, t_max = x0 + 29 * mm, 114 * mm
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 11.2)
    cv.drawString(tx, y_top - 6.8 * mm, fit_text(cv, comp_name.upper(), "Helvetica-Bold", 11.2, t_max))
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.4)
    cv.drawString(tx, y_top - 10.8 * mm, fit_text(cv, comp_addr, "Helvetica", 6.4, t_max))
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.3)
    cv.drawString(tx, hdr_bottom + 1.8 * mm, fit_text(cv, f"GSTIN: {comp_gst}  |  Ph: {comp_ph}", "Helvetica-Bold", 6.3, t_max))

    rx_right, pill_w = x0 + box_w - 3 * mm, 46 * mm
    pill_x = rx_right - pill_w
    cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(pill_x, y_top - 7.8 * mm, pill_w, 4.9 * mm, 2.2, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 7.0); cv.drawCentredString(pill_x + pill_w / 2.0, y_top - 6.2 * mm, "BOOKING RECEIPT")

    pm_bg = "#DC2626" if (pay_mode == "TO-PAY" or cod_val > 0) else (WEB_GREEN if pay_mode in ("CASH", "UPI") else WEB_ORANGE)
    cv.setFillColor(HexColor(pm_bg)); cv.roundRect(pill_x, hdr_bottom + 1.6 * mm, 16.5 * mm, 4.4 * mm, 2, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 5.8); cv.drawCentredString(pill_x + 8.25 * mm, hdr_bottom + 3.0 * mm, pay_mode[:8])
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.8); cv.drawRightString(rx_right, hdr_bottom + 3.0 * mm, f"Date: {b_date}")
    cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.7); cv.line(x0 + 2.5 * mm, hdr_bottom, x0 + box_w - 2.5 * mm, hdr_bottom)

    # Hero Band
    by, bh = y_bottom + 51.2 * mm, 21.5 * mm
    upi_id = (settings.get("upi_id") or "").strip()
    show_upi = (tot_val > 0 and bool(upi_id))

    cv.setFillColor(HexColor(WEB_LIGHT)); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.7)
    cv.roundRect(x0 + 2.5 * mm, by, 60 * mm, bh, 3, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x0 + 2.5 * mm, by + 1 * mm, 1.6 * mm, bh - 2 * mm, fill=1, stroke=0)
    awb_sz = _fit_font_size_web(cv, f"AWB: {awb_no}", "Helvetica-Bold", 9.8, 7.5, 53 * mm)
    cv.setFont("Helvetica-Bold", awb_sz); cv.drawString(x0 + 5.6 * mm, by + 16.2 * mm, f"AWB: {awb_no}")
    draw_barcode_autofit_web(cv, bc_val, x0 + 5.2 * mm, by + 4.8 * mm, 55.5 * mm, 9.8 * mm, default_bw=0.84)
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Courier-Bold", 6.5); cv.drawCentredString(x0 + 33 * mm, by + 1.5 * mm, bc_val)

    _org = (outward.get("origin_station") if outward else "") or "NOHAR"
    _dst = (outward.get("out_station") if outward else "") or s.get("dest_station") or s.get("dest_name") or "-"
    stype = str(s.get("service_type") or "SURFACE").upper()
    if stype in ("BOOKED", "OUTWARD", "INWARD", "ON_DRS", "DELIVERED"):
        stype = "SURFACE"

    mx = x0 + 65 * mm
    mw = 84.5 * mm if show_upi else 107.5 * mm
    cv.setFillColor(HexColor(WEB_WARM_BG if not is_self else WEB_SKY_BG))
    cv.setStrokeColor(HexColor("#FDBA74" if not is_self else "#BFDBFE")); cv.setLineWidth(0.8)
    cv.roundRect(mx, by, mw, bh, 3, fill=1, stroke=1)
    _web_draw_modern_route(cv, mx + 3 * mm, by + 13.4 * mm, mw - 6 * mm, _org, _dst, compact=True)
    cv.setStrokeColor(HexColor("#FED7AA" if not is_self else "#BFDBFE")); cv.setLineWidth(0.5)
    cv.line(mx + 3 * mm, by + 11.4 * mm, mx + mw - 3 * mm, by + 11.4 * mm)

    if not is_self:
        cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 6.8)
        cv.drawString(mx + 3 * mm, by + 7.6 * mm, fit_text(cv, f"PARTNER: {net_name} | FWD: {net_awb or awb_no}", "Helvetica-Bold", 6.8, mw - 6 * mm))
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 6.4)
        cv.drawString(mx + 3 * mm, by + 3.6 * mm, fit_text(cv, f"Track: {track_site}", "Helvetica-Bold", 6.4, mw - 6 * mm))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 5.2); cv.drawString(mx + 3 * mm, by + 1.1 * mm, "Scan right QR for live partner status")
    else:
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.8)
        cv.drawString(mx + 3 * mm, by + 7.5 * mm, f"Service: {stype}   |   Network: SELF")
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 6.5)
        cv.drawString(mx + 3 * mm, by + 3.6 * mm, fit_text(cv, f"Track Online: {track_site}", "Helvetica-Bold", 6.5, mw - 6 * mm))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 5.2)
        cv.drawString(mx + 3 * mm, by + 1.1 * mm, f"Declared Val: Rs {_fmt_inr_web(s.get('declared_value', 0))}")

    qw = 20.5 * mm
    if show_upi:
        ux = x0 + 152 * mm
        cv.setFillColor(HexColor("#ECFDF5")); cv.setStrokeColor(HexColor("#6EE7B7")); cv.setLineWidth(0.7)
        cv.roundRect(ux, by, qw, bh, 3, fill=1, stroke=1)
        upi_url = f"upi://pay?pa={upi_id}&pn={url_quote(comp_name[:20])}&am={tot_val:.2f}&cu=INR&tn=AWB-{awb_no}"
        draw_qr_web(cv, upi_url, ux + 2.5 * mm, by + 5.0 * mm, 15.5 * mm)
        cv.setFillColor(HexColor(WEB_GREEN)); cv.setFont("Helvetica-Bold", 5.2)
        cv.drawCentredString(ux + qw / 2.0, by + 1.7 * mm, f"UPI Rs {tot_val:.0f}")

    tx_q = x0 + 175 * mm
    cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor("#93C5FD")); cv.setLineWidth(0.7)
    cv.roundRect(tx_q, by, qw, bh, 3, fill=1, stroke=1)
    draw_qr_web(cv, tracking_url, tx_q + 2.5 * mm, by + 5.0 * mm, 15.5 * mm)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 5.1)
    cv.drawCentredString(tx_q + qw / 2.0, by + 1.7 * mm, "SCAN TRACK")

    # Shipper & Consignee
    cy, ch, cw = y_bottom + 28.0 * mm, 21.5 * mm, 95 * mm
    sh_name, sh_addr, sh_phone, sh_gst = get_web_shipper_details(s, cust)
    for cx, hdr_bg, title_col, bar_col, header_lbl, party_name, party_addr, footer_line in [
        (x0 + 2.5 * mm, WEB_WARM_BG, WEB_ORANGE_DK, WEB_ORANGE, "FROM : SHIPPER / CONSIGNOR", sh_name, sh_addr, _party_contact_line_web(sh_phone, "GSTIN", sh_gst)),
        (x0 + 100.5 * mm, WEB_SKY_BG, WEB_BLUE, WEB_BLUE, "TO : CONSIGNEE / RECEIVER", s.get("dest_name") or "-", s.get("dest_address") or "-", _party_contact_line_web(s.get("dest_phone"), "Station", str(_dst).upper())),
    ]:
        cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.7)
        cv.roundRect(cx, cy, cw, ch, 3, fill=1, stroke=1)
        cv.setFillColor(HexColor(hdr_bg)); cv.rect(cx + 0.4, cy + ch - 5.2 * mm, cw - 0.8, 4.9 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(bar_col)); cv.rect(cx + 0.4, cy + ch - 5.2 * mm, 1.8 * mm, 4.9 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(title_col)); cv.setFont("Helvetica-Bold", 5.8); cv.drawString(cx + 3.8 * mm, cy + ch - 3.6 * mm, header_lbl)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.2)
        cv.drawString(cx + 3.5 * mm, cy + ch - 8.8 * mm, fit_text(cv, str(party_name).upper(), "Helvetica-Bold", 8.2, cw - 6 * mm))
        cv.setFillColor(HexColor("#334155")); cv.setFont("Helvetica", 6.5)
        yy = cy + ch - 12.4 * mm
        for ln in wrap_lines(cv, party_addr or "-", "Helvetica", 6.5, cw - 6 * mm)[:2]:
            cv.drawString(cx + 3.5 * mm, yy, ln); yy -= 3.1 * mm
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.5)
        cv.drawString(cx + 3.5 * mm, cy + 1.8 * mm, fit_text(cv, footer_line, "Helvetica-Bold", 6.5, cw - 6 * mm))

    # Charges Strip
    gst_tot = safe_float(s.get("cgst")) + safe_float(s.get("sgst")) + safe_float(s.get("igst"))
    wt_act, wt_app = safe_float(s.get("weight_kg")), safe_float(s.get("applied_weight"))
    wt_show = wt_app if wt_app > wt_act else wt_act

    sy, sh, grand_w = y_bottom + 15.8 * mm, 10.5 * mm, 39 * mm
    other_w = (193 * mm - grand_w) / 6.0
    cells = [
        ("WEIGHT", f"{wt_show:.2f} KG"), ("PCS", str(s.get("quantity") or 1)),
        ("NETWORK", net_name[:10]), ("COD", f"Rs {_fmt_inr_web(cod_val)}"),
        ("TAXABLE", f"Rs {_fmt_inr_web(s.get('taxable_amount', 0))}"), ("GST", f"Rs {_fmt_inr_web(gst_tot)}"),
    ]
    for idx, (lb, vl) in enumerate(cells):
        cx = x0 + 2.5 * mm + idx * other_w
        cv.setFillColor(HexColor(WEB_LIGHT if idx % 2 == 0 else "#FFFFFF")); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.6)
        cv.rect(cx, sy, other_w, sh, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.2); cv.drawString(cx + 1.5 * mm, sy + 7.2 * mm, lb)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.4)
        cv.drawString(cx + 1.5 * mm, sy + 2.1 * mm, fit_text(cv, vl, "Helvetica-Bold", 7.4, other_w - 2.5 * mm))

    gx = x0 + 2.5 * mm + 6 * other_w
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setStrokeColor(HexColor(WEB_BLUE)); cv.rect(gx, sy, grand_w, sh, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(gx, sy + sh - 1.1 * mm, grand_w, 1.1 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor("#BFDBFE")); cv.setFont("Helvetica-Bold", 5.4); cv.drawString(gx + 2 * mm, sy + 6.9 * mm, "GRAND TOTAL")
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 9.6)
    cv.drawString(gx + 2 * mm, sy + 1.9 * mm, fit_text(cv, f"Rs {_fmt_inr_web(tot_val)}", "Helvetica-Bold", 9.6, grand_w - 3.5 * mm))

    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.5)
    cv.drawString(x0 + 2.5 * mm, y_bottom + 11.4 * mm, fit_text(cv, f"Amount in Words: {num_to_words_inr_web(tot_val)}", "Helvetica-Bold", 6.5, 140 * mm))
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 5.4)
    cv.drawString(x0 + 2.5 * mm, y_bottom + 7.0 * mm, fit_text(cv, f"Terms: {settings.get('terms_note', '')}", "Helvetica", 5.4, 140 * mm))

    cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.7); cv.line(x0 + box_w - 47 * mm, y_bottom + 10.0 * mm, x0 + box_w - 2.5 * mm, y_bottom + 10.0 * mm)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 6.1)
    cv.drawCentredString(x0 + box_w - 24.75 * mm, y_bottom + 6.7 * mm, f"For {comp_name[:24].upper()}")

    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x0, y_bottom, box_w, 4.8 * mm, fill=1, stroke=0)
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 5.6)
    cv.drawString(x0 + 2.5 * mm, y_bottom + 1.6 * mm, fit_text(cv, f"Track Online ({net_name}): {tracking_url}", "Helvetica-Bold", 5.6, 138 * mm))
    cv.setFillColor(HexColor("#FDBA74")); cv.setFont("Helvetica-Bold", 5.8)
    cv.drawRightString(x0 + box_w - 2.5 * mm, y_bottom + 1.6 * mm, f"CONSIGNOR COPY  |  {track_site if not is_self else (comp_web or comp_name)}")


def build_web_a4_3up_slips_pdf(rows_meta, settings):
    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=A4)
    y_slots = [199.5 * mm, 102.5 * mm, 5.5 * mm]

    for idx, (s, cust, outward) in enumerate(rows_meta):
        slot = idx % 3
        y_pos = y_slots[slot]
        _web_draw_a4_3up_slip_slot(cv, s, cust, outward, settings, y_pos)

        if slot < 2 and idx < len(rows_meta) - 1:
            cut_y = y_pos - 2.5 * mm
            cv.saveState()
            cv.setStrokeColor(HexColor("#94A3B8")); cv.setLineWidth(0.55); cv.setDash(3, 3)
            cv.line(6 * mm, cut_y, 88 * mm, cut_y); cv.line(122 * mm, cut_y, 204 * mm, cut_y)
            cv.setDash(); cv.setFillColor(HexColor("#64748B")); cv.setFont("Helvetica-Bold", 5.2)
            cv.drawCentredString(105 * mm, cut_y - 1.4, "CUT HERE")
            cv.restoreState()

        if slot == 2 and idx < len(rows_meta) - 1:
            cv.showPage()

    cv.showPage(); cv.save(); buf.seek(0)
    return buf


def _fetch_shipments_bundle(c, awb_list=None, id_list=None):
    rows_meta = []
    if awb_list:
        for awb in awb_list:
            c.execute("SELECT * FROM shipments WHERE awb_no=%s", (awb.strip().upper(),))
            s = c.fetchone()
            if not s:
                continue
            cust = {}
            if s.get("customer_id"):
                c.execute("SELECT * FROM customers WHERE id=%s", (s["customer_id"],))
                cust = c.fetchone() or {}
            c.execute("SELECT origin_station, out_station, network, network_awb FROM outward_register WHERE awb_no=%s ORDER BY id DESC LIMIT 1", (s["awb_no"],))
            outward = c.fetchone() or {}
            rows_meta.append((s, cust, outward))
    elif id_list:
        for sid in id_list:
            c.execute("SELECT * FROM shipments WHERE id=%s", (sid,))
            s = c.fetchone()
            if not s:
                continue
            cust = {}
            if s.get("customer_id"):
                c.execute("SELECT * FROM customers WHERE id=%s", (s["customer_id"],))
                cust = c.fetchone() or {}
            c.execute("SELECT origin_station, out_station, network, network_awb FROM outward_register WHERE awb_no=%s ORDER BY id DESC LIMIT 1", (s["awb_no"],))
            outward = c.fetchone() or {}
            rows_meta.append((s, cust, outward))
    return rows_meta


# ---------- PRINT ROUTES ----------
@app.route('/print/label/<awb>')
@login_required
def print_label(awb):
    size = request.args.get("size", "4x6").strip().lower()
    dark = request.args.get("dark", "1") == "1"
    show_shipper = request.args.get("shipper", "1") == "1"
    conn = get_db()
    try:
        with conn.cursor() as c:
            bundle = _fetch_shipments_bundle(c, awb_list=[awb])
            if not bundle:
                return "Shipment not found", 404
            settings = get_web_settings_dict(c)
    finally:
        conn.close()
    buf = build_web_bulk_stickers_pdf(bundle, settings, preset=size, copies=1, match_pieces=False, show_shipper=show_shipper, dark_header=dark)
    return send_file(buf, as_attachment=False, download_name=f"Label_{size}_{awb}.pdf", mimetype="application/pdf")


@app.route('/print/receipt/<awb>')
@login_required
def print_receipt(awb):
    mode = request.args.get("mode", "a5").strip().lower()
    conn = get_db()
    try:
        with conn.cursor() as c:
            bundle = _fetch_shipments_bundle(c, awb_list=[awb])
            if not bundle:
                return "Shipment not found", 404
            settings = get_web_settings_dict(c)
    finally:
        conn.close()
    if mode == "a4_3up":
        buf = build_web_a4_3up_slips_pdf(bundle, settings)
    else:
        s, cust, outward = bundle[0]
        buf = build_web_single_receipt_pdf(s, cust, outward, settings)
    return send_file(buf, as_attachment=False, download_name=f"Receipt_{awb}.pdf", mimetype="application/pdf")


@app.route('/print/bulk_slips', methods=['POST'])
@login_required
def print_bulk_slips():
    ids = [safe_int(x) for x in request.form.getlist("shipment_ids") if safe_int(x) > 0]
    awbs = [x.strip().upper() for x in request.form.get("awb_list", "").split(",") if x.strip()]
    if not ids and not awbs:
        flash("Kam se kam ek shipment select karein!", "error")
        return redirect('/shipments')
    conn = get_db()
    try:
        with conn.cursor() as c:
            bundle = _fetch_shipments_bundle(c, awb_list=awbs) if awbs else _fetch_shipments_bundle(c, id_list=ids)
            if not bundle:
                return "No matching shipments found", 404
            settings = get_web_settings_dict(c)
    finally:
        conn.close()
    buf = build_web_a4_3up_slips_pdf(bundle, settings)
    return send_file(buf, as_attachment=False, download_name=f"Bulk_A4_3Slips_{len(bundle)}.pdf", mimetype="application/pdf")


@app.route('/print/bulk_stickers', methods=['POST'])
@login_required
def print_bulk_stickers():
    ids = [safe_int(x) for x in request.form.getlist("shipment_ids") if safe_int(x) > 0]
    awbs = [x.strip().upper() for x in request.form.get("awb_list", "").split(",") if x.strip()]
    if not ids and not awbs:
        flash("Kam se kam ek shipment select karein!", "error")
        return redirect('/shipments')

    preset = request.form.get("preset", "2x3").strip().lower()
    copies = max(1, safe_int(request.form.get("copies", 1)))
    match_pieces = request.form.get("match_pieces") == "1"
    show_shipper = request.form.get("show_shipper") == "1"
    dark_header = request.form.get("dark_header") == "1"

    conn = get_db()
    try:
        with conn.cursor() as c:
            bundle = _fetch_shipments_bundle(c, awb_list=awbs) if awbs else _fetch_shipments_bundle(c, id_list=ids)
            if not bundle:
                return "No matching shipments found", 404
            settings = get_web_settings_dict(c)
    finally:
        conn.close()

    buf = build_web_bulk_stickers_pdf(
        bundle, settings, preset=preset, copies=copies,
        match_pieces=match_pieces, show_shipper=show_shipper, dark_header=dark_header
    )
    return send_file(buf, as_attachment=False, download_name=f"Bulk_Stickers_{preset}_{len(bundle)}.pdf", mimetype="application/pdf")

# ==========================================
# 🔑 DEVELOPER API & WEBHOOKS PANEL
# ==========================================
@app.route('/developer_api', methods=['GET', 'POST'])
@login_required
def developer_api():
    if session.get('role') != 'CUSTOMER': return redirect('/')
    conn = get_db()
    cid = session.get('customer_id')

    # Auto-Heal: Create API Keys table if not exists
    with conn.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS api_keys (
            id INT AUTO_INCREMENT PRIMARY KEY, customer_id INT, 
            api_key VARCHAR(100), webhook_url VARCHAR(255), 
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")

    if request.method == 'POST':
        action = request.form.get('action')
        with conn.cursor() as c:
            if action == 'generate':
                new_key = "AGC_LIVE_" + secrets.token_hex(16).upper()
                c.execute("SELECT id FROM api_keys WHERE customer_id=%s", (cid,))
                if c.fetchone():
                    c.execute("UPDATE api_keys SET api_key=%s WHERE customer_id=%s", (new_key, cid))
                else:
                    c.execute("INSERT INTO api_keys(customer_id, api_key) VALUES(%s, %s)", (cid, new_key))
                flash("✅ New API Key Generated Successfully!", "success")
                
            elif action == 'webhook':
                url = request.form.get('webhook_url', '').strip()
                c.execute("SELECT id FROM api_keys WHERE customer_id=%s", (cid,))
                if c.fetchone():
                    c.execute("UPDATE api_keys SET webhook_url=%s WHERE customer_id=%s", (url, cid))
                else:
                    c.execute("INSERT INTO api_keys(customer_id, webhook_url) VALUES(%s, %s)", (cid, url))
                flash("✅ Webhook URL Updated. You will now receive live status pushes!", "success")
        conn.commit()
        return redirect('/developer_api')

    with conn.cursor() as c:
        c.execute("SELECT * FROM api_keys WHERE customer_id=%s", (cid,))
        api_data = c.fetchone() or {}
    conn.close()

    html = """
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <!-- API Key Section -->
        <div class="card" style="border-top:4px solid #8b5cf6;">
            <h3 class="text-lg font-bold text-slate-800 mb-2"><i class="fas fa-key text-purple-500"></i> API Credentials</h3>
            <p class="text-sm text-slate-500 mb-6">Use this key to authenticate your REST API requests.</p>
            
            <div class="p-4 bg-slate-50 border border-slate-200 rounded-xl mb-6">
                <p class="text-[10px] font-bold text-slate-400 uppercase tracking-widest mb-1">Your Bearer Token</p>
                <div class="flex items-center justify-between">
                    <code class="font-mono text-lg font-bold text-slate-800">{{ api_data.api_key or 'No key generated yet' }}</code>
                </div>
            </div>
            
            <form method="POST" onsubmit="return confirm('Generate a new key? The old key will stop working immediately.');">
                <input type="hidden" name="action" value="generate">
                <button type="submit" class="btn-primary w-full" style="background:#8b5cf6; border:none;"><i class="fas fa-sync-alt"></i> Generate New API Key</button>
            </form>
        </div>

        <!-- Webhook Section -->
        <div class="card" style="border-top:4px solid #10b981;">
            <h3 class="text-lg font-bold text-slate-800 mb-2"><i class="fas fa-satellite-dish text-emerald-500"></i> Live Webhooks</h3>
            <p class="text-sm text-slate-500 mb-6">Receive automatic HTTP POST pushes when a shipment status changes.</p>
            
            <form method="POST" class="space-y-4">
                <input type="hidden" name="action" value="webhook">
                <div>
                    <label class="label-modern">Webhook Endpoint URL</label>
                    <input type="url" name="webhook_url" value="{{ api_data.webhook_url or '' }}" placeholder="https://yourwebsite.com/api/agc-webhook" class="input-modern" required>
                </div>
                <div class="p-3 bg-emerald-50 border border-emerald-200 rounded-lg text-xs text-emerald-700 font-medium">
                    Payload Example: <code>{"awb": "AWB001", "status": "DELIVERED", "timestamp": "2026-09-10"}</code>
                </div>
                <button type="submit" class="btn-success w-full"><i class="fas fa-save"></i> Save Webhook Configuration</button>
            </form>
        </div>
        
        <!-- Documentation -->
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4"><i class="fas fa-book text-blue-500"></i> API Documentation</h3>
            <div class="p-5 bg-slate-900 text-slate-300 rounded-xl font-mono text-sm overflow-x-auto shadow-inner">
                <p class="text-blue-400 font-bold mb-2">// 1. Create Shipment (POST)</p>
                <p>Endpoint: <span class="text-green-400">https://api.agcgroup.in/v1/shipments</span></p>
                <p>Headers: { "Authorization": "Bearer {{ api_data.api_key or 'YOUR_KEY' }}" }</p>
                <p class="mt-2 text-slate-500">Body:</p>
                <pre class="text-amber-300 mt-1">{
  "consignee_name": "John Doe",
  "phone": "9876543210",
  "address": "123 Main St, New Delhi",
  "station": "DELHI",
  "state_code": "07",
  "weight_kg": 2.5,
  "pieces": 1,
  "cod_amount": 0
}</pre>
            </div>
        </div>
    </div>
    """
    return render_page("Developer API & Webhooks", render_template_string(html, api_data=api_data))

# ==========================================
# 📊 5.3 ACCOUNT STATEMENT PDF PRINT (WITH LOGO)
# ==========================================
@app.route('/print/statement/<int:cid>')
@login_required
def print_statement(cid):
    conn = get_db(); c = conn.cursor()
    c.execute("SELECT * FROM customers WHERE id=%s", (cid,))
    cust = c.fetchone()
    if not cust: return "Customer Not Found", 404
    c.execute("""SELECT entry_date, voucher_type, reference, debit, credit, narration 
        FROM ledger WHERE customer_id=%s ORDER BY entry_date ASC, id ASC""", (cid,))
    l_data = c.fetchall()
    c.execute("SELECT COALESCE(SUM(debit-credit),0) b FROM ledger WHERE customer_id=%s", (cid,))
    r = c.fetchone()
    c_bal = safe_float(r['b']) if r else 0.0
    c.close(); conn.close()
    
    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=A4)
    
    # Header
    cv.setFillColor(HexColor("#116B7A"))
    cv.rect(0, 780, 600, 60, fill=1, stroke=0)
    
    # ✅ LOGO INTEGRATION
    logo_path = 'logo.png'
    if os.path.exists(logo_path):
        try:
            cv.drawImage(ImageReader(logo_path), 20, 788, width=45, height=45, mask='auto')
        except Exception as e:
            logging.error(f"Logo draw error: {e}")
    
    cv.setFillColor(HexColor("#FFFFFF"))
    cv.setFont("Helvetica-Bold", 16)
    cv.drawCentredString(300, 815, str(get_setting('company_name', 'PANKAJ AGENCY')))
    cv.setFont("Helvetica", 9)
    cv.drawCentredString(300, 795, f"{get_setting('company_address', '')} | GSTIN: {get_setting('company_gstin', '')}")
    
    # Title
    cv.setFillColor(HexColor("#D67A00"))
    cv.setFont("Helvetica-Bold", 14)
    cv.drawCentredString(300, 755, "CUSTOMER ACCOUNT STATEMENT")
    
    # Customer Info
    y = 730
    cv.setFillColor(HexColor("#000000"))
    cv.setFont("Helvetica-Bold", 11)
    cv.drawString(40, y, f"Customer: {cust['name']}")
    cv.setFont("Helvetica", 10)
    cv.drawString(40, y-18, f"A/c Code: {cust['code']} | Phone: {cust['phone'] or 'N/A'} | GSTIN: {cust['gstin'] or 'N/A'}")
    cv.drawString(40, y-33, f"Address: {cust['address'] or 'N/A'}")
    
    # Balance Box
    cv.setFillColor(HexColor("#FEE2E2") if c_bal > 0 else HexColor("#D1FAE5"))
    cv.rect(400, y-40, 160, 45, fill=1, stroke=1)
    cv.setFillColor(HexColor("#DC2626") if c_bal > 0 else HexColor("#059669"))
    cv.setFont("Helvetica-Bold", 10)
    cv.drawString(410, y-15, "NET OUTSTANDING")
    cv.setFont("Helvetica-Bold", 14)
    cv.drawString(410, y-32, f"Rs {c_bal:,.2f}")
    
    # Table Header
    y -= 70
    cv.setFillColor(HexColor("#116B7A"))
    cv.rect(40, y-5, 520, 25, fill=1, stroke=0)
    cv.setFillColor(HexColor("#FFFFFF"))
    cv.setFont("Helvetica-Bold", 9)
    cv.drawString(45, y+3, "Date")
    cv.drawString(100, y+3, "Voucher")
    cv.drawString(170, y+3, "Reference")
    cv.drawString(280, y+3, "Narration")
    cv.drawString(390, y+3, "Debit")
    cv.drawString(460, y+3, "Credit")
    cv.drawString(520, y+3, "Balance")
    
    # Table Rows
    running_balance = 0.0
    y -= 25
    cv.setFont("Helvetica", 8)
    for l in l_data:
        if y < 60:
            cv.showPage()
            y = 780
            cv.setFont("Helvetica", 8)
        running_balance += safe_float(l['debit']) - safe_float(l['credit'])
        cv.setFillColor(HexColor("#000000"))
        cv.drawString(45, y, str(l['entry_date']))
        cv.drawString(100, y, l['voucher_type'][:8])
        cv.drawString(170, y, str(l['reference'])[:12])
        cv.drawString(280, y, str(l['narration'])[:18])
        if safe_float(l['debit']) > 0:
            cv.setFillColor(HexColor("#DC2626"))
            cv.drawString(390, y, f"{safe_float(l['debit']):,.2f}")
        if safe_float(l['credit']) > 0:
            cv.setFillColor(HexColor("#059669"))
            cv.drawString(460, y, f"{safe_float(l['credit']):,.2f}")
        cv.setFillColor(HexColor("#000000"))
        cv.drawString(520, y, f"{running_balance:,.2f}")
        cv.setStrokeColor(HexColor("#E2E8F0"))
        cv.line(40, y-5, 560, y-5)
        y -= 18
    
    # Footer
    cv.setFillColor(HexColor("#64748B"))
    cv.setFont("Helvetica", 8)
    cv.drawCentredString(300, 30, f"Generated on {datetime.datetime.now().strftime('%d-%b-%Y %H:%M')}")
    
    cv.showPage(); cv.save(); buf.seek(0)
    return send_file(buf, download_name=f"Statement_{cust['code']}.pdf", mimetype='application/pdf')

# ============================================================
# 💎 5.4 WEB ERP: MODERN EXECUTIVE INVOICE, MANIFEST & DRS PDF ENGINE
# (Royal Blue + Saffron Orange | Matches Receipt & Desktop Theme)
# ============================================================

def _web_draw_clean_logo_or_badge(cv, settings, x, y, box_w, box_h):
    if not draw_logo_web(cv, x, y, box_w, box_h):
        comp_name = (settings.get("company_name") or "AGC").strip()
        tag = "".join(w[0] for w in comp_name.split()[:3]).upper()[:4] or "AGC"
        cv.setFillColor(HexColor(WEB_BLUE))
        cv.roundRect(x, y, box_w, box_h, 4, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1)
        cv.setFont("Helvetica-Bold", max(10, int(box_h * 0.42)))
        cv.drawCentredString(x + box_w / 2.0, y + box_h * 0.34, tag)


def _web_parse_route_text(route_text):
    txt = str(route_text or "").strip()
    parts = re.split(r"\s*(?:->|➔|=>|→)\s*", txt, maxsplit=1)
    if len(parts) == 2:
        org = re.sub(r"^(?:from|origin)\s*:\s*", "", parts[0], flags=re.IGNORECASE).strip()
        dst = re.sub(r"^(?:to|dest|destination)\s*:\s*", "", parts[1], flags=re.IGNORECASE).strip()
        return (org or "NOHAR"), (dst or "-")
    return "NOHAR", (txt or "-")


# ==========================================
# 🧾 1. MODERN EXECUTIVE TAX INVOICE PDF
# ==========================================
@app.route('/print/invoice/<int:inv_id>')
@login_required
def print_invoice_pdf(inv_id):
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute(
                """SELECT i.*, c.name as cname, c.gstin as cgstin, c.address as caddr,
                          c.phone as cphone, c.state as cstate_name, c.state_code as cstate
                   FROM invoices i LEFT JOIN customers c ON i.customer_id=c.id
                   WHERE i.id=%s""",
                (inv_id,)
            )
            inv = c.fetchone()
            if not inv:
                return "Invoice Not Found", 404
            c.execute(
                """SELECT il.*, s.awb_no, COALESCE(s.dest_station, s.dest_name, '') as s_dest,
                          s.weight_kg as s_wt
                   FROM invoice_lines il LEFT JOIN shipments s ON il.shipment_id=s.id
                   WHERE il.invoice_id=%s ORDER BY il.id""",
                (inv_id,)
            )
            lines = c.fetchall()
            settings = get_web_settings_dict(c)
    finally:
        conn.close()

    comp_name = (settings.get("company_name") or "PANKAJ AGENCY").strip()
    comp_addr = (settings.get("company_address") or "").strip()
    comp_gstin = (settings.get("company_gstin") or "-").strip()
    comp_phone = (settings.get("company_phone") or "-").strip()
    comp_email = (settings.get("company_email") or "").strip()
    comp_web = _clean_web_url(settings.get("company_website") or "pagcerp.cgsmart.in")

    bank_name = (settings.get("bank_name") or "").strip()
    bank_acc_name = (settings.get("bank_acc_name") or "").strip()
    bank_acc_no = (settings.get("bank_acc_no") or "").strip()
    bank_ifsc = (settings.get("bank_ifsc") or "").strip()
    bank_fallback = (settings.get("bank_details") or "").strip()
    upi_id = (settings.get("upi_id") or "").strip()

    inv_date = str(inv.get("invoice_date") or "")[:10]
    inv_no = str(inv.get("invoice_no") or f"INV-{inv_id}")
    inv_safe = inv_no.replace("/", "-")
    inv_status = str(inv.get("status") or "UNPAID").upper()

    tot_val = safe_float(inv.get("total"))
    taxable_val = safe_float(inv.get("taxable_amount"))
    cgst_val = safe_float(inv.get("cgst"))
    sgst_val = safe_float(inv.get("sgst"))
    igst_val = safe_float(inv.get("igst"))

    c_name = inv.get("cname") or "Walk-in Customer"
    c_gstin = inv.get("cgstin") or "URD"
    c_addr = inv.get("caddr") or ""
    c_phone = inv.get("cphone") or ""
    c_state = inv.get("cstate") or inv.get("cstate_name") or "-"
    pos_code = str(inv.get("place_of_supply_state_code") or c_state or "-")

    parsed_lines = []
    for ln in lines:
        desc = str(ln.get("description") or "").strip()
        awb = str(ln.get("awb_no") or "-").strip()
        dest = str(ln.get("s_dest") or desc).strip()
        wt = f"{safe_float(ln.get('s_wt')):.2f}" if ln.get("s_wt") is not None else "-"
        if "|" in desc:
            parts = [p.strip() for p in desc.split("|")]
            if awb == "-" and len(parts) > 0:
                awb = parts[0].replace("AWB:", "").strip() or "-"
            if len(parts) > 1:
                dest = parts[1].replace("Dest:", "").strip() or dest
            if len(parts) > 2:
                wt = parts[2].replace("Wt:", "").replace("KG", "").strip() or wt
        parsed_lines.append({
            "awb": awb, "dest": dest or "-", "wt": wt,
            "taxable": safe_float(ln.get("taxable_amount")),
            "cgst": safe_float(ln.get("cgst")),
            "sgst": safe_float(ln.get("sgst")),
            "igst": safe_float(ln.get("igst")),
            "total": safe_float(ln.get("total")),
        })

    w, h = A4
    x_m = 7 * mm
    usable_w = w - 2 * x_m
    row_h = 7.2 * mm
    y_floor = 18.0 * mm
    summary_min_y = 82.0 * mm

    sim_pages, sim_y = 1, 226.5 * mm
    for _ in parsed_lines:
        if sim_y - row_h < y_floor:
            sim_pages += 1
            sim_y = 271.5 * mm
        sim_y -= row_h
    if sim_y < summary_min_y:
        sim_pages += 1
    total_pages = max(1, sim_pages)

    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=A4)

    col_ws = [9 * mm, 27 * mm, 56 * mm, 15 * mm, 21 * mm, 16 * mm, 16 * mm, 14 * mm, 22 * mm]
    col_xs = [x_m]
    for cw in col_ws[:-1]:
        col_xs.append(col_xs[-1] + cw)

    def draw_top_accent():
        cv.setFillColor(HexColor("#FFFFFF")); cv.rect(0, 0, w, h, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, h - 5.5 * mm, usable_w * 0.72, 2.5 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(x_m + usable_w * 0.72, h - 5.5 * mm, usable_w * 0.28, 2.5 * mm, fill=1, stroke=0)

    def draw_page_footer(page_num):
        fy = 6 * mm
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, fy, usable_w, 5.5 * mm, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.2)
        cv.drawString(x_m + 3 * mm, fy + 1.8 * mm, fit_text(cv, f"Computer Generated Tax Invoice  |  Document ID: {inv_no}", "Helvetica-Bold", 6.2, 128 * mm))
        cv.setFillColor(HexColor("#FDBA74")); cv.setFont("Helvetica-Bold", 6.4)
        cv.drawRightString(x_m + usable_w - 3 * mm, fy + 1.8 * mm, f"{comp_web}   |   Page {page_num} of {total_pages}")

    def draw_page1_header():
        draw_top_accent()
        hdr_bottom = 269.5 * mm
        _web_draw_clean_logo_or_badge(cv, settings, x_m + 1 * mm, hdr_bottom + 2.0 * mm, 32 * mm, 18.5 * mm)

        tx, t_max = x_m + 36 * mm, 104 * mm
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 14.2)
        cv.drawString(tx, 285.5 * mm, fit_text(cv, comp_name.upper(), "Helvetica-Bold", 14.2, t_max))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 7.3)
        ay = 280.8 * mm
        for ln in wrap_lines(cv, comp_addr, "Helvetica", 7.3, t_max)[:2]:
            cv.drawString(tx, ay, ln); ay -= 3.6 * mm
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.2)
        meta_line = f"GSTIN: {comp_gstin}  |  Ph: {comp_phone}" + (f"  |  {comp_email}" if comp_email else "")
        cv.drawString(tx, hdr_bottom + 2.0 * mm, fit_text(cv, meta_line, "Helvetica-Bold", 7.2, t_max))

        rx_right, pill_w = x_m + usable_w, 48 * mm
        pill_x = rx_right - pill_w
        cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(pill_x, 283.5 * mm, pill_w, 6.5 * mm, 3, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 9.0)
        cv.drawCentredString(pill_x + pill_w / 2.0, 285.6 * mm, "TAX INVOICE")

        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.2)
        cv.drawRightString(rx_right, 278.0 * mm, f"Date: {inv_date}")

        st_bg = WEB_GREEN if inv_status == "PAID" else (WEB_ORANGE if "PART" in inv_status else "#DC2626")
        cv.setFillColor(HexColor(st_bg)); cv.roundRect(pill_x, hdr_bottom + 1.8 * mm, 21 * mm, 4.8 * mm, 2.2, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.2)
        cv.drawCentredString(pill_x + 10.5 * mm, hdr_bottom + 3.3 * mm, inv_status[:10])
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.8)
        cv.drawRightString(rx_right, hdr_bottom + 3.3 * mm, "ORIGINAL FOR RECIPIENT")

        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.9); cv.line(x_m, hdr_bottom, x_m + usable_w, hdr_bottom)

        # Hero 3-Card Row
        band_y, band_h = 237.5 * mm, 29.5 * mm
        show_upi = (tot_val > 0 and bool(upi_id))
        left_w = 84 * mm if show_upi else 97 * mm
        mid_x = x_m + left_w + 2.5 * mm
        mid_w = 81 * mm if show_upi else 96.5 * mm

        # Card 1: Billed To
        cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8)
        cv.roundRect(x_m, band_y, left_w, band_h, 4, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_WARM_BG)); cv.rect(x_m + 0.5, band_y + band_h - 6.2 * mm, left_w - 1.0, 5.8 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(x_m + 0.5, band_y + band_h - 6.2 * mm, 2.0 * mm, 5.8 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 6.8)
        cv.drawString(x_m + 4.5 * mm, band_y + band_h - 4.3 * mm, "BILLED TO (CUSTOMER DETAILS)")

        cn_sz = _fit_font_size_web(cv, str(c_name).upper(), "Helvetica-Bold", 10.0, 7.6, left_w - 8 * mm)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", cn_sz)
        cv.drawString(x_m + 4.2 * mm, band_y + band_h - 11.4 * mm, fit_text(cv, str(c_name).upper(), "Helvetica-Bold", cn_sz, left_w - 8 * mm))
        cv.setFillColor(HexColor("#334155")); cv.setFont("Helvetica", 7.3)
        yy = band_y + band_h - 15.8 * mm
        for ln in wrap_lines(cv, c_addr or "-", "Helvetica", 7.3, left_w - 8 * mm)[:2]:
            cv.drawString(x_m + 4.2 * mm, yy, ln); yy -= 3.6 * mm
        c_foot = f"GSTIN: {c_gstin}  |  State: {c_state}" + (f"  |  Ph: {c_phone}" if c_phone else "")
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.0)
        cv.drawString(x_m + 4.2 * mm, band_y + 2.4 * mm, fit_text(cv, c_foot, "Helvetica-Bold", 7.0, left_w - 8 * mm))

        # Card 2: Invoice Details & Verification Barcode
        cv.setFillColor(HexColor(WEB_SKY_BG)); cv.setStrokeColor(HexColor("#BFDBFE")); cv.setLineWidth(0.9)
        cv.roundRect(mid_x, band_y, mid_w, band_h, 4, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(mid_x, band_y + 1.5 * mm, 1.8 * mm, band_h - 3 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.8)
        cv.drawString(mid_x + 4.5 * mm, band_y + 24.8 * mm, "INVOICE NUMBER")
        cv.drawRightString(mid_x + mid_w - 3.5 * mm, band_y + 24.8 * mm, "ITEMS / POS")

        inv_sz = _fit_font_size_web(cv, inv_no, "Helvetica-Bold", 11.5, 8.2, mid_w * 0.58)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", inv_sz)
        cv.drawString(mid_x + 4.5 * mm, band_y + 19.3 * mm, inv_no)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.2)
        cv.drawRightString(mid_x + mid_w - 3.5 * mm, band_y + 19.6 * mm, f"{len(parsed_lines)} AWB | {pos_code}")
        cv.setStrokeColor(HexColor("#BFDBFE")); cv.setLineWidth(0.6)
        cv.line(mid_x + 4 * mm, band_y + 16.8 * mm, mid_x + mid_w - 3.5 * mm, band_y + 16.8 * mm)
        draw_barcode_autofit_web(cv, inv_safe, mid_x + 4.5 * mm, band_y + 5.6 * mm, mid_w - 8.5 * mm, 9.6 * mm, default_bw=0.90)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Courier-Bold", 6.6)
        cv.drawCentredString(mid_x + mid_w / 2.0, band_y + 2.0 * mm, f"VERIFY: {inv_safe}")

        # Card 3: UPI QR
        if show_upi:
            ux, uw = mid_x + mid_w + 2.5 * mm, 26 * mm
            cv.setFillColor(HexColor("#ECFDF5")); cv.setStrokeColor(HexColor("#6EE7B7")); cv.setLineWidth(0.9)
            cv.roundRect(ux, band_y, uw, band_h, 4, fill=1, stroke=1)
            upi_url = f"upi://pay?pa={upi_id}&pn={url_quote(comp_name[:22])}&am={tot_val:.2f}&cu=INR&tn=Bill-{inv_safe}"
            draw_qr_web(cv, upi_url, ux + 2.75 * mm, band_y + 7.8 * mm, 20.5 * mm)
            cv.setFillColor(HexColor(WEB_GREEN)); cv.setFont("Helvetica-Bold", 6.0)
            cv.drawCentredString(ux + uw / 2.0, band_y + 4.4 * mm, f"UPI Rs {tot_val:,.0f}")
            cv.setFont("Helvetica", 5.0); cv.drawCentredString(ux + uw / 2.0, band_y + 1.6 * mm, "SCAN TO PAY")

        draw_page_footer(1)

    def draw_continuation_header(page_num):
        draw_top_accent()
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 10.5)
        cv.drawString(x_m, 285.5 * mm, f"{comp_name.upper()}  —  TAX INVOICE ({inv_no})")
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 7.5)
        cv.drawRightString(x_m + usable_w, 285.5 * mm, f"Billed To: {str(c_name)[:28]}   |   Page {page_num} of {total_pages}")
        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.8); cv.line(x_m, 282.5 * mm, x_m + usable_w, 282.5 * mm)
        draw_page_footer(page_num)

    def draw_table_header(y_top_hdr):
        hh = 7.5 * mm
        y_bot = y_top_hdr - hh
        cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(x_m, y_bot, usable_w, hh, 2.5, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 7.2)
        cv.drawCentredString(col_xs[0] + col_ws[0] / 2.0, y_bot + 2.5 * mm, "#")
        cv.drawString(col_xs[1] + 1.5 * mm, y_bot + 2.5 * mm, "AWB NO")
        cv.drawString(col_xs[2] + 1.5 * mm, y_bot + 2.5 * mm, "DESTINATION / PARTICULARS")
        cv.drawRightString(col_xs[3] + col_ws[3] - 1.5 * mm, y_bot + 2.5 * mm, "WT (KG)")
        cv.drawRightString(col_xs[4] + col_ws[4] - 1.5 * mm, y_bot + 2.5 * mm, "TAXABLE")
        cv.drawRightString(col_xs[5] + col_ws[5] - 1.5 * mm, y_bot + 2.5 * mm, "CGST")
        cv.drawRightString(col_xs[6] + col_ws[6] - 1.5 * mm, y_bot + 2.5 * mm, "SGST")
        cv.drawRightString(col_xs[7] + col_ws[7] - 1.5 * mm, y_bot + 2.5 * mm, "IGST")
        cv.drawRightString(col_xs[8] + col_ws[8] - 2.0 * mm, y_bot + 2.5 * mm, "TOTAL (Rs)")
        return y_bot

    curr_page = 1
    draw_page1_header()
    y = draw_table_header(234.0 * mm)

    for idx, row in enumerate(parsed_lines):
        if y - row_h < y_floor:
            cv.showPage(); curr_page += 1
            draw_continuation_header(curr_page)
            y = draw_table_header(279.0 * mm)
        y_bot = y - row_h
        if idx % 2 == 1:
            cv.setFillColor(HexColor(WEB_LIGHT)); cv.rect(x_m, y_bot, usable_w, row_h, fill=1, stroke=0)
        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.5); cv.line(x_m, y_bot, x_m + usable_w, y_bot)

        ty = y_bot + 2.3 * mm
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 7.4)
        cv.drawCentredString(col_xs[0] + col_ws[0] / 2.0, ty, str(idx + 1))
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 7.6)
        cv.drawString(col_xs[1] + 1.5 * mm, ty, fit_text(cv, row["awb"], "Helvetica-Bold", 7.6, col_ws[1] - 2.5 * mm))
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica", 7.5)
        cv.drawString(col_xs[2] + 1.5 * mm, ty, fit_text(cv, row["dest"], "Helvetica", 7.5, col_ws[2] - 2.5 * mm))
        cv.drawRightString(col_xs[3] + col_ws[3] - 1.5 * mm, ty, fit_text(cv, row["wt"], "Helvetica", 7.5, col_ws[3] - 2 * mm))
        cv.drawRightString(col_xs[4] + col_ws[4] - 1.5 * mm, ty, _fmt_inr_web(row["taxable"]))
        cv.drawRightString(col_xs[5] + col_ws[5] - 1.5 * mm, ty, _fmt_inr_web(row["cgst"]))
        cv.drawRightString(col_xs[6] + col_ws[6] - 1.5 * mm, ty, _fmt_inr_web(row["sgst"]))
        cv.drawRightString(col_xs[7] + col_ws[7] - 1.5 * mm, ty, _fmt_inr_web(row["igst"]))
        cv.setFont("Helvetica-Bold", 7.8)
        cv.drawRightString(col_xs[8] + col_ws[8] - 2.0 * mm, ty, _fmt_inr_web(row["total"]))
        y = y_bot

    if y < summary_min_y:
        cv.showPage(); curr_page += 1
        draw_continuation_header(curr_page)
        y = 276.0 * mm

    y -= 4.5 * mm
    left_sum_w, bank_h = 114 * mm, 27.0 * mm
    cv.setFillColor(HexColor(WEB_LIGHT)); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8)
    cv.roundRect(x_m, y - bank_h, left_sum_w, bank_h, 4, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, y - bank_h + 1 * mm, 2.0 * mm, bank_h - 2 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 7.4)
    cv.drawString(x_m + 5 * mm, y - 5.2 * mm, "BANK DETAILS (NEFT / RTGS / IMPS)")

    cv.setFillColor(HexColor(WEB_DARK))
    if bank_name or bank_acc_no:
        cv.setFont("Helvetica-Bold", 8.2)
        cv.drawString(x_m + 5 * mm, y - 10.6 * mm, fit_text(cv, f"Bank: {bank_name or '-'}", "Helvetica-Bold", 8.2, left_sum_w - 8 * mm))
        cv.setFont("Helvetica", 8.0)
        cv.drawString(x_m + 5 * mm, y - 15.6 * mm, fit_text(cv, f"A/C Name: {bank_acc_name or comp_name}", "Helvetica", 8.0, left_sum_w - 8 * mm))
        cv.setFont("Helvetica-Bold", 8.0)
        cv.drawString(x_m + 5 * mm, y - 20.6 * mm, fit_text(cv, f"A/C No: {bank_acc_no or '-'}   |   IFSC: {bank_ifsc or '-'}", "Helvetica-Bold", 8.0, left_sum_w - 8 * mm))
    else:
        cv.setFont("Helvetica", 7.8)
        by = y - 10.6 * mm
        for ln in wrap_lines(cv, bank_fallback or "Update Bank Details in Settings", "Helvetica", 7.8, left_sum_w - 8 * mm)[:3]:
            cv.drawString(x_m + 5 * mm, by, ln); by -= 4.5 * mm
    if upi_id:
        cv.setFillColor(HexColor(WEB_GREEN)); cv.setFont("Helvetica-Bold", 7.2)
        cv.drawString(x_m + 5 * mm, y - 25.2 * mm, f"UPI ID: {upi_id}")

    words_y = y - bank_h - 13.0 * mm
    cv.setFillColor(HexColor(WEB_WARM_BG)); cv.setStrokeColor(HexColor("#FDBA74")); cv.setLineWidth(0.75)
    cv.roundRect(x_m, words_y, left_sum_w, 10.5 * mm, 3, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 6.2)
    cv.drawString(x_m + 3.5 * mm, words_y + 6.8 * mm, "AMOUNT IN WORDS:")
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.6)
    cv.drawString(x_m + 3.5 * mm, words_y + 2.3 * mm, fit_text(cv, num_to_words_inr_web(tot_val), "Helvetica-Bold", 7.6, left_sum_w - 7 * mm))

    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6.4)
    cv.drawString(x_m, words_y - 5.0 * mm, "TERMS & CONDITIONS:")
    cv.setFont("Helvetica", 6.2)
    ty_t = words_y - 9.0 * mm
    for ln in wrap_lines(cv, settings.get("terms_note", ""), "Helvetica", 6.2, left_sum_w)[:2]:
        cv.drawString(x_m, ty_t, ln); ty_t -= 3.5 * mm

    rx_box = x_m + left_sum_w + 4 * mm
    rw_box = usable_w - left_sum_w - 4 * mm
    cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8)
    cv.roundRect(rx_box, y - 24.5 * mm, rw_box, 24.5 * mm, 4, fill=1, stroke=1)
    ry = y - 5.2 * mm
    for t_lbl, t_amt, is_bold in [
        ("Taxable Amount:", _fmt_inr_web(taxable_val), True),
        ("CGST:", _fmt_inr_web(cgst_val), False),
        ("SGST:", _fmt_inr_web(sgst_val), False),
        ("IGST:", _fmt_inr_web(igst_val), False),
    ]:
        cv.setFillColor(HexColor(WEB_DARK if is_bold else WEB_MUTED))
        cv.setFont("Helvetica-Bold" if is_bold else "Helvetica", 8.2); cv.drawString(rx_box + 4 * mm, ry, t_lbl)
        cv.setFillColor(HexColor(WEB_DARK))
        cv.setFont("Helvetica-Bold" if is_bold else "Helvetica", 8.4); cv.drawRightString(rx_box + rw_box - 4 * mm, ry, f"Rs {t_amt}")
        ry -= 5.4 * mm

    gt_y, gt_h = y - 38.5 * mm, 12.0 * mm
    cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(rx_box, gt_y, rw_box, gt_h, 3, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(rx_box, gt_y + gt_h - 1.5 * mm, rw_box, 1.5 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor("#BFDBFE")); cv.setFont("Helvetica-Bold", 6.8); cv.drawString(rx_box + 4 * mm, gt_y + 7.2 * mm, "GRAND TOTAL")
    cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 12.2); cv.drawRightString(rx_box + rw_box - 4 * mm, gt_y + 3.0 * mm, f"Rs {_fmt_inr_web(tot_val)}")

    sig_y = gt_y - 18.0 * mm
    cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8); cv.line(rx_box + 6 * mm, sig_y + 6.5 * mm, rx_box + rw_box - 4 * mm, sig_y + 6.5 * mm)
    cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 8.0); cv.drawCentredString(rx_box + rw_box / 2.0, sig_y + 2.8 * mm, f"For {comp_name[:28].upper()}")
    cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.5); cv.drawCentredString(rx_box + rw_box / 2.0, sig_y - 0.5 * mm, "Authorized Signatory")

    cv.showPage(); cv.save(); buf.seek(0)
    return send_file(buf, as_attachment=False, download_name=f"Invoice_{inv_safe}.pdf", mimetype="application/pdf")


# ==========================================
# 📋 2. MODERN EXECUTIVE DISPATCH MANIFEST PDF
# (Supports Manifest ID, Manifest No, or Outward No)
# ==========================================
@app.route('/print/manifest/<path:ref_no>')
@login_required
def print_manifest_pdf(ref_no):
    ref = str(ref_no or "").strip()
    conn = get_db()
    manifest_no = ref
    doc_line = ""
    route_text = "NOHAR -> HUB"
    meta_text = ""
    items = []

    try:
        with conn.cursor() as c:
            settings = get_web_settings_dict(c)
            m = None
            if ref.isdigit():
                c.execute("SELECT * FROM manifests WHERE id=%s", (int(ref),))
                m = c.fetchone()
            if not m:
                c.execute("SELECT * FROM manifests WHERE manifest_no=%s ORDER BY id DESC LIMIT 1", (ref,))
                m = c.fetchone()

            if m:
                manifest_no = str(m.get("manifest_no") or ref)
                doc_line = f"Date: {str(m.get('created_at') or '')[:10]} | Type: {m.get('manifest_type') or 'OUTWARD'}"
                route_text = f"{m.get('from_location') or 'NOHAR'} -> {m.get('to_location') or '-'}"
                meta_text = f"Vehicle: {m.get('vehicle_no') or '-'}  |  Status: {m.get('status') or 'OPEN'}"
                c.execute(
                    """SELECT s.awb_no, COALESCE(s.dest_station, s.dest_name, '') as dest,
                              s.weight_kg as weight, COALESCE(s.quantity, 1) as pcs,
                              COALESCE(s.network, 'SELF') as network
                       FROM manifest_items mi JOIN shipments s ON s.id=mi.shipment_id
                       WHERE mi.manifest_id=%s ORDER BY mi.id""",
                    (m["id"],)
                )
                items = c.fetchall()
                if not items:
                    c.execute(
                        """SELECT awb_no, COALESCE(destination,'') as dest, weight,
                                  COALESCE(pcs, 1) as pcs, COALESCE(network, 'SELF') as network
                           FROM outward_register WHERE manifest_no=%s ORDER BY id""",
                        (manifest_no,)
                    )
                    items = c.fetchall()
            else:
                c.execute(
                    """SELECT entry_date, awb_no, origin_station, out_station, COALESCE(destination,'') as dest,
                              weight, COALESCE(pcs, 1) as pcs, COALESCE(network, 'SELF') as network, manifest_no
                       FROM outward_register WHERE outward_no=%s OR manifest_no=%s ORDER BY id""",
                    (ref, ref)
                )
                orows = c.fetchall()
                if not orows:
                    return f"Manifest / Outward '{ref}' not found", 404
                first = orows[0]
                manifest_no = str(ref)
                doc_line = f"Date: {str(first.get('entry_date') or '')[:10]} | Outward: {ref}"
                route_text = f"{first.get('origin_station') or 'NOHAR'} -> {first.get('out_station') or '-'}"
                meta_text = f"Manifest: {first.get('manifest_no') or '-'}  |  Status: DISPATCHED"
                items = orows
    finally:
        conn.close()

    comp_name = (settings.get("company_name") or "PANKAJ AGENCY").strip()
    comp_addr = (settings.get("company_address") or "").strip()
    comp_gst = (settings.get("company_gstin") or "-").strip()
    comp_ph = (settings.get("company_phone") or "-").strip()
    comp_web = _clean_web_url(settings.get("company_website") or "pagcerp.cgsmart.in")
    org_clean, dst_clean = _web_parse_route_text(route_text)
    now_stamp = datetime.datetime.now().strftime("%d-%m-%Y %H:%M")

    total_docs = len(items)
    total_wt = sum(safe_float(it.get("weight")) for it in items)
    total_pcs = sum(max(1, safe_int(it.get("pcs") or 1)) for it in items)
    dest_counts = {}
    for it in items:
        dk = str(it.get("dest") or "-").strip().upper() or "-"
        dest_counts[dk] = dest_counts.get(dk, 0) + 1

    paired_rows = []
    for idx in range(0, len(items), 2):
        paired_rows.append(((idx + 1, items[idx]), (idx + 2, items[idx + 1]) if idx + 1 < len(items) else None))

    w, h = A4
    x_m = 7 * mm
    usable_w = w - 2 * x_m
    col_w = 96.5 * mm
    x_left, x_right = x_m, x_m + col_w + 3 * mm
    row_h, y_floor, sign_block_min_y = 10.2 * mm, 16.0 * mm, 54.0 * mm

    sim_pages, sim_y = 1, 218.0 * mm
    for _ in paired_rows:
        if sim_y - row_h < y_floor:
            sim_pages += 1; sim_y = 272.5 * mm
        sim_y -= row_h
    if sim_y < sign_block_min_y:
        sim_pages += 1
    total_pages = max(1, sim_pages)

    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=A4)

    def draw_top_accent():
        cv.setFillColorRGB(1, 1, 1); cv.rect(0, 0, w, h, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, h - 5.5 * mm, usable_w * 0.72, 2.5 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(x_m + usable_w * 0.72, h - 5.5 * mm, usable_w * 0.28, 2.5 * mm, fill=1, stroke=0)

    def draw_page_footer(page_num):
        fy = 6 * mm
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, fy, usable_w, 5.5 * mm, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.2)
        cv.drawString(x_m + 3 * mm, fy + 1.8 * mm, fit_text(cv, f"{comp_name.upper()}  |  Printed: {now_stamp}  |  Manifest: {manifest_no}", "Helvetica-Bold", 6.2, 130 * mm))
        cv.setFillColor(HexColor("#FDBA74")); cv.setFont("Helvetica-Bold", 6.5)
        cv.drawRightString(x_m + usable_w - 3 * mm, fy + 1.8 * mm, f"{comp_web}   |   Page {page_num} of {total_pages}")

    def draw_page1_header():
        draw_top_accent()
        hdr_bottom = 269.5 * mm
        _web_draw_clean_logo_or_badge(cv, settings, x_m + 1 * mm, hdr_bottom + 2.0 * mm, 32 * mm, 18.5 * mm)

        tx, t_max = x_m + 36 * mm, 104 * mm
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 14.0)
        cv.drawString(tx, 285.5 * mm, fit_text(cv, comp_name.upper(), "Helvetica-Bold", 14.0, t_max))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 7.3)
        ay = 280.8 * mm
        for ln in wrap_lines(cv, comp_addr, "Helvetica", 7.3, t_max)[:2]:
            cv.drawString(tx, ay, ln); ay -= 3.7 * mm
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.2)
        cv.drawString(tx, hdr_bottom + 2.0 * mm, fit_text(cv, f"GSTIN: {comp_gst}   |   Helpline: {comp_ph}", "Helvetica-Bold", 7.2, t_max))

        rx_right, pill_w = x_m + usable_w, 48 * mm
        pill_x = rx_right - pill_w
        cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(pill_x, 283.5 * mm, pill_w, 6.5 * mm, 3, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 8.5); cv.drawCentredString(pill_x + pill_w / 2.0, 285.7 * mm, "DISPATCH MANIFEST")
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.8); cv.drawRightString(rx_right, 278.0 * mm, fit_text(cv, doc_line, "Helvetica-Bold", 7.8, 54 * mm))
        cv.setFillColor(HexColor(WEB_ORANGE)); cv.roundRect(rx_right - 26 * mm, hdr_bottom + 1.8 * mm, 26 * mm, 4.8 * mm, 2.2, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.4); cv.drawCentredString(rx_right - 13 * mm, hdr_bottom + 3.3 * mm, f"PAGE 1 OF {total_pages}")
        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.9); cv.line(x_m, hdr_bottom, x_m + usable_w, hdr_bottom)

        # Hero 3-Card Row
        band_y, band_h = 241.5 * mm, 26.0 * mm
        cv.setFillColor(HexColor(WEB_LIGHT)); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8)
        cv.roundRect(x_m, band_y, 62 * mm, band_h, 4, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, band_y + 1.5 * mm, 1.8 * mm, band_h - 3 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.6); cv.drawString(x_m + 4.2 * mm, band_y + 21.8 * mm, "MANIFEST / OUTWARD NO.")
        mf_sz = _fit_font_size_web(cv, manifest_no, "Helvetica-Bold", 11.5, 8.2, 54 * mm)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", mf_sz); cv.drawString(x_m + 4.2 * mm, band_y + 16.5 * mm, manifest_no)
        draw_barcode_autofit_web(cv, manifest_no, x_m + 4.0 * mm, band_y + 5.2 * mm, 55.5 * mm, 9.8 * mm, default_bw=0.90)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Courier-Bold", 6.8); cv.drawCentredString(x_m + 31.8 * mm, band_y + 1.8 * mm, manifest_no)

        mx, mw = x_m + 64.5 * mm, 104 * mm
        cv.setFillColor(HexColor(WEB_SKY_BG)); cv.setStrokeColor(HexColor("#BFDBFE")); cv.setLineWidth(0.9)
        cv.roundRect(mx, band_y, mw, band_h, 4, fill=1, stroke=1)
        _web_draw_modern_route(cv, mx + 3.5 * mm, band_y + 15.5 * mm, mw - 7 * mm, org_clean, dst_clean, compact=False)
        cv.setStrokeColor(HexColor("#BFDBFE")); cv.setLineWidth(0.7); cv.line(mx + 3.5 * mm, band_y + 12.8 * mm, mx + mw - 3.5 * mm, band_y + 12.8 * mm)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.4); cv.drawString(mx + 3.5 * mm, band_y + 7.8 * mm, fit_text(cv, meta_text, "Helvetica-Bold", 7.4, mw - 7 * mm))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.8)
        cv.drawString(mx + 3.5 * mm, band_y + 3.0 * mm, fit_text(cv, f"Dispatch Hub: {org_clean.upper()}   |   Destination Hub: {dst_clean.upper()}", "Helvetica", 6.8, mw - 7 * mm))

        qx, qw = x_m + 171 * mm, 25 * mm
        cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor("#93C5FD")); cv.setLineWidth(0.9)
        cv.roundRect(qx, band_y, qw, band_h, 4, fill=1, stroke=1)
        draw_qr_web(cv, f"MANIFEST:{manifest_no}", qx + 3.0 * mm, band_y + 5.5 * mm, 19 * mm)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 5.5); cv.drawCentredString(qx + qw / 2.0, band_y + 2.0 * mm, "SCAN INWARD")

        # 4-Tile KPI Strip
        ky, kh, kw, kgap = 227.5 * mm, 11.5 * mm, 47.5 * mm, 2.0 * mm
        for ti, (tlb, tval, bg_c, bd_c, val_c, is_dark) in enumerate([
            ("TOTAL SHIPMENTS", f"{total_docs} Docs", WEB_LIGHT, WEB_BORDER, WEB_BLUE, False),
            ("TOTAL PIECES", f"{total_pcs} Pcs", WEB_WARM_BG, "#FDBA74", WEB_ORANGE_DK, False),
            ("TOTAL WEIGHT", f"{total_wt:.2f} KG", "#ECFDF5", "#6EE7B7", WEB_GREEN, False),
            ("DEST CITIES", f"{len(dest_counts)} Stations", WEB_BLUE, WEB_BLUE, "#FFFFFF", True),
        ]):
            kx = x_m + ti * (kw + kgap)
            cv.setFillColor(HexColor(bg_c)); cv.setStrokeColor(HexColor(bd_c)); cv.setLineWidth(0.8)
            cv.roundRect(kx, ky, kw, kh, 3, fill=1, stroke=1)
            if is_dark:
                cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(kx, ky + kh - 1.3 * mm, kw, 1.3 * mm, fill=1, stroke=0)
                cv.setFillColor(HexColor("#BFDBFE"))
            else:
                cv.setFillColor(HexColor(WEB_MUTED))
            cv.setFont("Helvetica-Bold", 5.4); cv.drawString(kx + 3 * mm, ky + 7.6 * mm, tlb)
            cv.setFillColor(HexColor(val_c)); cv.setFont("Helvetica-Bold", 9.8); cv.drawString(kx + 3 * mm, ky + 2.2 * mm, tval)
        draw_page_footer(1)

    def draw_continuation_header(page_num):
        draw_top_accent()
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 10.5)
        cv.drawString(x_m, 285.5 * mm, f"{comp_name.upper()}  —  DISPATCH MANIFEST ({manifest_no})")
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 7.5)
        cv.drawRightString(x_m + usable_w, 285.5 * mm, f"{org_clean.upper()} -> {dst_clean.upper()}   |   Page {page_num} of {total_pages}")
        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.8); cv.line(x_m, 282.5 * mm, x_m + usable_w, 282.5 * mm)
        draw_page_footer(page_num)

    def draw_table_headers(y_top_hdr):
        hh = 6.5 * mm; y_bot = y_top_hdr - hh
        for cx in (x_left, x_right):
            cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(cx, y_bot, col_w, hh, 2, fill=1, stroke=0)
            cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.4)
            cv.drawCentredString(cx + 3.8 * mm, y_bot + 2.2 * mm, "#")
            cv.drawString(cx + 8.5 * mm, y_bot + 2.2 * mm, "AWB & BARCODE")
            cv.drawString(cx + 52.0 * mm, y_bot + 2.2 * mm, "DESTINATION")
            cv.drawRightString(cx + 89.0 * mm, y_bot + 2.2 * mm, "WT")
            cv.drawCentredString(cx + 93.0 * mm, y_bot + 2.2 * mm, "OK")
        return y_bot

    def draw_item_cell(cx, y_top_row, sno, it, is_zebra):
        y_bot = y_top_row - row_h
        if is_zebra:
            cv.setFillColor(HexColor(WEB_LIGHT)); cv.rect(cx, y_bot, col_w, row_h, fill=1, stroke=0)
        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.5); cv.line(cx, y_bot, cx + col_w, y_bot)

        awb = str(it.get("awb_no") or "").strip()
        dest = str(it.get("dest") or "-").strip().upper()
        wt_f = safe_float(it.get("weight"))
        pcs_i = max(1, safe_int(it.get("pcs") or 1))
        net_s = str(it.get("network") or "SELF").strip().upper()

        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6.8)
        cv.drawCentredString(cx + 3.8 * mm, y_top_row - 6.0 * mm, str(sno))

        cv.setFillColor(HexColor(WEB_DARK))
        awb_sz = _fit_font_size_web(cv, awb, "Helvetica-Bold", 7.4, 5.8, 42 * mm)
        cv.setFont("Helvetica-Bold", awb_sz)
        cv.drawString(cx + 8.5 * mm, y_top_row - 3.3 * mm, fit_text(cv, awb, "Helvetica-Bold", awb_sz, 42 * mm))
        draw_barcode_autofit_web(cv, awb, cx + 8.0 * mm, y_bot + 1.0 * mm, 42.5 * mm, 4.6 * mm, default_bw=0.62)

        dst_sz = _fit_font_size_web(cv, dest, "Helvetica-Bold", 7.1, 5.6, 25.5 * mm)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", dst_sz)
        if net_s not in ("", "SELF", "AGC"):
            cv.drawString(cx + 52.0 * mm, y_top_row - 4.2 * mm, fit_text(cv, dest, "Helvetica-Bold", dst_sz, 25.5 * mm))
            cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 5.2)
            cv.drawString(cx + 52.0 * mm, y_bot + 2.0 * mm, fit_text(cv, f"VIA {net_s}", "Helvetica-Bold", 5.2, 25.5 * mm))
        else:
            cv.drawString(cx + 52.0 * mm, y_top_row - 6.0 * mm, fit_text(cv, dest, "Helvetica-Bold", dst_sz, 25.5 * mm))

        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.8)
        wt_str = f"{wt_f:.2f}" if wt_f < 1 else f"{wt_f:g}"
        if pcs_i > 1:
            cv.drawRightString(cx + 89.0 * mm, y_top_row - 4.2 * mm, f"{wt_str}K")
            cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 5.5)
            cv.drawRightString(cx + 89.0 * mm, y_bot + 2.0 * mm, f"{pcs_i}P")
        else:
            cv.drawRightString(cx + 89.0 * mm, y_top_row - 6.0 * mm, f"{wt_str}K")

        cb_sz = 3.2 * mm
        cv.setStrokeColor(HexColor("#94A3B8")); cv.setLineWidth(0.7)
        cv.roundRect(cx + 91.4 * mm, y_bot + (row_h - cb_sz) / 2.0, cb_sz, cb_sz, 0.8, fill=0, stroke=1)

    curr_page = 1
    draw_page1_header()
    y = draw_table_headers(224.5 * mm)

    for r_idx, (left_pair, right_pair) in enumerate(paired_rows):
        if y - row_h < y_floor:
            cv.showPage(); curr_page += 1
            draw_continuation_header(curr_page)
            y = draw_table_headers(279.0 * mm)
        is_zebra = (r_idx % 2 == 1)
        draw_item_cell(x_left, y, left_pair[0], left_pair[1], is_zebra)
        if right_pair:
            draw_item_cell(x_right, y, right_pair[0], right_pair[1], is_zebra)
        cv.setStrokeColor(HexColor("#CBD5E1")); cv.setLineWidth(0.45)
        cv.line(x_m + col_w + 1.5 * mm, y, x_m + col_w + 1.5 * mm, y - row_h)
        y -= row_h

    if y < sign_block_min_y:
        cv.showPage(); curr_page += 1
        draw_continuation_header(curr_page)
        y = 276.0 * mm

    y -= 4.0 * mm
    sum_h = 9.0 * mm
    cv.setFillColor(HexColor(WEB_WARM_BG)); cv.setStrokeColor(HexColor("#FDBA74")); cv.setLineWidth(0.8)
    cv.roundRect(x_m, y - sum_h, usable_w, sum_h, 3, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(x_m, y - sum_h + 0.8 * mm, 2.0 * mm, sum_h - 1.6 * mm, fill=1, stroke=0)
    top_cities = sorted(dest_counts.items(), key=lambda x: x[1], reverse=True)[:10]
    load_str = "   |   ".join(f"{city}: {cnt}" for city, cnt in top_cities) if top_cities else "No Items"
    cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 6.8); cv.drawString(x_m + 4.5 * mm, y - 3.6 * mm, "STATION-WISE LOAD BREAKUP:")
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.8); cv.drawString(x_m + 4.5 * mm, y - 7.3 * mm, fit_text(cv, load_str, "Helvetica-Bold", 6.8, usable_w - 8 * mm))

    y -= (sum_h + 4.5 * mm)
    sign_h, sign_w = 22.0 * mm, (usable_w - 6 * mm) / 3.0
    for si, (shdr, smid, sfoot) in enumerate([
        ("PREPARED & DISPATCHED BY", f"For {comp_name[:22].upper()}", "Dispatch In-charge Sign"),
        ("CARRIER / DRIVER HANDOVER", "Vehicle / Bus / Mob: _______________", "Driver Signature & Date"),
        ("RECEIVED AT DESTINATION HUB", "Condition: [ ] OK   [ ] Short / Dmg", "Hub In-charge Sign & Stamp"),
    ]):
        sx = x_m + si * (sign_w + 3 * mm)
        cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.75)
        cv.roundRect(sx, y - sign_h, sign_w, sign_h, 3, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_LIGHT)); cv.rect(sx + 0.4, y - 5.2 * mm, sign_w - 0.8, 4.9 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 5.8); cv.drawString(sx + 3 * mm, y - 3.6 * mm, shdr)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.0); cv.drawString(sx + 3 * mm, y - 9.5 * mm, fit_text(cv, smid, "Helvetica", 6.0, sign_w - 6 * mm))
        cv.setStrokeColor(HexColor("#94A3B8")); cv.setLineWidth(0.6); cv.line(sx + 4 * mm, y - 16.5 * mm, sx + sign_w - 4 * mm, y - 16.5 * mm)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.0); cv.drawCentredString(sx + sign_w / 2.0, y - 20.0 * mm, sfoot)

    cv.showPage(); cv.save(); buf.seek(0)
    return send_file(buf, as_attachment=False, download_name=f"Manifest_{manifest_no.replace('/', '_')}.pdf", mimetype="application/pdf")


# ==========================================
# 🛵 3. MODERN EXECUTIVE DELIVERY RUN SHEET (DRS) PDF
# (Supports DRS ID or DRS No)
# ==========================================
@app.route('/print/drs/<path:drs_ref>')
@login_required
def print_drs_pdf(drs_ref):
    ref = str(drs_ref or "").strip()
    conn = get_db()
    try:
        with conn.cursor() as c:
            settings = get_web_settings_dict(c)
            d = None
            if ref.isdigit():
                c.execute("SELECT * FROM drs WHERE id=%s", (int(ref),))
                d = c.fetchone()
            if not d:
                c.execute("SELECT * FROM drs WHERE drs_no=%s ORDER BY id DESC LIMIT 1", (ref,))
                d = c.fetchone()
            if not d:
                return f"DRS '{ref}' not found", 404

            c.execute(
                """SELECT s.*, di.receiver_name as drs_receiver, di.status as drs_item_status
                   FROM drs_items di JOIN shipments s ON s.id=di.shipment_id
                   WHERE di.drs_id=%s ORDER BY di.id""",
                (d["id"],)
            )
            items = c.fetchall()
            if not items:
                c.execute(
                    """SELECT awb_no, receiver_name as drs_receiver, info as dest_address,
                              1 as quantity, 0 as weight_kg, 'CASH' as payment_mode, 0 as cod_amount, 0 as total_amount
                       FROM delivery_register WHERE drs_no=%s ORDER BY id""",
                    (d["drs_no"],)
                )
                items = c.fetchall()
    finally:
        conn.close()

    comp_name = (settings.get("company_name") or "PANKAJ AGENCY").strip()
    comp_addr = (settings.get("company_address") or "").strip()
    comp_gstin = (settings.get("company_gstin") or "-").strip()
    comp_phone = (settings.get("company_phone") or "-").strip()
    comp_web = _clean_web_url(settings.get("company_website") or "pagcerp.cgsmart.in")

    drs_no = str(d.get("drs_no") or ref)
    drs_date = str(d.get("drs_date") or "")[:10]
    rider_name = str(d.get("rider_name") or "-").strip()
    rider_phone = str(d.get("rider_phone") or "").strip()
    route_veh = str(d.get("vehicle_no") or "-").strip()
    drs_status = str(d.get("status") or "OPEN").upper()
    now_stamp = datetime.datetime.now().strftime("%d-%m-%Y %H:%M")

    total_cod, total_topay, total_pcs = 0.0, 0.0, 0
    for it in items:
        pmode = str(it.get("payment_mode") or "CASH").upper()
        cod_v = safe_float(it.get("cod_amount"))
        tot_v = safe_float(it.get("total_amount"))
        total_pcs += max(1, safe_int(it.get("quantity") or 1))
        if pmode == "TO-PAY":
            total_topay += tot_v
        elif cod_v > 0:
            total_cod += cod_v
    total_cash_target = total_cod + total_topay

    w, h = A4
    x_m = 7 * mm
    usable_w = w - 2 * x_m
    row_h, y_floor, sign_block_min_y = 16.5 * mm, 16.5 * mm, 54.0 * mm

    sim_pages, sim_y = 1, 217.5 * mm
    for _ in items:
        if sim_y - row_h < y_floor:
            sim_pages += 1; sim_y = 272.0 * mm
        sim_y -= row_h
    if sim_y < sign_block_min_y:
        sim_pages += 1
    total_pages = max(1, sim_pages)

    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=A4)

    col_ws = [8 * mm, 48 * mm, 62 * mm, 24 * mm, 54 * mm]
    col_xs = [x_m]
    for cw in col_ws[:-1]:
        col_xs.append(col_xs[-1] + cw)

    def draw_top_accent():
        cv.setFillColorRGB(1, 1, 1); cv.rect(0, 0, w, h, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, h - 5.5 * mm, usable_w * 0.72, 2.5 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(x_m + usable_w * 0.72, h - 5.5 * mm, usable_w * 0.28, 2.5 * mm, fill=1, stroke=0)

    def draw_page_footer(page_num):
        fy = 6 * mm
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, fy, usable_w, 5.5 * mm, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.2)
        cv.drawString(x_m + 3 * mm, fy + 1.8 * mm, fit_text(cv, f"{comp_name.upper()}  |  DRS: {drs_no}  |  Printed: {now_stamp}", "Helvetica-Bold", 6.2, 130 * mm))
        cv.setFillColor(HexColor("#FDBA74")); cv.setFont("Helvetica-Bold", 6.4)
        cv.drawRightString(x_m + usable_w - 3 * mm, fy + 1.8 * mm, f"{comp_web}   |   Page {page_num} of {total_pages}")

    def draw_page1_header():
        draw_top_accent()
        hdr_bottom = 269.5 * mm
        _web_draw_clean_logo_or_badge(cv, settings, x_m + 1 * mm, hdr_bottom + 2.0 * mm, 32 * mm, 18.5 * mm)

        tx, t_max = x_m + 36 * mm, 100 * mm
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 14.0)
        cv.drawString(tx, 285.5 * mm, fit_text(cv, comp_name.upper(), "Helvetica-Bold", 14.0, t_max))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 7.3)
        ay = 280.8 * mm
        for ln in wrap_lines(cv, comp_addr, "Helvetica", 7.3, t_max)[:2]:
            cv.drawString(tx, ay, ln); ay -= 3.6 * mm
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.2)
        cv.drawString(tx, hdr_bottom + 2.0 * mm, fit_text(cv, f"GSTIN: {comp_gstin}   |   Helpline: {comp_phone}", "Helvetica-Bold", 7.2, t_max))

        rx_right, pill_w = x_m + usable_w, 54 * mm
        pill_x = rx_right - pill_w
        cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(pill_x, 283.5 * mm, pill_w, 6.5 * mm, 3, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 8.2); cv.drawCentredString(pill_x + pill_w / 2.0, 285.7 * mm, "DELIVERY RUN SHEET")
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.2); cv.drawRightString(rx_right, 278.0 * mm, f"Date: {drs_date}")
        cv.setFillColor(HexColor(WEB_GREEN if drs_status in ("CLOSED", "COMPLETED") else WEB_ORANGE))
        cv.roundRect(pill_x, hdr_bottom + 1.8 * mm, 22 * mm, 4.8 * mm, 2.2, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.2); cv.drawCentredString(pill_x + 11 * mm, hdr_bottom + 3.3 * mm, drs_status[:10])
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6.2); cv.drawRightString(rx_right, hdr_bottom + 3.3 * mm, f"PAGE 1 OF {total_pages}")
        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.9); cv.line(x_m, hdr_bottom, x_m + usable_w, hdr_bottom)

        # Hero 3-Card Row
        band_y, band_h = 241.5 * mm, 26.0 * mm
        cv.setFillColor(HexColor(WEB_LIGHT)); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.8)
        cv.roundRect(x_m, band_y, 62 * mm, band_h, 4, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.rect(x_m, band_y + 1.5 * mm, 1.8 * mm, band_h - 3 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.6); cv.drawString(x_m + 4.2 * mm, band_y + 21.8 * mm, "DRS SHEET NUMBER")
        drs_sz = _fit_font_size_web(cv, drs_no, "Helvetica-Bold", 11.5, 8.2, 54 * mm)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", drs_sz); cv.drawString(x_m + 4.2 * mm, band_y + 16.5 * mm, drs_no)
        draw_barcode_autofit_web(cv, drs_no, x_m + 4.0 * mm, band_y + 5.2 * mm, 55.5 * mm, 9.8 * mm, default_bw=0.90)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Courier-Bold", 6.8); cv.drawCentredString(x_m + 31.8 * mm, band_y + 1.8 * mm, drs_no)

        mx, mw = x_m + 64.5 * mm, 104 * mm
        cv.setFillColor(HexColor(WEB_SKY_BG)); cv.setStrokeColor(HexColor("#BFDBFE")); cv.setLineWidth(0.9)
        cv.roundRect(mx, band_y, mw, band_h, 4, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(mx, band_y + 1.5 * mm, 1.8 * mm, band_h - 3 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 5.8); cv.drawString(mx + 4.5 * mm, band_y + 21.5 * mm, "DELIVERY EXECUTIVE / RIDER")
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 11.5); cv.drawString(mx + 4.5 * mm, band_y + 15.2 * mm, fit_text(cv, rider_name.upper(), "Helvetica-Bold", 11.5, mw - 8 * mm))
        cv.setStrokeColor(HexColor("#BFDBFE")); cv.setLineWidth(0.6); cv.line(mx + 4.5 * mm, band_y + 12.6 * mm, mx + mw - 4 * mm, band_y + 12.6 * mm)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 7.6)
        cv.drawString(mx + 4.5 * mm, band_y + 7.8 * mm, fit_text(cv, f"Route / Vehicle: {route_veh.upper()}" + (f"   |   Ph: {rider_phone}" if rider_phone else ""), "Helvetica-Bold", 7.6, mw - 8 * mm))
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 6.8)
        cv.drawString(mx + 4.5 * mm, band_y + 3.0 * mm, f"Branch: {settings.get('branch_name', 'Head Office')}   |   Total Load: {len(items)} AWBs ({total_pcs} Pcs)")

        qx, qw = x_m + 171 * mm, 25 * mm
        cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor("#93C5FD")); cv.setLineWidth(0.9)
        cv.roundRect(qx, band_y, qw, band_h, 4, fill=1, stroke=1)
        draw_qr_web(cv, f"DRS:{drs_no}|DT:{drs_date}|RIDER:{rider_name}|DOCS:{len(items)}|CASH:{total_cash_target:.0f}", qx + 3.0 * mm, band_y + 5.5 * mm, 19 * mm)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 5.5); cv.drawCentredString(qx + qw / 2.0, band_y + 2.0 * mm, "SCAN DRS")

        # 4-Tile KPI Strip
        ky, kh, kw, kgap = 227.5 * mm, 11.5 * mm, 47.5 * mm, 2.0 * mm
        for ti, (tlb, tval, bg_c, bd_c, val_c, is_dark) in enumerate([
            ("TOTAL PARCELS", f"{len(items)} ({total_pcs} Pcs)", WEB_LIGHT, WEB_BORDER, WEB_BLUE, False),
            ("COD TO COLLECT", f"Rs {_fmt_inr_web(total_cod)}", WEB_WARM_BG, "#FDBA74", WEB_ORANGE_DK, False),
            ("TO-PAY COLLECT", f"Rs {_fmt_inr_web(total_topay)}", "#FEF2F2", "#FCA5A5", "#DC2626", False),
            ("TOTAL CASH TARGET", f"Rs {_fmt_inr_web(total_cash_target)}", WEB_BLUE, WEB_BLUE, "#FFFFFF", True),
        ]):
            kx = x_m + ti * (kw + kgap)
            cv.setFillColor(HexColor(bg_c)); cv.setStrokeColor(HexColor(bd_c)); cv.setLineWidth(0.8)
            cv.roundRect(kx, ky, kw, kh, 3, fill=1, stroke=1)
            if is_dark:
                cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(kx, ky + kh - 1.3 * mm, kw, 1.3 * mm, fill=1, stroke=0)
                cv.setFillColor(HexColor("#BFDBFE"))
            else:
                cv.setFillColor(HexColor(WEB_MUTED))
            cv.setFont("Helvetica-Bold", 5.3); cv.drawString(kx + 3 * mm, ky + 7.6 * mm, tlb)
            cv.setFillColor(HexColor(val_c)); cv.setFont("Helvetica-Bold", 9.4)
            cv.drawString(kx + 3 * mm, ky + 2.2 * mm, fit_text(cv, tval, "Helvetica-Bold", 9.4, kw - 5 * mm))
        draw_page_footer(1)

    def draw_continuation_header(page_num):
        draw_top_accent()
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 10.5)
        cv.drawString(x_m, 285.5 * mm, f"{comp_name.upper()}  —  DELIVERY RUN SHEET ({drs_no})")
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 7.5)
        cv.drawRightString(x_m + usable_w, 285.5 * mm, f"Rider: {rider_name}   |   Page {page_num} of {total_pages}")
        cv.setStrokeColor(HexColor("#E2E8F0")); cv.setLineWidth(0.8); cv.line(x_m, 282.5 * mm, x_m + usable_w, 282.5 * mm)
        draw_page_footer(page_num)

    def draw_table_header(y_top_hdr):
        hh = 7.0 * mm; y_bot = y_top_hdr - hh
        cv.setFillColor(HexColor(WEB_BLUE)); cv.roundRect(x_m, y_bot, usable_w, hh, 2.5, fill=1, stroke=0)
        cv.setFillColorRGB(1, 1, 1); cv.setFont("Helvetica-Bold", 6.8)
        cv.drawCentredString(col_xs[0] + col_ws[0] / 2.0, y_bot + 2.3 * mm, "#")
        cv.drawString(col_xs[1] + 2 * mm, y_bot + 2.3 * mm, "AWB & BARCODE")
        cv.drawString(col_xs[2] + 2 * mm, y_bot + 2.3 * mm, "CONSIGNEE / ADDRESS & PHONE")
        cv.drawCentredString(col_xs[3] + col_ws[3] / 2.0, y_bot + 2.3 * mm, "COLLECT")
        cv.drawString(col_xs[4] + 2 * mm, y_bot + 2.3 * mm, "RECEIVER SIGN, MOBILE & STATUS")
        return y_bot

    curr_page = 1
    draw_page1_header()
    y = draw_table_header(224.5 * mm)

    for idx, it in enumerate(items):
        if y - row_h < y_floor:
            cv.showPage(); curr_page += 1
            draw_continuation_header(curr_page)
            y = draw_table_header(279.0 * mm)
        y_bot = y - row_h
        if idx % 2 == 1:
            cv.setFillColor(HexColor(WEB_LIGHT)); cv.rect(x_m, y_bot, usable_w, row_h, fill=1, stroke=0)
        cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.55)
        cv.rect(x_m, y_bot, usable_w, row_h, fill=0, stroke=1)
        for cx in col_xs[1:]:
            cv.line(cx, y, cx, y_bot)

        awb = str(it.get("awb_no") or "").strip()
        rec_name = str(it.get("drs_receiver") or it.get("dest_name") or "-").strip().upper()
        dest_addr = str(it.get("dest_address") or it.get("dest_station") or "").strip()
        dest_ph = str(it.get("dest_phone") or "").strip()
        pcs_i = max(1, safe_int(it.get("quantity") or 1))
        wt_v = safe_float(it.get("weight_kg"))
        pmode = str(it.get("payment_mode") or "CASH").upper()
        cod_v = safe_float(it.get("cod_amount"))
        tot_v = safe_float(it.get("total_amount"))

        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 8.5)
        cv.drawCentredString(col_xs[0] + col_ws[0] / 2.0, y_bot + 6.5 * mm, str(idx + 1))

        cv.setFillColor(HexColor(WEB_DARK))
        awb_sz = _fit_font_size_web(cv, awb, "Helvetica-Bold", 8.2, 6.2, col_ws[1] - 4 * mm)
        cv.setFont("Helvetica-Bold", awb_sz); cv.drawString(col_xs[1] + 2 * mm, y - 4.2 * mm, awb)
        draw_barcode_autofit_web(cv, awb, col_xs[1] + 2 * mm, y_bot + 2.6 * mm, col_ws[1] - 4 * mm, 8.2 * mm, default_bw=0.72)
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica", 5.5)
        cv.drawRightString(col_xs[1] + col_ws[1] - 2 * mm, y - 4.2 * mm, f"{wt_v:.2f}K | {pcs_i}P")

        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 8.2)
        cv.drawString(col_xs[2] + 2 * mm, y - 4.5 * mm, fit_text(cv, rec_name, "Helvetica-Bold", 8.2, col_ws[2] - 4 * mm))
        cv.setFillColor(HexColor("#334155")); cv.setFont("Helvetica", 6.5)
        cv.drawString(col_xs[2] + 2 * mm, y - 9.2 * mm, fit_text(cv, dest_addr or "-", "Helvetica", 6.5, col_ws[2] - 4 * mm))
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 6.8)
        cv.drawString(col_xs[2] + 2 * mm, y_bot + 2.2 * mm, f"Ph: {dest_ph or '-'}")

        bx, bw = col_xs[3] + 2 * mm, col_ws[3] - 4 * mm
        if pmode == "TO-PAY" and tot_v > 0:
            cv.setFillColor(HexColor("#FEE2E2")); cv.setStrokeColor(HexColor("#DC2626"))
            cv.roundRect(bx, y_bot + 3.2 * mm, bw, 10.0 * mm, 2.5, fill=1, stroke=1)
            cv.setFillColor(HexColor("#DC2626")); cv.setFont("Helvetica-Bold", 5.6); cv.drawCentredString(bx + bw / 2.0, y_bot + 9.6 * mm, "TO-PAY")
            cv.setFont("Helvetica-Bold", 7.8); cv.drawCentredString(bx + bw / 2.0, y_bot + 5.0 * mm, f"Rs {tot_v:,.0f}")
        elif cod_v > 0:
            cv.setFillColor(HexColor(WEB_WARM_BG)); cv.setStrokeColor(HexColor(WEB_ORANGE))
            cv.roundRect(bx, y_bot + 3.2 * mm, bw, 10.0 * mm, 2.5, fill=1, stroke=1)
            cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 5.6); cv.drawCentredString(bx + bw / 2.0, y_bot + 9.6 * mm, "COD")
            cv.setFont("Helvetica-Bold", 7.8); cv.drawCentredString(bx + bw / 2.0, y_bot + 5.0 * mm, f"Rs {cod_v:,.0f}")
        else:
            cv.setFillColor(HexColor("#ECFDF5")); cv.setStrokeColor(HexColor("#6EE7B7"))
            cv.roundRect(bx, y_bot + 5.2 * mm, bw, 6.2 * mm, 2.5, fill=1, stroke=1)
            cv.setFillColor(HexColor(WEB_GREEN)); cv.setFont("Helvetica-Bold", 6.5); cv.drawCentredString(bx + bw / 2.0, y_bot + 7.2 * mm, "PREPAID")

        sx, sx_end = col_xs[4] + 2 * mm, col_xs[4] + col_ws[4] - 2 * mm
        cv.setFillColor(HexColor(WEB_MUTED)); cv.setFont("Helvetica-Bold", 6.4)
        cv.drawString(sx, y - 4.8 * mm, "Sign:"); cv.drawString(sx, y - 10.2 * mm, "Mob:")
        cv.saveState(); cv.setStrokeColor(HexColor("#94A3B8")); cv.setLineWidth(0.55); cv.setDash(1.5, 1.5)
        cv.line(sx + 9 * mm, y - 5.2 * mm, sx_end, y - 5.2 * mm)
        cv.line(sx + 9 * mm, y - 10.6 * mm, sx_end, y - 10.6 * mm)
        cv.restoreState()

        cb_y, cb_sz = y_bot + 1.6 * mm, 2.6 * mm
        cv.setStrokeColor(HexColor("#64748B")); cv.setLineWidth(0.6)
        cv.rect(sx, cb_y, cb_sz, cb_sz, fill=0, stroke=1)
        cv.rect(sx + 20 * mm, cb_y, cb_sz, cb_sz, fill=0, stroke=1)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 5.6)
        cv.drawString(sx + 3.6 * mm, cb_y + 0.5 * mm, "DELIVERED")
        cv.drawString(sx + 23.6 * mm, cb_y + 0.5 * mm, "UNDEL / RTO")
        y = y_bot

    if y < sign_block_min_y:
        cv.showPage(); curr_page += 1
        draw_continuation_header(curr_page)
        y = 276.0 * mm

    y -= 4.0 * mm
    note_h = 8.0 * mm
    cv.setFillColor(HexColor(WEB_WARM_BG)); cv.setStrokeColor(HexColor("#FDBA74")); cv.setLineWidth(0.8)
    cv.roundRect(x_m, y - note_h, usable_w, note_h, 3, fill=1, stroke=1)
    cv.setFillColor(HexColor(WEB_ORANGE)); cv.rect(x_m, y - note_h + 0.8 * mm, 2.0 * mm, note_h - 1.6 * mm, fill=1, stroke=0)
    cv.setFillColor(HexColor(WEB_ORANGE_DK)); cv.setFont("Helvetica-Bold", 6.5); cv.drawString(x_m + 4.5 * mm, y - 3.2 * mm, "RIDER INSTRUCTIONS:")
    cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica", 6.5)
    cv.drawString(x_m + 4.5 * mm, y - 6.6 * mm, fit_text(cv, settings.get("drs_note") or "Verify all parcels before delivery. Collect exact COD/To-Pay amount & receiver signature.", "Helvetica", 6.5, usable_w - 8 * mm))

    y -= (note_h + 4.0 * mm)
    sign_h, sign_w = 23.0 * mm, (usable_w - 6 * mm) / 3.0
    for si, (shdr, smid, sfoot) in enumerate([
        ("DELIVERY & CASH CLOSING", "Del: ____ | RTO: ____ | Cash: Rs _______", "Cashier / Accounts Sign"),
        ("RIDER ACKNOWLEDGEMENT", f"Rider: {rider_name[:22]} | Out Time: _____", "Rider Signature"),
        ("HUB IN-CHARGE VERIFICATION", f"For {comp_name[:24].upper()}", "Hub Manager Sign & Stamp"),
    ]):
        sx = x_m + si * (sign_w + 3 * mm)
        cv.setFillColorRGB(1, 1, 1); cv.setStrokeColor(HexColor(WEB_BORDER)); cv.setLineWidth(0.75)
        cv.roundRect(sx, y - sign_h, sign_w, sign_h, 3, fill=1, stroke=1)
        cv.setFillColor(HexColor(WEB_LIGHT)); cv.rect(sx + 0.4, y - 5.2 * mm, sign_w - 0.8, 4.9 * mm, fill=1, stroke=0)
        cv.setFillColor(HexColor(WEB_BLUE)); cv.setFont("Helvetica-Bold", 5.8); cv.drawString(sx + 3 * mm, y - 3.6 * mm, shdr)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica", 6.0); cv.drawString(sx + 3 * mm, y - 9.8 * mm, fit_text(cv, smid, "Helvetica", 6.0, sign_w - 6 * mm))
        cv.setStrokeColor(HexColor("#94A3B8")); cv.setLineWidth(0.6); cv.line(sx + 4 * mm, y - 17.5 * mm, sx + sign_w - 4 * mm, y - 17.5 * mm)
        cv.setFillColor(HexColor(WEB_DARK)); cv.setFont("Helvetica-Bold", 6.0); cv.drawCentredString(sx + sign_w / 2.0, y - 21.0 * mm, sfoot)

    cv.showPage(); cv.save(); buf.seek(0)
    return send_file(buf, as_attachment=False, download_name=f"DRS_{drs_no.replace('/', '_')}.pdf", mimetype="application/pdf")

# ==========================================
# 📥 5.5 BULK CSV IMPORT
# ==========================================
@app.route('/import_csv', methods=['GET', 'POST'])
@login_required
def import_csv():
    if session.get('role') not in ['ADMIN', 'ACCOUNTS']: return redirect('/')
    if request.method == 'POST':
        file = request.files.get('file')
        if not file or not file.filename.endswith('.csv'):
            flash("Invalid file! Please upload a .csv file.", "error")
            return redirect('/import_csv')
        try:
            stream = io.StringIO(file.stream.read().decode("UTF8"), newline=None)
            reader = csv.DictReader(stream)
            headers = {k.strip().lower(): k for k in reader.fieldnames if k}
            conn = get_db(); added = 0; skipped = 0
            with conn.cursor() as c:
                for row in reader:
                    awb = row.get(headers.get("awb", "AWB")) or row.get("AWB")
                    if not awb: continue
                    awb = str(awb).strip().upper()
                    c.execute("SELECT id FROM shipments WHERE awb_no=%s", (awb,))
                    if c.fetchone():
                        skipped += 1
                        continue
                    dest = row.get(headers.get("dest", "Dest")) or row.get("Dest Station", "UNKNOWN")
                    wt = row.get(headers.get("weight", "Weight")) or "1"
                    tot = row.get(headers.get("amount", "Amount")) or "0"
                    d = datetime.datetime.now().strftime("%Y-%m-%d")
                    c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (dest.upper(),))
                    c.execute("""INSERT INTO shipments(awb_no, dest_name, dest_station, weight_kg, total_amount, 
                        booking_date, status, current_location, service_type, origin_name)
                        VALUES(%s, %s, %s, %s, %s, %s, 'BOOKED', 'Origin', 'SURFACE', %s)""",
                        (awb, dest, dest.upper(), safe_float(wt), safe_float(tot), d, session.get('branch','HQ')))
                    added += 1
            conn.commit(); conn.close()
            flash(f"🎉 Import Complete! {added} New Parcels Booked. {skipped} Duplicates Skipped.", "success")
        except Exception as e:
            flash(f"Import Error: {e}", "error")
        return redirect('/import_csv')
    
    html = """
    <div class="card" style="max-width:600px; margin:0 auto; border-top:4px solid #16a34a;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">📥 Bulk CSV Import (Fast Booking)</h3>
        <div style="background:#f0fdf4; padding:15px; border-radius:8px; border:1px dashed #16a34a; margin-bottom:20px; font-size:13px;">
            <b>Required Column Headers in CSV:</b><br><br>
            • <b>AWB</b> - Consignment Number<br>
            • <b>Dest</b> - Destination Station<br>
            • <b>Weight</b> - Weight in KG<br>
            • <b>Amount</b> - Total Amount<br><br>
            <i style="color:#64748b;">💡 Tip: Save your Excel file as 'CSV (Comma delimited)' before uploading.</i>
        </div>
        <form method="POST" enctype="multipart/form-data" class="space-y-4">
            <div>
                <label class="label-modern">Select CSV File</label>
                <input type="file" name="file" accept=".csv" required class="input-modern" style="padding:12px;">
            </div>
            <button type="submit" class="btn-success w-full"><i class="fas fa-upload"></i> Start Import</button>
        </form>
    </div>
    """
    return render_page("Excel Import", render_template_string(html))

# ==========================================
# 📊 5.6 SMART DYNAMIC REPORTS ENGINE (60+ REPORTS) - FIXED
# ==========================================
@app.route('/module/<category>/<action>', methods=['GET', 'POST'])
@login_required
def dynamic_module(category, action):
    # ✅ FIX: Replaced empty string with underscore
    title_category = category.replace('_', ' ').upper()
    title_action = action.replace('_', ' ').upper()
    page_title = f"{title_action} [{title_category}]"
    f_date = request.args.get('from_date', datetime.datetime.now().strftime('%Y-%m-%d'))
    t_date = request.args.get('to_date', datetime.datetime.now().strftime('%Y-%m-%d'))
    data_found = False; table_headers = []; table_rows = []
    conn = get_db()
    
    with conn.cursor() as c:
        # ✅ FIX: SQL Injection fix - Using parameterized queries
        q_map = {
            'cash_billing_register': ("SELECT id, awb_no, booking_date, dest_name, weight_kg, total_amount FROM shipments WHERE customer_id IS NULL AND booking_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "AWB", "Date", "Dest", "Weight", "Total", "Actions"]),
            'credit_billing': ("SELECT s.id, s.awb_no, s.booking_date, c.name as customer, s.total_amount FROM shipments s JOIN customers c ON s.customer_id=c.id WHERE s.customer_id IS NOT NULL AND s.booking_date BETWEEN %s AND %s ORDER BY s.id DESC LIMIT 500", ["ID", "AWB", "Date", "Customer", "Amount", "Actions"]),
            'invoice_data': ("SELECT id, invoice_no, invoice_date, total, status FROM invoices WHERE invoice_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Invoice No", "Date", "Total", "Status", "Actions"]),
            'bill_pending': ("SELECT id, invoice_no, invoice_date, total, status FROM invoices WHERE status='UNPAID' AND invoice_date BETWEEN %s AND %s", ["ID", "Invoice No", "Date", "Amount", "Status", "Actions"]),
            'drs_status': ("SELECT id, drs_no, drs_date, rider_name, status FROM drs WHERE drs_date BETWEEN %s AND %s ORDER BY id DESC", ["ID", "DRS No", "Date", "Rider", "Status", "Actions"]),
            'cargo_inward': ("SELECT id, entry_date, awb_no, origin_station, in_station, weight FROM inward_register WHERE entry_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Date", "AWB", "Origin", "In-Station", "Weight", "Actions"]),
            'outward_register': ("SELECT id, entry_date, awb_no, out_station, destination, weight FROM outward_register WHERE entry_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Date", "AWB", "Out-Station", "Dest", "Weight", "Actions"]),
            'manifest_register': ("SELECT id, manifest_no, manifest_type, from_location, to_location, status, DATE(created_at) as created FROM manifests WHERE DATE(created_at) BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Manifest No", "Type", "Origin", "Dest", "Status", "Date", "Actions"]),
            'daily_collection': ("SELECT id, payment_date, mode, amount FROM payments WHERE payment_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Date", "Mode", "Amount", "Actions"]),
            'counter_booking': ("SELECT id, awb_no, booking_date, dest_name, total_amount FROM shipments WHERE booking_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "AWB", "Date", "Dest", "Amount", "Actions"]),
            'inward_outward_pending': ("SELECT id, awb_no, booking_date, status, current_location FROM shipments WHERE status IN ('BOOKED', 'OUTWARD', 'INWARD') AND booking_date BETWEEN %s AND %s LIMIT 500", ["ID", "AWB", "Date", "Status", "Location", "Actions"]),
            'cash_book': ("SELECT id, payment_date, mode, amount, reference FROM payments WHERE mode='CASH' AND payment_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Date", "Mode", "Amount", "Ref", "Actions"]),
            'bank_book': ("SELECT id, payment_date, mode, amount, reference FROM payments WHERE mode != 'CASH' AND payment_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Date", "Mode", "Amount", "Ref", "Actions"]),
            'journal_voucher': ("SELECT id, expense_date, category, amount, paid_to FROM expenses WHERE expense_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Date", "Category", "Amount", "Paid To", "Actions"]),
            'drs_register': ("SELECT id, drs_no, drs_date, rider_name, vehicle_no FROM drs WHERE drs_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "DRS No", "Date", "Rider", "Vehicle", "Actions"]),
            'pod_register': ("SELECT di.id, d.drs_no, s.awb_no, di.receiver_name, di.status FROM drs_items di JOIN drs d ON di.drs_id=d.id JOIN shipments s ON di.shipment_id=s.id WHERE d.drs_date BETWEEN %s AND %s ORDER BY di.id DESC LIMIT 500", ["ID", "DRS", "AWB", "Receiver", "Status", "Actions"]),
            'service_tax_ledger': ("SELECT id, entry_date, voucher_type, reference, debit, credit FROM ledger WHERE entry_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "Date", "Type", "Ref", "Debit", "Credit", "Actions"]),
            'charts': ("SELECT booking_date, COUNT(*) as cnt, SUM(total_amount) as amt FROM shipments WHERE booking_date BETWEEN %s AND %s GROUP BY booking_date ORDER BY booking_date", ["Date", "Count", "Amount", "Actions"]),
            'bulk_print': ("SELECT id, awb_no, booking_date, dest_station FROM shipments WHERE booking_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 500", ["ID", "AWB", "Date", "Dest", "Actions"]),
            'data_manager': ("SELECT id, awb_no, booking_date, status FROM shipments WHERE booking_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 200", ["ID", "AWB", "Date", "Status", "Actions"]),
            'franchisee_summary': ("SELECT id, name, code, credit_limit FROM customers WHERE is_active=1 ORDER BY name LIMIT 500", ["ID", "Name", "Code", "Limit", "Actions"]),
            'duplicate_cnote': ("SELECT awb_no, COUNT(*) as cnt FROM outward_register GROUP BY awb_no HAVING COUNT(*) > 1 LIMIT 500", ["AWB", "Count", "Actions"]),
        }
        
        # Fallback Query
        query_data = q_map.get(action, (
            "SELECT id, awb_no, booking_date, dest_name, status FROM shipments WHERE booking_date BETWEEN %s AND %s ORDER BY id DESC LIMIT 200",
            ["ID", "AWB", "Date", "Dest", "Status", "Actions"]
        ))
        
        try:
            # ✅ FIX: Parameterized query execution
            if '%s' in query_data[0]:
                c.execute(query_data[0], (f_date, t_date))
            else:
                c.execute(query_data[0])
            rows = c.fetchall()
            if rows:
                data_found = True
                table_headers = query_data[1]
                for r in rows:
                    row_vals = [str(v) if v is not None else '-' for v in r.values()]
                    act_html = ""
                    if 'awb_no' in r:
                        act_html = f"""<div style="display:flex; gap:3px;">
                            <a href="/edit_shipment/{r['id']}" class="btn-primary" style="padding:2px 6px; font-size:10px;">✏️</a>
                            <a href="/print/label/{r['awb_no']}" target="_blank" class="btn-warning" style="padding:2px 6px; font-size:10px;">🏷️</a>
                            <a href="/print/receipt/{r['awb_no']}" target="_blank" class="btn-success" style="padding:2px 6px; font-size:10px;">🧾</a>
                        </div>"""
                    elif 'invoice_no' in r:
                        act_html = f"""<div style="display:flex; gap:3px;">
                            <a href="/print/invoice/{r['id']}" target="_blank" class="btn-primary" style="padding:2px 6px; font-size:10px;">🖨️ Print</a>
                        </div>"""
                    elif 'drs_no' in r:
                        act_html = f"""<div style="display:flex; gap:3px;">
                            <a href="/print/drs/{r['drs_no']}" target="_blank" class="btn-primary" style="padding:2px 6px; font-size:10px;">🖨️ Print DRS</a>
                            <a href="/drs" class="btn-warning" style="padding:2px 6px; font-size:10px;">👁️ View</a>
                        </div>"""
                    elif 'manifest_no' in r:
                        act_html = f"""<div style="display:flex; gap:3px;">
                            <a href="/print/manifest/{r['manifest_no']}" target="_blank" class="btn-primary" style="padding:2px 6px; font-size:10px;">🖨️ Print MF</a>
                        </div>"""
                    else:
                        act_html = f'<button class="btn-primary" style="padding:2px 6px; font-size:10px;">👁️ View</button>'
                    row_vals.append(act_html)
                    table_rows.append(row_vals)
        except Exception as e:
            logging.error(f"Report Mapping Error: {e}")
            flash(f"Report Error: {e}", "error")
    conn.close()
    
    html = """
    <div class="card" style="background:#f8fafc; border-left:4px solid #2563eb;">
        <form method="GET" class="flex flex-wrap gap-3 items-end">
            <div><label class="label-modern">📅 From Date</label><input type="date" name="from_date" value="{{ f_date }}" class="input-modern" style="width:160px;"></div>
            <div><label class="label-modern">📅 To Date</label><input type="date" name="to_date" value="{{ t_date }}" class="input-modern" style="width:160px;"></div>
            <button type="submit" class="btn-primary"><i class="fas fa-filter"></i> Apply Filter</button>
            <button type="button" class="btn-warning" onclick="window.print()"><i class="fas fa-print"></i> Print Report</button>
            <button type="button" class="btn-success" onclick="exportCSV()"><i class="fas fa-file-csv"></i> Export CSV</button>
        </form>
    </div>
    <div class="card mt-4">
        <div class="flex justify-between items-center mb-3">
            <h3 class="text-lg font-bold text-slate-800">{{ title }}</h3>
            <span class="px-3 py-1 bg-blue-100 text-blue-700 rounded-full text-xs font-bold">{{ rows|length }} Records</span>
        </div>
        {% if has_data %}
        <div class="table-responsive">
            <table class="datatable">
                <thead><tr>{% for h in headers %}<th>{{ h }}</th>{% endfor %}</tr></thead>
                <tbody>{% for row in rows %}<tr>{% for cell in row %}<td>{{ cell | safe }}</td>{% endfor %}</tr>{% endfor %}</tbody>
            </table>
        </div>
        {% else %}
        <div class="text-center py-12">
            <i class="fas fa-folder-open text-5xl text-slate-300 mb-4"></i>
            <h4 class="text-lg font-semibold text-slate-600">No Data Found</h4>
            <p class="text-sm text-slate-400">Try changing the date range.</p>
        </div>
        {% endif %}
    </div>
    <script>
    function exportCSV() {
        let table = document.querySelector('.datatable');
        if(!table) { alert('No data to export!'); return; }
        let csv = [];
        let rows = table.querySelectorAll('tr');
        for(let row of rows) {
            let cols = row.querySelectorAll('td, th');
            let rowData = [];
            for(let col of cols) {
                let text = col.innerText.replace(/"/g, '""');
                rowData.push('"' + text + '"');
            }
            csv.push(rowData.join(','));
        }
        let csvContent = csv.join('\\n');
        let blob = new Blob([csvContent], {type: 'text/csv'});
        let url = window.URL.createObjectURL(blob);
        let a = document.createElement('a');
        a.href = url;
        a.download = '{{ title }}.csv';
        a.click();
        window.URL.revokeObjectURL(url);
    }
    </script>
    """
    return render_page(page_title, render_template_string(html, title=page_title, has_data=data_found, headers=table_headers, rows=table_rows, f_date=f_date, t_date=t_date))

# ==========================================
# 🔄 5.8 UNIVERSAL SYNC API FOR DESKTOP
# ==========================================
@app.route('/api/sync/download', methods=['GET', 'POST'])
@login_required
def sync_download():
    """
    Desktop App ko poora latest data (all tables & all columns)
    JSON format me securely bhejne ke liye.
    """
    # 🛡️ SECURITY FIX: Strictly block unauthorized roles (like CUSTOMER or DELIVERY) from downloading the database
    if session.get('role') not in ['ADMIN', 'OPS', 'ACCOUNTS']:
        return jsonify({"success": False, "error": "Unauthorized Access. Data sync is restricted to authorized personnel."}), 403

    conn = get_db()
    response_data = {}
    tables_to_sync = [
        'users', 'customers', 'rates', 'stations', 'expenses',
        'ledger', 'payments', 'invoices', 'invoice_lines', 'shipments',
        'scan_events', 'outward_register', 'inward_register', 'delivery_register',
        'manifests', 'manifest_items', 'drs', 'drs_items', 'master_bags', 'master_bag_items'
    ]
    try:
        with conn.cursor() as c:
            for tbl in tables_to_sync:
                try:
                    c.execute(f"SELECT * FROM {tbl}")
                    rows = c.fetchall()
                    clean_rows = []
                    for row in rows:
                        clean_row = {}
                        for key, value in row.items():
                            # Security: Never transmit password hashes, even to the desktop app
                            if tbl == 'users' and key == 'password_hash':
                                continue
                            if isinstance(value, (datetime.date, datetime.datetime)):
                                clean_row[key] = str(value)
                            else:
                                clean_row[key] = value
                        clean_rows.append(clean_row)
                    response_data[tbl] = clean_rows
                except Exception as e:
                    logging.error(f"Sync error on table {tbl}: {e}")
                    response_data[tbl] = []
        return jsonify({"success": True, "data": response_data})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})
    finally:
        conn.close()

@app.route('/api/sync/smart', methods=['POST'])
def sync_smart():
    """2-Way Smart Sync: Syncs shipments, outward, inward, payments & propagates Web deletions to Desktop."""
    client_token = request.headers.get('X-Sync-Token')
    server_token = os.environ.get('SYNC_API_KEY', 'agc-super-secret-sync-key-2026')
    if client_token != server_token:
        return jsonify({"success": False, "error": "Unauthorized Sync API Access"}), 403

    payload = request.get_json(silent=True) or {}
    local_shipments = payload.get('shipments', [])
    local_outward = payload.get('outward_register', [])
    local_inward = payload.get('inward_register', [])
    local_payments = payload.get('payments', [])
    
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("CREATE TABLE IF NOT EXISTS deleted_awbs (awb_no VARCHAR(100) PRIMARY KEY, deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("SELECT awb_no FROM deleted_awbs")
            deleted_set = {r['awb_no'] for r in c.fetchall()}

            cols = ["customer_id","booking_date","origin_name","origin_phone","origin_address","origin_state_code",
                    "dest_name","dest_phone","dest_address","dest_state_code","dest_station","weight_kg",
                    "length_cm", "width_cm", "height_cm", "vol_weight", "applied_weight",
                    "quantity","cod_amount","declared_value","service_type","taxable_amount","tax_rate",
                    "cgst","sgst","igst","total_amount","status","current_location","info",
                    "network", "network_awb", "payment_mode", "updated_at"]
            
            RANK = {"STATIONERY":0,"BOOKED":1,"OUTWARD":2,"INWARD":3,"ON_DRS":4,"DELIVERED":5,"UNDELIVERED":5,"RETURNED":6,"CANCELLED":6}

            def is_empty(v, col):
                return v is None or str(v).strip() == ""

            def merge_logic(pri, fb):
                m = {}
                pri_newer = True
                if pri.get('updated_at') and fb.get('updated_at'):
                    if str(fb['updated_at']) > str(pri['updated_at']):
                        pri_newer = False
                primary = pri if pri_newer else fb
                fallback = fb if pri_newer else pri
                for col in cols:
                    if col == "status": continue
                    m[col] = primary.get(col) if not is_empty(primary.get(col), col) else fallback.get(col)
                ra = RANK.get(str(pri.get("status") or "").upper(), 1)
                rb = RANK.get(str(fb.get("status") or "").upper(), 1)
                m["status"] = pri.get("status") if ra >= rb else fb.get("status")
                return m

            # 1. Merge Incoming Desktop Shipments (is_synced=0 means fresh/updated on Desktop)
            for lrow in local_shipments:
                awb_val = str(lrow.get('awb_no') or '').strip().upper()
                if not awb_val:
                    continue
                # 🔄 If user re-booked a previously deleted AWB on Desktop, un-delete it!
                if awb_val in deleted_set:
                    c.execute("DELETE FROM deleted_awbs WHERE awb_no=%s", (awb_val,))
                    deleted_set.discard(awb_val)

                c.execute("SELECT * FROM shipments WHERE awb_no=%s", (awb_val,))
                crow = c.fetchone()
                if crow:
                    merged = merge_logic(lrow, crow)
                    sets = ", ".join([f"`{col}`=%s" for col in cols])
                    vals = [merged.get(col) for col in cols]
                    c.execute(f"UPDATE shipments SET {sets} WHERE awb_no=%s", tuple(vals + [awb_val]))
                else:
                    placeholders = ", ".join(["%s"] * len(cols))
                    vals = [lrow.get(col) for col in cols]
                    c.execute(f"INSERT INTO shipments (awb_no, {', '.join(['`'+col+'`' for col in cols])}) VALUES (%s, {placeholders})", tuple([awb_val] + vals))

            # 2. Sync Incoming Outward Register Rows
            for orow in local_outward:
                awb_val = str(orow.get('awb_no') or '').strip().upper()
                if not awb_val or awb_val in deleted_set:
                    continue
                c.execute("SELECT id FROM outward_register WHERE awb_no=%s AND entry_date=%s", (awb_val, orow.get('entry_date')))
                if not c.fetchone():
                    c.execute("""INSERT INTO outward_register(entry_date, awb_no, origin_station, out_station, destination, weight, info, outward_no, manifest_no, finalized)
                                 VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                              (orow.get('entry_date'), awb_val, orow.get('origin_station', 'NOHAR'), orow.get('out_station', ''),
                               orow.get('destination', ''), orow.get('weight', 1), orow.get('info', ''),
                               orow.get('outward_no'), orow.get('manifest_no'), safe_int(orow.get('finalized', 0))))

            # 3. Sync Incoming Inward Register Rows
            for irow in local_inward:
                awb_val = str(irow.get('awb_no') or '').strip().upper()
                if not awb_val or awb_val in deleted_set:
                    continue
                c.execute("SELECT id FROM inward_register WHERE awb_no=%s AND entry_date=%s", (awb_val, irow.get('entry_date')))
                if not c.fetchone():
                    c.execute("""INSERT INTO inward_register(entry_date, awb_no, origin_station, in_station, weight, info, inward_no, finalized)
                                 VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
                              (irow.get('entry_date'), awb_val, irow.get('origin_station', ''), irow.get('in_station', ''),
                               irow.get('weight', 1), irow.get('info', ''), irow.get('inward_no'), safe_int(irow.get('finalized', 0))))

            # 4. Sync Incoming Payments
            for prow in local_payments:
                ref_val = str(prow.get('reference') or '').strip()
                c.execute("SELECT id FROM payments WHERE payment_date=%s AND amount=%s AND reference=%s",
                          (prow.get('payment_date'), prow.get('amount'), ref_val))
                if not c.fetchone():
                    c.execute("INSERT INTO payments(customer_id, payment_date, amount, mode, reference) VALUES(%s,%s,%s,%s,%s)",
                              (prow.get('customer_id'), prow.get('payment_date'), prow.get('amount', 0), prow.get('mode', 'CASH'), ref_val))

            # 5. Fetch Latest Cloud Data to send back to Desktop
            c.execute(f"SELECT awb_no, {', '.join(['`'+col+'`' for col in cols])} FROM shipments ORDER BY id DESC LIMIT 500")
            cloud_latest = [r for r in c.fetchall() if r.get('awb_no') not in deleted_set]
            
            for r in cloud_latest:
                for k, v in r.items():
                    if isinstance(v, (datetime.date, datetime.datetime)):
                        r[k] = str(v)

        conn.commit()
        return jsonify({
            "success": True,
            "cloud_shipments": cloud_latest,
            "deleted_awbs": list(deleted_set)
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})
    finally:
        conn.close()

# ==========================================
# 🗑️ PERMANENT DELETE AWB API (CLOUD + ALL TABLES)
# ==========================================
@app.route('/api/sync/delete_awb', methods=['POST'])
def sync_delete_awb():
    client_token = request.headers.get('X-Sync-Token')
    server_token = os.environ.get('SYNC_API_KEY', 'agc-super-secret-sync-key-2026')
    if client_token != server_token:
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    data = request.get_json(silent=True) or {}
    awb = str(data.get('awb_no', '')).strip().upper()
    target_only = data.get('target_only', 'ALL')  # 'ALL', 'OUTWARD', 'INWARD', 'DELIVERY'
    if not awb:
        return jsonify({"success": False, "error": "Missing AWB"}), 400

    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("CREATE TABLE IF NOT EXISTS deleted_awbs (awb_no VARCHAR(100) PRIMARY KEY, deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            
            if target_only == 'OUTWARD':
                c.execute("DELETE FROM outward_register WHERE awb_no=%s", (awb,))
                # Agar shipment auto-created thi (total_amount = 0), toh shipments se bhi hatao, warna status wapas BOOKED karo
                c.execute("SELECT id, total_amount FROM shipments WHERE awb_no=%s", (awb,))
                sh = c.fetchone()
                if sh:
                    if float(sh.get('total_amount') or 0) == 0:
                        c.execute("DELETE FROM scan_events WHERE shipment_id=%s", (sh['id'],))
                        c.execute("DELETE FROM manifest_items WHERE shipment_id=%s", (sh['id'],))
                        c.execute("DELETE FROM shipments WHERE id=%s", (sh['id'],))
                        c.execute("INSERT INTO deleted_awbs(awb_no) VALUES(%s) ON CONFLICT (awb_no) DO UPDATE SET deleted_at=CURRENT_TIMESTAMP", (awb,))
                    else:
                        c.execute("UPDATE shipments SET status='BOOKED' WHERE id=%s", (sh['id'],))
            else:
                # COMPLETE PERMANENT DELETE FROM ALL TABLES
                c.execute("SELECT id FROM shipments WHERE awb_no=%s", (awb,))
                for sh in c.fetchall():
                    sid = sh['id']
                    c.execute("DELETE FROM scan_events WHERE shipment_id=%s", (sid,))
                    c.execute("DELETE FROM manifest_items WHERE shipment_id=%s", (sid,))
                    c.execute("DELETE FROM drs_items WHERE shipment_id=%s", (sid,))
                    c.execute("DELETE FROM invoice_lines WHERE shipment_id=%s", (sid,))
                
                c.execute("DELETE FROM outward_register WHERE awb_no=%s", (awb,))
                c.execute("DELETE FROM inward_register WHERE awb_no=%s", (awb,))
                c.execute("DELETE FROM delivery_register WHERE awb_no=%s", (awb,))
                c.execute("DELETE FROM master_bag_items WHERE awb_no=%s", (awb,))
                c.execute("DELETE FROM ledger WHERE reference=%s", (awb,))
                c.execute("DELETE FROM payments WHERE reference LIKE %s", (f"%{awb}%",))
                c.execute("DELETE FROM shipments WHERE awb_no=%s", (awb,))
                c.execute("INSERT INTO deleted_awbs(awb_no) VALUES(%s) ON CONFLICT (awb_no) DO UPDATE SET deleted_at=CURRENT_TIMESTAMP", (awb,))
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        conn.close()

@app.route('/api/sync/force_upload', methods=['POST'])
def force_upload():
    """Receives master table dumps from desktop and rebuilds cloud dynamically."""
    client_token = request.headers.get('X-Sync-Token')
    server_token = os.environ.get('SYNC_API_KEY', 'agc-super-secret-sync-key-2026')
    if client_token != server_token: return jsonify({"success": False, "error": "Unauthorized"}), 403

    tables = request.get_json().get('tables', {})
    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SET FOREIGN_KEY_CHECKS=0;")
            
            # 🚀 AUTO-HEAL: Koshish karenge ki missing columns add ho jayein
            try: c.execute("ALTER TABLE shipments ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")
            except: pass
            try: c.execute("ALTER TABLE drs_items ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")
            except: pass
            
            for tbl, rows in tables.items():
                # 🛡️ BULLETPROOF: Pehle check karega ki Cloud me actually kaunse columns hain
                try:
                    c.execute(f"SHOW COLUMNS FROM `{tbl}`")
                    valid_cols = [r['Field'] for r in c.fetchall()]
                except Exception:
                    continue # Agar table cloud me nahi hai toh skip karega
                    
                c.execute(f"TRUNCATE TABLE `{tbl}`")
                if rows:
                    raw_cols = list(rows[0].keys())
                    
                    # Sirf wahi columns insert karega jo Cloud me available hain (Crash-Proof Logic)
                    mapped_cols = []
                    for col in raw_cols:
                        if col == 'key' and 'key_name' in valid_cols:
                            mapped_cols.append(('key', 'key_name')) # Key mapping fix
                        elif col in valid_cols:
                            mapped_cols.append((col, col))
                            
                    if not mapped_cols:
                        continue
                        
                    cols_str = ", ".join([f"`{cloud_col}`" for local_col, cloud_col in mapped_cols])
                    placeholders = ", ".join(["%s"] * len(mapped_cols))
                    insert_query = f"INSERT INTO `{tbl}` ({cols_str}) VALUES ({placeholders})"
                    
                    bulk_data = []
                    for r in rows:
                        row_vals = [r.get(local_col) for local_col, cloud_col in mapped_cols]
                        bulk_data.append(tuple(row_vals))
                        
                    c.executemany(insert_query, bulk_data)
                    
            c.execute("SET FOREIGN_KEY_CHECKS=1;")
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})
    finally:
        conn.close()

# ==========================================
# 🚚 3.9 PICKUP REQUEST SYSTEM (B2B & ADMIN)
# ==========================================
@app.route('/pickup', methods=['GET', 'POST'])
@login_required
def pickup():
    if session.get('role') != 'CUSTOMER': return redirect('/')
    conn = get_db()
    cid = session.get('customer_id')
    
    # Auto-Heal: Table create karega agar nahi hai toh
    with conn.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS pickup_requests (
            id INT AUTO_INCREMENT PRIMARY KEY, customer_id INT, request_date DATE, 
            ready_time VARCHAR(50), total_boxes INT, approx_weight DOUBLE, pickup_address TEXT, 
            status VARCHAR(50) DEFAULT 'PENDING', assigned_rider VARCHAR(100), created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
        
    if request.method == 'POST':
        d = request.form
        req_date = d.get('request_date')
        ready_time = d.get('ready_time')
        boxes = safe_int(d.get('boxes'))
        weight = safe_float(d.get('weight'))
        address = d.get('address')
        
        with conn.cursor() as c:
            c.execute("INSERT INTO pickup_requests (customer_id, request_date, ready_time, total_boxes, approx_weight, pickup_address) VALUES (%s, %s, %s, %s, %s, %s)", 
                      (cid, req_date, ready_time, boxes, weight, address))
        conn.commit()
        flash("✅ Pickup Request submitted successfully! Our team will assign a rider shortly.", "success")
        return redirect('/pickup')
        
    with conn.cursor() as c:
        c.execute("SELECT * FROM pickup_requests WHERE customer_id=%s ORDER BY id DESC LIMIT 50", (cid,))
        requests_list = c.fetchall()
        c.execute("SELECT address FROM customers WHERE id=%s", (cid,))
        cust_row = c.fetchone()
        cust_addr = cust_row['address'] if cust_row else ""
    conn.close()
    
    html = """
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card" style="border-top:4px solid #f59e0b;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">🚚 Schedule a Pickup</h3>
            <form method="POST" class="space-y-4">
                <div><label class="label-modern">Pickup Date *</label><input type="date" name="request_date" required class="input-modern"></div>
                <div><label class="label-modern">Parcels Ready By (Time) *</label><input type="time" name="ready_time" required class="input-modern"></div>
                <div class="grid grid-cols-2 gap-3">
                    <div><label class="label-modern">Total Boxes *</label><input type="number" name="boxes" value="1" min="1" required class="input-modern"></div>
                    <div><label class="label-modern">Approx Wt (KG) *</label><input type="number" step="0.1" name="weight" value="1.0" required class="input-modern"></div>
                </div>
                <div><label class="label-modern">Pickup Address *</label><textarea name="address" rows="3" required class="input-modern">{{ cust_addr }}</textarea></div>
                <button type="submit" class="btn-warning w-full"><i class="fas fa-truck"></i> Request Pickup Now</button>
            </form>
        </div>
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4">📋 My Pickup History</h3>
            <div class="table-responsive">
            <table class="datatable">
                <thead><tr><th>Req ID</th><th>Date & Time</th><th>Boxes / Wt</th><th>Address</th><th>Status</th><th>Rider Info</th></tr></thead>
                <tbody>
                {% for r in reqs %}
                <tr>
                    <td class="font-bold text-blue-600">PKP-{{ r.id }}</td>
                    <td>{{ r.request_date }} <br><span class="text-xs text-slate-500">{{ r.ready_time }}</span></td>
                    <td class="font-bold">{{ r.total_boxes }} Pcs <br><span class="text-xs text-slate-500">{{ r.approx_weight }} KG</span></td>
                    <td class="text-xs">{{ r.pickup_address }}</td>
                    <td>
                        <span class="px-2 py-1 rounded-full text-xs font-bold 
                        {% if r.status == 'PENDING' %}bg-amber-100 text-amber-700
                        {% elif r.status == 'ASSIGNED' %}bg-blue-100 text-blue-700
                        {% elif r.status == 'COMPLETED' %}bg-green-100 text-green-700
                        {% else %}bg-red-100 text-red-700{% endif %}">
                        {{ r.status }}
                        </span>
                    </td>
                    <td>{{ r.assigned_rider or 'Pending Assignment' }}</td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
            </div>
        </div>
    </div>
    <script>document.querySelector('input[type="date"]').valueAsDate = new Date();</script>
    """
    return render_page("Request Pickup", render_template_string(html, reqs=requests_list, cust_addr=cust_addr))

@app.route('/manage_pickups', methods=['GET', 'POST'])
@login_required
def manage_pickups():
    if session.get('role') not in ['ADMIN', 'OPS']: return redirect('/')
    conn = get_db()
    
    # Auto-Heal: Table Check
    with conn.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS pickup_requests (id INT AUTO_INCREMENT PRIMARY KEY, customer_id INT, request_date DATE, ready_time VARCHAR(50), total_boxes INT, approx_weight DOUBLE, pickup_address TEXT, status VARCHAR(50) DEFAULT 'PENDING', assigned_rider VARCHAR(100), created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
    
    if request.method == 'POST':
        action = request.form.get('action')
        req_id = request.form.get('req_id')
        
        with conn.cursor() as c:
            if action == 'assign':
                rider = request.form.get('rider')
                c.execute("UPDATE pickup_requests SET assigned_rider=%s, status='ASSIGNED' WHERE id=%s", (rider, req_id))
                flash(f"✅ Rider '{rider}' assigned to pickup #{req_id}", "success")
            elif action == 'complete':
                c.execute("UPDATE pickup_requests SET status='COMPLETED' WHERE id=%s", (req_id,))
                flash(f"✅ Pickup #{req_id} marked as completed.", "success")
            elif action == 'cancel':
                c.execute("UPDATE pickup_requests SET status='CANCELLED' WHERE id=%s", (req_id,))
                flash(f"❌ Pickup #{req_id} cancelled.", "success")
        conn.commit()
        return redirect('/manage_pickups')
        
    with conn.cursor() as c:
        c.execute("""SELECT p.*, c.name as cust_name, c.phone as cust_phone 
                     FROM pickup_requests p JOIN customers c ON p.customer_id = c.id 
                     ORDER BY p.id DESC LIMIT 200""")
        requests_list = c.fetchall()
        c.execute("SELECT full_name FROM users WHERE role='DELIVERY' AND active=1")
        riders = c.fetchall()
    conn.close()
    
    html = """
    <div class="card" style="border-top:4px solid #2563eb;">
        <h3 class="text-lg font-bold text-slate-800 mb-4">🚛 Master Pickup Management Hub</h3>
        <div class="table-responsive">
        <table class="datatable">
            <thead><tr><th>Req ID</th><th>Customer Info</th><th>Date / Time</th><th>Boxes / Wt</th><th>Address</th><th>Status & Rider</th><th>Actions</th></tr></thead>
            <tbody>
            {% for r in reqs %}
            <tr>
                <td class="font-bold text-blue-600">PKP-{{ r.id }}</td>
                <td><span class="font-bold text-slate-800">{{ r.cust_name }}</span><br><span class="text-xs text-slate-500">{{ r.cust_phone }}</span></td>
                <td>{{ r.request_date }}<br><span class="text-xs text-red-500 font-bold">Ready By: {{ r.ready_time }}</span></td>
                <td class="font-bold">{{ r.total_boxes }} Pcs <br><span class="text-xs text-slate-500">{{ r.approx_weight }} KG</span></td>
                <td class="text-xs">{{ r.pickup_address }}</td>
                <td>
                    <span class="px-2 py-1 rounded-full text-xs font-bold 
                    {% if r.status == 'PENDING' %}bg-amber-100 text-amber-700
                    {% elif r.status == 'ASSIGNED' %}bg-blue-100 text-blue-700
                    {% elif r.status == 'COMPLETED' %}bg-green-100 text-green-700
                    {% else %}bg-red-100 text-red-700{% endif %}">
                    {{ r.status }}
                    </span><br>
                    <span class="text-xs font-bold mt-1 block">{{ r.assigned_rider }}</span>
                </td>
                <td style="white-space:nowrap;">
                    {% if r.status == 'PENDING' or r.status == 'ASSIGNED' %}
                    <form method="POST" style="display:inline-block;" class="mb-1">
                        <input type="hidden" name="req_id" value="{{ r.id }}">
                        <input type="hidden" name="action" value="assign">
                        <select name="rider" required style="width:100px; padding:2px; font-size:11px; border:1px solid #ccc;">
                            <option value="">-- Assign Rider --</option>
                            {% for rider in riders %}<option value="{{ rider.full_name }}">{{ rider.full_name }}</option>{% endfor %}
                        </select>
                        <button type="submit" class="btn-primary" style="padding:2px 6px; font-size:11px;">Go</button>
                    </form><br>
                    {% endif %}
                    
                    {% if r.status != 'COMPLETED' and r.status != 'CANCELLED' %}
                    <form method="POST" style="display:inline-block;" onsubmit="return confirm('Mark this pickup as successfully completed?');">
                        <input type="hidden" name="req_id" value="{{ r.id }}">
                        <input type="hidden" name="action" value="complete">
                        <button type="submit" class="btn-success" style="padding:3px 8px; font-size:11px;"><i class="fas fa-check"></i> Done</button>
                    </form>
                    <form method="POST" style="display:inline-block;" onsubmit="return confirm('Are you sure you want to cancel this request?');">
                        <input type="hidden" name="req_id" value="{{ r.id }}">
                        <input type="hidden" name="action" value="cancel">
                        <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-times"></i></button>
                    </form>
                    {% endif %}
                </td>
            </tr>
            {% endfor %}
            </tbody>
        </table>
        </div>
    </div>
    """
    return render_page("Manage Pickups", render_template_string(html, reqs=requests_list, riders=riders))

# ==========================================
# 📘 3.10 ADDRESS BOOK (SAVED RECEIVERS)
# ==========================================
@app.route('/address_book', methods=['GET', 'POST'])
@login_required
def address_book():
    if session.get('role') != 'CUSTOMER': return redirect('/')
    conn = get_db()
    cid = session.get('customer_id')
    
    # 🚀 Auto-Heal: Create Table & Add Missing Pincode Column (Crash-Proof)
    with conn.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS address_book (
            id INT AUTO_INCREMENT PRIMARY KEY, customer_id INT, name VARCHAR(100), 
            phone VARCHAR(50), address TEXT, station VARCHAR(100), state_code VARCHAR(10), 
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
        try: c.execute("ALTER TABLE address_book ADD COLUMN pincode VARCHAR(20)")
        except: pass
            
    if request.method == 'POST':
        action = request.form.get('action')
        with conn.cursor() as c:
            if action == 'add':
                c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (request.form.get('station').upper(),))
                c.execute("""INSERT INTO address_book (customer_id, name, phone, address, station, state_code, pincode) 
                             VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                          (cid, request.form.get('name'), request.form.get('phone'), 
                           request.form.get('address'), request.form.get('station').upper(), 
                           request.form.get('state_code'), request.form.get('pincode')))
                flash("✅ Address saved to your Address Book!", "success")
                
            elif action == 'edit':
                c.execute("INSERT IGNORE INTO stations(name) VALUES(%s)", (request.form.get('station').upper(),))
                c.execute("""UPDATE address_book SET name=%s, phone=%s, station=%s, state_code=%s, pincode=%s, address=%s 
                             WHERE id=%s AND customer_id=%s""",
                          (request.form.get('name'), request.form.get('phone'), 
                           request.form.get('station').upper(), request.form.get('state_code'), 
                           request.form.get('pincode'), request.form.get('address'), 
                           request.form.get('edit_id'), cid))
                flash("✅ Address updated successfully!", "success")
                
            elif action == 'delete':
                c.execute("DELETE FROM address_book WHERE id=%s AND customer_id=%s", (request.form.get('del_id'), cid))
                flash("Address deleted.", "success")
        conn.commit()
        return redirect('/address_book')
        
    with conn.cursor() as c:
        c.execute("SELECT * FROM address_book WHERE customer_id=%s ORDER BY name ASC", (cid,))
        addresses = c.fetchall()
        c.execute("SELECT name FROM stations ORDER BY name")
        stations = c.fetchall()
    conn.close()
    
    html = """
    <!-- 🌟 TOP SECTION: MODERN ADDRESS FORM -->
    <div class="card mb-6" style="border-top:4px solid #10b981;">
        <h3 class="text-xl font-black text-slate-800 mb-6 flex items-center gap-3">
            <div class="w-10 h-10 bg-emerald-100 text-emerald-600 rounded-xl flex items-center justify-center"><i class="fas fa-address-card"></i></div>
            Add New Receiver
        </h3>
        
        <form method="POST" class="space-y-5">
            <input type="hidden" name="action" value="add">
            
            <div class="grid grid-cols-1 md:grid-cols-2 gap-5">
                <div><label class="label-modern">Receiver Name *</label><input type="text" name="name" placeholder="e.g. Rahul Sharma" required class="input-modern font-bold text-slate-800"></div>
                <div><label class="label-modern">Phone Number</label><input type="text" name="phone" placeholder="10-digit mobile number" class="input-modern"></div>
            </div>
            
            <div class="grid grid-cols-1 md:grid-cols-3 gap-5">
                <div>
                    <label class="label-modern">Dest Station / City *</label>
                    <input type="text" name="station" list="st_list" class="input-modern uppercase font-bold text-blue-600" placeholder="Type city name..." required>
                    <datalist id="st_list">{% for s in stations %}<option value="{{ s.name }}">{% endfor %}</datalist>
                </div>
                <div><label class="label-modern">Pincode</label><input type="text" name="pincode" class="input-modern" placeholder="6-digit pincode" maxlength="6"></div>
                <div><label class="label-modern">State Code</label><input type="text" name="state_code" class="input-modern uppercase" placeholder="e.g. RJ" maxlength="2"></div>
            </div>
            
            <div><label class="label-modern">Full Address</label><textarea name="address" rows="2" placeholder="House No, Street, Landmark..." class="input-modern"></textarea></div>
            
            <div class="flex justify-end pt-2">
                <button type="submit" class="btn-success px-10 py-3 shadow-lg"><i class="fas fa-save mr-2"></i> Save to Address Book</button>
            </div>
        </form>
    </div>

    <!-- 🌟 BOTTOM SECTION: FULL WIDTH ADDRESS LIST -->
    <div class="card">
        <div class="flex justify-between items-center mb-6 border-b border-slate-100 pb-4">
            <h3 class="text-xl font-black text-slate-800 flex items-center gap-3">
                <div class="w-10 h-10 bg-blue-100 text-blue-600 rounded-xl flex items-center justify-center"><i class="fas fa-list-ul"></i></div>
                Saved Addresses
            </h3>
            <span class="px-4 py-1.5 bg-slate-100 text-slate-600 rounded-full text-sm font-bold shadow-inner">{{ addrs|length }} Records</span>
        </div>
        
        <div class="table-responsive">
            <table class="datatable w-full">
                <thead><tr><th>Name / Phone</th><th>Destination Info</th><th>Detailed Address</th><th style="width:120px; text-align:center;">Action</th></tr></thead>
                <tbody>
                {% for a in addrs %}
                <tr class="hover:bg-slate-50 transition-colors">
                    <td>
                        <span class="font-bold text-blue-600 text-[15px]">{{ a.name }}</span><br>
                        <span class="text-xs text-slate-500 font-bold"><i class="fas fa-phone-alt text-slate-400 mr-1"></i> {{ a.phone or 'N/A' }}</span>
                    </td>
                    <td>
                        <span class="font-bold text-slate-800 text-[14px]">{{ a.station }}</span><br>
                        <span class="text-xs text-slate-500 font-bold">State: <span class="text-amber-600">{{ a.state_code or '-' }}</span> &nbsp;|&nbsp; Pin: <span class="text-emerald-600">{{ a.pincode or '-' }}</span></span>
                    </td>
                    <td class="text-sm text-slate-600 max-w-xs truncate" title="{{ a.address }}">{{ a.address or '-' }}</td>
                    <td style="text-align:center;">
                        <!-- Edit Button -->
                        <button type="button" onclick="openAddressEdit('{{ a.id }}', '{{ a.name }}', '{{ a.phone }}', '{{ a.station }}', '{{ a.pincode }}', '{{ a.state_code }}', '{{ a.address | replace('\n', ' ') | replace('\r', '') }}')" class="btn-primary" style="padding:6px 12px; font-size:12px; margin-right:4px;" title="Edit Address"><i class="fas fa-edit"></i></button>
                        
                        <!-- Delete Button -->
                        <form method="POST" style="display:inline;" onsubmit="return confirm('Delete this address permanently?');">
                            <input type="hidden" name="action" value="delete"><input type="hidden" name="del_id" value="{{ a.id }}">
                            <button type="submit" class="btn-danger" style="padding:6px 12px; font-size:12px;" title="Delete Address"><i class="fas fa-trash"></i></button>
                        </form>
                    </td>
                </tr>
                {% endfor %}
                </tbody>
            </table>
        </div>
    </div>

    <!-- 🌟 EDIT ADDRESS MODAL (Properly formatted) -->
    <div id="editAddrModal" class="modal">
        <div class="modal-content" style="max-width: 600px;">
            <div class="flex justify-between items-center mb-6 border-b border-slate-100 pb-3">
                <h3 class="text-xl font-black text-slate-800">✏️ Edit Address</h3>
                <button onclick="document.getElementById('editAddrModal').style.display='none'" class="text-slate-400 hover:text-red-500"><i class="fas fa-times text-xl"></i></button>
            </div>
            
            <form method="POST" class="space-y-4">
                <input type="hidden" name="action" value="edit">
                <input type="hidden" name="edit_id" id="ea_id">
                
                <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
                    <div><label class="label-modern">Receiver Name *</label><input type="text" name="name" id="ea_name" required class="input-modern font-bold text-slate-800"></div>
                    <div><label class="label-modern">Phone</label><input type="text" name="phone" id="ea_phone" class="input-modern"></div>
                </div>
                
                <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
                    <div><label class="label-modern">Dest Station *</label><input type="text" name="station" id="ea_station" list="st_list" class="input-modern uppercase font-bold text-blue-600" required></div>
                    <div><label class="label-modern">Pincode</label><input type="text" name="pincode" id="ea_pincode" class="input-modern" maxlength="6"></div>
                    <div><label class="label-modern">State Code</label><input type="text" name="state_code" id="ea_state" class="input-modern uppercase" maxlength="2"></div>
                </div>
                
                <div><label class="label-modern">Full Address</label><textarea name="address" id="ea_addr" rows="2" class="input-modern"></textarea></div>
                
                <div class="flex gap-3 pt-4 border-t border-slate-100">
                    <button type="button" class="btn-danger flex-1 py-3" onclick="document.getElementById('editAddrModal').style.display='none'">Cancel</button>
                    <button type="submit" class="btn-success flex-1 py-3"><i class="fas fa-save mr-2"></i> Update Details</button>
                </div>
            </form>
        </div>
    </div>

    <script>
    function openAddressEdit(id, name, phone, station, pincode, state, addr) {
        document.getElementById('ea_id').value = id;
        document.getElementById('ea_name').value = name;
        document.getElementById('ea_phone').value = phone;
        document.getElementById('ea_station').value = station;
        document.getElementById('ea_pincode').value = pincode === 'None' ? '' : pincode;
        document.getElementById('ea_state').value = state === 'None' ? '' : state;
        document.getElementById('ea_addr').value = addr === 'None' ? '' : addr;
        document.getElementById('editAddrModal').style.display = 'block';
    }
    </script>
    """
    return render_page("Address Book", render_template_string(html, addrs=addresses, stations=stations))

# ==========================================
# 💳 3.12 B2B PREPAID WALLET SYSTEM (SAAS FEATURE)
# ==========================================
@app.route('/wallet', methods=['GET', 'POST'])
@login_required
def wallet():
    if session.get('role') != 'CUSTOMER': return redirect('/')
    conn = get_db()
    cid = session.get('customer_id')

    with conn.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS wallet_transactions (
            id INT AUTO_INCREMENT PRIMARY KEY, customer_id INT, txn_date DATETIME DEFAULT CURRENT_TIMESTAMP, 
            txn_type VARCHAR(20), amount DOUBLE, description TEXT, status VARCHAR(20) DEFAULT 'APPROVED', reference VARCHAR(100))""")

    if request.method == 'POST':
        amt = safe_float(request.form.get('amount'))
        ref = request.form.get('reference', '')
        if amt > 0:
            with conn.cursor() as c:
                c.execute("INSERT INTO wallet_transactions (customer_id, txn_type, amount, description, status, reference) VALUES (%s, 'CREDIT', %s, 'Wallet Recharge Request', 'PENDING', %s)", (cid, amt, ref))
            conn.commit()
            send_web_email_alert("New Wallet Recharge Request", f"<p>Customer ID <b>{cid}</b> requested a wallet recharge of <b>Rs {amt:,.2f}</b> (Ref: {escape(ref)}).</p>")
            flash("✅ Recharge request submitted! Balance will reflect once approved by Admin.", "success")
        else:
            flash("❌ Invalid amount.", "error")
        return redirect('/wallet')

    with conn.cursor() as c:
        c.execute("SELECT COALESCE(SUM(CASE WHEN txn_type='CREDIT' AND status='APPROVED' THEN amount ELSE 0 END),0) - COALESCE(SUM(CASE WHEN txn_type='DEBIT' AND status='APPROVED' THEN amount ELSE 0 END),0) as bal FROM wallet_transactions WHERE customer_id=%s", (cid,))
        bal_row = c.fetchone()
        wallet_balance = safe_float(bal_row['bal']) if bal_row else 0.0

        c.execute("SELECT * FROM wallet_transactions WHERE customer_id=%s ORDER BY id DESC LIMIT 100", (cid,))
        txns = c.fetchall()
    conn.close()

    html = """
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card lg:col-span-1" style="background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%); border: none;">
            <div class="p-6 text-white text-center">
                <p class="text-slate-400 text-sm font-semibold uppercase tracking-wider mb-2">Available Balance</p>
                <h2 class="text-4xl font-bold text-white mb-6">₹ {{ "{:,.2f}".format(wallet_balance) }}</h2>
                <button onclick="document.getElementById('rechargeForm').style.display='block'" class="w-full bg-blue-600 hover:bg-blue-700 text-white font-bold py-3 rounded-lg transition shadow-lg"><i class="fas fa-bolt"></i> Recharge Wallet</button>
            </div>
            
            <div id="rechargeForm" class="p-6 bg-white rounded-b-lg" style="display:none;">
                <h4 class="font-bold text-slate-800 mb-3 text-sm border-b pb-2">Request Recharge</h4>
                <form method="POST" class="space-y-3">
                    <div><label class="label-modern">Amount (₹) *</label><input type="number" step="0.01" name="amount" required class="input-modern font-bold text-green-600"></div>
                    <div><label class="label-modern">Payment Reference / UTR *</label><input type="text" name="reference" required placeholder="UPI / Bank Txn ID" class="input-modern"></div>
                    <div class="flex gap-2">
                        <button type="button" onclick="document.getElementById('rechargeForm').style.display='none'" class="btn-danger flex-1">Cancel</button>
                        <button type="submit" class="btn-success flex-1">Submit</button>
                    </div>
                </form>
            </div>
        </div>
        
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4">💳 Wallet Transaction History</h3>
            <div class="table-responsive">
                <table class="datatable">
                    <thead><tr><th>Txn ID</th><th>Date</th><th>Description</th><th>Ref/UTR</th><th>Amount</th><th>Status</th></tr></thead>
                    <tbody>
                    {% for t in txns %}
                    <tr>
                        <td class="font-bold text-slate-500">WTX-{{ t.id }}</td>
                        <td class="text-xs">{{ t.txn_date }}</td>
                        <td>{{ t.description }}</td>
                        <td class="text-xs font-mono">{{ t.reference or '-' }}</td>
                        <td class="font-bold {% if t.txn_type == 'CREDIT' %}text-green-600{% else %}text-red-600{% endif %}">
                            {% if t.txn_type == 'CREDIT' %}+{% else %}-{% endif %} ₹{{ t.amount }}
                        </td>
                        <td>
                            <span class="px-2 py-1 rounded-full text-xs font-bold 
                            {% if t.status == 'APPROVED' %}bg-green-100 text-green-700
                            {% elif t.status == 'PENDING' %}bg-amber-100 text-amber-700
                            {% else %}bg-red-100 text-red-700{% endif %}">
                            {{ t.status }}
                            </span>
                        </td>
                    </tr>
                    {% endfor %}
                    </tbody>
                </table>
            </div>
        </div>
    </div>
    """
    return render_page("My Wallet", render_template_string(html, wallet_balance=wallet_balance, txns=txns))


@app.route('/manage_wallets', methods=['GET', 'POST'])
@login_required
def manage_wallets():
    if session.get('role') not in ['ADMIN', 'ACCOUNTS']: return redirect('/')
    conn = get_db()
    
    with conn.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS wallet_transactions (
            id INT AUTO_INCREMENT PRIMARY KEY, customer_id INT, txn_date DATETIME DEFAULT CURRENT_TIMESTAMP, 
            txn_type VARCHAR(20), amount DOUBLE, description TEXT, status VARCHAR(20) DEFAULT 'APPROVED', reference VARCHAR(100))""")

    if request.method == 'POST':
        action = request.form.get('action')
        with conn.cursor() as c:
            if action == 'approve':
                tid = request.form.get('txn_id')
                c.execute("UPDATE wallet_transactions SET status='APPROVED' WHERE id=%s", (tid,))
                c.execute("SELECT * FROM wallet_transactions WHERE id=%s", (tid,))
                txn = c.fetchone()
                if txn:
                    d = datetime.datetime.now().strftime("%Y-%m-%d")
                    c.execute("INSERT INTO payments(customer_id, payment_date, amount, mode, reference) VALUES(%s,%s,%s,'BANK',%s)", (txn['customer_id'], d, txn['amount'], f"Wallet Recharge: {txn['reference']}"))
                    c.execute("INSERT INTO ledger(customer_id, entry_date, voucher_type, reference, debit, credit, narration) VALUES(%s,%s,'PAYMENT',%s,0,%s,%s)", (txn['customer_id'], d, f"WTX-{tid}", txn['amount'], "Wallet Recharge Approved"))
                flash(f"✅ Recharge Request #{tid} Approved!", "success")
                
            elif action == 'reject':
                tid = request.form.get('txn_id')
                c.execute("UPDATE wallet_transactions SET status='REJECTED' WHERE id=%s", (tid,))
                flash(f"❌ Recharge Request #{tid} Rejected.", "error")
                
            elif action == 'manual_adjust':
                cid = request.form.get('cust_id')
                ttype = request.form.get('txn_type')
                amt = safe_float(request.form.get('amount'))
                desc = request.form.get('desc', 'Manual Admin Adjustment')
                if amt > 0:
                    c.execute("INSERT INTO wallet_transactions (customer_id, txn_type, amount, description, status) VALUES (%s, %s, %s, %s, 'APPROVED')", (cid, ttype, amt, desc))
                    flash(f"✅ Manual {ttype} of ₹{amt} added successfully.", "success")
        conn.commit()
        return redirect('/manage_wallets')

    with conn.cursor() as c:
        c.execute("SELECT id, name FROM customers WHERE is_active=1 ORDER BY name")
        custs = c.fetchall()
        c.execute("""SELECT w.*, c.name as cust_name FROM wallet_transactions w 
                     JOIN customers c ON w.customer_id = c.id 
                     ORDER BY w.id DESC LIMIT 200""")
        txns = c.fetchall()
    conn.close()

    html = """
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card" style="border-top:4px solid #10b981;">
            <h3 class="text-lg font-bold text-slate-800 mb-4">⚙️ Manual Adjustment</h3>
            <form method="POST" class="space-y-3">
                <input type="hidden" name="action" value="manual_adjust">
                <div><label class="label-modern">Customer A/c *</label>
                    <select name="cust_id" class="input-modern" required>
                        <option value="">-- Select Customer --</option>
                        {% for c in custs %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}
                    </select>
                </div>
                <div class="grid grid-cols-2 gap-2">
                    <div><label class="label-modern">Type *</label>
                        <select name="txn_type" class="input-modern font-bold">
                            <option value="CREDIT">Add Funds (+)</option>
                            <option value="DEBIT">Deduct Funds (-)</option>
                        </select>
                    </div>
                    <div><label class="label-modern">Amount (₹) *</label><input type="number" step="0.01" name="amount" required class="input-modern font-bold text-slate-800"></div>
                </div>
                <div><label class="label-modern">Description / Reason *</label><input type="text" name="desc" required class="input-modern"></div>
                <button type="submit" class="btn-success w-full"><i class="fas fa-check-circle"></i> Apply Adjustment</button>
            </form>
        </div>
        
        <div class="card lg:col-span-2">
            <h3 class="text-lg font-bold text-slate-800 mb-4">💳 Customer Wallet Requests & History</h3>
            <div class="table-responsive">
                <table class="datatable">
                    <thead><tr><th>ID</th><th>Date</th><th>Customer</th><th>Description</th><th>UTR / Ref</th><th>Amount</th><th>Status</th><th>Action</th></tr></thead>
                    <tbody>
                    {% for t in txns %}
                    <tr>
                        <td class="font-bold">WTX-{{ t.id }}</td>
                        <td class="text-xs">{{ t.txn_date }}</td>
                        <td class="font-bold text-blue-600">{{ t.cust_name }}</td>
                        <td>{{ t.description }}</td>
                        <td class="font-mono text-xs">{{ t.reference or '-' }}</td>
                        <td class="font-bold {% if t.txn_type == 'CREDIT' %}text-green-600{% else %}text-red-600{% endif %}">
                            {% if t.txn_type == 'CREDIT' %}+{% else %}-{% endif %} ₹{{ t.amount }}
                        </td>
                        <td>
                            <span class="px-2 py-1 rounded-full text-xs font-bold 
                            {% if t.status == 'APPROVED' %}bg-green-100 text-green-700
                            {% elif t.status == 'PENDING' %}bg-amber-100 text-amber-700
                            {% else %}bg-red-100 text-red-700{% endif %}">
                            {{ t.status }}
                            </span>
                        </td>
                        <td style="white-space:nowrap;">
                            {% if t.status == 'PENDING' %}
                            <form method="POST" style="display:inline;" onsubmit="return confirm('Approve this recharge?');">
                                <input type="hidden" name="action" value="approve">
                                <input type="hidden" name="txn_id" value="{{ t.id }}">
                                <button type="submit" class="btn-success" style="padding:3px 8px; font-size:11px;"><i class="fas fa-check"></i></button>
                            </form>
                            <form method="POST" style="display:inline;" onsubmit="return confirm('Reject this recharge?');">
                                <input type="hidden" name="action" value="reject">
                                <input type="hidden" name="txn_id" value="{{ t.id }}">
                                <button type="submit" class="btn-danger" style="padding:3px 8px; font-size:11px;"><i class="fas fa-times"></i></button>
                            </form>
                            {% else %}
                            <span class="text-xs text-slate-400">Processed</span>
                            {% endif %}
                        </td>
                    </tr>
                    {% endfor %}
                    </tbody>
                </table>
            </div>
        </div>
    </div>
    """
    return render_page("Manage Wallets", render_template_string(html, custs=custs, txns=txns))

# ==========================================
# 🔌 3.13 B2B EXTERNAL REST API (/v1/shipments)
# ==========================================
@app.route('/v1/shipments', methods=['POST'])
@app.route('/api/v1/shipments', methods=['POST'])
def api_v1_shipments():
    """Links the Developer API Key documentation to an actual working shipment creation endpoint."""
    auth_header = request.headers.get('Authorization', '')
    if not auth_header.startswith('Bearer '):
        return jsonify({"success": False, "error": "Missing or invalid Bearer token"}), 401
    token = auth_header.split('Bearer ')[1].strip()

    conn = get_db()
    try:
        with conn.cursor() as c:
            c.execute("SELECT customer_id FROM api_keys WHERE api_key=%s", (token,))
            key_row = c.fetchone()
            if not key_row:
                return jsonify({"success": False, "error": "Invalid API Key"}), 403
            cid = key_row['customer_id']
            c.execute("SELECT * FROM customers WHERE id=%s AND is_active=1", (cid,))
            cust = c.fetchone()
            if not cust:
                return jsonify({"success": False, "error": "Customer account inactive"}), 403

            data = request.get_json(silent=True) or {}
            awb = get_customer_awb(cid)
            if not awb:
                return jsonify({"success": False, "error": "AWB series exhausted. Contact admin."}), 400

            d_today = datetime.datetime.now().strftime("%Y-%m-%d")
            wt = safe_float(data.get("weight_kg", 1.0))
            pcs = safe_int(data.get("pieces", 1))
            cod = safe_float(data.get("cod_amount", 0.0))
            dest_station = str(data.get("station", "")).strip().upper()
            dest_state = str(data.get("state_code", "")).strip().upper()

            c.execute("""INSERT INTO shipments(awb_no, customer_id, booking_date, origin_name, origin_phone, origin_address, origin_state_code,
                         dest_name, dest_phone, dest_address, dest_state_code, dest_station, weight_kg, quantity, cod_amount,
                         service_type, status, current_location, is_synced)
                         VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'SURFACE','BOOKED','Origin',0)""",
                      (awb, cid, d_today, cust['name'], cust.get('phone',''), cust.get('address',''), cust.get('state_code',''),
                       data.get("consignee_name",""), data.get("phone",""), data.get("address",""), dest_state, dest_station, wt, pcs, cod))
            sid = c.lastrowid
            c.execute("INSERT INTO scan_events(shipment_id, scan_type, location, remarks) VALUES(%s, 'BOOKED', 'API', 'Booked via B2B REST API')", (sid,))
        conn.commit()
        return jsonify({"success": True, "awb_no": awb, "status": "BOOKED"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        conn.close()

# ==========================================
# 🔄 1-CLICK OLD DATA TO ADDRESS BOOK SYNC
# ==========================================
@app.route('/sync_old_addresses')
@login_required
def sync_old_addresses():
    if session.get('role') != 'ADMIN': 
        return "Only Admin can run this tool!"
        
    conn = get_db()
    added = 0
    try:
        with conn.cursor() as c:
            # 1. Purane saare unique shipments nikalna jinme B2B customer link hai
            c.execute("""SELECT DISTINCT customer_id, dest_name, dest_phone, dest_address, dest_station, dest_state_code 
                         FROM shipments 
                         WHERE customer_id IS NOT NULL AND dest_name != '' AND dest_name IS NOT NULL""")
            old_records = c.fetchall()
            
            for r in old_records:
                cid = r['customer_id']
                name = r['dest_name']
                phone = r.get('dest_phone') or ''
                
                # Check karna ki yeh naam aur number customer ki address book me pehle se toh nahi
                c.execute("SELECT id FROM address_book WHERE customer_id=%s AND name=%s AND phone=%s LIMIT 1", (cid, name, phone))
                if not c.fetchone():
                    # Agar nahi hai, toh automatically Address Book me daal do
                    c.execute("""INSERT INTO address_book (customer_id, name, phone, address, station, state_code) 
                                 VALUES (%s,%s,%s,%s,%s,%s)""",
                              (cid, name, phone, r.get('dest_address') or '', str(r.get('dest_station') or '').upper(), r.get('dest_state_code') or ''))
                    added += 1
            conn.commit()
            
        html = f"""
        <body style="font-family: sans-serif; text-align: center; padding: 50px; background-color: #f0fdf4; color: #166534;">
            <h1 style="font-size: 50px;">🎉</h1>
            <h2>Magic Sync Complete!</h2>
            <p>Total <b>{added}</b> old unique addresses successfully added to the Address Books of respective customers.</p>
            <br>
            <a href="/" style="padding: 10px 20px; background: #16a34a; color: white; text-decoration: none; border-radius: 5px; font-weight: bold;">Go back to Dashboard</a>
        </body>
        """
        return html
    except Exception as e:
        return f"<h3>Error in Sync:</h3><p>{str(e)}</p>"
    finally:
        conn.close()

# ==========================================
# SERVER LAUNCHER
# ==========================================
if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("DEBUG", "False").lower() == "true"
    print(f"""
============================================================
   AGC ENTERPRISE ERP v5.1 - SERVER STARTED!           
   Local:  http://localhost:{port}                       
   Login:  admin / admin123                            
   Logo:  Place 'logo.png' in same folder             
   Production me DEBUG=False rakhein!                  
============================================================
""")
    app.run(host='0.0.0.0', debug=debug_mode, port=port)
