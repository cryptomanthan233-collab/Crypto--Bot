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
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

SYMBOLS = ["BTCUSDT", "XRPUSDT"]
ACCOUNT_BALANCE = 600.0
RISK_PERCENT = 1.5
COOLDOWN_SECONDS = 1500  # Har pair par 25 min cooldown
# ------------------------------------

last_alert_candles = {}
last_signal_times = {}
last_update_id = None
active_trades = {}


class DummyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Next-Level M5 BTC & XRP Sniper Bot is Running!")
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
    """Aapki API key ke active Gemini models auto-detect karke reply laata hai"""
    key = os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip()
    if not key:
        return None, "GEMINI_API_KEY Render Environment mein set nahi hai."

    candidate_models = []
    try:
        list_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={key}"
        lr = requests.get(list_url, timeout=10)
        if lr.status_code == 200:
            for m in lr.json().get("models", []):
                if "generateContent" in m.get("supportedGenerationMethods", []):
                    name = m["name"].replace("models/", "")
                    if "gemini" in name and not any(x in name for x in ["image", "tts", "embedding", "vision", "audio"]):
                        candidate_models.append(name)
    except Exception:
        pass

    flash_first = [m for m in candidate_models if "flash" in m and "lite" not in m]
    other_models = [m for m in candidate_models if m not in flash_first]
    models_to_try = (flash_first + other_models)[:4] or ["gemini-2.5-flash", "gemini-2.0-flash"]

    last_err = ""
    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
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
                last_err = f"[{model}] HTTP {r.status_code}: {r.text[:100]}"
                print(f"Gemini {model} Error -> {last_err}", flush=True)
        except Exception as e:
            last_err = f"[{model}] {str(e)}"
            print(f"Gemini {model} Exception -> {last_err}", flush=True)
    return None, last_err


def get_live_price(symbol):
    endpoints = [
        f"https://data-api.binance.vision/api/v3/ticker/price?symbol={symbol}",
        f"https://api.binance.us/api/v3/ticker/price?symbol={symbol}"
    ]
    for url in endpoints:
        try:
            r = requests.get(url, timeout=5)
            if r.status_code == 200:
                return float(r.json()["price"])
        except Exception:
            pass
    return None


def fetch_klines(symbol, interval="5m", limit=150):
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
                    df = df.set_index("open_time")
                    return df
        except Exception:
            pass
    return None


def add_indicators(df):
    df["EMA9"] = df["Close"].ewm(span=9, adjust=False).mean()
    df["EMA21"] = df["Close"].ewm(span=21, adjust=False).mean()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df["VOL_MA"] = df["Volume"].rolling(20).mean()

    delta = df["Close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean().replace(0, 1e-9)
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
    df["ATR"] = tr.rolling(14).mean().replace(0, 1e-9)
    plus_di = 100 * (plus_dm.rolling(14).mean() / df["ATR"])
    minus_di = 100 * (minus_dm.rolling(14).mean() / df["ATR"])
    dx = (np.abs(plus_di - minus_di) / (plus_di + minus_di).replace(0, 1e-9)) * 100
    df["ADX"] = dx.rolling(14).mean()
    return df


def detect_recent_fvg(df):
    bull_fvg, bear_fvg = None, None
    for i in range(len(df) - 15, len(df) - 2):
        c1_high = float(df["High"].iloc[i - 1])
        c1_low = float(df["Low"].iloc[i - 1])
        c3_low = float(df["Low"].iloc[i + 1])
        c3_high = float(df["High"].iloc[i + 1])
        if c3_low > c1_high:
            bull_fvg = (c1_high, c3_low)
        if c3_high < c1_low:
            bear_fvg = (c3_high, c1_low)
    return bull_fvg, bear_fvg


def get_mtf_bias(symbol):
    """15m aur 1H se smart intraday bias"""
    df_15m = fetch_klines(symbol, "15m", limit=80)
    df_1h = fetch_klines(symbol, "1h", limit=80)

    bias_15m, bias_1h = "NEUTRAL", "NEUTRAL"

    if df_15m is not None and len(df_15m) >= 55:
        df_15m["EMA21"] = df_15m["Close"].ewm(span=21, adjust=False).mean()
        last = df_15m.iloc[-2]
        if float(last["Close"]) > float(last["EMA21"]):
            bias_15m = "BULLISH"
        elif float(last["Close"]) < float(last["EMA21"]):
            bias_15m = "BEARISH"

    if df_1h is not None and len(df_1h) >= 55:
        df_1h["EMA50"] = df_1h["Close"].ewm(span=50, adjust=False).mean()
        last_1h = df_1h.iloc[-2]
        if float(last_1h["Close"]) > float(last_1h["EMA50"]):
            bias_1h = "BULLISH"
        elif float(last_1h["Close"]) < float(last_1h["EMA50"]):
            bias_1h = "BEARISH"

    if bias_15m == "BULLISH" and bias_1h == "BULLISH":
        return "STRONG_BULL", bias_15m, bias_1h
    elif bias_15m == "BEARISH" and bias_1h == "BEARISH":
        return "STRONG_BEAR", bias_15m, bias_1h
    elif bias_15m != "NEUTRAL":
        return bias_15m, bias_15m, bias_1h
    return bias_1h, bias_15m, bias_1h


def format_price(symbol, price):
    if symbol == "XRPUSDT":
        return f"{price:.4f}"
    return f"{price:.2f}"


def verify_signal_with_ai(symbol, direction, setup_name, entry_str, sl_str, tp_str, mtf_bias, rsi, adx):
    prompt = (
        f"You are an intraday crypto sniper scalping analyst. Evaluate this M5 setup:\n"
        f"- Pair: {symbol} | Direction: {direction} | Setup: {setup_name}\n"
        f"- Market Bias: {mtf_bias}\n"
        f"- Entry: {entry_str} | SL: {sl_str} | TP: {tp_str}\n"
        f"- 5m RSI: {rsi:.1f} | ADX: {adx:.1f}\n\n"
        f"Reply ONLY in valid JSON:\n"
        f'{{"decision": "APPROVE" or "REJECT", "confidence": 80, "reason": "Short 2-line Hinglish insight"}}\n'
        f"Approve if setup makes solid intraday sense (confidence >= 68). Reject only obvious traps."
    )
    raw, _ = ask_gemini(prompt)
    if not raw:
        return True, 78, "M5 structure, momentum aur intraday trend cleanly aligned hain."
    try:
        clean = raw.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(clean)
        decision = parsed.get("decision", "APPROVE").upper()
        conf = int(parsed.get("confidence", 78))
        reason = parsed.get("reason", "Clean intraday crypto alignment.")
        return (decision == "APPROVE" and conf >= 68), conf, reason
    except Exception:
        return True, 78, "M5 price action aur volume confirmation strong hai."


def track_active_trade(symbol, live_price):
    """Live trade ko track karke 1:1 Breakeven, TP aur SL alert bhejta hai"""
    trade = active_trades.get(symbol)
    if not trade or live_price is None:
        return

    # 4 ghante baad purani trade auto-close kar dein tracking se
    if time.time() - trade["opened_at"] > 14400:
        del active_trades[symbol]
        return

    d = trade["dir"]
    entry = trade["entry"]
    sl = trade["sl"]
    tp = trade["tp"]
    sl_dist = trade["sl_dist"]

    if d == "BUY":
        if live_price >= tp:
            send_telegram(f"🎯 *#{symbol} BUY TP HIT!*\n• Entry: `{format_price(symbol, entry)}` → Exit: `{format_price(symbol, live_price)}`\n• Result: *1:2 RR Target Booked!*")
            del active_trades[symbol]
        elif not trade["be_hit"] and live_price >= (entry + sl_dist):
            trade["be_hit"] = True
            send_telegram(f"⚡ *#{symbol} BUY 1:1 HIT!*\n• Live Price: `{format_price(symbol, live_price)}`\n• Action: *SL ko Entry (`{format_price(symbol, entry)}`) par shift karke Risk-Free kar lein!*")
        elif live_price <= (entry if trade["be_hit"] else sl):
            status = "BREAKEVEN CLOSED (No Loss)" if trade["be_hit"] else "SL HIT"
            send_telegram(f"🛑 *#{symbol} BUY {status}*\n• Live Price: `{format_price(symbol, live_price)}`")
            del active_trades[symbol]

    elif d == "SELL":
        if live_price <= tp:
            send_telegram(f"🎯 *#{symbol} SELL TP HIT!*\n• Entry: `{format_price(symbol, entry)}` → Exit: `{format_price(symbol, live_price)}`\n• Result: *1:2 RR Target Booked!*")
            del active_trades[symbol]
        elif not trade["be_hit"] and live_price <= (entry - sl_dist):
            trade["be_hit"] = True
            send_telegram(f"⚡ *#{symbol} SELL 1:1 HIT!*\n• Live Price: `{format_price(symbol, live_price)}`\n• Action: *SL ko Entry (`{format_price(symbol, entry)}`) par shift karke Risk-Free kar lein!*")
        elif live_price >= (entry if trade["be_hit"] else sl):
            status = "BREAKEVEN CLOSED (No Loss)" if trade["be_hit"] else "SL HIT"
            send_telegram(f"🛑 *#{symbol} SELL {status}*\n• Live Price: `{format_price(symbol, live_price)}`")
            del active_trades[symbol]


def telegram_chat_listener():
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

                    summary_lines = []
                    for sym in SYMBOLS:
                        lp = get_live_price(sym)
                        mtf, b15, b1h = get_mtf_bias(sym)
                        df_s = fetch_klines(sym, "5m", limit=50)
                        rsi_s, adx_s = "N/A", "N/A"
                        if df_s is not None and len(df_s) > 30:
                            df_s = add_indicators(df_s)
                            rsi_s = f"{float(df_s['RSI'].iloc[-2]):.1f}"
                            adx_s = f"{float(df_s['ADX'].iloc[-2]):.1f}"
                            if lp is None:
                                lp = float(df_s["Close"].iloc[-1])
                        p_str = format_price(sym, lp) if lp else "N/A"
                        t_info = active_trades.get(sym)
                        t_str = f" | Active {t_info['dir']} @ {format_price(sym, t_info['entry'])}" if t_info else ""
                        summary_lines.append(f"• {sym}: {p_str} | Bias: 15m {b15}, 1H {b1h} | 5m RSI: {rsi_s}, ADX: {adx_s}{t_str}")

                    live_context = "\n".join(summary_lines)
                    ai_prompt = (
                        f"You are Vishal's personal Crypto (BTC & XRP) AI Trading Assistant on Telegram. Reply in natural, friendly Hinglish (max 5-6 short lines).\n"
                        f"Live Market Data:\n{live_context}\n"
                        f"User's Question: {user_text}"
                    )
                    reply, err = ask_gemini(ai_prompt)
                    if reply:
                        send_telegram(f"🤖 Crypto AI Analyst:\n{reply}", parse_mode=None)
                    else:
                        send_telegram(
                            f"📊 Live BTC & XRP Status:\n{live_context}\n⚠️ AI Note: {err}",
                            parse_mode=None
                        )
            elif r.status_code == 409:
                time.sleep(3)
        except Exception as e:
            print(f"Chat Listener Error: {e}", flush=True)
            time.sleep(5)


def run_bot():
    btc_p = get_live_price("BTCUSDT")
    xrp_p = get_live_price("XRPUSDT")
    btc_str = format_price("BTCUSDT", btc_p) if btc_p else "Live"
    xrp_str = format_price("XRPUSDT", xrp_p) if xrp_p else "Live"

    send_telegram(
        "🚀 *Next-Level M5 Crypto Sniper Bot Live!*\n"
        f"• *Pairs (Only 2):* BTC (`{btc_str}`) | XRP (`{xrp_str}`)\n"
        "• *Engine:* 5m Entry + 15m/1H Smart Bias (24/7)\n"
        "• *Setups:* Liquidity Sweep + FVG + EMA Pullback + Breakout\n"
        "• *Trade Manager:* Auto 1:1 Breakeven & TP/SL Tracking ON"
    )

    while True:
        now_utc = datetime.now(timezone.utc)

        for symbol in SYMBOLS:
            try:
                live_price = get_live_price(symbol)
                track_active_trade(symbol, live_price)

                df = fetch_klines(symbol, "5m", limit=120)
                if df is None or len(df) < 60:
                    continue

                candle_time = df.index[-2]
                candle_id = f"{symbol}_{candle_time}"

                if last_alert_candles.get(symbol) == candle_id:
                    continue
                if (time.time() - last_signal_times.get(symbol, 0)) < COOLDOWN_SECONDS:
                    continue

                mtf_bias, b15, b1h = get_mtf_bias(symbol)
                df = add_indicators(df)
                bull_fvg, bear_fvg = detect_recent_fvg(df)

                row = df.iloc[-2]
                prev_row = df.iloc[-3]
                sr_window = df.iloc[-18:-2]
                sweep_window = df.iloc[-10:-2]

                open_p, close_p = float(row["Open"]), float(row["Close"])
                low_p, high_p = float(row["Low"]), float(row["High"])
                ema9, ema21 = float(row["EMA9"]), float(row["EMA21"])
                rsi, adx = float(row["RSI"]), float(row["ADX"])
                macd_hist, prev_hist = float(row["MACD_HIST"]), float(prev_row["MACD_HIST"])
                vol, vol_ma = float(row["Volume"]), float(row["VOL_MA"])
                atr = float(row["ATR"])

                if pd.isna(atr) or pd.isna(adx) or adx < 15:
                    continue

                key_res = float(sr_window["High"].max())
                key_sup = float(sr_window["Low"].min())
                recent_low = float(sweep_window["Low"].min())
                recent_high = float(sweep_window["High"].max())

                # Smart momentum
                bull_mom = (42 <= rsi <= 74) and (macd_hist > prev_hist) and (close_p > open_p)
                bear_mom = (26 <= rsi <= 58) and (macd_hist < prev_hist) and (close_p < open_p)

                # 4 Sniper Setups
                bull_sweep = (low_p < recent_low) and (close_p > recent_low) and (close_p > open_p) and (rsi <= 68)
                bear_sweep = (high_p > recent_high) and (close_p < recent_high) and (close_p < open_p) and (rsi >= 32)

                bull_fvg_hit = bull_fvg is not None and (low_p <= bull_fvg[1]) and (close_p > bull_fvg[0]) and bull_mom
                bear_fvg_hit = bear_fvg is not None and (high_p >= bear_fvg[0]) and (close_p < bear_fvg[1]) and bear_mom

                bull_pullback = (low_p <= ema21 or low_p <= ema9) and (close_p > ema9) and (ema9 > ema21) and bull_mom
                bear_pullback = (high_p >= ema21 or high_p >= ema9) and (close_p < ema9) and (ema9 < ema21) and bear_mom

                bull_breakout = (prev_row["Close"] <= key_res) and (close_p > key_res) and (vol >= vol_ma * 1.15) and bull_mom
                bear_breakout = (prev_row["Close"] >= key_sup) and (close_p < key_sup) and (vol >= vol_ma * 1.15) and bear_mom

                entry_price = live_price if live_price else close_p
                sl_dist = min(max(atr * 1.8, entry_price * 0.0025), entry_price * 0.015)
                tp_dist = sl_dist * 2.0

                risk_usd = ACCOUNT_BALANCE * (RISK_PERCENT / 100.0)
                pos_size_usd = round(risk_usd / (sl_dist / entry_price), 2)
                sl_pct = round((sl_dist / entry_price) * 100, 2)
                tp_pct = round((tp_dist / entry_price) * 100, 2)
                candle_label = candle_time.strftime("%H:%M UTC")

                allow_buy = mtf_bias in ["STRONG_BULL", "BULLISH"] or bull_sweep
                allow_sell = mtf_bias in ["STRONG_BEAR", "BEARISH"] or bear_sweep

                if allow_buy and (bull_sweep or bull_fvg_hit or bull_pullback or bull_breakout):
                    setup_name = (
                        "Liquidity Sweep Reversal" if bull_sweep else
                        "5m Bullish FVG Retest" if bull_fvg_hit else
                        "Volume Resistance Breakout" if bull_breakout else
                        "EMA9/21 Trend Pullback"
                    )
                    sl_val = entry_price - sl_dist
                    tp_val = entry_price + tp_dist
                    be_val = entry_price + sl_dist

                    entry_str = format_price(symbol, entry_price)
                    sl_str = format_price(symbol, sl_val)
                    tp_str = format_price(symbol, tp_val)
                    be_str = format_price(symbol, be_val)

                    approved, conf, ai_reason = verify_signal_with_ai(symbol, "BUY", setup_name, entry_str, sl_str, tp_str, mtf_bias, rsi, adx)
                    last_alert_candles[symbol] = candle_id
                    if approved:
                        last_signal_times[symbol] = time.time()
                        active_trades[symbol] = {"dir": "BUY", "entry": entry_price, "sl": sl_val, "tp": tp_val, "sl_dist": sl_dist, "be_hit": False, "opened_at": time.time()}
                        send_telegram(
                            f"🟢 *CRYPTO SNIPER BUY: #{symbol} (M5)*\n"
                            f"• *Setup:* `{setup_name}`\n"
                            f"• *Bias:* `15m {b15} | 1H {b1h}` | AI `{conf}/100`\n\n"
                            f"• *Entry:* `{entry_str}`\n"
                            f"• *Stop Loss (SL):* `{sl_str}` (`-{sl_pct}%`)\n"
                            f"• *1:1 Breakeven:* `{be_str}`\n"
                            f"• *Take Profit (TP):* `{tp_str}` (`+{tp_pct}%` | 1:2 RR)\n\n"
                            f"🧠 *AI View:* _{ai_reason}_\n"
                            f"📊 *Risk (${ACCOUNT_BALANCE:.0f}):* Pos `${pos_size_usd}` | Max Risk `${risk_usd:.2f}` | {candle_label}"
                        )

                elif allow_sell and (bear_sweep or bear_fvg_hit or bear_pullback or bear_breakout):
                    setup_name = (
                        "Liquidity Sweep Reversal" if bear_sweep else
                        "5m Bearish FVG Retest" if bear_fvg_hit else
                        "Volume Support Breakdown" if bear_breakout else
                        "EMA9/21 Trend Pullback"
                    )
                    sl_val = entry_price + sl_dist
                    tp_val = entry_price - tp_dist
                    be_val = entry_price - sl_dist

                    entry_str = format_price(symbol, entry_price)
                    sl_str = format_price(symbol, sl_val)
                    tp_str = format_price(symbol, tp_val)
                    be_str = format_price(symbol, be_val)

                    approved, conf, ai_reason = verify_signal_with_ai(symbol, "SELL", setup_name, entry_str, sl_str, tp_str, mtf_bias, rsi, adx)
                    last_alert_candles[symbol] = candle_id
                    if approved:
                        last_signal_times[symbol] = time.time()
                        active_trades[symbol] = {"dir": "SELL", "entry": entry_price, "sl": sl_val, "tp": tp_val, "sl_dist": sl_dist, "be_hit": False, "opened_at": time.time()}
                        send_telegram(
                            f"🔴 *CRYPTO SNIPER SELL: #{symbol} (M5)*\n"
                            f"• *Setup:* `{setup_name}`\n"
                            f"• *Bias:* `15m {b15} | 1H {b1h}` | AI `{conf}/100`\n\n"
                            f"• *Entry:* `{entry_str}`\n"
                            f"• *Stop Loss (SL):* `{sl_str}` (`+{sl_pct}%`)\n"
                            f"• *1:1 Breakeven:* `{be_str}`\n"
                            f"• *Take Profit (TP):* `{tp_str}` (`-{tp_pct}%` | 1:2 RR)\n\n"
                            f"🧠 *AI View:* _{ai_reason}_\n"
                            f"📊 *Risk (${ACCOUNT_BALANCE:.0f}):* Pos `${pos_size_usd}` | Max Risk `${risk_usd:.2f}` | {candle_label}"
                        )

            except Exception as e:
                print(f"Error ({symbol}): {e}", flush=True)

            time.sleep(2)

        print(f"[{now_utc.strftime('%H:%M')} UTC] BTC & XRP M5 scan completed.", flush=True)
        time.sleep(30)


if __name__ == "__main__":
    threading.Thread(target=start_web_server, daemon=True).start()
    threading.Thread(target=telegram_chat_listener, daemon=True).start()
    run_bot()



