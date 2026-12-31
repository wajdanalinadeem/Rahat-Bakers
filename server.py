#!/usr/bin/env python3
"""Minimal, zero-dependency restaurant web app server.

Uses only the Python standard library (http.server + sqlite3).
Run: python server.py
Env vars:
  HOST (default: 0.0.0.0)
  PORT (default: 8000)
  DATA_DIR (default: ./data)
  OWNER_USER (default: owner)
  OWNER_PASSWORD (default: owner123)
  STAFF_USER (default: staff)
  STAFF_PASSWORD (default: staff123)
  COOKIE_SECURE (set 1 when behind HTTPS, auto-enabled via X-Forwarded-Proto: https)
  TRUST_PROXY (set 1 to read client IP from X-Forwarded-For for rate limiting)
  BACKUP_INTERVAL_HOURS (default: 24, set 0 to disable background schedule)
  BACKUP_KEEP_COUNT (default: 14)
"""

from __future__ import annotations

import base64
import binascii
import collections
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import tarfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data")).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
BACKUP_DIR = DATA_DIR / "backups"
DB_PATH = DATA_DIR / "restaurant.db"

DEFAULT_OWNER_USER = os.environ.get("OWNER_USER", "owner").strip() or "owner"
DEFAULT_OWNER_PASSWORD = os.environ.get("OWNER_PASSWORD", "owner123")
DEFAULT_STAFF_USER = os.environ.get("STAFF_USER", "staff").strip() or "staff"
DEFAULT_STAFF_PASSWORD = os.environ.get("STAFF_PASSWORD", "staff123")
SESSION_MAX_AGE_SECONDS = 7 * 24 * 60 * 60  # 7 days
BACKUP_INTERVAL_HOURS = float(os.environ.get("BACKUP_INTERVAL_HOURS", "24") or "24")
BACKUP_KEEP_COUNT = max(1, int(os.environ.get("BACKUP_KEEP_COUNT", "14") or "14"))
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"
FORCE_SECURE_COOKIE = os.environ.get("COOKIE_SECURE", "0") == "1"

# (max_requests, window_seconds) per client IP per bucket
RATE_LIMITS = {
    "login": (10, 60),
    "orders": (15, 60),
    "chat": (30, 60),
    "profile": (15, 60),
    "addresses": (20, 60),
}
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[tuple[str, str], collections.deque[float]] = {}

MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_ITEM_IMAGES = 4
MAX_USER_ADDRESSES = 20
ORDER_EDIT_WINDOW_SECONDS = 30 * 60  # 30 minutes
ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
}
VALID_STATUSES = {"pending", "preparing", "ready", "completed", "cancelled"}

_DB_LOCK = threading.Lock()
_BACKUP_LOCK = threading.Lock()


def order_edit_window_info(created_at_iso: str, status: str) -> dict[str, Any]:
    """Compute whether a customer can still edit/cancel this order (within 30 minutes)."""
    if status not in ("pending", "preparing"):
        return {"editable": False, "seconds_left": 0}
    try:
        created_dt = datetime.fromisoformat(created_at_iso)
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - created_dt).total_seconds()
    except (TypeError, ValueError):
        return {"editable": False, "seconds_left": 0}
    left = int(ORDER_EDIT_WINDOW_SECONDS - elapsed)
    if left <= 0:
        return {"editable": False, "seconds_left": 0}
    return {"editable": True, "seconds_left": left}


DEFAULT_STORE_SETTINGS: dict[str, Any] = {
    "mode": "open",  # "open" | "paused" | "closed"
    "schedule_enabled": False,
    "open_time": "11:00",
    "close_time": "23:00",
    "message": "",
}
VALID_STORE_MODES = {"open", "paused", "closed"}


def _is_valid_hhmm(val: str) -> bool:
    return bool(re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(val or "").strip()))


def get_store_status(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT value FROM store_settings WHERE key = 'hours'").fetchone()
    settings = dict(DEFAULT_STORE_SETTINGS)
    if row and row["value"]:
        try:
            loaded = json.loads(row["value"])
            if isinstance(loaded, dict):
                settings.update(loaded)
        except json.JSONDecodeError:
            pass

    mode = str(settings.get("mode", "open")).lower()
    if mode not in VALID_STORE_MODES:
        mode = "open"
    schedule_enabled = bool(settings.get("schedule_enabled", False))
    open_time = str(settings.get("open_time", "11:00")).strip()
    close_time = str(settings.get("close_time", "23:00")).strip()
    if not _is_valid_hhmm(open_time):
        open_time = "11:00"
    if not _is_valid_hhmm(close_time):
        close_time = "23:00"
    message = str(settings.get("message", "")).strip()

    now_hhmm = datetime.now().strftime("%H:%M")
    effective = mode
    reason = ""
    if mode == "closed":
        reason = message or "We are currently closed and not accepting orders."
    elif mode == "paused":
        reason = message or "Orders are temporarily paused. Please check back shortly."
    elif schedule_enabled:
        in_window = (
            (open_time <= now_hhmm <= close_time)
            if open_time <= close_time
            else (now_hhmm >= open_time or now_hhmm <= close_time)
        )
        if not in_window:
            effective = "closed"
            reason = message or f"We are closed right now. Daily hours: {open_time} – {close_time}."

    return {
        "mode": mode,
        "schedule_enabled": schedule_enabled,
        "open_time": open_time,
        "close_time": close_time,
        "message": message,
        "effective_status": effective,
        "accepting_orders": effective == "open",
        "reason": reason,
        "server_time": now_hhmm,
    }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_password(password: str, salt: str | None = None) -> str:
    if not salt:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, salt, expected = stored_hash.split("$", 2)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000).hex()
    return hmac.compare_digest(actual, expected)


def check_rate_limit(ip: str, bucket: str) -> int:
    """Return 0 if allowed, otherwise Retry-After seconds."""
    limit, window = RATE_LIMITS.get(bucket, (60, 60))
    now = time.monotonic()
    key = (ip or "unknown", bucket)
    with _RATE_LOCK:
        dq = _RATE_BUCKETS.setdefault(key, collections.deque())
        cutoff = now - window
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            retry_after = max(1, int(window - (now - dq[0])) + 1)
            return retry_after
        dq.append(now)
    return 0


def validate_phone(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean:
        raise ValueError("Please enter your phone number.")
    if len(clean) > 40:
        raise ValueError("Phone number is too long.")
    normalized = re.sub(r"[\s\-().]", "", clean)
    if not re.match(r"^\+?\d{7,15}$", normalized):
        raise ValueError("Please enter a valid phone number (7 to 15 digits).")
    return clean


def parse_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def list_backups() -> list[dict[str, Any]]:
    if not BACKUP_DIR.exists():
        return []
    entries = []
    for p in sorted(BACKUP_DIR.glob("restaurant-*.db"), key=lambda x: x.name, reverse=True):
        st = p.stat()
        stamp = p.stem.replace("restaurant-", "")
        uploads_archive = BACKUP_DIR / f"uploads-{stamp}.tar.gz"
        entries.append(
            {
                "filename": p.name,
                "size_bytes": st.st_size,
                "has_uploads": uploads_archive.is_file(),
                "uploads_size_bytes": uploads_archive.stat().st_size if uploads_archive.is_file() else 0,
                "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
            }
        )
    return entries


def create_backup() -> dict[str, Any]:
    """Create a WAL-safe SQLite snapshot + uploads tar.gz archive inside DATA_DIR/backups/."""
    with _BACKUP_LOCK:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        db_target = BACKUP_DIR / f"restaurant-{stamp}.db"
        suffix = 1
        while db_target.exists():
            stamp_u = f"{stamp}-{suffix}"
            db_target = BACKUP_DIR / f"restaurant-{stamp_u}.db"
            suffix += 1
        else:
            stamp_u = stamp

        with _DB_LOCK:
            src = sqlite3.connect(DB_PATH, timeout=10.0)
            dst = sqlite3.connect(db_target)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()

        uploads_archive = BACKUP_DIR / f"uploads-{stamp_u}.tar.gz"
        has_uploads = False
        if UPLOAD_DIR.exists():
            files = [f for f in UPLOAD_DIR.iterdir() if f.is_file()]
            if files:
                with tarfile.open(uploads_archive, "w:gz") as tf:
                    for f in files:
                        tf.add(f, arcname=f.name)
                has_uploads = True

        # Prune oldest backups beyond BACKUP_KEEP_COUNT
        all_dbs = sorted(BACKUP_DIR.glob("restaurant-*.db"), key=lambda x: x.name, reverse=True)
        for old_db in all_dbs[BACKUP_KEEP_COUNT:]:
            old_stamp = old_db.stem.replace("restaurant-", "")
            old_uploads = BACKUP_DIR / f"uploads-{old_stamp}.tar.gz"
            try:
                old_db.unlink()
            except OSError:
                pass
            if old_uploads.is_file():
                try:
                    old_uploads.unlink()
                except OSError:
                    pass

        return {
            "filename": db_target.name,
            "size_bytes": db_target.stat().st_size,
            "has_uploads": has_uploads,
            "uploads_size_bytes": uploads_archive.stat().st_size if has_uploads else 0,
            "created_at": utc_now_iso(),
        }


def _backup_scheduler() -> None:
    if BACKUP_INTERVAL_HOURS <= 0:
        return
    interval_sec = max(60.0, BACKUP_INTERVAL_HOURS * 3600.0)
    while True:
        try:
            existing = list_backups()
            should_run = True
            if existing:
                try:
                    last_dt = datetime.fromisoformat(existing[0]["created_at"])
                    if (datetime.now(timezone.utc) - last_dt).total_seconds() < interval_sec:
                        should_run = False
                except ValueError:
                    pass
            if should_run and DB_PATH.exists():
                info = create_backup()
                print(f"[backup] Created {info['filename']} ({info['size_bytes']} bytes)")
        except Exception as exc:
            print(f"[backup] Error: {exc}")
        time.sleep(min(interval_sec, 3600.0))


def init_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    with _DB_LOCK, get_db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS staff_accounts (
                username TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                is_default_password INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS auth_sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                role TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (username) REFERENCES staff_accounts(username) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS menu_pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS store_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS menu_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                page_id INTEGER,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                long_description TEXT NOT NULL DEFAULT '',
                price REAL NOT NULL DEFAULT 0,
                image_url TEXT NOT NULL DEFAULT '',
                images TEXT NOT NULL DEFAULT '[]',
                options TEXT NOT NULL DEFAULT '[]',
                available INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY (page_id) REFERENCES menu_pages(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                token TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                contact TEXT NOT NULL DEFAULT '',
                addresses TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_token TEXT NOT NULL DEFAULT '',
                customer_name TEXT NOT NULL,
                customer_contact TEXT NOT NULL DEFAULT '',
                delivery_address TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                total REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                menu_item_id INTEGER,
                title TEXT NOT NULL,
                unit_price REAL NOT NULL,
                quantity INTEGER NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (menu_item_id) REFERENCES menu_items(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_token TEXT NOT NULL,
                sender TEXT NOT NULL,
                message TEXT NOT NULL,
                read_by_staff INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_token) REFERENCES users(token) ON DELETE CASCADE
            );

            DROP TABLE IF EXISTS order_messages;
            """
        )

        # Migrate existing DBs that predate page_id, long_description, images, or user_token
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(menu_items)").fetchall()]
        if "page_id" not in cols:
            conn.execute("ALTER TABLE menu_items ADD COLUMN page_id INTEGER REFERENCES menu_pages(id) ON DELETE SET NULL")
        if "long_description" not in cols:
            conn.execute("ALTER TABLE menu_items ADD COLUMN long_description TEXT NOT NULL DEFAULT ''")
        if "images" not in cols:
            conn.execute("ALTER TABLE menu_items ADD COLUMN images TEXT NOT NULL DEFAULT '[]'")
        if "options" not in cols:
            conn.execute("ALTER TABLE menu_items ADD COLUMN options TEXT NOT NULL DEFAULT '[]'")
        if "available" not in cols:
            conn.execute("ALTER TABLE menu_items ADD COLUMN available INTEGER NOT NULL DEFAULT 1")
        legacy_img_rows = conn.execute(
            "SELECT id, image_url FROM menu_items WHERE (images IS NULL OR images = '' OR images = '[]') AND image_url != ''"
        ).fetchall()
        for ir in legacy_img_rows:
            conn.execute(
                "UPDATE menu_items SET images = ? WHERE id = ?",
                (json.dumps([ir["image_url"]]), ir["id"]),
            )
        user_cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "addresses" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN addresses TEXT NOT NULL DEFAULT '[]'")
        order_cols = [r["name"] for r in conn.execute("PRAGMA table_info(orders)").fetchall()]
        if "user_token" not in order_cols:
            conn.execute("ALTER TABLE orders ADD COLUMN user_token TEXT NOT NULL DEFAULT ''")
        if "delivery_address" not in order_cols:
            conn.execute("ALTER TABLE orders ADD COLUMN delivery_address TEXT NOT NULL DEFAULT ''")
        msg_cols = [r["name"] for r in conn.execute("PRAGMA table_info(chat_messages)").fetchall()]
        if "read_by_staff" not in msg_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN read_by_staff INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE chat_messages SET read_by_staff = 1 WHERE sender = 'staff' AND read_by_staff = 0")

        # Seed default owner and staff accounts if missing
        now_auth = utc_now_iso()
        conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now_auth,))
        for uname, role, pwd in [
            (DEFAULT_OWNER_USER, "owner", DEFAULT_OWNER_PASSWORD),
            (DEFAULT_STAFF_USER, "staff", DEFAULT_STAFF_PASSWORD),
        ]:
            exists = conn.execute(
                "SELECT username FROM staff_accounts WHERE username = ?", (uname,)
            ).fetchone()
            if not exists:
                is_default = 1 if pwd in ("owner123", "staff123") else 0
                conn.execute(
                    "INSERT INTO staff_accounts (username, role, password_hash, is_default_password, created_at) VALUES (?, ?, ?, ?, ?)",
                    (uname, role, hash_password(pwd), is_default, now_auth),
                )

        # Backfill legacy orders that predate user_token so clicking them still opens a user chat
        legacy_rows = conn.execute(
            "SELECT id, customer_name, customer_contact, created_at FROM orders WHERE user_token = '' ORDER BY id ASC"
        ).fetchall()
        for lr in legacy_rows:
            key = f"{(lr['customer_name'] or '').strip().lower()}|{(lr['customer_contact'] or '').strip().lower()}"
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
            legacy_token = f"legacy-{digest}"
            existing_u = conn.execute(
                "SELECT token, last_seen_at FROM users WHERE token = ?", (legacy_token,)
            ).fetchone()
            if not existing_u:
                conn.execute(
                    "INSERT INTO users (token, name, contact, created_at, last_seen_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        legacy_token,
                        (lr["customer_name"] or "").strip(),
                        (lr["customer_contact"] or "").strip(),
                        lr["created_at"],
                        lr["created_at"],
                    ),
                )
            elif lr["created_at"] > existing_u["last_seen_at"]:
                conn.execute(
                    "UPDATE users SET last_seen_at = ? WHERE token = ?",
                    (lr["created_at"], legacy_token),
                )
            conn.execute("UPDATE orders SET user_token = ? WHERE id = ?", (legacy_token, lr["id"]))

        now = utc_now_iso()
        page_count = conn.execute("SELECT COUNT(*) FROM menu_pages").fetchone()[0]
        if page_count == 0:
            cur = conn.execute(
                "INSERT INTO menu_pages (title, sort_order, created_at) VALUES (?, ?, ?)",
                ("Main Menu", 1, now),
            )
            default_page_id = cur.lastrowid
        else:
            default_page_id = conn.execute(
                "SELECT id FROM menu_pages ORDER BY sort_order ASC, id ASC LIMIT 1"
            ).fetchone()["id"]

        conn.execute("UPDATE menu_items SET page_id = ? WHERE page_id IS NULL", (default_page_id,))

        count = conn.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0]
        if count == 0:
            samples = [
                (
                    default_page_id,
                    "Margherita Pizza",
                    "Wood-fired sourdough crust with San Marzano tomatoes, fresh mozzarella, and basil.",
                    14.50,
                    "/placeholders/pizza.svg",
                    now,
                ),
                (
                    default_page_id,
                    "Classic Smash Burger",
                    "Double seared beef patty, aged cheddar, crisp pickles, and house sauce on a toasted brioche bun.",
                    12.75,
                    "/placeholders/burger.svg",
                    now,
                ),
                (
                    default_page_id,
                    "Crispy Chicken Bowl",
                    "Herbed jasmine rice topped with spiced crispy chicken, cucumber salad, and sesame tahini drizzle.",
                    13.25,
                    "/placeholders/bowl.svg",
                    now,
                ),
                (
                    default_page_id,
                    "Citrus Iced Matcha",
                    "Ceremonial matcha layered over sparkling yuzu citrus and lightly sweetened oat milk.",
                    5.50,
                    "/placeholders/drink.svg",
                    now,
                ),
            ]
            conn.executemany(
                "INSERT INTO menu_items (page_id, title, description, price, image_url, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                samples,
            )


def save_data_url_image(data_url: str) -> str:
    """Decode a base64 data URL image and save it under data/uploads/."""
    match = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", data_url, re.DOTALL)
    if not match:
        raise ValueError("Invalid image data format.")

    mime_type = match.group(1).lower()
    if mime_type not in ALLOWED_IMAGE_TYPES:
        raise ValueError("Unsupported image type. Use JPG, PNG, WebP, GIF, or SVG.")

    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Could not decode image data.") from exc

    if len(raw) == 0:
        raise ValueError("Image file is empty.")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Image must be 5 MB or smaller.")

    ext = ALLOWED_IMAGE_TYPES[mime_type]
    filename = f"{uuid.uuid4().hex}{ext}"
    (UPLOAD_DIR / filename).write_bytes(raw)
    return f"/uploads/{filename}"


def remove_uploaded_image(image_url: str) -> None:
    if not image_url or not image_url.startswith("/uploads/"):
        return
    filename = Path(image_url).name
    target = (UPLOAD_DIR / filename).resolve()
    if target.parent == UPLOAD_DIR.resolve() and target.is_file():
        try:
            target.unlink()
        except OSError:
            pass


def parse_price(value: Any) -> float:
    try:
        price = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Price must be a valid number.") from exc
    if price < 0 or price > 100000:
        raise ValueError("Price must be between 0 and 100,000.")
    return round(price, 2)


def parse_addresses(raw: Any) -> list[str]:
    items: list[str] = []
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                items = [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            items = []
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    deduped: list[str] = []
    seen: set[str] = set()
    for addr in items:
        key = addr.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(addr)
    return deduped[:MAX_USER_ADDRESSES]


def add_user_address(conn: sqlite3.Connection, token: str, address: str) -> list[str]:
    row = conn.execute("SELECT addresses FROM users WHERE token = ?", (token,)).fetchone()
    existing = parse_addresses(row["addresses"] if row else "[]")
    clean = address.strip()
    if clean and all(a.lower() != clean.lower() for a in existing):
        existing.append(clean)
        existing = existing[-MAX_USER_ADDRESSES:]
        conn.execute(
            "UPDATE users SET addresses = ?, last_seen_at = ? WHERE token = ?",
            (json.dumps(existing), utc_now_iso(), token),
        )
    return existing


def parse_item_images_list(raw_images: Any, fallback_url: str = "") -> list[str]:
    """Decode stored JSON list of image URLs, falling back to single image_url."""
    images: list[str] = []
    if isinstance(raw_images, str) and raw_images.strip():
        try:
            parsed = json.loads(raw_images)
            if isinstance(parsed, list):
                images = [str(u).strip() for u in parsed if str(u).strip()]
        except json.JSONDecodeError:
            images = []
    elif isinstance(raw_images, list):
        images = [str(u).strip() for u in raw_images if str(u).strip()]
    if not images and fallback_url:
        images = [fallback_url]
    return images[:MAX_ITEM_IMAGES]


def save_item_images(raw_images: Any, image_data: str = "", image_url: str = "") -> tuple[list[str], str]:
    """Validate and persist up to MAX_ITEM_IMAGES image URLs or base64 data URLs."""
    entries: list[str] = []
    if raw_images is not None:
        if not isinstance(raw_images, list):
            raise ValueError("Images must be a list.")
        entries = [str(x or "").strip() for x in raw_images if str(x or "").strip()]
    else:
        if image_data:
            entries.append(image_data)
        elif image_url:
            entries.append(image_url)

    if len(entries) > MAX_ITEM_IMAGES:
        raise ValueError(f"You can add up to {MAX_ITEM_IMAGES} images per item.")

    saved: list[str] = []
    newly_uploaded: list[str] = []
    try:
        for entry in entries:
            if entry.startswith("data:image/"):
                url = save_data_url_image(entry)
                newly_uploaded.append(url)
                saved.append(url)
            elif entry.startswith("http://") or entry.startswith("https://") or entry.startswith("/"):
                saved.append(entry)
            else:
                raise ValueError("Image URL must start with http://, https://, or /.")
    except ValueError:
        for u in newly_uploaded:
            remove_uploaded_image(u)
        raise

    primary = saved[0] if saved else ""
    return saved, primary


MAX_ITEM_OPTIONS = 12


def parse_item_options(raw: Any) -> list[dict[str, Any]]:
    """Parse and validate radio customization options: [{label, price}, ...]."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid options format.") from exc
    if not isinstance(raw, list):
        raise ValueError("Options must be a list.")
    if len(raw) > MAX_ITEM_OPTIONS:
        raise ValueError(f"You can add up to {MAX_ITEM_OPTIONS} options per item.")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label", "")).strip()
        if not label:
            continue
        if len(label) > 60:
            raise ValueError("Option name must be 60 characters or fewer.")
        key = label.lower()
        if key in seen:
            raise ValueError(f'Duplicate option "{label}".')
        seen.add(key)
        price = parse_price(entry.get("price", 0))
        result.append({"label": label, "price": price})
    return result


def resolve_order_item_option(menu_row: sqlite3.Row, raw_option: Any) -> tuple[str, float]:
    """Return (display_title, unit_price) applying the selected radio option if present."""
    options = parse_item_options(menu_row["options"] if "options" in menu_row.keys() else "[]")
    if not options:
        return menu_row["title"], float(menu_row["price"])
    opt_label = str(raw_option or "").strip()
    if opt_label:
        for opt in options:
            if opt["label"].lower() == opt_label.lower():
                return f"{menu_row['title']} ({opt['label']})", float(opt["price"])
        raise ValueError(f'Invalid option "{opt_label}" for {menu_row["title"]}.')
    # Fallback to first option if not explicitly sent
    first = options[0]
    return f"{menu_row['title']} ({first['label']})", float(first["price"])


def row_to_menu_item(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    images = parse_item_images_list(row["images"] if "images" in keys else "[]", row["image_url"] or "")
    try:
        options = parse_item_options(row["options"] if "options" in keys else "[]")
    except ValueError:
        options = []
    return {
        "id": row["id"],
        "page_id": row["page_id"],
        "title": row["title"],
        "description": row["description"],
        "long_description": row["long_description"] if "long_description" in keys else "",
        "price": row["price"],
        "image_url": images[0] if images else "",
        "images": images,
        "options": options,
        "available": bool(row["available"]) if "available" in keys else True,
        "created_at": row["created_at"],
    }


def row_to_menu_page(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "sort_order": row["sort_order"],
        "created_at": row["created_at"],
    }


class RestaurantHandler(BaseHTTPRequestHandler):
    server_version = "MinimalRestaurant/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {self.address_string()} {format % args}")

    # ---- Response, auth & cookie helpers ----
    def client_ip(self) -> str:
        if TRUST_PROXY:
            xff = self.headers.get("X-Forwarded-For", "").strip()
            if xff:
                return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def is_https(self) -> bool:
        if FORCE_SECURE_COOKIE:
            return True
        proto = self.headers.get("X-Forwarded-Proto", "").strip().lower()
        return proto == "https"

    def enforce_rate_limit(self, bucket: str) -> bool:
        retry = check_rate_limit(self.client_ip(), bucket)
        if retry > 0:
            body = json.dumps({"error": "Too many requests. Please slow down and try again."}).encode("utf-8")
            self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Retry-After", str(retry))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return False
        return True

    def get_cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip() == name:
                    return unquote(v.strip())
        return ""

    def get_auth_session(self) -> dict[str, str] | None:
        token = self.get_cookie("hearth_session").strip()
        if not token:
            return None
        now = utc_now_iso()
        with _DB_LOCK, get_db() as conn:
            row = conn.execute(
                "SELECT token, username, role, expires_at FROM auth_sessions WHERE token = ?",
                (token,),
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] < now:
                conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
                return None
            return {"token": row["token"], "username": row["username"], "role": row["role"]}

    def require_auth(self, roles: tuple[str, ...]) -> dict[str, str] | None:
        session = self.get_auth_session()
        if not session:
            self.send_error_json(HTTPStatus.UNAUTHORIZED, "Authentication required.")
            return None
        if session["role"] not in roles:
            self.send_error_json(HTTPStatus.FORBIDDEN, "Owner permission required.")
            return None
        return session

    def send_redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def build_cookie_header(self, name: str, value: str, max_age: int) -> str:
        secure = "; Secure" if self.is_https() else ""
        return f"{name}={value}; Path=/; Max-Age={max_age}; SameSite=Lax; HttpOnly{secure}"

    def resolve_user_token(
        self,
        conn: sqlite3.Connection,
        body: dict[str, Any] | None = None,
        name: str = "",
        contact: str = "",
    ) -> tuple[str, bool]:
        token = self.get_cookie("hearth_user_token").strip()
        if not token and body:
            token = str(body.get("user_token", "")).strip()
        is_new = False
        if (
            not token
            or token.startswith("legacy-")
            or not re.match(r"^[a-zA-Z0-9_-]{8,80}$", token)
        ):
            token = uuid.uuid4().hex
            is_new = True

        now = utc_now_iso()
        existing = conn.execute("SELECT token, name, contact FROM users WHERE token = ?", (token,)).fetchone()
        if not existing:
            conn.execute(
                "INSERT INTO users (token, name, contact, created_at, last_seen_at) VALUES (?, ?, ?, ?, ?)",
                (token, name, contact, now, now),
            )
            is_new = True
        else:
            new_name = name or existing["name"]
            new_contact = contact or existing["contact"]
            conn.execute(
                "UPDATE users SET name = ?, contact = ?, last_seen_at = ? WHERE token = ?",
                (new_name, new_contact, now, token),
            )
        return token, is_new

    def fetch_user_chat(self, conn: sqlite3.Connection, token: str) -> dict[str, Any] | None:
        user_row = conn.execute("SELECT * FROM users WHERE token = ?", (token,)).fetchone()
        if not user_row:
            return None
        order_rows = conn.execute(
            "SELECT * FROM orders WHERE user_token = ? ORDER BY id ASC", (token,)
        ).fetchall()
        orders = []
        for o in order_rows:
            item_rows = conn.execute(
                "SELECT menu_item_id, title, unit_price, quantity FROM order_items WHERE order_id = ? ORDER BY id ASC",
                (o["id"],),
            ).fetchall()
            orders.append(
                {
                    "id": o["id"],
                    "customer_name": o["customer_name"],
                    "customer_contact": o["customer_contact"],
                    "delivery_address": o["delivery_address"] if "delivery_address" in o.keys() else "",
                    "notes": o["notes"],
                    "status": o["status"],
                    "total": o["total"],
                    "created_at": o["created_at"],
                    **order_edit_window_info(o["created_at"], o["status"]),
                    "items": [
                        {
                            "menu_item_id": ir["menu_item_id"],
                            "title": ir["title"],
                            "unit_price": ir["unit_price"],
                            "quantity": ir["quantity"],
                            "line_total": round(ir["unit_price"] * ir["quantity"], 2),
                        }
                        for ir in item_rows
                    ],
                }
            )
        msg_rows = conn.execute(
            "SELECT id, user_token, sender, message, created_at FROM chat_messages WHERE user_token = ? ORDER BY id ASC",
            (token,),
        ).fetchall()
        return {
            "user": {
                "token": user_row["token"],
                "name": user_row["name"],
                "contact": user_row["contact"],
                "addresses": parse_addresses(user_row["addresses"] if "addresses" in user_row.keys() else "[]"),
                "created_at": user_row["created_at"],
                "last_seen_at": user_row["last_seen_at"],
            },
            "orders": orders,
            "messages": [
                {
                    "id": mr["id"],
                    "user_token": mr["user_token"],
                    "sender": mr["sender"],
                    "message": mr["message"],
                    "created_at": mr["created_at"],
                }
                for mr in msg_rows
            ],
        }

    def send_user_cookie_header(self, user_cookie: str | None) -> None:
        if user_cookie:
            self.send_header(
                "Set-Cookie",
                self.build_cookie_header("hearth_user_token", user_cookie, 31536000),
            )

    def send_json(
        self,
        status: int,
        payload: Any,
        user_cookie: str | None = None,
        extra_cookies: list[str] | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_user_cookie_header(user_cookie)
        for c in extra_cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: int, message: str) -> None:
        self.send_json(status, {"error": message})

    def read_json(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError:
            raise ValueError("Invalid Content-Length header.")
        if length <= 0:
            return {}
        if length > 25 * 1024 * 1024:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid JSON body.") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object.")
        return data

    def serve_file(self, directory: Path, rel_path: str, user_cookie: str | None = None) -> None:
        safe_path = (directory / rel_path.lstrip("/")).resolve()
        if directory.resolve() not in safe_path.parents and safe_path != directory.resolve():
            self.send_error_json(HTTPStatus.FORBIDDEN, "Forbidden")
            return
        if not safe_path.is_file():
            self.send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            return

        content_type, _ = mimetypes.guess_type(str(safe_path))
        if not content_type:
            if safe_path.suffix.lower() == ".webp":
                content_type = "image/webp"
            else:
                content_type = "application/octet-stream"
        data = safe_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if user_cookie:
            self.send_header("Cache-Control", "no-store")
            self.send_user_cookie_header(user_cookie)
        elif safe_path.suffix.lower() in (".webp", ".png", ".jpg", ".jpeg", ".gif", ".svg"):
            self.send_header("Cache-Control", "public, max-age=604800")
        self.end_headers()
        self.wfile.write(data)

    # ---- Routing ----
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if path == "/api/health":
            self.send_json(HTTPStatus.OK, {"status": "ok"})
            return

        if path == "/api/store-status":
            with _DB_LOCK, get_db() as conn:
                status_info = get_store_status(conn)
            self.send_json(HTTPStatus.OK, status_info)
            return

        if path == "/api/auth/me":
            session = self.get_auth_session()
            if not session:
                self.send_json(HTTPStatus.OK, {"authenticated": False})
                return
            with _DB_LOCK, get_db() as conn:
                acct = conn.execute(
                    "SELECT is_default_password FROM staff_accounts WHERE username = ?",
                    (session["username"],),
                ).fetchone()
            self.send_json(
                HTTPStatus.OK,
                {
                    "authenticated": True,
                    "username": session["username"],
                    "role": session["role"],
                    "is_default_password": bool(acct["is_default_password"]) if acct else False,
                },
            )
            return

        if path == "/api/backups":
            if not self.require_auth(("owner",)):
                return
            self.send_json(HTTPStatus.OK, {"backups": list_backups(), "keep_count": BACKUP_KEEP_COUNT})
            return

        if path == "/api/pages":
            with _DB_LOCK, get_db() as conn:
                page_rows = conn.execute(
                    "SELECT * FROM menu_pages ORDER BY sort_order ASC, id ASC"
                ).fetchall()
                item_rows = conn.execute("SELECT * FROM menu_items ORDER BY id DESC").fetchall()
            items_by_page: dict[int, list[dict[str, Any]]] = {}
            for r in item_rows:
                items_by_page.setdefault(r["page_id"], []).append(row_to_menu_item(r))
            pages = [
                {**row_to_menu_page(p), "items": items_by_page.get(p["id"], [])}
                for p in page_rows
            ]
            self.send_json(HTTPStatus.OK, {"pages": pages})
            return

        if path == "/api/menu":
            search = (query.get("q", [""])[0] or "").strip()
            with _DB_LOCK, get_db() as conn:
                page_rows = conn.execute(
                    "SELECT * FROM menu_pages ORDER BY sort_order ASC, id ASC"
                ).fetchall()
                if search:
                    like = f"%{search}%"
                    rows = conn.execute(
                        """
                        SELECT * FROM menu_items
                        WHERE title LIKE ? OR description LIKE ?
                        ORDER BY id DESC
                        """,
                        (like, like),
                    ).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM menu_items ORDER BY id DESC").fetchall()
            self.send_json(
                HTTPStatus.OK,
                {
                    "items": [row_to_menu_item(r) for r in rows],
                    "pages": [row_to_menu_page(p) for p in page_rows],
                },
            )
            return

        if path == "/api/orders":
            if not self.require_auth(("staff", "owner")):
                return
            status_filter = (query.get("status", [""])[0] or "").strip().lower()
            with _DB_LOCK, get_db() as conn:
                if status_filter and status_filter in VALID_STATUSES:
                    order_rows = conn.execute(
                        "SELECT * FROM orders WHERE status = ? ORDER BY id DESC",
                        (status_filter,),
                    ).fetchall()
                else:
                    order_rows = conn.execute(
                        """
                        SELECT * FROM orders
                        ORDER BY CASE status
                            WHEN 'pending' THEN 1
                            WHEN 'preparing' THEN 2
                            WHEN 'ready' THEN 3
                            WHEN 'completed' THEN 4
                            WHEN 'cancelled' THEN 5
                            ELSE 6
                        END ASC, id DESC
                        """
                    ).fetchall()

                count_rows = conn.execute(
                    "SELECT user_token, COUNT(*) AS cnt FROM orders GROUP BY user_token"
                ).fetchall()
                order_counts = {r["user_token"]: r["cnt"] for r in count_rows}
                msgs_by_user: dict[str, list[sqlite3.Row]] = {}

                orders = []
                for order in order_rows:
                    item_rows = conn.execute(
                        "SELECT menu_item_id, title, unit_price, quantity FROM order_items WHERE order_id = ? ORDER BY id ASC",
                        (order["id"],),
                    ).fetchall()
                    u_token = order["user_token"] or ""
                    if u_token and u_token not in msgs_by_user:
                        msgs_by_user[u_token] = conn.execute(
                            "SELECT id, sender, message, read_by_staff, created_at FROM chat_messages WHERE user_token = ? ORDER BY id ASC",
                            (u_token,),
                        ).fetchall()
                    msg_rows = msgs_by_user.get(u_token, [])
                    unread_rows = [m for m in msg_rows if m["sender"] == "client" and not m["read_by_staff"]]
                    last_unread = unread_rows[-1] if unread_rows else None
                    last_msg = msg_rows[-1] if msg_rows else None
                    orders.append(
                        {
                            "id": order["id"],
                            "user_token": u_token,
                            "user_order_count": order_counts.get(u_token, 1) if u_token else 1,
                            "customer_name": order["customer_name"],
                            "customer_contact": order["customer_contact"],
                            "delivery_address": order["delivery_address"] if "delivery_address" in order.keys() else "",
                            "notes": order["notes"],
                            "status": order["status"],
                            "total": order["total"],
                            "created_at": order["created_at"],
                            "message_count": len(msg_rows),
                            "unread_count": len(unread_rows),
                            "last_unread_message": (
                                {
                                    "id": last_unread["id"],
                                    "sender": last_unread["sender"],
                                    "message": last_unread["message"],
                                    "created_at": last_unread["created_at"],
                                }
                                if last_unread
                                else None
                            ),
                            "last_message": (
                                {
                                    "id": last_msg["id"],
                                    "sender": last_msg["sender"],
                                    "message": last_msg["message"],
                                    "created_at": last_msg["created_at"],
                                }
                                if last_msg
                                else None
                            ),
                            "items": [
                                {
                                    "menu_item_id": ir["menu_item_id"],
                                    "title": ir["title"],
                                    "unit_price": ir["unit_price"],
                                    "quantity": ir["quantity"],
                                    "line_total": round(ir["unit_price"] * ir["quantity"], 2),
                                }
                                for ir in item_rows
                            ],
                        }
                    )
            self.send_json(HTTPStatus.OK, {"orders": orders})
            return

        if path == "/api/chat":
            with _DB_LOCK, get_db() as conn:
                token, is_new = self.resolve_user_token(conn)
                payload = self.fetch_user_chat(conn, token)
            self.send_json(HTTPStatus.OK, payload, user_cookie=token if is_new else None)
            return

        if path == "/api/chats":
            if not self.require_auth(("staff", "owner")):
                return
            with _DB_LOCK, get_db() as conn:
                order_counts = {
                    r["user_token"]: r["cnt"]
                    for r in conn.execute(
                        "SELECT user_token, COUNT(*) AS cnt FROM orders WHERE user_token != '' GROUP BY user_token"
                    ).fetchall()
                }
                msg_stats = conn.execute(
                    """
                    SELECT
                        user_token,
                        COUNT(*) AS message_count,
                        SUM(CASE WHEN sender = 'client' AND read_by_staff = 0 THEN 1 ELSE 0 END) AS unread_count,
                        MAX(id) AS last_msg_id
                    FROM chat_messages
                    GROUP BY user_token
                    ORDER BY last_msg_id DESC
                    """
                ).fetchall()
                chats = []
                for stat in msg_stats:
                    u_token = stat["user_token"]
                    u_row = conn.execute(
                        "SELECT token, name, contact, created_at, last_seen_at FROM users WHERE token = ?",
                        (u_token,),
                    ).fetchone()
                    if not u_row:
                        continue
                    last_msg = conn.execute(
                        "SELECT id, sender, message, created_at FROM chat_messages WHERE id = ?",
                        (stat["last_msg_id"],),
                    ).fetchone()
                    chats.append(
                        {
                            "token": u_row["token"],
                            "name": u_row["name"],
                            "contact": u_row["contact"],
                            "created_at": u_row["created_at"],
                            "last_seen_at": u_row["last_seen_at"],
                            "order_count": order_counts.get(u_token, 0),
                            "message_count": stat["message_count"],
                            "unread_count": int(stat["unread_count"] or 0),
                            "last_message": (
                                {
                                    "id": last_msg["id"],
                                    "sender": last_msg["sender"],
                                    "message": last_msg["message"],
                                    "created_at": last_msg["created_at"],
                                }
                                if last_msg
                                else None
                            ),
                        }
                    )
            self.send_json(HTTPStatus.OK, {"chats": chats})
            return

        user_chat_match = re.match(r"^/api/users/([a-zA-Z0-9_-]+)/chat$", path)
        if user_chat_match:
            if not self.require_auth(("staff", "owner")):
                return
            token = user_chat_match.group(1)
            with _DB_LOCK, get_db() as conn:
                conn.execute(
                    "UPDATE chat_messages SET read_by_staff = 1 WHERE user_token = ? AND sender = 'client' AND read_by_staff = 0",
                    (token,),
                )
                payload = self.fetch_user_chat(conn, token)
            if not payload:
                self.send_error_json(HTTPStatus.NOT_FOUND, "User chat not found.")
                return
            self.send_json(HTTPStatus.OK, payload)
            return

        if path.startswith("/uploads/"):
            rel = path[len("/uploads/") :]
            self.serve_file(UPLOAD_DIR, rel)
            return

        # Clean page routes
        page_map = {
            "/": "index.html",
            "/menu": "index.html",
            "/login": "login.html",
            "/owner": "owner.html",
            "/orders": "orders.html",
        }
        if path in page_map:
            if path in ("/owner", "/orders"):
                session = self.get_auth_session()
                if not session:
                    self.send_redirect(f"/login?next={quote(path)}")
                    return
                if path == "/owner" and session["role"] != "owner":
                    self.send_redirect("/orders")
                    return
            user_cookie = None
            if path in ("/", "/menu"):
                with _DB_LOCK, get_db() as conn:
                    token, is_new = self.resolve_user_token(conn)
                    if is_new:
                        user_cookie = token
            self.serve_file(STATIC_DIR, page_map[path], user_cookie=user_cookie)
            return

        # Block direct static bypass of protected HTML pages
        if path in ("/owner.html", "/orders.html"):
            target = "/owner" if path == "/owner.html" else "/orders"
            self.send_redirect(target)
            return

        self.serve_file(STATIC_DIR, path.lstrip("/"))

    def do_POST(self) -> None:
        path = unquote(urlparse(self.path).path)

        if path == "/api/auth/login":
            if not self.enforce_rate_limit("login"):
                return
            try:
                body = self.read_json()
                username = str(body.get("username", "")).strip()
                password = str(body.get("password", ""))
                if not username or not password:
                    raise ValueError("Username and password are required.")
                with _DB_LOCK, get_db() as conn:
                    acct = conn.execute(
                        "SELECT username, role, password_hash, is_default_password FROM staff_accounts WHERE username = ?",
                        (username,),
                    ).fetchone()
                    if not acct or not verify_password(password, acct["password_hash"]):
                        self.send_error_json(HTTPStatus.UNAUTHORIZED, "Invalid username or password.")
                        return
                    token = secrets.token_urlsafe(32)
                    now = utc_now_iso()
                    expires = (datetime.now(timezone.utc) + timedelta(seconds=SESSION_MAX_AGE_SECONDS)).isoformat(timespec="seconds")
                    conn.execute(
                        "INSERT INTO auth_sessions (token, username, role, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                        (token, acct["username"], acct["role"], now, expires),
                    )
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "authenticated": True,
                        "username": acct["username"],
                        "role": acct["role"],
                        "is_default_password": bool(acct["is_default_password"]),
                    },
                    extra_cookies=[self.build_cookie_header("hearth_session", token, SESSION_MAX_AGE_SECONDS)],
                )
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/auth/logout":
            token = self.get_cookie("hearth_session").strip()
            if token:
                with _DB_LOCK, get_db() as conn:
                    conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
            self.send_json(
                HTTPStatus.OK,
                {"authenticated": False},
                extra_cookies=[self.build_cookie_header("hearth_session", "", 0)],
            )
            return

        if path == "/api/auth/change-password":
            session = self.require_auth(("owner",))
            if not session:
                return
            try:
                body = self.read_json()
                target_user = str(body.get("username", session["username"])).strip()
                new_password = str(body.get("new_password", ""))
                if not target_user:
                    raise ValueError("Username is required.")
                if len(new_password) < 6:
                    raise ValueError("Password must be at least 6 characters.")
                with _DB_LOCK, get_db() as conn:
                    acct = conn.execute(
                        "SELECT username FROM staff_accounts WHERE username = ?", (target_user,)
                    ).fetchone()
                    if not acct:
                        self.send_error_json(HTTPStatus.NOT_FOUND, "Account not found.")
                        return
                    conn.execute(
                        "UPDATE staff_accounts SET password_hash = ?, is_default_password = 0 WHERE username = ?",
                        (hash_password(new_password), target_user),
                    )
                    conn.execute(
                        "DELETE FROM auth_sessions WHERE username = ? AND token != ?",
                        (target_user, session["token"]),
                    )
                self.send_json(HTTPStatus.OK, {"updated": target_user})
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/backup":
            if not self.require_auth(("owner",)):
                return
            try:
                info = create_backup()
                self.send_json(HTTPStatus.CREATED, {"backup": info, "backups": list_backups()})
            except Exception as exc:
                self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Backup failed: {exc}")
            return

        if path == "/api/pages":
            if not self.require_auth(("owner",)):
                return
            try:
                body = self.read_json()
                title = str(body.get("title", "")).strip()
                if not title:
                    raise ValueError("Page title is required.")
                if len(title) > 80:
                    raise ValueError("Page title must be 80 characters or fewer.")
                created_at = utc_now_iso()
                with _DB_LOCK, get_db() as conn:
                    max_order = conn.execute(
                        "SELECT COALESCE(MAX(sort_order), 0) FROM menu_pages"
                    ).fetchone()[0]
                    cur = conn.execute(
                        "INSERT INTO menu_pages (title, sort_order, created_at) VALUES (?, ?, ?)",
                        (title, max_order + 1, created_at),
                    )
                    row = conn.execute(
                        "SELECT * FROM menu_pages WHERE id = ?", (cur.lastrowid,)
                    ).fetchone()
                self.send_json(HTTPStatus.CREATED, {"page": row_to_menu_page(row)})
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/menu":
            if not self.require_auth(("owner",)):
                return
            try:
                body = self.read_json()
                title = str(body.get("title", "")).strip()
                description = str(body.get("description", "")).strip()
                long_description = str(body.get("long_description", "")).strip()
                price = parse_price(body.get("price", 0))
                options = parse_item_options(body.get("options", []))
                if options and price == 0:
                    price = options[0]["price"]
                available = 1 if parse_bool(body.get("available"), True) else 0
                image_data = str(body.get("image_data", "")).strip()
                image_url = str(body.get("image_url", "")).strip()
                raw_images = body.get("images")
                raw_page_id = body.get("page_id")

                if not title:
                    raise ValueError("Title is required.")
                if len(title) > 120:
                    raise ValueError("Title must be 120 characters or fewer.")
                if len(description) > 600:
                    raise ValueError("Description must be 600 characters or fewer.")
                if len(long_description) > 4000:
                    raise ValueError("Long description must be 4,000 characters or fewer.")

                images, image_url = save_item_images(raw_images, image_data=image_data, image_url=image_url)

                created_at = utc_now_iso()
                with _DB_LOCK, get_db() as conn:
                    if raw_page_id is not None and str(raw_page_id).strip() != "":
                        try:
                            page_id = int(raw_page_id)
                        except (TypeError, ValueError) as exc:
                            raise ValueError("Invalid menu page.") from exc
                        page_exists = conn.execute(
                            "SELECT id FROM menu_pages WHERE id = ?", (page_id,)
                        ).fetchone()
                        if not page_exists:
                            raise ValueError("Selected menu page does not exist.")
                    else:
                        first_page = conn.execute(
                            "SELECT id FROM menu_pages ORDER BY sort_order ASC, id ASC LIMIT 1"
                        ).fetchone()
                        page_id = first_page["id"] if first_page else None

                    cur = conn.execute(
                        """
                        INSERT INTO menu_items (page_id, title, description, long_description, price, image_url, images, options, available, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (page_id, title, description, long_description, price, image_url, json.dumps(images), json.dumps(options), available, created_at),
                    )
                    row = conn.execute(
                        "SELECT * FROM menu_items WHERE id = ?", (cur.lastrowid,)
                    ).fetchone()
                self.send_json(HTTPStatus.CREATED, {"item": row_to_menu_item(row)})
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/addresses":
            if not self.enforce_rate_limit("addresses"):
                return
            try:
                body = self.read_json()
                address = str(body.get("address", "")).strip()
                if not address:
                    raise ValueError("Please enter a delivery address.")
                if len(address) > 300:
                    raise ValueError("Address must be 300 characters or fewer.")
                with _DB_LOCK, get_db() as conn:
                    token, is_new = self.resolve_user_token(conn, body=body)
                    addresses = add_user_address(conn, token, address)
                self.send_json(
                    HTTPStatus.CREATED,
                    {"addresses": addresses, "added": address},
                    user_cookie=token if is_new else None,
                )
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/orders":
            if not self.enforce_rate_limit("orders"):
                return
            try:
                body = self.read_json()
                customer_name = str(body.get("customer_name", "")).strip()
                customer_contact = validate_phone(str(body.get("customer_contact", "")))
                delivery_address = str(body.get("delivery_address", "")).strip()
                notes = str(body.get("notes", "")).strip()
                items = body.get("items", [])

                if not customer_name:
                    raise ValueError("Please enter your name.")
                if not delivery_address:
                    raise ValueError("Please select or add a delivery address.")
                if len(delivery_address) > 300:
                    raise ValueError("Address must be 300 characters or fewer.")
                if not isinstance(items, list) or len(items) == 0:
                    raise ValueError("Your order is empty.")

                with _DB_LOCK, get_db() as conn:
                    store = get_store_status(conn)
                    if not store["accepting_orders"]:
                        raise ValueError(store["reason"] or "We are not accepting orders right now.")
                    user_token, is_new = self.resolve_user_token(
                        conn, body=body, name=customer_name, contact=customer_contact
                    )
                    addresses = add_user_address(conn, user_token, delivery_address)
                    resolved_items = []
                    total = 0.0
                    for entry in items:
                        if not isinstance(entry, dict):
                            raise ValueError("Invalid order item.")
                        try:
                            menu_item_id = int(entry.get("menu_item_id"))
                            quantity = int(entry.get("quantity", 1))
                        except (TypeError, ValueError) as exc:
                            raise ValueError("Invalid item ID or quantity.") from exc
                        if quantity < 1 or quantity > 99:
                            raise ValueError("Quantity must be between 1 and 99.")

                        menu_row = conn.execute(
                            "SELECT id, title, price, options, available FROM menu_items WHERE id = ?",
                            (menu_item_id,),
                        ).fetchone()
                        if not menu_row:
                            raise ValueError(f"Menu item #{menu_item_id} is no longer available.")
                        if not menu_row["available"]:
                            raise ValueError(f"{menu_row['title']} is currently sold out.")

                        display_title, unit_price = resolve_order_item_option(menu_row, entry.get("option"))
                        line_total = unit_price * quantity
                        total += line_total
                        resolved_items.append(
                            (menu_row["id"], display_title, unit_price, quantity)
                        )

                    total = round(total, 2)
                    created_at = utc_now_iso()
                    cur = conn.execute(
                        """
                        INSERT INTO orders (user_token, customer_name, customer_contact, delivery_address, notes, status, total, created_at)
                        VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (user_token, customer_name, customer_contact, delivery_address, notes, total, created_at),
                    )
                    order_id = cur.lastrowid
                    conn.executemany(
                        """
                        INSERT INTO order_items (order_id, menu_item_id, title, unit_price, quantity)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        [(order_id, mid, title, price, qty) for mid, title, price, qty in resolved_items],
                    )

                self.send_json(
                    HTTPStatus.CREATED,
                    {
                        "order": {
                            "id": order_id,
                            "user_token": user_token,
                            "customer_name": customer_name,
                            "customer_contact": customer_contact,
                            "delivery_address": delivery_address,
                            "notes": notes,
                            "status": "pending",
                            "total": total,
                            "created_at": created_at,
                            "items": [
                                {
                                    "menu_item_id": mid,
                                    "title": title,
                                    "unit_price": price,
                                    "quantity": qty,
                                    "line_total": round(price * qty, 2),
                                }
                                for mid, title, price, qty in resolved_items
                            ],
                        },
                        "addresses": addresses,
                    },
                    user_cookie=user_token if is_new else None,
                )
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/chat/profile":
            if not self.enforce_rate_limit("profile"):
                return
            try:
                body = self.read_json()
                customer_name = str(body.get("customer_name", "")).strip()
                customer_contact = validate_phone(str(body.get("customer_contact", "")))
                if not customer_name:
                    raise ValueError("Please enter your name.")
                if len(customer_name) > 100:
                    raise ValueError("Name must be 100 characters or fewer.")
                with _DB_LOCK, get_db() as conn:
                    token, is_new = self.resolve_user_token(
                        conn, body=body, name=customer_name, contact=customer_contact
                    )
                    user_row = conn.execute(
                        "SELECT token, name, contact, created_at, last_seen_at FROM users WHERE token = ?",
                        (token,),
                    ).fetchone()
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "user": {
                            "token": user_row["token"],
                            "name": user_row["name"],
                            "contact": user_row["contact"],
                            "created_at": user_row["created_at"],
                            "last_seen_at": user_row["last_seen_at"],
                        }
                    },
                    user_cookie=token if is_new else None,
                )
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        if path == "/api/chat":
            if not self.enforce_rate_limit("chat"):
                return
            try:
                body = self.read_json()
                message = str(body.get("message", "")).strip()
                customer_name = str(body.get("customer_name", "")).strip()
                customer_contact = str(body.get("customer_contact", "")).strip()
                if not message:
                    raise ValueError("Message cannot be empty.")
                if len(message) > 600:
                    raise ValueError("Message must be 600 characters or fewer.")
                created_at = utc_now_iso()
                with _DB_LOCK, get_db() as conn:
                    token, is_new = self.resolve_user_token(
                        conn, body=body, name=customer_name, contact=customer_contact
                    )
                    cur = conn.execute(
                        "INSERT INTO chat_messages (user_token, sender, message, created_at) VALUES (?, 'client', ?, ?)",
                        (token, message, created_at),
                    )
                    row = conn.execute(
                        "SELECT id, user_token, sender, message, created_at FROM chat_messages WHERE id = ?",
                        (cur.lastrowid,),
                    ).fetchone()
                self.send_json(
                    HTTPStatus.CREATED,
                    {
                        "message": {
                            "id": row["id"],
                            "user_token": row["user_token"],
                            "sender": row["sender"],
                            "message": row["message"],
                            "created_at": row["created_at"],
                        }
                    },
                    user_cookie=token if is_new else None,
                )
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        user_chat_post = re.match(r"^/api/users/([a-zA-Z0-9_-]+)/chat$", path)
        if user_chat_post:
            if not self.require_auth(("staff", "owner")):
                return
            token = user_chat_post.group(1)
            try:
                body = self.read_json()
                message = str(body.get("message", "")).strip()
                if not message:
                    raise ValueError("Message cannot be empty.")
                if len(message) > 600:
                    raise ValueError("Message must be 600 characters or fewer.")
                created_at = utc_now_iso()
                with _DB_LOCK, get_db() as conn:
                    user = conn.execute(
                        "SELECT token FROM users WHERE token = ?", (token,)
                    ).fetchone()
                    if not user:
                        self.send_error_json(HTTPStatus.NOT_FOUND, "User not found.")
                        return
                    conn.execute(
                        "UPDATE chat_messages SET read_by_staff = 1 WHERE user_token = ? AND sender = 'client' AND read_by_staff = 0",
                        (token,),
                    )
                    cur = conn.execute(
                        "INSERT INTO chat_messages (user_token, sender, message, read_by_staff, created_at) VALUES (?, 'staff', ?, 1, ?)",
                        (token, message, created_at),
                    )
                    row = conn.execute(
                        "SELECT id, user_token, sender, message, created_at FROM chat_messages WHERE id = ?",
                        (cur.lastrowid,),
                    ).fetchone()
                self.send_json(
                    HTTPStatus.CREATED,
                    {
                        "message": {
                            "id": row["id"],
                            "user_token": row["user_token"],
                            "sender": row["sender"],
                            "message": row["message"],
                            "created_at": row["created_at"],
                        }
                    },
                )
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        order_cancel_post = re.match(r"^/api/orders/(\d+)/cancel$", path)
        if order_cancel_post:
            if not self.enforce_rate_limit("orders"):
                return
            order_id = int(order_cancel_post.group(1))
            user_token = self.get_cookie("hearth_user_token").strip()
            if not user_token:
                self.send_error_json(HTTPStatus.UNAUTHORIZED, "User session required.")
                return
            try:
                body = self.read_json()
                reason = str(body.get("reason", "")).strip()[:200]
                with _DB_LOCK, get_db() as conn:
                    order = conn.execute(
                        "SELECT * FROM orders WHERE id = ?", (order_id,)
                    ).fetchone()
                    if not order or order["user_token"] != user_token:
                        self.send_error_json(HTTPStatus.NOT_FOUND, "Order not found.")
                        return
                    if order["status"] == "cancelled":
                        raise ValueError("This order is already cancelled.")
                    win = order_edit_window_info(order["created_at"], order["status"])
                    if not win["editable"]:
                        raise ValueError("Orders can only be cancelled within 30 minutes of placing them (and before they are ready/completed).")
                    conn.execute(
                        "UPDATE orders SET status = 'cancelled' WHERE id = ?",
                        (order_id,),
                    )
                    note = f"Order #{order_id} was cancelled by the customer."
                    if reason:
                        note += f" Reason: {reason}"
                    conn.execute(
                        "INSERT INTO chat_messages (user_token, sender, message, read_by_staff, created_at) VALUES (?, 'client', ?, 0, ?)",
                        (user_token, note, utc_now_iso()),
                    )
                self.send_json(HTTPStatus.OK, {"id": order_id, "status": "cancelled"})
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        self.send_error_json(HTTPStatus.NOT_FOUND, "Not found")

    def do_PATCH(self) -> None:
        path = unquote(urlparse(self.path).path)
        menu_match = re.match(r"^/api/menu/(\d+)$", path)
        if menu_match:
            if not self.require_auth(("owner",)):
                return
            item_id = int(menu_match.group(1))
            try:
                body = self.read_json()
                if "available" not in body:
                    raise ValueError("Missing available field.")
                available = 1 if parse_bool(body.get("available"), True) else 0
                with _DB_LOCK, get_db() as conn:
                    cur = conn.execute(
                        "UPDATE menu_items SET available = ? WHERE id = ?",
                        (available, item_id),
                    )
                    if cur.rowcount == 0:
                        self.send_error_json(HTTPStatus.NOT_FOUND, "Menu item not found.")
                        return
                    row = conn.execute(
                        "SELECT * FROM menu_items WHERE id = ?", (item_id,)
                    ).fetchone()
                self.send_json(HTTPStatus.OK, {"item": row_to_menu_item(row)})
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        match = re.match(r"^/api/orders/(\d+)$", path)
        if not match:
            self.send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            return
        if not self.require_auth(("staff", "owner")):
            return

        order_id = int(match.group(1))
        try:
            body = self.read_json()
            status = str(body.get("status", "")).strip().lower()
            if status not in VALID_STATUSES:
                raise ValueError(f"Status must be one of: {', '.join(sorted(VALID_STATUSES))}.")

            with _DB_LOCK, get_db() as conn:
                cur = conn.execute(
                    "UPDATE orders SET status = ? WHERE id = ?",
                    (status, order_id),
                )
                if cur.rowcount == 0:
                    self.send_error_json(HTTPStatus.NOT_FOUND, "Order not found.")
                    return
            self.send_json(HTTPStatus.OK, {"id": order_id, "status": status})
        except ValueError as exc:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))

    def do_PUT(self) -> None:
        path = unquote(urlparse(self.path).path)
        if path == "/api/store-status":
            if not self.require_auth(("owner",)):
                return
            try:
                body = self.read_json()
                mode = str(body.get("mode", "open")).strip().lower()
                if mode not in VALID_STORE_MODES:
                    raise ValueError("Mode must be open, paused, or closed.")
                schedule_enabled = parse_bool(body.get("schedule_enabled"), False)
                open_time = str(body.get("open_time", "11:00")).strip()
                close_time = str(body.get("close_time", "23:00")).strip()
                if not _is_valid_hhmm(open_time) or not _is_valid_hhmm(close_time):
                    raise ValueError("Open and close times must use HH:MM (24-hour) format.")
                message = str(body.get("message", "")).strip()[:240]
                payload = {
                    "mode": mode,
                    "schedule_enabled": schedule_enabled,
                    "open_time": open_time,
                    "close_time": close_time,
                    "message": message,
                }
                with _DB_LOCK, get_db() as conn:
                    conn.execute(
                        "INSERT INTO store_settings (key, value) VALUES ('hours', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (json.dumps(payload),),
                    )
                    status_info = get_store_status(conn)
                self.send_json(HTTPStatus.OK, status_info)
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        order_edit_match = re.match(r"^/api/orders/(\d+)$", path)
        if order_edit_match:
            if not self.enforce_rate_limit("orders"):
                return
            order_id = int(order_edit_match.group(1))
            user_token = self.get_cookie("hearth_user_token").strip()
            if not user_token:
                self.send_error_json(HTTPStatus.UNAUTHORIZED, "User session required.")
                return
            try:
                body = self.read_json()
                with _DB_LOCK, get_db() as conn:
                    order = conn.execute(
                        "SELECT * FROM orders WHERE id = ?", (order_id,)
                    ).fetchone()
                    if not order or order["user_token"] != user_token:
                        self.send_error_json(HTTPStatus.NOT_FOUND, "Order not found.")
                        return
                    win = order_edit_window_info(order["created_at"], order["status"])
                    if not win["editable"]:
                        raise ValueError("Orders can only be edited within 30 minutes of placing them (and before they are ready/completed).")

                    raw_items = body.get("items")
                    if not isinstance(raw_items, list) or len(raw_items) == 0:
                        raise ValueError("Order must contain at least one item.")

                    resolved_items = []
                    total = 0.0
                    for entry in raw_items:
                        if not isinstance(entry, dict):
                            raise ValueError("Invalid order item.")
                        try:
                            menu_item_id = int(entry.get("menu_item_id"))
                            quantity = int(entry.get("quantity", 1))
                        except (TypeError, ValueError) as exc:
                            raise ValueError("Invalid item ID or quantity.") from exc
                        if quantity < 1 or quantity > 99:
                            raise ValueError("Quantity must be between 1 and 99.")

                        menu_row = conn.execute(
                            "SELECT id, title, price, options, available FROM menu_items WHERE id = ?",
                            (menu_item_id,),
                        ).fetchone()
                        if not menu_row:
                            raise ValueError(f"Menu item #{menu_item_id} is no longer available.")
                        if not menu_row["available"]:
                            raise ValueError(f"{menu_row['title']} is currently sold out.")

                        display_title, unit_price = resolve_order_item_option(menu_row, entry.get("option"))
                        total += unit_price * quantity
                        resolved_items.append(
                            (menu_row["id"], display_title, unit_price, quantity)
                        )

                    new_notes = str(body.get("notes", order["notes"])).strip()[:400]
                    new_address = str(
                        body.get("delivery_address", order["delivery_address"])
                    ).strip()
                    if not new_address:
                        raise ValueError("Please provide a delivery address.")
                    if len(new_address) > 300:
                        raise ValueError("Address must be 300 characters or fewer.")
                    total = round(total, 2)

                    add_user_address(conn, user_token, new_address)
                    conn.execute(
                        "UPDATE orders SET delivery_address = ?, notes = ?, total = ? WHERE id = ?",
                        (new_address, new_notes, total, order_id),
                    )
                    conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
                    conn.executemany(
                        """
                        INSERT INTO order_items (order_id, menu_item_id, title, unit_price, quantity)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        [(order_id, mid, title, price, qty) for mid, title, price, qty in resolved_items],
                    )
                    summary = ", ".join(f"{qty}x {title}" for _, title, _, qty in resolved_items)
                    msg = f"Order #{order_id} was edited by the customer — {summary} (New total: Rs {int(total) if total.is_integer() else round(total, 2)})."
                    conn.execute(
                        "INSERT INTO chat_messages (user_token, sender, message, read_by_staff, created_at) VALUES (?, 'client', ?, 0, ?)",
                        (user_token, msg[:600], utc_now_iso()),
                    )
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "order": {
                            "id": order_id,
                            "delivery_address": new_address,
                            "notes": new_notes,
                            "status": order["status"],
                            "total": total,
                            "items": [
                                {
                                    "menu_item_id": mid,
                                    "title": title,
                                    "unit_price": price,
                                    "quantity": qty,
                                    "line_total": round(price * qty, 2),
                                }
                                for mid, title, price, qty in resolved_items
                            ],
                        }
                    },
                )
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        page_match = re.match(r"^/api/pages/(\d+)$", path)
        if page_match:
            if not self.require_auth(("owner",)):
                return
            page_id = int(page_match.group(1))
            try:
                body = self.read_json()
                title = str(body.get("title", "")).strip()
                if not title:
                    raise ValueError("Page title is required.")
                if len(title) > 80:
                    raise ValueError("Page title must be 80 characters or fewer.")
                with _DB_LOCK, get_db() as conn:
                    cur = conn.execute(
                        "UPDATE menu_pages SET title = ? WHERE id = ?", (title, page_id)
                    )
                    if cur.rowcount == 0:
                        self.send_error_json(HTTPStatus.NOT_FOUND, "Menu page not found.")
                        return
                    row = conn.execute(
                        "SELECT * FROM menu_pages WHERE id = ?", (page_id,)
                    ).fetchone()
                self.send_json(HTTPStatus.OK, {"page": row_to_menu_page(row)})
            except ValueError as exc:
                self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        match = re.match(r"^/api/menu/(\d+)$", path)
        if not match:
            self.send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            return
        if not self.require_auth(("owner",)):
            return

        item_id = int(match.group(1))
        try:
            body = self.read_json()
            with _DB_LOCK, get_db() as conn:
                existing = conn.execute(
                    "SELECT * FROM menu_items WHERE id = ?", (item_id,)
                ).fetchone()
                if not existing:
                    self.send_error_json(HTTPStatus.NOT_FOUND, "Menu item not found.")
                    return

                title = str(body.get("title", existing["title"])).strip()
                description = str(body.get("description", existing["description"])).strip()
                long_description = str(
                    body.get("long_description", existing["long_description"])
                ).strip()
                price = parse_price(body.get("price", existing["price"]))
                if "options" in body:
                    options = parse_item_options(body.get("options"))
                else:
                    options = parse_item_options(existing["options"] if "options" in existing.keys() else "[]")
                if options and price == 0:
                    price = options[0]["price"]
                available = (
                    1 if parse_bool(body.get("available"), bool(existing["available"])) else 0
                    if "available" in body
                    else int(existing["available"])
                )
                image_data = str(body.get("image_data", "")).strip()
                page_id = existing["page_id"]

                if "page_id" in body and body.get("page_id") is not None:
                    try:
                        candidate_page_id = int(body.get("page_id"))
                    except (TypeError, ValueError) as exc:
                        raise ValueError("Invalid menu page.") from exc
                    if not conn.execute(
                        "SELECT id FROM menu_pages WHERE id = ?", (candidate_page_id,)
                    ).fetchone():
                        raise ValueError("Selected menu page does not exist.")
                    page_id = candidate_page_id

                if not title:
                    raise ValueError("Title is required.")
                if len(description) > 600:
                    raise ValueError("Description must be 600 characters or fewer.")
                if len(long_description) > 4000:
                    raise ValueError("Long description must be 4,000 characters or fewer.")

                old_images = parse_item_images_list(existing["images"], existing["image_url"] or "")
                if "images" in body:
                    images, image_url = save_item_images(body.get("images"))
                elif image_data:
                    images, image_url = save_item_images(None, image_data=image_data)
                elif "image_url" in body:
                    images, image_url = save_item_images(None, image_url=str(body.get("image_url", "")).strip())
                else:
                    images = old_images
                    image_url = images[0] if images else ""

                conn.execute(
                    """
                    UPDATE menu_items
                    SET page_id = ?, title = ?, description = ?, long_description = ?, price = ?, image_url = ?, images = ?, options = ?, available = ?
                    WHERE id = ?
                    """,
                    (page_id, title, description, long_description, price, image_url, json.dumps(images), json.dumps(options), available, item_id),
                )
                row = conn.execute(
                    "SELECT * FROM menu_items WHERE id = ?", (item_id,)
                ).fetchone()

            kept = set(images)
            for old_img in old_images:
                if old_img not in kept:
                    remove_uploaded_image(old_img)
            self.send_json(HTTPStatus.OK, {"item": row_to_menu_item(row)})
        except ValueError as exc:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(exc))

    def do_DELETE(self) -> None:
        path = unquote(urlparse(self.path).path)
        addr_match = re.match(r"^/api/addresses/(\d+)$", path)
        if addr_match:
            idx = int(addr_match.group(1))
            with _DB_LOCK, get_db() as conn:
                token, is_new = self.resolve_user_token(conn)
                row = conn.execute("SELECT addresses FROM users WHERE token = ?", (token,)).fetchone()
                addresses = parse_addresses(row["addresses"] if row else "[]")
                if idx < 0 or idx >= len(addresses):
                    self.send_error_json(HTTPStatus.NOT_FOUND, "Address not found.")
                    return
                removed = addresses.pop(idx)
                conn.execute(
                    "UPDATE users SET addresses = ?, last_seen_at = ? WHERE token = ?",
                    (json.dumps(addresses), utc_now_iso(), token),
                )
            self.send_json(
                HTTPStatus.OK,
                {"addresses": addresses, "removed": removed},
                user_cookie=token if is_new else None,
            )
            return

        page_match = re.match(r"^/api/pages/(\d+)$", path)
        if page_match:
            if not self.require_auth(("owner",)):
                return
            page_id = int(page_match.group(1))
            with _DB_LOCK, get_db() as conn:
                pages = conn.execute(
                    "SELECT id FROM menu_pages ORDER BY sort_order ASC, id ASC"
                ).fetchall()
                if not any(p["id"] == page_id for p in pages):
                    self.send_error_json(HTTPStatus.NOT_FOUND, "Menu page not found.")
                    return
                if len(pages) <= 1:
                    self.send_error_json(
                        HTTPStatus.BAD_REQUEST, "Cannot delete the last remaining menu page."
                    )
                    return
                fallback_id = next(p["id"] for p in pages if p["id"] != page_id)
                conn.execute(
                    "UPDATE menu_items SET page_id = ? WHERE page_id = ?",
                    (fallback_id, page_id),
                )
                conn.execute("DELETE FROM menu_pages WHERE id = ?", (page_id,))
            self.send_json(HTTPStatus.OK, {"deleted": page_id, "reassigned_to": fallback_id})
            return
        match = re.match(r"^/api/menu/(\d+)$", path)
        if not match:
            self.send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            return
        if not self.require_auth(("owner",)):
            return

        item_id = int(match.group(1))
        with _DB_LOCK, get_db() as conn:
            existing = conn.execute(
                "SELECT image_url, images FROM menu_items WHERE id = ?", (item_id,)
            ).fetchone()
            if not existing:
                self.send_error_json(HTTPStatus.NOT_FOUND, "Menu item not found.")
                return
            conn.execute("DELETE FROM menu_items WHERE id = ?", (item_id,))
        for img in parse_item_images_list(existing["images"], existing["image_url"] or ""):
            remove_uploaded_image(img)
        self.send_json(HTTPStatus.OK, {"deleted": item_id})


def main() -> None:
    init_storage()
    if BACKUP_INTERVAL_HOURS > 0:
        t = threading.Thread(target=_backup_scheduler, daemon=True, name="backup-scheduler")
        t.start()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer((host, port), RestaurantHandler)
    print(f"Restaurant app running at http://localhost:{port}")
    print(f"  Client menu:  http://localhost:{port}/")
    print(f"  Staff login:  http://localhost:{port}/login")
    print(f"  Owner studio: http://localhost:{port}/owner")
    print(f"  Orders board: http://localhost:{port}/orders")
    with _DB_LOCK, get_db() as conn:
        defaults = [
            r["username"]
            for r in conn.execute(
                "SELECT username FROM staff_accounts WHERE is_default_password = 1"
            ).fetchall()
        ]
    if defaults:
        print(
            f"  [SECURITY] Default password still active for: {', '.join(defaults)}. "
            "Change via /owner or OWNER_PASSWORD / STAFF_PASSWORD env vars."
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
