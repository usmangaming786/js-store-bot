"""
JS. STORE BOT
Premium Telegram digital-goods marketplace.

Run:
    pip install -r requirements.txt
    cp .env.example .env
    python jstorezone.py

The bot intentionally keeps the operational surface in Telegram.  Categories,
products, payment methods, copy, language preference, balances, deposits and
orders are stored in SQLite so normal store management never requires editing
this file.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import re
import secrets
import sqlite3
import string
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from html import escape
from pathlib import Path
from typing import Any, Callable, Iterable


def ensure_runtime_dependencies() -> None:
    """
    Some lightweight Telegram hosts install only packages they can infer from
    import names and miss the distribution name `python-telegram-bot`. Make
    startup self-healing while still keeping requirements.txt as the primary
    installation path.
    """
    required_modules = {
        "telegram": "python-telegram-bot==21.7",
        "dotenv": "python-dotenv==1.0.1",
        "cryptography": "cryptography==43.0.3",
    }
    missing = [package for module, package in required_modules.items() if importlib.util.find_spec(module) is None]
    if not missing:
        return
    requirements = Path(__file__).with_name("requirements.txt")
    command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    if requirements.exists():
        command.extend(["-r", str(requirements)])
    else:
        command.extend(missing)
    try:
        subprocess.check_call(command)
    except (OSError, subprocess.CalledProcessError) as error:
        print(
            "Dependency installation failed. Install the packages from "
            f"{requirements.name if requirements.exists() else 'requirements.txt'} "
            "before starting the bot.",
            file=sys.stderr,
        )
        raise error


ensure_runtime_dependencies()

from dotenv import load_dotenv
from cryptography.fernet import Fernet, InvalidToken
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# ---------------------------------------------------------------------------
# Configuration and safe logging
# ---------------------------------------------------------------------------

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = os.getenv("DATABASE_PATH", str(BASE_DIR / "jstorezone.db"))
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "8419689595").split(",")
    if value.strip().isdigit()
}
DEFAULT_LANGUAGE = os.getenv("DEFAULT_LANGUAGE", "en").strip().lower()
DEFAULT_SUPPORT = os.getenv("SUPPORT_USERNAME", "@xurveer").strip()
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("jstorezone")


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def money(value: Any) -> Decimal:
    try:
        # Keep three decimal places because some top-up prices in the catalog
        # intentionally use values such as 0.885. Display helpers still use
        # two decimals for ordinary wallet amounts.
        return Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")


def money_text(value: Any, currency: str = "USD") -> str:
    symbol = "$" if currency.upper() in {"USD", "$"} else currency.upper() + " "
    amount = money(value)
    decimals = 3 if amount != amount.quantize(Decimal("0.01")) else 2
    return f"{symbol}{amount:,.{decimals}f}"


def clean(value: Any) -> str:
    return escape(str(value or ""))


def make_code(prefix: str, size: int = 8) -> str:
    alphabet = string.ascii_uppercase + string.digits
    return prefix + "".join(secrets.choice(alphabet) for _ in range(size))


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def support_url(value: str) -> str:
    value = (value or "").strip()
    if value.startswith("https://") or value.startswith("http://"):
        return value
    return "https://t.me/" + value.lstrip("@")


FERNET_KEY = os.getenv("FERNET_KEY", "O9Q3IwY_V6TIRbg-yBhMZ__87azsPolg9M3q8XLxOvE=").strip()
if FERNET_KEY:
    try:
        CIPHER = Fernet(FERNET_KEY.encode())
    except (ValueError, TypeError):
        logger.warning("FERNET_KEY is invalid; sensitive fields will not be usable.")
        CIPHER = None
else:
    CIPHER = None


def encrypt_secret(value: str) -> str:
    if not CIPHER:
        # The bot refuses to collect sensitive order fields unless a key exists.
        raise RuntimeError("FERNET_KEY is required for sensitive order fields")
    return CIPHER.encrypt(value.encode()).decode()


def decrypt_secret(value: str) -> str:
    if not CIPHER:
        return "[encrypted — configure FERNET_KEY]"
    try:
        return CIPHER.decrypt(value.encode()).decode()
    except InvalidToken:
        return "[unavailable]"


# ---------------------------------------------------------------------------
# SQLite persistence
# ---------------------------------------------------------------------------

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL UNIQUE,
    username TEXT DEFAULT '',
    first_name TEXT DEFAULT '',
    last_name TEXT DEFAULT '',
    registered_at TEXT NOT NULL,
    balance NUMERIC NOT NULL DEFAULT 0 CHECK (balance >= 0),
    language TEXT NOT NULL DEFAULT 'en',
    is_banned INTEGER NOT NULL DEFAULT 0,
    last_activity TEXT NOT NULL,
    internal_note TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);

CREATE TABLE IF NOT EXISTS admins (
    telegram_id INTEGER PRIMARY KEY,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    emoji TEXT DEFAULT '🛒',
    description TEXT DEFAULT '',
    token TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    price NUMERIC NOT NULL CHECK (price >= 0),
    currency TEXT NOT NULL DEFAULT 'USD',
    delivery_time TEXT DEFAULT '1–10 Minutes',
    image_file_id TEXT DEFAULT '',
    stock INTEGER NOT NULL DEFAULT -1,
    is_active INTEGER NOT NULL DEFAULT 1,
    required_fields TEXT NOT NULL DEFAULT '[]',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id, is_active);

CREATE TABLE IF NOT EXISTS product_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    field_key TEXT NOT NULL,
    label TEXT NOT NULL,
    field_type TEXT NOT NULL DEFAULT 'text',
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS payment_methods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    network TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL,
    memo TEXT DEFAULT '',
    instructions TEXT DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS deposits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deposit_code TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    method_id INTEGER NOT NULL REFERENCES payment_methods(id),
    amount NUMERIC NOT NULL CHECK (amount > 0),
    tx_hash TEXT NOT NULL UNIQUE,
    screenshot_file_id TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL,
    reviewed_at TEXT DEFAULT '',
    reviewed_by INTEGER DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_deposits_status ON deposits(status, created_at);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    product_name TEXT NOT NULL,
    price NUMERIC NOT NULL CHECK (price >= 0),
    currency TEXT NOT NULL DEFAULT 'USD',
    status TEXT NOT NULL DEFAULT 'PENDING',
    customer_data TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT DEFAULT '',
    cancelled_at TEXT DEFAULT '',
    refunded_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, created_at);

CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity INTEGER NOT NULL DEFAULT 1,
    unit_price NUMERIC NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    transaction_type TEXT NOT NULL,
    amount NUMERIC NOT NULL,
    balance_before NUMERIC NOT NULL,
    balance_after NUMERIC NOT NULL,
    reference TEXT NOT NULL UNIQUE,
    reason TEXT DEFAULT '',
    admin_id INTEGER DEFAULT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transactions_user ON transactions(user_id, created_at);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS broadcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    content TEXT DEFAULT '',
    file_id TEXT DEFAULT '',
    button_text TEXT DEFAULT '',
    button_url TEXT DEFAULT '',
    total INTEGER NOT NULL DEFAULT 0,
    sent INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    blocked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    admin_id INTEGER NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS languages (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    is_enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS translations (
    key TEXT NOT NULL,
    language TEXT NOT NULL REFERENCES languages(code),
    value TEXT NOT NULL,
    PRIMARY KEY (key, language)
);
"""


@contextmanager
def db(write: bool = False):
    connection = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        if write:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        if write:
            connection.commit()
    except Exception:
        if write:
            connection.rollback()
        raise
    finally:
        connection.close()


LANGUAGES = [
    ("en", "🇬🇧 English"), ("bn", "🇧🇩 বাংলা"), ("hi", "🇮🇳 हिन्दी"),
    ("ar", "🇸🇦 العربية"), ("zh", "🇨🇳 中文"), ("es", "🇪🇸 Español"),
    ("fr", "🇫🇷 Français"), ("de", "🇩🇪 Deutsch"), ("pt", "🇵🇹 Português"),
    ("ru", "🇷🇺 Русский"), ("tr", "🇹🇷 Türkçe"), ("id", "🇮🇩 Bahasa Indonesia"),
    ("ms", "🇲🇾 Bahasa Melayu"), ("ja", "🇯🇵 日本語"), ("ko", "🇰🇷 한국어"),
    ("vi", "🇻🇳 Tiếng Việt"), ("th", "🇹🇭 ไทย"), ("fil", "🇵🇭 Filipino"),
    ("uk", "🇺🇦 Українська"), ("it", "🇮🇹 Italiano"), ("nl", "🇳🇱 Nederlands"),
    ("pl", "🇵🇱 Polski"),
]

CATEGORY_TOKEN_DEFAULTS = {
    "pubg uc": "#9173",
    "pubg card purchase": "#9174",
    "pubg cn web": "#9175",
    "call of duty cp": "#9176",
    "codm accounts": "#9177",
    "voucher & gift card": "#9178",
}

TRANSLATIONS = {
    "shop": {"en": "🛒 Open Shop", "bn": "🛒 শপ খুলুন"},
    "profile": {"en": "👤 My Profile", "bn": "👤 আমার প্রোফাইল"},
    "balance": {"en": "💰 Add Balance", "bn": "💰 ব্যালেন্স যোগ করুন"},
    "orders": {"en": "📦 My Orders", "bn": "📦 আমার অর্ডার"},
    "language": {"en": "🌐 Language", "bn": "🌐 ভাষা"},
    "support": {"en": "💬 Support", "bn": "💬 সাপোর্ট"},
    "back": {"en": "◀️ Back", "bn": "◀️ ফিরে যান"},
    "cancel": {"en": "❌ Cancel", "bn": "❌ বাতিল"},
    "welcome_title": {"en": "🎮 WELCOME TO JS. STORE", "bn": "🎮 JS. STORE-এ স্বাগতম"},
    "welcome_subtitle": {
        "en": "⚡ PREMIUM GAMING MARKETPLACE",
        "bn": "⚡ প্রিমিয়াম গেমিং মার্কেটপ্লেস",
    },
}


def next_category_token(conn: sqlite3.Connection) -> str:
    """Return a readable unique category token for admin stock control."""
    used = {
        row["token"]
        for row in conn.execute("SELECT token FROM categories WHERE token<>''").fetchall()
    }
    numeric = []
    for token in used:
        if token.startswith("#") and token[1:].isdigit():
            numeric.append(int(token[1:]))
    candidate = max(numeric or [9172]) + 1
    while f"#{candidate}" in used:
        candidate += 1
    return f"#{candidate}"


def migrate_category_catalog(conn: sqlite3.Connection) -> None:
    """Upgrade databases created by earlier builds without losing products."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(categories)").fetchall()}
    if "token" not in columns:
        conn.execute("ALTER TABLE categories ADD COLUMN token TEXT NOT NULL DEFAULT ''")

    # Split the original combined PUBG category into the three requested
    # customer-facing categories. Existing products are moved by their names.
    existing = {
        row["name"].strip().lower(): row
        for row in conn.execute("SELECT * FROM categories").fetchall()
    }
    category_specs = [
        ("PUBG UC", "🎮", "PUBG UC top-ups through UID", 0),
        ("PUBG CARD PURCHASE", "💳", "PUBG UC card purchase packages", 1),
        ("PUBG CN WEB", "🇨🇳", "PUBG China web purchase packages", 2),
        ("Call Of Duty CP", "🔥", "Call of Duty Mobile CP", 3),
        ("CODM Accounts", "👤", "Ready CODM account packages", 4),
        ("Voucher & Gift Card", "🎁", "Gaming vouchers and gift cards", 5),
    ]
    for name, emoji, description, sort_order in category_specs:
        if name.lower() not in existing:
            conn.execute(
                """INSERT INTO categories(name,emoji,description,token,sort_order,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (name, emoji, description, CATEGORY_TOKEN_DEFAULTS[name.lower()], sort_order, utc_now()),
            )

    rows = conn.execute("SELECT * FROM categories ORDER BY id").fetchall()
    used_tokens = set()
    for row in rows:
        desired = CATEGORY_TOKEN_DEFAULTS.get(row["name"].strip().lower(), "")
        token = row["token"] or desired
        if not token or token in used_tokens:
            token = next_category_token(conn)
        used_tokens.add(token)
        conn.execute("UPDATE categories SET token=? WHERE id=?", (token, row["id"]))

    pubg_card = conn.execute(
        "SELECT id FROM categories WHERE lower(name)=lower('PUBG CARD PURCHASE')"
    ).fetchone()["id"]
    pubg_cn = conn.execute(
        "SELECT id FROM categories WHERE lower(name)=lower('PUBG CN WEB')"
    ).fetchone()["id"]
    conn.execute(
        "UPDATE products SET category_id=? WHERE lower(name) LIKE '%card purchase%'",
        (pubg_card,),
    )
    conn.execute(
        "UPDATE products SET category_id=? WHERE lower(name) LIKE '%cn web%'",
        (pubg_cn,),
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_token ON categories(token)")


def init_db() -> None:
    with db(write=True) as conn:
        conn.executescript(SCHEMA)
        migrate_category_catalog(conn)
        for code, name in LANGUAGES:
            conn.execute(
                "INSERT OR IGNORE INTO languages(code,name,is_enabled) VALUES(?,?,1)",
                (code, name),
            )
        for key, values in TRANSLATIONS.items():
            for language, value in values.items():
                conn.execute(
                    "INSERT OR IGNORE INTO translations(key,language,value) VALUES(?,?,?)",
                    (key, language, value),
                )
        for admin_id in ADMIN_IDS:
            conn.execute(
                "INSERT OR IGNORE INTO admins(telegram_id,added_at) VALUES(?,?)",
                (admin_id, utc_now()),
            )
        defaults = {
            "store_name": "🎮 JS. STORE",
            "store_description": "Buy premium gaming products through a fast and secure ordering system.",
            "support_username": DEFAULT_SUPPORT,
            "currency": "USD",
            "default_language": DEFAULT_LANGUAGE if DEFAULT_LANGUAGE in {x[0] for x in LANGUAGES} else "en",
            "maintenance_mode": "0",
            "welcome_message": "",
            "footer": "FAST • SECURE • PREMIUM • RELIABLE",
            "maintenance_message": "The store is temporarily unavailable. Please try again later.",
        }
        for key, value in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, value))

        if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            seed_catalog(conn)
        if conn.execute("SELECT COUNT(*) FROM payment_methods").fetchone()[0] == 0:
            seed_payments(conn)


def seed_payments(conn: sqlite3.Connection) -> None:
    methods = [
        ("💰 BEP20 (USDT)", "BEP20", "0x63b74324866fd95155be2E4A532614D323E7d717", "", "Verify the network and address before sending."),
        ("💰 ERC20 (USDT)", "ERC20", "0x63b74324866fd95155be2E4A532614D323E7d717", "", "Verify the network and address before sending."),
    ]
    conn.executemany(
        "INSERT INTO payment_methods(name,network,address,memo,instructions,sort_order) VALUES(?,?,?,?,?,?)",
        [(a, b, c, d, e, i) for i, (a, b, c, d, e) in enumerate(methods)],
    )


def add_product(
    conn: sqlite3.Connection,
    category_id: int,
    name: str,
    price: str,
    fields: list[dict[str, str]],
    delivery: str = "1–10 Minutes",
    description: str = "",
) -> None:
    timestamp = utc_now()
    cursor = conn.execute(
        """INSERT INTO products(category_id,name,description,price,delivery_time,
           required_fields,sort_order,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (category_id, name, description, float(money(price)), delivery, json.dumps(fields), 0, timestamp, timestamp),
    )
    product_id = cursor.lastrowid
    for index, field in enumerate(fields):
        conn.execute(
            "INSERT INTO product_fields(product_id,field_key,label,field_type,sort_order) VALUES(?,?,?,?,?)",
            (product_id, field["key"], field["label"], field.get("type", "text"), index),
        )


def seed_catalog(conn: sqlite3.Connection) -> None:
    def category_id(name: str) -> int:
        return conn.execute(
            "SELECT id FROM categories WHERE lower(name)=lower(?)", (name,)
        ).fetchone()["id"]

    pubg = category_id("PUBG UC")
    card = category_id("PUBG CARD PURCHASE")
    cn_web = category_id("PUBG CN WEB")
    codm = category_id("Call Of Duty CP")
    accounts = category_id("CODM Accounts")
    uid = [{"key": "pubg_uid", "label": "PUBG UID", "type": "text"}]
    account = [
        {"key": "account_email", "label": "Account Email", "type": "email"},
        {"key": "account_password", "label": "Account Password", "type": "password"},
    ]
    for label, price in [("60 UC", ".89"), ("325 UC", "4.60"), ("660 UC", "8.90"), ("1,800 UC", "21.90"), ("3,850 UC", "42.40"), ("8,100 UC", "83.10")]:
        add_product(conn, pubg, f"💎 {label} — UID Purchase", price, uid, "1–2 Minutes")
    for label, price in [("60 UC", ".885"), ("325 UC", "4.650"), ("660 UC", "8.800"), ("1,800 UC", "21.600"), ("3,850 UC", "42.200"), ("8,100 UC", "82.500")]:
        add_product(conn, cn_web, f"🇨🇳 {label} — CN Web", price, [{"key": "player_id", "label": "Player ID", "type": "text"}, {"key": "region", "label": "Region", "type": "text"}], "2–15 Minutes")
    for label, price in [("1,800 UC", "22.40"), ("3,850 UC", "42.80"), ("8,100 UC", "84.00")]:
        add_product(conn, card, f"💳 {label} — Card Purchase", price, [{"key": "player_id", "label": "Player ID", "type": "text"}], "5–10 Minutes")
    for label, price in [("480 CP", "4.35"), ("880 CP", "8.60"), ("2,400 CP", "18.00"), ("5,000 CP", "39.30"), ("10,800 CP", "76.70"), ("21,600 CP", "136.00"), ("32,400 CP", "220.00"), ("54,000 CP", "335.00")]:
        add_product(conn, codm, f"🪙 {label}", price, account, "1–10 Minutes")
    for label, price in [("10 CODM Accounts", "50"), ("30 CODM Accounts", "120"), ("50 CODM Accounts", "150"), ("100 CODM Accounts", "300")]:
        add_product(conn, accounts, f"👤 {label}", price, [], "Contact support after confirmation")


def get_setting(key: str, default: str = "") -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with db(write=True) as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def ensure_user(tg_user) -> sqlite3.Row:
    now = utc_now()
    with db(write=True) as conn:
        existing = conn.execute("SELECT * FROM users WHERE telegram_id=?", (tg_user.id,)).fetchone()
        if existing:
            conn.execute(
                """UPDATE users SET username=?,first_name=?,last_name=?,last_activity=?
                   WHERE telegram_id=?""",
                (tg_user.username or "", tg_user.first_name or "", tg_user.last_name or "", now, tg_user.id),
            )
        else:
            conn.execute(
                """INSERT INTO users(telegram_id,username,first_name,last_name,registered_at,
                   language,last_activity) VALUES(?,?,?,?,?,?,?)""",
                (tg_user.id, tg_user.username or "", tg_user.first_name or "", tg_user.last_name or "", now, get_setting("default_language", "en"), now),
            )
        return conn.execute("SELECT * FROM users WHERE telegram_id=?", (tg_user.id,)).fetchone()


def user_row(telegram_id: int) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()


def get_translation(key: str, language: str) -> str:
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM translations WHERE key=? AND language=?", (key, language)
        ).fetchone()
        if row:
            return row["value"]
        row = conn.execute(
            "SELECT value FROM translations WHERE key=? AND language='en'", (key,)
        ).fetchone()
        return row["value"] if row else key


def tr(telegram_id: int, key: str) -> str:
    row = user_row(telegram_id)
    return get_translation(key, row["language"] if row else "en")


def is_banned(telegram_id: int) -> bool:
    row = user_row(telegram_id)
    return bool(row and row["is_banned"])


def main_keyboard(telegram_id: int) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [tr(telegram_id, "shop"), tr(telegram_id, "profile")],
            [tr(telegram_id, "balance"), tr(telegram_id, "orders")],
            [tr(telegram_id, "language"), tr(telegram_id, "support")],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def inline_back_cancel(telegram_id: int, back_callback: str = "home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(tr(telegram_id, "back"), callback_data=back_callback),
            InlineKeyboardButton(tr(telegram_id, "cancel"), callback_data="cancel"),
        ]]
    )


async def safe_send(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, **kwargs):
    try:
        return await context.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, **kwargs)
    except RetryAfter as error:
        await asyncio.sleep(error.retry_after + 0.2)
        return await context.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, **kwargs)
    except (Forbidden, BadRequest) as error:
        logger.info("Message not delivered to %s: %s", chat_id, type(error).__name__)
    except TelegramError:
        logger.exception("Telegram send failed for %s", chat_id)


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------

def welcome_text(telegram_id: int) -> str:
    store_name = get_setting("store_name", "🎮 JS. STORE")
    custom = get_setting("welcome_message")
    if custom:
        return custom.replace("{store_name}", clean(store_name)).replace("{support}", clean(get_setting("support_username")))
    return (
        f"<b>{clean(store_name)}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>{tr(telegram_id, 'welcome_subtitle')}</b>\n\n"
        f"{clean(get_setting('store_description'))}\n\n"
        "🎮 PUBG UC\n🔥 Call of Duty Mobile CP\n👤 CODM Accounts\n🛒 More products coming soon\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>⚡ Fast Processing</b>\n<b>🔐 Secure Ordering</b>\n"
        "<b>💬 Customer Support</b>\n<b>💎 Premium Service</b>\n\n"
        "<i>Choose an option below to continue.</i>"
    )


def admin_only(handler: Callable):
    @wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or not is_admin(user.id):
            if update.callback_query:
                await update.callback_query.answer("Admin access required.", show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text("⛔ Admin access required.")
            return
        return await handler(update, context)
    return wrapper


def admin_dashboard_markup() -> InlineKeyboardMarkup:
    rows = [
        [("👥 Users", "adm:users"), ("💰 Deposits", "adm:deposits")],
        [("📦 Orders", "adm:orders"), ("🛒 Products", "adm:products")],
        [("📦 Edit Stock / OUT", "adm:stock")],
        [("📂 Categories", "adm:categories"), ("💳 Payments", "adm:payments")],
        [("📢 Broadcast", "adm:broadcast"), ("🎟 Coupons", "adm:coupons")],
        [("⚙️ Settings", "adm:settings"), ("🌐 Languages", "adm:languages")],
        [("📊 Statistics", "adm:stats"), ("🔧 Maintenance", "adm:maintenance")],
    ]
    return InlineKeyboardMarkup([[InlineKeyboardButton(a, callback_data=b) for a, b in row] for row in rows])


def admin_panel_text() -> str:
    return (
        "<b>⚙️ JS. STORE ADMIN PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Control users, money, orders, products, payments and store settings.\n\n"
        "<i>Choose a section below.</i>"
    )


async def show_home(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = ensure_user(update.effective_user)
    context.user_data.clear()
    if user["is_banned"] and not is_admin(user["telegram_id"]):
        await update.effective_message.reply_text("⛔ Your account is restricted. Please contact support.")
        return
    if get_setting("maintenance_mode") == "1" and not is_admin(user["telegram_id"]):
        await update.effective_message.reply_text(
            f"<b>🔧 STORE MAINTENANCE</b>\n\n{clean(get_setting('maintenance_message'))}",
            parse_mode=ParseMode.HTML,
        )
        return
    await update.effective_message.reply_text(
        welcome_text(user["telegram_id"]), parse_mode=ParseMode.HTML, reply_markup=main_keyboard(user["telegram_id"])
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_home(update, context)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ensure_user(update.effective_user)
    context.user_data.clear()
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            welcome_text(update.effective_user.id), parse_mode=ParseMode.HTML, reply_markup=admin_dashboard_markup() if is_admin(update.effective_user.id) else None
        )
    else:
        await update.effective_message.reply_text(
            "Operation cancelled.", reply_markup=main_keyboard(update.effective_user.id)
        )


# ---------------------------------------------------------------------------
# User shop, profile, language and support
# ---------------------------------------------------------------------------

async def show_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = ensure_user(update.effective_user)
    with db() as conn:
        stats = conn.execute(
            """SELECT COUNT(*) total,
              SUM(CASE WHEN status='COMPLETED' THEN 1 ELSE 0 END) completed,
              SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END) pending,
              SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) cancelled
              FROM orders WHERE user_id=?""", (user["id"],)
        ).fetchone()
    username = f"@{clean(user['username'])}" if user["username"] else "Not set"
    text = (
        "<b>👤 MY PROFILE</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 User ID: <code>{user['telegram_id']}</code>\n"
        f"👤 Username: {username}\n"
        f"💰 Balance: <b>{money_text(user['balance'])}</b>\n\n"
        f"📦 Total Orders: {stats['total'] or 0}\n"
        f"✅ Completed: {stats['completed'] or 0}\n"
        f"⏳ Pending: {stats['pending'] or 0}\n"
        f"❌ Cancelled: {stats['cancelled'] or 0}\n\n"
        f"📅 Joined: {clean(user['registered_at'][:10])}"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=main_keyboard(user["telegram_id"]))


async def show_languages(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with db() as conn:
        rows = conn.execute("SELECT code,name FROM languages WHERE is_enabled=1 ORDER BY rowid").fetchall()
    keyboard = []
    row = []
    for language in rows:
        row.append(InlineKeyboardButton(language["name"], callback_data=f"lang:{language['code']}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("◀️ Back", callback_data="home")])
    target = update.callback_query.message if update.callback_query else update.effective_message
    await target.reply_text("<b>🌐 CHOOSE LANGUAGE</b>\n\nYour preference is saved to your account.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(keyboard))


async def show_support(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    username = get_setting("support_username", DEFAULT_SUPPORT)
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Contact Support", url=support_url(username))],
        [InlineKeyboardButton("◀️ Back", callback_data="home")],
    ])
    await update.effective_message.reply_text(
        f"<b>💬 CUSTOMER SUPPORT</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        "Need help with your payment or order?\nOur support team is ready to help.\n\n"
        f"Support: <b>{clean(username)}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )


async def show_shop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = ensure_user(update.effective_user)
    with db() as conn:
        categories = conn.execute(
            "SELECT * FROM categories WHERE is_active=1 ORDER BY sort_order,id"
        ).fetchall()
    buttons = [[InlineKeyboardButton(f"{c['emoji']} {c['name']}", callback_data=f"cat:{c['id']}")] for c in categories]
    buttons.append([InlineKeyboardButton("◀️ Back", callback_data="home")])
    text = "<b>🛒 PREMIUM SHOP</b>\n━━━━━━━━━━━━━━━━━━━━━━\nChoose a category:"
    target = update.callback_query.message if update.callback_query else update.effective_message
    await target.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def show_category(query, category_id: int) -> None:
    with db() as conn:
        category = conn.execute("SELECT * FROM categories WHERE id=? AND is_active=1", (category_id,)).fetchone()
        products = conn.execute(
            "SELECT * FROM products WHERE category_id=? AND is_active=1 ORDER BY sort_order,id", (category_id,)
        ).fetchall()
    if not category:
        await query.answer("Category is unavailable.", show_alert=True)
        return
    buttons = []
    for product in products:
        if product["stock"] == 0:
            buttons.append([
                InlineKeyboardButton(
                    f"❌ {product['name']} — OUT OF STOCK",
                    callback_data=f"out:{product['id']}",
                )
            ])
        else:
            buttons.append([
                InlineKeyboardButton(
                    f"{product['name']} — {money_text(product['price'], product['currency'])}",
                    callback_data=f"product:{product['id']}",
                )
            ])
    buttons.append([InlineKeyboardButton("◀️ Categories", callback_data="shop")])
    await query.edit_message_text(
        f"<b>{clean(category['emoji'])} {clean(category['name'])}</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{clean(category['description'])}\n\nSelect a product:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


def product_fields(product: sqlite3.Row) -> list[dict[str, str]]:
    try:
        return json.loads(product["required_fields"] or "[]")
    except json.JSONDecodeError:
        return []


async def show_product(query, context: ContextTypes.DEFAULT_TYPE, product_id: int) -> None:
    with db() as conn:
        product = conn.execute(
            """SELECT p.*,c.name category_name,c.emoji FROM products p
               JOIN categories c ON c.id=p.category_id
               WHERE p.id=? AND p.is_active=1""", (product_id,)
        ).fetchone()
    if not product or product["stock"] == 0:
        await query.answer("This product is currently unavailable.", show_alert=True)
        return
    user = user_row(query.from_user.id)
    price = money(product["price"])
    if money(user["balance"]) < price:
        await query.edit_message_text(
            f"<b>❌ INSUFFICIENT BALANCE</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 Your Balance: <b>{money_text(user['balance'])}</b>\n"
            f"💵 Required: <b>{money_text(price, product['currency'])}</b>\n"
            f"❗ You need: <b>{money_text(price-money(user['balance']), product['currency'])} more</b>\n\n"
            "Please add balance before placing this order.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💰 Add Balance", callback_data="deposit")],
                [InlineKeyboardButton("◀️ Back", callback_data=f"cat:{product['category_id']}")],
            ]),
        )
        return
    context.user_data.clear()
    context.user_data.update({"state": "purchase_confirm", "product_id": product_id, "purchase_data": {}})
    fields = product_fields(product)
    if fields:
        context.user_data["state"] = "purchase_field"
        context.user_data["field_index"] = 0
        await ask_next_product_field(query.message, context, product)
        return
    await show_purchase_confirmation(query.message, context, product)


async def ask_next_product_field(message, context: ContextTypes.DEFAULT_TYPE, product: sqlite3.Row) -> None:
    fields = product_fields(product)
    index = context.user_data.get("field_index", 0)
    if index >= len(fields):
        await show_purchase_confirmation(message, context, product)
        return
    field = fields[index]
    context.user_data["expected_field"] = field
    label = clean(field["label"])
    await message.reply_text(
        f"<b>📝 ENTER {label.upper()}</b>\n\nSend only the requested value.",
        parse_mode=ParseMode.HTML,
        reply_markup=inline_back_cancel(message.chat_id, f"cat:{product['category_id']}"),
    )


async def show_purchase_confirmation(message, context, product: sqlite3.Row) -> None:
    context.user_data["state"] = "purchase_confirm"
    data = context.user_data.get("purchase_data", {})
    lines = [
        "<b>🛒 ORDER CONFIRMATION</b>", "━━━━━━━━━━━━━━━━━━━━━━",
        f"🎮 Product: <b>{clean(product['name'])}</b>",
        f"💵 Price: <b>{money_text(product['price'], product['currency'])}</b>",
        f"⚡ Delivery: {clean(product['delivery_time'])}",
    ]
    for field in product_fields(product):
        value = data.get(field["key"], "")
        display = "••••••••" if field.get("type") == "password" else clean(value)
        lines.append(f"{clean(field['label'])}: <code>{display}</code>")
    lines += ["━━━━━━━━━━━━━━━━━━━━━━", "<b>⚠️ Confirm this order?</b>"]
    await message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ CONFIRM ORDER", callback_data="purchase:confirm")],
            [InlineKeyboardButton("❌ CANCEL", callback_data="cancel")],
        ]),
    )


def create_order(telegram_id: int, product_id: int, data: dict[str, str]) -> tuple[str | None, str]:
    """Create an order and debit the wallet in one SQLite transaction."""
    with db(write=True) as conn:
        user = conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
        product = conn.execute("SELECT * FROM products WHERE id=? AND is_active=1", (product_id,)).fetchone()
        if not user or not product:
            return None, "Product is no longer available."
        if product["stock"] == 0:
            return None, "This product is out of stock."
        price = money(product["price"])
        current = money(user["balance"])
        if current < price:
            return None, "Your balance is no longer sufficient."
        stored_data = {}
        for field in product_fields(product):
            value = str(data.get(field["key"], "")).strip()
            if not value:
                return None, f"Missing field: {field['label']}"
            if field.get("type") == "password":
                try:
                    stored_data[field["key"]] = {"encrypted": encrypt_secret(value)}
                except RuntimeError:
                    return None, "Sensitive checkout is temporarily unavailable. Admin must configure FERNET_KEY."
            else:
                stored_data[field["key"]] = value
        order_code = "#" + make_code("JS", 8)
        now = utc_now()
        new_balance = current - price
        conn.execute("UPDATE users SET balance=? WHERE id=?", (float(new_balance), user["id"]))
        conn.execute(
            """INSERT INTO orders(order_code,user_id,product_id,product_name,price,currency,
               customer_data,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (order_code, user["id"], product_id, product["name"], float(price), product["currency"], json.dumps(stored_data), "PENDING", now, now),
        )
        order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO order_items(order_id,product_id,quantity,unit_price) VALUES(?,?,1,?)",
            (order_id, product_id, float(price)),
        )
        conn.execute(
            """INSERT INTO transactions(user_id,transaction_type,amount,balance_before,
               balance_after,reference,reason,created_at) VALUES(?,?,?,?,?,?,?,?)""",
            (user["id"], "ORDER_DEBIT", float(-price), float(current), float(new_balance), order_code, product["name"], now),
        )
        if product["stock"] > 0:
            conn.execute("UPDATE products SET stock=stock-1,updated_at=? WHERE id=?", (now, product_id))
        return order_code, ""


# ---------------------------------------------------------------------------
# Deposits and balance
# ---------------------------------------------------------------------------

async def show_deposit_methods(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with db() as conn:
        methods = conn.execute("SELECT * FROM payment_methods WHERE is_active=1 ORDER BY sort_order,id").fetchall()
    keyboard = [[InlineKeyboardButton(m["name"], callback_data=f"dep_method:{m['id']}")] for m in methods]
    keyboard.append([InlineKeyboardButton("◀️ Back", callback_data="home")])
    target = update.callback_query.message if update.callback_query else update.effective_message
    await target.reply_text("<b>💰 ADD BALANCE</b>\n━━━━━━━━━━━━━━━━━━━━━━\nChoose your payment method:", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(keyboard))


async def begin_deposit(query, context: ContextTypes.DEFAULT_TYPE, method_id: int) -> None:
    with db() as conn:
        method = conn.execute("SELECT * FROM payment_methods WHERE id=? AND is_active=1", (method_id,)).fetchone()
    if not method:
        await query.answer("Payment method unavailable.", show_alert=True)
        return
    context.user_data.clear()
    context.user_data.update({"state": "deposit_amount", "deposit_method_id": method_id})
    memo = f"\n⚠️ Required memo: <code>{clean(method['memo'])}</code>" if method["memo"] else ""
    await query.edit_message_text(
        f"<b>{clean(method['name'])}</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Network: <b>{clean(method['network'])}</b>\nAddress:\n<code>{clean(method['address'])}</code>{memo}\n\n"
        f"{clean(method['instructions'])}\n\n"
        "<b>💵 ENTER DEPOSIT AMOUNT</b>\nSend the amount in USD.",
        parse_mode=ParseMode.HTML,
        reply_markup=inline_back_cancel(query.from_user.id, "deposit"),
    )


def deposit_amount(value: str) -> Decimal | None:
    try:
        number = Decimal(value.replace(",", "").replace("$", "").strip())
        if number <= 0 or number > Decimal("1000000"):
            return None
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


async def handle_deposit_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    state = context.user_data.get("state")
    if state == "deposit_amount":
        amount = deposit_amount(text)
        if amount is None:
            await update.effective_message.reply_text("❌ Enter a valid positive amount, for example <code>25.00</code>.", parse_mode=ParseMode.HTML)
            return True
        context.user_data["deposit_amount"] = str(amount)
        context.user_data["state"] = "deposit_tx"
        await update.effective_message.reply_text(
            "<b>🔗 SEND TRANSACTION HASH</b>\n\nSend the complete transaction hash.",
            parse_mode=ParseMode.HTML,
            reply_markup=inline_back_cancel(update.effective_user.id, "deposit"),
        )
        return True
    if state == "deposit_tx":
        tx_hash = text.strip()
        if len(tx_hash) < 8 or len(tx_hash) > 300:
            await update.effective_message.reply_text("❌ That transaction hash does not look valid. Please send it again.")
            return True
        with db() as conn:
            duplicate = conn.execute("SELECT 1 FROM deposits WHERE lower(tx_hash)=lower(?)", (tx_hash,)).fetchone()
        if duplicate:
            await update.effective_message.reply_text("❌ This transaction hash has already been submitted.")
            return True
        context.user_data["deposit_tx_hash"] = tx_hash
        context.user_data["state"] = "deposit_screenshot"
        await update.effective_message.reply_text(
            "<b>📸 SEND PAYMENT SCREENSHOT</b>\n\nA screenshot is required for manual review.",
            parse_mode=ParseMode.HTML,
            reply_markup=inline_back_cancel(update.effective_user.id, "deposit"),
        )
        return True
    if state == "purchase_field":
        product_id = context.user_data.get("product_id")
        with db() as conn:
            product = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
        field = context.user_data.get("expected_field", {})
        value = text.strip()
        if not value:
            await update.effective_message.reply_text("❌ This field cannot be empty.")
            return True
        if field.get("type") == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            await update.effective_message.reply_text("❌ Enter a valid email address.")
            return True
        if field.get("type") == "password" and len(value) < 4:
            await update.effective_message.reply_text("❌ Password must be at least 4 characters.")
            return True
        context.user_data.setdefault("purchase_data", {})[field["key"]] = value
        context.user_data["field_index"] = context.user_data.get("field_index", 0) + 1
        await ask_next_product_field(update.effective_message, context, product)
        return True
    if state == "admin_category":
        await finish_admin_category(update, context, text)
        return True
    if state == "admin_stock_token":
        token = text.strip().upper()
        with db() as conn:
            category = conn.execute(
                "SELECT id FROM categories WHERE upper(token)=?", (token,)
            ).fetchone()
        if not category:
            await update.effective_message.reply_text(
                "❌ Invalid category token. Send the exact token shown in the Stock panel."
            )
            return True
        context.user_data.clear()
        await send_stock_products(update.effective_message, category["id"])
        return True
    if state == "admin_product":
        await finish_admin_product(update, context, text)
        return True
    if state == "admin_payment":
        await finish_admin_payment(update, context, text)
        return True
    if state == "admin_setting":
        key = context.user_data.get("setting_key")
        if key and key.startswith("product_price:"):
            product_id = int(key.split(":", 1)[1])
            amount = deposit_amount(text)
            if amount is None:
                await update.effective_message.reply_text("❌ Send a valid positive price.")
                return True
            with db(write=True) as conn:
                conn.execute(
                    "UPDATE products SET price=?,updated_at=? WHERE id=?",
                    (float(amount), utc_now(), product_id),
                )
            context.user_data.clear()
            await update.effective_message.reply_text("✅ Product price updated.")
            await admin_dashboard(update, context)
            return True
        set_setting(key, text.strip())
        context.user_data.clear()
        await update.effective_message.reply_text(f"✅ Setting <code>{clean(key)}</code> updated.", parse_mode=ParseMode.HTML)
        await admin_dashboard(update, context)
        return True
    if state == "admin_translation":
        step = context.user_data.get("admin_step", 0)
        if step == 0:
            language = text.lower().strip()
            with db() as conn:
                exists = conn.execute("SELECT 1 FROM languages WHERE code=?", (language,)).fetchone()
            if not exists:
                await update.effective_message.reply_text("❌ Unknown language code. Use one of the enabled language codes shown in the Languages panel.")
                return True
            context.user_data["translation_language"] = language
            context.user_data["admin_step"] = 1
            await update.effective_message.reply_text("Step 2/3 — send the translation key, for example <code>shop</code> or <code>welcome_title</code>.", parse_mode=ParseMode.HTML)
        elif step == 1:
            context.user_data["translation_key"] = text.strip()[:100]
            context.user_data["admin_step"] = 2
            await update.effective_message.reply_text("Step 3/3 — send the translated text.")
        else:
            with db(write=True) as conn:
                conn.execute(
                    """INSERT INTO translations(key,language,value) VALUES(?,?,?)
                       ON CONFLICT(key,language) DO UPDATE SET value=excluded.value""",
                    (context.user_data["translation_key"], context.user_data["translation_language"], text[:1000]),
                )
            context.user_data.clear()
            await update.effective_message.reply_text("✅ Translation saved.")
            await admin_dashboard(update, context)
        return True
    if state == "admin_product_edit":
        step = context.user_data.get("admin_step", 0)
        if step == 0:
            field = text.strip().lower()
            if field not in {"description", "delivery", "stock"}:
                await update.effective_message.reply_text("❌ Choose one: description, delivery or stock.")
                return True
            context.user_data["product_edit_field"] = field
            context.user_data["admin_step"] = 1
            await update.effective_message.reply_text(f"Send the new {field} value.")
        else:
            product_id = context.user_data["product_edit_id"]
            field = context.user_data["product_edit_field"]
            if field == "stock":
                if not re.fullmatch(r"-?\d+", text.strip()) or int(text.strip()) < -1:
                    await update.effective_message.reply_text("❌ Stock must be -1 for unlimited or a non-negative whole number.")
                    return True
                value: Any = int(text.strip())
                column = "stock"
            else:
                value = text[:500]
                column = "delivery_time" if field == "delivery" else "description"
            with db(write=True) as conn:
                conn.execute(f"UPDATE products SET {column}=?,updated_at=? WHERE id=?", (value, utc_now(), product_id))
            context.user_data.clear()
            await update.effective_message.reply_text("✅ Product details updated.")
            await admin_dashboard(update, context)
        return True
    if state == "admin_ban":
        await change_ban(update, int(text.strip()), True)
        context.user_data.clear()
        return True
    if state == "admin_broadcast":
        context.user_data["broadcast_payload"] = {"type": "text", "text": text}
        context.user_data["state"] = "admin_broadcast_confirm"
        await update.effective_message.reply_text(
            f"<b>📢 BROADCAST PREVIEW</b>\n━━━━━━━━━━━━━━━━━━━━━━\n{clean(text)}\n\nSend to all registered users?",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ SEND", callback_data="broadcast:send"), InlineKeyboardButton("❌ CANCEL", callback_data="cancel")]]),
        )
        return True
    return False


async def finish_deposit_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.user_data.get("state") != "deposit_screenshot":
        return
    photo = update.message.photo[-1]
    context.user_data["deposit_screenshot"] = photo.file_id
    context.user_data["state"] = "deposit_confirm"
    with db() as conn:
        method = conn.execute("SELECT * FROM payment_methods WHERE id=?", (context.user_data["deposit_method_id"],)).fetchone()
    await update.message.reply_text(
        f"<b>📋 DEPOSIT SUMMARY</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 Amount: <b>${clean(context.user_data['deposit_amount'])}</b>\n"
        f"💳 Method: {clean(method['name'])}\n"
        f"🔗 TX Hash: <code>{clean(context.user_data['deposit_tx_hash'])}</code>\n"
        "📸 Screenshot: Attached\n\n⏳ Status: <b>PENDING</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Submit Deposit", callback_data="deposit:submit")],
            [InlineKeyboardButton("❌ Cancel", callback_data="cancel")],
        ]),
    )


async def submit_deposit(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = user_row(query.from_user.id)
    try:
        with db(write=True) as conn:
            tx_hash = context.user_data["deposit_tx_hash"]
            duplicate = conn.execute("SELECT 1 FROM deposits WHERE lower(tx_hash)=lower(?)", (tx_hash,)).fetchone()
            if duplicate:
                await query.answer("This transaction was already submitted.", show_alert=True)
                return
            code = make_code("DEP-", 8)
            conn.execute(
                """INSERT INTO deposits(deposit_code,user_id,method_id,amount,tx_hash,
                   screenshot_file_id,created_at) VALUES(?,?,?,?,?,?,?)""",
                (code, user["id"], context.user_data["deposit_method_id"], float(Decimal(context.user_data["deposit_amount"])), tx_hash, context.user_data["deposit_screenshot"], utc_now()),
            )
            deposit_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    except sqlite3.IntegrityError:
        await query.answer("This deposit has already been submitted.", show_alert=True)
        return
    with db() as conn:
        method = conn.execute("SELECT * FROM payment_methods WHERE id=?", (context.user_data["deposit_method_id"],)).fetchone()
    await query.edit_message_text(
        f"<b>💰 DEPOSIT #{clean(code)}</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Amount: <b>${clean(context.user_data['deposit_amount'])}</b>\nMethod: {clean(method['name'])}\n"
        "Status: ⏳ <b>PENDING</b>\n\nYour deposit is waiting for manual review.",
        parse_mode=ParseMode.HTML,
    )
    context.user_data.clear()
    await notify_admin_deposit(context, deposit_id)


async def notify_admin_deposit(context, deposit_id: int) -> None:
    with db() as conn:
        row = conn.execute(
            """SELECT d.*,u.telegram_id,u.username,u.first_name,pm.name method_name
               FROM deposits d JOIN users u ON u.id=d.user_id
               JOIN payment_methods pm ON pm.id=d.method_id WHERE d.id=?""", (deposit_id,)
        ).fetchone()
    if not row:
        return
    text = (
        "<b>💰 NEW DEPOSIT REQUEST</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 Deposit: <code>{clean(row['deposit_code'])}</code>\n"
        f"👤 User: @{clean(row['username']) if row['username'] else clean(row['first_name'])}\n"
        f"🆔 User ID: <code>{row['telegram_id']}</code>\n"
        f"💵 Amount: <b>${money(row['amount']):,.2f}</b>\n"
        f"💳 Method: {clean(row['method_name'])}\n"
        f"🔗 TX Hash: <code>{clean(row['tx_hash'])}</code>"
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ APPROVE", callback_data=f"dep_review:approve:{deposit_id}"), InlineKeyboardButton("❌ REJECT", callback_data=f"dep_review:reject:{deposit_id}")],
        [InlineKeyboardButton("👤 VIEW USER", callback_data=f"adm:user:{row['telegram_id']}")],
    ])
    for admin_id in ADMIN_IDS:
        try:
            if row["screenshot_file_id"]:
                await context.bot.send_photo(admin_id, row["screenshot_file_id"], caption=text, parse_mode=ParseMode.HTML, reply_markup=markup)
            else:
                await safe_send(context, admin_id, text, reply_markup=markup)
        except TelegramError:
            logger.exception("Could not notify admin about deposit")


async def review_deposit(query, context: ContextTypes.DEFAULT_TYPE, action: str, deposit_id: int) -> None:
    result = None
    user_id = None
    amount = None
    with db(write=True) as conn:
        row = conn.execute(
            """SELECT d.*,u.telegram_id FROM deposits d JOIN users u ON u.id=d.user_id WHERE d.id=?""",
            (deposit_id,),
        ).fetchone()
        if not row:
            await query.answer("Deposit not found.", show_alert=True)
            return
        if row["status"] != "PENDING":
            await query.answer(f"Already {row['status'].lower()}.", show_alert=True)
            return
        user_id, amount = row["telegram_id"], money(row["amount"])
        if action == "approve":
            user = conn.execute("SELECT balance FROM users WHERE id=?", (row["user_id"],)).fetchone()
            before = money(user["balance"])
            after = before + amount
            conn.execute("UPDATE users SET balance=? WHERE id=?", (float(after), row["user_id"]))
            conn.execute(
                """INSERT INTO transactions(user_id,transaction_type,amount,balance_before,
                   balance_after,reference,reason,admin_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (row["user_id"], "DEPOSIT", float(amount), float(before), float(after), row["deposit_code"], row["method_id"], query.from_user.id, utc_now()),
            )
            conn.execute(
                "UPDATE deposits SET status='APPROVED',reviewed_at=?,reviewed_by=? WHERE id=? AND status='PENDING'",
                (utc_now(), query.from_user.id, deposit_id),
            )
            result = "approved"
        else:
            conn.execute(
                "UPDATE deposits SET status='REJECTED',reviewed_at=?,reviewed_by=? WHERE id=? AND status='PENDING'",
                (utc_now(), query.from_user.id, deposit_id),
            )
            result = "rejected"
    await query.answer(f"Deposit {result}.")
    await query.edit_message_reply_markup(reply_markup=None)
    if user_id:
        if result == "approved":
            await safe_send(context, user_id, f"<b>✅ DEPOSIT APPROVED</b>\n\n${amount:,.2f} has been added to your balance.", reply_markup=main_keyboard(user_id))
        else:
            await safe_send(context, user_id, "<b>❌ DEPOSIT REJECTED</b>\n\nPlease check your payment details and contact support.", reply_markup=main_keyboard(user_id))


# ---------------------------------------------------------------------------
# Orders, history and admin financial actions
# ---------------------------------------------------------------------------

async def show_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = ensure_user(update.effective_user)
    with db() as conn:
        orders = conn.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 20", (user["id"],)
        ).fetchall()
    buttons = []
    lines = ["<b>📦 MY ORDERS</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    if not orders:
        lines.append("You have no orders yet.")
    for order in orders:
        lines.append(f"{clean(order['order_code'])} • {clean(order['product_name'])} • <b>{money_text(order['price'], order['currency'])}</b> • {order['status']}")
        buttons.append([InlineKeyboardButton(f"{order['order_code']} · {order['status']}", callback_data=f"order:{order['id']}")])
    buttons.append([InlineKeyboardButton("◀️ Back", callback_data="home")])
    target = update.callback_query.message if update.callback_query else update.effective_message
    await target.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def show_order_detail(query, order_id: int) -> None:
    with db() as conn:
        order = conn.execute(
            "SELECT o.*,u.telegram_id FROM orders o JOIN users u ON u.id=o.user_id WHERE o.id=?", (order_id,)
        ).fetchone()
    if not order or (order["telegram_id"] != query.from_user.id and not is_admin(query.from_user.id)):
        await query.answer("Order not found.", show_alert=True)
        return
    text = (
        f"<b>📦 ORDER {clean(order['order_code'])}</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎮 Product: <b>{clean(order['product_name'])}</b>\n"
        f"💵 Paid: <b>{money_text(order['price'], order['currency'])}</b>\n"
        f"⏳ Status: <b>{order['status']}</b>\n"
        f"📅 Created: {clean(order['created_at'][:19].replace('T',' '))}"
    )
    back = "adm:orders" if is_admin(query.from_user.id) else "orders"
    await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data=back)]]))


async def show_admin_orders(query) -> None:
    with db() as conn:
        rows = conn.execute(
            """SELECT o.*,u.telegram_id,u.username FROM orders o JOIN users u ON u.id=o.user_id
               ORDER BY o.id DESC LIMIT 30"""
        ).fetchall()
    buttons = []
    for row in rows:
        buttons.append([InlineKeyboardButton(f"{row['order_code']} · {row['status']} · ${money(row['price']):,.2f}", callback_data=f"admorder:{row['id']}")])
    buttons.append([InlineKeyboardButton("⚙️ Admin Panel", callback_data="adm:home")])
    await query.edit_message_text("<b>📦 ORDER MANAGEMENT</b>\n━━━━━━━━━━━━━━━━━━━━━━\nRecent orders:", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_order_detail(query, order_id: int) -> None:
    with db() as conn:
        order = conn.execute(
            """SELECT o.*,u.telegram_id,u.username,u.first_name FROM orders o
               JOIN users u ON u.id=o.user_id WHERE o.id=?""", (order_id,)
        ).fetchone()
    if not order:
        await query.answer("Order not found.", show_alert=True)
        return
    text = (
        f"<b>🛒 {clean(order['order_code'])}</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 User: @{clean(order['username']) if order['username'] else clean(order['first_name'])}\n"
        f"🆔 <code>{order['telegram_id']}</code>\n"
        f"🎮 {clean(order['product_name'])}\n💵 <b>${money(order['price']):,.2f}</b>\n"
        f"⏳ Status: <b>{order['status']}</b>"
    )
    buttons = []
    if order["status"] == "PENDING":
        buttons.append([InlineKeyboardButton("🔄 PROCESSING", callback_data=f"order_action:processing:{order_id}")])
    if order["status"] in {"PENDING", "PROCESSING"}:
        buttons.append([InlineKeyboardButton("✅ COMPLETE", callback_data=f"order_action:complete:{order_id}"), InlineKeyboardButton("❌ CANCEL + REFUND", callback_data=f"order_action:cancel:{order_id}")])
    if order["status"] == "CANCELLED":
        pass
    buttons.append([InlineKeyboardButton("◀️ Orders", callback_data="adm:orders")])
    await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def order_action(query, context: ContextTypes.DEFAULT_TYPE, action: str, order_id: int) -> None:
    with db(write=True) as conn:
        order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not order:
            await query.answer("Order not found.", show_alert=True)
            return
        if action == "processing":
            if order["status"] != "PENDING":
                await query.answer("This order cannot be moved to processing.", show_alert=True)
                return
            conn.execute("UPDATE orders SET status='PROCESSING',updated_at=? WHERE id=?", (utc_now(), order_id))
            message = f"<b>🔄 ORDER PROCESSING</b>\n\nYour order <code>{clean(order['order_code'])}</code> is now being processed."
        elif action == "complete":
            if order["status"] in {"COMPLETED", "CANCELLED", "REFUNDED"}:
                await query.answer("This order is already closed.", show_alert=True)
                return
            # Password fields are only needed during fulfillment. Keep a
            # non-sensitive audit marker after completion instead of retaining
            # credentials indefinitely.
            safe_customer_data = {}
            for key, value in json.loads(order["customer_data"] or "{}").items():
                safe_customer_data[key] = {"redacted": True} if isinstance(value, dict) and "encrypted" in value else value
            conn.execute(
                "UPDATE orders SET status='COMPLETED',customer_data=?,completed_at=?,updated_at=? WHERE id=?",
                (json.dumps(safe_customer_data), utc_now(), utc_now(), order_id),
            )
            message = f"<b>✅ ORDER COMPLETED</b>\n\nYour order <code>{clean(order['order_code'])}</code> has been completed successfully."
        elif action == "cancel":
            if order["status"] in {"CANCELLED", "REFUNDED", "COMPLETED"}:
                await query.answer("This order is already closed.", show_alert=True)
                return
            user = conn.execute("SELECT balance FROM users WHERE id=?", (order["user_id"],)).fetchone()
            before = money(user["balance"])
            refund = money(order["price"])
            after = before + refund
            conn.execute("UPDATE users SET balance=? WHERE id=?", (float(after), order["user_id"]))
            conn.execute(
                """INSERT INTO transactions(user_id,transaction_type,amount,balance_before,
                   balance_after,reference,reason,admin_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (order["user_id"], "REFUND", float(refund), float(before), float(after), f"{order['order_code']}:REFUND", order["product_name"], query.from_user.id, utc_now()),
            )
            conn.execute("UPDATE orders SET status='CANCELLED',cancelled_at=?,refunded_at=?,updated_at=? WHERE id=?", (utc_now(), utc_now(), utc_now(), order_id))
            message = f"<b>💸 REFUND COMPLETED</b>\n\nYour order was cancelled and <b>${refund:,.2f}</b> was returned to your balance."
        else:
            return
        user_id = conn.execute("SELECT telegram_id FROM users WHERE id=?", (order["user_id"],)).fetchone()["telegram_id"]
    await query.answer("Order updated.")
    await query.edit_message_reply_markup(reply_markup=None)
    await safe_send(context, user_id, message, reply_markup=main_keyboard(user_id))


# ---------------------------------------------------------------------------
# Admin panel: stats, users, catalog, payments, settings and broadcast
# ---------------------------------------------------------------------------

async def admin_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    target = update.callback_query.message if update.callback_query else update.effective_message
    if update.callback_query:
        await update.callback_query.edit_message_text(admin_panel_text(), parse_mode=ParseMode.HTML, reply_markup=admin_dashboard_markup())
    else:
        await target.reply_text(admin_panel_text(), parse_mode=ParseMode.HTML, reply_markup=admin_dashboard_markup())


async def admin_stats(query) -> None:
    with db() as conn:
        users = conn.execute("SELECT COUNT(*) total,SUM(is_banned) banned FROM users").fetchone()
        deposits = conn.execute("SELECT COUNT(*) total,SUM(CASE WHEN status='APPROVED' THEN amount ELSE 0 END) approved,SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END) pending FROM deposits").fetchone()
        orders = conn.execute("SELECT COUNT(*) total,SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END) pending,SUM(CASE WHEN status='PROCESSING' THEN 1 ELSE 0 END) processing,SUM(CASE WHEN status='COMPLETED' THEN 1 ELSE 0 END) completed,SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) cancelled,SUM(CASE WHEN status='REFUNDED' THEN 1 ELSE 0 END) refunded,SUM(CASE WHEN status IN ('PENDING','PROCESSING','COMPLETED') THEN price ELSE 0 END) sales FROM orders").fetchone()
        liability = conn.execute("SELECT COALESCE(SUM(balance),0) value FROM users").fetchone()["value"]
    text = (
        "<b>📊 STORE STATISTICS</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Users: <b>{users['total'] or 0}</b>\n🟢 Active: <b>{(users['total'] or 0)-(users['banned'] or 0)}</b>\n🚫 Banned: <b>{users['banned'] or 0}</b>\n\n"
        f"💰 Approved deposits: <b>${money(deposits['approved'] or 0):,.2f}</b>\n⏳ Pending deposits: <b>{deposits['pending'] or 0}</b>\n\n"
        f"📦 Orders: <b>{orders['total'] or 0}</b>\n⏳ Pending: {orders['pending'] or 0}\n🔄 Processing: {orders['processing'] or 0}\n✅ Completed: {orders['completed'] or 0}\n❌ Cancelled: {orders['cancelled'] or 0}\n"
        f"💵 Sales: <b>${money(orders['sales'] or 0):,.2f}</b>\n💰 Balance liability: <b>${money(liability):,.2f}</b>"
    )
    await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")]]))


async def admin_deposits(query) -> None:
    with db() as conn:
        rows = conn.execute(
            """SELECT d.*,u.telegram_id,u.username,pm.name method_name FROM deposits d
               JOIN users u ON u.id=d.user_id JOIN payment_methods pm ON pm.id=d.method_id
               ORDER BY d.id DESC LIMIT 30"""
        ).fetchall()
    buttons = []
    for row in rows:
        buttons.append([InlineKeyboardButton(f"{row['deposit_code']} · {row['status']} · ${money(row['amount']):,.2f}", callback_data=f"dep_view:{row['id']}")])
    buttons.append([InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")])
    await query.edit_message_text("<b>💰 DEPOSIT MANAGEMENT</b>\n━━━━━━━━━━━━━━━━━━━━━━\nRecent deposits:", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_deposit_detail(query, deposit_id: int) -> None:
    with db() as conn:
        row = conn.execute(
            """SELECT d.*,u.telegram_id,u.username,pm.name method_name,pm.network,pm.address,pm.memo
               FROM deposits d JOIN users u ON u.id=d.user_id JOIN payment_methods pm ON pm.id=d.method_id
               WHERE d.id=?""", (deposit_id,)
        ).fetchone()
    if not row:
        await query.answer("Deposit not found.", show_alert=True)
        return
    text = (
        f"<b>💰 {clean(row['deposit_code'])}</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 User: <code>{row['telegram_id']}</code>\n💵 Amount: <b>${money(row['amount']):,.2f}</b>\n"
        f"💳 Method: {clean(row['method_name'])}\n🔗 TX: <code>{clean(row['tx_hash'])}</code>\n"
        f"⏳ Status: <b>{row['status']}</b>"
    )
    buttons = []
    if row["status"] == "PENDING":
        buttons.append([InlineKeyboardButton("✅ APPROVE", callback_data=f"dep_review:approve:{deposit_id}"), InlineKeyboardButton("❌ REJECT", callback_data=f"dep_review:reject:{deposit_id}")])
    buttons.append([InlineKeyboardButton("◀️ Deposits", callback_data="adm:deposits")])
    await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_users(query) -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id DESC LIMIT 30").fetchall()
    buttons = [[InlineKeyboardButton(f"{'🚫' if row['is_banned'] else '👤'} {row['username'] or row['first_name'] or row['telegram_id']} · ${money(row['balance']):,.2f}", callback_data=f"adm:user:{row['telegram_id']}")] for row in rows]
    buttons.append([InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")])
    await query.edit_message_text("<b>👥 USER MANAGEMENT</b>\n━━━━━━━━━━━━━━━━━━━━━━\nUse /ban, /unban, /addbalance or /removebalance for direct actions.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_stock_tokens(query) -> None:
    with db() as conn:
        rows = conn.execute(
            "SELECT id,name,emoji,token FROM categories ORDER BY sort_order,id"
        ).fetchall()
    buttons = [
        [
            InlineKeyboardButton(
                f"{row['emoji']} {row['name']}  {row['token']}",
                callback_data=f"stock_token:{row['id']}",
            )
        ]
        for row in rows
    ]
    buttons.append([InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")])
    await query.edit_message_text(
        "<b>📦 EDIT STOCK / STOCK OUT</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Choose a category to view its token, then send the token to open its product list.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def start_stock_token(query, context: ContextTypes.DEFAULT_TYPE, category_id: int) -> None:
    with db() as conn:
        row = conn.execute(
            "SELECT name,token FROM categories WHERE id=?", (category_id,)
        ).fetchone()
    if not row:
        await query.answer("Category not found.", show_alert=True)
        return
    context.user_data.clear()
    context.user_data["state"] = "admin_stock_token"
    await query.edit_message_text(
        f"<b>🔐 CATEGORY TOKEN REQUIRED</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Category: <b>{clean(row['name'])}</b>\n"
        f"Token: <code>{clean(row['token'])}</code>\n\n"
        "Send the category token to continue.",
        parse_mode=ParseMode.HTML,
        reply_markup=inline_back_cancel(query.from_user.id, "adm:stock"),
    )


async def send_stock_products(message, category_id: int) -> None:
    with db() as conn:
        category = conn.execute(
            "SELECT * FROM categories WHERE id=?", (category_id,)
        ).fetchone()
        products = conn.execute(
            "SELECT * FROM products WHERE category_id=? ORDER BY sort_order,id",
            (category_id,),
        ).fetchall()
    if not category:
        await message.reply_text("❌ Category not found.")
        return
    buttons = [
        [
            InlineKeyboardButton(
                f"{'🚫 OUT' if product['stock'] == 0 else '✅ STOCK'} · {product['name']}",
                callback_data=f"stock_product:{product['id']}",
            )
        ]
        for product in products
    ]
    buttons.append([InlineKeyboardButton("◀️ Stock Categories", callback_data="adm:stock")])
    await message.reply_text(
        f"<b>{clean(category['emoji'])} {clean(category['name'])}</b>\n"
        f"Token: <code>{clean(category['token'])}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Select the product whose stock status you want to change.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def admin_stock_product_detail(query, product_id: int) -> None:
    with db() as conn:
        product = conn.execute(
            """SELECT p.*,c.name category_name,c.token category_token
               FROM products p JOIN categories c ON c.id=p.category_id
               WHERE p.id=?""",
            (product_id,),
        ).fetchone()
    if not product:
        await query.answer("Product not found.", show_alert=True)
        return
    is_out = product["stock"] == 0
    await query.edit_message_text(
        f"<b>📦 STOCK CONTROL</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Category: <b>{clean(product['category_name'])}</b>\n"
        f"Product: <b>{clean(product['name'])}</b>\n"
        f"Token: <code>{clean(product['category_token'])}</code>\n"
        f"Current status: <b>{'🚫 STOCK OUT' if is_out else '✅ IN STOCK'}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "✅ SET STOCK" if is_out else "✅ STOCK",
                    callback_data=f"stock_set:{product_id}:in",
                ),
                InlineKeyboardButton(
                    "🚫 STOCK OUT",
                    callback_data=f"stock_set:{product_id}:out",
                ),
            ],
            [InlineKeyboardButton("◀️ Stock Categories", callback_data="adm:stock")],
        ]),
    )


async def set_product_stock(query, product_id: int, status: str) -> None:
    new_stock = 0 if status == "out" else -1
    with db(write=True) as conn:
        conn.execute(
            "UPDATE products SET stock=?,updated_at=? WHERE id=?",
            (new_stock, utc_now(), product_id),
        )
    await query.answer("✅ Stock Out saved." if status == "out" else "✅ Stock restored.")
    await admin_stock_product_detail(query, product_id)


async def admin_user_detail(query, telegram_id: int) -> None:
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
        order_count = conn.execute("SELECT COUNT(*) n FROM orders WHERE user_id=?", (row["id"],)).fetchone()["n"] if row else 0
    if not row:
        await query.answer("User not found.", show_alert=True)
        return
    text = (
        f"<b>👤 USER {row['telegram_id']}</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Username: @{clean(row['username']) if row['username'] else 'none'}\n"
        f"Balance: <b>${money(row['balance']):,.2f}</b>\nOrders: {order_count}\n"
        f"Status: {'🚫 BANNED' if row['is_banned'] else '🟢 ACTIVE'}\nJoined: {clean(row['registered_at'][:10])}"
    )
    buttons = [
        [InlineKeyboardButton("✅ Unban" if row["is_banned"] else "🚫 Ban", callback_data=f"user_ban:{telegram_id}:{0 if row['is_banned'] else 1}")],
        [InlineKeyboardButton("◀️ Users", callback_data="adm:users")],
    ]
    await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def change_ban(update: Update, telegram_id: int, banned: bool) -> None:
    with db(write=True) as conn:
        conn.execute("UPDATE users SET is_banned=? WHERE telegram_id=?", (1 if banned else 0, telegram_id))
    await update.effective_message.reply_text(f"✅ User <code>{telegram_id}</code> {'banned' if banned else 'unbanned'}.", parse_mode=ParseMode.HTML)


async def balance_adjust(update: Update, context: ContextTypes.DEFAULT_TYPE, telegram_id: int, amount: Decimal, add: bool, reason: str) -> None:
    with db(write=True) as conn:
        user = conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
        if not user:
            await update.effective_message.reply_text("User not found.")
            return
        before = money(user["balance"])
        delta = amount if add else -amount
        after = before + delta
        if after < 0:
            await update.effective_message.reply_text("❌ Balance cannot become negative.")
            return
        reference = f"ADMIN:{context.user_data.get('request_id', make_code('TX-', 10))}:{telegram_id}:{int(add)}:{secrets.token_hex(4)}"
        conn.execute("UPDATE users SET balance=? WHERE telegram_id=?", (float(after), telegram_id))
        conn.execute(
            """INSERT INTO transactions(user_id,transaction_type,amount,balance_before,
               balance_after,reference,reason,admin_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (user["id"], "ADMIN_CREDIT" if add else "ADMIN_DEBIT", float(delta), float(before), float(after), reference, reason, update.effective_user.id, utc_now()),
        )
    await update.effective_message.reply_text(f"✅ New balance: <b>${after:,.2f}</b>", parse_mode=ParseMode.HTML)
    await safe_send(context, telegram_id, f"💰 Your balance was {'credited' if add else 'adjusted'} by <b>${amount:,.2f}</b>.\nCurrent balance: <b>${after:,.2f}</b>", reply_markup=main_keyboard(telegram_id))


async def admin_categories(query) -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM categories ORDER BY sort_order,id").fetchall()
    buttons = [[InlineKeyboardButton(f"{row['emoji']} {row['name']} · {row['token']} · {'ON' if row['is_active'] else 'OFF'}", callback_data=f"cat_admin:{row['id']}")] for row in rows]
    buttons += [[InlineKeyboardButton("➕ Add Category", callback_data="cat_admin:add")], [InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")]]
    await query.edit_message_text("<b>📂 CATEGORY MANAGEMENT</b>\n━━━━━━━━━━━━━━━━━━━━━━\nEnable, disable or add unlimited categories.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_category_detail(query, category_id: int) -> None:
    with db() as conn:
        row = conn.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()
        count = conn.execute("SELECT COUNT(*) n FROM products WHERE category_id=?", (category_id,)).fetchone()["n"]
    if not row:
        await query.answer("Category not found.", show_alert=True)
        return
    await query.edit_message_text(
        f"<b>{clean(row['emoji'])} {clean(row['name'])}</b>\n"
        f"Category Token: <code>{clean(row['token'])}</code>\n"
        f"Products: {count}\nStatus: {'ON' if row['is_active'] else 'OFF'}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔴 Disable" if row["is_active"] else "🟢 Enable", callback_data=f"cat_toggle:{category_id}")],
            [InlineKeyboardButton("🗑 Delete", callback_data=f"cat_delete:{category_id}")],
            [InlineKeyboardButton("◀️ Categories", callback_data="adm:categories")],
        ]),
    )


async def start_admin_category(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.clear()
    context.user_data["state"] = "admin_category"
    context.user_data["admin_step"] = 0
    await query.edit_message_text("<b>➕ ADD CATEGORY</b>\n\nStep 1/3 — send the category emoji.", parse_mode=ParseMode.HTML, reply_markup=inline_back_cancel(query.from_user.id, "adm:categories"))


async def finish_admin_category(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    step = context.user_data.get("admin_step", 0)
    if step == 0:
        context.user_data["category_emoji"] = text[:4]
        context.user_data["admin_step"] = 1
        await update.effective_message.reply_text("Step 2/3 — send the category name.")
    elif step == 1:
        context.user_data["category_name"] = text[:100]
        context.user_data["admin_step"] = 2
        await update.effective_message.reply_text("Step 3/3 — send a short description, or type <code>-</code>.", parse_mode=ParseMode.HTML)
    else:
        description = "" if text.strip() == "-" else text[:500]
        with db(write=True) as conn:
            sort = conn.execute("SELECT COALESCE(MAX(sort_order),0)+1 n FROM categories").fetchone()["n"]
            token = next_category_token(conn)
            conn.execute("INSERT INTO categories(name,emoji,description,token,sort_order,created_at) VALUES(?,?,?,?,?,?)", (context.user_data["category_name"], context.user_data["category_emoji"], description, token, sort, utc_now()))
        context.user_data.clear()
        await update.effective_message.reply_text("✅ Category created.")
        await admin_dashboard(update, context)


async def admin_products(query) -> None:
    with db() as conn:
        rows = conn.execute(
            "SELECT p.*,c.name category_name FROM products p JOIN categories c ON c.id=p.category_id ORDER BY p.id DESC LIMIT 40"
        ).fetchall()
    buttons = [[InlineKeyboardButton(f"{row['id']} · {row['name'][:25]} · ${money(row['price']):,.2f}", callback_data=f"prod_admin:{row['id']}")] for row in rows]
    buttons += [[InlineKeyboardButton("➕ Add Product", callback_data="prod_admin:add")], [InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")]]
    await query.edit_message_text("<b>🛒 PRODUCT MANAGEMENT</b>\n━━━━━━━━━━━━━━━━━━━━━━\nPrices, stock, fields and availability are dynamic.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_product_detail(query, product_id: int) -> None:
    with db() as conn:
        row = conn.execute("SELECT p.*,c.name category_name FROM products p JOIN categories c ON c.id=p.category_id WHERE p.id=?", (product_id,)).fetchone()
    if not row:
        await query.answer("Product not found.", show_alert=True)
        return
    await query.edit_message_text(
        f"<b>🛒 {clean(row['name'])}</b>\n━━━━━━━━━━━━━━━━━━━━━━\nCategory: {clean(row['category_name'])}\nPrice: <b>${money(row['price']):,.2f}</b>\nStock: {'Unlimited' if row['stock'] < 0 else row['stock']}\nStatus: {'ON' if row['is_active'] else 'OFF'}\nFields: {', '.join(clean(x.get('label')) for x in product_fields(row)) or 'None'}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("💰 Edit Price", callback_data=f"prod_price:{product_id}"), InlineKeyboardButton("📝 Details", callback_data=f"prod_details:{product_id}")],
            [InlineKeyboardButton("🔄 Toggle", callback_data=f"prod_toggle:{product_id}")],
            [InlineKeyboardButton("◀️ Products", callback_data="adm:products")],
        ]),
    )


async def start_admin_product(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    with db() as conn:
        categories = conn.execute("SELECT id,name FROM categories WHERE is_active=1 ORDER BY id").fetchall()
    context.user_data.clear()
    context.user_data["state"] = "admin_product"
    context.user_data["admin_step"] = 0
    context.user_data["category_choices"] = {str(row["id"]): row["name"] for row in categories}
    await query.edit_message_text("<b>➕ ADD PRODUCT</b>\n\nStep 1/6 — send category ID:\n" + "\n".join(f"<code>{k}</code> — {clean(v)}" for k, v in context.user_data["category_choices"].items()), parse_mode=ParseMode.HTML, reply_markup=inline_back_cancel(query.from_user.id, "adm:products"))


async def finish_admin_product(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    step = context.user_data.get("admin_step", 0)
    if step == 0:
        if text not in context.user_data.get("category_choices", {}):
            await update.effective_message.reply_text("❌ Send one of the listed category IDs.")
            return
        context.user_data["product_category"] = int(text)
        context.user_data["admin_step"] = 1
        await update.effective_message.reply_text("Step 2/6 — product name.")
    elif step == 1:
        context.user_data["product_name"] = text[:150]
        context.user_data["admin_step"] = 2
        await update.effective_message.reply_text("Step 3/6 — price in USD.")
    elif step == 2:
        if deposit_amount(text) is None:
            await update.effective_message.reply_text("❌ Send a valid price.")
            return
        context.user_data["product_price"] = str(deposit_amount(text))
        context.user_data["admin_step"] = 3
        await update.effective_message.reply_text("Step 4/6 — delivery time, e.g. <code>1–10 Minutes</code>.", parse_mode=ParseMode.HTML)
    elif step == 3:
        context.user_data["product_delivery"] = text[:100]
        context.user_data["admin_step"] = 4
        await update.effective_message.reply_text("Step 5/6 — required fields as comma-separated labels, or <code>-</code>.\nExample: Player ID, Region", parse_mode=ParseMode.HTML)
    elif step == 4:
        raw_fields = [] if text.strip() == "-" else [x.strip() for x in text.split(",") if x.strip()]
        fields = [{"key": re.sub(r"[^a-z0-9]+", "_", x.lower()).strip("_"), "label": x, "type": "password" if "password" in x.lower() else ("email" if "email" in x.lower() else "text")} for x in raw_fields]
        context.user_data["product_fields"] = fields
        context.user_data["admin_step"] = 5
        await update.effective_message.reply_text("Step 6/6 — description, or <code>-</code>.", parse_mode=ParseMode.HTML)
    else:
        with db(write=True) as conn:
            add_product(conn, context.user_data["product_category"], context.user_data["product_name"], context.user_data["product_price"], context.user_data["product_fields"], context.user_data["product_delivery"], "" if text.strip() == "-" else text[:500])
        context.user_data.clear()
        await update.effective_message.reply_text("✅ Product created.")
        await admin_dashboard(update, context)


async def admin_payments(query) -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM payment_methods ORDER BY sort_order,id").fetchall()
    buttons = [[InlineKeyboardButton(f"{row['name']} · {'ON' if row['is_active'] else 'OFF'}", callback_data=f"pay_admin:{row['id']}")] for row in rows]
    buttons += [[InlineKeyboardButton("➕ Add Payment Method", callback_data="pay_admin:add")], [InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")]]
    await query.edit_message_text("<b>💳 PAYMENT METHODS</b>\n━━━━━━━━━━━━━━━━━━━━━━\nWallet addresses and memos are editable here.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_payment_detail(query, method_id: int) -> None:
    with db() as conn:
        row = conn.execute("SELECT * FROM payment_methods WHERE id=?", (method_id,)).fetchone()
    if not row:
        await query.answer("Payment method not found.", show_alert=True)
        return
    await query.edit_message_text(
        f"<b>{clean(row['name'])}</b>\n━━━━━━━━━━━━━━━━━━━━━━\nNetwork: {clean(row['network'])}\nAddress: <code>{clean(row['address'])}</code>\nMemo: <code>{clean(row['memo']) if row['memo'] else 'none'}</code>\nStatus: {'ON' if row['is_active'] else 'OFF'}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ Edit", callback_data=f"pay_edit:{method_id}"), InlineKeyboardButton("🔄 Toggle", callback_data=f"pay_toggle:{method_id}")],
            [InlineKeyboardButton("◀️ Payments", callback_data="adm:payments")],
        ]),
    )


async def start_admin_payment(query, context: ContextTypes.DEFAULT_TYPE, method_id: int | None = None) -> None:
    context.user_data.clear()
    context.user_data["state"] = "admin_payment"
    context.user_data["admin_step"] = 0
    context.user_data["payment_id"] = method_id
    title = "EDIT" if method_id else "ADD"
    await query.edit_message_text(f"<b>💳 {title} PAYMENT METHOD</b>\n\nStep 1/5 — display name.", parse_mode=ParseMode.HTML, reply_markup=inline_back_cancel(query.from_user.id, "adm:payments"))


async def finish_admin_payment(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    step = context.user_data.get("admin_step", 0)
    fields = ["payment_name", "payment_network", "payment_address", "payment_memo", "payment_instructions"]
    prompts = ["Step 2/5 — network.", "Step 3/5 — wallet address.", "Step 4/5 — memo, or -.", "Step 5/5 — instructions, or -."]
    if step < 4:
        context.user_data[fields[step]] = "" if text == "-" else text[:500]
        context.user_data["admin_step"] = step + 1
        await update.effective_message.reply_text(prompts[step])
        return
    context.user_data[fields[step]] = "" if text == "-" else text[:500]
    values = [context.user_data.get(x, "") for x in fields]
    with db(write=True) as conn:
        method_id = context.user_data.get("payment_id")
        if method_id:
            conn.execute("UPDATE payment_methods SET name=?,network=?,address=?,memo=?,instructions=? WHERE id=?", (*values, method_id))
        else:
            sort = conn.execute("SELECT COALESCE(MAX(sort_order),0)+1 n FROM payment_methods").fetchone()["n"]
            conn.execute("INSERT INTO payment_methods(name,network,address,memo,instructions,sort_order) VALUES(?,?,?,?,?,?)", (*values, sort))
    context.user_data.clear()
    await update.effective_message.reply_text("✅ Payment method saved.")
    await admin_dashboard(update, context)


async def admin_settings(query) -> None:
    settings = ["store_name", "store_description", "support_username", "currency", "welcome_message", "maintenance_message", "footer"]
    buttons = [[InlineKeyboardButton(f"✏️ {key.replace('_',' ').title()}", callback_data=f"setting:{key}")] for key in settings]
    buttons.append([InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")])
    await query.edit_message_text("<b>⚙️ STORE SETTINGS</b>\n━━━━━━━━━━━━━━━━━━━━━━\nEdit important copy and configuration without touching Python.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def start_setting(query, context: ContextTypes.DEFAULT_TYPE, key: str) -> None:
    context.user_data.clear()
    context.user_data.update({"state": "admin_setting", "setting_key": key})
    current = get_setting(key)
    await query.edit_message_text(f"<b>✏️ EDIT {clean(key.replace('_',' ').upper())}</b>\n\nCurrent value:\n<code>{clean(current) or '(empty)'}</code>\n\nSend the new value.", parse_mode=ParseMode.HTML, reply_markup=inline_back_cancel(query.from_user.id, "adm:settings"))


async def admin_languages(query) -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM languages ORDER BY rowid").fetchall()
    buttons = [[InlineKeyboardButton(f"{row['name']} · {'ON' if row['is_enabled'] else 'OFF'}", callback_data=f"lang_toggle:{row['code']}")] for row in rows]
    buttons += [
        [InlineKeyboardButton("✏️ Edit Translation", callback_data="translation:edit")],
        [InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")],
    ]
    await query.edit_message_text("<b>🌐 LANGUAGE MANAGEMENT</b>\n━━━━━━━━━━━━━━━━━━━━━━\nUsers can choose any enabled language. Missing translations fall back to English.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


async def broadcast_start(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.clear()
    context.user_data["state"] = "admin_broadcast"
    await query.edit_message_text("<b>📢 BROADCAST</b>\n\nSend the message to broadcast. Text and photos with captions are supported.", parse_mode=ParseMode.HTML, reply_markup=inline_back_cancel(query.from_user.id, "adm:home"))


async def broadcast_send(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    payload = context.user_data.get("broadcast_payload")
    if not payload:
        await query.answer("Broadcast expired.", show_alert=True)
        return
    with db() as conn:
        users = conn.execute("SELECT telegram_id FROM users WHERE is_banned=0").fetchall()
    sent = failed = blocked = 0
    for row in users:
        try:
            if payload["type"] == "photo":
                await context.bot.send_photo(row["telegram_id"], payload["file_id"], caption=payload.get("caption", ""), parse_mode=ParseMode.HTML)
            else:
                await context.bot.send_message(row["telegram_id"], payload["text"], parse_mode=ParseMode.HTML)
            sent += 1
            await asyncio.sleep(0.05)
        except Forbidden:
            blocked += 1
        except RetryAfter as error:
            await asyncio.sleep(error.retry_after + 0.2)
            try:
                await context.bot.send_message(row["telegram_id"], payload.get("text", payload.get("caption", "")), parse_mode=ParseMode.HTML)
                sent += 1
            except TelegramError:
                failed += 1
        except TelegramError:
            failed += 1
    with db(write=True) as conn:
        conn.execute("INSERT INTO broadcasts(admin_id,content_type,content,file_id,total,sent,failed,blocked,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (query.from_user.id, payload["type"], payload.get("text", payload.get("caption", "")), payload.get("file_id", ""), len(users), sent, failed, blocked, utc_now()))
    context.user_data.clear()
    await query.edit_message_text(f"<b>📢 BROADCAST COMPLETE</b>\n━━━━━━━━━━━━━━━━━━━━━━\n✅ Sent: {sent}\n❌ Failed: {failed}\n🚫 Blocked: {blocked}", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Admin Panel", callback_data="adm:home")]]))


# ---------------------------------------------------------------------------
# Commands and callback router
# ---------------------------------------------------------------------------

@admin_only
async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await admin_dashboard(update, context)


@admin_only
async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with db() as conn:
        rows = conn.execute(
            "SELECT telegram_id,username,first_name,balance,is_banned FROM users ORDER BY id DESC LIMIT 30"
        ).fetchall()
    lines = ["<b>👥 USER MANAGEMENT</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("No users registered yet.")
    for row in rows:
        label = row["username"] or row["first_name"] or str(row["telegram_id"])
        lines.append(
            f"{'🚫' if row['is_banned'] else '👤'} "
            f"<code>{row['telegram_id']}</code> · {clean(label)} · ${money(row['balance']):,.2f}"
        )
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=admin_dashboard_markup()
    )


@admin_only
async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /ban TELEGRAM_USER_ID")
        return
    await change_ban(update, int(context.args[0]), True)


@admin_only
async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /unban TELEGRAM_USER_ID")
        return
    await change_ban(update, int(context.args[0]), False)


@admin_only
async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE, add: bool = True) -> None:
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.effective_message.reply_text(f"Usage: /{'addbalance' if add else 'removebalance'} USER_ID AMOUNT [reason]")
        return
    amount = deposit_amount(context.args[1])
    if amount is None:
        await update.effective_message.reply_text("❌ Invalid amount.")
        return
    await balance_adjust(update, context, int(context.args[0]), amount, add, " ".join(context.args[2:]) or "Manual admin adjustment")


@admin_only
async def add_balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await balance_command(update, context, True)


@admin_only
async def remove_balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await balance_command(update, context, False)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = "<b>🎮 JS. STORE HELP</b>\n\nUse the menu to shop, add balance, review orders, change language or contact support."
    if is_admin(update.effective_user.id):
        text += "\n\n<b>Admin:</b> /admin /users /orders /deposits /products /categories /broadcast /stats /ban /unban /addbalance /removebalance"
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=main_keyboard(update.effective_user.id))


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    ensure_user(query.from_user)
    data = query.data or ""
    if data == "cancel":
        await cancel(update, context)
        return
    if data == "home":
        context.user_data.clear()
        await query.edit_message_text(welcome_text(query.from_user.id), parse_mode=ParseMode.HTML)
        return
    if data == "shop":
        await show_shop(update, context)
        return
    if data == "deposit":
        await show_deposit_methods(update, context)
        return
    if data == "orders":
        await show_orders(update, context)
        return
    if data == "lang":
        await show_languages(update, context)
        return
    if data.startswith("lang:"):
        code = data.split(":", 1)[1]
        with db(write=True) as conn:
            if conn.execute("SELECT 1 FROM languages WHERE code=? AND is_enabled=1", (code,)).fetchone():
                conn.execute("UPDATE users SET language=? WHERE telegram_id=?", (code, query.from_user.id))
        context.user_data.clear()
        await query.edit_message_text("✅ Language updated. Your menu is refreshed below.", parse_mode=ParseMode.HTML)
        await safe_send(context, query.from_user.id, welcome_text(query.from_user.id), reply_markup=main_keyboard(query.from_user.id))
        return
    if data.startswith("cat:"):
        await show_category(query, int(data.split(":")[1]))
        return
    if data.startswith("product:"):
        await show_product(query, context, int(data.split(":")[1]))
        return
    if data.startswith("out:"):
        await query.answer("❌ This product is currently out of stock.", show_alert=True)
        return
    if data.startswith("dep_method:"):
        await begin_deposit(query, context, int(data.split(":")[1]))
        return
    if data == "deposit:submit":
        await submit_deposit(query, context)
        return
    if data == "purchase:confirm":
        product_id = context.user_data.get("product_id")
        if not product_id:
            await query.answer("Checkout expired.", show_alert=True)
            return
        order_code, error = await asyncio.to_thread(create_order, query.from_user.id, product_id, context.user_data.get("purchase_data", {}))
        if error:
            await query.edit_message_text(f"❌ {clean(error)}", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💰 Add Balance", callback_data="deposit")]]))
            return
        with db() as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_code=?", (order_code,)).fetchone()
        await query.edit_message_text(f"<b>✅ ORDER CONFIRMED</b>\n━━━━━━━━━━━━━━━━━━━━━━\nYour order has been submitted.\n\n🆔 Order: <code>{clean(order_code)}</code>\n📦 Product: {clean(order['product_name'])}\n💵 Paid: <b>${money(order['price']):,.2f}</b>\n\n<i>Support will process it shortly.</i>", parse_mode=ParseMode.HTML)
        await notify_admin_order(context, order)
        context.user_data.clear()
        return
    if data.startswith("order:"):
        await show_order_detail(query, int(data.split(":")[1]))
        return

    if not is_admin(query.from_user.id):
        await query.answer("Admin access required.", show_alert=True)
        return
    if data in {"adm:home", "adm:settings", "adm:languages", "adm:payments", "adm:categories", "adm:products", "adm:users", "adm:deposits", "adm:orders", "adm:stats", "adm:broadcast", "adm:maintenance", "adm:stock", "adm:coupons"}:
        if data == "adm:home":
            await admin_dashboard(update, context)
        elif data == "adm:stats":
            await admin_stats(query)
        elif data == "adm:users":
            await admin_users(query)
        elif data == "adm:deposits":
            await admin_deposits(query)
        elif data == "adm:orders":
            await show_admin_orders(query)
        elif data == "adm:categories":
            await admin_categories(query)
        elif data == "adm:products":
            await admin_products(query)
        elif data == "adm:stock":
            await admin_stock_tokens(query)
        elif data == "adm:payments":
            await admin_payments(query)
        elif data == "adm:settings":
            await admin_settings(query)
        elif data == "adm:languages":
            await admin_languages(query)
        elif data == "adm:broadcast":
            await broadcast_start(query, context)
        elif data == "adm:maintenance":
            value = "0" if get_setting("maintenance_mode") == "1" else "1"
            set_setting("maintenance_mode", value)
            await query.edit_message_text(f"🔧 Maintenance mode is now <b>{'ON' if value == '1' else 'OFF'}</b>.", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")]]))
        else:
            await query.edit_message_text("🎟 Coupons are reserved for the next catalog release.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Admin Panel", callback_data="adm:home")]]))
        return
    if data.startswith("dep_review:"):
        _, action, deposit_id = data.split(":")
        await review_deposit(query, context, action, int(deposit_id))
        return
    if data.startswith("dep_view:"):
        await admin_deposit_detail(query, int(data.split(":")[1]))
        return
    if data.startswith("adm:user:"):
        await admin_user_detail(query, int(data.split(":")[2]))
        return
    if data.startswith("user_ban:"):
        _, telegram_id, value = data.split(":")
        with db(write=True) as conn:
            conn.execute("UPDATE users SET is_banned=? WHERE telegram_id=?", (int(value), int(telegram_id)))
        await admin_user_detail(query, int(telegram_id))
        return
    if data.startswith("admorder:"):
        await admin_order_detail(query, int(data.split(":")[1]))
        return
    if data.startswith("order_action:"):
        _, action, order_id = data.split(":")
        await order_action(query, context, action, int(order_id))
        return
    if data == "cat_admin:add":
        await start_admin_category(query, context)
        return
    if data.startswith("cat_admin:"):
        await admin_category_detail(query, int(data.split(":")[1]))
        return
    if data.startswith("cat_toggle:"):
        with db(write=True) as conn:
            conn.execute("UPDATE categories SET is_active=CASE is_active WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (int(data.split(":")[1]),))
        await admin_categories(query)
        return
    if data.startswith("cat_delete:"):
        with db(write=True) as conn:
            count = conn.execute("SELECT COUNT(*) n FROM products WHERE category_id=?", (int(data.split(":")[1]),)).fetchone()["n"]
            if count:
                await query.answer("Move or delete products before deleting this category.", show_alert=True)
                return
            conn.execute("DELETE FROM categories WHERE id=?", (int(data.split(":")[1]),))
        await admin_categories(query)
        return
    if data.startswith("stock_token:"):
        await start_stock_token(query, context, int(data.split(":")[1]))
        return
    if data.startswith("stock_product:"):
        await admin_stock_product_detail(query, int(data.split(":")[1]))
        return
    if data.startswith("stock_set:"):
        _, product_id, status = data.split(":")
        await set_product_stock(query, int(product_id), status)
        return
    if data == "prod_admin:add":
        await start_admin_product(query, context)
        return
    if data.startswith("prod_admin:"):
        await admin_product_detail(query, int(data.split(":")[1]))
        return
    if data.startswith("prod_price:"):
        context.user_data.clear()
        context.user_data.update({"state": "admin_setting", "setting_key": f"product_price:{data.split(':')[1]}"})
        await query.edit_message_text("Send the new product price.", reply_markup=inline_back_cancel(query.from_user.id, "adm:products"))
        return
    if data.startswith("prod_details:"):
        context.user_data.clear()
        context.user_data.update({
            "state": "admin_product_edit",
            "admin_step": 0,
            "product_edit_id": int(data.split(":")[1]),
        })
        await query.edit_message_text(
            "<b>📝 EDIT PRODUCT DETAILS</b>\n\nSend one field name: <code>description</code>, <code>delivery</code> or <code>stock</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=inline_back_cancel(query.from_user.id, "adm:products"),
        )
        return
    if data.startswith("prod_toggle:"):
        with db(write=True) as conn:
            conn.execute("UPDATE products SET is_active=CASE is_active WHEN 1 THEN 0 ELSE 1 END,updated_at=? WHERE id=?", (utc_now(), int(data.split(":")[1])))
        await admin_products(query)
        return
    if data.startswith("pay_admin:add"):
        await start_admin_payment(query, context)
        return
    if data.startswith("pay_admin:"):
        await admin_payment_detail(query, int(data.split(":")[1]))
        return
    if data.startswith("pay_edit:"):
        await start_admin_payment(query, context, int(data.split(":")[1]))
        return
    if data.startswith("pay_toggle:"):
        with db(write=True) as conn:
            conn.execute("UPDATE payment_methods SET is_active=CASE is_active WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (int(data.split(":")[1]),))
        await admin_payments(query)
        return
    if data.startswith("setting:"):
        await start_setting(query, context, data.split(":", 1)[1])
        return
    if data == "translation:edit":
        context.user_data.clear()
        context.user_data.update({"state": "admin_translation", "admin_step": 0})
        await query.edit_message_text(
            "<b>✏️ EDIT TRANSLATION</b>\n\nStep 1/3 — send a language code, for example <code>bn</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=inline_back_cancel(query.from_user.id, "adm:languages"),
        )
        return
    if data.startswith("lang_toggle:"):
        with db(write=True) as conn:
            conn.execute("UPDATE languages SET is_enabled=CASE is_enabled WHEN 1 THEN 0 ELSE 1 END WHERE code=?", (data.split(":", 1)[1],))
        await admin_languages(query)
        return
    if data == "broadcast:send":
        await broadcast_send(query, context)
        return


async def notify_admin_order(context: ContextTypes.DEFAULT_TYPE, order: sqlite3.Row) -> None:
    with db() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (order["user_id"],)).fetchone()
    text = (
        "<b>🛒 NEW ORDER RECEIVED</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 Order: <code>{clean(order['order_code'])}</code>\n"
        f"👤 User: @{clean(user['username']) if user['username'] else clean(user['first_name'])}\n"
        f"🆔 User ID: <code>{user['telegram_id']}</code>\n"
        f"🎮 Product: {clean(order['product_name'])}\n💵 Price: <b>${money(order['price']):,.2f}</b>\n⏳ Status: <b>PENDING</b>"
    )
    data = json.loads(order["customer_data"] or "{}")
    for key, value in data.items():
        label = key.replace("_", " ").title()
        if isinstance(value, dict) and "encrypted" in value:
            text += f"\n{clean(label)}: <code>{clean(decrypt_secret(value['encrypted']))}</code>"
        else:
            text += f"\n{clean(label)}: <code>{clean(value)}</code>"
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 PROCESSING", callback_data=f"order_action:processing:{order['id']}")],
        [InlineKeyboardButton("✅ COMPLETE", callback_data=f"order_action:complete:{order['id']}"), InlineKeyboardButton("❌ CANCEL", callback_data=f"order_action:cancel:{order['id']}")],
    ])
    for admin_id in ADMIN_IDS:
        await safe_send(context, admin_id, text, reply_markup=markup)


# ---------------------------------------------------------------------------
# Text/photo routing and application lifecycle
# ---------------------------------------------------------------------------

async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = ensure_user(update.effective_user)
    if user["is_banned"] and not is_admin(user["telegram_id"]):
        await update.effective_message.reply_text("⛔ Your account is restricted.")
        return
    text = (update.effective_message.text or "").strip()
    if context.user_data.get("state") and await handle_deposit_text(update, context, text):
        return
    labels = {
        tr(user["telegram_id"], "shop"): show_shop,
        tr(user["telegram_id"], "profile"): show_profile,
        tr(user["telegram_id"], "balance"): show_deposit_methods,
        tr(user["telegram_id"], "orders"): show_orders,
        tr(user["telegram_id"], "language"): show_languages,
        tr(user["telegram_id"], "support"): show_support,
    }
    handler = labels.get(text)
    if handler:
        await handler(update, context)
    else:
        await update.effective_message.reply_text("Please use the menu below.", reply_markup=main_keyboard(user["telegram_id"]))


async def photo_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.user_data.get("state") == "deposit_screenshot":
        await finish_deposit_photo(update, context)
    elif context.user_data.get("state") == "admin_broadcast":
        photo = update.message.photo[-1]
        context.user_data["broadcast_payload"] = {"type": "photo", "file_id": photo.file_id, "caption": update.message.caption or ""}
        context.user_data["state"] = "admin_broadcast_confirm"
        await update.message.reply_text(
            "<b>📢 BROADCAST PREVIEW</b>\nPhoto attached.\n\nSend to all registered users?",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ SEND", callback_data="broadcast:send"), InlineKeyboardButton("❌ CANCEL", callback_data="cancel")]]),
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if isinstance(error, (BadRequest, Forbidden)):
        logger.info("Telegram request issue: %s", type(error).__name__)
    else:
        logger.exception("Unhandled bot error", exc_info=error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("Something went wrong. Please try again or contact support.")
        except TelegramError:
            pass


def build_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Copy .env.example to .env and set it.")
    init_db()
    application = Application.builder().token(BOT_TOKEN).concurrent_updates(False).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("users", users_command))
    application.add_handler(CommandHandler("orders", admin_command))
    application.add_handler(CommandHandler("deposits", admin_command))
    application.add_handler(CommandHandler("products", admin_command))
    application.add_handler(CommandHandler("categories", admin_command))
    application.add_handler(CommandHandler("broadcast", admin_command))
    application.add_handler(CommandHandler("stats", admin_command))
    application.add_handler(CommandHandler("ban", ban_command))
    application.add_handler(CommandHandler("unban", unban_command))
    application.add_handler(CommandHandler("addbalance", add_balance_command))
    application.add_handler(CommandHandler("removebalance", remove_balance_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CallbackQueryHandler(callback_router))
    application.add_handler(MessageHandler(filters.PHOTO, photo_router))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    application = build_application()
    logger.info("JS. STORE BOT is starting with SQLite at %s", DB_PATH)
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()