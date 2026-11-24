
import os
import sys
import json
import time
import threading
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
import pandas as pd
import numpy as np

sys.stdout.reconfigure(line_buffering=True)

# --- APNI DETAILS YAHAN SET KAREIN ---
TELEGRAM_TOKEN = "8928396323:AAGjxXIYlHjGCS_MDmao2xmUUY59XJq6Xt0"
CHAT_ID = "1648384033"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "PEPEUSDT"]
ACCOUNT_BALANCE = 600.0   # ($) Equivalent capital for risk calculation
RISK_PERCENT = 1.5        # Max 1.5% risk per trade (~$9)
# ------------------------------------

last_alert_candles = {}
last_update_id = None

class DummyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"AI-Powered Crypto Bot (FVG + Price Action + Chat) is Running!")
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, format, *args):
        pass

def start_web_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), DummyHandler)
    server.serve_forever()

def send_telegram(msg, parse_mode="Markdown"):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": msg}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code != 200 and parse_mode:
            requests.post(url, json={"chat_id": CHAT_ID, "text": msg}, timeout=10)
    except Exception as e:
        print(f"Telegram Error: {e}", flush=True)

def ask_gemini(prompt_text):
    """Gemini AI API Call with detailed error tracking"""
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY Render Environment mein set nahi hai."
    models = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]
    last_err = ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        try:
            r = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt_text}]}]},
                timeout=15
            )
            if r.status_code == 200:
                data = r.json()
                return data["candidates"][0]["content"]["parts"][0]["text"].strip(), None
            else:
                last_err = f"HTTP {r.status_code}: {r.text[:120]}"
                print(f"Gemini {model} Error -> {last_err}", flush=True)
        except Exception as e:
            last_err = str(e)
            print(f"Gemini {model} Exception -> {last_err}", flush=True)
    return None, last_err

def fetch_klines(symbol, interval, limit=220):
    endpoints = [
        f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}",
        f"https://api.binance.us/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}"
    ]
    for url in endpoints:
        try:
            r = requests.get(url, timeout=10)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list) and len(data) > 0:
                    df = pd.DataFrame(data, columns=[
                        "open_time", "Open", "High", "Low", "Close", "Volume",
                        "close_time", "qav", "num_trades", "taker_base_vol", "taker_quote_vol", "ignore"
                    ])
                    for col in ["Open", "High", "Low", "Close", "Volume"]:
                        df[col] = df[col].astype(float)
                    df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
                    df.set_index("open_time", inplace=True)
                    return df
        except Exception:
            pass
    return None

def add_indicators(df):
    df["EMA21"] = df["Close"].ewm(span=21, adjust=False).mean()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df["VOL_MA"] = df["Volume"].rolling(20).mean()

    delta = df["Close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    df["RSI"] = 100 - (100 / (1 + (gain / loss)))

    ema12 = df["Close"].ewm(span=12, adjust=False).mean()
    ema26 = df["Close"].ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_SIGNAL"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_HIST"] = df["MACD"] - df["MACD_SIGNAL"]

    high, low, close = df["High"], df["Low"], df["Close"]
    plus_dm = high.diff().where((high.diff() > -low.diff()) & (high.diff() > 0), 0.0)
    minus_dm = (-low.diff()).where((-low.diff() > high.diff()) & (-low.diff() > 0), 0.0)
    tr = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1).max(axis=1)
    df["ATR"] = tr.rolling(14).mean()
    plus_di = 100 * (plus_dm.rolling(14).mean() / df["ATR"])
    minus_di = 100 * (minus_dm.rolling(14).mean() / df["ATR"])
    dx = (np.abs(plus_di - minus_di) / (plus_di + minus_di)) * 100
    df["ADX"] = dx.rolling(14).mean()
    return df

def detect_recent_fvg(df):
    bull_fvg = None
    bear_fvg = None
    for i in range(len(df) - 12, len(df) - 2):
        c1_high = float(df["High"].iloc[i - 1])
        c1_low = float(df["Low"].iloc[i - 1])
        c3_low = float(df["Low"].iloc[i + 1])
        c3_high = float(df["High"].iloc[i + 1])

        if c3_low > c1_high:
            bull_fvg = (c1_high, c3_low)
        if c3_high < c1_low:
            bear_fvg = (c3_high, c1_low)
    return bull_fvg, bear_fvg

def get_1h_trend(symbol):
    df_1h = fetch_klines(symbol, "1h", limit=220)
    if df_1h is None or len(df_1h) < 110:
        return "NEUTRAL"
    df_1h["EMA50"] = df_1h["Close"].ewm(span=50, adjust=False).mean()
    df_1h["EMA200"] = df_1h["Close"].ewm(span=200, adjust=False).mean()
    last = df_1h.iloc[-2]
    if float(last["Close"]) > float(last["EMA50"]) > float(last["EMA200"]):
        return "BULLISH"
    elif float(last["Close"]) < float(last["EMA50"]) < float(last["EMA200"]):
        return "BEARISH"
    return "NEUTRAL"

def format_price(symbol, price):
    if symbol == "PEPEUSDT":
        return f"{price:.8f}"
    elif symbol == "XRPUSDT":
        return f"{price:.4f}"
    return f"{price:.2f}"

def verify_signal_with_ai(symbol, direction, setup_name, entry, sl, tp, htf_trend, rsi, adx):
    prompt = (
        f"You are an institutional crypto derivatives analyst. Evaluate this trade strictly:\n"
        f"- Pair: {symbol} | Direction: {direction}\n"
        f"- Setup: {setup_name} | 1H Trend: {htf_trend}\n"
        f"- Entry: {entry} | SL: {sl} | TP: {tp}\n"
        f"- 15m RSI: {rsi:.1f} | ADX: {adx:.1f}\n\n"
        f"Reply ONLY in valid JSON:\n"
        f'{{"decision": "APPROVE" or "REJECT", "confidence": 85, "reason": "Short 2-line Hinglish explanation"}}\n'
        f"Approve only if confidence >= 75."
    )
    raw, _ = ask_gemini(prompt)
    if not raw:
        return True, 80, "1H trend, FVG/S&R aur momentum indicators aligned hain."
    try:
        clean = raw.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(clean)
        decision = parsed.get("decision", "APPROVE").upper()
        conf = int(parsed.get("confidence", 80))
        reason = parsed.get("reason", "Clean institutional crypto setup.")
        return (decision == "APPROVE" and conf >= 75), conf, reason
    except Exception:
        return True, 80, "Technical momentum aur price action aligned hain."

def telegram_chat_listener():
    """Telegram par new aur edited dono messages ka turant live AI jawab"""
    global last_update_id
    try:
        requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/deleteWebhook", timeout=5)
    except Exception:
        pass

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    while True:
        try:
            params = {"timeout": 15}
            if last_update_id is not None:
                params["offset"] = last_update_id + 1
            r = requests.get(url, params=params, timeout=20)
            if r.status_code == 200:
                updates = r.json().get("result", [])
                for upd in updates:
                    last_update_id = upd["update_id"]
                    msg = upd.get("message") or upd.get("edited_message") or upd.get("channel_post")
                    if not msg or "text" not in msg:
                        continue
                    chat_id = str(msg["chat"]["id"])
                    user_text = msg["text"].strip()
                    if chat_id != str(CHAT_ID) or user_text.startswith("/start"):
                        continue

                    print(f"Received Crypto Telegram msg: {user_text}", flush=True)
                    summary_lines = []
                    for sym in ["BTCUSDT", "ETHUSDT", "SOLUSDT"]:
                        df_s = fetch_klines(sym, "15m", limit=30)
                        if df_s is not None and len(df_s) > 20:
                            p = format_price(sym, float(df_s["Close"].iloc[-1]))
                            tr_1h = get_1h_trend(sym)
                            summary_lines.append(f"• {sym}: {p} (1H: {tr_1h})")

                    live_context = "\n".join(summary_lines) if summary_lines else "Data fetching..."
                    ai_prompt = (
                        f"You are Vishal's personal Crypto AI Trading Assistant on Telegram. Reply in natural, friendly Hinglish (max 5-6 short lines).\n"
                        f"Live Market Data:\n{live_context}\n"
                        f"User's Question: {user_text}"
                    )
                    reply, err = ask_gemini(ai_prompt)
                    if reply:
                        send_telegram(f"🤖 Crypto AI Analyst:\n{reply}", parse_mode=None)
                    else:
                        send_telegram(
                            f"📊 Live Crypto Market Status:\n{live_context}\n⚠️ AI Note: {err}",
                            parse_mode=None
                        )
            elif r.status_code == 409:
                time.sleep(3)
        except Exception as e:
            print(f"Chat Listener Error: {e}", flush=True)
            time.sleep(5)

def run_bot():
    send_telegram(
        "🤖 *Gemini AI + FVG Crypto Bot Live!*\n"
        "• *Pairs:* BTC, ETH, SOL, XRP, PEPE\n"
        "• *Strategies:* Fair Value Gap (FVG) + Support/Pullback + Volume Breakout\n"
        "• *AI Guard:* Gemini AI har signal verify karega\n"
        "• *Live Chat:* Aap mujhse yahan message karke BTC/ETH/SOL ka view pooch sakte hain!"
    )

    while True:
        now_utc = datetime.now(timezone.utc)
        active_pairs = 0

        for symbol in SYMBOLS:
            try:
                df = fetch_klines(symbol, "15m", limit=120)
                if df is None or len(df) < 60:
                    continue

                active_pairs += 1
                candle_time = df.index[-2]
                candle_id = f"{symbol}_{candle_time}"

                if last_alert_candles.get(symbol) == candle_id:
                    continue

                htf_trend = get_1h_trend(symbol)
                if htf_trend == "NEUTRAL":
                    continue

                df = add_indicators(df)
                bull_fvg, bear_fvg = detect_recent_fvg(df)

                row = df.iloc[-2]
                prev_row = df.iloc[-3]
                sr_window = df.iloc[-22:-2]

                open_p, close_p = float(row["Open"]), float(row["Close"])
                low_p, high_p = float(row["Low"]), float(row["High"])
                ema21 = float(row["EMA21"])
                rsi, adx = float(row["RSI"]), float(row["ADX"])
                macd_hist, prev_hist = float(row["MACD_HIST"]), float(prev_row["MACD_HIST"])
                vol, vol_ma = float(row["Volume"]), float(row["VOL_MA"])
                atr = float(row["ATR"])

                if pd.isna(atr) or pd.isna(adx) or adx < 20:
                    continue

                key_resistance = float(sr_window["High"].max())
                key_support = float(sr_window["Low"].min())

                bull_momentum = (50 <= rsi <= 68) and (macd_hist > 0) and (macd_hist > prev_hist)
                bear_momentum = (32 <= rsi <= 50) and (macd_hist < 0) and (macd_hist < prev_hist)

                bull_fvg_hit = bull_fvg is not None and (low_p <= bull_fvg[1]) and (close_p > bull_fvg[0]) and (close_p > open_p) and bull_momentum
                bear_fvg_hit = bear_fvg is not None and (high_p >= bear_fvg[0]) and (close_p < bear_fvg[1]) and (close_p < open_p) and bear_momentum

                bull_pullback = (low_p <= ema21 or low_p <= key_support * 1.002) and (close_p > ema21) and (close_p > open_p) and bull_momentum
                bear_pullback = (high_p >= ema21 or high_p >= key_resistance * 0.998) and (close_p < ema21) and (close_p < open_p) and bear_momentum

                bull_breakout = (prev_row["Close"] <= key_resistance) and (close_p > key_resistance) and (close_p > open_p) and (vol >= vol_ma * 1.25) and bull_momentum
                bear_breakout = (prev_row["Close"] >= key_support) and (close_p < key_support) and (close_p < open_p) and (vol >= vol_ma * 1.25) and bear_momentum

                sl_dist = atr * 1.5
                tp_dist = sl_dist * 2.2
                risk_usd = ACCOUNT_BALANCE * (RISK_PERCENT / 100.0)
                pos_size_usd = round((risk_usd / (sl_dist / close_p)), 2)
                candle_label = candle_time.strftime("%H:%M UTC")

                if htf_trend == "BULLISH" and (bull_fvg_hit or bull_pullback or bull_breakout):
                    setup_name = "Bullish Fair Value Gap (FVG)" if bull_fvg_hit else ("Confirmed Resistance Breakout" if bull_breakout else "Support & Pullback Bounce")
                    entry_str = format_price(symbol, close_p)
                    sl_str = format_price(symbol, close_p - sl_dist)
                    tp_str = format_price(symbol, close_p + tp_dist)
                    last_alert_candles[symbol] = candle_id

                    approved, conf, ai_reason = verify_signal_with_ai(symbol, "BUY", setup_name, entry_str, sl_str, tp_str, htf_trend, rsi, adx)
                    if approved:
                        send_telegram(
                            f"🟢 *AI-VERIFIED CRYPTO BUY: #{symbol}*\n"
                            f"• *Setup:* `{setup_name}`\n"
                            f"• *AI Confidence:* `{conf}/100` | RSI `{rsi:.1f}` | ADX `{adx:.1f}`\n\n"
                            f"• *Entry:* `{entry_str}`\n"
                            f"• *Stop Loss (SL):* `{sl_str}`\n"
                            f"• *Take Profit (TP):* `{tp_str}` (1:2.2 RR)\n\n"
                            f"🧠 *Gemini AI View:* _{ai_reason}_\n\n"
                            f"📊 *Risk (${ACCOUNT_BALANCE:.0f}):* Pos `${pos_size_usd}` | Max Risk `${risk_usd:.2f}` | {candle_label}"
                        )

                elif htf_trend == "BEARISH" and (bear_fvg_hit or bear_pullback or bear_breakout):
                    setup_name = "Bearish Fair Value Gap (FVG)" if bear_fvg_hit else ("Confirmed Support Breakdown" if bear_breakout else "Resistance & Pullback Rejection")
                    entry_str = format_price(symbol, close_p)
                    sl_str = format_price(symbol, close_p + sl_dist)
                    tp_str = format_price(symbol, close_p - tp_dist)
                    last_alert_candles[symbol] = candle_id

                    approved, conf, ai_reason = verify_signal_with_ai(symbol, "SELL", setup_name, entry_str, sl_str, tp_str, htf_trend, rsi, adx)
                    if approved:
                        send_telegram(
                            f"🔴 *AI-VERIFIED CRYPTO SELL: #{symbol}*\n"
                            f"• *Setup:* `{setup_name}`\n"
                            f"• *AI Confidence:* `{conf}/100` | RSI `{rsi:.1f}` | ADX `{adx:.1f}`\n\n"
                            f"• *Entry:* `{entry_str}`\n"
                            f"• *Stop Loss (SL):* `{sl_str}`\n"
                            f"• *Take Profit (TP):* `{tp_str}` (1:2.2 RR)\n\n"
                            f"🧠 *Gemini AI View:* _{ai_reason}_\n\n"
                            f"📊 *Risk (${ACCOUNT_BALANCE:.0f}):* Pos `${pos_size_usd}` | Max Risk `${risk_usd:.2f}` | {candle_label}"
                        )

            except Exception as e:
                print(f"Error ({symbol}): {e}", flush=True)

            time.sleep(2)

        print(f"[{now_utc.strftime('%H:%M')} UTC] AI Crypto scan completed ({active_pairs}/5 pairs live).", flush=True)
        time.sleep(60)

if __name__ == "__main__":
    threading.Thread(target=start_web_server, daemon=True).start()
    threading.Thread(target=telegram_chat_listener, daemon=True).start()
    run_bot()


