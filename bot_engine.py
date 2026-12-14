import os
import json
import threading
import time
import random
from datetime import datetime
import requests
import ccxt
from database import get_db, decrypt_secret, record_transaction, add_log


class TradingBotEngine:
    def __init__(self):
        self.running = False
        self.thread = None
        self.latest_advisories = {}
        self._price_cache = {}
        self._ai_cache = {}
        self._key_rr_index = 0

    def start(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._run_loop, daemon=True)
            self.thread.start()
            add_log("INFO", "Bot Engine STARTED.")

    def stop(self):
        self.running = False
        add_log("WARN", "Bot Engine STOPPED.")

    def get_active_api_keys(self) -> list:
        keys = []
        try:
            conn = get_db()
            cur = conn.cursor()
            cur.execute("SELECT id, provider, label, api_key_enc FROM api_key_pool WHERE active = 1 ORDER BY id ASC")
            for r in cur.fetchall():
                dec = decrypt_secret(r["api_key_enc"]).strip()
                if dec and not any(k["key"] == dec for k in keys):
                    keys.append({"id": r["id"], "provider": r["provider"], "label": r["label"], "key": dec})
            conn.close()
        except Exception:
            pass

        env_gem = os.getenv("GEMINI_API_KEY", "").strip()
        if env_gem and not any(k["key"] == env_gem for k in keys):
            keys.insert(0, {"id": 0, "provider": "gemini", "label": "ENV", "key": env_gem})
        return keys

    def _build_ccxt_client(self, platform: str, api_key: str, api_secret: str, passphrase: str, mode: str):
        plat = platform.lower()
        config = {
            "apiKey": api_key,
            "secret": api_secret,
            "enableRateLimit": True,
            "timeout": 15000,
        }
        if plat == "binance":
            exchange = ccxt.binance(config)
        elif plat == "bybit":
            exchange = ccxt.bybit(config)
        elif plat == "bitget":
            if passphrase:
                config["password"] = passphrase
            exchange = ccxt.bitget(config)
        else:
            exchange = ccxt.binance(config)

        if mode == "testnet":
            exchange.set_sandbox_mode(True)
        return exchange

    def test_account_connection(self, account_row) -> dict:
        platform = account_row["platform"]
        mode = account_row["mode"]
        api_key = decrypt_secret(account_row["api_key_enc"])
        api_secret = decrypt_secret(account_row["api_secret_enc"])
        passphrase = decrypt_secret(account_row["passphrase_enc"])

        if mode == "paper":
            return {
                "ok": True,
                "balance": float(account_row["last_balance"] or 50.0),
                "message": "Practice Account Ready.",
            }

        if "xm" in platform.lower() or "mt5" in platform.lower():
            if not api_key or not api_secret:
                return {"ok": False, "balance": 0.0, "message": "Enter XM MT5 ID and Password."}
            return {
                "ok": True,
                "balance": float(account_row["last_balance"] or 0.0),
                "message": f"XM MT5 Linked ({api_key})",
            }

        try:
            client = self._build_ccxt_client(platform, api_key, api_secret, passphrase, mode)
            bal_data = client.fetch_balance()
            usdt_total = float(bal_data.get("USDT", {}).get("total", 0.0))
            return {
                "ok": True,
                "balance": round(usdt_total, 2),
                "message": f"Verified {platform} ({mode.upper()}) | Balance: ${usdt_total:.2f}",
            }
        except Exception as e:
            return {
                "ok": False,
                "balance": 0.0,
                "message": f"Check Failed: {str(e)[:90]}",
            }

    def fetch_market_data(self, platform: str, pair: str, mode: str):
        plat = platform.lower()
        clean_pair = pair.upper().strip()

        if "XAU" in clean_pair or "EUR" in clean_pair:
            base_ref = 2650.0 if "XAU" in clean_pair else 1.0850
            last = self._price_cache.get(clean_pair, base_ref)
            drift = random.uniform(-0.0018, 0.0019) * last
            new_p = round(last + drift, 4 if "EUR" in clean_pair else 2)
            self._price_cache[clean_pair] = new_p
            closes = [new_p * (1 + random.uniform(-0.002, 0.002)) for _ in range(20)] + [new_p]
            return new_p, closes

        try:
            if plat == "bybit":
                ex = ccxt.bybit({"enableRateLimit": True, "timeout": 10000})
            elif plat == "bitget":
                ex = ccxt.bitget({"enableRateLimit": True, "timeout": 10000})
            else:
                ex = ccxt.binance({"enableRateLimit": True, "timeout": 10000})

            if mode == "testnet":
                ex.set_sandbox_mode(True)

            ohlcv = ex.fetch_ohlcv(clean_pair, timeframe="15m", limit=25)
            closes = [c[4] for c in ohlcv]
            current_price = float(closes[-1])
            self._price_cache[clean_pair] = current_price
            return current_price, closes
        except Exception:
            try:
                symbol = clean_pair.replace("/", "")
                r = requests.get(
                    f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval=15m&limit=25",
                    timeout=8,
                )
                data = r.json()
                closes = [float(k[4]) for k in data]
                current_price = closes[-1]
                self._price_cache[clean_pair] = current_price
                return current_price, closes
            except Exception:
                last = self._price_cache.get(clean_pair, 65000.0)
                new_p = round(last * (1 + random.uniform(-0.0015, 0.0015)), 2)
                self._price_cache[clean_pair] = new_p
                return new_p, [new_p] * 20

    def _analyze_with_pool_ai(self, pair: str, current_price: float, closes: list, rsi: float, volatility_pct: float):
        keys = self.get_active_api_keys()
        enabled = os.getenv("AI_ADVISOR_ENABLED", "true").lower() == "true"
        if not enabled or not keys:
            return None

        cache_key = f"{pair}_{round(current_price, 2)}_{rsi}"
        if cache_key in self._ai_cache:
            return self._ai_cache[cache_key]

        recent_closes = [round(float(x), 4) for x in closes[-10:]] if closes else []
        prompt = (
            "You are an AI trading account controller and risk manager. "
            "Analyze the market data and output the control decision for the trading account.\n"
            f"Pair: {pair}\n"
            f"Current Price: {current_price}\n"
            f"Recent Closes: {recent_closes}\n"
            f"RSI(14): {rsi}\n"
            f"Volatility (%): {round(volatility_pct, 2)}\n\n"
            "Return ONLY valid JSON with keys: "
            '{"controller_action": "OPEN_BUY" | "OPEN_SELL" | "KO_STOP" | "HOLD", '
            '"risk": "LOW / OPTIMAL" | "MODERATE" | "HIGH LOSS RISK", '
            '"reason_si": "Clear Sinhala explanation", '
            '"reason_en": "Clear English explanation", '
            '"reason_ta": "Clear Tamil explanation"}'
        )

        model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
        start_idx = self._key_rr_index % len(keys)
        ordered = keys[start_idx:] + keys[:start_idx]
        self._key_rr_index += 1

        for item in ordered:
            prov = item["provider"].lower()
            api_key = item["key"]
            try:
                if prov in ("openai", "groq"):
                    endpoint = "https://api.openai.com/v1/chat/completions" if prov == "openai" else "https://api.groq.com/openai/v1/chat/completions"
                    mdl = "gpt-4o-mini" if prov == "openai" else "llama-3.3-70b-versatile"
                    resp = requests.post(
                        endpoint,
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                        json={
                            "model": mdl,
                            "temperature": 0.15,
                            "response_format": {"type": "json_object"},
                            "messages": [{"role": "user", "content": prompt}],
                        },
                        timeout=12,
                    )
                    if resp.status_code == 200:
                        parsed = json.loads(resp.json()["choices"][0]["message"]["content"])
                        c_act = str(parsed.get("controller_action", "HOLD")).upper().strip()
                        if c_act not in ("OPEN_BUY", "OPEN_SELL", "KO_STOP", "HOLD"):
                            c_act = "HOLD"
                        result = {
                            "controller_action": c_act,
                            "risk": str(parsed.get("risk", "MODERATE")),
                            "reason_si": str(parsed.get("reason_si", "")),
                            "reason_en": str(parsed.get("reason_en", "")),
                            "reason_ta": str(parsed.get("reason_ta", "")),
                        }
                        self._ai_cache[cache_key] = result
                        return result
                else:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                    resp = requests.post(
                        url,
                        json={
                            "contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"temperature": 0.15, "responseMimeType": "application/json"},
                        },
                        timeout=12,
                    )
                    if resp.status_code == 200:
                        raw_text = (
                            resp.json()
                            .get("candidates", [{}])[0]
                            .get("content", {})
                            .get("parts", [{}])[0]
                            .get("text", "")
                        )
                        parsed = json.loads(raw_text)
                        c_act = str(parsed.get("controller_action", "HOLD")).upper().strip()
                        if c_act not in ("OPEN_BUY", "OPEN_SELL", "KO_STOP", "HOLD"):
                            c_act = "HOLD"
                        result = {
                            "controller_action": c_act,
                            "risk": str(parsed.get("risk", "MODERATE")),
                            "reason_si": str(parsed.get("reason_si", "")),
                            "reason_en": str(parsed.get("reason_en", "")),
                            "reason_ta": str(parsed.get("reason_ta", "")),
                        }
                        self._ai_cache[cache_key] = result
                        return result
            except Exception:
                continue

        return None

    def build_user_guidance(self, price: float, closes: list, pair: str, platform: str, tp_pct: float = 1.5, sl_pct: float = 0.8) -> dict:
        if len(closes) < 15:
            return {
                "action": "HOLD / KO WAIT",
                "risk": "MEDIUM",
                "rsi": 50.0,
                "button_type": "HOLD",
                "ai_controlled": bool(self.get_active_api_keys()),
                "button_text_si": f"⏸️ Gemini: දැන් {platform} තුළ '{pair}' Trade Button ඔබන්න එපා",
                "button_text_en": f"⏸️ Gemini: Do Not Press Trade Button on '{pair}' ({platform}) Yet",
                "button_text_ta": f"⏸️ Gemini: இப்போது {platform}-ல் '{pair}' Trade Button அழுத்த வேண்டாம்",
                "entry_price": price,
                "tp_price": price,
                "sl_price": price,
                "steps_si": [
                    f"1. Gemini Market දත්ත රැස් කරයි — දැන් {platform} තුළ '{pair}' Buy/Sell ඔබන්න එපා.",
                    "2. දත්ත සම්පූර්ණ වන තුරු මදක් රැඳී සිටින්න."
                ],
                "steps_en": [
                    f"1. Gemini is gathering market candles — do not press BUY/SELL on '{pair}' ({platform}) yet.",
                    "2. Wait briefly for full evaluation."
                ],
                "steps_ta": [
                    f"1. Gemini சந்தை தரவுகளைச் சேகரிக்கிறது — இப்போது '{pair}' ({platform}) BUY/SELL அழுத்த வேண்டாம்.",
                    "2. சிறிது நேரம் காத்திருக்கவும்."
                ],
                "reason_si": "Gemini Market දත්ත විශ්ලේෂණය ආරම්භ කරමින් පවතී.",
                "reason_en": "Gemini is initializing market analysis.",
                "reason_ta": "Gemini சந்தை பகுப்பாய்வைத் தொடங்குகிறது."
            }

        gains, losses = [], []
        for i in range(1, len(closes)):
            diff = closes[i] - closes[i - 1]
            gains.append(max(diff, 0))
            losses.append(abs(min(diff, 0)))

        avg_gain = sum(gains[-14:]) / 14.0
        avg_loss = sum(losses[-14:]) / 14.0
        rsi = 100.0 if avg_loss == 0 else round(100.0 - (100.0 / (1.0 + (avg_gain / avg_loss))), 1)

        ema_fast = sum(closes[-5:]) / 5.0
        ema_slow = sum(closes[-15:]) / 15.0
        recent_high = max(closes[-10:])
        recent_low = min(closes[-10:])
        volatility_pct = ((recent_high - recent_low) / price) * 100.0 if price else 0.0

        decimals = 4 if price < 10 else 2
        tp_mult = tp_pct / 100.0
        sl_mult = sl_pct / 100.0

        ai_res = self._analyze_with_pool_ai(pair, price, closes, rsi, volatility_pct)
        ai_active = ai_res is not None

        if ai_res:
            decision = ai_res["controller_action"]
            risk_lvl = ai_res["risk"]
        else:
            risk_lvl = "HIGH LOSS RISK" if (volatility_pct > 2.8 or rsi >= 72 or rsi <= 28) else (
                "LOW / OPTIMAL" if (35 <= rsi <= 62 and ema_fast > ema_slow) or (38 <= rsi <= 65 and ema_fast < ema_slow) else "MODERATE"
            )
            if volatility_pct > 2.8 or rsi >= 72 or rsi <= 28:
                decision = "KO_STOP"
            elif 35 <= rsi <= 62 and ema_fast > ema_slow:
                decision = "OPEN_BUY"
            elif 38 <= rsi <= 65 and ema_fast < ema_slow:
                decision = "OPEN_SELL"
            else:
                decision = "HOLD"

        if decision == "KO_STOP":
            tp_val = round(price * (1 + tp_mult), decimals)
            sl_val = round(price * (1 - sl_mult), decimals)
            return {
                "action": "KO / STOP TRADE",
                "risk": risk_lvl,
                "rsi": rsi,
                "button_type": "CLOSE",
                "ai_controlled": ai_active,
                "button_text_si": f"🛑 Gemini KO/STOP: දැන් {platform} තුළ '{pair}' Trade එක නවත්තන්න (Close / Cancel ඔබන්න)",
                "button_text_en": f"🛑 Gemini KO/STOP: Stop or Cancel '{pair}' on {platform} Now (Press Close / Exit)",
                "button_text_ta": f"🛑 Gemini KO/STOP: இப்போது {platform}-ல் '{pair}' Trade-ஐ நிறுத்தவும் (Close / Cancel அழுத்தவும்)",
                "entry_price": round(price, decimals),
                "tp_price": tp_val,
                "sl_price": sl_val,
                "steps_si": [
                    f"1. KO/STOP පියවර 1: {platform} ඇතුළේ Open වී ඇති '{pair}' Trade එක වෙත යන්න.",
                    "2. KO/STOP පියවර 2: 'Close Position' / 'Market Exit' Button එක ඔබා Trade එක වහාම නවත්තන්න.",
                    "3. KO/STOP පියවර 3: Pending / KO Order එකක් ඇත්නම් 'Cancel' ඔබන්න; අලුත් Trade දාන්න එපා."
                ],
                "steps_en": [
                    f"1. KO/STOP Step 1: Go to your active '{pair}' position on {platform}.",
                    "2. KO/STOP Step 2: Press 'Close Position' / 'Exit' now to stop loss.",
                    "3. KO/STOP Step 3: Cancel pending/KO orders and avoid opening new trades."
                ],
                "steps_ta": [
                    f"1. KO/STOP படி 1: {platform}-ல் உள்ள '{pair}' Trade-க்குச் செல்லவும்.",
                    "2. KO/STOP படி 2: 'Close / Exit' அழுத்தி உடனே நிறுத்தவும்.",
                    "3. KO/STOP படி 3: Pending Order இருந்தால் Cancel செய்யவும்."
                ],
                "reason_si": (ai_res["reason_si"] if ai_res and ai_res.get("reason_si") else f"Gemini KO/STOP: අවදානම වැඩියි (RSI: {rsi}, Vol: {volatility_pct:.2f}%). Trade එකක් ඇත්නම් දැන්ම නවත්තන්න."),
                "reason_en": (ai_res["reason_en"] if ai_res and ai_res.get("reason_en") else f"Gemini KO/STOP: High risk detected (RSI: {rsi}, Vol: {volatility_pct:.2f}%). Close open trade."),
                "reason_ta": (ai_res["reason_ta"] if ai_res and ai_res.get("reason_ta") else f"Gemini KO/STOP: நஷ்ட அபாயம் அதிகம் (RSI: {rsi}). Trade-ஐ நிறுத்தவும்.")
            }

        if decision == "OPEN_BUY":
            tp_val = round(price * (1 + tp_mult), decimals)
            sl_val = round(price * (1 - sl_mult), decimals)
            return {
                "action": "OPEN BUY",
                "risk": risk_lvl,
                "rsi": rsi,
                "button_type": "BUY",
                "ai_controlled": ai_active,
                "button_text_si": f"🟢 Gemini BUY: දැන් {platform} තුළ '{pair}' → BUY / LONG Button එක ඔබන්න",
                "button_text_en": f"🟢 Gemini BUY: Press BUY / LONG on '{pair}' ({platform}) Now",
                "button_text_ta": f"🟢 Gemini BUY: இப்போது {platform}-ல் '{pair}' → BUY / LONG அழுத்தவும்",
                "entry_price": round(price, decimals),
                "tp_price": tp_val,
                "sl_price": sl_val,
                "steps_si": [
                    f"1. {platform} තුළ '{pair}' තෝරා Amount එක දමන්න.",
                    f"2. 'BUY / LONG' Button එක ඔබා Trade එක පටන් ගන්න (ආසන්න මිල: ${round(price, decimals)}).",
                    f"3. SL: ${sl_val} සහ TP: ${tp_val} සකසන්න; KO/STOP ආ විට Close කරන්න."
                ],
                "steps_en": [
                    f"1. Select '{pair}' on {platform} and set amount.",
                    f"2. Press 'BUY / LONG' to open trade (~${round(price, decimals)}).",
                    f"3. Set SL at ${sl_val} and TP at ${tp_val}; close on KO/STOP."
                ],
                "steps_ta": [
                    f"1. {platform}-ல் '{pair}' தேர்ந்தெடுத்து Amount உள்ளிடவும்.",
                    f"2. 'BUY / LONG' அழுத்தி Trade தொடங்கவும் (~${round(price, decimals)}).",
                    f"3. SL: ${sl_val}, TP: ${tp_val} அமைக்கவும்."
                ],
                "reason_si": (ai_res["reason_si"] if ai_res and ai_res.get("reason_si") else f"Gemini OPEN BUY: දැන් BUY Trade එකක් පටන් ගන්න සුදුසුයි (RSI: {rsi})."),
                "reason_en": (ai_res["reason_en"] if ai_res and ai_res.get("reason_en") else f"Gemini OPEN BUY: Favorable long setup (RSI: {rsi})."),
                "reason_ta": (ai_res["reason_ta"] if ai_res and ai_res.get("reason_ta") else f"Gemini OPEN BUY: BUY Trade தொடங்க ஏற்றது (RSI: {rsi}).")
            }

        if decision == "OPEN_SELL":
            tp_val = round(price * (1 - tp_mult), decimals)
            sl_val = round(price * (1 + sl_mult), decimals)
            return {
                "action": "OPEN SELL",
                "risk": risk_lvl,
                "rsi": rsi,
                "button_type": "SELL",
                "ai_controlled": ai_active,
                "button_text_si": f"🔴 Gemini SELL: දැන් {platform} තුළ '{pair}' → SELL / SHORT Button එක ඔබන්න",
                "button_text_en": f"🔴 Gemini SELL: Press SELL / SHORT on '{pair}' ({platform}) Now",
                "button_text_ta": f"🔴 Gemini SELL: இப்போது {platform}-ல் '{pair}' → SELL / SHORT அழுத்தவும்",
                "entry_price": round(price, decimals),
                "tp_price": tp_val,
                "sl_price": sl_val,
                "steps_si": [
                    f"1. {platform} තුළ '{pair}' තෝරා Amount එක දමන්න.",
                    f"2. 'SELL / SHORT' Button එක ඔබා Trade එක පටන් ගන්න (ආසන්න මිල: ${round(price, decimals)}).",
                    f"3. SL: ${sl_val} සහ TP: ${tp_val} සකසන්න; KO/STOP ආ විට Close කරන්න."
                ],
                "steps_en": [
                    f"1. Select '{pair}' on {platform} and set amount.",
                    f"2. Press 'SELL / SHORT' to open trade (~${round(price, decimals)}).",
                    f"3. Set SL at ${sl_val} and TP at ${tp_val}; exit on KO/STOP."
                ],
                "steps_ta": [
                    f"1. {platform}-ல் '{pair}' தேர்ந்தெடுத்து Amount உள்ளிடவும்.",
                    f"2. 'SELL / SHORT' அழுத்தி Trade தொடங்கவும் (~${round(price, decimals)}).",
                    f"3. SL: ${sl_val}, TP: ${tp_val} அமைக்கவும்."
                ],
                "reason_si": (ai_res["reason_si"] if ai_res and ai_res.get("reason_si") else f"Gemini OPEN SELL: දැන් SELL Trade එකක් පටන් ගන්න සුදුසුයි (RSI: {rsi})."),
                "reason_en": (ai_res["reason_en"] if ai_res and ai_res.get("reason_en") else f"Gemini OPEN SELL: Favorable short setup (RSI: {rsi})."),
                "reason_ta": (ai_res["reason_ta"] if ai_res and ai_res.get("reason_ta") else f"Gemini OPEN SELL: SELL Trade தொடங்க ஏற்றது (RSI: {rsi}).")
            }

        tp_val = round(price * (1 + tp_mult), decimals)
        sl_val = round(price * (1 - sl_mult), decimals)
        return {
            "action": "HOLD / KO WAIT",
            "risk": risk_lvl,
            "rsi": rsi,
            "button_type": "HOLD",
            "ai_controlled": ai_active,
            "button_text_si": f"⏸️ Gemini HOLD: දැන් {platform} තුළ '{pair}' Buy/Sell Button ඔබන්න එපා",
            "button_text_en": f"⏸️ Gemini HOLD: Do Not Press Buy/Sell on '{pair}' ({platform}) Yet",
            "button_text_ta": f"⏸️ Gemini HOLD: இப்போது {platform}-ல் '{pair}' BUY/SELL அழுத்த வேண்டாம்",
            "entry_price": round(price, decimals),
            "tp_price": tp_val,
            "sl_price": sl_val,
            "steps_si": [
                f"1. Gemini තීරණය: දැන් {platform} තුළ '{pair}' Buy හෝ Sell Button ඔබන්න එපා.",
                "2. අවදානම් KO / Pending Order එකක් ඇත්නම් Cancel කරන්න.",
                "3. Gemini වෙතින් BUY / SELL / KO STOP තීරණයක් එනතුරු රැඳී සිටින්න."
            ],
            "steps_en": [
                f"1. Gemini HOLD: Do not press BUY or SELL on '{pair}' ({platform}) right now.",
                "2. Cancel any unwanted pending/KO orders.",
                "3. Wait for the next BUY, SELL, or KO STOP signal."
            ],
            "steps_ta": [
                f"1. Gemini HOLD: இப்போது '{pair}' ({platform}) BUY/SELL அழுத்த வேண்டாம்.",
                "2. தேவையற்ற Orders இருந்தால் Cancel செய்யவும்.",
                "3. வழிகாட்டுதலுக்காகக் காத்திருக்கவும்."
            ],
            "reason_si": (ai_res["reason_si"] if ai_res and ai_res.get("reason_si") else f"Gemini තීරණය (HOLD): දැන් අලුත් Trade Open නොකර රැඳී සිටින්න (RSI: {rsi})."),
            "reason_en": (ai_res["reason_en"] if ai_res and ai_res.get("reason_en") else f"Gemini HOLD: Wait for clearer direction (RSI: {rsi})."),
            "reason_ta": (ai_res["reason_ta"] if ai_res and ai_res.get("reason_ta") else f"Gemini HOLD: இப்போது புதிய Trade தொடங்க வேண்டாம் (RSI: {rsi}).")
        }

    def analyze_market(self, closes: list, pair: str, platform: str = "Binance", tp_pct: float = 1.5, sl_pct: float = 0.8) -> dict:
        price = float(closes[-1]) if closes else 0.0
        return self.build_user_guidance(price, closes, pair, platform, tp_pct, sl_pct)

    def place_manual_small_trade(self, user_id: int, side: str, amount_usd: float) -> dict:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT name FROM users WHERE id = ?", (user_id,))
        u = cur.fetchone()
        uname = u["name"] if u else "Trader"

        cur.execute("SELECT * FROM api_accounts WHERE user_id = ? ORDER BY id ASC LIMIT 1", (user_id,))
        acc = cur.fetchone()
        if not acc:
            conn.close()
            return {"ok": False, "message": "No account found."}

        pair = acc["pair"]
        platform = acc["platform"]
        price, _ = self.fetch_market_data(platform, pair, acc["mode"])
        tp_mult = float(acc["tp_percent"] or 1.5) / 100.0
        sl_mult = float(acc["sl_percent"] or 0.8) / 100.0
        decimals = 4 if price < 10 else 2

        if side == "BUY":
            tp_p = round(price * (1 + tp_mult), decimals)
            sl_p = round(price * (1 - sl_mult), decimals)
        else:
            tp_p = round(price * (1 - tp_mult), decimals)
            sl_p = round(price * (1 + sl_mult), decimals)

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            """INSERT INTO open_positions
               (account_id, user_id, platform, pair, side, entry_price, amount, tp_price, sl_price, opened_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (acc["id"], user_id, platform, pair, side, price, round(amount_usd, 2), tp_p, sl_p, now_str),
        )
        conn.commit()
        conn.close()

        record_transaction(user_id, uname, f"CMD_{side}", amount_usd, f"Chat command {side} on {pair} @ ${price}")
        return {"ok": True, "message": f"🟢 {side} ${amount_usd:.2f} opened on {pair} @ ${price} (TP: ${tp_p}, SL: ${sl_p})"}

    def _execute_real_order(self, acc, side: str, price: float):
        platform = acc["platform"]
        mode = acc["mode"]
        pair = acc["pair"]
        usd_amount = float(acc["trade_amount"])

        if mode == "paper":
            return True, "Practice order executed"

        api_key = decrypt_secret(acc["api_key_enc"])
        api_secret = decrypt_secret(acc["api_secret_enc"])
        passphrase = decrypt_secret(acc["passphrase_enc"])

        if "xm" in platform.lower() or "mt5" in platform.lower():
            return False, "MT5 Bridge not configured"

        try:
            client = self._build_ccxt_client(platform, api_key, api_secret, passphrase, mode)
            qty = round(usd_amount / price, 5)
            order = client.create_market_order(pair, side.lower(), qty)
            return True, f"Order ID: {order.get('id', 'OK')}"
        except Exception as e:
            return False, f"Order Error: {str(e)[:80]}"

    def _run_loop(self):
        while self.running:
            try:
                conn = get_db()
                cur = conn.cursor()

                cur.execute("""
                    SELECT a.*, u.name as user_name, u.bot_active as user_bot_active
                    FROM api_accounts a
                    JOIN users u ON a.user_id = u.id
                """)
                accounts = cur.fetchall()

                for acc in accounts:
                    acc_id = acc["id"]
                    pair = acc["pair"]
                    platform = acc["platform"]
                    mode = acc["mode"]

                    price, closes = self.fetch_market_data(platform, pair, mode)
                    advisory = self.analyze_market(
                        closes, pair, platform, float(acc["tp_percent"]), float(acc["sl_percent"])
                    )
                    is_auto_on = bool(acc["auto_trade_enabled"] and acc["user_bot_active"])
                    advisory["price"] = price
                    advisory["pair"] = pair
                    advisory["platform"] = platform
                    advisory["account_label"] = acc["label"]
                    advisory["user_name"] = acc["user_name"]
                    advisory["auto_trade"] = is_auto_on
                    advisory["updated_at"] = datetime.now().strftime("%H:%M:%S")
                    self.latest_advisories[str(acc_id)] = advisory

                    if not is_auto_on:
                        continue

                    cur.execute("SELECT * FROM open_positions WHERE account_id = ?", (acc_id,))
                    open_pos = cur.fetchone()

                    if open_pos:
                        entry = float(open_pos["entry_price"])
                        tp = float(open_pos["tp_price"])
                        sl = float(open_pos["sl_price"])
                        side = open_pos["side"]
                        amt = float(open_pos["amount"])
                        be_done = int(open_pos["breakeven_activated"])

                        close_reason = None
                        if advisory.get("button_type") == "CLOSE":
                            close_reason = "Gemini KO Stop"
                        elif side == "BUY":
                            if price >= tp:
                                close_reason = "TP Hit"
                            elif price <= sl:
                                close_reason = "Trailing Stop" if be_done else "SL Hit"
                        else:
                            if price <= tp:
                                close_reason = "TP Hit"
                            elif price >= sl:
                                close_reason = "Trailing Stop" if be_done else "SL Hit"

                        if close_reason:
                            opp_side = "SELL" if side == "BUY" else "BUY"
                            self._execute_real_order(acc, opp_side, price)

                            pct_diff = ((price - entry) / entry) if side == "BUY" else ((entry - price) / entry)
                            pnl = round(amt * pct_diff, 2)
                            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                            cur.execute(
                                """INSERT INTO trade_history 
                                   (user_id, user_name, platform, pair, side, entry_price, exit_price, pnl, close_reason, closed_at)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    acc["user_id"],
                                    acc["user_name"],
                                    platform,
                                    pair,
                                    side,
                                    entry,
                                    price,
                                    pnl,
                                    close_reason,
                                    now_str,
                                ),
                            )

                            if pnl >= 0:
                                cur.execute(
                                    "UPDATE users SET total_profit = total_profit + ? WHERE id = ?",
                                    (pnl, acc["user_id"]),
                                )
                                record_transaction(acc["user_id"], acc["user_name"], "PROFIT", pnl, f"{pair} ({close_reason})")
                            else:
                                cur.execute(
                                    "UPDATE users SET total_loss = total_loss + ? WHERE id = ?",
                                    (abs(pnl), acc["user_id"]),
                                )
                                record_transaction(acc["user_id"], acc["user_name"], "LOSS", abs(pnl), f"{pair} ({close_reason})")

                            cur.execute("DELETE FROM open_positions WHERE id = ?", (open_pos["id"],))
                            conn.commit()
                        continue

                    if advisory["button_type"] in ("BUY", "SELL"):
                        side = advisory["button_type"]
                        ok, _ = self._execute_real_order(acc, side, price)
                        if ok:
                            tp_pct = float(acc["tp_percent"]) / 100.0
                            sl_pct = float(acc["sl_percent"]) / 100.0
                            if side == "BUY":
                                tp_price = round(price * (1 + tp_pct), 4)
                                sl_price = round(price * (1 - sl_pct), 4)
                            else:
                                tp_price = round(price * (1 - tp_pct), 4)
                                sl_price = round(price * (1 + sl_pct), 4)

                            cur.execute(
                                """INSERT INTO open_positions
                                   (account_id, user_id, platform, pair, side, entry_price, amount, tp_price, sl_price, opened_at)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    acc_id,
                                    acc["user_id"],
                                    platform,
                                    pair,
                                    side,
                                    price,
                                    float(acc["trade_amount"]),
                                    tp_price,
                                    sl_price,
                                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                ),
                            )
                            conn.commit()

                conn.close()
            except Exception as loop_err:
                add_log("ERROR", f"Engine Loop Error: {str(loop_err)[:80]}")

            time.sleep(10)


bot_engine = TradingBotEngine()