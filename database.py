import sqlite3
import os
import time
import base64
import threading
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash

DB_PATH = os.getenv("DB_PATH", "trading_bot.db")
SECRET_SALT = os.getenv("SECRET_KEY", "default_secret_salt_key")

_DB_WRITE_LOCK = threading.Lock()


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
    except sqlite3.OperationalError:
        pass
    return conn


def _run_write(operation_fn, max_retries: int = 8, base_delay: float = 0.15):
    with _DB_WRITE_LOCK:
        last_err = None
        for attempt in range(max_retries):
            try:
                return operation_fn()
            except sqlite3.OperationalError as e:
                last_err = e
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    time.sleep(base_delay * (attempt + 1))
                    continue
                raise
        raise last_err


def _xor_cipher(text: str, key: str) -> bytes:
    key_bytes = key.encode("utf-8")
    text_bytes = text.encode("utf-8")
    return bytes([b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(text_bytes)])


def encrypt_secret(plain_text: str) -> str:
    if not plain_text:
        return ""
    encrypted = _xor_cipher(plain_text, SECRET_SALT)
    return base64.urlsafe_b64encode(encrypted).decode("utf-8")


def decrypt_secret(cipher_text: str) -> str:
    if not cipher_text:
        return ""
    try:
        raw = base64.urlsafe_b64decode(cipher_text.encode("utf-8"))
        key_bytes = SECRET_SALT.encode("utf-8")
        decrypted = bytes([b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(raw)])
        return decrypted.decode("utf-8")
    except Exception:
        return ""


def mask_secret(plain_text: str) -> str:
    if not plain_text:
        return "PRACTICE"
    if len(plain_text) <= 6:
        return plain_text[:2] + "****"
    return f"{plain_text[:4]}****{plain_text[-3:]}"


def init_db():
    def _op():
        conn = get_db()
        try:
            cur = conn.cursor()

            cur.execute("""
                CREATE TABLE IF NOT EXISTS admin_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    username TEXT UNIQUE,
                    password_hash TEXT,
                    platform TEXT NOT NULL DEFAULT 'Binance',
                    deposited REAL NOT NULL DEFAULT 0.0,
                    total_profit REAL NOT NULL DEFAULT 0.0,
                    total_loss REAL NOT NULL DEFAULT 0.0,
                    bot_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    tx_type TEXT NOT NULL,
                    amount REAL NOT NULL,
                    note TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS api_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    api_key_enc TEXT NOT NULL,
                    api_secret_enc TEXT NOT NULL,
                    passphrase_enc TEXT DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'paper',
                    pair TEXT NOT NULL DEFAULT 'BTC/USDT',
                    trade_amount REAL NOT NULL DEFAULT 10.0,
                    tp_percent REAL NOT NULL DEFAULT 1.5,
                    sl_percent REAL NOT NULL DEFAULT 0.8,
                    trailing_stop INTEGER NOT NULL DEFAULT 1,
                    auto_trade_enabled INTEGER NOT NULL DEFAULT 0,
                    poll_interval INTEGER NOT NULL DEFAULT 12,
                    last_balance REAL DEFAULT 0.0,
                    last_status TEXT DEFAULT 'Ready',
                    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS open_positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    pair TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    amount REAL NOT NULL,
                    tp_price REAL NOT NULL,
                    sl_price REAL NOT NULL,
                    breakeven_activated INTEGER NOT NULL DEFAULT 0,
                    opened_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES api_accounts (id) ON DELETE CASCADE
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS trade_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    pair TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    exit_price REAL NOT NULL,
                    pnl REAL NOT NULL,
                    close_reason TEXT NOT NULL,
                    closed_at TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS api_key_pool (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER DEFAULT 0,
                    provider TEXT NOT NULL DEFAULT 'gemini',
                    label TEXT NOT NULL DEFAULT 'API Key',
                    api_key_enc TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    sender TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)

            admin_user = os.getenv("ADMIN_USERNAME", "sarasara")
            admin_pass = os.getenv("ADMIN_PASSWORD", "sarasara321")
            cur.execute("SELECT id FROM admin_users WHERE username = ?", (admin_user,))
            if not cur.fetchone():
                cur.execute(
                    "INSERT INTO admin_users (username, password_hash) VALUES (?, ?)",
                    (admin_user, generate_password_hash(admin_pass)),
                )

            env_gem = os.getenv("GEMINI_API_KEY", "").strip()
            if env_gem:
                cur.execute("SELECT id FROM api_key_pool")
                if not cur.fetchone():
                    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cur.execute(
                        "INSERT INTO api_key_pool (user_id, provider, label, api_key_enc, active, created_at) VALUES (0, 'gemini', 'ENV Key', ?, 1, ?)",
                        (encrypt_secret(env_gem), now),
                    )

            cur.execute("SELECT id FROM users WHERE id = 1")
            if not cur.fetchone():
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cur.execute(
                    """INSERT INTO users (id, name, username, password_hash, platform, deposited, total_profit, total_loss, bot_active, created_at)
                       VALUES (1, 'Guest Trader', 'guest', ?, 'Binance', 50.0, 0.0, 0.0, 1, ?)""",
                    (generate_password_hash("guest123"), now),
                )
                cur.execute(
                    """INSERT INTO transactions (user_id, user_name, tx_type, amount, note, created_at)
                       VALUES (1, 'Guest Trader', 'DEPOSIT', 50.0, 'Starter Deposit', ?)""",
                    (now,),
                )
                cur.execute(
                    """INSERT INTO api_accounts
                       (user_id, label, platform, api_key_enc, api_secret_enc, passphrase_enc, mode, pair, trade_amount, tp_percent, sl_percent, trailing_stop, auto_trade_enabled, poll_interval, last_balance, last_status)
                       VALUES (1, 'Binance Practice', 'Binance', ?, ?, '', 'paper', 'BTC/USDT', 10.0, 1.5, 0.8, 1, 0, 12, 50.0, 'Practice Ready')""",
                    (encrypt_secret("PRAC_001"), encrypt_secret("SEC_001")),
                )
                cur.execute(
                    """INSERT INTO chat_messages (user_id, sender, message, created_at)
                       VALUES (1, 'bot', 'ආයුබෝවන්! Command යවන්න: "buy 2" (පොඩි BUY), "sell 2", "stop" (Trade නවත්තන්න), "start" (ON කරන්න), "deposit 5".', ?)""",
                    (now,),
                )

            conn.commit()
        finally:
            conn.close()

    _run_write(_op)


def record_transaction(user_id: int, user_name: str, tx_type: str, amount: float, note: str = ""):
    def _op():
        conn = get_db()
        try:
            cur = conn.cursor()
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cur.execute(
                """INSERT INTO transactions (user_id, user_name, tx_type, amount, note, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, user_name, tx_type.upper(), round(float(amount), 2), note, now),
            )
            conn.commit()
        finally:
            conn.close()

    _run_write(_op)


def add_chat_message(user_id: int, sender: str, message: str):
    def _op():
        conn = get_db()
        try:
            cur = conn.cursor()
            now = datetime.now().strftime("%H:%M:%S")
            cur.execute(
                "INSERT INTO chat_messages (user_id, sender, message, created_at) VALUES (?, ?, ?, ?)",
                (user_id, sender, message, now),
            )
            cur.execute(
                "DELETE FROM chat_messages WHERE user_id = ? AND id NOT IN (SELECT id FROM chat_messages WHERE user_id = ? ORDER BY id DESC LIMIT 40)",
                (user_id, user_id),
            )
            conn.commit()
        finally:
            conn.close()

    _run_write(_op)


def verify_admin(username: str, password: str) -> bool:
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT password_hash FROM admin_users WHERE username = ?", (username,))
        row = cur.fetchone()
        if not row:
            return False
        return check_password_hash(row["password_hash"], password)
    finally:
        conn.close()


def add_log(level: str, message: str):
    def _op():
        conn = get_db()
        try:
            cur = conn.cursor()
            now = datetime.now().strftime("%H:%M:%S")
            cur.execute(
                "INSERT INTO bot_logs (level, message, created_at) VALUES (?, ?, ?)",
                (level, message, now),
            )
            cur.execute("DELETE FROM bot_logs WHERE id NOT IN (SELECT id FROM bot_logs ORDER BY id DESC LIMIT 80)")
            conn.commit()
        finally:
            conn.close()

    try:
        _run_write(_op)
    except Exception:
        pass