"""
CivicVoice - Citizen Reporting and Accountability Platform
==========================================================

A Flask + MySQL web application that lets citizens report problems in their
county, sub-county or village (broken roads, water shortages, insecurity,
corruption, health issues, waste, power outages, child protection, ...) to the
responsible authorities, track progress with a tracking code, and give
feedback once the issue is resolved.

Roles
-----
* citizen   - registers, files reports, follows/upvotes, comments, rates results
* authority - officer assigned to a county and/or department; works a queue
* admin     - manages users, departments, categories, counties, announcements,
              emergency contacts, moderation, audit log and site settings

Guests (not logged in) may also file a report and receive a tracking code.

Run:  python app.py        (creates the database, tables and seed data)
"""
import csv
import io
import json
import logging
import math
import os
import re
import secrets
import string
import time
import uuid
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import urljoin, urlparse

import pymysql
import pymysql.cursors
from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, send_from_directory, session,
                   url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


# ---------------------------------------------------------------------------
# PART 1 - configuration, constants, database layer and helpers
# ---------------------------------------------------------------------------
class Config:
    """Application configuration; every value can be overridden by env vars."""

    SECRET_KEY = os.environ.get("SECRET_KEY", "change-this-secret-key-before-production")
    DB_HOST = os.environ.get("DB_HOST", "localhost")
    DB_PORT = int(os.environ.get("DB_PORT", "3306"))
    DB_USER = os.environ.get("DB_USER", "root")
    DB_PASSWORD = os.environ.get("DB_PASSWORD", "")
    DB_NAME = os.environ.get("DB_NAME", "civicvoice")
    UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")
    MAX_CONTENT_LENGTH = 25 * 1024 * 1024
    MAX_FILES_PER_REPORT = 5
    MAX_FILE_BYTES = 5 * 1024 * 1024
    ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
    PER_PAGE = 12
    MAX_REPORTS_PER_IP_PER_HOUR = 6
    MAX_FAILED_LOGINS = 5
    LOCKOUT_MINUTES = 15
    SHOW_RESET_LINK = os.environ.get("SHOW_RESET_LINK", "1") == "1"
    SEED_DEMO_USERS = os.environ.get("SEED_DEMO_USERS", "1") == "1"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(days=14)


app = Flask(__name__)
app.config.from_object(Config)
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("civicvoice")

STATUSES = [
    ("submitted", "Submitted"),
    ("under_review", "Under review"),
    ("assigned", "Assigned"),
    ("in_progress", "In progress"),
    ("resolved", "Resolved"),
    ("rejected", "Rejected"),
    ("closed", "Closed"),
]
STATUS_LABELS = dict(STATUSES)
OPEN_STATUSES = ("submitted", "under_review", "assigned", "in_progress")
SEVERITIES = [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("critical", "Critical")]
SEVERITY_LABELS = dict(SEVERITIES)
PRIORITIES = [("normal", "Normal"), ("high", "High"), ("urgent", "Urgent")]
ROLES = [("citizen", "Citizen"), ("authority", "Authority officer"), ("admin", "Administrator")]
ROLE_LABELS = dict(ROLES)

# Which status changes an officer may make from each state.
TRANSITIONS = {
    "submitted": ["under_review", "assigned", "in_progress", "resolved", "rejected"],
    "under_review": ["assigned", "in_progress", "resolved", "rejected"],
    "assigned": ["under_review", "in_progress", "resolved", "rejected"],
    "in_progress": ["assigned", "under_review", "resolved", "rejected"],
    "resolved": ["in_progress", "closed"],
    "rejected": ["under_review"],
    "closed": ["in_progress"],
}

REPORT_SELECT = """
    SELECT r.*, c.name AS category_name, c.icon AS category_icon,
           d.name AS department_name, co.name AS county_name,
           u.full_name AS reporter_user_name, a.full_name AS assignee_name
    FROM reports r
    LEFT JOIN categories c ON c.id = r.category_id
    LEFT JOIN departments d ON d.id = r.department_id
    LEFT JOIN counties co ON co.id = r.county_id
    LEFT JOIN users u ON u.id = r.user_id
    LEFT JOIN users a ON a.id = r.assigned_to
"""

SORT_OPTIONS = {
    "recent": "r.created_at DESC",
    "oldest": "r.created_at ASC",
    "popular": "r.upvotes DESC, r.created_at DESC",
    "severity": "FIELD(r.severity,'critical','high','medium','low'), r.created_at DESC",
    "due": "(r.due_at IS NULL), r.due_at ASC",
    "updated": "r.updated_at DESC",
}


# ---------------------------------------------------------------------------
# Database helpers (PyMySQL, one connection per request)
# ---------------------------------------------------------------------------
def db_connect(with_db=True):
    """Open a new MySQL connection."""
    cfg = app.config
    return pymysql.connect(
        host=cfg["DB_HOST"],
        port=cfg["DB_PORT"],
        user=cfg["DB_USER"],
        password=cfg["DB_PASSWORD"],
        database=cfg["DB_NAME"] if with_db else None,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def get_db():
    if "db" not in g:
        g.db = db_connect()
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def query(sql, args=None, one=False):
    """Run a SELECT; return a list of dict rows, or one row when one=True."""
    cur = get_db().cursor()
    cur.execute(sql, args)
    rows = cur.fetchall()
    cur.close()
    if one:
        return rows[0] if rows else None
    return list(rows)


def execute(sql, args=None):
    """Run INSERT/UPDATE/DELETE and return lastrowid."""
    cur = get_db().cursor()
    cur.execute(sql, args)
    last_id = cur.lastrowid
    cur.close()
    return last_id


def scalar(sql, args=None, default=0):
    row = query(sql, args, one=True)
    if not row:
        return default
    value = list(row.values())[0]
    return default if value is None else value


def paginate(count_sql, select_sql, args, page, per_page=None):
    """Return a dict with items and pagination metadata."""
    per_page = per_page or app.config["PER_PAGE"]
    args = list(args or [])
    total = scalar(count_sql, args) or 0
    pages = max(1, math.ceil(total / per_page))
    page = min(max(1, page), pages)
    items = query(select_sql + " LIMIT %s OFFSET %s", args + [per_page, (page - 1) * per_page])
    return {"items": items, "page": page, "pages": pages, "total": total, "per_page": per_page}


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------
def now():
    return datetime.now()


def clean_text(value, max_len=255, multiline=False):
    """Trim, normalise whitespace, strip control characters and cap length."""
    if value is None:
        return ""
    value = str(value).replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    if multiline:
        value = re.sub(r"\n{3,}", "\n\n", value)
    else:
        value = re.sub(r"\s+", " ", value)
    return value.strip()[:max_len]


def parse_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_float(value, default=None):
    try:
        if value in (None, ""):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def is_valid_email(email):
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$", email or ""))


def is_valid_phone(phone):
    return bool(re.match(r"^\+?[0-9][0-9 \-]{6,18}$", phone or ""))


def check_password_strength(password):
    """Return an error string, or None when the password is acceptable."""
    if len(password or "") < 8:
        return "Password must be at least 8 characters long."
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        return "Password must contain both letters and numbers."
    return None


def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:45]
    return (request.remote_addr or "0.0.0.0")[:45]


def is_safe_url(target):
    if not target:
        return False
    ref = urlparse(request.host_url)
    test = urlparse(urljoin(request.host_url, target))
    return test.scheme in ("http", "https") and ref.netloc == test.netloc


def generate_tracking_code():
    """Human friendly unique tracking code, e.g. CV-7K3M9QXA."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        code = "CV-" + "".join(secrets.choice(alphabet) for _ in range(8))
        if not query("SELECT id FROM reports WHERE tracking_code=%s", (code,), one=True):
            return code


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in app.config["ALLOWED_EXTENSIONS"]


IMAGE_SIGNATURES = {
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"GIF87a": "image/gif",
    b"GIF89a": "image/gif",
    b"RIFF": "image/webp",
}


def sniff_image(head):
    """Return the mime type if the leading bytes look like an allowed image."""
    for signature, mime in IMAGE_SIGNATURES.items():
        if head.startswith(signature):
            return mime
    return None


def save_uploads(files, report_id, user_id, kind="evidence"):
    """Validate and store uploaded images. Returns (saved_count, error_list)."""
    saved, errors = 0, []
    existing = scalar("SELECT COUNT(*) FROM report_media WHERE report_id=%s", (report_id,))
    for f in files:
        if not f or not f.filename:
            continue
        if existing + saved >= app.config["MAX_FILES_PER_REPORT"] and kind == "evidence":
            errors.append("Only %d images allowed per report." % app.config["MAX_FILES_PER_REPORT"])
            break
        if not allowed_file(f.filename):
            errors.append("%s: only PNG, JPG, GIF or WEBP images are allowed." % f.filename)
            continue
        data = f.read()
        if len(data) > app.config["MAX_FILE_BYTES"]:
            errors.append("%s is larger than 5 MB." % f.filename)
            continue
        mime = sniff_image(data[:12])
        if not mime:
            errors.append("%s is not a valid image." % f.filename)
            continue
        ext = f.filename.rsplit(".", 1)[1].lower()
        stored = "%s.%s" % (uuid.uuid4().hex, ext)
        with open(os.path.join(app.config["UPLOAD_FOLDER"], stored), "wb") as out:
            out.write(data)
        execute(
            "INSERT INTO report_media (report_id, filename, original_name, mime, size, kind, uploaded_by)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (report_id, stored, clean_text(f.filename, 200), mime, len(data), kind, user_id),
        )
        saved += 1
    return saved, errors


def get_settings():
    if "_settings" not in g:
        g._settings = {row["key_name"]: row["value"] for row in query("SELECT key_name, value FROM settings")}
    return g._settings


def get_setting(key, default=""):
    return get_settings().get(key, default)


def set_setting(key, value):
    execute(
        "INSERT INTO settings (key_name, value) VALUES (%s,%s)"
        " ON DUPLICATE KEY UPDATE value=VALUES(value)",
        (key, value),
    )
    g.pop("_settings", None)


# ---------------------------------------------------------------------------
# Notifications and audit trail
# ---------------------------------------------------------------------------
def notify(user_id, title, body="", link=""):
    if not user_id:
        return
    execute(
        "INSERT INTO notifications (user_id, title, body, link) VALUES (%s,%s,%s,%s)",
        (user_id, clean_text(title, 200), clean_text(body, 500), clean_text(link, 255)),
    )


def notify_many(user_ids, title, body="", link="", skip=None):
    for uid in set(user_ids):
        if uid and uid != skip:
            notify(uid, title, body, link)


def notify_report_audience(report, title, body, skip=None):
    """Notify the reporter and everyone following the report."""
    link = url_for("report_detail", report_id=report["id"])
    ids = [r["user_id"] for r in query("SELECT user_id FROM report_follows WHERE report_id=%s", (report["id"],))]
    if report.get("user_id"):
        ids.append(report["user_id"])
    notify_many(ids, title, body, link, skip=skip)


def audit(action, entity="", entity_id=None, details=""):
    uid = g.user["id"] if getattr(g, "user", None) else None
    execute(
        "INSERT INTO audit_log (user_id, action, entity, entity_id, details, ip) VALUES (%s,%s,%s,%s,%s,%s)",
        (uid, action, entity, entity_id, clean_text(details, 500), client_ip()),
    )


def add_report_update(report_id, user_id, old_status, new_status, message, internal=False):
    return execute(
        "INSERT INTO report_updates (report_id, user_id, old_status, new_status, message, is_internal)"
        " VALUES (%s,%s,%s,%s,%s,%s)",
        (report_id, user_id, old_status, new_status, clean_text(message, 2000, True), 1 if internal else 0),
    )


# ---------------------------------------------------------------------------
# Request lifecycle: current user, CSRF, security headers
# ---------------------------------------------------------------------------
@app.before_request
def load_user_and_check_csrf():
    g.user = None
    uid = session.get("uid")
    if uid:
        try:
            user = query(
                "SELECT id, full_name, email, phone, role, county_id, department_id, is_active"
                " FROM users WHERE id=%s", (uid,), one=True)
        except pymysql.MySQLError:
            log.exception("Could not load user")
            user = None
        if user and user["is_active"]:
            g.user = user
        else:
            session.clear()
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(24)
    if request.method == "POST":
        sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
        if not secrets.compare_digest(session.get("csrf", ""), sent or ""):
            abort(400, "Security token missing or invalid. Please reload the page and try again.")


@app.after_request
def set_security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.user:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapper


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not g.user:
                flash("Please log in to continue.", "warning")
                return redirect(url_for("login", next=request.full_path.rstrip("?")))
            if g.user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# Template helpers
# ---------------------------------------------------------------------------
@app.context_processor
def inject_globals():
    unread = 0
    if g.get("user"):
        unread = scalar("SELECT COUNT(*) FROM notifications WHERE user_id=%s AND is_read=0", (g.user["id"],))
    return {
        "current_user": g.get("user"),
        "csrf_token": session.get("csrf", ""),
        "unread_count": unread,
        "STATUSES": STATUSES,
        "STATUS_LABELS": STATUS_LABELS,
        "SEVERITIES": SEVERITIES,
        "SEVERITY_LABELS": SEVERITY_LABELS,
        "PRIORITIES": PRIORITIES,
        "ROLE_LABELS": ROLE_LABELS,
        "site_name": get_setting("site_name", "CivicVoice"),
        "site_tagline": get_setting("site_tagline", "Report it. Track it. Get it fixed."),
        "contact_email": get_setting("contact_email", ""),
        "footer_note": get_setting("footer_note", ""),
        "now": now(),
    }


@app.template_filter("timeago")
def timeago(value):
    if not value:
        return "-"
    seconds = int((now() - value).total_seconds())
    if seconds < 0:
        return "just now"
    if seconds < 60:
        return "just now"
    for unit, size in (("year", 31536000), ("month", 2592000), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return "%d %s%s ago" % (n, unit, "" if n == 1 else "s")
    return "just now"


@app.template_filter("dt")
def format_dt(value, fmt="%d %b %Y, %H:%M"):
    return value.strftime(fmt) if value else "-"


@app.template_filter("nl2br")
def nl2br(value):
    from markupsafe import Markup, escape
    return Markup("<br>".join(str(escape(value or "")).split("\n")))


@app.template_filter("filesize")
def filesize(value):
    value = value or 0
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return "%d %s" % (value, unit)
        value /= 1024.0
    return "%.1f GB" % value


@app.template_global()
def url_with(**kwargs):
    """Rebuild the current URL with some query args replaced (for pagination/filters)."""
    args = request.args.to_dict(flat=True)
    args.update(kwargs)
    args = {k: v for k, v in args.items() if v not in (None, "")}
    values = dict(request.view_args or {})
    values.update(args)
    return url_for(request.endpoint, **values)


# ---------------------------------------------------------------------------
# Scoping and filtering of reports
# ---------------------------------------------------------------------------
def scope_clause(user):
    """SQL fragment limiting which reports an officer may see."""
    if user["role"] == "admin":
        return "1=1", []
    clauses, args = ["1=1"], []
    if user.get("county_id"):
        clauses.append("r.county_id=%s")
        args.append(user["county_id"])
    if user.get("department_id"):
        clauses.append("r.department_id=%s")
        args.append(user["department_id"])
    return " AND ".join(clauses), args


def can_manage_report(user, report):
    if not user:
        return False
    if user["role"] == "admin":
        return True
    if user["role"] != "authority":
        return False
    if user.get("county_id") and report["county_id"] != user["county_id"]:
        return False
    if user.get("department_id") and report["department_id"] != user["department_id"]:
        return False
    return True


def can_view_report(user, report):
    if report.get("is_hidden") and not (user and user["role"] == "admin"):
        return False
    if user and (user["role"] == "admin" or report.get("user_id") == user["id"]):
        return True
    if user and can_manage_report(user, report):
        return True
    return bool(report["is_public"]) and report["status"] != "rejected"


def build_report_filters(params, base_where="1=1", base_args=None, me=None):
    """Translate request args into a WHERE clause for the reports table."""
    where, args = [base_where], list(base_args or [])
    q = clean_text(params.get("q"), 100)
    if q:
        like = "%" + q + "%"
        where.append("(r.title LIKE %s OR r.description LIKE %s OR r.village LIKE %s"
                     " OR r.location_text LIKE %s OR r.tracking_code LIKE %s)")
        args += [like, like, like, like, like]
    for field, column in (("county", "r.county_id"), ("category", "r.category_id"),
                          ("department", "r.department_id")):
        val = parse_int(params.get(field))
        if val:
            where.append(column + "=%s")
            args.append(val)
    status = params.get("status")
    if status == "open":
        where.append("r.status IN ('submitted','under_review','assigned','in_progress')")
    elif status in STATUS_LABELS:
        where.append("r.status=%s")
        args.append(status)
    if params.get("severity") in SEVERITY_LABELS:
        where.append("r.severity=%s")
        args.append(params["severity"])
    if params.get("priority") in dict(PRIORITIES):
        where.append("r.priority=%s")
        args.append(params["priority"])
    village = clean_text(params.get("village"), 100)
    if village:
        where.append("r.village LIKE %s")
        args.append("%" + village + "%")
    assigned = params.get("assigned")
    if assigned == "me" and me:
        where.append("r.assigned_to=%s")
        args.append(me["id"])
    elif assigned == "none":
        where.append("r.assigned_to IS NULL")
    if params.get("overdue") == "1":
        where.append("r.due_at < NOW() AND r.status IN ('submitted','under_review','assigned','in_progress')")
    if params.get("emergency") == "1":
        where.append("r.is_emergency=1")
    for field, op in (("date_from", ">="), ("date_to", "<=")):
        raw = params.get(field)
        if raw and re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
            where.append("DATE(r.created_at) %s %%s" % op)
            args.append(raw)
    return " AND ".join(where), args


def order_clause(params, default="recent"):
    return SORT_OPTIONS.get(params.get("sort"), SORT_OPTIONS[default])


def lookup_lists():
    """Common dropdown data used by many forms."""
    return {
        "counties": query("SELECT id, name FROM counties ORDER BY name"),
        "categories": query("SELECT id, name, icon FROM categories WHERE is_active=1 ORDER BY name"),
        "departments": query("SELECT id, name FROM departments ORDER BY name"),
    }


# ---------------------------------------------------------------------------
# PART 2 - database bootstrap and seed data
# ---------------------------------------------------------------------------
SEED_COUNTIES = [
    "Nairobi", "Mombasa", "Kisumu", "Nakuru", "Kiambu", "Machakos", "Kajiado", "Uasin Gishu",
    "Kakamega", "Bungoma", "Meru", "Nyeri", "Kisii", "Kilifi", "Garissa", "Turkana",
]

SEED_DEPARTMENTS = [
    ("Roads and Public Works", "Roads, bridges, drainage and street lighting"),
    ("Water and Sanitation", "Water supply, boreholes, sewer and sanitation"),
    ("Health Services", "Clinics, hospitals, disease outbreaks, medicine supply"),
    ("Security and Policing", "Crime, insecurity, local administration (chiefs)"),
    ("Environment and Waste", "Garbage, pollution, illegal dumping, deforestation"),
    ("Education", "Schools, bursaries, teachers, school infrastructure"),
    ("Energy and Power", "Electricity outages, faulty transformers, illegal connections"),
    ("Agriculture and Livestock", "Extension services, pests, livestock disease, markets"),
    ("Social Services and Child Protection", "Child welfare, gender violence, elderly and disability support"),
    ("Ethics and Anti-Corruption", "Bribery, misuse of public funds, abuse of office"),
    ("Lands and Housing", "Land disputes, illegal structures, planning"),
]

# (name, icon, department name, sla hours, emergency)
SEED_CATEGORIES = [
    ("Road damage / potholes", "🛣️", "Roads and Public Works", 120, 0),
    ("Street lights", "💡", "Roads and Public Works", 96, 0),
    ("Water shortage / burst pipe", "🚰", "Water and Sanitation", 48, 0),
    ("Sewage and sanitation", "🚽", "Water and Sanitation", 72, 0),
    ("Health facility problem", "🏥", "Health Services", 48, 0),
    ("Disease outbreak", "🦠", "Health Services", 12, 1),
    ("Crime / insecurity", "🚨", "Security and Policing", 12, 1),
    ("Garbage / illegal dumping", "🗑️", "Environment and Waste", 72, 0),
    ("Pollution", "🏭", "Environment and Waste", 96, 0),
    ("School issue", "🏫", "Education", 120, 0),
    ("Power outage / faulty transformer", "⚡", "Energy and Power", 48, 0),
    ("Crop / livestock disease", "🐄", "Agriculture and Livestock", 72, 0),
    ("Child abuse / gender violence", "🧒", "Social Services and Child Protection", 6, 1),
    ("Corruption / bribery", "⚖️", "Ethics and Anti-Corruption", 168, 0),
    ("Land dispute / illegal construction", "🏗️", "Lands and Housing", 168, 0),
    ("Flood / fire / disaster", "🌊", "Security and Policing", 6, 1),
    ("Other", "📌", None, 96, 0),
]

SEED_CONTACTS = [
    ("Police / general emergency", "999", "Police, fire and ambulance emergencies"),
    ("Emergency (mobile)", "112", "Works on all mobile networks"),
    ("Childline Kenya", "116", "Free child helpline, 24 hours"),
    ("Gender violence helpline", "1195", "Free GBV helpline"),
    ("Kenya Red Cross", "1199", "Disaster and emergency response"),
]

DEFAULT_SETTINGS = {
    "site_name": "CivicVoice",
    "site_tagline": "Report it. Track it. Get it fixed.",
    "allow_guest_reports": "1",
    "allow_registration": "1",
    "contact_email": "support@civicvoice.local",
    "last_escalation_run": "0",
    "escalate_after_hours": "24",
    "footer_note": "Reports are routed to the responsible county office. In an emergency call 999 or 112.",
}


def run_schema(cur):
    """Execute every statement of schema.sql."""
    path = os.path.join(BASE_DIR, "schema.sql")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    text = re.sub(r"^\s*--.*$", "", text, flags=re.M)
    for statement in text.split(";"):
        statement = statement.strip()
        if statement:
            cur.execute(statement)


def seed_data(cur):
    cur.execute("SELECT COUNT(*) AS n FROM counties")
    if cur.fetchone()["n"] == 0:
        for name in SEED_COUNTIES:
            cur.execute("INSERT INTO counties (name) VALUES (%s)", (name,))
    cur.execute("SELECT COUNT(*) AS n FROM departments")
    if cur.fetchone()["n"] == 0:
        for name, desc in SEED_DEPARTMENTS:
            cur.execute("INSERT INTO departments (name, description) VALUES (%s,%s)", (name, desc))
    cur.execute("SELECT COUNT(*) AS n FROM categories")
    if cur.fetchone()["n"] == 0:
        for name, icon, dept, sla, emergency in SEED_CATEGORIES:
            dept_id = None
            if dept:
                cur.execute("SELECT id FROM departments WHERE name=%s", (dept,))
                row = cur.fetchone()
                dept_id = row["id"] if row else None
            cur.execute(
                "INSERT INTO categories (name, icon, default_department_id, sla_hours, is_emergency)"
                " VALUES (%s,%s,%s,%s,%s)", (name, icon, dept_id, sla, emergency))
    cur.execute("SELECT COUNT(*) AS n FROM emergency_contacts")
    if cur.fetchone()["n"] == 0:
        for i, (name, phone, desc) in enumerate(SEED_CONTACTS):
            cur.execute("INSERT INTO emergency_contacts (name, phone, description, sort_order) VALUES (%s,%s,%s,%s)",
                        (name, phone, desc, i))
    for key, value in DEFAULT_SETTINGS.items():
        cur.execute("INSERT IGNORE INTO settings (key_name, value) VALUES (%s,%s)", (key, value))
    if app.config["SEED_DEMO_USERS"]:
        cur.execute("SELECT COUNT(*) AS n FROM users")
        if cur.fetchone()["n"] == 0:
            cur.execute("SELECT id FROM counties WHERE name='Nairobi'")
            nairobi = cur.fetchone()["id"]
            cur.execute("SELECT id FROM departments WHERE name='Roads and Public Works'")
            roads = cur.fetchone()["id"]
            demo = [
                ("Site Administrator", "kimeuemmanuel215@gmail.com", "0794114031", "Admin@1234", "admin", None, None),
               
            ]
            for full_name, email, phone, pw, role, county, dept in demo:
                cur.execute(
                    "INSERT INTO users (full_name,email,phone,password_hash,role,county_id,department_id)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (full_name, email, phone, generate_password_hash(pw), role, county, dept))


def init_db():
    """Create the database, tables and seed data (safe to run repeatedly)."""
    conn = db_connect(with_db=False)
    try:
        cur = conn.cursor()
        cur.execute("CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                    % app.config["DB_NAME"].replace("`", ""))
        cur.execute("USE `%s`" % app.config["DB_NAME"].replace("`", ""))
        run_schema(cur)
        seed_data(cur)
        cur.close()
    finally:
        conn.close()
    log.info("Database ready.")


# ---------------------------------------------------------------------------
# PART 3 - public pages: home, report form, tracking, public list, detail
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    stats = {
        "total": scalar("SELECT COUNT(*) FROM reports WHERE is_hidden=0"),
        "resolved": scalar("SELECT COUNT(*) FROM reports WHERE status IN ('resolved','closed') AND is_hidden=0"),
        "open": scalar("SELECT COUNT(*) FROM reports WHERE status IN ('submitted','under_review','assigned','in_progress')"
                       " AND is_hidden=0"),
        "counties": scalar("SELECT COUNT(DISTINCT county_id) FROM reports WHERE is_hidden=0"),
    }
    avg_hours = scalar("SELECT AVG(TIMESTAMPDIFF(HOUR, created_at, resolved_at)) FROM reports WHERE resolved_at IS NOT NULL")
    stats["avg_days"] = round(float(avg_hours) / 24, 1) if avg_hours else None
    recent = query(REPORT_SELECT + " WHERE r.is_public=1 AND r.is_hidden=0 AND r.status<>'rejected'"
                   " ORDER BY r.created_at DESC LIMIT 6")
    popular = query(REPORT_SELECT + " WHERE r.is_public=1 AND r.is_hidden=0 AND r.status IN ('submitted','under_review','assigned','in_progress')"
                    " ORDER BY r.upvotes DESC, r.created_at DESC LIMIT 4")
    announcements = query("SELECT a.*, c.name AS county_name FROM announcements a LEFT JOIN counties c ON c.id=a.county_id"
                          " WHERE a.is_active=1 ORDER BY a.created_at DESC LIMIT 3")
    categories = query("SELECT * FROM categories WHERE is_active=1 ORDER BY name")
    return render_template("index.html", stats=stats, recent=recent, popular=popular,
                           announcements=announcements, categories=categories)


@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/emergency")
def emergency():
    contacts = query("SELECT e.*, c.name AS county_name FROM emergency_contacts e"
                     " LEFT JOIN counties c ON c.id=e.county_id ORDER BY e.sort_order, e.name")
    return render_template("emergency.html", contacts=contacts)


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    media = query("SELECT m.*, r.is_public, r.is_hidden, r.user_id, r.county_id, r.department_id FROM report_media m"
                  " JOIN reports r ON r.id=m.report_id WHERE m.filename=%s", (filename,), one=True)
    if not media or media["is_hidden"] and not (g.user and g.user["role"] == "admin"):
        abort(404)
    if not media["is_public"]:
        allowed = g.user and (g.user["role"] == "admin" or g.user["id"] == media["user_id"]
                              or can_manage_report(g.user, media))
        if not allowed:
            abort(404)
    resp = send_from_directory(app.config["UPLOAD_FOLDER"], filename)
    resp.headers["Content-Type"] = media["mime"] or "application/octet-stream"
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


def validate_report_form(form, user):
    """Return (clean_data, errors)."""
    errors = []
    data = {
        "title": clean_text(form.get("title"), 200),
        "description": clean_text(form.get("description"), 5000, True),
        "category_id": parse_int(form.get("category_id")),
        "county_id": parse_int(form.get("county_id")),
        "village": clean_text(form.get("village"), 100),
        "location_text": clean_text(form.get("location_text"), 255),
        "latitude": parse_float(form.get("latitude")),
        "longitude": parse_float(form.get("longitude")),
        "severity": form.get("severity") if form.get("severity") in SEVERITY_LABELS else "medium",
        "is_anonymous": 1 if form.get("is_anonymous") else 0,
        "is_public": 0 if form.get("keep_private") else 1,
        "reporter_name": clean_text(form.get("reporter_name"), 120),
        "reporter_phone": clean_text(form.get("reporter_phone"), 30),
        "reporter_email": clean_text(form.get("reporter_email"), 150).lower(),
    }
    if len(data["title"]) < 5:
        errors.append("Please give the report a clear title (at least 5 characters).")
    if len(data["description"]) < 20:
        errors.append("Please describe the problem in at least 20 characters so officers can act on it.")
    if not data["category_id"] or not query("SELECT id FROM categories WHERE id=%s AND is_active=1",
                                            (data["category_id"],), one=True):
        errors.append("Choose a category.")
    if not data["county_id"] or not query("SELECT id FROM counties WHERE id=%s", (data["county_id"],), one=True):
        errors.append("Choose the county where the problem is.")
    if not data["village"] and not data["location_text"]:
        errors.append("Tell us the village, estate or landmark where this is happening.")
    lat, lng = data["latitude"], data["longitude"]
    if (lat is None) != (lng is None) or (lat is not None and not (-90 <= lat <= 90 and -180 <= lng <= 180)):
        data["latitude"] = data["longitude"] = None
    if not user:
        if get_setting("allow_guest_reports", "1") != "1":
            errors.append("Guest reporting is switched off. Please register or log in.")
        if data["reporter_email"] and not is_valid_email(data["reporter_email"]):
            errors.append("The email address looks invalid.")
        if data["reporter_phone"] and not is_valid_phone(data["reporter_phone"]):
            errors.append("The phone number looks invalid.")
    return data, errors


@app.route("/report/new", methods=["GET", "POST"])
def report_new():
    lists = lookup_lists()
    if request.method == "POST":
        data, errors = validate_report_form(request.form, g.user)
        recent = scalar("SELECT COUNT(*) FROM reports WHERE ip=%s AND created_at > NOW() - INTERVAL 1 HOUR",
                        (client_ip(),))
        if recent >= app.config["MAX_REPORTS_PER_IP_PER_HOUR"]:
            errors.append("You have submitted many reports in the last hour. Please try again later.")
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("report_form.html", form=request.form, **lists), 400
        category = query("SELECT * FROM categories WHERE id=%s", (data["category_id"],), one=True)
        severity = data["severity"]
        emergency_flag = 1 if (category["is_emergency"] or severity == "critical") else 0
        priority = "urgent" if emergency_flag else ("high" if severity == "high" else "normal")
        due_at = now() + timedelta(hours=category["sla_hours"] or 72)
        if emergency_flag:
            due_at = now() + timedelta(hours=min(category["sla_hours"] or 12, 12))
        code = generate_tracking_code()
        report_id = execute(
            "INSERT INTO reports (tracking_code,user_id,reporter_name,reporter_phone,reporter_email,is_anonymous,"
            "title,description,category_id,department_id,county_id,village,location_text,latitude,longitude,"
            "severity,priority,status,is_public,is_emergency,due_at,ip) VALUES "
            "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'submitted',%s,%s,%s,%s)",
            (code, g.user["id"] if g.user else None, data["reporter_name"], data["reporter_phone"],
             data["reporter_email"], data["is_anonymous"], data["title"], data["description"],
             data["category_id"], category["default_department_id"], data["county_id"], data["village"],
             data["location_text"], data["latitude"], data["longitude"], severity, priority,
             data["is_public"], emergency_flag, due_at, client_ip()))
        add_report_update(report_id, g.user["id"] if g.user else None, None, "submitted",
                          "Report received and queued for review.")
        saved, upload_errors = save_uploads(request.files.getlist("photos"), report_id,
                                            g.user["id"] if g.user else None)
        for e in upload_errors:
            flash(e, "warning")
        if g.user:
            execute("INSERT IGNORE INTO report_follows (report_id, user_id) VALUES (%s,%s)", (report_id, g.user["id"]))
        # Notify the officers who cover this report.
        officers = query("SELECT id FROM users WHERE is_active=1 AND role='authority'"
                         " AND (county_id IS NULL OR county_id=%s)"
                         " AND (department_id IS NULL OR department_id <=> %s)",
                         (data["county_id"], category["default_department_id"]))
        title = ("URGENT: " if emergency_flag else "New report: ") + data["title"]
        notify_many([o["id"] for o in officers], title, "%s, %s" % (data["village"] or data["location_text"], code),
                    url_for("report_detail", report_id=report_id))
        audit("report_created", "report", report_id, code)
        flash("Report submitted. Your tracking code is %s - keep it to follow progress." % code, "success")
        session["last_code"] = code
        return redirect(url_for("report_submitted", code=code))
    form = {}
    if g.user:
        form = {"county_id": g.user.get("county_id") or "", "reporter_name": g.user["full_name"]}
    if request.args.get("category"):
        form["category_id"] = request.args.get("category")
    return render_template("report_form.html", form=form, **lists)


@app.route("/report/submitted/<code>")
def report_submitted(code):
    report = query(REPORT_SELECT + " WHERE r.tracking_code=%s", (code,), one=True)
    if not report or session.get("last_code") != code:
        abort(404)
    contacts = query("SELECT * FROM emergency_contacts ORDER BY sort_order LIMIT 3") if report["is_emergency"] else []
    return render_template("report_submitted.html", report=report, contacts=contacts)


@app.route("/api/similar")
def api_similar():
    """Suggest open reports that look like the one being typed (duplicate prevention)."""
    county = parse_int(request.args.get("county"))
    category = parse_int(request.args.get("category"))
    village = clean_text(request.args.get("village"), 100)
    if not (county and category):
        return jsonify([])
    sql = (REPORT_SELECT + " WHERE r.county_id=%s AND r.category_id=%s AND r.is_public=1 AND r.is_hidden=0"
           " AND r.status IN ('submitted','under_review','assigned','in_progress')")
    args = [county, category]
    if village:
        sql += " AND r.village LIKE %s"
        args.append("%" + village + "%")
    rows = query(sql + " ORDER BY r.created_at DESC LIMIT 5", args)
    return jsonify([{"id": r["id"], "title": r["title"], "village": r["village"], "status": STATUS_LABELS[r["status"]],
                     "upvotes": r["upvotes"], "url": url_for("report_detail", report_id=r["id"])} for r in rows])


@app.route("/track", methods=["GET", "POST"])
def track():
    if request.method == "POST":
        code = clean_text(request.form.get("code"), 16).upper().replace(" ", "")
        if code and not code.startswith("CV-") and re.match(r"^[A-Z0-9]{8}$", code):
            code = "CV-" + code
        report = query("SELECT id FROM reports WHERE tracking_code=%s", (code,), one=True)
        if report:
            return redirect(url_for("track_result", code=code))
        flash("No report found with that tracking code. Check it and try again.", "danger")
    return render_template("track.html")


@app.route("/track/<code>")
def track_result(code):
    report = query(REPORT_SELECT + " WHERE r.tracking_code=%s", (code.upper(),), one=True)
    if not report or report["is_hidden"]:
        abort(404)
    updates = query("SELECT u.*, us.full_name AS author, us.role AS author_role FROM report_updates u"
                    " LEFT JOIN users us ON us.id=u.user_id WHERE u.report_id=%s AND u.is_internal=0"
                    " ORDER BY u.created_at ASC, u.id ASC", (report["id"],))
    media = query("SELECT * FROM report_media WHERE report_id=%s ORDER BY id", (report["id"],))
    return render_template("track_result.html", report=report, updates=updates, media=media)


@app.route("/reports")
def reports_list():
    where, args = build_report_filters(request.args, "r.is_public=1 AND r.is_hidden=0 AND r.status<>'rejected'",
                                       me=g.user)
    order = order_clause(request.args)
    page = parse_int(request.args.get("page"), 1)
    result = paginate("SELECT COUNT(*) FROM reports r WHERE " + where,
                      REPORT_SELECT + " WHERE " + where + " ORDER BY " + order, args, page)
    voted = set()
    if g.user and result["items"]:
        ids = [r["id"] for r in result["items"]]
        marks = ",".join(["%s"] * len(ids))
        voted = {v["report_id"] for v in query(
            "SELECT report_id FROM report_votes WHERE user_id=%%s AND report_id IN (%s)" % marks, [g.user["id"]] + ids)}
    return render_template("reports.html", result=result, voted=voted, **lookup_lists())


@app.route("/reports/<int:report_id>")
def report_detail(report_id):
    report = query(REPORT_SELECT + " WHERE r.id=%s", (report_id,), one=True)
    if not report or not can_view_report(g.user, report):
        abort(404)
    manager = can_manage_report(g.user, report)
    owner = bool(g.user and report["user_id"] == g.user["id"])
    if manager or (g.user and g.user["role"] == "admin"):
        updates = query("SELECT u.*, us.full_name AS author, us.role AS author_role FROM report_updates u"
                        " LEFT JOIN users us ON us.id=u.user_id WHERE u.report_id=%s"
                        " ORDER BY u.created_at ASC, u.id ASC", (report_id,))
    else:
        updates = query("SELECT u.*, us.full_name AS author, us.role AS author_role FROM report_updates u"
                        " LEFT JOIN users us ON us.id=u.user_id WHERE u.report_id=%s AND u.is_internal=0"
                        " ORDER BY u.created_at ASC, u.id ASC", (report_id,))
    comments = query("SELECT c.*, u.full_name, u.role FROM report_comments c JOIN users u ON u.id=c.user_id"
                     " WHERE c.report_id=%s AND c.is_hidden=0 ORDER BY c.created_at ASC", (report_id,))
    media = query("SELECT * FROM report_media WHERE report_id=%s ORDER BY id", (report_id,))
    following = voted = False
    if g.user:
        following = bool(query("SELECT 1 AS x FROM report_follows WHERE report_id=%s AND user_id=%s",
                               (report_id, g.user["id"]), one=True))
        voted = bool(query("SELECT 1 AS x FROM report_votes WHERE report_id=%s AND user_id=%s",
                           (report_id, g.user["id"]), one=True))
    followers = scalar("SELECT COUNT(*) FROM report_follows WHERE report_id=%s", (report_id,))
    officers = []
    if manager:
        sql = "SELECT id, full_name FROM users WHERE is_active=1 AND role IN ('authority','admin')"
        args = []
        if g.user["role"] != "admin":
            sql += " AND (county_id IS NULL OR county_id=%s)"
            args.append(report["county_id"])
        officers = query(sql + " ORDER BY full_name", args)
    overdue = bool(report["due_at"] and report["due_at"] < now() and report["status"] in OPEN_STATUSES)
    return render_template("report_detail.html", report=report, updates=updates, comments=comments, media=media,
                           following=following, voted=voted, followers=followers, manager=manager, owner=owner,
                           officers=officers, overdue=overdue, transitions=TRANSITIONS.get(report["status"], []),
                           departments=query("SELECT id, name FROM departments ORDER BY name"))


# ---------------------------------------------------------------------------
# PART 4 - authentication: register, login (with lockout), logout, reset
# ---------------------------------------------------------------------------
@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("dashboard"))
    if get_setting("allow_registration", "1") != "1":
        flash("Registration is currently closed.", "warning")
        return redirect(url_for("login"))
    counties = query("SELECT id, name FROM counties ORDER BY name")
    if request.method == "POST":
        f = request.form
        name = clean_text(f.get("full_name"), 120)
        email = clean_text(f.get("email"), 150).lower()
        phone = clean_text(f.get("phone"), 30)
        county_id = parse_int(f.get("county_id"))
        village = clean_text(f.get("village"), 100)
        password = f.get("password", "")
        errors = []
        if len(name) < 3:
            errors.append("Enter your full name.")
        if not is_valid_email(email):
            errors.append("Enter a valid email address.")
        if phone and not is_valid_phone(phone):
            errors.append("Enter a valid phone number.")
        pw_error = check_password_strength(password)
        if pw_error:
            errors.append(pw_error)
        if password != f.get("confirm_password"):
            errors.append("Passwords do not match.")
        if email and query("SELECT id FROM users WHERE email=%s", (email,), one=True):
            errors.append("An account with that email already exists.")
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("register.html", form=f, counties=counties), 400
        uid = execute("INSERT INTO users (full_name,email,phone,password_hash,county_id,village) VALUES (%s,%s,%s,%s,%s,%s)",
                      (name, email, phone or None, generate_password_hash(password), county_id, village or None))
        session.clear()
        session["uid"] = uid
        session.permanent = True
        notify(uid, "Welcome to %s" % get_setting("site_name", "CivicVoice"),
               "You can now report issues, follow progress and upvote problems in your area.", url_for("dashboard"))
        flash("Account created. Welcome!", "success")
        return redirect(url_for("dashboard"))
    return render_template("register.html", form={}, counties=counties)


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = clean_text(request.form.get("email"), 150).lower()
        password = request.form.get("password", "")
        user = query("SELECT * FROM users WHERE email=%s", (email,), one=True)
        if user and user["locked_until"] and user["locked_until"] > now():
            minutes = int((user["locked_until"] - now()).total_seconds() // 60) + 1
            flash("Account temporarily locked after too many failed attempts. Try again in %d minute(s)." % minutes, "danger")
            return render_template("login.html"), 429
        if user and user["is_active"] and check_password_hash(user["password_hash"], password):
            execute("UPDATE users SET failed_logins=0, locked_until=NULL, last_login=NOW() WHERE id=%s", (user["id"],))
            next_url = request.args.get("next") or request.form.get("next")
            session.clear()
            session["uid"] = user["id"]
            session.permanent = bool(request.form.get("remember"))
            flash("Welcome back, %s." % user["full_name"].split(" ")[0], "success")
            if next_url and is_safe_url(next_url):
                return redirect(next_url)
            return redirect(url_for("dashboard"))
        if user:
            failed = user["failed_logins"] + 1
            if failed >= app.config["MAX_FAILED_LOGINS"]:
                execute("UPDATE users SET failed_logins=0, locked_until=%s WHERE id=%s",
                        (now() + timedelta(minutes=app.config["LOCKOUT_MINUTES"]), user["id"]))
            else:
                execute("UPDATE users SET failed_logins=%s WHERE id=%s", (failed, user["id"]))
        if user and not user["is_active"]:
            flash("This account has been deactivated. Contact the administrator.", "danger")
        else:
            flash("Incorrect email or password.", "danger")
        time.sleep(0.4)
        return render_template("login.html"), 401
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = clean_text(request.form.get("email"), 150).lower()
        user = query("SELECT id FROM users WHERE email=%s AND is_active=1", (email,), one=True)
        if user:
            token = secrets.token_urlsafe(32)[:60]
            execute("INSERT INTO password_resets (user_id, token, expires_at) VALUES (%s,%s,%s)",
                    (user["id"], token, now() + timedelta(hours=1)))
            link = url_for("reset_password", token=token, _external=True)
            log.info("Password reset link for %s: %s", email, link)
            if app.config["SHOW_RESET_LINK"]:
                # No mail server is configured, so the link is shown on screen (demo mode).
                flash("Demo mode (no email server): use this link to reset your password: " + link, "info")
        flash("If that email is registered, a reset link has been issued.", "success")
        return redirect(url_for("forgot_password"))
    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    row = query("SELECT * FROM password_resets WHERE token=%s AND used=0 AND expires_at > NOW()", (token,), one=True)
    if not row:
        flash("That reset link is invalid or has expired.", "danger")
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        error = check_password_strength(password)
        if error:
            flash(error, "danger")
        elif password != request.form.get("confirm_password"):
            flash("Passwords do not match.", "danger")
        else:
            execute("UPDATE users SET password_hash=%s, failed_logins=0, locked_until=NULL WHERE id=%s",
                    (generate_password_hash(password), row["user_id"]))
            execute("UPDATE password_resets SET used=1 WHERE user_id=%s", (row["user_id"],))
            flash("Password updated. You can log in now.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html", token=token)


# ---------------------------------------------------------------------------
# PART 5 - citizen area: dashboard, interactions, notifications, profile
# ---------------------------------------------------------------------------
@app.route("/dashboard")
@login_required
def dashboard():
    if g.user["role"] == "admin":
        return redirect(url_for("admin_dashboard"))
    if g.user["role"] == "authority":
        return redirect(url_for("officer_dashboard"))
    uid = g.user["id"]
    counts = {row["status"]: row["n"] for row in query(
        "SELECT status, COUNT(*) AS n FROM reports WHERE user_id=%s GROUP BY status", (uid,))}
    where, args = build_report_filters(request.args, "r.user_id=%s", [uid], g.user)
    page = parse_int(request.args.get("page"), 1)
    result = paginate("SELECT COUNT(*) FROM reports r WHERE " + where,
                      REPORT_SELECT + " WHERE " + where + " ORDER BY " + order_clause(request.args), args, page, 8)
    followed = query(REPORT_SELECT + " JOIN report_follows f ON f.report_id=r.id AND f.user_id=%s"
                     " WHERE r.user_id IS NULL OR r.user_id<>%s ORDER BY r.updated_at DESC LIMIT 5", (uid, uid))
    notifications = query("SELECT * FROM notifications WHERE user_id=%s ORDER BY created_at DESC LIMIT 5", (uid,))
    announcements = query("SELECT a.*, c.name AS county_name FROM announcements a LEFT JOIN counties c ON c.id=a.county_id"
                          " WHERE a.is_active=1 AND (a.county_id IS NULL OR a.county_id=%s) ORDER BY a.created_at DESC LIMIT 3",
                          (g.user["county_id"],))
    awaiting = query(REPORT_SELECT + " WHERE r.user_id=%s AND r.status='resolved' AND r.rating IS NULL", (uid,))
    return render_template("dashboard.html", counts=counts, result=result, followed=followed,
                           notifications=notifications, announcements=announcements, awaiting=awaiting,
                           total=sum(counts.values()), **lookup_lists())


def get_visible_report_or_404(report_id):
    report = query("SELECT * FROM reports WHERE id=%s", (report_id,), one=True)
    if not report or not can_view_report(g.user, report):
        abort(404)
    return report


@app.route("/reports/<int:report_id>/comment", methods=["POST"])
@login_required
def add_comment(report_id):
    report = get_visible_report_or_404(report_id)
    body = clean_text(request.form.get("body"), 1000, True)
    if len(body) < 2:
        flash("Write a comment first.", "warning")
    elif scalar("SELECT COUNT(*) FROM report_comments WHERE user_id=%s AND created_at > NOW() - INTERVAL 1 MINUTE",
                (g.user["id"],)) >= 5:
        flash("You are commenting too fast. Please wait a minute.", "warning")
    else:
        execute("INSERT INTO report_comments (report_id, user_id, body) VALUES (%s,%s,%s)",
                (report_id, g.user["id"], body))
        notify_report_audience(report, "New comment on: " + report["title"],
                               "%s: %s" % (g.user["full_name"], body[:120]), skip=g.user["id"])
        flash("Comment posted.", "success")
    return redirect(url_for("report_detail", report_id=report_id) + "#comments")


@app.route("/comments/<int:comment_id>/hide", methods=["POST"])
@roles_required("authority", "admin")
def hide_comment(comment_id):
    comment = query("SELECT c.*, r.county_id, r.department_id FROM report_comments c JOIN reports r ON r.id=c.report_id"
                    " WHERE c.id=%s", (comment_id,), one=True)
    if not comment or not can_manage_report(g.user, comment):
        abort(404)
    execute("UPDATE report_comments SET is_hidden=1 WHERE id=%s", (comment_id,))
    audit("comment_hidden", "comment", comment_id)
    flash("Comment removed.", "info")
    return redirect(url_for("report_detail", report_id=comment["report_id"]) + "#comments")


@app.route("/reports/<int:report_id>/upvote", methods=["POST"])
@login_required
def toggle_upvote(report_id):
    report = get_visible_report_or_404(report_id)
    if report["user_id"] == g.user["id"]:
        flash("You cannot upvote your own report.", "warning")
    elif query("SELECT 1 AS x FROM report_votes WHERE report_id=%s AND user_id=%s", (report_id, g.user["id"]), one=True):
        execute("DELETE FROM report_votes WHERE report_id=%s AND user_id=%s", (report_id, g.user["id"]))
        execute("UPDATE reports SET upvotes=GREATEST(upvotes-1,0), updated_at=updated_at WHERE id=%s", (report_id,))
    else:
        execute("INSERT INTO report_votes (report_id, user_id) VALUES (%s,%s)", (report_id, g.user["id"]))
        execute("UPDATE reports SET upvotes=upvotes+1, updated_at=updated_at WHERE id=%s", (report_id,))
        execute("INSERT IGNORE INTO report_follows (report_id, user_id) VALUES (%s,%s)", (report_id, g.user["id"]))
        votes = scalar("SELECT upvotes FROM reports WHERE id=%s", (report_id,))
        if votes in (10, 25, 50, 100) and report["status"] in OPEN_STATUSES:
            notify_many([report["assigned_to"]] if report["assigned_to"] else [], "%d citizens support a report" % votes,
                        report["title"], url_for("report_detail", report_id=report_id))
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True, upvotes=scalar("SELECT upvotes FROM reports WHERE id=%s", (report_id,)))
    return redirect(request.referrer if request.referrer and is_safe_url(request.referrer)
                    else url_for("report_detail", report_id=report_id))


@app.route("/reports/<int:report_id>/follow", methods=["POST"])
@login_required
def toggle_follow(report_id):
    get_visible_report_or_404(report_id)
    if query("SELECT 1 AS x FROM report_follows WHERE report_id=%s AND user_id=%s", (report_id, g.user["id"]), one=True):
        execute("DELETE FROM report_follows WHERE report_id=%s AND user_id=%s", (report_id, g.user["id"]))
        flash("You will no longer get updates for this report.", "info")
    else:
        execute("INSERT INTO report_follows (report_id, user_id) VALUES (%s,%s)", (report_id, g.user["id"]))
        flash("You are now following this report.", "success")
    return redirect(url_for("report_detail", report_id=report_id))


@app.route("/reports/<int:report_id>/evidence", methods=["POST"])
@login_required
def add_evidence(report_id):
    report = query("SELECT * FROM reports WHERE id=%s", (report_id,), one=True)
    if not report or report["user_id"] != g.user["id"]:
        abort(404)
    saved, errors = save_uploads(request.files.getlist("photos"), report_id, g.user["id"])
    for e in errors:
        flash(e, "warning")
    if saved:
        add_report_update(report_id, g.user["id"], report["status"], report["status"],
                          "Reporter added %d more photo(s)." % saved)
        flash("%d photo(s) added." % saved, "success")
    return redirect(url_for("report_detail", report_id=report_id))


@app.route("/reports/<int:report_id>/withdraw", methods=["POST"])
@login_required
def withdraw_report(report_id):
    report = query("SELECT * FROM reports WHERE id=%s", (report_id,), one=True)
    if not report or report["user_id"] != g.user["id"]:
        abort(404)
    if report["status"] != "submitted":
        flash("Only reports that have not been picked up yet can be withdrawn.", "warning")
    else:
        execute("UPDATE reports SET status='closed', resolved_at=NOW() WHERE id=%s", (report_id,))
        add_report_update(report_id, g.user["id"], "submitted", "closed", "Withdrawn by the reporter.")
        audit("report_withdrawn", "report", report_id)
        flash("Report withdrawn.", "info")
    return redirect(url_for("report_detail", report_id=report_id))


@app.route("/reports/<int:report_id>/feedback", methods=["POST"])
@login_required
def submit_feedback(report_id):
    report = query("SELECT * FROM reports WHERE id=%s", (report_id,), one=True)
    if not report or report["user_id"] != g.user["id"]:
        abort(404)
    action = request.form.get("action", "rate")
    comment = clean_text(request.form.get("comment"), 500)
    if report["status"] not in ("resolved", "closed"):
        flash("You can give feedback once the report is resolved.", "warning")
    elif action == "reopen":
        if len(comment) < 5:
            flash("Please explain why the problem is not solved.", "warning")
        else:
            execute("UPDATE reports SET status='in_progress', resolved_at=NULL, priority='high', due_at=%s WHERE id=%s",
                    (now() + timedelta(hours=48), report_id))
            add_report_update(report_id, g.user["id"], report["status"], "in_progress",
                              "Reporter says the problem is NOT solved: " + comment)
            targets = [report["assigned_to"]] if report["assigned_to"] else [
                u["id"] for u in query("SELECT id FROM users WHERE role='admin' AND is_active=1")]
            notify_many(targets, "Report re-opened", report["title"], url_for("report_detail", report_id=report_id))
            flash("Report re-opened and flagged high priority.", "success")
    else:
        rating = parse_int(request.form.get("rating"))
        if rating not in (1, 2, 3, 4, 5):
            flash("Choose a rating from 1 to 5 stars.", "warning")
        else:
            execute("UPDATE reports SET rating=%s, rating_comment=%s, status='closed', updated_at=NOW() WHERE id=%s",
                    (rating, comment or None, report_id))
            add_report_update(report_id, g.user["id"], report["status"], "closed",
                              "Reporter confirmed the fix and rated it %d/5." % rating)
            notify_many([report["assigned_to"]] if report["assigned_to"] else [], "Citizen rated your work %d/5" % rating,
                        report["title"], url_for("report_detail", report_id=report_id))
            flash("Thank you for your feedback.", "success")
    return redirect(url_for("report_detail", report_id=report_id))


@app.route("/notifications")
@login_required
def notifications_page():
    page = parse_int(request.args.get("page"), 1)
    result = paginate("SELECT COUNT(*) FROM notifications WHERE user_id=%s",
                      "SELECT * FROM notifications WHERE user_id=%s ORDER BY created_at DESC", [g.user["id"]], page, 20)
    return render_template("notifications.html", result=result)


@app.route("/notifications/read", methods=["POST"])
@login_required
def notifications_read():
    nid = parse_int(request.form.get("id"))
    if nid:
        row = query("SELECT * FROM notifications WHERE id=%s AND user_id=%s", (nid, g.user["id"]), one=True)
        if row:
            execute("UPDATE notifications SET is_read=1 WHERE id=%s", (nid,))
            if row["link"] and is_safe_url(row["link"]):
                return redirect(row["link"])
    else:
        execute("UPDATE notifications SET is_read=1 WHERE user_id=%s", (g.user["id"],))
        flash("All notifications marked as read.", "success")
    return redirect(url_for("notifications_page"))


@app.route("/api/notifications/count")
@login_required
def api_notification_count():
    return jsonify(unread=scalar("SELECT COUNT(*) FROM notifications WHERE user_id=%s AND is_read=0", (g.user["id"],)))


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    counties = query("SELECT id, name FROM counties ORDER BY name")
    if request.method == "POST":
        action = request.form.get("action")
        if action == "password":
            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            row = query("SELECT password_hash FROM users WHERE id=%s", (g.user["id"],), one=True)
            error = check_password_strength(new)
            if not check_password_hash(row["password_hash"], current):
                flash("Current password is incorrect.", "danger")
            elif error:
                flash(error, "danger")
            elif new != request.form.get("confirm_password"):
                flash("New passwords do not match.", "danger")
            else:
                execute("UPDATE users SET password_hash=%s WHERE id=%s", (generate_password_hash(new), g.user["id"]))
                audit("password_changed", "user", g.user["id"])
                flash("Password changed.", "success")
        else:
            name = clean_text(request.form.get("full_name"), 120)
            phone = clean_text(request.form.get("phone"), 30)
            if len(name) < 3:
                flash("Enter your full name.", "danger")
            elif phone and not is_valid_phone(phone):
                flash("Enter a valid phone number.", "danger")
            else:
                county = parse_int(request.form.get("county_id")) if g.user["role"] == "citizen" else g.user["county_id"]
                execute("UPDATE users SET full_name=%s, phone=%s, county_id=%s, village=%s WHERE id=%s",
                        (name, phone or None, county, clean_text(request.form.get("village"), 100) or None, g.user["id"]))
                flash("Profile updated.", "success")
        return redirect(url_for("profile"))
    me = query("SELECT * FROM users WHERE id=%s", (g.user["id"],), one=True)
    stats = {"reports": scalar("SELECT COUNT(*) FROM reports WHERE user_id=%s", (g.user["id"],)),
             "votes": scalar("SELECT COUNT(*) FROM report_votes WHERE user_id=%s", (g.user["id"],)),
             "comments": scalar("SELECT COUNT(*) FROM report_comments WHERE user_id=%s", (g.user["id"],))}
    return render_template("profile.html", me=me, counties=counties, stats=stats)


# ---------------------------------------------------------------------------
# PART 6 - authority officers: dashboard, queue, case management
# ---------------------------------------------------------------------------
def escalate_overdue():
    """Raise priority of overdue reports and warn admins. Runs at most once every 10 minutes."""
    last = parse_int(get_setting("last_escalation_run", "0"), 0)
    if time.time() - last < 600:
        return 0
    set_setting("last_escalation_run", str(int(time.time())))
    hours = parse_int(get_setting("escalate_after_hours", "24"), 24)
    rows = query("SELECT id, title, assigned_to FROM reports WHERE status IN ('submitted','under_review','assigned','in_progress')"
                 " AND priority<>'urgent' AND due_at IS NOT NULL AND due_at < NOW() - INTERVAL %s HOUR", (hours,))
    admins = [a["id"] for a in query("SELECT id FROM users WHERE role='admin' AND is_active=1")]
    for r in rows:
        execute("UPDATE reports SET priority='urgent', updated_at=updated_at WHERE id=%s", (r["id"],))
        add_report_update(r["id"], None, None, None, "Automatically escalated: past its deadline.", internal=True)
        notify_many(admins + ([r["assigned_to"]] if r["assigned_to"] else []), "Report escalated (overdue)",
                    r["title"], url_for("report_detail", report_id=r["id"]))
    if rows:
        log.info("Escalated %d overdue reports", len(rows))
    return len(rows)


def officer_stats(scope_sql, scope_args):
    row = query(
        "SELECT COUNT(*) AS total,"
        " SUM(r.status='submitted') AS new_count,"
        " SUM(r.status IN ('under_review','assigned','in_progress')) AS active,"
        " SUM(r.status IN ('resolved','closed')) AS done,"
        " SUM(r.status IN ('submitted','under_review','assigned','in_progress') AND r.due_at < NOW()) AS overdue,"
        " SUM(r.is_emergency=1 AND r.status IN ('submitted','under_review','assigned','in_progress')) AS emergencies,"
        " AVG(r.rating) AS avg_rating,"
        " AVG(TIMESTAMPDIFF(HOUR, r.created_at, r.resolved_at)) AS avg_hours"
        " FROM reports r WHERE r.is_hidden=0 AND " + scope_sql, scope_args, one=True)
    return {k: (float(v) if v is not None and k in ("avg_rating", "avg_hours") else int(v or 0)) if v is not None or k not in ("avg_rating", "avg_hours") else None
            for k, v in row.items()}


@app.route("/officer")
@roles_required("authority")
def officer_dashboard():
    escalate_overdue()
    scope, args = scope_clause(g.user)
    stats = officer_stats(scope, args)
    urgent = query(REPORT_SELECT + " WHERE r.is_hidden=0 AND " + scope +
                   " AND r.status IN ('submitted','under_review','assigned','in_progress')"
                   " AND (r.is_emergency=1 OR r.priority='urgent' OR r.due_at < NOW())"
                   " ORDER BY r.is_emergency DESC, r.due_at ASC LIMIT 8", args)
    mine = query(REPORT_SELECT + " WHERE r.assigned_to=%s AND r.status IN ('assigned','in_progress','under_review')"
                 " ORDER BY r.due_at ASC LIMIT 8", (g.user["id"],))
    by_village = query("SELECT COALESCE(NULLIF(r.village,''), 'Unspecified') AS village, COUNT(*) AS n FROM reports r"
                       " WHERE r.is_hidden=0 AND " + scope + " AND r.status IN ('submitted','under_review','assigned','in_progress')"
                       " GROUP BY village ORDER BY n DESC LIMIT 6", args)
    by_category = query("SELECT c.name, c.icon, COUNT(*) AS n FROM reports r JOIN categories c ON c.id=r.category_id"
                        " WHERE r.is_hidden=0 AND " + scope + " GROUP BY c.id ORDER BY n DESC LIMIT 6", args)
    return render_template("officer_dashboard.html", stats=stats, urgent=urgent, mine=mine,
                           by_village=by_village, by_category=by_category)


@app.route("/officer/queue")
@roles_required("authority", "admin")
def officer_queue():
    scope, args = scope_clause(g.user)
    where, args = build_report_filters(request.args, "r.is_hidden=0 AND " + scope, args, g.user)
    order = order_clause(request.args, "due")
    page = parse_int(request.args.get("page"), 1)
    result = paginate("SELECT COUNT(*) FROM reports r WHERE " + where,
                      REPORT_SELECT + " WHERE " + where + " ORDER BY " + order, args, page, 15)
    officers = query("SELECT id, full_name FROM users WHERE is_active=1 AND role IN ('authority','admin') ORDER BY full_name")
    return render_template("officer_queue.html", result=result, officers=officers, **lookup_lists())


@app.route("/officer/reports/<int:report_id>/update", methods=["POST"])
@roles_required("authority", "admin")
def officer_update_report(report_id):
    report = query("SELECT * FROM reports WHERE id=%s", (report_id,), one=True)
    if not report or not can_manage_report(g.user, report):
        abort(404)
    f = request.form
    message = clean_text(f.get("message"), 2000, True)
    internal = bool(f.get("internal"))
    new_status = f.get("status") or report["status"]
    changes, sets, args = [], [], []

    if new_status != report["status"]:
        allowed = TRANSITIONS.get(report["status"], [])
        if new_status not in allowed and g.user["role"] != "admin":
            flash("You cannot move a report from %s to %s." % (STATUS_LABELS[report["status"]], STATUS_LABELS.get(new_status, "?")), "danger")
            return redirect(url_for("report_detail", report_id=report_id))
        if new_status not in STATUS_LABELS:
            abort(400)
        if new_status in ("resolved", "rejected") and len(message) < 10:
            flash("Please add a message explaining the %s decision." % STATUS_LABELS[new_status].lower(), "danger")
            return redirect(url_for("report_detail", report_id=report_id))
        sets.append("status=%s")
        args.append(new_status)
        if new_status in ("resolved", "closed", "rejected"):
            sets.append("resolved_at=NOW()")
        else:
            sets.append("resolved_at=NULL")
        changes.append("status")

    assignee = f.get("assigned_to")
    if assignee is not None and assignee != "":
        aid = parse_int(assignee, 0)
        if aid != (report["assigned_to"] or 0):
            if aid == 0:
                sets.append("assigned_to=NULL")
            else:
                officer = query("SELECT id, full_name FROM users WHERE id=%s AND role IN ('authority','admin') AND is_active=1",
                                (aid,), one=True)
                if not officer:
                    abort(400)
                sets.append("assigned_to=%s")
                args.append(aid)
                notify(aid, "Report assigned to you", report["title"], url_for("report_detail", report_id=report_id))
                if report["status"] in ("submitted", "under_review") and new_status == report["status"]:
                    sets.append("status='assigned'")
                    new_status = "assigned"
                changes.append("assignee: " + officer["full_name"])

    for field, key in (("priority", "priority"), ("severity", "severity")):
        val = f.get(field)
        if val and val != report[key] and val in dict(PRIORITIES if field == "priority" else SEVERITIES):
            sets.append(key + "=%s")
            args.append(val)
            changes.append("%s: %s" % (field, val))
    dept = parse_int(f.get("department_id"))
    if dept and dept != report["department_id"] and g.user["role"] == "admin" or (
            dept and dept != report["department_id"] and not g.user.get("department_id")):
        if query("SELECT id FROM departments WHERE id=%s", (dept,), one=True):
            sets.append("department_id=%s")
            args.append(dept)
            changes.append("department changed")
    due = f.get("due_at")
    if due:
        try:
            due_dt = datetime.strptime(due, "%Y-%m-%dT%H:%M")
            if report["due_at"] is None or due_dt != report["due_at"].replace(second=0):
                sets.append("due_at=%s")
                args.append(due_dt)
                changes.append("deadline: " + due_dt.strftime("%d %b %H:%M"))
        except ValueError:
            flash("Deadline date format was not understood.", "warning")

    if sets:
        execute("UPDATE reports SET " + ", ".join(sets) + " WHERE id=%s", args + [report_id])
    saved = 0
    if request.files.getlist("photos"):
        saved, errs = save_uploads(request.files.getlist("photos"), report_id, g.user["id"], kind="resolution")
        for e in errs:
            flash(e, "warning")
    if changes or message or saved:
        summary = message
        if changes and internal:
            summary = (message + "\n" if message else "") + "(" + "; ".join(changes) + ")"
        add_report_update(report_id, g.user["id"], report["status"], new_status if "status" in changes else report["status"],
                          summary or ("Updated: " + ", ".join(changes)), internal)
        audit("report_updated", "report", report_id, ", ".join(changes) or "note")
        if not internal:
            fresh = query("SELECT * FROM reports WHERE id=%s", (report_id,), one=True)
            if "status" in changes:
                notify_report_audience(fresh, "Status: %s - %s" % (STATUS_LABELS[new_status], report["title"]),
                                       message[:200] or "The status of your report changed.", skip=g.user["id"])
            elif message:
                notify_report_audience(fresh, "Update on: " + report["title"], message[:200], skip=g.user["id"])
        flash("Report updated.", "success")
    else:
        flash("Nothing to update.", "info")
    return redirect(url_for("report_detail", report_id=report_id))


@app.route("/officer/reports/<int:report_id>/claim", methods=["POST"])
@roles_required("authority", "admin")
def officer_claim(report_id):
    report = query("SELECT * FROM reports WHERE id=%s", (report_id,), one=True)
    if not report or not can_manage_report(g.user, report):
        abort(404)
    if report["assigned_to"] and report["assigned_to"] != g.user["id"]:
        flash("Someone else is already assigned to this report.", "warning")
    else:
        new_status = "assigned" if report["status"] in ("submitted", "under_review") else report["status"]
        execute("UPDATE reports SET assigned_to=%s, status=%s WHERE id=%s", (g.user["id"], new_status, report_id))
        add_report_update(report_id, g.user["id"], report["status"], new_status,
                          "%s took this report and will follow it up." % g.user["full_name"])
        notify_report_audience(report, "An officer is handling your report", report["title"], skip=g.user["id"])
        audit("report_claimed", "report", report_id)
        flash("The report is now assigned to you.", "success")
    return redirect(url_for("report_detail", report_id=report_id))


@app.route("/officer/bulk", methods=["POST"])
@roles_required("authority", "admin")
def officer_bulk():
    ids = [parse_int(i) for i in request.form.getlist("ids")]
    ids = [i for i in ids if i]
    action = request.form.get("bulk_action")
    if not ids or not action:
        flash("Select at least one report and an action.", "warning")
        return redirect(request.referrer or url_for("officer_queue"))
    done = 0
    for rid in ids:
        report = query("SELECT * FROM reports WHERE id=%s", (rid,), one=True)
        if not report or not can_manage_report(g.user, report):
            continue
        if action == "claim" and not report["assigned_to"]:
            status = "assigned" if report["status"] in ("submitted", "under_review") else report["status"]
            execute("UPDATE reports SET assigned_to=%s, status=%s WHERE id=%s", (g.user["id"], status, rid))
            add_report_update(rid, g.user["id"], report["status"], status, "Assigned to " + g.user["full_name"])
            done += 1
        elif action == "review" and report["status"] == "submitted":
            execute("UPDATE reports SET status='under_review' WHERE id=%s", (rid,))
            add_report_update(rid, g.user["id"], "submitted", "under_review", "Report is being reviewed by the office.")
            notify_report_audience(report, "Your report is under review", report["title"], skip=g.user["id"])
            done += 1
        elif action == "urgent":
            execute("UPDATE reports SET priority='urgent', updated_at=updated_at WHERE id=%s", (rid,))
            add_report_update(rid, g.user["id"], report["status"], report["status"], "Priority raised to urgent.", True)
            done += 1
    audit("bulk_" + action, "report", None, "%d reports" % done)
    flash("%d report(s) updated." % done, "success")
    return redirect(request.referrer if request.referrer and is_safe_url(request.referrer) else url_for("officer_queue"))


def reports_csv(rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Tracking code", "Title", "Category", "County", "Village", "Location", "Severity", "Priority",
                     "Status", "Department", "Assigned to", "Upvotes", "Rating", "Created", "Due", "Resolved"])

    def safe(value):
        value = "" if value is None else str(value)
        return "'" + value if value[:1] in ("=", "+", "-", "@") else value

    for r in rows:
        writer.writerow([r["tracking_code"], safe(r["title"]), r["category_name"], r["county_name"], safe(r["village"]),
                         safe(r["location_text"]), r["severity"], r["priority"], STATUS_LABELS[r["status"]],
                         r["department_name"], r["assignee_name"], r["upvotes"], r["rating"], r["created_at"],
                         r["due_at"], r["resolved_at"]])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=civicvoice-reports-%s.csv" % now().strftime("%Y%m%d")})


@app.route("/officer/export.csv")
@roles_required("authority", "admin")
def officer_export():
    scope, args = scope_clause(g.user)
    where, args = build_report_filters(request.args, "r.is_hidden=0 AND " + scope, args, g.user)
    rows = query(REPORT_SELECT + " WHERE " + where + " ORDER BY r.created_at DESC LIMIT 5000", args)
    audit("export_csv", "report", None, "%d rows" % len(rows))
    return reports_csv(rows)


@app.route("/officer/performance")
@roles_required("authority", "admin")
def officer_performance():
    scope, args = scope_clause(g.user)
    rows = query(
        "SELECT u.id, u.full_name, COUNT(r.id) AS handled,"
        " SUM(r.status IN ('resolved','closed')) AS resolved,"
        " SUM(r.status IN ('assigned','in_progress','under_review')) AS active,"
        " AVG(r.rating) AS avg_rating,"
        " AVG(TIMESTAMPDIFF(HOUR, r.created_at, r.resolved_at)) AS avg_hours"
        " FROM users u LEFT JOIN reports r ON r.assigned_to=u.id AND r.is_hidden=0 AND " + scope +
        " WHERE u.role IN ('authority','admin') AND u.is_active=1 GROUP BY u.id ORDER BY resolved DESC, handled DESC", args)
    return render_template("officer_performance.html", rows=rows)


# ---------------------------------------------------------------------------
# PART 7 - administrator: analytics, users, reference data, moderation
# ---------------------------------------------------------------------------
@app.route("/admin")
@roles_required("admin")
def admin_dashboard():
    escalate_overdue()
    stats = officer_stats("1=1", [])
    stats["users"] = scalar("SELECT COUNT(*) FROM users")
    stats["officers"] = scalar("SELECT COUNT(*) FROM users WHERE role='authority' AND is_active=1")
    stats["unassigned"] = scalar("SELECT COUNT(*) FROM reports WHERE assigned_to IS NULL AND is_hidden=0 AND status IN ('submitted','under_review')")
    stats["week"] = scalar("SELECT COUNT(*) FROM reports WHERE created_at > NOW() - INTERVAL 7 DAY")
    by_county = query("SELECT c.name, COUNT(r.id) AS n, SUM(r.status IN ('resolved','closed')) AS done FROM counties c"
                      " LEFT JOIN reports r ON r.county_id=c.id AND r.is_hidden=0 GROUP BY c.id HAVING n>0 ORDER BY n DESC LIMIT 10")
    by_dept = query("SELECT COALESCE(d.name,'Unrouted') AS name, COUNT(*) AS n, SUM(r.status IN ('resolved','closed')) AS done"
                    " FROM reports r LEFT JOIN departments d ON d.id=r.department_id WHERE r.is_hidden=0 GROUP BY d.id ORDER BY n DESC")
    by_status = query("SELECT status, COUNT(*) AS n FROM reports WHERE is_hidden=0 GROUP BY status")
    recent_audit = query("SELECT a.*, u.full_name FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 8")
    return render_template("admin_dashboard.html", stats=stats, by_county=by_county, by_dept=by_dept,
                           by_status=by_status, recent_audit=recent_audit)


@app.route("/api/admin/trend")
@roles_required("admin", "authority")
def api_trend():
    """Reports created vs resolved per day for the last N days (chart data)."""
    days = min(max(parse_int(request.args.get("days"), 30), 7), 180)
    scope, args = scope_clause(g.user)
    created = {str(r["d"]): r["n"] for r in query(
        "SELECT DATE(r.created_at) AS d, COUNT(*) AS n FROM reports r WHERE r.created_at >= CURDATE() - INTERVAL %s DAY AND "
        + scope + " GROUP BY d", [days] + args)}
    resolved = {str(r["d"]): r["n"] for r in query(
        "SELECT DATE(r.resolved_at) AS d, COUNT(*) AS n FROM reports r WHERE r.resolved_at >= CURDATE() - INTERVAL %s DAY AND "
        + scope + " GROUP BY d", [days] + args)}
    labels, c, s = [], [], []
    for i in range(days, -1, -1):
        day = (now() - timedelta(days=i)).strftime("%Y-%m-%d")
        labels.append(day[5:])
        c.append(created.get(day, 0))
        s.append(resolved.get(day, 0))
    return jsonify(labels=labels, created=c, resolved=s)


@app.route("/api/map-points")
def api_map_points():
    """Public, anonymised coordinates for the hotspot view."""
    rows = query("SELECT r.id, r.title, r.latitude, r.longitude, r.severity, r.status, r.village, c.icon FROM reports r"
                 " LEFT JOIN categories c ON c.id=r.category_id WHERE r.latitude IS NOT NULL AND r.is_public=1"
                 " AND r.is_hidden=0 AND r.status IN ('submitted','under_review','assigned','in_progress') ORDER BY r.id DESC LIMIT 300")
    return jsonify([{"id": r["id"], "title": r["title"], "lat": float(r["latitude"]), "lng": float(r["longitude"]),
                     "severity": r["severity"], "village": r["village"], "icon": r["icon"],
                     "url": url_for("report_detail", report_id=r["id"])} for r in rows])


@app.route("/hotspots")
def hotspots():
    rows = query("SELECT co.name AS county, COALESCE(NULLIF(r.village,''),'Unspecified') AS village, COUNT(*) AS n,"
                 " SUM(r.severity IN ('high','critical')) AS serious FROM reports r JOIN counties co ON co.id=r.county_id"
                 " WHERE r.is_hidden=0 AND r.is_public=1 AND r.status IN ('submitted','under_review','assigned','in_progress')"
                 " GROUP BY co.name, village ORDER BY n DESC LIMIT 20")
    return render_template("hotspots.html", rows=rows)


@app.route("/admin/users")
@roles_required("admin")
def admin_users():
    where, args = ["1=1"], []
    q = clean_text(request.args.get("q"), 80)
    if q:
        where.append("(u.full_name LIKE %s OR u.email LIKE %s OR u.phone LIKE %s)")
        args += ["%" + q + "%"] * 3
    if request.args.get("role") in ROLE_LABELS:
        where.append("u.role=%s")
        args.append(request.args["role"])
    sql = ("SELECT u.*, c.name AS county_name, d.name AS department_name,"
           " (SELECT COUNT(*) FROM reports r WHERE r.user_id=u.id) AS report_count FROM users u"
           " LEFT JOIN counties c ON c.id=u.county_id LEFT JOIN departments d ON d.id=u.department_id WHERE ")
    page = parse_int(request.args.get("page"), 1)
    result = paginate("SELECT COUNT(*) FROM users u WHERE " + " AND ".join(where),
                      sql + " AND ".join(where) + " ORDER BY u.created_at DESC", args, page, 20)
    return render_template("admin_users.html", result=result, **lookup_lists())


@app.route("/admin/users/save", methods=["POST"])
@roles_required("admin")
def admin_user_save():
    f = request.form
    uid = parse_int(f.get("id"))
    name = clean_text(f.get("full_name"), 120)
    email = clean_text(f.get("email"), 150).lower()
    role = f.get("role") if f.get("role") in ROLE_LABELS else "citizen"
    county = parse_int(f.get("county_id")) or None
    dept = parse_int(f.get("department_id")) or None
    phone = clean_text(f.get("phone"), 30) or None
    if len(name) < 3 or not is_valid_email(email):
        flash("Name and a valid email are required.", "danger")
        return redirect(url_for("admin_users"))
    if role != "authority":
        dept = None if role == "citizen" else dept
    clash = query("SELECT id FROM users WHERE email=%s AND id<>%s", (email, uid or 0), one=True)
    if clash:
        flash("That email is already used by another account.", "danger")
        return redirect(url_for("admin_users"))
    if uid:
        if uid == g.user["id"] and role != "admin":
            flash("You cannot remove your own administrator role.", "danger")
            return redirect(url_for("admin_users"))
        execute("UPDATE users SET full_name=%s,email=%s,phone=%s,role=%s,county_id=%s,department_id=%s WHERE id=%s",
                (name, email, phone, role, county, dept, uid))
        if f.get("password"):
            error = check_password_strength(f["password"])
            if error:
                flash(error, "danger")
            else:
                execute("UPDATE users SET password_hash=%s WHERE id=%s", (generate_password_hash(f["password"]), uid))
        audit("user_updated", "user", uid, email)
        flash("User updated.", "success")
    else:
        password = f.get("password") or ""
        error = check_password_strength(password)
        if error:
            flash(error, "danger")
            return redirect(url_for("admin_users"))
        uid = execute("INSERT INTO users (full_name,email,phone,password_hash,role,county_id,department_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                      (name, email, phone, generate_password_hash(password), role, county, dept))
        audit("user_created", "user", uid, "%s (%s)" % (email, role))
        flash("User created.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/toggle", methods=["POST"])
@roles_required("admin")
def admin_user_toggle(user_id):
    if user_id == g.user["id"]:
        flash("You cannot deactivate your own account.", "danger")
    else:
        execute("UPDATE users SET is_active=1-is_active, failed_logins=0, locked_until=NULL WHERE id=%s", (user_id,))
        audit("user_toggled", "user", user_id)
        flash("Account status changed.", "success")
    return redirect(request.referrer if request.referrer and is_safe_url(request.referrer) else url_for("admin_users"))


# Generic manager for small reference tables --------------------------------
REFERENCE_TABLES = {
    "counties": {"title": "Counties", "table": "counties",
                 "fields": [("name", "Name", "text", True), ("code", "Code", "text", False)]},
    "departments": {"title": "Departments", "table": "departments",
                    "fields": [("name", "Name", "text", True), ("description", "Description", "text", False),
                               ("contact_email", "Email", "email", False), ("contact_phone", "Phone", "text", False)]},
    "categories": {"title": "Categories", "table": "categories",
                   "fields": [("name", "Name", "text", True), ("icon", "Icon (emoji)", "text", False),
                              ("default_department_id", "Default department", "dept", False),
                              ("sla_hours", "Response time (hours)", "number", True),
                              ("is_emergency", "Emergency category", "check", False),
                              ("is_active", "Active", "check", False)]},
    "contacts": {"title": "Emergency contacts", "table": "emergency_contacts",
                 "fields": [("name", "Name", "text", True), ("phone", "Phone", "text", True),
                            ("description", "Description", "text", False), ("county_id", "County (optional)", "county", False),
                            ("sort_order", "Sort order", "number", False)]},
    "announcements": {"title": "Announcements", "table": "announcements",
                      "fields": [("title", "Title", "text", True), ("body", "Message", "textarea", True),
                                 ("level", "Level", "level", False), ("county_id", "County (blank = everyone)", "county", False),
                                 ("is_active", "Visible", "check", False)]},
}


def reference_value(kind, raw, fields_present):
    if kind == "check":
        return 1 if raw else 0
    if kind == "number":
        return parse_int(raw, 0)
    if kind in ("dept", "county"):
        return parse_int(raw) or None
    if kind == "level":
        return raw if raw in ("info", "warning", "alert") else "info"
    if kind == "textarea":
        return clean_text(raw, 4000, True)
    return clean_text(raw, 255) or None


@app.route("/admin/manage/<entity>", methods=["GET", "POST"])
@roles_required("admin")
def admin_manage(entity):
    cfg = REFERENCE_TABLES.get(entity)
    if not cfg:
        abort(404)
    table = cfg["table"]
    if request.method == "POST":
        action = request.form.get("action")
        row_id = parse_int(request.form.get("id"))
        if action == "delete" and row_id:
            try:
                execute("DELETE FROM `%s` WHERE id=%%s" % table, (row_id,))
                audit("deleted_" + entity, entity, row_id)
                flash("Deleted.", "success")
            except pymysql.MySQLError:
                flash("It could not be deleted because it is in use.", "danger")
            return redirect(url_for("admin_manage", entity=entity))
        values, columns = [], []
        for key, label, kind, required in cfg["fields"]:
            val = reference_value(kind, request.form.get(key), None)
            if required and val in (None, "") and kind != "number":
                flash("%s is required." % label, "danger")
                return redirect(url_for("admin_manage", entity=entity))
            columns.append(key)
            values.append(val)
        if entity == "categories":
            icon_index = columns.index("icon")
            values[icon_index] = values[icon_index] or "📌"
        try:
            if row_id:
                execute("UPDATE `%s` SET %s WHERE id=%%s" % (table, ",".join("`%s`=%%s" % c for c in columns)),
                        values + [row_id])
                audit("updated_" + entity, entity, row_id)
            else:
                new_id = execute("INSERT INTO `%s` (%s) VALUES (%s)" % (
                    table, ",".join("`%s`" % c for c in columns), ",".join(["%s"] * len(columns))), values)
                if entity == "announcements":
                    execute("UPDATE announcements SET created_by=%s WHERE id=%s", (g.user["id"], new_id))
                audit("created_" + entity, entity, new_id)
            flash("Saved.", "success")
        except pymysql.IntegrityError:
            flash("That entry already exists.", "danger")
        return redirect(url_for("admin_manage", entity=entity))
    rows = query("SELECT * FROM `%s` ORDER BY id" % table)
    return render_template("admin_manage.html", entity=entity, cfg=cfg, rows=rows,
                           tables=REFERENCE_TABLES, **lookup_lists())


@app.route("/admin/moderation", methods=["GET", "POST"])
@roles_required("admin")
def admin_moderation():
    if request.method == "POST":
        rid = parse_int(request.form.get("report_id"))
        action = request.form.get("action")
        report = query("SELECT * FROM reports WHERE id=%s", (rid,), one=True)
        if not report:
            abort(404)
        if action == "hide":
            execute("UPDATE reports SET is_hidden=1, updated_at=updated_at WHERE id=%s", (rid,))
            notify(report["user_id"], "Your report was removed by moderators", report["title"])
        elif action == "unhide":
            execute("UPDATE reports SET is_hidden=0, updated_at=updated_at WHERE id=%s", (rid,))
        elif action == "delete":
            media = query("SELECT filename FROM report_media WHERE report_id=%s", (rid,))
            execute("DELETE FROM reports WHERE id=%s", (rid,))
            for m in media:
                try:
                    os.remove(os.path.join(app.config["UPLOAD_FOLDER"], m["filename"]))
                except OSError:
                    pass
        else:
            abort(400)
        audit("moderation_" + action, "report", rid, report["tracking_code"])
        flash("Done.", "success")
        return redirect(url_for("admin_moderation"))
    hidden = query(REPORT_SELECT + " WHERE r.is_hidden=1 ORDER BY r.updated_at DESC LIMIT 50")
    flagged = query(REPORT_SELECT + " WHERE r.is_hidden=0 AND r.ip IN (SELECT ip FROM reports GROUP BY ip HAVING COUNT(*) >= 5)"
                    " ORDER BY r.created_at DESC LIMIT 30")
    comments = query("SELECT c.*, u.full_name, r.title FROM report_comments c JOIN users u ON u.id=c.user_id"
                     " JOIN reports r ON r.id=c.report_id ORDER BY c.created_at DESC LIMIT 15")
    return render_template("admin_moderation.html", hidden=hidden, flagged=flagged, comments=comments)


@app.route("/admin/audit")
@roles_required("admin")
def admin_audit():
    page = parse_int(request.args.get("page"), 1)
    action = clean_text(request.args.get("action"), 60)
    where, args = "1=1", []
    if action:
        where, args = "a.action LIKE %s", ["%" + action + "%"]
    result = paginate("SELECT COUNT(*) FROM audit_log a WHERE " + where,
                      "SELECT a.*, u.full_name FROM audit_log a LEFT JOIN users u ON u.id=a.user_id WHERE " + where +
                      " ORDER BY a.id DESC", args, page, 30)
    return render_template("admin_audit.html", result=result)


@app.route("/admin/settings", methods=["GET", "POST"])
@roles_required("admin")
def admin_settings():
    if request.method == "POST":
        for key in ("site_name", "site_tagline", "contact_email", "footer_note"):
            set_setting(key, clean_text(request.form.get(key), 255))
        for key in ("allow_guest_reports", "allow_registration"):
            set_setting(key, "1" if request.form.get(key) else "0")
        set_setting("escalate_after_hours", str(max(1, parse_int(request.form.get("escalate_after_hours"), 24))))
        audit("settings_changed", "settings")
        flash("Settings saved.", "success")
        return redirect(url_for("admin_settings"))
    return render_template("admin_settings.html", s=get_settings())


@app.route("/admin/export.csv")
@roles_required("admin")
def admin_export():
    where, args = build_report_filters(request.args, "1=1", [], g.user)
    rows = query(REPORT_SELECT + " WHERE " + where + " ORDER BY r.created_at DESC LIMIT 20000", args)
    audit("export_csv_all", "report", None, "%d rows" % len(rows))
    return reports_csv(rows)


# ---------------------------------------------------------------------------
# PART 8 - error pages, health check and entry point
# ---------------------------------------------------------------------------
@app.route("/health")
def health():
    try:
        query("SELECT 1")
        return jsonify(status="ok")
    except pymysql.MySQLError:
        return jsonify(status="database unavailable"), 503


@app.errorhandler(400)
def err_400(e):
    return render_template("error.html", code=400, title="Bad request", message=getattr(e, "description", "")), 400


@app.errorhandler(403)
def err_403(e):
    return render_template("error.html", code=403, title="Not allowed",
                           message="Your account does not have access to this page."), 403


@app.errorhandler(404)
def err_404(e):
    return render_template("error.html", code=404, title="Page not found",
                           message="We could not find what you were looking for."), 404


@app.errorhandler(413)
def err_413(e):
    return render_template("error.html", code=413, title="Upload too large",
                           message="The files you uploaded are too big (limit 25 MB in total)."), 413


@app.errorhandler(500)
def err_500(e):
    log.exception("Server error")
    return render_template("error.html", code=500, title="Something went wrong",
                           message="An unexpected error happened. Please try again."), 500


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=os.environ.get("FLASK_DEBUG") == "1")
