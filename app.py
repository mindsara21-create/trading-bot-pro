import os
import re
import secrets
from functools import wraps
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, session, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from database import (
    init_db,
    get_db,
    record_transaction,
    add_chat_message,
    verify_admin,
    encrypt_secret,
    decrypt_secret,
    mask_secret,
    add_log,
)
from bot_engine import bot_engine

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change_this_secret_key_for_prod")

init_db()
bot_engine.start()


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("is_admin"):
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Unauthorized"}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)

    return decorated


def get_active_user_id() -> int:
    uid = session.get("user_id")
    if uid:
        return int(uid)
    return 1


@app.route("/")
def index():
    if session.get("is_admin"):
        return redirect(url_for("admin_dashboard"))
    if session.get("user_id") or session.get("guest_mode"):
        return redirect(url_for("user_dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        if verify_admin(username, password):
            session.clear()
            session["is_admin"] = True
            session["admin_username"] = username
            return redirect(url_for("admin_dashboard"))

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM users WHERE username = ?", (username,))
        u = cur.fetchone()
        conn.close()

        if u and u["password_hash"] and check_password_hash(u["password_hash"], password):
            session.clear()
            session["user_id"] = u["id"]
            session["user_name"] = u["name"]
            return redirect(url_for("user_dashboard"))

        error = "Invalid username or password. You can open the dashboard directly below."

    return render_template("login.html", error=error)


@app.route("/guest")
def enter_guest():
    session.clear()
    session["guest_mode"] = True
    session["user_id"] = 1
    session["user_name"] = "Guest Trader"
    return redirect(url_for("user_dashboard"))


@app.route("/register", methods=["POST"])
def register_user():
    data = request.json or {}
    name = data.get("name", "").strip()
    username = data.get("username", "").strip().lower()
    password = data.get("password", "").strip()
    platform = data.get("platform", "Binance").strip()
    deposited = float(data.get("deposited", 0.0))

    if not name or not username or len(password) < 4:
        return jsonify({"ok": False, "error": "Name, username, and password (4+ chars) required."}), 400

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM users WHERE username = ?", (username,))
    if cur.fetchone():
        conn.close()
        return jsonify({"ok": False, "error": "Username already taken."}), 400

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        """INSERT INTO users (name, username, password_hash, platform, deposited, total_profit, total_loss, bot_active, created_at)
           VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?)""",
        (name, username, generate_password_hash(password), platform, deposited, now),
    )
    new_uid = cur.lastrowid

    cur.execute(
        """INSERT INTO api_accounts
           (user_id, label, platform, api_key_enc, api_secret_enc, passphrase_enc, mode, pair, trade_amount, tp_percent, sl_percent, trailing_stop, auto_trade_enabled, last_status)
           VALUES (?, ?, ?, ?, ?, '', 'paper', 'BTC/USDT', 10.0, 1.5, 0.8, 1, 0, 'Practice Ready')""",
        (
            new_uid,
            f"{name} {platform} Practice",
            platform,
            encrypt_secret(f"PRAC_{new_uid}_{secrets.token_hex(3)}"),
            encrypt_secret(secrets.token_hex(6)),
        ),
    )
    conn.commit()
    conn.close()

    if deposited > 0:
        record_transaction(new_uid, name, "DEPOSIT", deposited, "Initial Deposit")

    add_chat_message(new_uid, "bot", "ආයුබෝවන්! Command යවන්න: 'buy 2', 'sell 2', 'stop', 'start', 'deposit 5'.")

    session.clear()
    session["user_id"] = new_uid
    session["user_name"] = name
    return jsonify({"ok": True})


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/user")
def user_dashboard():
    uid = get_active_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    conn.close()
    user_name = u["name"] if u else "Guest Trader"
    return render_template("user_dashboard.html", user_id=uid, user_name=user_name)


@app.route("/admin")
@admin_required
def admin_dashboard():
    try:
        return render_template("admin_dashboard.html", admin_user=session.get("admin_username", "sarasara"))
    except Exception as e:
        add_log("ERROR", f"Admin template error: {str(e)[:120]}")
        return f"Admin Template Error: {e}", 500


@app.route("/api/user/state")
def api_user_state():
    uid = get_active_user_id()
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT * FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    if not u:
        conn.close()
        return jsonify({"ok": False}), 404

    dep = float(u["deposited"])
    prof = float(u["total_profit"])
    loss = float(u["total_loss"])
    net_bal = round(dep + prof - loss, 2)

    cur.execute("SELECT * FROM api_accounts WHERE user_id = ? ORDER BY id ASC", (uid,))
    raw_accounts = cur.fetchall()
    accounts = []
    for a in raw_accounts:
        accounts.append({
            "id": a["id"],
            "label": a["label"],
            "platform": a["platform"],
            "masked_key": mask_secret(decrypt_secret(a["api_key_enc"])),
            "mode": a["mode"],
            "pair": a["pair"],
            "trade_amount": a["trade_amount"],
            "tp_percent": a["tp_percent"],
            "sl_percent": a["sl_percent"],
            "trailing_stop": bool(a["trailing_stop"]),
            "auto_trade_enabled": bool(a["auto_trade_enabled"]),
            "last_balance": round(float(a["last_balance"] or 0.0), 2),
            "last_status": a["last_status"],
        })

    acc_ids = {str(a["id"]) for a in accounts}
    user_advisories = [v for k, v in bot_engine.latest_advisories.items() if k in acc_ids]
    if not user_advisories and raw_accounts:
        for acc_row in raw_accounts:
            p_now, c_hist = bot_engine.fetch_market_data(acc_row["platform"], acc_row["pair"], acc_row["mode"])
            adv = bot_engine.analyze_market(
                c_hist,
                acc_row["pair"],
                acc_row["platform"],
                float(acc_row["tp_percent"]),
                float(acc_row["sl_percent"]),
            )
            adv["price"] = p_now
            adv["pair"] = acc_row["pair"]
            adv["platform"] = acc_row["platform"]
            adv["account_label"] = acc_row["label"]
            adv["user_name"] = u["name"]
            adv["auto_trade"] = bool(acc_row["auto_trade_enabled"] and u["bot_active"])
            adv["updated_at"] = datetime.now().strftime("%H:%M:%S")
            bot_engine.latest_advisories[str(acc_row["id"])] = adv
            user_advisories.append(adv)

    cur.execute("SELECT * FROM open_positions WHERE user_id = ? ORDER BY id DESC", (uid,))
    positions = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM trade_history WHERE user_id = ? ORDER BY id DESC LIMIT 50", (uid,))
    trades = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 40", (uid,))
    txs = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT sender, message, created_at FROM chat_messages WHERE user_id = ? ORDER BY id ASC LIMIT 30", (uid,))
    chats = [dict(r) for r in cur.fetchall()]

    conn.close()

    return jsonify({
        "ok": True,
        "user": {
            "id": u["id"],
            "name": u["name"],
            "platform": u["platform"],
            "deposited": round(dep, 2),
            "total_profit": round(prof, 2),
            "total_loss": round(loss, 2),
            "net_balance": net_bal,
            "bot_active": bool(u["bot_active"]),
        },
        "accounts": accounts,
        "advisories": user_advisories,
        "positions": positions,
        "trades": trades,
        "transactions": txs,
        "chats": chats,
    })


@app.route("/api/user/chat", methods=["POST"])
def api_user_chat():
    uid = get_active_user_id()
    data = request.json or {}
    text = str(data.get("message", "")).strip()
    if not text:
        return jsonify({"ok": False, "error": "Empty command"}), 400

    low = text.lower()
    add_chat_message(uid, "user", text)

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    if not u:
        conn.close()
        return jsonify({"ok": False, "error": "User not found"}), 404

    if not u["bot_active"]:
        conn.close()
        reply = "⛔ ඔබගේ ගිණුම Admin විසින් OFF කර ඇත. දැනට Trading / Chat commands ක්‍රියා නොකරයි."
        add_chat_message(uid, "bot", reply)
        return jsonify({"ok": True, "reply": reply})

    uname = u["name"]
    reply = ""
    num_match = re.search(r"(\d+(?:\.\d+)?)", low)
    amt_val = float(num_match.group(1)) if num_match else 2.0

    if any(k in low for k in ["stop", "close", "ko", "nawaththanna", "nawathwanna", "off"]):
        cur.execute("UPDATE users SET bot_active = 0 WHERE id = ?", (uid,))
        cur.execute("UPDATE api_accounts SET auto_trade_enabled = 0 WHERE user_id = ?", (uid,))
        cur.execute("DELETE FROM open_positions WHERE user_id = ?", (uid,))
        conn.commit()
        reply = "🛑 Trade / Auto-Trade නවත්වන ලදී (KO / STOP). Open trade එකක් තිබුණා නම් Exchange එකේ Close/Exit ඔබා තහවුරු කරන්න."

    elif "buy" in low or "long" in low or "ganna" in low:
        conn.close()
        res = bot_engine.place_manual_small_trade(uid, "BUY", max(0.5, amt_val))
        reply = res["message"]
        add_chat_message(uid, "bot", reply)
        return jsonify({"ok": True, "reply": reply})

    elif "sell" in low or "short" in low:
        conn.close()
        res = bot_engine.place_manual_small_trade(uid, "SELL", max(0.5, amt_val))
        reply = res["message"]
        add_chat_message(uid, "bot", reply)
        return jsonify({"ok": True, "reply": reply})

    elif any(k in low for k in ["start", "run", "begin", "patan", "patanganna", "on"]):
        cur.execute("UPDATE users SET bot_active = 1 WHERE id = ?", (uid,))
        conn.commit()
        reply = "🟢 Trading Assistant / Bot සක්‍රීය කරන ලදී."

    elif "dep" in low or "danna" in low or "add" in low:
        amt = max(0.5, amt_val)
        cur.execute("UPDATE users SET deposited = deposited + ? WHERE id = ?", (amt, uid))
        conn.commit()
        record_transaction(uid, uname, "DEPOSIT", amt, f"Chat command: {text}")
        reply = f"💵 ${amt:.2f} Deposit එකතු කරන ලදී!"

    elif "profit" in low or "labaya" in low:
        amt = max(0.1, amt_val)
        cur.execute("UPDATE users SET total_profit = total_profit + ? WHERE id = ?", (amt, uid))
        conn.commit()
        record_transaction(uid, uname, "PROFIT", amt, f"Chat command: {text}")
        reply = f"📈 +${amt:.2f} Profit සටහන් කරන ලදී."

    elif "loss" in low or "paduwa" in low:
        amt = max(0.1, amt_val)
        cur.execute("UPDATE users SET total_loss = total_loss + ? WHERE id = ?", (amt, uid))
        conn.commit()
        record_transaction(uid, uname, "LOSS", amt, f"Chat command: {text}")
        reply = f"📉 -${amt:.2f} Loss සටහන් කරන ලදී."

    else:
        dep = float(u["deposited"] or 0.0)
        prof = float(u["total_profit"] or 0.0)
        loss = float(u["total_loss"] or 0.0)
        net = round(dep + prof - loss, 2)
        reply = (
            f"📊 Net: ${net:.2f} | Commands: 'buy 2' (පොඩි BUY), 'sell 2', 'stop' (නවත්තන්න), 'start' (පටන් ගන්න), 'deposit 5'."
        )

    conn.close()
    add_chat_message(uid, "bot", reply)
    return jsonify({"ok": True, "reply": reply})


@app.route("/api/user/generate_practice", methods=["POST"])
def api_user_generate_practice():
    uid = get_active_user_id()
    data = request.json or {}
    platform = data.get("platform", "Binance").strip()
    pair = data.get("pair", "BTC/USDT").strip().upper()
    sim_key = f"SIM_{secrets.token_hex(4).upper()}"
    sim_secret = f"SEC_{secrets.token_hex(6).upper()}"

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    uname = u["name"] if u else "Trader"

    cur.execute(
        """INSERT INTO api_accounts
           (user_id, label, platform, api_key_enc, api_secret_enc, passphrase_enc, mode, pair, trade_amount, tp_percent, sl_percent, trailing_stop, auto_trade_enabled, last_balance, last_status)
           VALUES (?, ?, ?, ?, ?, '', 'paper', ?, 10.0, 1.5, 0.8, 1, 0, 50.0, 'Practice Generated')""",
        (uid, f"{platform} Practice ({pair})", platform, encrypt_secret(sim_key), encrypt_secret(sim_secret), pair),
    )
    conn.commit()
    conn.close()

    record_transaction(uid, uname, "PRACTICE_GEN", 50.0, f"{platform} practice {sim_key}")
    return jsonify({"ok": True, "practice_key": sim_key, "practice_secret": sim_secret})


@app.route("/api/user/deposit", methods=["POST"])
def api_user_deposit():
    uid = get_active_user_id()
    data = request.json or {}
    amount = float(data.get("amount", 0.0))
    note = data.get("note", "User Deposit").strip()
    if amount <= 0:
        return jsonify({"ok": False, "error": "Amount must be greater than 0"}), 400

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    if not u:
        conn.close()
        return jsonify({"ok": False}), 404

    cur.execute("UPDATE users SET deposited = deposited + ? WHERE id = ?", (amount, uid))
    conn.commit()
    conn.close()

    record_transaction(uid, u["name"], "DEPOSIT", amount, note)
    return jsonify({"ok": True})


@app.route("/api/user/log_profit", methods=["POST"])
def api_user_log_profit():
    uid = get_active_user_id()
    data = request.json or {}
    amount = float(data.get("amount", 0.0))
    tx_type = data.get("tx_type", "PROFIT").upper()
    note = data.get("note", "PnL Entry").strip()
    if amount <= 0:
        return jsonify({"ok": False, "error": "Enter a positive amount"}), 400

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    if not u:
        conn.close()
        return jsonify({"ok": False}), 404

    if tx_type == "LOSS":
        cur.execute("UPDATE users SET total_loss = total_loss + ? WHERE id = ?", (amount, uid))
    else:
        tx_type = "PROFIT"
        cur.execute("UPDATE users SET total_profit = total_profit + ? WHERE id = ?", (amount, uid))
    conn.commit()
    conn.close()

    record_transaction(uid, u["name"], tx_type, amount, note)
    return jsonify({"ok": True})


@app.route("/api/user/accounts", methods=["POST"])
def api_user_add_account():
    uid = get_active_user_id()
    data = request.json or {}
    label = data.get("label", "Trading Account").strip()
    platform = data.get("platform", "Binance").strip()
    api_key = data.get("api_key", "").strip()
    api_secret = data.get("api_secret", "").strip()
    passphrase = data.get("passphrase", "").strip()
    mode = data.get("mode", "paper").strip()
    pair = data.get("pair", "BTC/USDT").strip().upper()
    trade_amount = float(data.get("trade_amount", 10.0))
    tp_percent = float(data.get("tp_percent", 1.5))
    sl_percent = float(data.get("sl_percent", 0.8))
    trailing_stop = 1 if data.get("trailing_stop", True) else 0
    auto_trade_enabled = 1 if data.get("auto_trade_enabled", False) else 0

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    uname = u["name"] if u else "User"

    cur.execute(
        """INSERT INTO api_accounts
           (user_id, label, platform, api_key_enc, api_secret_enc, passphrase_enc, mode, pair, trade_amount, tp_percent, sl_percent, trailing_stop, auto_trade_enabled, last_status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Ready')""",
        (
            uid,
            label,
            platform,
            encrypt_secret(api_key),
            encrypt_secret(api_secret),
            encrypt_secret(passphrase),
            mode,
            pair,
            trade_amount,
            tp_percent,
            sl_percent,
            trailing_stop,
            auto_trade_enabled,
        ),
    )
    conn.commit()
    conn.close()
    record_transaction(uid, uname, "ACCOUNT_SETUP", trade_amount, f"{platform} ({mode.upper()}) - {pair}")
    return jsonify({"ok": True})


@app.route("/api/user/accounts/<int:aid>/toggle_auto", methods=["POST"])
def api_user_toggle_auto(aid):
    uid = get_active_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT label, auto_trade_enabled FROM api_accounts WHERE id = ? AND user_id = ?", (aid, uid))
    row = cur.fetchone()
    if not row:
        conn.close()
        return jsonify({"ok": False}), 404
    new_val = 0 if row["auto_trade_enabled"] else 1
    cur.execute("UPDATE api_accounts SET auto_trade_enabled = ? WHERE id = ?", (new_val, aid))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "auto_trade_enabled": bool(new_val)})


@app.route("/api/user/accounts/<int:aid>/test", methods=["POST"])
def api_user_test_account(aid):
    uid = get_active_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM api_accounts WHERE id = ? AND user_id = ?", (aid, uid))
    acc = cur.fetchone()
    if not acc:
        conn.close()
        return jsonify({"ok": False, "message": "Account not found"}), 404
    res = bot_engine.test_account_connection(acc)
    cur.execute(
        "UPDATE api_accounts SET last_balance = ?, last_status = ? WHERE id = ?",
        (res["balance"], res["message"], aid),
    )
    conn.commit()
    conn.close()
    return jsonify(res)


# --- ADMIN AI API KEY POOL ---

@app.route("/api/admin/ai_keys", methods=["POST"])
@admin_required
def api_admin_add_ai_keys():
    data = request.json or {}
    raw_keys = str(data.get("keys_text", "")).strip()
    default_provider = str(data.get("provider", "gemini")).strip().lower()
    if not raw_keys:
        return jsonify({"ok": False, "error": "Please enter at least one API key."}), 400

    tokens = [t.strip() for t in re.split(r"[\n,;]+", raw_keys) if t.strip()]
    added = 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    cur = conn.cursor()

    for idx, tok in enumerate(tokens, start=1):
        prov = default_provider
        key_val = tok
        if ":" in tok and not tok.startswith("http"):
            parts = tok.split(":", 1)
            if parts[0].strip().lower() in ("gemini", "openai", "groq", "custom"):
                prov = parts[0].strip().lower()
                key_val = parts[1].strip()
        if key_val:
            cur.execute(
                "INSERT INTO api_key_pool (user_id, provider, label, api_key_enc, active, created_at) VALUES (0, ?, ?, ?, 1, ?)",
                (prov, f"{prov.upper()}-{idx}", encrypt_secret(key_val), now),
            )
            added += 1

    conn.commit()
    conn.close()
    bot_engine._ai_cache.clear()
    add_log("INFO", f"Admin added {added} AI API key(s) to central pool.")
    return jsonify({"ok": True, "added": added})


@app.route("/api/admin/ai_keys/<int:kid>/toggle", methods=["POST"])
@admin_required
def api_admin_toggle_ai_key(kid):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT active FROM api_key_pool WHERE id = ?", (kid,))
    row = cur.fetchone()
    if row:
        new_val = 0 if row["active"] else 1
        cur.execute("UPDATE api_key_pool SET active = ? WHERE id = ?", (new_val, kid))
        conn.commit()
    conn.close()
    bot_engine._ai_cache.clear()
    return jsonify({"ok": True})


@app.route("/api/admin/ai_keys/<int:kid>/delete", methods=["POST"])
@admin_required
def api_admin_delete_ai_key(kid):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM api_key_pool WHERE id = ?", (kid,))
    conn.commit()
    conn.close()
    bot_engine._ai_cache.clear()
    add_log("WARN", f"Admin removed AI API key #{kid}.")
    return jsonify({"ok": True})


# --- ADMIN USER ACCOUNT CONTROL (OFF / ON & DELETE) ---

@app.route("/api/admin/users/<int:uid>/toggle_status", methods=["POST"])
@admin_required
def api_admin_toggle_user_status(uid):
    if uid == 1:
        return jsonify({"ok": False, "error": "Default Guest user (ID 1) cannot be disabled here."}), 400

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name, bot_active FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    if not u:
        conn.close()
        return jsonify({"ok": False, "error": "User not found."}), 404

    new_status = 0 if u["bot_active"] else 1
    cur.execute("UPDATE users SET bot_active = ? WHERE id = ?", (new_status, uid))
    if new_status == 0:
        cur.execute("UPDATE api_accounts SET auto_trade_enabled = 0 WHERE user_id = ?", (uid,))
        cur.execute("DELETE FROM open_positions WHERE user_id = ?", (uid,))
    conn.commit()
    conn.close()

    state_txt = "ENABLED (ON)" if new_status else "DISABLED (OFF)"
    add_log("WARN", f"Admin set user '{u['name']}' (#{uid}) to {state_txt}.")
    return jsonify({"ok": True, "bot_active": bool(new_status)})


@app.route("/api/admin/users/<int:uid>/delete", methods=["POST"])
@admin_required
def api_admin_delete_user(uid):
    if uid == 1:
        return jsonify({"ok": False, "error": "Default Guest user (ID 1) cannot be deleted."}), 400

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name FROM users WHERE id = ?", (uid,))
    u = cur.fetchone()
    if not u:
        conn.close()
        return jsonify({"ok": False, "error": "User not found."}), 404

    uname = u["name"]
    cur.execute("DELETE FROM open_positions WHERE user_id = ?", (uid,))
    cur.execute("DELETE FROM api_accounts WHERE user_id = ?", (uid,))
    cur.execute("DELETE FROM transactions WHERE user_id = ?", (uid,))
    cur.execute("DELETE FROM trade_history WHERE user_id = ?", (uid,))
    cur.execute("DELETE FROM chat_messages WHERE user_id = ?", (uid,))
    cur.execute("DELETE FROM users WHERE id = ?", (uid,))
    conn.commit()
    conn.close()

    for k in [k for k, v in bot_engine.latest_advisories.items() if v.get("user_name") == uname]:
        bot_engine.latest_advisories.pop(k, None)

    add_log("WARN", f"Admin permanently deleted user '{uname}' (#{uid}).")
    return jsonify({"ok": True})


@app.route("/api/admin/state")
@admin_required
def api_admin_state():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT * FROM users ORDER BY id ASC")
    users = []
    total_deposited = 0.0
    total_profit = 0.0
    total_loss = 0.0

    for u in cur.fetchall():
        dep = float(u["deposited"])
        prof = float(u["total_profit"])
        loss = float(u["total_loss"])
        total_deposited += dep
        total_profit += prof
        total_loss += loss
        users.append({
            "id": u["id"],
            "name": u["name"],
            "username": u["username"] or "guest",
            "platform": u["platform"],
            "deposited": round(dep, 2),
            "total_profit": round(prof, 2),
            "total_loss": round(loss, 2),
            "net_balance": round(dep + prof - loss, 2),
            "bot_active": bool(u["bot_active"]),
        })

    cur.execute("""
        SELECT a.*, u.name as user_name
        FROM api_accounts a
        JOIN users u ON a.user_id = u.id
        ORDER BY a.id ASC
    """)
    accounts = []
    active_bots = 0
    for a in cur.fetchall():
        if a["auto_trade_enabled"]:
            active_bots += 1
        accounts.append({
            "id": a["id"],
            "user_id": a["user_id"],
            "user_name": a["user_name"],
            "label": a["label"],
            "platform": a["platform"],
            "masked_key": mask_secret(decrypt_secret(a["api_key_enc"])),
            "mode": a["mode"],
            "pair": a["pair"],
            "trade_amount": a["trade_amount"],
            "tp_percent": a["tp_percent"],
            "sl_percent": a["sl_percent"],
            "trailing_stop": bool(a["trailing_stop"]),
            "auto_trade_enabled": bool(a["auto_trade_enabled"]),
            "last_balance": round(float(a["last_balance"] or 0.0), 2),
            "last_status": a["last_status"],
        })

    cur.execute("SELECT * FROM transactions ORDER BY id DESC LIMIT 100")
    transactions = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM trade_history ORDER BY id DESC LIMIT 100")
    trades = [dict(r) for r in cur.fetchall()]

    wins = sum(1 for t in trades if float(t["pnl"]) > 0)
    win_rate = round((wins / len(trades)) * 100.0, 1) if trades else 0.0

    cur.execute("SELECT * FROM bot_logs ORDER BY id DESC LIMIT 40")
    logs = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT id, provider, label, api_key_enc, active, created_at FROM api_key_pool ORDER BY id ASC")
    key_pool = []
    for k in cur.fetchall():
        key_pool.append({
            "id": k["id"],
            "provider": k["provider"],
            "label": k["label"],
            "masked_key": mask_secret(decrypt_secret(k["api_key_enc"])),
            "active": bool(k["active"]),
            "created_at": k["created_at"],
        })

    conn.close()

    return jsonify({
        "ok": True,
        "engine_running": bot_engine.running,
        "kpis": {
            "total_deposited": round(total_deposited, 2),
            "total_profit": round(total_profit, 2),
            "total_loss": round(total_loss, 2),
            "net_balance": round(total_deposited + total_profit - total_loss, 2),
            "active_bots": active_bots,
            "total_accounts": len(accounts),
            "win_rate": win_rate,
        },
        "users": users,
        "accounts": accounts,
        "transactions": transactions,
        "trades": trades,
        "advisories": list(bot_engine.latest_advisories.values()),
        "logs": logs,
        "key_pool": key_pool,
    })


@app.route("/api/engine/<action>", methods=["POST"])
@admin_required
def api_engine_control(action):
    if action == "start":
        bot_engine.start()
    elif action == "stop":
        bot_engine.stop()
    return jsonify({"ok": True, "running": bot_engine.running})


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)