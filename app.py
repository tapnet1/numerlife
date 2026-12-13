"""numer.life — numerology report and lead-capture app.

Foundation: settings, database, security (sessions, CSRF, login rate limit,
security headers), authentication with admin / practitioner roles, and the
management commands used by the deploy.
"""
from __future__ import annotations

import datetime as dt
import functools
import hashlib
import hmac
import logging
import os
import secrets
import dbapi
from dbapi import sqlite as sqlite3  # SQLite, encrypted with SQLCipher when NUMER_DB_KEY is set
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import click
from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("numerlife")

# --------------------------------------------------------------------------
# Settings (all from the environment; on the server they come from .env via
# passenger_wsgi.py). Nothing secret is ever logged or shown to users.
# --------------------------------------------------------------------------
DB = os.environ.get("NUMER_DB") or str(BASE_DIR / "instance" / "numerlife.db")
BASE_URL = (os.environ.get("NUMER_BASE_URL") or "http://localhost:5000").rstrip("/")
NOINDEX = os.environ.get("NUMER_NOINDEX", "1") != "0"
SITE_NAME = "numer.life"
SITE_DESCRIPTION = (
    "Reveal your Life Path, Expression, Soul Urge and Birthday numbers free. "
    "Enter your birth name and date for your personal numerology report."
)

ROLES = ("admin", "practitioner")
LOGIN_WINDOW = dt.timedelta(minutes=15)
LOGIN_MAX_FAILURES_PER_ACCOUNT = 5
LOGIN_MAX_FAILURES_PER_IP = 20
MIN_PASSWORD_LENGTH = 12

_secret = os.environ.get("NUMER_SECRET_KEY")
if not _secret:
    # Local development only: the deploy refuses to run without the key.
    _secret = secrets.token_hex(32)
    log.warning("NUMER_SECRET_KEY is not set; using a temporary key (sessions reset on restart)")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=_secret,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=urlsplit(BASE_URL).scheme == "https" and bool(urlsplit(BASE_URL).hostname),
    SESSION_COOKIE_NAME="numer_session",
    PERMANENT_SESSION_LIFETIME=dt.timedelta(hours=12),
    MAX_CONTENT_LENGTH=100 * 1024,  # uploads over ~120 KB hang at Passenger on this server
)

# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('admin', 'practitioner')),
    display_name  TEXT NOT NULL DEFAULT '',
    invited_by    INTEGER REFERENCES users(id),
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS login_attempts (
    id         INTEGER PRIMARY KEY,
    ip         TEXT NOT NULL,
    email      TEXT NOT NULL COLLATE NOCASE,
    succeeded  INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts (ip, created_at);
CREATE INDEX IF NOT EXISTS idx_login_attempts_email ON login_attempts (email, created_at);

CREATE TABLE IF NOT EXISTS leads (
    id               INTEGER PRIMARY KEY,
    practitioner_id  INTEGER REFERENCES users(id),
    ref_slug         TEXT,
    token            TEXT NOT NULL UNIQUE,
    full_name        TEXT NOT NULL,
    birth_date       TEXT NOT NULL,
    birth_city       TEXT NOT NULL,
    birth_region     TEXT NOT NULL DEFAULT '',
    birth_country    TEXT NOT NULL,
    numbers          TEXT NOT NULL,
    email            TEXT,
    phone            TEXT NOT NULL DEFAULT '',
    consent_report   INTEGER NOT NULL DEFAULT 0,
    marketing_opt_in INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL DEFAULT 'started' CHECK (status IN ('started', 'captured')),
    created_at       TEXT NOT NULL,
    captured_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_leads_practitioner ON leads (practitioner_id, created_at);

CREATE TABLE IF NOT EXISTS invites (
    id          INTEGER PRIMARY KEY,
    token       TEXT NOT NULL UNIQUE,
    inviter_id  INTEGER NOT NULL REFERENCES users(id),
    name        TEXT NOT NULL DEFAULT '',
    email       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_by     INTEGER REFERENCES users(id),
    used_at     TEXT,
    revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_invites_inviter ON invites (inviter_id, created_at);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id              INTEGER PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    endpoint        TEXT NOT NULL UNIQUE,
    p256dh          TEXT NOT NULL,
    auth            TEXT NOT NULL,
    device          TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    last_success_at TEXT,
    failures        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user ON push_subscriptions (user_id);

CREATE TABLE IF NOT EXISTS push_outbox (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    claimed_at TEXT,
    sent_at    TEXT,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_push_outbox_pending ON push_outbox (sent_at, created_at);

CREATE TABLE IF NOT EXISTS avatars (
    user_id    INTEGER PRIMARY KEY REFERENCES users(id),
    image      BLOB NOT NULL,
    version    TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_outbox (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    to_addr    TEXT NOT NULL,
    subject    TEXT NOT NULL,
    body_text  TEXT NOT NULL,
    body_html  TEXT NOT NULL,
    headers    TEXT NOT NULL DEFAULT '{}',
    lead_id    INTEGER,
    user_id    INTEGER,
    created_at TEXT NOT NULL,
    claimed_at TEXT,
    sent_at    TEXT,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_email_outbox_pending ON email_outbox (sent_at, created_at);

CREATE TABLE IF NOT EXISTS email_events (
    id         INTEGER PRIMARY KEY,
    track      TEXT NOT NULL,
    event      TEXT NOT NULL CHECK (event IN ('open', 'click', 'unsubscribe')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_events_track ON email_events (track, event);

CREATE TABLE IF NOT EXISTS ledger (
    id             INTEGER PRIMARY KEY,
    user_id        INTEGER NOT NULL REFERENCES users(id),
    kind           TEXT NOT NULL,
    amount_cents   INTEGER NOT NULL,
    currency       TEXT NOT NULL DEFAULT 'CAD',
    source_user_id INTEGER REFERENCES users(id),
    reference      TEXT NOT NULL UNIQUE,
    note           TEXT NOT NULL DEFAULT '',
    created_by     INTEGER REFERENCES users(id),
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger (user_id, created_at);
CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;

CREATE TABLE IF NOT EXISTS readings (
    id              INTEGER PRIMARY KEY,
    lead_id         INTEGER NOT NULL REFERENCES leads(id),
    practitioner_id INTEGER REFERENCES users(id),
    kind            TEXT NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'online',
    scheduled_at    TEXT NOT NULL,
    duration_min    INTEGER NOT NULL DEFAULT 60,
    status          TEXT NOT NULL DEFAULT 'scheduled',
    notes           TEXT NOT NULL DEFAULT '',
    params          TEXT NOT NULL DEFAULT '{}',
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT NOT NULL,
    updated_at      TEXT,
    completed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_readings_lead ON readings (lead_id, scheduled_at);
CREATE INDEX IF NOT EXISTS idx_readings_when ON readings (status, scheduled_at);

CREATE TABLE IF NOT EXISTS busy_feeds (
    user_id     INTEGER PRIMARY KEY REFERENCES users(id),
    url         TEXT NOT NULL,                       -- practitioner's private calendar link (encrypted)
    added_at    TEXT NOT NULL,
    fetched_at  TEXT,
    ok_at       TEXT,                                -- last successful read
    error       TEXT,
    events      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS busy_times (                -- busy blocks only: no titles, places or guests
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    starts_at   TEXT NOT NULL,                       -- UTC
    ends_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_busy_times_user ON busy_times (user_id, starts_at);

CREATE TABLE IF NOT EXISTS bookings (
    id                INTEGER PRIMARY KEY,
    lead_id           INTEGER NOT NULL REFERENCES leads(id),
    practitioner_id   INTEGER NOT NULL REFERENCES users(id),
    reading_id        INTEGER REFERENCES readings(id),     -- the scheduled reading, once paid
    token             TEXT NOT NULL UNIQUE,                -- client's appointment page /b/<token>
    starts_at         TEXT NOT NULL,                       -- UTC, as booked (the reading has the current time)
    tz                TEXT NOT NULL,                       -- practitioner's time zone when booked
    duration_min      INTEGER NOT NULL,
    kind              TEXT NOT NULL,
    mode              TEXT NOT NULL,
    amount_cents      INTEGER NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'CAD',
    status            TEXT NOT NULL DEFAULT 'pending',     -- pending | paid | cancelled | abandoned | refunded
    conflict          INTEGER NOT NULL DEFAULT 0,          -- paid after the time was taken: practitioner reschedules
    paypal_account    TEXT NOT NULL DEFAULT 'tapnet',
    paypal_order_id   TEXT UNIQUE,
    paypal_capture_id TEXT,
    payer_email       TEXT,
    held_until        TEXT,                                -- the time is held while the client pays
    sequence          INTEGER NOT NULL DEFAULT 0,          -- calendar file version (moves, cancellation)
    reminded_day_for  TEXT,                                -- reminders are tied to the time they were for
    reminded_hour_for TEXT,
    paid_at           TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_bookings_lead ON bookings (lead_id);
CREATE INDEX IF NOT EXISTS idx_bookings_practitioner ON bookings (practitioner_id, status, starts_at);

CREATE TABLE IF NOT EXISTS calendars (
    id              INTEGER PRIMARY KEY,
    lead_id         INTEGER NOT NULL UNIQUE REFERENCES leads(id),
    practitioner_id INTEGER REFERENCES users(id),
    kind            TEXT NOT NULL CHECK (kind IN ('numerology', 'magialogia')),
    lang            TEXT NOT NULL DEFAULT 'en',
    token           TEXT NOT NULL UNIQUE,
    params          TEXT NOT NULL DEFAULT '{}',
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS calendar_months (
    calendar_id  INTEGER NOT NULL REFERENCES calendars(id),
    month        TEXT NOT NULL,
    intro        TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    PRIMARY KEY (calendar_id, month)
);

CREATE TABLE IF NOT EXISTS calendar_notes (
    calendar_id INTEGER NOT NULL REFERENCES calendars(id),
    day         TEXT NOT NULL,
    text        TEXT NOT NULL,
    PRIMARY KEY (calendar_id, day)
);

CREATE TABLE IF NOT EXISTS calendar_content (
    practitioner_id INTEGER NOT NULL REFERENCES users(id),
    lang            TEXT NOT NULL,
    number          INTEGER NOT NULL,
    title           TEXT NOT NULL DEFAULT '',
    focus           TEXT NOT NULL DEFAULT '',
    avoid           TEXT NOT NULL DEFAULT '',
    lucky           TEXT NOT NULL DEFAULT '',
    color           TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (practitioner_id, lang, number)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS form_attempts (
    id         INTEGER PRIMARY KEY,
    ip_hash    TEXT NOT NULL,
    kind       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_form_attempts ON form_attempts (ip_hash, kind, created_at);

CREATE TABLE IF NOT EXISTS orders (
    id                INTEGER PRIMARY KEY,
    lead_id           INTEGER NOT NULL REFERENCES leads(id),
    practitioner_id   INTEGER REFERENCES users(id),
    product           TEXT NOT NULL DEFAULT 'full_report',
    amount_cents      INTEGER NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'CAD',
    status            TEXT NOT NULL DEFAULT 'pending',  -- pending | paid | delivered | refunded | cancelled
    paypal_order_id   TEXT UNIQUE,
    paypal_capture_id TEXT UNIQUE,
    payer_email       TEXT NOT NULL DEFAULT '',
    token             TEXT NOT NULL UNIQUE,             -- client's private link /p/<token>
    draft             TEXT,                             -- the practitioner's edited reading (JSON)
    created_at        TEXT NOT NULL,
    paid_at           TEXT,
    delivered_at      TEXT,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_lead ON orders (lead_id, status);
CREATE INDEX IF NOT EXISTS idx_orders_practitioner ON orders (practitioner_id, status);

CREATE TABLE IF NOT EXISTS feedback_journals (
    id          INTEGER PRIMARY KEY,
    lead_id     INTEGER NOT NULL UNIQUE REFERENCES leads(id),
    token       TEXT NOT NULL UNIQUE,                 -- client's private link /f/<token>
    created_at  TEXT NOT NULL,
    invited_at  TEXT
);

CREATE TABLE IF NOT EXISTS referral_rewards (
    id               INTEGER PRIMARY KEY,
    referrer_lead_id INTEGER NOT NULL REFERENCES leads(id),
    friend_lead_id   INTEGER NOT NULL UNIQUE REFERENCES leads(id),
    months           INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    applied_at       TEXT                            -- added to the referrer's calendar access
);

CREATE TABLE IF NOT EXISTS invoices (
    id                INTEGER PRIMARY KEY,
    user_id           INTEGER NOT NULL REFERENCES users(id),
    period            TEXT NOT NULL,                  -- YYYY-MM
    fee_cents         INTEGER NOT NULL,               -- 25% fees owed (net of what TAPNET owes them)
    plan_cents        INTEGER NOT NULL DEFAULT 0,     -- CAD $5 practitioner plan
    amount_cents      INTEGER NOT NULL,
    lines             TEXT NOT NULL,                  -- JSON [{name, cents}]
    status            TEXT NOT NULL,                  -- draft | sent | paid | cancelled
    paypal_invoice_id TEXT,
    paypal_status     TEXT,
    view_url          TEXT,
    due_date          TEXT,
    sent_at           TEXT,
    reminded_at       TEXT,
    paid_at           TEXT,
    last_error        TEXT,
    created_at        TEXT NOT NULL,
    UNIQUE (user_id, period)
);

CREATE TABLE IF NOT EXISTS paypal_plans (
    account_key TEXT NOT NULL,                      -- tapnet | user:<id>
    env         TEXT NOT NULL,
    client_id   TEXT NOT NULL,
    product_id  TEXT NOT NULL,
    plan_id     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (account_key, env, client_id)
);

CREATE TABLE IF NOT EXISTS calendar_subscriptions (
    id                     INTEGER PRIMARY KEY,
    calendar_id            INTEGER NOT NULL REFERENCES calendars(id),
    lead_id                INTEGER NOT NULL REFERENCES leads(id),
    practitioner_id        INTEGER REFERENCES users(id),
    paypal_account         TEXT NOT NULL,           -- tapnet | user:<id>
    paypal_subscription_id TEXT UNIQUE,
    status                 TEXT NOT NULL,           -- CREATED, APPROVAL_PENDING, ACTIVE, SUSPENDED, CANCELLED, EXPIRED, FAILED, ABANDONED
    paid_cents             INTEGER NOT NULL DEFAULT 0,
    next_billing           TEXT,
    alerted_at             TEXT,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS journal_replies (
    id         INTEGER PRIMARY KEY,
    entry_id   INTEGER NOT NULL REFERENCES feedback_entries(id),
    lead_id    INTEGER NOT NULL REFERENCES leads(id),
    author     TEXT NOT NULL,                       -- client | staff
    user_id    INTEGER REFERENCES users(id),        -- staff author
    body       TEXT NOT NULL,
    tz         TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_replies_entry ON journal_replies (entry_id);

CREATE TABLE IF NOT EXISTS reviews (
    id              INTEGER PRIMARY KEY,
    lead_id         INTEGER UNIQUE REFERENCES leads(id),  -- NULL once the client is deleted (published reviews stay)
    practitioner_id INTEGER NOT NULL REFERENCES users(id),
    token           TEXT NOT NULL UNIQUE,                 -- client's private review page /review/<token>
    lang            TEXT NOT NULL DEFAULT 'en',
    requested_at    TEXT NOT NULL,
    requested_by    INTEGER REFERENCES users(id),
    emailed_at      TEXT,
    rating          INTEGER CHECK (rating BETWEEN 1 AND 5),
    body            TEXT NOT NULL DEFAULT '',
    name_style      TEXT NOT NULL DEFAULT 'first_initial', -- first_initial | first_name | anonymous
    public_name     TEXT NOT NULL DEFAULT '',             -- name as shown publicly (snapshot)
    allow_public    INTEGER NOT NULL DEFAULT 0,           -- client agreed it may be shown on the profile
    status          TEXT NOT NULL DEFAULT 'requested',    -- requested | submitted | published | hidden
    submitted_at    TEXT,
    published_at    TEXT,
    seen_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_reviews_practitioner ON reviews (practitioner_id, status);

CREATE TABLE IF NOT EXISTS client_pages (
    id           INTEGER PRIMARY KEY,
    lead_id      INTEGER NOT NULL UNIQUE REFERENCES leads(id),
    token        TEXT NOT NULL UNIQUE,                -- client's private page /me/<token>
    created_at   TEXT NOT NULL,
    emailed_at   TEXT,                                -- last emailed by the practitioner
    announced_at TEXT                                 -- calendar/journal announcement sent
);

CREATE TABLE IF NOT EXISTS feedback_entries (
    id           INTEGER PRIMARY KEY,
    lead_id      INTEGER NOT NULL REFERENCES leads(id),
    session_kind TEXT,                                -- order | reading (what the feedback is about)
    session_id   INTEGER,
    session_date TEXT,                                -- YYYY-MM-DD, for "Day 3 after"
    entry_date   TEXT NOT NULL,                       -- the day the client is writing about
    feeling      INTEGER CHECK (feeling BETWEEN 1 AND 5),
    body         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    seen_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_feedback_lead ON feedback_entries (lead_id, entry_date);

CREATE TABLE IF NOT EXISTS report_content (
    practitioner_id INTEGER NOT NULL REFERENCES users(id),
    lang            TEXT NOT NULL,
    position        TEXT NOT NULL,
    number          INTEGER NOT NULL,
    title           TEXT NOT NULL DEFAULT '',
    meaning         TEXT NOT NULL DEFAULT '',
    strengths       TEXT NOT NULL DEFAULT '',
    challenges      TEXT NOT NULL DEFAULT '',
    lesson          TEXT NOT NULL DEFAULT '',
    affirmation     TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (practitioner_id, lang, position, number)
);
"""

# Columns added after a table first shipped: (table, column, definition).
# initialize() adds any that are missing, so existing databases upgrade in place.
ADDED_COLUMNS = (
    ("users", "slug", "TEXT"),
    ("users", "profile", "TEXT NOT NULL DEFAULT '{}'"),  # practitioner contact card (JSON)
    ("users", "round_robin", "INTEGER NOT NULL DEFAULT 1"),  # receives visitors without a link
    ("users", "round_robin_at", "TEXT"),                     # last time one was assigned
    ("users", "email_alerts", "INTEGER NOT NULL DEFAULT 1"),  # email me when a lead unlocks
    ("users", "email_nudges", "INTEGER NOT NULL DEFAULT 1"),  # reminder emails about waiting leads
    ("users", "nudged_at", "TEXT"),
    ("leads", "nudged_at", "TEXT"),                          # follow-up email sent to the visitor
    ("invites", "emailed_at", "TEXT"),                       # invitation last emailed by numer.life
    ("users", "team_of", "INTEGER REFERENCES users(id)"),     # team member: works on this practitioner's leads
    ("users", "plan", "TEXT NOT NULL DEFAULT 'none'"),       # none | complimentary | active | past_due | cancelled
    ("users", "paid_through", "TEXT"),                       # subscription paid up to this date (YYYY-MM-DD)
    ("leads", "source", "TEXT NOT NULL DEFAULT 'link'"),     # link | round_robin | none
    ("leads", "stage", "TEXT NOT NULL DEFAULT 'new'"),   # practitioner's pipeline: new/contacted/client/archived
    ("leads", "notes", "TEXT NOT NULL DEFAULT ''"),       # practitioner's private notes
    ("leads", "viewed_at", "TEXT"),                       # first opened by the practitioner
    ("leads", "updated_at", "TEXT"),
    ("calendars", "email_freq", "TEXT NOT NULL DEFAULT 'none'"),  # none | daily | monthly
    ("calendars", "last_emailed", "TEXT"),                     # YYYY-MM-DD (daily) or YYYY-MM (monthly) last queued
    ("calendar_months", "emailed_at", "TEXT"),                 # client told this month is published
    ("calendars", "email_opt_out", "INTEGER NOT NULL DEFAULT 0"),  # client stopped all calendar email
    ("leads", "lang", "TEXT"),                               # visitor's language for emails (en | es)
    ("leads", "series_step", "INTEGER NOT NULL DEFAULT 0"),  # follow-up series: next step to send
    ("leads", "series_sent_at", "TEXT"),
    ("leads", "client_at", "TEXT"),                          # first time the lead was marked a client
    ("leads", "client_seen_at", "TEXT"),                     # client last opened one of their pages (daily)
    ("users", "totp_secret", "TEXT"),                        # two-step sign-in secret (encrypted)
    ("users", "totp_enabled_at", "TEXT"),
    ("users", "totp_last_step", "INTEGER"),                  # last code used (each code works once)
    ("users", "features_emailed_at", "TEXT"),                # practitioner features email sent
    ("email_outbox", "campaign", "TEXT"),                    # series step key
    ("email_outbox", "track", "TEXT"),                       # open/click tracking token
    ("feedback_entries", "source", "TEXT NOT NULL DEFAULT 'feedback'"),  # feedback | calendar (day journal)
    ("feedback_entries", "tz", "TEXT"),
    ("calendars", "access_until", "TEXT"),                    # last day the client can see (free 30 days, plan)
    ("leads", "ref_code", "TEXT"),                            # client's referral code (?r=)
    ("leads", "referred_by", "INTEGER"),                      # lead id of the client who referred them
    ("calendars", "journal_shared", "INTEGER NOT NULL DEFAULT 1"),  # client shares journal notes with practitioner
    ("calendars", "send_hour", "INTEGER"),                    # daily email hour learned from opens (local)
    ("calendars", "send_hour_set_at", "TEXT"),                # first time it was adjusted (before/after rates)
    ("calendars", "send_hour_checked_at", "TEXT"),
    ("users", "paypal_env", "TEXT"),                          # practitioner's own PayPal: sandbox | live
    ("users", "paypal_client_id", "TEXT"),
    ("users", "paypal_secret", "TEXT"),                       # encrypted (secretbox)
    ("users", "paypal_connected_at", "TEXT"),
    ("orders", "paypal_account", "TEXT NOT NULL DEFAULT 'tapnet'"),  # who was paid: tapnet | user:<id>
    ("users", "report_method", "TEXT NOT NULL DEFAULT 'classic'"),  # classic | kdp (Karma, Destiny, Personality)
    ("users", "name_totalling", "TEXT NOT NULL DEFAULT 'whole'"),   # whole | per_name
    ("users", "y_rule", "TEXT NOT NULL DEFAULT 'standard'"),        # standard | always | never
    ("leads", "report", "TEXT"),
    ("users", "report_lang", "TEXT NOT NULL DEFAULT 'en'"),  # language of report texts: en | es
    ("users", "booking", "TEXT"),                             # online booking settings (JSON, bookings.py)
    ("leads", "client_contact", "TEXT"),  # names, home address and consent for the Healy contact card (JSON)  # the report's method and numbers (JSON), fixed when the report is made
)

REQUIRED_TABLES = {"users", "login_attempts", "leads", "form_attempts", "invites",
                   "push_subscriptions", "push_outbox", "avatars", "email_outbox", "settings", "ledger",
                   "calendars", "calendar_months", "calendar_notes", "calendar_content", "readings", "email_events",
                   "report_content", "orders"}


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    import dbapi
    connection = dbapi.connect(path or DB, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextmanager
def open_db(path: str | None = None):
    """Connection that commits on success, rolls back on error, and always closes."""
    connection = connect(path)
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize(path: str | None = None) -> None:
    """Create missing tables. Safe to run on every deploy."""
    db_path = Path(path or DB)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with open_db(str(db_path)) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA)
        for table, column, definition in ADDED_COLUMNS:
            existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_slug ON users (slug)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_email_outbox_track ON email_outbox (track)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_leads_ref_code ON leads (ref_code)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_leads_referred_by ON leads (referred_by)")
        # Calendars started before access limits existed (2026-11-18) get their 30 free days from then.
        connection.execute("UPDATE calendars SET access_until = '2026-12-18' WHERE access_until IS NULL"
                           " AND created_at < '2026-11-18T13:00'")
    try:
        db_path.chmod(0o600)
    except OSError:
        pass


def db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


# --------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------
def create_user(email: str, password: str, role: str, display_name: str = "",
                invited_by: int | None = None, path: str | None = None,
                slug: str | None = None) -> int:
    email = email.strip()
    if role not in ROLES:
        raise ValueError("Unknown role")
    if "@" not in email or len(email) > 254:
        raise ValueError("Enter a valid email address")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    with open_db(path) as connection:
        cursor = connection.execute(
            "INSERT INTO users (email, password_hash, role, display_name, invited_by, slug, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (email, generate_password_hash(password), role, display_name.strip(),
             invited_by, slug, iso(now_utc())),
        )
        return cursor.lastrowid


def workspace_owner_id(user) -> int:
    """Whose leads and link this user works with: a team member works on their practitioner's."""
    return user["team_of"] or user["id"]


def is_team_member(user) -> bool:
    return bool(user is not None and user["team_of"])


app.jinja_env.globals["is_team_member"] = is_team_member


def current_user() -> sqlite3.Row | None:
    if "user" not in g:
        g.user = None
        user_id = session.get("user_id")
        if user_id is not None:
            row = db().execute(
                "SELECT id, email, role, display_name, team_of FROM users WHERE id = ? AND is_active = 1",
                (user_id,),
            ).fetchone()
            if row is None:
                session.clear()
            g.user = row
    return g.user


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def role_required(*roles):
    def decorator(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            user = current_user()
            if user is None:
                return redirect(url_for("login", next=request.path))
            if user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


# --------------------------------------------------------------------------
# CSRF: one token per session, required on every state-changing request.
# --------------------------------------------------------------------------
def csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def _canonical_host():
    """Send www.numer.life to numer.life (Passenger serves both names)."""
    canonical = BASE_URL.split("://", 1)[-1].split("/", 1)[0]
    host = request.host.lower()
    if host == "www." + canonical and not canonical.startswith("www."):
        query = request.query_string.decode("latin-1")
        return redirect(BASE_URL + request.path + ("?" + query if query else ""), code=301)
    return None


@app.before_request
def _csrf_protect():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    expected = session.get("csrf_token") or ""
    if not expected or not hmac.compare_digest(sent, expected):
        abort(400, description="Your session expired. Please reload the page and try again.")


# --------------------------------------------------------------------------
# Response headers
# --------------------------------------------------------------------------
@app.after_request
def _security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "form-action 'self' https://www.paypal.com https://www.sandbox.paypal.com; frame-ancestors 'none'; base-uri 'self'; manifest-src 'self'; worker-src 'self'",
    )
    if app.config["SESSION_COOKIE_SECURE"]:
        response.headers.setdefault("Strict-Transport-Security", "max-age=86400")
    if NOINDEX or request.endpoint in ("report", "unlock_report", "start_report", "unsubscribe",
                                         "calendar_public", "calendar_pdf", "order_public", "order_pdf",
                                         "buy_report", "paypal_return", "paypal_cancel"):
        # Personal report pages are never indexed, even after launch.
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if (session.get("user_id") and request.endpoint not in ("avatar", "static")) or request.endpoint in ("login", "report", "unlock_report", "start_report",
                                                                  "calendar_public", "calendar_pdf", "order_public",
                                                                  "order_pdf", "buy_report", "paypal_return",
                                                                  "paypal_cancel"):
        response.headers["Cache-Control"] = "no-store"  # signed-in pages never cached
    return response


@app.context_processor
def _template_globals():
    return {
        "site_name": SITE_NAME,
        "site_description": SITE_DESCRIPTION,
        "base_url": BASE_URL,
        "noindex": NOINDEX,
        "user": current_user(),
        "year": now_utc().year,
    }


# --------------------------------------------------------------------------
# Login rate limiting
# --------------------------------------------------------------------------
def client_ip() -> str:
    """The visitor's address as a keyed hash: enough to rate-limit, never stored in the clear."""
    key = app.config["SECRET_KEY"].encode()
    address = (request.remote_addr or "unknown").encode()
    return hmac.new(key, address, hashlib.sha256).hexdigest()[:32]


def login_blocked(ip: str, email: str) -> bool:
    since = iso(now_utc() - LOGIN_WINDOW)
    connection = db()
    per_account = connection.execute(
        "SELECT COUNT(*) FROM login_attempts WHERE email = ? AND succeeded = 0 AND created_at >= ?",
        (email, since),
    ).fetchone()[0]
    per_ip = connection.execute(
        "SELECT COUNT(*) FROM login_attempts WHERE ip = ? AND succeeded = 0 AND created_at >= ?",
        (ip, since),
    ).fetchone()[0]
    return per_account >= LOGIN_MAX_FAILURES_PER_ACCOUNT or per_ip >= LOGIN_MAX_FAILURES_PER_IP


def record_login_attempt(ip: str, email: str, succeeded: bool) -> None:
    connection = db()
    connection.execute(
        "INSERT INTO login_attempts (ip, email, succeeded, created_at) VALUES (?, ?, ?, ?)",
        (ip, email, 1 if succeeded else 0, iso(now_utc())),
    )
    # Keep the table small: attempts older than a day are no longer useful.
    connection.execute(
        "DELETE FROM login_attempts WHERE created_at < ?",
        (iso(now_utc() - dt.timedelta(days=1)),),
    )
    connection.commit()


def safe_next(target: str | None) -> str | None:
    """Only allow redirects to a path on this site."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None


# A real hash to compare against when the email is unknown, so response time
# doesn't reveal which emails have accounts.
_DUMMY_HASH = generate_password_hash(secrets.token_hex(16))

# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.get("/health")
def health():
    try:
        tables = {row[0] for row in db().execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error:
        return {"status": "error", "database": "unavailable"}, 503
    if not REQUIRED_TABLES <= tables:
        return {"status": "error", "database": "not initialized"}, 503
    return {"status": "ok"}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if current_user() is not None:
            return redirect(url_for("dashboard"))
        return render_template("login.html", next=safe_next(request.args.get("next")),
                               email=(request.args.get("email") or "")[:254])

    email = (request.form.get("email") or "").strip()[:254]
    password = request.form.get("password") or ""
    next_url = safe_next(request.form.get("next"))
    ip = client_ip()

    if login_blocked(ip, email):
        flash("Too many failed attempts. Please wait 15 minutes and try again.", "error")
        return render_template("login.html", email=email, next=next_url), 429

    row = db().execute(
        "SELECT id, password_hash FROM users WHERE email = ? AND is_active = 1", (email,)
    ).fetchone()
    valid = check_password_hash(row["password_hash"] if row else _DUMMY_HASH, password) and row is not None
    record_login_attempt(ip, email, valid)

    if not valid:
        flash("Email or password is incorrect.", "error")
        return render_template("login.html", email=email, next=next_url), 401

    import two_step
    if two_step.enabled(row["id"]):
        return two_step.start_pending(row["id"], next_url)
    session.clear()  # new session on login (prevents session fixation)
    session.permanent = True
    session["user_id"] = row["id"]
    connection = db()
    connection.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (iso(now_utc()), row["id"]))
    connection.commit()
    return redirect(next_url or url_for("dashboard"))


@app.post("/logout")
def logout():
    session.clear()
    flash("You're signed out.", "info")
    return redirect(url_for("login"))


@app.get("/admin")
@role_required("admin")
def admin():
    users = db().execute(
        "SELECT users.id, users.email, users.role, users.display_name, users.slug, users.is_active,"
        " users.created_at, users.last_login_at, users.team_of, owner.display_name AS team_owner"
        " FROM users LEFT JOIN users AS owner ON owner.id = users.team_of ORDER BY users.created_at"
    ).fetchall()
    return render_template("admin.html", users=users)


@app.get("/robots.txt")
def robots():
    if NOINDEX:
        body = "User-agent: *\nDisallow: /\n"
    else:
        body = ("User-agent: *\nDisallow: /admin\nDisallow: /dashboard\nDisallow: /login\n"
                "Disallow: /r/\nDisallow: /p/\nDisallow: /f/\nDisallow: /b/\nDisallow: /me/\n" f"Sitemap: {BASE_URL}/sitemap.xml\n")
    return body, 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.get("/favicon.ico")
def favicon():
    return app.send_static_file("favicon.ico")


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(413)
@app.errorhandler(429)
def _client_error(error):
    return render_template("error.html", code=error.code,
                           message=getattr(error, "description", "")), error.code


ERROR_LOG = Path(os.environ.get("NUMER_ERROR_LOG") or Path(__file__).resolve().parent / "logs" / "app-errors.log")


def _record_error(error) -> None:
    """Append the traceback (code lines only; never request data or settings) to logs/app-errors.log."""
    import traceback

    original = getattr(error, "original_exception", None) or error
    try:
        ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ERROR_LOG.open("a", encoding="utf-8") as handle:
            # The route pattern (e.g. /r/<token>), never the real path: report, invite and
            # unsubscribe links carry secret tokens.
            route = request.url_rule.rule if request.url_rule is not None else "(no matching route)"
            handle.write(f"--- {iso(now_utc())} {request.method} {route}\n")
            handle.write("".join(traceback.format_exception(type(original), original, original.__traceback__)))
    except Exception:
        log.exception("Could not write the error log")


@app.errorhandler(500)
def _server_error(error):
    _record_error(error)
    return render_template("error.html", code=500,
                           message="Something went wrong on our side."), 500


# --------------------------------------------------------------------------
# Management commands:  flask --app app init-db | create-owner
# --------------------------------------------------------------------------
@app.cli.command("init-db")
def init_db_command():
    """Create missing database tables (safe to re-run)."""
    initialize()
    click.echo("Database initialized.")


def restore_database(backup_name: str) -> str:
    """Restore the live database from one of its timestamped backups, online.

    Uses SQLite's backup API in both directions, so it is safe while Passenger
    workers hold connections and while WAL files exist. The current database is
    saved first as <db>.before-restore.<stamp>.bak.
    """
    live = Path(DB)
    backup = live.with_name(Path(backup_name).name)  # only files next to the database
    if not (backup.name.startswith(live.name + ".") and backup.name.endswith(".bak")) or not backup.is_file():
        raise ValueError("Pick a backup file listed next to the database (name ends in .bak)")
    stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
    safety = live.with_name(f"{live.name}.before-restore.{stamp}.bak")
    for source_path, target_path in ((live, safety), (backup, live)):
        source, target = dbapi.connect(str(source_path)), dbapi.connect(str(target_path))
        try:
            source.backup(target)
            if target_path == live:
                target.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Integrity check failed after restore")
        finally:
            target.close()
            source.close()
    safety.chmod(0o600)
    return safety.name


@app.cli.command("restore-db")
@click.argument("backup_name")
def restore_db_command(backup_name):
    """Restore the database from a backup file name (e.g. numerlife.db.20261012T160000Z.bak)."""
    try:
        saved = restore_database(backup_name)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    click.echo(f"Database restored. The previous version was saved as {saved}.")
    click.echo("Now restart the app: touch tmp/restart.txt")


@app.cli.command("create-owner")
@click.option("--email", prompt=True)
@click.option("--name", "display_name", prompt="Display name", default="")
@click.password_option()
def create_owner_command(email, display_name, password):
    """Create an admin account."""
    initialize()
    try:
        create_user(email, password, "admin", display_name)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    except sqlite3.IntegrityError:
        raise click.ClickException("An account with that email already exists.")
    click.echo("Admin account created.")


# Public report form and practitioner links. Imported last: it uses the helpers above,
# and its catch-all /<slug> route must not shadow anything defined here.
import intake  # noqa: E402,F401
import workspace  # noqa: E402,F401  (dashboard and leads for signed-in practitioners)
import practitioner_profile  # noqa: E402,F401  (profile, password, QR share kit)
import invites  # noqa: E402,F401  (practitioner invitations and referrals)
import notify  # noqa: E402,F401  (PWA manifest, service worker, push notifications)
import public_profiles  # noqa: E402,F401  (profile photos, public practitioner pages)
import emails  # noqa: E402,F401  (report emails, lead alerts, nudges, unsubscribe)
import billing  # noqa: E402,F401  (plans, referral tree, CAD credits ledger)
import admin_accounts  # noqa: E402,F401  (add practitioners, passwords, team members)
import calendars  # noqa: E402,F401  (personal calendars: editor, client page, PDF)
import readings  # noqa: E402,F401  (client record: scheduled and logged readings)
import calendar_mail  # noqa: E402,F401  (daily / monthly calendar emails)
import lead_series  # noqa: E402,F401  (follow-up email series with open/click tracking)
import reports  # noqa: E402,F401  (report texts editor and the full written reading)
import orders  # noqa: E402,F401  (paid full reports: PayPal checkout, review, delivery)
import healy_contact  # noqa: E402,F401  (client contact card for the Healy app, via Contacts)
import password_reset  # noqa: E402,F401  (forgot password: emailed one-time reset link)
import feedback  # noqa: E402,F401  (client feedback journal in the days after a reading)
import calendar_journal  # noqa: E402,F401  (day journal: client notes on any calendar day)
import client_page  # noqa: E402,F401  (client page /me/<token>: report, calendar, readings)
import retention  # noqa: E402,F401  (deletes inactive clients after a year; client visit tracking)
import two_step  # noqa: E402,F401  (authenticator-app codes at sign-in)
import reviews  # noqa: E402,F401  (client reviews: request, collect, approve, show on profile)
import practitioner_news  # noqa: E402,F401  (features email to practitioners)
import practitioner_paypal  # noqa: E402,F401  (practitioners connect their own PayPal)
import calendar_access  # noqa: E402,F401  (free 30 days, then the yearly plan)
import calendar_subscriptions  # noqa: E402,F401  (CAD $250 yearly plan via PayPal)
import invoicing  # noqa: E402,F401  (monthly 25% invoice from TAPNET's PayPal)
import calendar_send_time  # noqa: E402,F401  (daily email at the time each client reads it)
import client_referrals  # noqa: E402,F401  (clients share their link; friends who join are tracked)
import journal_inbox  # noqa: E402,F401  (practitioner's journal inbox: clients on the left, notes on the right)
import bookings  # noqa: E402,F401  (clients book and pay for sessions; reminders, add to calendar)
import calendar_sync  # noqa: E402,F401  (practitioner's calendar link blocks busy booking times)
import appointments  # noqa: E402,F401  (practitioner's upcoming appointments, add to my calendar)
