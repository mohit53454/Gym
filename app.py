
from datetime import datetime, timedelta
from functools import wraps
import re
from urllib.parse import quote
import os
import json
import sqlite3
import tempfile

from flask import Flask, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

try:
    import psycopg2
    from psycopg2 import pool as psycopg2_pool
except ImportError:  # pragma: no cover - optional until cloud DB is enabled
    psycopg2 = None
    psycopg2_pool = None


def load_env_file(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


load_env_file()

DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
if psycopg2 is not None:
    DB_INTEGRITY_ERRORS = DB_INTEGRITY_ERRORS + (psycopg2.IntegrityError,)

app = Flask(__name__)
# A random per-process key is safe. A fixed fallback key lets anyone forge a login cookie.
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

PLAN_DURATIONS = {
    "Basic (1 month)": 30,
    "Premium (3 months)": 90,
    "Elite (6 months)": 180,
    "Annual": 365,
}


APP_DIR = os.path.dirname(os.path.abspath(__file__))
PRIMARY_DB = os.environ.get("GYM_DB_PATH") or os.path.join("/tmp", "power_gym.db")
SQLITE_MEMORY_MODE = False
SQLITE_MEMORY_CONN = None

# Simple in-memory login rate limiter
LOGIN_ATTEMPTS = {}
LOGIN_LOCKOUT_SECONDS = 300
LOGIN_MAX_ATTEMPTS = 5

def _login_key():
    return request.remote_addr or "unknown"

def is_login_locked():
    info = LOGIN_ATTEMPTS.get(_login_key())
    if not info:
        return False
    if info.get("count", 0) >= LOGIN_MAX_ATTEMPTS:
        if datetime.now().timestamp() - info.get("first", 0) < LOGIN_LOCKOUT_SECONDS:
            return True
        # reset after lockout window
        LOGIN_ATTEMPTS.pop(_login_key(), None)
    return False

def record_login_failure():
    key = _login_key()
    info = LOGIN_ATTEMPTS.get(key)
    now = datetime.now().timestamp()
    if not info or (now - info.get("first", 0)) > LOGIN_LOCKOUT_SECONDS:
        LOGIN_ATTEMPTS[key] = {"count": 1, "first": now}
    else:
        info["count"] = info.get("count", 0) + 1

def clear_login_failures():
    LOGIN_ATTEMPTS.pop(_login_key(), None)

def prune_login_attempts():
    """Keep the in-memory limit map from growing forever."""
    now = datetime.now().timestamp()
    for key in [k for k, v in LOGIN_ATTEMPTS.items() if now - v.get("first", 0) > LOGIN_LOCKOUT_SECONDS]:
        LOGIN_ATTEMPTS.pop(key, None)
FALLBACK_DB = os.path.join(APP_DIR, "power_gym_fallback.db")
DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DB_URL")
USE_POSTGRES = bool(DATABASE_URL)
POSTGRES_POOL = None


class HybridRow:
    def __init__(self, columns, values):
        self._columns = list(columns)
        self._values = tuple(values)
        self._mapping = dict(zip(self._columns, self._values))

    def __getitem__(self, item):
        if isinstance(item, int):
            return self._values[item]
        return self._mapping[item]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return self._mapping.keys()

    def get(self, key, default=None):
        return self._mapping.get(key, default)

    def items(self):
        return self._mapping.items()

    def values(self):
        return self._mapping.values()

    def __getattr__(self, item):
        try:
            return self._mapping[item]
        except KeyError as exc:
            raise AttributeError(item) from exc


class PostgresCursorWrapper:
    def __init__(self, cursor):
        self._cursor = cursor
        self._pending_rows = []
        self.lastrowid = None
        self._is_postgres = True

    def _wrap_row(self, row):
        if row is None:
            return None
        columns = [desc[0] for desc in self._cursor.description] if self._cursor.description else []
        return HybridRow(columns, row)

    def _wrap_rows(self, rows):
        return [self._wrap_row(row) for row in rows]

    def _translate_sql(self, sql):
        sql = re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "BIGSERIAL PRIMARY KEY", sql, flags=re.IGNORECASE)
        sql = re.sub(r"INTEGER\s+PRIMARY\s+KEY", "SERIAL PRIMARY KEY", sql, count=1, flags=re.IGNORECASE)
        if sql.strip().upper().startswith("INSERT OR IGNORE INTO ADMIN_USERS"):
            sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO", 1)
            if "ON CONFLICT" not in sql.upper():
                sql += " ON CONFLICT (username) DO NOTHING"
        sql = sql.replace("?", "%s")
        return sql

    def execute(self, sql, params=None):
        self._pending_rows = []
        if sql.strip().upper().startswith("PRAGMA TABLE_INFO("):
            table_name = sql[sql.find("(") + 1:sql.rfind(")")].strip().strip('"').strip("'")
            self._cursor.execute(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = %s ORDER BY ordinal_position",
                (table_name.lower(),),
            )
            return self
        translated_sql = self._translate_sql(sql)
        translated_params = params or ()
        if translated_sql.lstrip().upper().startswith("INSERT") and "RETURNING" not in translated_sql.upper():
            translated_sql = f"{translated_sql.rstrip(';')} RETURNING id"
            self._cursor.execute(translated_sql, translated_params)
            rows = self._cursor.fetchall()
            self._pending_rows = self._wrap_rows(rows)
            self.lastrowid = self._pending_rows[0][0] if self._pending_rows else None
            return self
        self._cursor.execute(translated_sql, translated_params)
        self.lastrowid = None
        return self

    def fetchone(self):
        if self._pending_rows:
            return self._pending_rows.pop(0)
        row = self._cursor.fetchone()
        return self._wrap_row(row)

    def fetchall(self):
        if self._pending_rows:
            rows = self._pending_rows
            self._pending_rows = []
            return rows
        return self._wrap_rows(self._cursor.fetchall())

    def __getattr__(self, item):
        return getattr(self._cursor, item)


class PostgresConnectionWrapper:
    def __init__(self, connection):
        self._connection = connection
        self._is_postgres = True

    def cursor(self):
        return PostgresCursorWrapper(self._connection.cursor())

    def commit(self):
        return self._connection.commit()

    def close(self):
        return self._connection.close()

    def __getattr__(self, item):
        return getattr(self._connection, item)


class PooledPostgresConnectionWrapper(PostgresConnectionWrapper):
    def __init__(self, connection, pool_obj):
        super().__init__(connection)
        self._pool = pool_obj
        self._released = False

    def close(self):
        if not self._released:
            self._pool.putconn(self._connection)
            self._released = True


def init_postgres_pool():
    global POSTGRES_POOL
    if not USE_POSTGRES or psycopg2_pool is None or POSTGRES_POOL is not None:
        return
    POSTGRES_POOL = psycopg2_pool.ThreadedConnectionPool(
        1,
        5,
        DATABASE_URL,
    )


def disable_cloud_database():
    global DATABASE_URL, USE_POSTGRES
    DATABASE_URL = None
    USE_POSTGRES = False
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("SUPABASE_DB_URL", None)


def database_path():
    return os.environ.get("GYM_DB_PATH") or PRIMARY_DB


def connect_db(path=None):
    if USE_POSTGRES:
        if psycopg2 is None:
            raise RuntimeError("DATABASE_URL is set, but psycopg2-binary is not installed.")
        init_postgres_pool()
        if POSTGRES_POOL is not None:
            connection = POSTGRES_POOL.getconn()
            return PooledPostgresConnectionWrapper(connection, POSTGRES_POOL)
        connection = psycopg2.connect(DATABASE_URL)
        connection.autocommit = False
        return PostgresConnectionWrapper(connection)
    global SQLITE_MEMORY_CONN
    if SQLITE_MEMORY_MODE:
        if SQLITE_MEMORY_CONN is None:
            SQLITE_MEMORY_CONN = sqlite3.connect(":memory:", check_same_thread=False)
            SQLITE_MEMORY_CONN.row_factory = sqlite3.Row
        return SQLITE_MEMORY_CONN
    target = path or database_path()
    conn = sqlite3.connect(target, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.OperationalError:
        pass
    return conn


def generate_member_code(member_id):
    return f"PGM{member_id:04d}"


def column_exists(cursor, table_name, column_name):
    if getattr(cursor, "_is_postgres", False):
        cursor.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
            (table_name.lower(), column_name),
        )
        return cursor.fetchone() is not None
    cursor.execute(f"PRAGMA table_info({table_name})")
    columns = [row[1] for row in cursor.fetchall()]
    return column_name in columns


def create_indexes(cursor):
    """Indexes keep list and search pages fast as data grows."""
    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_members_phone ON members(phone)",
        "CREATE INDEX IF NOT EXISTS idx_members_code ON members(member_code)",
        "CREATE INDEX IF NOT EXISTS idx_members_expiry ON members(expiry_date)",
        "CREATE INDEX IF NOT EXISTS idx_members_slot ON members(slot_id)",
        "CREATE INDEX IF NOT EXISTS idx_members_trainer ON members(trainer_id)",
        "CREATE INDEX IF NOT EXISTS idx_members_created ON members(created_date)",
        "CREATE INDEX IF NOT EXISTS idx_payments_member ON payments(member_id)",
        "CREATE INDEX IF NOT EXISTS idx_payments_date ON payments(payment_date)",
        "CREATE INDEX IF NOT EXISTS idx_attendance_member ON attendance(member_id)",
        "CREATE INDEX IF NOT EXISTS idx_attendance_date ON attendance(attendance_date)",
        "CREATE INDEX IF NOT EXISTS idx_inquiries_status ON inquiries(status)",
        "CREATE INDEX IF NOT EXISTS idx_inquiries_followup ON inquiries(follow_up_date)",
        "CREATE INDEX IF NOT EXISTS idx_customer_users_member ON customer_users(member_id)",
        "CREATE INDEX IF NOT EXISTS idx_bookings_class ON class_bookings(class_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_bookings_member ON class_bookings(member_id)",
        "CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, user_role, read_at)",
        "CREATE INDEX IF NOT EXISTS idx_billing_member ON billing_cycles(member_id)",
        "CREATE INDEX IF NOT EXISTS idx_event_regs_event ON event_registrations(event_id)",
        "CREATE INDEX IF NOT EXISTS idx_waiver_sigs ON waiver_signatures(waiver_id)",
    ):
        try:
            cursor.execute(statement)
        except Exception as exc:  # never block startup for an index
            print(f"Index skipped: {exc}")


def initialize_database():
    if USE_POSTGRES:
        conn = None
        try:
            if psycopg2 is None:
                raise RuntimeError("DATABASE_URL is set, but psycopg2-binary is not installed.")
            conn = connect_db()
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE IF NOT EXISTS trainers(id BIGSERIAL PRIMARY KEY,name TEXT NOT NULL,phone TEXT NOT NULL,specialty TEXT,status TEXT DEFAULT 'active',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS inquiries(id BIGSERIAL PRIMARY KEY,name TEXT NOT NULL,phone TEXT NOT NULL,plan_interest TEXT NOT NULL,expected_join_date TEXT,status TEXT DEFAULT 'active',created_date TEXT,notes TEXT)")
            for _col, _ddl in (
                ("follow_up_date", "TEXT"),
                ("priority", "TEXT DEFAULT 'normal'"),
                ("last_contacted", "TEXT"),
                ("source", "TEXT DEFAULT 'walk-in'"),
            ):
                if not column_exists(cursor, "inquiries", _col):
                    cursor.execute(f"ALTER TABLE inquiries ADD COLUMN {_col} {_ddl}")
            cursor.execute("CREATE TABLE IF NOT EXISTS lead_activities(id BIGSERIAL PRIMARY KEY,inquiry_id INTEGER NOT NULL,activity_type TEXT NOT NULL,note TEXT,actor_id INTEGER,created_at TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS members(id BIGSERIAL PRIMARY KEY,name TEXT NOT NULL,phone TEXT NOT NULL,plan_duration INTEGER,plan_name TEXT,start_date TEXT NOT NULL,expiry_date TEXT NOT NULL,fee_status TEXT DEFAULT 'paid',created_date TEXT,trainer_id INTEGER)")
            if not column_exists(cursor, "members", "member_code"):
                cursor.execute("ALTER TABLE members ADD COLUMN member_code TEXT")
            if not column_exists(cursor, "members", "notes"):
                cursor.execute("ALTER TABLE members ADD COLUMN notes TEXT")
            if not column_exists(cursor, "members", "fee_amount"):
                cursor.execute("ALTER TABLE members ADD COLUMN fee_amount INTEGER DEFAULT 0")
            if not column_exists(cursor, "members", "status"):
                cursor.execute("ALTER TABLE members ADD COLUMN status TEXT DEFAULT 'active'")
            cursor.execute("CREATE TABLE IF NOT EXISTS payments(id BIGSERIAL PRIMARY KEY,member_id INTEGER NOT NULL,amount INTEGER NOT NULL,payment_date TEXT NOT NULL,payment_type TEXT DEFAULT 'monthly')")
            cursor.execute("CREATE TABLE IF NOT EXISTS renewal_reminders(id BIGSERIAL PRIMARY KEY,member_id INTEGER NOT NULL,reminder_date TEXT,message_sent INTEGER DEFAULT 0,reminder_type TEXT,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS attendance(id BIGSERIAL PRIMARY KEY,member_id INTEGER NOT NULL,attendance_date TEXT NOT NULL,check_in_time TEXT,check_out_time TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS slots(id BIGSERIAL PRIMARY KEY,name TEXT NOT NULL,start_time TEXT,end_time TEXT,capacity INTEGER DEFAULT 20,status TEXT DEFAULT 'active',created_date TEXT)")
            if not column_exists(cursor, "members", "slot_id"):
                cursor.execute("ALTER TABLE members ADD COLUMN slot_id INTEGER")
            cursor.execute("CREATE TABLE IF NOT EXISTS admin_users(id BIGSERIAL PRIMARY KEY,username TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,full_name TEXT NOT NULL,created_date TEXT)")
            if not column_exists(cursor, "admin_users", "admin_role"):
                cursor.execute("ALTER TABLE admin_users ADD COLUMN admin_role TEXT DEFAULT 'owner'")
            cursor.execute("CREATE TABLE IF NOT EXISTS customer_users(id BIGSERIAL PRIMARY KEY,username TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,full_name TEXT NOT NULL,status TEXT DEFAULT 'active',created_by_admin_id INTEGER,created_date TEXT)")
            if not column_exists(cursor, "customer_users", "member_id"):
                cursor.execute("ALTER TABLE customer_users ADD COLUMN member_id INTEGER")
            cursor.execute("CREATE TABLE IF NOT EXISTS audit_log(id BIGSERIAL PRIMARY KEY,actor_id INTEGER,actor_role TEXT,action TEXT NOT NULL,entity_type TEXT,entity_id INTEGER,before_json TEXT,after_json TEXT,ip_address TEXT,created_at TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS notifications(id BIGSERIAL PRIMARY KEY,user_id INTEGER NOT NULL,user_role TEXT NOT NULL,title TEXT NOT NULL,body TEXT,notification_type TEXT DEFAULT 'info',read_at TEXT,created_at TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS appointments(id BIGSERIAL PRIMARY KEY,member_id INTEGER,name TEXT,phone TEXT,appointment_date TEXT,appointment_time TEXT,service TEXT,status TEXT DEFAULT 'scheduled',notes TEXT,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS classes(id BIGSERIAL PRIMARY KEY,name TEXT NOT NULL,trainer_id INTEGER,capacity INTEGER DEFAULT 20,schedule_day TEXT,start_time TEXT,end_time TEXT,location TEXT,status TEXT DEFAULT 'active',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS class_bookings(id BIGSERIAL PRIMARY KEY,class_id INTEGER NOT NULL,member_id INTEGER NOT NULL,booking_date TEXT,status TEXT DEFAULT 'booked',waitlist_position INTEGER,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS waivers(id BIGSERIAL PRIMARY KEY,title TEXT NOT NULL,body TEXT,version INTEGER DEFAULT 1,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS waiver_signatures(id BIGSERIAL PRIMARY KEY,waiver_id INTEGER NOT NULL,member_id INTEGER NOT NULL,signed_date TEXT,ip_address TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS billing_cycles(id BIGSERIAL PRIMARY KEY,member_id INTEGER NOT NULL,cycle_start TEXT,cycle_end TEXT,amount INTEGER,status TEXT DEFAULT 'pending',retry_count INTEGER DEFAULT 0,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS events(id BIGSERIAL PRIMARY KEY,title TEXT NOT NULL,description TEXT,event_date TEXT,event_time TEXT,location TEXT,capacity INTEGER DEFAULT 50,fee INTEGER DEFAULT 0,status TEXT DEFAULT 'upcoming',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS event_registrations(id BIGSERIAL PRIMARY KEY,event_id INTEGER NOT NULL,member_id INTEGER,attendee_name TEXT,attendee_phone TEXT,status TEXT DEFAULT 'registered',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS marketing_campaigns(id BIGSERIAL PRIMARY KEY,title TEXT NOT NULL,channel TEXT DEFAULT 'email',message TEXT,audience TEXT DEFAULT 'all',status TEXT DEFAULT 'draft',sent_count INTEGER DEFAULT 0,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS trainer_profiles(id BIGSERIAL PRIMARY KEY,trainer_id INTEGER UNIQUE,bio TEXT,specialties TEXT,years_experience INTEGER DEFAULT 0,photo_url TEXT)")
            create_indexes(cursor)
            cursor.execute("INSERT OR IGNORE INTO admin_users(username, password_hash, full_name, created_date) VALUES(%s, %s, %s, %s)", ("admin", generate_password_hash("admin123"), "Fit Nation Admin", datetime.today().strftime("%Y-%m-%d")))
            cursor.execute("SELECT id FROM members WHERE member_code IS NULL OR member_code = ''")
            for row in cursor.fetchall():
                cursor.execute("UPDATE members SET member_code=%s WHERE id=%s", (generate_member_code(row["id"]), row["id"]))
            conn.commit()
            return
        except Exception as exc:
            print(f"Cloud database unavailable, falling back to local SQLite: {exc}")
            disable_cloud_database()
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
    candidates = [database_path(), FALLBACK_DB, os.path.join(APP_DIR, "power_gym.db"), "/tmp/power_gym.db"]
    for candidate in candidates:
        try:
            if candidate == FALLBACK_DB:
                os.environ["GYM_DB_PATH"] = FALLBACK_DB
            conn = connect_db(candidate)
            os.environ["GYM_DB_PATH"] = candidate
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE IF NOT EXISTS trainers(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,phone TEXT NOT NULL,specialty TEXT,status TEXT DEFAULT 'active',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS inquiries(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,phone TEXT NOT NULL,plan_interest TEXT NOT NULL,expected_join_date TEXT,status TEXT DEFAULT 'active',created_date TEXT,notes TEXT)")
            for _col, _ddl in (
                ("follow_up_date", "TEXT"),
                ("priority", "TEXT DEFAULT 'normal'"),
                ("last_contacted", "TEXT"),
                ("source", "TEXT DEFAULT 'walk-in'"),
            ):
                if not column_exists(cursor, "inquiries", _col):
                    cursor.execute(f"ALTER TABLE inquiries ADD COLUMN {_col} {_ddl}")
            cursor.execute("CREATE TABLE IF NOT EXISTS lead_activities(id INTEGER PRIMARY KEY AUTOINCREMENT,inquiry_id INTEGER NOT NULL,activity_type TEXT NOT NULL,note TEXT,actor_id INTEGER,created_at TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS members(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,phone TEXT NOT NULL,plan_duration INTEGER,plan_name TEXT,start_date TEXT NOT NULL,expiry_date TEXT NOT NULL,fee_status TEXT DEFAULT 'paid',created_date TEXT,trainer_id INTEGER)")
            if not column_exists(cursor, "members", "member_code"):
                cursor.execute("ALTER TABLE members ADD COLUMN member_code TEXT")
            if not column_exists(cursor, "members", "notes"):
                cursor.execute("ALTER TABLE members ADD COLUMN notes TEXT")
            if not column_exists(cursor, "members", "fee_amount"):
                cursor.execute("ALTER TABLE members ADD COLUMN fee_amount INTEGER DEFAULT 0")
            if not column_exists(cursor, "members", "status"):
                cursor.execute("ALTER TABLE members ADD COLUMN status TEXT DEFAULT 'active'")
            cursor.execute("CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY AUTOINCREMENT,member_id INTEGER NOT NULL,amount INTEGER NOT NULL,payment_date TEXT NOT NULL,payment_type TEXT DEFAULT 'monthly')")
            cursor.execute("CREATE TABLE IF NOT EXISTS renewal_reminders(id INTEGER PRIMARY KEY AUTOINCREMENT,member_id INTEGER NOT NULL,reminder_date TEXT,message_sent INTEGER DEFAULT 0,reminder_type TEXT,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS attendance(id INTEGER PRIMARY KEY AUTOINCREMENT,member_id INTEGER NOT NULL,attendance_date TEXT NOT NULL,check_in_time TEXT,check_out_time TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS slots(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,start_time TEXT,end_time TEXT,capacity INTEGER DEFAULT 20,status TEXT DEFAULT 'active',created_date TEXT)")
            if not column_exists(cursor, "members", "slot_id"):
                cursor.execute("ALTER TABLE members ADD COLUMN slot_id INTEGER")
            cursor.execute("CREATE TABLE IF NOT EXISTS admin_users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,full_name TEXT NOT NULL,created_date TEXT)")
            if not column_exists(cursor, "admin_users", "admin_role"):
                cursor.execute("ALTER TABLE admin_users ADD COLUMN admin_role TEXT DEFAULT 'owner'")
            cursor.execute("CREATE TABLE IF NOT EXISTS customer_users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,full_name TEXT NOT NULL,status TEXT DEFAULT 'active',created_by_admin_id INTEGER,created_date TEXT)")
            if not column_exists(cursor, "customer_users", "member_id"):
                cursor.execute("ALTER TABLE customer_users ADD COLUMN member_id INTEGER")
            cursor.execute("CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT,actor_id INTEGER,actor_role TEXT,action TEXT NOT NULL,entity_type TEXT,entity_id INTEGER,before_json TEXT,after_json TEXT,ip_address TEXT,created_at TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,user_role TEXT NOT NULL,title TEXT NOT NULL,body TEXT,notification_type TEXT DEFAULT 'info',read_at TEXT,created_at TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS appointments(id INTEGER PRIMARY KEY AUTOINCREMENT,member_id INTEGER,name TEXT,phone TEXT,appointment_date TEXT,appointment_time TEXT,service TEXT,status TEXT DEFAULT 'scheduled',notes TEXT,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS classes(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,trainer_id INTEGER,capacity INTEGER DEFAULT 20,schedule_day TEXT,start_time TEXT,end_time TEXT,location TEXT,status TEXT DEFAULT 'active',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS class_bookings(id INTEGER PRIMARY KEY AUTOINCREMENT,class_id INTEGER NOT NULL,member_id INTEGER NOT NULL,booking_date TEXT,status TEXT DEFAULT 'booked',waitlist_position INTEGER,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS waivers(id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT NOT NULL,body TEXT,version INTEGER DEFAULT 1,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS waiver_signatures(id INTEGER PRIMARY KEY AUTOINCREMENT,waiver_id INTEGER NOT NULL,member_id INTEGER NOT NULL,signed_date TEXT,ip_address TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS billing_cycles(id INTEGER PRIMARY KEY AUTOINCREMENT,member_id INTEGER NOT NULL,cycle_start TEXT,cycle_end TEXT,amount INTEGER,status TEXT DEFAULT 'pending',retry_count INTEGER DEFAULT 0,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT NOT NULL,description TEXT,event_date TEXT,event_time TEXT,location TEXT,capacity INTEGER DEFAULT 50,fee INTEGER DEFAULT 0,status TEXT DEFAULT 'upcoming',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS event_registrations(id INTEGER PRIMARY KEY AUTOINCREMENT,event_id INTEGER NOT NULL,member_id INTEGER,attendee_name TEXT,attendee_phone TEXT,status TEXT DEFAULT 'registered',created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS marketing_campaigns(id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT NOT NULL,channel TEXT DEFAULT 'email',message TEXT,audience TEXT DEFAULT 'all',status TEXT DEFAULT 'draft',sent_count INTEGER DEFAULT 0,created_date TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS trainer_profiles(id INTEGER PRIMARY KEY AUTOINCREMENT,trainer_id INTEGER UNIQUE,bio TEXT,specialties TEXT,years_experience INTEGER DEFAULT 0,photo_url TEXT)")
            create_indexes(cursor)
            cursor.execute("INSERT OR IGNORE INTO admin_users(username, password_hash, full_name, created_date) VALUES(?, ?, ?, ?)", ("admin", generate_password_hash("admin123"), "Fit Nation Admin", datetime.today().strftime("%Y-%m-%d")))
            cursor.execute("SELECT id FROM members WHERE member_code IS NULL OR member_code = ''")
            for row in cursor.fetchall():
                cursor.execute("UPDATE members SET member_code=? WHERE id=?", (generate_member_code(row["id"]), row["id"]))
            conn.commit()
            conn.close()
            return
        except sqlite3.OperationalError as exc:
            print(f"SQLite init failed for {candidate}: {exc}")
            try:
                conn.close()
            except Exception:
                pass
    raise sqlite3.OperationalError("Unable to initialize a writable SQLite database.")

def login_required(role=None):
    def decorator(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            if not session.get("user_id") or not session.get("role"):
                return redirect(url_for("login"))
            if role and session.get("role") != role:
                if session.get("role") == "customer":
                    return redirect(url_for("customer_portal"))
                return redirect(url_for("dashboard"))
            return view(*args, **kwargs)
        return wrapped_view
    return decorator


def owner_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("admin_role") != "owner":
            flash("This action requires owner access.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def log_action(action, entity_type=None, entity_id=None, after=None):
    try:
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO audit_log(actor_id, actor_role, action, entity_type, entity_id, after_json, ip_address, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (session.get("user_id"), session.get("admin_role", "owner"), action, entity_type, entity_id,
             json.dumps(after) if after is not None else None, request.remote_addr,
             datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def generate_notifications(user_id):
    try:
        conn = connect_db()
        cursor = conn.cursor()
        today = datetime.today().strftime("%Y-%m-%d")
        tomorrow = (datetime.today() + timedelta(days=1)).strftime("%Y-%m-%d")
        items = []
        cursor.execute("SELECT name, expiry_date FROM members WHERE expiry_date = ?", (today,))
        for r in cursor.fetchall():
            items.append((f"Membership expires today: {r['name']}", f"{r['name']}'s membership expires today ({r['expiry_date']}). Renew now.", "warning"))
        cursor.execute("SELECT name, expiry_date FROM members WHERE expiry_date = ?", (tomorrow,))
        for r in cursor.fetchall():
            items.append((f"Membership expires tomorrow: {r['name']}", f"{r['name']}'s membership expires tomorrow ({r['expiry_date']}).", "info"))
        cursor.execute("SELECT name, expiry_date FROM members WHERE expiry_date < ?", (today,))
        for r in cursor.fetchall():
            items.append((f"Expired membership: {r['name']}", f"{r['name']}'s membership expired on {r['expiry_date']}.", "danger"))
        cursor.execute("SELECT name, follow_up_date FROM inquiries WHERE follow_up_date IS NOT NULL AND follow_up_date != '' AND follow_up_date <= ? AND status NOT IN ('converted','lost','closed')", (today,))
        for r in cursor.fetchall():
            items.append((f"Follow-up due: {r['name']}", f"Follow-up for {r['name']} was due {r['follow_up_date']}.", "info"))
        # One query for all unread titles instead of one query per item.
        cursor.execute("SELECT title FROM notifications WHERE user_id=? AND user_role='admin' AND read_at IS NULL", (user_id,))
        existing = {r["title"] for r in cursor.fetchall()}
        for title, body, ntype in items:
            if title in existing:
                continue
            existing.add(title)
            cursor.execute("INSERT INTO notifications(user_id, user_role, title, body, notification_type, created_at) VALUES(?,?,?,?,?,?)", (user_id, "admin", title, body, ntype, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        conn.close()
    except Exception:
        pass


def create_member(cursor, name, phone, plan_name, start_date, fee_status="paid", trainer_id=None, fee_amount=0):
    plan_duration = PLAN_DURATIONS.get(plan_name, 30)
    expiry_date = (datetime.strptime(start_date, "%Y-%m-%d") + timedelta(days=plan_duration)).strftime("%Y-%m-%d")
    today = datetime.today().strftime("%Y-%m-%d")
    cursor.execute("INSERT INTO members(name, phone, plan_duration, plan_name, start_date, expiry_date, fee_status, created_date, trainer_id, fee_amount) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (name, phone, plan_duration, plan_name, start_date, expiry_date, fee_status, today, trainer_id, fee_amount or 0))
    member_id = cursor.lastrowid
    cursor.execute("UPDATE members SET member_code=? WHERE id=?", (generate_member_code(member_id), member_id))
    return member_id


def get_current_user():
    """Load the logged-in user once per request (not one query per template)."""
    if getattr(g, "_current_user_loaded", False):
        return getattr(g, "_current_user", None)
    g._current_user_loaded = True
    g._current_user = None
    user_id = session.get("user_id")
    role = session.get("role")
    if not user_id or not role:
        return None
    conn = connect_db()
    cursor = conn.cursor()
    table = "admin_users" if role == "admin" else "customer_users"
    cursor.execute(f"SELECT * FROM {table} WHERE id=?", (user_id,))
    g._current_user = cursor.fetchone()
    conn.close()
    return g._current_user


def valid_phone(phone):
    digits = "".join(c for c in (phone or "") if c.isdigit())
    return 7 <= len(digits) <= 15


def build_whatsapp_link(phone, text):
    safe_phone = "".join([c for c in phone if c.isdigit()])
    if not safe_phone:
        return url_for("reminders")
    return f"https://wa.me/{safe_phone}?text={quote(text, safe='')}"


def reminder_message(member, message_type):
    if message_type == "expiry_1day":
        return f"Hello {member['name']}, your gym plan {member['plan_name']} expires tomorrow ({member['expiry_date']}). Please contact us to renew your membership."
    if message_type == "expiry_week":
        return f"Hello {member['name']}, your gym plan {member['plan_name']} will expire on {member['expiry_date']}. Please renew before it expires."
    return f"Hello {member['name']}, we have scheduled your plan renewal follow-up on the agreed date. Please contact us if you need help."


@app.context_processor
def inject_layout_context():
    return {"current_user": get_current_user(), "current_role": session.get("role"), "session_admin_role": session.get("admin_role")}


@app.route("/")
def home():
    if session.get("role") == "admin":
        return redirect(url_for("dashboard"))
    if session.get("role") == "customer":
        return redirect(url_for("customer_portal"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("role") == "admin":
        return redirect(url_for("dashboard"))
    if session.get("role") == "customer":
        return redirect(url_for("customer_portal"))
    if request.method == "POST":
        if is_login_locked():
            flash("Too many failed attempts. Try again in a few minutes.", "error")
            return render_template("login.html")
        prune_login_attempts()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM admin_users WHERE username=?", (username,))
        admin = cursor.fetchone()
        conn.close()
        if admin and check_password_hash(admin["password_hash"], password):
            clear_login_failures()
            session.clear()
            session["user_id"] = admin["id"]
            session["role"] = "admin"
            try:
                session["admin_role"] = admin["admin_role"] or "owner"
            except Exception:
                session["admin_role"] = "owner"
            flash("Admin login successful.", "success")
            return redirect(url_for("dashboard"))
        record_login_failure()
        flash("Invalid admin username or password.", "error")
    return render_template("login.html")


@app.route("/customer/login", methods=["GET", "POST"])
def customer_login():
    if session.get("role") == "customer":
        return redirect(url_for("customer_portal"))
    if session.get("role") == "admin":
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        if is_login_locked():
            flash("Too many failed attempts. Try again in a few minutes.", "error")
            return render_template("customer_login.html")
        prune_login_attempts()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM customer_users WHERE username=? AND status='active'", (username,))
        customer = cursor.fetchone()
        conn.close()
        if customer and check_password_hash(customer["password_hash"], password):
            clear_login_failures()
            session.clear()
            session["user_id"] = customer["id"]
            session["role"] = "customer"
            flash("Member login successful.", "success")
            return redirect(url_for("customer_portal"))
        record_login_failure()
        # Tell the member which part is wrong, so they know what to do next.
        if not customer:
            flash("No member account with this username. Click 'New? Create account' to make one.", "error")
        else:
            flash("Wrong password for this username. Try again.", "error")
    return render_template("customer_login.html")


@app.route("/customer/register", methods=["GET", "POST"])
def customer_register():
    if session.get("role") == "customer":
        return redirect(url_for("customer_portal"))
    if session.get("role") == "admin":
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        member_code = "".join(ch for ch in request.form.get("member_code", "").strip().upper() if ch.isalnum())
        phone = request.form.get("phone", "").strip()
        full_name = request.form.get("full_name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if not member_code or not phone or not username or not password:
            flash("Fill member code, phone, username, and password.", "error")
            return render_template("customer_register.html")
        if len(password) < 4:
            flash("Password must be at least 4 characters.", "error")
            return render_template("customer_register.html")
        if password != confirm:
            flash("Passwords do not match.", "error")
            return render_template("customer_register.html")
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM members WHERE member_code=?", (member_code,))
        member = cursor.fetchone()
        if not member:
            conn.close()
            flash("Member code not found. Ask the gym desk for your member code.", "error")
            return render_template("customer_register.html")
        member_digits = "".join(ch for ch in (member["phone"] or "") if ch.isdigit())
        phone_digits = "".join(ch for ch in phone if ch.isdigit())
        if not member_digits or not phone_digits or member_digits[-10:] != phone_digits[-10:]:
            conn.close()
            flash("Phone number does not match the gym records for this member code.", "error")
            return render_template("customer_register.html")
        cursor.execute("SELECT id FROM customer_users WHERE member_id=?", (member["id"],))
        if cursor.fetchone():
            conn.close()
            flash("An account already exists for this member. Please log in.", "info")
            return render_template("customer_register.html")
        try:
            cursor.execute("INSERT INTO customer_users(username, password_hash, full_name, status, created_by_admin_id, created_date, member_id) VALUES(?, ?, ?, 'active', NULL, ?, ?)", (username, generate_password_hash(password), full_name or member["name"], datetime.today().strftime("%Y-%m-%d"), member["id"]))
            new_uid = cursor.lastrowid
            conn.commit()
        except DB_INTEGRITY_ERRORS:
            conn.close()
            flash("That username is taken. Choose another.", "error")
            return render_template("customer_register.html")
        conn.close()
        log_action("customer_self_register", entity_type="customer_users", entity_id=new_uid, after={"username": username, "member_id": member["id"]})
        flash("Account created. Please log in.", "success")
        return redirect(url_for("customer_login"))
    return render_template("customer_register.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/search")
@login_required("admin")
def global_search():
    q = request.args.get("q", "").strip()
    members = inquiries = trainers = []
    if q:
        conn = connect_db()
        cursor = conn.cursor()
        like = f"%{q}%"
        cursor.execute("SELECT id, member_code, name, phone, plan_name, expiry_date, fee_status FROM members WHERE name LIKE ? OR phone LIKE ? OR member_code LIKE ? ORDER BY name LIMIT 25", (like, like, like))
        members = cursor.fetchall()
        cursor.execute("SELECT id, name, phone, plan_interest, status, expected_join_date, priority FROM inquiries WHERE name LIKE ? OR phone LIKE ? OR plan_interest LIKE ? OR notes LIKE ? ORDER BY id DESC LIMIT 25", (like, like, like, like))
        inquiries = cursor.fetchall()
        cursor.execute("SELECT id, name, phone, specialty, status FROM trainers WHERE name LIKE ? OR phone LIKE ? OR specialty LIKE ? ORDER BY name LIMIT 25", (like, like, like))
        trainers = cursor.fetchall()
        conn.close()
    return render_template("search.html", q=q, members=members, inquiries=inquiries, trainers=trainers)


@app.route("/dashboard")
@login_required("admin")
def dashboard():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    next7 = (datetime.today() + timedelta(days=7)).strftime("%Y-%m-%d")
    cursor.execute("SELECT * FROM inquiries WHERE expected_join_date BETWEEN ? AND ? AND status NOT IN ('converted','lost','closed') ORDER BY expected_join_date ASC", (today, next7))
    hot_inquiries = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) FROM inquiries WHERE status NOT IN ('converted','lost','closed')")
    total_inquiries = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM members WHERE expiry_date >= ?", (today,))
    active_members = cursor.fetchone()[0]
    cursor.execute("SELECT * FROM members WHERE expiry_date BETWEEN ? AND ? AND expiry_date >= ? ORDER BY expiry_date ASC", (today, next7, today))
    expiry_soon = cursor.fetchall()
    cursor.execute("SELECT * FROM members WHERE expiry_date < ? ORDER BY expiry_date DESC", (today,))
    expired_members = cursor.fetchall()
    cursor.execute("SELECT SUM(amount) FROM payments WHERE payment_date=?", (today,))
    revenue = cursor.fetchone()[0] or 0
    start_of_month = datetime.today().replace(day=1).strftime("%Y-%m-%d")
    cursor.execute("SELECT SUM(amount) FROM payments WHERE payment_date BETWEEN ? AND ?", (start_of_month, today))
    month_revenue = cursor.fetchone()[0] or 0
    # Last month revenue
    first_this_month = datetime.today().replace(day=1)
    last_month_end = first_this_month - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    cursor.execute("SELECT SUM(amount) FROM payments WHERE payment_date BETWEEN ? AND ?", (last_month_start.strftime("%Y-%m-%d"), last_month_end.strftime("%Y-%m-%d")))
    last_month_revenue = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM customer_users WHERE status='active'")
    active_customer_users = cursor.fetchone()[0]
    generate_notifications(session.get("user_id"))
    # Charts: last 7 days members & attendance
    chart_labels = []
    new_members_series = []
    attendance_series = []
    week_start = (datetime.today() - timedelta(days=6)).strftime("%Y-%m-%d")
    cursor.execute("SELECT created_date AS d, COUNT(*) AS n FROM members WHERE created_date BETWEEN ? AND ? GROUP BY created_date", (week_start, today))
    members_by_day = {r["d"]: r["n"] for r in cursor.fetchall()}
    cursor.execute("SELECT attendance_date AS d, COUNT(*) AS n FROM attendance WHERE attendance_date BETWEEN ? AND ? GROUP BY attendance_date", (week_start, today))
    attendance_by_day = {r["d"]: r["n"] for r in cursor.fetchall()}
    for i in range(6, -1, -1):
        d = (datetime.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        chart_labels.append((datetime.today() - timedelta(days=i)).strftime("%d %b"))
        new_members_series.append(members_by_day.get(d, 0))
        attendance_series.append(attendance_by_day.get(d, 0))
    # Follow-ups due today or overdue
    cursor.execute("SELECT * FROM inquiries WHERE follow_up_date IS NOT NULL AND follow_up_date != '' AND follow_up_date <= ? AND status NOT IN ('converted','lost','closed') ORDER BY follow_up_date ASC LIMIT 20", (today,))
    followups_due = cursor.fetchall()
    # Today's attendance count
    cursor.execute("SELECT COUNT(*) FROM attendance WHERE attendance_date=?", (today,))
    today_attendance = cursor.fetchone()[0]
    conn.close()
    import json as _json
    return render_template("dashboard.html", hot_inquiries=hot_inquiries, total_inquiries=total_inquiries, active_members=active_members, expiry_soon=expiry_soon, expired_members=expired_members, revenue=revenue, month_revenue=month_revenue, last_month_revenue=last_month_revenue, active_customer_users=active_customer_users, followups_due=followups_due, today_attendance=today_attendance, today=today, chart_labels=_json.dumps(chart_labels), new_members_series=_json.dumps(new_members_series), attendance_series=_json.dumps(attendance_series))


@app.route("/inquiries")
@login_required("admin")
def inquiries():
    conn = connect_db()
    cursor = conn.cursor()
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "active").strip()
    priority = request.args.get("priority", "").strip()
    sql = "SELECT * FROM inquiries WHERE 1=1"
    params = []
    if status and status != "all":
        sql += " AND status = ?"
        params.append(status)
    if priority:
        sql += " AND priority = ?"
        params.append(priority)
    if q:
        sql += " AND (name LIKE ? OR phone LIKE ? OR plan_interest LIKE ? OR notes LIKE ?)"
        like = f"%{q}%"
        params += [like, like, like, like]
    sql += " ORDER BY COALESCE(follow_up_date, expected_join_date) ASC, id DESC"
    cursor.execute(sql, tuple(params))
    all_inquiries = cursor.fetchall()
    conn.close()
    return render_template("inquiries.html", inquiries=all_inquiries, q=q, status=status, priority=priority)


@app.route("/add_inquiry", methods=["GET", "POST"])
@login_required("admin")
def add_inquiry():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        plan = request.form.get("plan", "").strip()
        join_type = request.form.get("join_type", "inquiry").strip()
        join_date = request.form.get("join_date", "").strip()
        if not name or not phone or not plan or not join_date:
            flash("Please fill all required fields.", "error")
            return render_template("add_inquiry.html")
        if not valid_phone(phone):
            flash("Please enter a valid phone number.", "error")
            return render_template("add_inquiry.html")
        conn = connect_db()
        cursor = conn.cursor()
        today = datetime.today().strftime("%Y-%m-%d")
        if join_type == "direct":
            create_member(cursor, name, phone, plan, join_date, "paid")
        else:
            cursor.execute("INSERT INTO inquiries(name, phone, plan_interest, expected_join_date, status, created_date) VALUES(?, ?, ?, ?, ?, ?)", (name, phone, plan, join_date, "active", today))
        conn.commit()
        conn.close()
        return redirect("/inquiries" if join_type == "inquiry" else "/members")
    return render_template("add_inquiry.html")


@app.route("/add_lead", methods=["GET", "POST"])
@login_required("admin")
def add_lead():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        plan = request.form.get("plan", "").strip()
        join_date = request.form.get("join_date", "").strip()
        notes = request.form.get("notes", "").strip()
        priority = request.form.get("priority", "normal").strip() or "normal"
        follow_up_date = request.form.get("follow_up_date", "").strip() or None
        source = request.form.get("source", "walk-in").strip() or "walk-in"
        if not name or not phone or not plan or not join_date:
            flash("Please fill all required fields.", "error")
            return render_template("add_lead.html")
        if not valid_phone(phone):
            flash("Please enter a valid phone number.", "error")
            return render_template("add_lead.html")
        conn = connect_db()
        cursor = conn.cursor()
        today = datetime.today().strftime("%Y-%m-%d")
        cursor.execute("INSERT INTO inquiries(name, phone, plan_interest, expected_join_date, status, created_date, notes, priority, follow_up_date, source) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (name, phone, plan, join_date, "active", today, notes, priority, follow_up_date, source))
        conn.commit()
        new_id = cursor.lastrowid
        # activity log
        cursor.execute("INSERT INTO lead_activities(inquiry_id, activity_type, note, actor_id, created_at) VALUES(?, ?, ?, ?, ?)", (new_id, "created", "Lead created", session.get("user_id"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        conn.close()
        log_action("create_lead", entity_type="inquiries", entity_id=new_id, after={"name": name, "priority": priority})
        return redirect("/inquiries")
    return render_template("add_lead.html")


@app.route("/lead/<int:id>")
@login_required("admin")
def lead_detail(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM inquiries WHERE id=?", (id,))
    lead = cursor.fetchone()
    if not lead:
        conn.close()
        return redirect("/inquiries")
    cursor.execute("SELECT * FROM lead_activities WHERE inquiry_id=? ORDER BY id DESC", (id,))
    activities = cursor.fetchall()
    conn.close()
    return render_template("lead_detail.html", lead=lead, activities=activities)


@app.route("/lead/<int:id>/status", methods=["POST"])
@login_required("admin")
def lead_status(id):
    new_status = request.form.get("status", "").strip()
    allowed = {"active", "contacted", "qualified", "converted", "lost", "closed"}
    if new_status not in allowed:
        flash("Invalid status.", "error")
        return redirect(f"/lead/{id}")
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM inquiries WHERE id=?", (id,))
    lead = cursor.fetchone()
    if not lead:
        conn.close()
        return redirect("/inquiries")
    cursor.execute("UPDATE inquiries SET status=? WHERE id=?", (new_status, id))
    if new_status in ("converted",):
        # auto-create member if not already
        pass
    cursor.execute("INSERT INTO lead_activities(inquiry_id, activity_type, note, actor_id, created_at) VALUES(?, ?, ?, ?, ?)", (id, "status", f"Status changed to {new_status}", session.get("user_id"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    conn.close()
    log_action("lead_status", entity_type="inquiries", entity_id=id, after={"status": new_status})
    flash("Lead status updated.", "success")
    return redirect(f"/lead/{id}")


@app.route("/lead/<int:id>/note", methods=["POST"])
@login_required("admin")
def lead_note(id):
    note = request.form.get("note", "").strip()
    if not note:
        flash("Note cannot be empty.", "error")
        return redirect(f"/lead/{id}")
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO lead_activities(inquiry_id, activity_type, note, actor_id, created_at) VALUES(?, ?, ?, ?, ?)", (id, "note", note, session.get("user_id"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    cursor.execute("UPDATE inquiries SET last_contacted=? WHERE id=?", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), id))
    conn.commit()
    conn.close()
    flash("Note added.", "success")
    return redirect(f"/lead/{id}")


@app.route("/lead/<int:id>/followup", methods=["POST"])
@login_required("admin")
def lead_followup(id):
    follow_up_date = request.form.get("follow_up_date", "").strip() or None
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE inquiries SET follow_up_date=? WHERE id=?", (follow_up_date, id))
    cursor.execute("INSERT INTO lead_activities(inquiry_id, activity_type, note, actor_id, created_at) VALUES(?, ?, ?, ?, ?)", (id, "followup", f"Follow-up set to {follow_up_date or 'cleared'}", session.get("user_id"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    conn.close()
    flash("Follow-up date updated.", "success")
    return redirect(f"/lead/{id}")


@app.route("/lead/<int:id>/convert", methods=["POST"])
@login_required("admin")
def lead_convert(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM inquiries WHERE id=?", (id,))
    inquiry = cursor.fetchone()
    if inquiry:
        create_member(cursor, inquiry["name"], inquiry["phone"], inquiry["plan_interest"], datetime.today().strftime("%Y-%m-%d"), "paid")
        cursor.execute("UPDATE inquiries SET status='converted' WHERE id=?", (id,))
        cursor.execute("INSERT INTO lead_activities(inquiry_id, activity_type, note, actor_id, created_at) VALUES(?, ?, ?, ?, ?)", (id, "converted", "Converted to member", session.get("user_id"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        log_action("convert_inquiry", entity_type="inquiries", entity_id=id)
        flash("Lead converted to member.", "success")
    conn.close()
    return redirect(f"/lead/{id}")


@app.route("/convert_inquiry/<int:id>", methods=["POST"])
@login_required("admin")
def convert_inquiry(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM inquiries WHERE id=?", (id,))
    inquiry = cursor.fetchone()
    if inquiry:
        create_member(cursor, inquiry["name"], inquiry["phone"], inquiry["plan_interest"], datetime.today().strftime("%Y-%m-%d"), "paid")
        cursor.execute("UPDATE inquiries SET status='converted' WHERE id=?", (id,))
        conn.commit()
        log_action("convert_inquiry", entity_type="inquiries", entity_id=id)
    conn.close()
    return redirect("/inquiries")


@app.route("/members")
@login_required("admin")
def members():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    tomorrow = (datetime.today() + timedelta(days=1)).strftime("%Y-%m-%d")
    q = request.args.get("q", "").strip()
    plan = request.args.get("plan", "").strip()
    fee = request.args.get("fee", "").strip()
    window = request.args.get("window", "").strip()
    show = request.args.get("show", "active").strip()  # active | expired | all
    sql = "SELECT m.*, t.name AS trainer_name FROM members m LEFT JOIN trainers t ON m.trainer_id = t.id WHERE 1=1"
    params = []
    if show == "active":
        sql += " AND m.expiry_date >= ? AND COALESCE(m.status,'active')='active'"
        params.append(today)
    elif show == "expired":
        sql += " AND m.expiry_date < ?"
        params.append(today)
    elif show == "inactive":
        sql += " AND COALESCE(m.status,'active')='inactive'"
    if q:
        sql += " AND (m.name LIKE ? OR m.phone LIKE ? OR m.member_code LIKE ?)"
        like = f"%{q}%"
        params += [like, like, like]
    if plan:
        sql += " AND m.plan_name = ?"
        params.append(plan)
    if fee:
        sql += " AND m.fee_status = ?"
        params.append(fee)
    if window == "7":
        nxt = (datetime.today() + timedelta(days=7)).strftime("%Y-%m-%d")
        sql += " AND m.expiry_date BETWEEN ? AND ?"
        params += [today, nxt]
    elif window == "30":
        nxt = (datetime.today() + timedelta(days=30)).strftime("%Y-%m-%d")
        sql += " AND m.expiry_date BETWEEN ? AND ?"
        params += [today, nxt]
    sql += " ORDER BY m.expiry_date ASC, m.name ASC"
    cursor.execute(sql, tuple(params))
    member_rows = cursor.fetchall()
    cursor.execute("SELECT DISTINCT plan_name FROM members WHERE plan_name IS NOT NULL ORDER BY plan_name")
    plans = [r[0] for r in cursor.fetchall() if r[0]]
    conn.close()
    return render_template("members.html", members=member_rows, today=today, tomorrow=tomorrow, q=q, plan=plan, fee=fee, window=window, show=show, plans=plans)


@app.route("/archive")
@login_required("admin")
def archive():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    cursor.execute("SELECT * FROM members WHERE expiry_date < ? ORDER BY expiry_date DESC", (today,))
    expired_members = cursor.fetchall()
    cursor.execute("SELECT * FROM inquiries WHERE status='converted' OR status='closed' ORDER BY created_date DESC")
    converted_inquiries = cursor.fetchall()
    conn.close()
    return render_template("archive.html", expired_members=expired_members, converted_inquiries=converted_inquiries)


@app.route("/trainers")
@login_required("admin")
def trainers_list():
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM trainers WHERE status='active' ORDER BY name")
    trainers = cursor.fetchall()
    conn.close()
    return render_template("trainers.html", trainers=trainers)


@app.route("/add_trainer", methods=["GET", "POST"])
@login_required("admin")
def add_trainer():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        specialty = request.form.get("specialty", "General").strip() or "General"
        if not name or not phone:
            flash("Please fill name and phone.", "error")
            return render_template("add_trainer.html")
        if not valid_phone(phone):
            flash("Please enter a valid phone number.", "error")
            return render_template("add_trainer.html")
        conn = connect_db()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO trainers(name, phone, specialty, status, created_date) VALUES(?, ?, ?, ?, ?)", (name, phone, specialty, "active", datetime.today().strftime("%Y-%m-%d")))
        new_tid = cursor.lastrowid
        conn.commit()
        conn.close()
        log_action("create_trainer", entity_type="trainers", entity_id=new_tid, after={"name": name})
        return redirect("/trainers")
    return render_template("add_trainer.html")


@app.route("/deactivate_trainer/<int:id>")
@login_required("admin")
def deactivate_trainer(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE trainers SET status='inactive' WHERE id=?", (id,))
    conn.commit()
    conn.close()
    log_action("deactivate_trainer", entity_type="trainers", entity_id=id)
    return redirect("/trainers")


@app.route("/new_member", methods=["GET", "POST"])
@login_required("admin")
def new_member():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        plan_name = request.form.get("plan_name", "").strip()
        start_date = request.form.get("start_date", "").strip()
        if not name or not phone or not plan_name or not start_date:
            flash("Please fill all required fields.", "error")
            conn = connect_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, name FROM trainers WHERE status='active' ORDER BY name")
            trainers = cursor.fetchall()
            conn.close()
            return render_template("new_member.html", trainers=trainers)
        if not valid_phone(phone):
            flash("Please enter a valid phone number.", "error")
            conn = connect_db()
            cursor = conn.cursor()
            cursor.execute("SELECT id, name FROM trainers WHERE status='active' ORDER BY name")
            trainers = cursor.fetchall()
            conn.close()
            return render_template("new_member.html", trainers=trainers)
        conn = connect_db()
        cursor = conn.cursor()
        fee_amount = request.form.get("fee_amount", "").strip()
        try:
            fee_amount_int = int(fee_amount) if fee_amount else 0
        except ValueError:
            fee_amount_int = 0
        mid = create_member(cursor, name, phone, plan_name, start_date, request.form.get("fee_status", "paid"), request.form.get("trainer_id") or None, fee_amount_int)
        conn.commit()
        conn.close()
        log_action("create_member", entity_type="members", entity_id=mid, after={"name": name, "plan": plan_name})
        return redirect("/members")
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, name FROM trainers WHERE status='active' ORDER BY name")
    trainers = cursor.fetchall()
    conn.close()
    return render_template("new_member.html", trainers=trainers)


@app.route("/member/<int:id>")
@login_required("admin")
def member_detail(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT m.*, t.name AS trainer_name, t.phone AS trainer_phone, t.specialty AS trainer_specialty FROM members m LEFT JOIN trainers t ON m.trainer_id = t.id WHERE m.id=?", (id,))
    member = cursor.fetchone()
    conn.close()
    if not member:
        return redirect("/members")
    try:
        days_left = (datetime.strptime(member["expiry_date"], "%Y-%m-%d").date() - datetime.today().date()).days
    except (ValueError, TypeError):
        days_left = None
    # billing
    conn2 = connect_db()
    c2 = conn2.cursor()
    c2.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE member_id=?", (id,))
    paid_total = c2.fetchone()[0] or 0
    conn2.close()
    fee_amount = member.get("fee_amount") if hasattr(member, "get") else (member["fee_amount"] if "fee_amount" in member.keys() else 0)
    try:
        fee_amount = int(fee_amount or 0)
    except (ValueError, TypeError):
        fee_amount = 0
    balance = fee_amount - paid_total
    return render_template("member_detail.html", member=member, days_left=days_left, paid_total=paid_total, fee_amount=fee_amount, balance=balance)


@app.route("/member/<int:id>/notes", methods=["POST"])
@login_required("admin")
def member_notes(id):
    notes = request.form.get("notes", "").strip()
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE members SET notes=? WHERE id=?", (notes, id))
    conn.commit()
    conn.close()
    log_action("update_member_notes", entity_type="members", entity_id=id)
    flash("Notes saved.", "success")
    return redirect(f"/member/{id}")


@app.route("/deactivate_member/<int:id>")
@login_required("admin")
def deactivate_member(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE members SET status='inactive' WHERE id=?", (id,))
    conn.commit()
    conn.close()
    log_action("deactivate_member", entity_type="members", entity_id=id)
    flash("Member deactivated.", "info")
    return redirect("/members")


@app.route("/activate_member/<int:id>")
@login_required("admin")
def activate_member(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE members SET status='active' WHERE id=?", (id,))
    conn.commit()
    conn.close()
    log_action("activate_member", entity_type="members", entity_id=id)
    flash("Member activated.", "success")
    return redirect("/members")


@app.route("/appointments", methods=["GET", "POST"])
@login_required("admin")
def appointments():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        member_id = request.form.get("member_id") or None
        name = (request.form.get("name") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        date = request.form.get("appointment_date")
        time = request.form.get("appointment_time")
        service = (request.form.get("service") or "").strip()
        notes = (request.form.get("notes") or "").strip()
        if member_id:
            cursor.execute("SELECT name, phone FROM members WHERE id=?", (member_id,))
            m = cursor.fetchone()
            if m:
                name = name or m["name"]
                phone = phone or m["phone"]
        cursor.execute("""INSERT INTO appointments(member_id, name, phone, appointment_date, appointment_time, service, status, notes, created_date)
                          VALUES(?,?,?,?,?,?,?,?,?)""", (member_id, name, phone, date, time, service, "scheduled", notes, datetime.today().strftime("%Y-%m-%d")))
        conn.commit()
        log_action("create_appointment", entity_type="appointments", entity_id=cursor.lastrowid, after={"name": name, "date": date})
        flash("Appointment scheduled.", "success")
        return redirect("/appointments")
    cursor.execute("SELECT a.*, m.name AS member_name FROM appointments a LEFT JOIN members m ON a.member_id=m.id ORDER BY a.appointment_date, a.appointment_time")
    appts = cursor.fetchall()
    cursor.execute("SELECT id, name, phone FROM members ORDER BY name")
    members = cursor.fetchall()
    conn.close()
    today = datetime.today().strftime("%Y-%m-%d")
    return render_template("appointments.html", appointments=appts, members=members, today=today)


@app.route("/complete_appointment/<int:id>")
@login_required("admin")
def complete_appointment(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE appointments SET status='completed' WHERE id=?", (id,))
    conn.commit()
    conn.close()
    log_action("complete_appointment", entity_type="appointments", entity_id=id)
    flash("Appointment marked complete.", "success")
    return redirect("/appointments")


@app.route("/cancel_appointment/<int:id>")
@login_required("admin")
def cancel_appointment(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE appointments SET status='cancelled' WHERE id=?", (id,))
    conn.commit()
    conn.close()
    log_action("cancel_appointment", entity_type="appointments", entity_id=id)
    flash("Appointment cancelled.", "info")
    return redirect("/appointments")


# ---- Classes & bookings ----
@app.route("/classes", methods=["GET", "POST"])
@login_required("admin")
def classes():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        cursor.execute("""INSERT INTO classes(name,trainer_id,capacity,schedule_day,start_time,end_time,location,status,created_date)
                          VALUES(?,?,?,?,?,?,?,?,?)""",
                      (request.form.get("name"), request.form.get("trainer_id") or None, int(request.form.get("capacity") or 20),
                       request.form.get("schedule_day"), request.form.get("start_time"), request.form.get("end_time"),
                       request.form.get("location"), "active", datetime.today().strftime("%Y-%m-%d")))
        conn.commit()
        log_action("create_class", entity_type="classes", entity_id=cursor.lastrowid)
        flash("Class created.", "success")
        return redirect("/classes")
    cursor.execute("""SELECT c.*, t.name AS trainer_name,
                      (SELECT COUNT(*) FROM class_bookings b WHERE b.class_id=c.id AND b.status='booked') AS booked_count
                      FROM classes c LEFT JOIN trainers t ON c.trainer_id=t.id ORDER BY c.schedule_day, c.start_time""")
    cls = cursor.fetchall()
    cursor.execute("SELECT id, name FROM trainers WHERE status='active' ORDER BY name")
    trainers = cursor.fetchall()
    cursor.execute("SELECT id, name, phone FROM members WHERE status='active' ORDER BY name")
    members = cursor.fetchall()
    conn.close()
    return render_template("classes.html", classes=cls, trainers=trainers, members=members)


@app.route("/book_class/<int:class_id>", methods=["POST"])
@login_required("admin")
def book_class(class_id):
    conn = connect_db()
    cursor = conn.cursor()
    member_id = request.form.get("member_id")
    cursor.execute("SELECT capacity FROM classes WHERE id=?", (class_id,))
    c = cursor.fetchone()
    cursor.execute("SELECT id FROM class_bookings WHERE class_id=? AND member_id=? AND status IN ('booked','waitlist')", (class_id, member_id))
    if cursor.fetchone():
        conn.close()
        flash("This member already has a booking for this class.", "info")
        return redirect("/classes")
    cursor.execute("SELECT COUNT(*) AS n FROM class_bookings WHERE class_id=? AND status='booked'", (class_id,))
    booked = cursor.fetchone()["n"]
    status = "booked"
    wait_pos = None
    if c and booked >= (c["capacity"] or 20):
        status = "waitlist"
        cursor.execute("SELECT COALESCE(MAX(waitlist_position),0)+1 AS p FROM class_bookings WHERE class_id=? AND status='waitlist'", (class_id,))
        wait_pos = cursor.fetchone()["p"]
    cursor.execute("INSERT INTO class_bookings(class_id,member_id,booking_date,status,waitlist_position,created_date) VALUES(?,?,?,?,?,?)",
                   (class_id, member_id, datetime.today().strftime("%Y-%m-%d"), status, wait_pos, datetime.today().strftime("%Y-%m-%d")))
    conn.commit()
    conn.close()
    flash("Booked." if status == "booked" else "Added to waitlist.", "success")
    return redirect("/classes")


@app.route("/cancel_booking/<int:id>")
@login_required("admin")
def cancel_booking(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT class_id FROM class_bookings WHERE id=?", (id,))
    row = cursor.fetchone()
    cursor.execute("UPDATE class_bookings SET status='cancelled' WHERE id=?", (id,))
    conn.commit()
    # promote first waitlisted
    if row:
        cursor.execute("SELECT id FROM class_bookings WHERE class_id=? AND status='waitlist' ORDER BY waitlist_position LIMIT 1", (row["class_id"],))
        nxt = cursor.fetchone()
        if nxt:
            cursor.execute("UPDATE class_bookings SET status='booked', waitlist_position=NULL WHERE id=?", (nxt["id"],))
            conn.commit()
    conn.close()
    flash("Booking cancelled.", "info")
    return redirect("/classes")


# ---- Waivers ----
@app.route("/waivers", methods=["GET", "POST"])
@login_required("admin")
def waivers():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        cursor.execute("INSERT INTO waivers(title,body,version,created_date) VALUES(?,?,1,?)",
                       (request.form.get("title"), request.form.get("body"), datetime.today().strftime("%Y-%m-%d")))
        conn.commit()
        flash("Waiver created.", "success")
        return redirect("/waivers")
    cursor.execute("SELECT w.*, (SELECT COUNT(*) FROM waiver_signatures s WHERE s.waiver_id=w.id) AS sig_count FROM waivers w ORDER BY w.id DESC")
    ws = cursor.fetchall()
    cursor.execute("SELECT id, name FROM members ORDER BY name")
    members = cursor.fetchall()
    conn.close()
    return render_template("waivers.html", waivers=ws, members=members)


@app.route("/sign_waiver/<int:waiver_id>", methods=["POST"])
@login_required("admin")
def sign_waiver(waiver_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO waiver_signatures(waiver_id,member_id,signed_date,ip_address) VALUES(?,?,?,?)",
                   (waiver_id, request.form.get("member_id"), datetime.today().strftime("%Y-%m-%d"), request.remote_addr))
    conn.commit()
    conn.close()
    log_action("sign_waiver", entity_type="waivers", entity_id=waiver_id)
    flash("Waiver signed.", "success")
    return redirect("/waivers")


# ---- Billing cycles / dunning ----
@app.route("/billing", methods=["GET", "POST"])
@login_required("admin")
def billing():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        # generate cycles for all active members for next month
        cursor.execute("SELECT id, fee_amount, expiry_date FROM members WHERE status='active'")
        for m in cursor.fetchall():
            cursor.execute("INSERT INTO billing_cycles(member_id,cycle_start,cycle_end,amount,status,created_date) VALUES(?,?,?,?,?,?)",
                           (m["id"], datetime.today().strftime("%Y-%m-%d"), m["expiry_date"], m["fee_amount"] or 0, "pending", datetime.today().strftime("%Y-%m-%d")))
        conn.commit()
        flash("Billing cycles generated.", "success")
        return redirect("/billing")
    cursor.execute("""SELECT b.*, m.name AS member_name FROM billing_cycles b JOIN members m ON b.member_id=m.id ORDER BY b.created_date DESC""")
    cycles = cursor.fetchall()
    conn.close()
    return render_template("billing.html", cycles=cycles)


@app.route("/billing_retry/<int:id>")
@login_required("admin")
def billing_retry(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE billing_cycles SET retry_count=retry_count+1, status='pending' WHERE id=?", (id,))
    conn.commit()
    conn.close()
    flash("Retry scheduled.", "info")
    return redirect("/billing")


@app.route("/billing_mark_paid/<int:id>")
@login_required("admin")
def billing_mark_paid(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE billing_cycles SET status='paid' WHERE id=?", (id,))
    conn.commit()
    conn.close()
    flash("Marked paid.", "success")
    return redirect("/billing")


# ---- Events ----
@app.route("/events", methods=["GET", "POST"])
@login_required("admin")
def events():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        cursor.execute("""INSERT INTO events(title,description,event_date,event_time,location,capacity,fee,status,created_date)
                          VALUES(?,?,?,?,?,?,?,?,?)""",
                      (request.form.get("title"), request.form.get("description"), request.form.get("event_date"),
                       request.form.get("event_time"), request.form.get("location"), int(request.form.get("capacity") or 50),
                       int(request.form.get("fee") or 0), "upcoming", datetime.today().strftime("%Y-%m-%d")))
        conn.commit()
        flash("Event created.", "success")
        return redirect("/events")
    cursor.execute("SELECT e.*, (SELECT COUNT(*) FROM event_registrations r WHERE r.event_id=e.id) AS reg_count FROM events e ORDER BY e.event_date")
    evs = cursor.fetchall()
    cursor.execute("SELECT id, name, phone FROM members ORDER BY name")
    members = cursor.fetchall()
    conn.close()
    return render_template("events.html", events=evs, members=members)


@app.route("/register_event/<int:event_id>", methods=["POST"])
@login_required("admin")
def register_event(event_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO event_registrations(event_id,member_id,attendee_name,attendee_phone,status,created_date) VALUES(?,?,?,?,?,?)",
                   (event_id, request.form.get("member_id") or None, request.form.get("attendee_name"),
                    request.form.get("attendee_phone"), "registered", datetime.today().strftime("%Y-%m-%d")))
    conn.commit()
    conn.close()
    flash("Registered.", "success")
    return redirect("/events")


# ---- Marketing campaigns ----
@app.route("/marketing", methods=["GET", "POST"])
@login_required("admin")
def marketing():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        cursor.execute("INSERT INTO marketing_campaigns(title,channel,message,audience,status,sent_count,created_date) VALUES(?,?,?,?,?,?,?)",
                       (request.form.get("title"), request.form.get("channel"), request.form.get("message"),
                        request.form.get("audience"), "draft", 0, datetime.today().strftime("%Y-%m-%d")))
        conn.commit()
        flash("Campaign saved as draft.", "success")
        return redirect("/marketing")
    cursor.execute("SELECT * FROM marketing_campaigns ORDER BY created_date DESC")
    campaigns = cursor.fetchall()
    conn.close()
    return render_template("marketing.html", campaigns=campaigns)


@app.route("/marketing_send/<int:id>")
@login_required("admin")
def marketing_send(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE marketing_campaigns SET status='sent', sent_count=(SELECT COUNT(*) FROM members) WHERE id=?", (id,))
    conn.commit()
    conn.close()
    flash("Campaign marked sent (demo: no real delivery).", "info")
    return redirect("/marketing")


# ---- Trainer profiles ----
@app.route("/trainer_profile/<int:trainer_id>", methods=["GET", "POST"])
@login_required("admin")
def trainer_profile(trainer_id):
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        cursor.execute("SELECT id FROM trainer_profiles WHERE trainer_id=?", (trainer_id,))
        existing = cursor.fetchone()
        if existing:
            cursor.execute("UPDATE trainer_profiles SET bio=?,specialties=?,years_experience=?,photo_url=? WHERE trainer_id=?",
                           (request.form.get("bio"), request.form.get("specialties"), int(request.form.get("years") or 0), request.form.get("photo_url"), trainer_id))
        else:
            cursor.execute("INSERT INTO trainer_profiles(trainer_id,bio,specialties,years_experience,photo_url) VALUES(?,?,?,?,?)",
                           (trainer_id, request.form.get("bio"), request.form.get("specialties"), int(request.form.get("years") or 0), request.form.get("photo_url")))
        conn.commit()
        flash("Profile saved.", "success")
        return redirect(f"/trainer_profile/{trainer_id}")
    cursor.execute("SELECT * FROM trainers WHERE id=?", (trainer_id,))
    trainer = cursor.fetchone()
    cursor.execute("SELECT * FROM trainer_profiles WHERE trainer_id=?", (trainer_id,))
    profile = cursor.fetchone()
    conn.close()
    return render_template("trainer_profile.html", trainer=trainer, profile=profile)


# ---- Analytics ----
@app.route("/analytics")
@login_required("admin")
def analytics():
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) AS n FROM members")
    total_members = cursor.fetchone()["n"]
    cursor.execute("SELECT COUNT(*) AS n FROM members WHERE status='active'")
    active_members = cursor.fetchone()["n"]
    cursor.execute("SELECT COUNT(*) AS n FROM members WHERE expiry_date < ?", (datetime.today().strftime("%Y-%m-%d"),))
    expired = cursor.fetchone()["n"]
    cursor.execute("SELECT COALESCE(SUM(amount),0) AS s FROM payments")
    total_rev = cursor.fetchone()["s"]
    cursor.execute("SELECT COUNT(*) AS n FROM class_bookings WHERE status='booked'")
    class_bookings = cursor.fetchone()["n"]
    cursor.execute("SELECT COUNT(*) AS n FROM event_registrations")
    event_regs = cursor.fetchone()["n"]
    cursor.execute("SELECT COUNT(*) AS n FROM waiver_signatures")
    waivers_signed = cursor.fetchone()["n"]
    cursor.execute("SELECT COUNT(*) AS n FROM billing_cycles WHERE status='pending'")
    pending_billing = cursor.fetchone()["n"]
    conn.close()
    return render_template("analytics.html", total_members=total_members, active_members=active_members,
                          expired=expired, total_rev=total_rev, class_bookings=class_bookings,
                          event_regs=event_regs, waivers_signed=waivers_signed, pending_billing=pending_billing)


# ---- Public pricing page ----
@app.route("/pricing")
def pricing():
    plans = [
        {"name": "Basic", "price": 999, "duration": "30 days", "features": ["Gym access", "Locker room", "1 trainer session"], "best": False},
        {"name": "Premium", "price": 2499, "duration": "90 days", "features": ["All Basic", "Unlimited classes", "4 trainer sessions", "Sauna"], "best": True},
        {"name": "Elite", "price": 4499, "duration": "180 days", "features": ["All Premium", "Personal trainer", "Nutrition plan", "Guest passes"], "best": False},
        {"name": "Annual", "price": 14999, "duration": "365 days", "features": ["All Elite", "Priority booking", "Freeze 30 days"], "best": False},
    ]
    return render_template("pricing.html", plans=plans)


@app.route("/renew_member/<int:id>", methods=["GET", "POST"])
@login_required("admin")
def renew_member(id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM members WHERE id=?", (id,))
    member = cursor.fetchone()
    if not member:
        conn.close()
        return redirect("/members")
    if request.method == "POST" and member:
        plan_name = request.form.get("plan_name", member["plan_name"])
        new_start_date = request.form.get("start_date", member["start_date"])
        fee_status = request.form.get("fee_status", member["fee_status"] or "paid")
        plan_duration = PLAN_DURATIONS.get(plan_name, member["plan_duration"] or 30)
        try:
            new_expiry_date = (datetime.strptime(new_start_date, "%Y-%m-%d") + timedelta(days=plan_duration)).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            conn.close()
            flash("Invalid renewal date.", "error")
            return redirect(f"/renew_member/{id}")
        cursor.execute("UPDATE members SET plan_name=?, plan_duration=?, start_date=?, expiry_date=?, fee_status=? WHERE id=?", (plan_name, plan_duration, new_start_date, new_expiry_date, fee_status, id))
        conn.commit()
        conn.close()
        log_action("renew_member", entity_type="members", entity_id=id, after={"plan": plan_name, "expiry": new_expiry_date})
        return redirect(f"/member/{id}")
    conn.close()
    return render_template("renew_member.html", member=member)

@app.route("/attendance")
@login_required("admin")
def attendance():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    day = request.args.get("date", today).strip() or today
    cursor.execute("SELECT a.*, m.name, m.member_code FROM attendance a JOIN members m ON a.member_id = m.id WHERE a.attendance_date=? ORDER BY check_in_time DESC, a.id DESC", (day,))
    attendance_records = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) FROM attendance WHERE attendance_date = ?", (today,))
    today_count = cursor.fetchone()[0]
    conn.close()
    return render_template("attendance.html", attendance_records=attendance_records, today=today, day=day, today_count=today_count)


@app.route("/record_attendance/<int:member_id>", methods=["GET", "POST"])
@login_required("admin")
def record_attendance(member_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM members WHERE id=?", (member_id,))
    member = cursor.fetchone()
    if not member:
        conn.close()
        return redirect("/members")
    if request.method == "POST":
        attendance_date = request.form.get("attendance_date", "").strip()
        check_in_time = request.form.get("check_in_time", "").strip()
        check_out_time = request.form.get("check_out_time", "").strip() or None
        if not attendance_date or not check_in_time:
            conn.close()
            flash("Please enter date and check-in time.", "error")
            return redirect(f"/record_attendance/{member_id}")
        cursor.execute("SELECT id FROM attendance WHERE member_id=? AND attendance_date=?", (member_id, attendance_date))
        existing = cursor.fetchone()
        if existing:
            cursor.execute("UPDATE attendance SET check_in_time=?, check_out_time=? WHERE id=?", (check_in_time, check_out_time or None, existing["id"]))
        else:
            cursor.execute("INSERT INTO attendance(member_id, attendance_date, check_in_time, check_out_time) VALUES(?, ?, ?, ?)", (member_id, attendance_date, check_in_time, check_out_time or None))
        conn.commit()
        conn.close()
        log_action("record_attendance", entity_type="attendance", entity_id=member_id, after={"date": attendance_date})
        return redirect("/attendance")
    conn.close()
    return render_template("record_attendance.html", member=member, today=datetime.today().strftime("%Y-%m-%d"))


@app.route("/checkout/<int:attendance_id>")
@login_required("admin")
def checkout(attendance_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE attendance SET check_out_time=? WHERE id=? AND check_out_time IS NULL", (datetime.now().strftime("%H:%M"), attendance_id))
    conn.commit()
    conn.close()
    return redirect("/attendance")


@app.route("/payments")
@login_required("admin")
def payments():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    cursor.execute("SELECT p.*, m.name FROM payments p JOIN members m ON p.member_id = m.id ORDER BY payment_date DESC, p.id DESC")
    payment_rows = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) FROM payments")
    payment_count = cursor.fetchone()[0] or 0
    cursor.execute("SELECT SUM(amount) FROM payments WHERE payment_date = ?", (today,))
    today_revenue = cursor.fetchone()[0] or 0
    week_start = (datetime.today() - timedelta(days=datetime.today().weekday())).strftime("%Y-%m-%d")
    cursor.execute("SELECT SUM(amount) FROM payments WHERE payment_date BETWEEN ? AND ?", (week_start, today))
    week_revenue = cursor.fetchone()[0] or 0
    start_of_month = datetime.today().replace(day=1).strftime("%Y-%m-%d")
    cursor.execute("SELECT SUM(amount) FROM payments WHERE payment_date BETWEEN ? AND ?", (start_of_month, today))
    month_revenue = cursor.fetchone()[0] or 0
    cursor.execute("SELECT SUM(amount) FROM payments")
    total_revenue = cursor.fetchone()[0] or 0
    # Daily revenue for last 7 days for chart
    daily_labels = []
    daily_values = []
    for i in range(6, -1, -1):
        d = (datetime.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        cursor.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE payment_date=?", (d,))
        daily_labels.append((datetime.today() - timedelta(days=i)).strftime("%d %b"))
        daily_values.append(cursor.fetchone()[0] or 0)
    conn.close()
    import json as _json
    return render_template("payments.html", payments=payment_rows, today=today, today_revenue=today_revenue, week_revenue=week_revenue, month_revenue=month_revenue, total_revenue=total_revenue, payment_count=payment_count, daily_labels=_json.dumps(daily_labels), daily_values=_json.dumps(daily_values))


@app.route("/record_payment/<int:member_id>", methods=["GET", "POST"])
@login_required("admin")
def record_payment(member_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM members WHERE id=?", (member_id,))
    member = cursor.fetchone()
    if not member:
        conn.close()
        return redirect("/members")
    if request.method == "POST":
        amount = request.form.get("amount", "").strip()
        payment_type = request.form.get("payment_type", "membership").strip() or "membership"
        payment_date = request.form.get("payment_date", "").strip()
        if not amount or not payment_date:
            conn.close()
            flash("Please enter amount and date.", "error")
            return redirect(f"/record_payment/{member_id}")
        try:
            amount_int = int(amount)
        except ValueError:
            conn.close()
            flash("Amount must be a number.", "error")
            return redirect(f"/record_payment/{member_id}")
        if amount_int <= 0:
            conn.close()
            flash("Amount must be more than zero.", "error")
            return redirect(f"/record_payment/{member_id}")
        cursor.execute("INSERT INTO payments(member_id, amount, payment_date, payment_type) VALUES(?, ?, ?, ?)", (member_id, amount_int, payment_date, payment_type))
        new_pid = cursor.lastrowid
        if amount_int > 0:
            cursor.execute("UPDATE members SET fee_status='paid' WHERE id=?", (member_id,))
        conn.commit()
        conn.close()
        log_action("record_payment", entity_type="payments", entity_id=new_pid, after={"member_id": member_id, "amount": amount_int})
        return redirect("/payments")
    conn.close()
    return render_template("record_payment.html", member=member, today=datetime.today().strftime("%Y-%m-%d"))


@app.route("/reminders")
@login_required("admin")
def reminders():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    tomorrow = (datetime.today() + timedelta(days=1)).strftime("%Y-%m-%d")
    next7 = (datetime.today() + timedelta(days=7)).strftime("%Y-%m-%d")
    cursor.execute("SELECT * FROM members WHERE expiry_date BETWEEN ? AND ? ORDER BY expiry_date ASC", (today, next7))
    expiry_this_week = cursor.fetchall()
    cursor.execute("SELECT * FROM members WHERE expiry_date = ?", (tomorrow,))
    expiry_tomorrow = cursor.fetchall()
    cursor.execute("SELECT rr.*, m.name, m.phone, m.plan_name, m.expiry_date FROM renewal_reminders rr JOIN members m ON rr.member_id = m.id WHERE rr.reminder_date = ? ORDER BY rr.reminder_date ASC", (today,))
    scheduled_reminders_today = cursor.fetchall()
    cursor.execute("SELECT rr.*, m.name, m.phone, m.plan_name, m.expiry_date FROM renewal_reminders rr JOIN members m ON rr.member_id = m.id WHERE rr.reminder_date > ? ORDER BY rr.reminder_date ASC", (today,))
    scheduled_reminders_future = cursor.fetchall()
    conn.close()
    return render_template("reminders.html", expiry_this_week=expiry_this_week, expiry_tomorrow=expiry_tomorrow, scheduled_reminders_today=scheduled_reminders_today, scheduled_reminders_future=scheduled_reminders_future, today=today, tomorrow=tomorrow)


@app.route("/auto_schedule/<message_type>")
@login_required("admin")
def auto_schedule(message_type):
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    tomorrow = (datetime.today() + timedelta(days=1)).strftime("%Y-%m-%d")
    next7 = (datetime.today() + timedelta(days=7)).strftime("%Y-%m-%d")
    if message_type == "expiry_1day":
        cursor.execute("SELECT * FROM members WHERE expiry_date = ?", (tomorrow,))
        members = cursor.fetchall()
    elif message_type == "expiry_week":
        cursor.execute("SELECT * FROM members WHERE expiry_date BETWEEN ? AND ?", (today, next7))
        members = cursor.fetchall()
    else:
        conn.close()
        return redirect(url_for("reminders"))
    for member in members:
        reminder_date = tomorrow if message_type == "expiry_1day" else member["expiry_date"]
        cursor.execute("SELECT COUNT(*) FROM renewal_reminders WHERE member_id = ? AND reminder_date = ? AND reminder_type = ?", (member["id"], reminder_date, message_type))
        if not cursor.fetchone()[0]:
            cursor.execute("INSERT INTO renewal_reminders(member_id, reminder_date, reminder_type, created_date) VALUES(?, ?, ?, ?)", (member["id"], reminder_date, message_type, today))
    conn.commit()
    conn.close()
    return redirect(url_for("reminders"))


@app.route("/delete_reminder/<int:reminder_id>")
@login_required("admin")
def delete_reminder(reminder_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM renewal_reminders WHERE id = ?", (reminder_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("reminders"))


@app.route("/set_renewal/<int:member_id>", methods=["GET", "POST"])
@login_required("admin")
def set_renewal(member_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM members WHERE id=?", (member_id,))
    member = cursor.fetchone()
    if not member:
        conn.close()
        return redirect("/members")
    if request.method == "POST" and member:
        reminder_date = request.form.get("reminder_date", "").strip()
        reminder_type = request.form.get("reminder_type", "followup").strip() or "followup"
        if not reminder_date:
            conn.close()
            flash("Please enter a reminder date.", "error")
            return redirect(f"/set_renewal/{member_id}")
        cursor.execute("INSERT INTO renewal_reminders(member_id, reminder_date, reminder_type, created_date) VALUES(?, ?, ?, ?)", (member_id, reminder_date, reminder_type, datetime.today().strftime("%Y-%m-%d")))
        conn.commit()
        conn.close()
        return redirect("/reminders")
    conn.close()
    return render_template("set_renewal.html", member=member, today=datetime.today().strftime("%Y-%m-%d"))


@app.route("/mark_reminder_sent/<int:reminder_id>")
@login_required("admin")
def mark_reminder_sent(reminder_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE renewal_reminders SET message_sent = 1 WHERE id=?", (reminder_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("reminders"))


@app.route("/whatsapp/<int:member_id>/<message_type>")
@login_required("admin")
def whatsapp(member_id, message_type):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM members WHERE id=?", (member_id,))
    member = cursor.fetchone()
    conn.close()
    if not member:
        return redirect(url_for("reminders"))
    return redirect(build_whatsapp_link(member["phone"], reminder_message(member, message_type)))

@app.route("/admin/customer_accounts", methods=["GET", "POST"])
@login_required("admin")
@owner_required
def customer_accounts():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        member_id = request.form.get("member_id") or None
        # The full name is optional. Use the linked member name, then the username.
        display_name = full_name
        if not display_name and member_id:
            cursor.execute("SELECT name FROM members WHERE id=?", (member_id,))
            linked = cursor.fetchone()
            display_name = linked["name"] if linked else ""
        display_name = display_name or username
        if len(password) < 4:
            flash("Password must be at least 4 characters.", "error")
        elif username and password:
            try:
                cursor.execute("INSERT INTO customer_users(username, password_hash, full_name, status, created_by_admin_id, created_date, member_id) VALUES(?, ?, ?, 'active', ?, ?, ?)", (username, generate_password_hash(password), display_name, session.get("user_id"), datetime.today().strftime("%Y-%m-%d"), member_id))
                new_uid = cursor.lastrowid
                conn.commit()
                log_action("create_customer_account", entity_type="customer_users", entity_id=new_uid, after={"username": username, "member_id": member_id})
                flash("Member account created successfully.", "success")
            except DB_INTEGRITY_ERRORS:
                flash("That member username already exists.", "error")
        else:
            flash("Fill in username and password.", "error")
    cursor.execute("SELECT cu.*, au.full_name AS admin_name, m.name AS member_name FROM customer_users cu LEFT JOIN admin_users au ON cu.created_by_admin_id = au.id LEFT JOIN members m ON cu.member_id = m.id ORDER BY cu.created_date DESC, cu.id DESC")
    customers = cursor.fetchall()
    cursor.execute("SELECT id, name, member_code FROM members WHERE expiry_date >= ? ORDER BY name", (datetime.today().strftime("%Y-%m-%d"),))
    members = cursor.fetchall()
    conn.close()
    return render_template("customer_accounts.html", customers=customers, members=members)


@app.route("/customer")
@login_required("customer")
def customer_portal():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    # A member sees only their own data, never other members' records.
    cursor.execute("SELECT member_id FROM customer_users WHERE id=?", (session.get("user_id"),))
    row = cursor.fetchone()
    member = None
    member_payments = []
    member_attendance = []
    slot = None
    slot_count = 0
    slot_checkins = 0
    my_checked_in = None
    if row and row["member_id"]:
        cursor.execute("SELECT m.*, t.name AS trainer_name FROM members m LEFT JOIN trainers t ON m.trainer_id = t.id WHERE m.id=?", (row["member_id"],))
        member = cursor.fetchone()
        cursor.execute("SELECT * FROM payments WHERE member_id=? ORDER BY payment_date DESC LIMIT 10", (row["member_id"],))
        member_payments = cursor.fetchall()
        cursor.execute("SELECT * FROM attendance WHERE member_id=? ORDER BY attendance_date DESC LIMIT 10", (row["member_id"],))
        member_attendance = cursor.fetchall()
        cursor.execute("SELECT * FROM attendance WHERE member_id=? AND attendance_date=?", (row["member_id"], today))
        my_checked_in = cursor.fetchone()
        if member and member["slot_id"]:
            cursor.execute("SELECT * FROM slots WHERE id=?", (member["slot_id"],))
            slot = cursor.fetchone()
            if slot:
                cursor.execute("SELECT COUNT(*) FROM members WHERE slot_id=?", (slot["id"],))
                slot_count = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM attendance a JOIN members m ON a.member_id=m.id WHERE m.slot_id=? AND a.attendance_date=?", (slot["id"], today))
                slot_checkins = cursor.fetchone()[0]
    conn.close()
    return render_template("customer_portal.html", today=today, my_checked_in=my_checked_in, member=member, member_payments=member_payments, member_attendance=member_attendance, slot=slot, slot_count=slot_count, slot_checkins=slot_checkins)


@app.route("/customer/scan", methods=["POST"])
@login_required("customer")
def customer_scan():
    raw_code = request.form.get("member_code", "").strip().upper()
    member_code = "".join(ch for ch in raw_code if ch.isalnum())
    if not member_code:
        flash("Enter or scan a valid member code.", "error")
        return redirect(url_for("customer_portal"))
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT member_id FROM customer_users WHERE id=?", (session.get("user_id"),))
    own = cursor.fetchone()
    if not own or not own["member_id"]:
        conn.close()
        flash("Your account is not linked to a member yet. Ask the gym desk.", "error")
        return redirect(url_for("customer_portal"))
    cursor.execute("SELECT * FROM members WHERE id=?", (own["member_id"],))
    member = cursor.fetchone()
    if not member:
        conn.close()
        flash("Member record not found.", "error")
        return redirect(url_for("customer_portal"))
    # A member may only check in with their own code.
    if (member["member_code"] or "").upper() != member_code:
        conn.close()
        flash("That is not your member code. You can only check in yourself.", "error")
        return redirect(url_for("customer_portal"))
    today = datetime.today().strftime("%Y-%m-%d")
    if member["expiry_date"] < today:
        conn.close()
        flash(f"{member['name']} has an expired membership.", "error")
        return redirect(url_for("customer_portal"))
    cursor.execute("SELECT id FROM attendance WHERE member_id=? AND attendance_date=?", (member["id"], today))
    if cursor.fetchone():
        conn.close()
        flash(f"{member['name']} is already checked in today.", "info")
        return redirect(url_for("customer_portal"))
    current_time = datetime.now().strftime("%H:%M")
    cursor.execute("INSERT INTO attendance(member_id, attendance_date, check_in_time, check_out_time) VALUES(?, ?, ?, ?)", (member["id"], today, current_time, None))
    conn.commit()
    conn.close()
    flash(f"Attendance marked for {member['name']} at {current_time}.", "success")
    return redirect(url_for("customer_portal"))


# ---- Time slots ----
@app.route("/slots", methods=["GET", "POST"])
@login_required("admin")
def slots():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        start_time = request.form.get("start_time", "").strip()
        end_time = request.form.get("end_time", "").strip()
        try:
            capacity = int(request.form.get("capacity") or 20)
        except ValueError:
            capacity = 20
        if not name or not start_time or not end_time:
            conn.close()
            flash("Fill slot name, start time, and end time.", "error")
            return redirect(url_for("slots"))
        cursor.execute("INSERT INTO slots(name,start_time,end_time,capacity,status,created_date) VALUES(?,?,?,?,?,?)",
                       (name, start_time, end_time, capacity, "active", datetime.today().strftime("%Y-%m-%d")))
        new_sid = cursor.lastrowid
        conn.commit()
        conn.close()
        log_action("create_slot", entity_type="slots", entity_id=new_sid, after={"name": name})
        flash("Slot created.", "success")
        return redirect(url_for("slots"))
    cursor.execute("SELECT s.*, (SELECT COUNT(*) FROM members m WHERE m.slot_id=s.id) AS member_count FROM slots s ORDER BY s.start_time")
    slot_rows = cursor.fetchall()
    cursor.execute("SELECT m.id, m.name, m.member_code, m.slot_id, s.name AS slot_name FROM members m LEFT JOIN slots s ON m.slot_id=s.id ORDER BY m.name")
    member_rows = cursor.fetchall()
    conn.close()
    return render_template("slots.html", slots=slot_rows, members=member_rows)


@app.route("/slots/assign", methods=["POST"])
@login_required("admin")
def assign_slot():
    member_id = request.form.get("member_id")
    slot_id = request.form.get("slot_id") or None
    if not member_id:
        flash("Pick a member.", "error")
        return redirect(url_for("slots"))
    conn = connect_db()
    cursor = conn.cursor()
    if slot_id:
        cursor.execute("SELECT capacity FROM slots WHERE id=?", (slot_id,))
        slot_row = cursor.fetchone()
        cursor.execute("SELECT COUNT(*) FROM members WHERE slot_id=?", (slot_id,))
        used = cursor.fetchone()[0]
        cursor.execute("SELECT slot_id FROM members WHERE id=?", (member_id,))
        current = cursor.fetchone()
        already_in_slot = current and str(current["slot_id"]) == str(slot_id)
        if slot_row and not already_in_slot and used >= (slot_row["capacity"] or 20):
            conn.close()
            flash("That slot is full. Choose another slot or raise its capacity.", "error")
            return redirect(url_for("slots"))
    cursor.execute("UPDATE members SET slot_id=? WHERE id=?", (slot_id, member_id))
    conn.commit()
    conn.close()
    log_action("assign_slot", entity_type="members", entity_id=member_id, after={"slot_id": slot_id})
    flash("Slot updated.", "success")
    return redirect(url_for("slots"))


@app.route("/slots/delete/<int:slot_id>", methods=["POST"])
@login_required("admin")
def delete_slot(slot_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE members SET slot_id=NULL WHERE slot_id=?", (slot_id,))
    cursor.execute("DELETE FROM slots WHERE id=?", (slot_id,))
    conn.commit()
    conn.close()
    log_action("delete_slot", entity_type="slots", entity_id=slot_id)
    flash("Slot deleted.", "info")
    return redirect(url_for("slots"))


@app.route("/audit_log")
@login_required("admin")
@owner_required
def audit_log_view():
    action_filter = request.args.get("action", "").strip()
    entity_filter = request.args.get("entity", "").strip()
    conn = connect_db()
    cursor = conn.cursor()
    query = "SELECT * FROM audit_log WHERE 1=1"
    params = []
    if action_filter:
        query += " AND action=?"
        params.append(action_filter)
    if entity_filter:
        query += " AND entity_type=?"
        params.append(entity_filter)
    query += " ORDER BY id DESC LIMIT 200"
    cursor.execute(query, tuple(params))
    logs = cursor.fetchall()
    cursor.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")
    actions = [r[0] for r in cursor.fetchall() if r[0]]
    cursor.execute("SELECT DISTINCT entity_type FROM audit_log WHERE entity_type IS NOT NULL ORDER BY entity_type")
    entities = [r[0] for r in cursor.fetchall() if r[0]]
    conn.close()
    return render_template("audit_log.html", logs=logs, actions=actions, entities=entities, action_filter=action_filter, entity_filter=entity_filter)


@app.route("/notifications")
@login_required("admin")
def notifications_view():
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM notifications WHERE user_id=? AND user_role='admin' ORDER BY id DESC LIMIT 100", (session.get("user_id"),))
    notes = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND user_role='admin' AND read_at IS NULL", (session.get("user_id"),))
    unread = cursor.fetchone()[0]
    conn.close()
    return render_template("notifications.html", notifications=notes, unread=unread)


@app.route("/notifications/read/<int:notification_id>")
@login_required("admin")
def notification_read(notification_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE notifications SET read_at=? WHERE id=? AND user_id=?", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), notification_id, session.get("user_id")))
    conn.commit()
    conn.close()
    return redirect(url_for("notifications_view"))


@app.route("/notifications/read_all")
@login_required("admin")
def notifications_read_all():
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE notifications SET read_at=? WHERE user_id=? AND user_role='admin' AND read_at IS NULL", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), session.get("user_id")))
    conn.commit()
    conn.close()
    return redirect(url_for("notifications_view"))


@app.route("/receipt/<int:payment_id>")
@login_required("admin")
def receipt(payment_id):
    conn = connect_db()
    cursor = conn.cursor()
    cursor.execute("SELECT p.*, m.name AS member_name, m.member_code, m.phone, m.plan_name FROM payments p JOIN members m ON p.member_id = m.id WHERE p.id=?", (payment_id,))
    payment = cursor.fetchone()
    conn.close()
    if not payment:
        return redirect("/payments")
    return render_template("receipt.html", payment=payment)


@app.route("/settings", methods=["GET", "POST"])
@login_required("admin")
def settings():
    conn = connect_db()
    cursor = conn.cursor()
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        if action == "change_password":
            current = request.form.get("current_password", "")
            newpw = request.form.get("new_password", "")
            if len(newpw) < 4:
                flash("New password must be at least 4 characters.", "error")
            else:
                cursor.execute("SELECT * FROM admin_users WHERE id=?", (session.get("user_id"),))
                me = cursor.fetchone()
                if me and check_password_hash(me["password_hash"], current):
                    cursor.execute("UPDATE admin_users SET password_hash=? WHERE id=?", (generate_password_hash(newpw), session.get("user_id")))
                    conn.commit()
                    flash("Password updated.", "success")
                else:
                    flash("Current password is incorrect.", "error")
        elif action == "create_admin" and session.get("admin_role") == "owner":
            full_name = request.form.get("full_name", "").strip()
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            role = request.form.get("role", "staff").strip() or "staff"
            if full_name and username and len(password) >= 4:
                try:
                    cursor.execute("INSERT INTO admin_users(username, password_hash, full_name, admin_role, created_date) VALUES(?, ?, ?, ?, ?)", (username, generate_password_hash(password), full_name, role, datetime.today().strftime("%Y-%m-%d")))
                    conn.commit()
                    flash("Admin user created.", "success")
                except DB_INTEGRITY_ERRORS:
                    flash("Username already exists.", "error")
            else:
                flash("Fill all fields; password min 4 chars.", "error")
    cursor.execute("SELECT id, username, full_name, admin_role, created_date FROM admin_users ORDER BY id")
    admins = cursor.fetchall()
    conn.close()
    return render_template("settings.html", admins=admins)


@app.route("/reports")
@login_required("admin")
def reports():
    conn = connect_db()
    cursor = conn.cursor()
    today = datetime.today().strftime("%Y-%m-%d")
    # revenue by month (last 6)
    months = []
    rev_by_month = []
    for i in range(5, -1, -1):
        d = (datetime.today().replace(day=1) - timedelta(days=i*28)).replace(day=1)
        # compute month start/end properly
        start = d.replace(day=1)
        if start.month == 12:
            end = start.replace(year=start.year+1, month=1, day=1) - timedelta(days=1)
        else:
            end = start.replace(month=start.month+1, day=1) - timedelta(days=1)
        cursor.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE payment_date BETWEEN ? AND ?", (start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")))
        months.append(start.strftime("%b %Y"))
        rev_by_month.append(cursor.fetchone()[0] or 0)
    # plan distribution
    cursor.execute("SELECT plan_name, COUNT(*) FROM members GROUP BY plan_name ORDER BY COUNT(*) DESC")
    plan_dist = cursor.fetchall()
    # fee status counts
    cursor.execute("SELECT fee_status, COUNT(*) FROM members GROUP BY fee_status")
    fee_dist = cursor.fetchall()
    # attendance last 7 days total
    week_start = (datetime.today() - timedelta(days=6)).strftime("%Y-%m-%d")
    cursor.execute("SELECT COUNT(*) FROM attendance WHERE attendance_date BETWEEN ? AND ?", (week_start, today))
    week_attendance = cursor.fetchone()[0] or 0
    # total revenue
    cursor.execute("SELECT COALESCE(SUM(amount),0) FROM payments")
    total_revenue = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM members")
    total_members = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM members WHERE expiry_date >= ?", (today,))
    active_members = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM inquiries")
    total_leads = cursor.fetchone()[0] or 0
    conn.close()
    import json as _json
    return render_template("reports.html", months=_json.dumps(months), rev_by_month=_json.dumps(rev_by_month), plan_dist=plan_dist, fee_dist=fee_dist, week_attendance=week_attendance, total_revenue=total_revenue, total_members=total_members, active_members=active_members, total_leads=total_leads)


@app.route("/import/members", methods=["GET", "POST"])
@login_required("admin")
@owner_required
def import_members():
    if request.method == "POST":
        file = request.files.get("file")
        if not file:
            flash("No file uploaded.", "error")
            return redirect("/import/members")
        import csv, io
        try:
            text = file.read().decode("utf-8-sig")
        except Exception:
            flash("Could not read file.", "error")
            return redirect("/import/members")
        reader = csv.DictReader(io.StringIO(text))
        conn = connect_db()
        cursor = conn.cursor()
        count = 0
        for row in reader:
            name = (row.get("name") or "").strip()
            phone = (row.get("phone") or "").strip()
            plan = (row.get("plan_name") or row.get("plan") or "Basic (1 month)").strip()
            start = (row.get("start_date") or datetime.today().strftime("%Y-%m-%d")).strip()
            if not name or not phone:
                continue
            try:
                fee = int(row.get("fee_amount") or 0)
            except ValueError:
                fee = 0
            create_member(cursor, name, phone, plan, start, row.get("fee_status") or "paid", None, fee)
            count += 1
        conn.commit()
        conn.close()
        log_action("import_members", entity_type="members", after={"count": count})
        flash(f"Imported {count} members.", "success")
        return redirect("/members")
    return render_template("import_members.html")


@app.route("/export/<entity>")
@login_required("admin")
@owner_required
def export_data(entity):
    import csv
    import io
    conn = connect_db()
    cursor = conn.cursor()
    if entity == "members":
        cursor.execute("SELECT m.*, t.name AS trainer_name FROM members m LEFT JOIN trainers t ON m.trainer_id = t.id ORDER BY m.id")
        rows = cursor.fetchall()
        columns = ["id", "member_code", "name", "phone", "plan_name", "plan_duration", "start_date", "expiry_date", "fee_status", "trainer_name", "created_date"]
    elif entity == "inquiries":
        cursor.execute("SELECT * FROM inquiries ORDER BY id")
        rows = cursor.fetchall()
        columns = ["id", "name", "phone", "plan_interest", "expected_join_date", "status", "created_date", "notes"]
    elif entity == "payments":
        cursor.execute("SELECT p.*, m.name AS member_name, m.member_code FROM payments p JOIN members m ON p.member_id = m.id ORDER BY p.id")
        rows = cursor.fetchall()
        columns = ["id", "member_id", "member_code", "member_name", "amount", "payment_date", "payment_type"]
    elif entity == "attendance":
        cursor.execute("SELECT a.*, m.name AS member_name, m.member_code FROM attendance a JOIN members m ON a.member_id = m.id ORDER BY a.id")
        rows = cursor.fetchall()
        columns = ["id", "member_id", "member_code", "member_name", "attendance_date", "check_in_time", "check_out_time"]
    else:
        conn.close()
        flash("Unknown export type.", "error")
        return redirect(url_for("dashboard"))
    conn.close()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([row[c] if c in row.keys() else "" for c in columns])
    from flask import Response
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={entity}_export.csv"})


@app.errorhandler(404)
def not_found(_e):
    return render_template("error.html", code=404, title="Page not found", message="The page you are looking for does not exist or has moved."), 404

@app.errorhandler(500)
def server_error(_e):
    return render_template("error.html", code=500, title="Something went wrong", message="An unexpected error occurred. Please try again."), 500

initialize_database()

# Show which database this process uses. Render logs then show if a cloud
# database is missing, because accounts saved on the local file vanish on restart.
if USE_POSTGRES:
    print("[startup] Database: cloud Postgres. Data is kept between restarts.")
else:
    print(f"[startup] Database: local SQLite file {database_path()}. Data is lost when the server restarts.")


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", 5000)), debug=False)
