import os
import time
import hmac
import json
import math
import hashlib
import threading
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests

# ==========================================
# 1. ENVIRONMENT & DEFAULT CONFIGURATION
# ==========================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DELTA_API_KEY = os.environ.get("DELTA_API_KEY", "").strip()
DELTA_API_SECRET = os.environ.get("DELTA_API_SECRET", "").strip()
DELTA_MODE = os.environ.get("DELTA_MODE", "demo").strip().lower()
DELTA_BASE_URL_OVERRIDE = os.environ.get("DELTA_BASE_URL", "").strip()
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
ENV_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
PORT = int(os.environ.get("PORT", "10000"))

if DELTA_BASE_URL_OVERRIDE:
    DELTA_BASE_URL = DELTA_BASE_URL_OVERRIDE.rstrip("/")
elif DELTA_MODE == "demo":
    # Delta Exchange India Demo (demo.delta.exchange)
    DELTA_BASE_URL = "https://cdn-ind.testnet.deltaex.org"
elif DELTA_MODE == "global_demo":
    DELTA_BASE_URL = "https://testnet-api.delta.exchange"
elif DELTA_MODE in ("live", "india"):
    DELTA_BASE_URL = "https://api.india.delta.exchange"
else:
    DELTA_BASE_URL = "https://cdn-ind.testnet.deltaex.org"

SYMBOLS = ["BTCUSD", "XRPUSD"]
SCAN_INTERVAL_SEC = 60          # Check for new closed M5 candle every 60s
MONITOR_INTERVAL_SEC = 20       # Check 1:1 Breakeven & Kill-Switch every 20s

# Runtime State (Always-ON + Next-Day Auto-Resume)
STATE = {
    "chat_id": ENV_CHAT_ID if ENV_CHAT_ID else None,
    "auto_trade": True,         # Always ON even after Render restart
    "risk_pct": 1.5,            # Risk % per trade
    "leverage": 10,             # Default 10x leverage
    "rr_ratio": 2.0,            # 1:2 Risk-to-Reward TP
    "max_open_trades": 2,       # Max 1 per symbol, max 2 total
    "max_daily_loss_pct": 4.0,  # Daily Kill-Switch
    "day_start_balance": None,
    "current_utc_day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    "kill_switch_hit": False,
    "paused_by_kill_switch": False,  # True -> auto-resumes next UTC day (5:30 AM IST)
    "last_candle_ts": {},       # Prevent duplicate signals on same M5 candle
    "active_trades": {},        # symbol -> {entry, sl, tp, side, size, product_id, tick_size, be_moved}
}
STATE_LOCK = threading.Lock()


# ==========================================
# 2. RENDER HEALTH-CHECK WEB SERVER (UPTIMEROBOT READY)
# ==========================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Crypto Sniper Auto-Bot is Live!")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()

    def log_message(self, format, *args):
        return


def start_web_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"Health server running on port {PORT}", flush=True)
    server.serve_forever()


# ==========================================
# 3. TELEGRAM HELPER
# ==========================================
def send_telegram(text, chat_id=None):
    target = chat_id or STATE.get("chat_id")
    if not TELEGRAM_TOKEN or not target:
        print(f"[TG SKIP] {text}", flush=True)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={"chat_id": target, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
    except Exception as e:
        print(f"Telegram send error: {e}", flush=True)


# ==========================================
# 4. GEMINI AI HELPER (35s Timeout + Fallback)
# ==========================================
def ask_gemini(prompt):
    if not GEMINI_API_KEY:
        return "AI Note: GEMINI_API_KEY missing."
    models = [
        "gemini-flash-latest",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        try:
            res = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=35,
            )
            if res.status_code == 200:
                data = res.json()
                candidates = data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts and parts[0].get("text"):
                        return parts[0]["text"].strip()
            else:
                print(f"Gemini {model} skipped (HTTP {res.status_code})", flush=True)
        except Exception as e:
            print(f"Gemini {model} error: {e}", flush=True)
    return "AI Note: Gemini server busy hai, pure technical M5 Sniper setup active hai."


# ==========================================
# 5. DELTA EXCHANGE CLIENT (WITH STATIC PROXY)
# ==========================================
class DeltaClient:
    def __init__(self):
        self.base_url = DELTA_BASE_URL
        self.api_key = DELTA_API_KEY
        self.api_secret = DELTA_API_SECRET
        self.proxies = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None
        self.products_cache = {}

    def check_proxy_ip(self):
        try:
            r = requests.get("https://api.ipify.org?format=json", proxies=self.proxies, timeout=15)
            return r.json().get("ip", "Unknown")
        except Exception as e:
            return f"Proxy Error: {e}"

    def _sign(self, method, timestamp, path, query_string, payload):
        message = f"{method}{timestamp}{path}{query_string}{payload}"
        return hmac.new(
            self.api_secret.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _request(self, method, path, params=None, body=None, auth=False):
        query_string = ""
        if params:
            query_string = "?" + urllib.parse.urlencode(params)
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        url = f"{self.base_url}{path}{query_string}"

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "python-sniper-bot/1.0",
        }
        if auth:
            if not self.api_key or not self.api_secret:
                return {"success": False, "error": "DELTA_API_KEY ya SECRET missing hai"}
            ts = str(int(time.time()))
            headers["api-key"] = self.api_key
            headers["timestamp"] = ts
            headers["signature"] = self._sign(method.upper(), ts, path, query_string, payload)

        # Use proxy ONLY for authenticated calls to save free bandwidth
        use_proxies = self.proxies if auth else None
        try:
            resp = requests.request(
                method.upper(),
                url,
                headers=headers,
                data=payload if payload else None,
                proxies=use_proxies,
                timeout=20,
            )
            try:
                return resp.json()
            except Exception:
                return {"success": False, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_product(self, symbol):
        if symbol in self.products_cache:
            return self.products_cache[symbol]
        res = self._request("GET", f"/v2/products/{symbol}", auth=False)
        if res.get("success") and res.get("result"):
            self.products_cache[symbol] = res["result"]
            return res["result"]
        return None

    def get_candles(self, symbol, resolution="5m", limit=100):
        end_ts = int(time.time())
        start_ts = end_ts - (limit * 5 * 60) - 900
        res = self._request(
            "GET",
            "/v2/history/candles",
            params={"resolution": resolution, "symbol": symbol, "start": start_ts, "end": end_ts},
            auth=False,
        )
        if not res.get("success") or not res.get("result"):
            return []
        candles = res["result"]
        candles.sort(key=lambda x: x["time"])
        return candles

    def get_ticker(self, symbol):
        res = self._request("GET", f"/v2/tickers/{symbol}", auth=False)
        if res.get("success"):
            return res.get("result")
        return None

    def get_wallet_balances(self):
        """Returns (available_balance, total_wallet_balance, asset_symbol)"""
        res = self._request("GET", "/v2/wallet/balances", auth=True)
        if not res.get("success"):
            return None, None, res.get("error", res)
        balances = res.get("result", [])

        def _extract(item):
            avail = float(item.get("available_balance") or 0)
            pos_m = float(item.get("position_margin") or 0)
            ord_m = float(item.get("order_margin") or 0)
            raw_bal = item.get("balance")
            total = float(raw_bal) if raw_bal is not None else (avail + pos_m + ord_m)
            total = max(total, avail + pos_m + ord_m)
            return avail, total, item.get("asset_symbol", "USD")

        for asset in ("USD", "USDT"):
            for item in balances:
                if item.get("asset_symbol") == asset:
                    return _extract(item)
        if balances:
            return _extract(balances[0])
        return 0.0, 0.0, "USD"

    def get_open_positions(self):
        res = self._request("GET", "/v2/positions/margined", auth=True)
        if not res.get("success"):
            return [], res.get("error", res)
        positions = [p for p in res.get("result", []) if float(p.get("size", 0)) != 0]
        return positions, None

    def set_leverage(self, product_id, leverage):
        return self._request(
            "POST",
            f"/v2/products/{product_id}/orders/leverage",
            body={"leverage": str(int(leverage))},
            auth=True,
        )

    def place_bracket_market_order(self, product_id, side, size, sl_str, tp_str):
        body = {
            "product_id": int(product_id),
            "size": int(size),
            "side": side,
            "order_type": "market_order",
            "bracket_stop_loss_price": sl_str,
            "bracket_take_profit_price": tp_str,
            "bracket_stop_trigger_method": "mark_price",
        }
        return self._request("POST", "/v2/orders", body=body, auth=True)

    def get_open_orders(self, product_id=None):
        params = {"state": "open"}
        if product_id:
            params["product_id"] = int(product_id)
        res = self._request("GET", "/v2/orders", params=params, auth=True)
        if res.get("success"):
            return res.get("result", [])
        return []

    def move_sl_to_breakeven(self, product_id, side, size, be_price_str):
        orders = self.get_open_orders(product_id)
        sl_order = None
        for o in orders:
            if o.get("stop_order_type") == "stop_loss_order":
                sl_order = o
                break

        if sl_order:
            edit_body = {
                "id": sl_order["id"],
                "product_id": int(product_id),
                "stop_price": be_price_str,
            }
            if sl_order.get("order_type") == "limit_order":
                edit_body["limit_price"] = be_price_str
            res = self._request("PUT", "/v2/orders", body=edit_body, auth=True)
            if res.get("success"):
                return True, "SL Breakeven par shift ho gaya."

        # Fallback: place reduce-only stop market order at breakeven
        close_side = "sell" if side == "buy" else "buy"
        new_sl = {
            "product_id": int(product_id),
            "size": int(size),
            "side": close_side,
            "order_type": "market_order",
            "stop_order_type": "stop_loss_order",
            "stop_price": be_price_str,
            "reduce_only": True,
        }
        res2 = self._request("POST", "/v2/orders", body=new_sl, auth=True)
        if res2.get("success"):
            if sl_order:
                self._request("DELETE", "/v2/orders", body={"id": sl_order["id"], "product_id": int(product_id)}, auth=True)
            return True, "Naya Breakeven SL order lag gaya."
        return False, str(res2.get("error", res2))

    def close_all_positions(self):
        self._request("DELETE", "/v2/orders/all", body={}, auth=True)
        return self._request(
            "POST",
            "/v2/positions/close_all",
            body={"close_all_portfolio": True, "close_all_isolated": True},
            auth=True,
        )


delta = DeltaClient()


# ==========================================
# 6. DAILY RESET & NEXT-DAY AUTO-RESUME
# ==========================================
def check_daily_reset_and_resume():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if STATE["current_utc_day"] == today:
        return

    _, total_bal, _ = delta.get_wallet_balances()
    with STATE_LOCK:
        STATE["current_utc_day"] = today
        STATE["day_start_balance"] = total_bal if (total_bal is not None and total_bal > 0) else None
        was_paused = STATE["paused_by_kill_switch"]
        STATE["kill_switch_hit"] = False
        STATE["paused_by_kill_switch"] = False
        if was_paused:
            STATE["auto_trade"] = True

    print(f"[{today}] New UTC day detected. Kill-Switch reset. Auto-resumed: {was_paused}", flush=True)
    if was_paused:
        bal_txt = f"${total_bal:,.2f}" if total_bal is not None else "Updated"
        send_telegram(
            f"<b>NAYA DIN SHURU (AUTO-RESUME)!</b>\n"
            f"Kill-Switch reset ho gaya hai aur <b>Auto-Trade wapas ON</b> kar diya gaya hai.\n"
            f"Naya Starting Balance: <b>{bal_txt}</b> | Risk: {STATE['risk_pct']}% | Leverage: {STATE['leverage']}x"
        )


# ==========================================
# 7. TECHNICAL INDICATORS & M5 SNIPER LOGIC
# ==========================================
def round_to_tick(price, tick_size):
    tick = Decimal(str(tick_size))
    val = Decimal(str(price))
    rounded = (val / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick
    return format(rounded.normalize(), "f")


def calc_ema(values, period):
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    ema = [sum(values[:period]) / period]
    for v in values[period:]:
        ema.append((v * k) + (ema[-1] * (1 - k)))
    return [None] * (period - 1) + ema


def calc_rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(abs(min(diff, 0.0)))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calc_atr(candles, period=14):
    if len(candles) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        h = float(candles[i]["high"])
        l = float(candles[i]["low"])
        pc = float(candles[i - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-period:]) / period


def analyze_m5_sniper(symbol, candles):
    # Use last CLOSED candle: candles[-2]
    if len(candles) < 60:
        return None
    closed = candles[:-1]
    closes = [float(c["close"]) for c in closed]
    highs = [float(c["high"]) for c in closed]
    lows = [float(c["low"]) for c in closed]
    opens = [float(c["open"]) for c in closed]
    vols = [float(c["volume"]) for c in closed]

    ema21 = calc_ema(closes, 21)[-1]
    ema50 = calc_ema(closes, 50)[-1]
    rsi = calc_rsi(closes, 14)
    atr = calc_atr(closed, 14)
    vol_ma = sum(vols[-21:-1]) / 20.0 if len(vols) >= 21 else vols[-1]

    c_open, c_high, c_low, c_close, c_vol = opens[-1], highs[-1], lows[-1], closes[-1], vols[-1]
    prev_swing_low = min(lows[-11:-1])
    prev_swing_high = max(highs[-11:-1])

    # Volume confirmation
    vol_ok = c_vol >= (vol_ma * 1.1)

    # LONG SNIPER: Uptrend + (Liquidity Sweep of recent low OR EMA21 Pullback Rejection) + Bullish Close
    if ema21 > ema50 and c_close > c_open and 45 <= rsi <= 68 and vol_ok:
        swept_low = c_low < prev_swing_low and c_close > prev_swing_low
        ema_pullback = c_low <= ema21 * 1.0015 and c_close > ema21
        if swept_low or ema_pullback:
            entry = c_close
            raw_sl = min(c_low, prev_swing_low) - (atr * 0.25)
            sl_dist = entry - raw_sl
            if sl_dist <= 0 or (sl_dist / entry) < 0.0012 or (sl_dist / entry) > 0.025:
                return None
            tp = entry + (sl_dist * STATE["rr_ratio"])
            reason = "Liquidity Sweep + Bullish Reclaim" if swept_low else "EMA21 Pullback Rejection"
            return {
                "symbol": symbol,
                "side": "buy",
                "entry": entry,
                "sl": raw_sl,
                "tp": tp,
                "rsi": round(rsi, 1),
                "reason": reason,
                "candle_ts": closed[-1]["time"],
            }

    # SHORT SNIPER: Downtrend + (Liquidity Sweep of recent high OR EMA21 Pullback Rejection) + Bearish Close
    if ema21 < ema50 and c_close < c_open and 32 <= rsi <= 55 and vol_ok:
        swept_high = c_high > prev_swing_high and c_close < prev_swing_high
        ema_pullback = c_high >= ema21 * 0.9985 and c_close < ema21
        if swept_high or ema_pullback:
            entry = c_close
            raw_sl = max(c_high, prev_swing_high) + (atr * 0.25)
            sl_dist = raw_sl - entry
            if sl_dist <= 0 or (sl_dist / entry) < 0.0012 or (sl_dist / entry) > 0.025:
                return None
            tp = entry - (sl_dist * STATE["rr_ratio"])
            reason = "Liquidity Sweep + Bearish Rejection" if swept_high else "EMA21 Pullback Rejection"
            return {
                "symbol": symbol,
                "side": "sell",
                "entry": entry,
                "sl": raw_sl,
                "tp": tp,
                "rsi": round(rsi, 1),
                "reason": reason,
                "candle_ts": closed[-1]["time"],
            }

    return None


# ==========================================
# 8. AUTO-EXECUTION & RISK SIZING ENGINE
# ==========================================
def execute_sniper_trade(signal):
    check_daily_reset_and_resume()

    symbol = signal["symbol"]
    side = signal["side"]

    if STATE["kill_switch_hit"]:
        return "Kill-Switch active hai — kal 5:30 AM IST par khud resume hoga."

    positions, err = delta.get_open_positions()
    if err:
        return f"Position check fail: {err}"

    if len(positions) >= STATE["max_open_trades"]:
        return f"Max open trades ({STATE['max_open_trades']}) limit poori hai."

    for p in positions:
        if p.get("product_symbol") == symbol:
            return f"{symbol} mein pehle se open trade chal rahi hai."

    product = delta.get_product(symbol)
    if not product:
        return f"{symbol} product info nahi mili."

    product_id = product["id"]
    contract_value = float(product.get("contract_value", 0.001))
    tick_size = float(product.get("tick_size", 0.5))

    avail_bal, total_bal, asset = delta.get_wallet_balances()
    if total_bal is None or total_bal <= 0:
        return f"Balance fetch fail ya zero hai: {asset}"

    with STATE_LOCK:
        if STATE["day_start_balance"] is None:
            STATE["day_start_balance"] = total_bal

    ticker = delta.get_ticker(symbol)
    live_price = float(ticker["mark_price"]) if ticker and ticker.get("mark_price") else signal["entry"]

    sl_dist = abs(live_price - signal["sl"])
    if sl_dist <= 0:
        return "Invalid SL distance."

    risk_usd = total_bal * (STATE["risk_pct"] / 100.0)
    coin_qty = risk_usd / sl_dist
    raw_contracts = int(math.floor(coin_qty / contract_value))

    # Margin safety cap based on AVAILABLE free margin
    max_contracts = int(math.floor(((avail_bal * 0.80) * STATE["leverage"]) / (live_price * contract_value)))
    contracts = max(1, min(raw_contracts, max_contracts)) if max_contracts >= 1 else 0

    if contracts < 1:
        return f"Free margin (${avail_bal:.2f}) is trade ke liye kam hai."

    sl_str = round_to_tick(signal["sl"], tick_size)
    tp_str = round_to_tick(signal["tp"], tick_size)

    # Set leverage before order
    delta.set_leverage(product_id, STATE["leverage"])

    order_res = delta.place_bracket_market_order(product_id, side, contracts, sl_str, tp_str)
    if not order_res.get("success"):
        return f"Order Reject: {order_res.get('error', order_res)}"

    with STATE_LOCK:
        STATE["active_trades"][symbol] = {
            "product_id": product_id,
            "side": side,
            "entry": live_price,
            "sl": float(sl_str),
            "tp": float(tp_str),
            "size": contracts,
            "tick_size": tick_size,
            "be_moved": False,
        }

    return (
        f"ORDER EXECUTED ({DELTA_MODE.upper()})\n"
        f"Contracts: {contracts} | Leverage: {STATE['leverage']}x\n"
        f"Risk: ${risk_usd:.2f} ({STATE['risk_pct']}%) | SL: {sl_str} | TP: {tp_str}"
    )


# ==========================================
# 9. BACKGROUND LOOPS (SCANNER + BREAKEVEN)
# ==========================================
def run_scan(manual=False):
    check_daily_reset_and_resume()
    found_any = False
    for symbol in SYMBOLS:
        candles = delta.get_candles(symbol, resolution="5m", limit=100)
        if not candles:
            continue
        sig = analyze_m5_sniper(symbol, candles)
        if not sig:
            continue

        last_ts = STATE["last_candle_ts"].get(symbol)
        if not manual and last_ts == sig["candle_ts"]:
            continue

        STATE["last_candle_ts"][symbol] = sig["candle_ts"]
        found_any = True

        # Optional AI Review (only on real trigger -> prevents 429)
        ai_prompt = (
            f"2 chhoti lines mein Hinglish analysis do: {symbol} M5 {sig['side'].upper()} setup "
            f"({sig['reason']}), Entry {sig['entry']:.4f}, SL {sig['sl']:.4f}, TP {sig['tp']:.4f}, RSI {sig['rsi']}."
        )
        ai_note = ask_gemini(ai_prompt)

        if STATE["auto_trade"]:
            exec_msg = execute_sniper_trade(sig)
        elif STATE["paused_by_kill_switch"]:
            exec_msg = "Daily Kill-Switch active hai (Sirf Signal). Kal 5:30 AM IST par khud ON hoga."
        else:
            exec_msg = "Auto-Trade OFF hai (Sirf Signal). Chalu karne ke liye /auto_on bhejein."

        direction = "LONG (BUY)" if sig["side"] == "buy" else "SHORT (SELL)"
        msg = (
            f"<b>M5 SNIPER ALERT: {symbol}</b>\n"
            f"Direction: <b>{direction}</b>\n"
            f"Setup: {sig['reason']}\n"
            f"Entry: <code>{sig['entry']:.4f}</code>\n"
            f"SL: <code>{sig['sl']:.4f}</code> | TP: <code>{sig['tp']:.4f}</code>\n"
            f"RSI: {sig['rsi']}\n\n"
            f"<b>Execution:</b> {exec_msg}\n\n"
            f"<b>AI View:</b> {ai_note}"
        )
        send_telegram(msg)

    utc_now = datetime.now(timezone.utc).strftime("%H:%M UTC")
    print(f"[{utc_now}] BTC & XRP M5 scan completed.", flush=True)
    return found_any


def scanner_loop():
    while True:
        try:
            run_scan(manual=False)
        except Exception as e:
            print(f"Scanner loop error: {e}", flush=True)
        time.sleep(SCAN_INTERVAL_SEC)


def trade_monitor_loop():
    idle_cycles = 0
    while True:
        try:
            # Always check UTC day rollover (0 API calls unless day changed)
            check_daily_reset_and_resume()

            has_tracked = bool(STATE["active_trades"])
            if STATE["auto_trade"] or has_tracked:
                # If no tracked trades, check every 60s instead of 20s to save proxy bandwidth
                if not has_tracked:
                    idle_cycles += 1
                    if idle_cycles < 3:
                        time.sleep(MONITOR_INTERVAL_SEC)
                        continue
                    idle_cycles = 0
                else:
                    idle_cycles = 0

                positions, err = delta.get_open_positions()
                if not err:
                    open_symbols = {p.get("product_symbol"): p for p in positions}

                    # 1. Check 1:1 Breakeven for tracked trades
                    for symbol, trade in list(STATE["active_trades"].items()):
                        if symbol not in open_symbols:
                            STATE["active_trades"].pop(symbol, None)
                            send_telegram(f"<b>{symbol} Trade Closed</b> (TP ya SL hit ho gaya). Live status ke liye /balance check karein.")
                            continue

                        if not trade["be_moved"]:
                            pos = open_symbols[symbol]
                            mark_price = float(pos.get("mark_price", 0))
                            entry = float(pos.get("entry_price", trade["entry"]))
                            sl = trade["sl"]
                            risk_dist = abs(entry - sl)

                            hit_1to1 = False
                            if trade["side"] == "buy" and mark_price >= (entry + risk_dist):
                                hit_1to1 = True
                                be_price = entry * 1.0005  # Small fee buffer
                            elif trade["side"] == "sell" and mark_price <= (entry - risk_dist):
                                hit_1to1 = True
                                be_price = entry * 0.9995

                            if hit_1to1:
                                be_str = round_to_tick(be_price, trade["tick_size"])
                                ok, info = delta.move_sl_to_breakeven(
                                    trade["product_id"],
                                    trade["side"],
                                    abs(int(float(pos.get("size", trade["size"])))),
                                    be_str,
                                )
                                if ok:
                                    trade["be_moved"] = True
                                    send_telegram(
                                        f"<b>1:1 BREAKEVEN HIT: {symbol}</b>\n"
                                        f"SL automatic <code>{be_str}</code> par shift kar diya gaya hai. Ab yeh risk-free trade hai!"
                                    )
                                else:
                                    print(f"BE move failed for {symbol}: {info}", flush=True)

                    # 2. Check Daily Max Loss Kill-Switch using TOTAL balance + Unrealized PnL
                    if not STATE["kill_switch_hit"] and (positions or STATE["day_start_balance"] is None or has_tracked):
                        _, total_bal, _ = delta.get_wallet_balances()
                        if total_bal is not None and total_bal > 0:
                            if STATE["day_start_balance"] is None:
                                STATE["day_start_balance"] = total_bal
                            else:
                                unrealized = sum(float(p.get("unrealized_pnl") or 0) for p in positions)
                                equity = total_bal + unrealized
                                drawdown_pct = ((STATE["day_start_balance"] - equity) / STATE["day_start_balance"]) * 100.0
                                if drawdown_pct >= STATE["max_daily_loss_pct"]:
                                    with STATE_LOCK:
                                        STATE["kill_switch_hit"] = True
                                        STATE["paused_by_kill_switch"] = True
                                        STATE["auto_trade"] = False
                                    send_telegram(
                                        f"<b>DAILY KILL-SWITCH TRIGGERED!</b>\n"
                                        f"Aaj ka asli loss {drawdown_pct:.2f}% ho gaya hai (Limit: {STATE['max_daily_loss_pct']}%).\n"
                                        f"Aaj ke liye Auto-Trade pause kar diya gaya hai. Kal subah <b>5:30 AM IST</b> par bot khud wapas ON ho jayega.\n"
                                        f"(Emergency close ke liye /closeall bhejein.)"
                                    )
        except Exception as e:
            print(f"Monitor loop error: {e}", flush=True)
        time.sleep(MONITOR_INTERVAL_SEC)


# ==========================================
# 10. TELEGRAM COMMAND HANDLER
# ==========================================
def handle_command(chat_id, text):
    # Lock owner chat_id on first interaction if not set in ENV
    if not STATE["chat_id"]:
        STATE["chat_id"] = str(chat_id)
    elif str(chat_id) != str(STATE["chat_id"]):
        return  # Ignore unauthorized users

    parts = text.strip().split()
    cmd = parts[0].lower()

    if cmd in ("/start", "/help"):
        send_telegram(
            f"<b>Delta Crypto M5 Sniper Bot ({DELTA_MODE.upper()})</b>\n\n"
            f"/balance - Live balance & Proxy IP test\n"
            f"/status - Current settings & Auto-Trade status\n"
            f"/auto_on - Auto-Trading CHALU karein\n"
            f"/auto_off - Auto-Trading BAND karein (sirf signals)\n"
            f"/positions - Open trades dekhein\n"
            f"/risk 1.5 - Risk % badlein\n"
            f"/leverage 10 - Leverage badlein\n"
            f"/scan - Abhi manual M5 scan karein\n"
            f"/closeall - Emergency: Saari trades band karein\n"
            f"/ai sawal - Gemini AI se kuch poochein",
            chat_id,
        )

    elif cmd == "/balance":
        proxy_ip = delta.check_proxy_ip()
        avail, total, info = delta.get_wallet_balances()
        if total is None:
            send_telegram(
                f"<b>Delta Connection Error</b>\n"
                f"Proxy IP: <code>{proxy_ip}</code>\n"
                f"Server URL: <code>{DELTA_BASE_URL}</code>\n"
                f"Error: <code>{info}</code>",
                chat_id,
            )
        else:
            if STATE["day_start_balance"] is None:
                STATE["day_start_balance"] = total
            send_telegram(
                f"<b>Delta Connection Verified!</b>\n"
                f"Mode: <b>{DELTA_MODE.upper()}</b>\n"
                f"Proxy IP: <code>{proxy_ip}</code>\n"
                f"Total Balance: <b>${total:,.2f} {info}</b>\n"
                f"Available Margin: <b>${avail:,.2f} {info}</b>",
                chat_id,
            )

    elif cmd == "/auto_on":
        # If overriding a Kill-Switch on the same day, refresh starting balance
        if STATE["kill_switch_hit"]:
            _, total_bal, _ = delta.get_wallet_balances()
            if total_bal is not None and total_bal > 0:
                STATE["day_start_balance"] = total_bal
        with STATE_LOCK:
            STATE["auto_trade"] = True
            STATE["kill_switch_hit"] = False
            STATE["paused_by_kill_switch"] = False
        send_telegram(
            f"<b>AUTO-TRADING CHALU!</b>\n"
            f"Mode: {DELTA_MODE.upper()} | Risk: {STATE['risk_pct']}% | Leverage: {STATE['leverage']}x\n"
            f"Ab BTC/XRP M5 Sniper setup aate hi bot khud trade, SL, TP aur 1:1 Breakeven manage karega.",
            chat_id,
        )

    elif cmd == "/auto_off":
        with STATE_LOCK:
            STATE["auto_trade"] = False
            STATE["paused_by_kill_switch"] = False
        send_telegram(
            "<b>AUTO-TRADING BAND!</b>\nAb bot khud order nahi lagayega (aur kal khud ON bhi nahi hoga). Dobara chalu karne ke liye /auto_on bhejein.",
            chat_id,
        )

    elif cmd == "/status":
        if STATE["auto_trade"]:
            status_txt = "ON (Always-ON Active)"
        elif STATE["paused_by_kill_switch"]:
            status_txt = "PAUSED (Kill-Switch - Kal 5:30 AM IST par khud ON hoga)"
        else:
            status_txt = "OFF (Manual)"
        send_telegram(
            f"<b>Bot Status</b>\n"
            f"Mode: <b>{DELTA_MODE.upper()}</b>\n"
            f"Auto-Trade: <b>{status_txt}</b>\n"
            f"Pairs: BTCUSD, XRPUSD (M5)\n"
            f"Risk/Trade: {STATE['risk_pct']}% | Leverage: {STATE['leverage']}x\n"
            f"RR Target: 1:{STATE['rr_ratio']} (1:1 Auto Breakeven)\n"
            f"Daily Kill-Switch: -{STATE['max_daily_loss_pct']}%\n"
            f"Active Tracked Trades: {len(STATE['active_trades'])}",
            chat_id,
        )

    elif cmd == "/positions":
        positions, err = delta.get_open_positions()
        if err:
            send_telegram(f"Error: <code>{err}</code>", chat_id)
        elif not positions:
            send_telegram("Abhi koi open position nahi hai.", chat_id)
        else:
            lines = ["<b>Open Positions:</b>"]
            for p in positions:
                sym = p.get("product_symbol")
                sz = p.get("size")
                ent = p.get("entry_price")
                pnl = p.get("unrealized_pnl", "0")
                lines.append(f"- <b>{sym}</b> | Size: {sz} | Entry: {ent} | PnL: {pnl}")
            send_telegram("\n".join(lines), chat_id)

    elif cmd == "/risk" and len(parts) > 1:
        try:
            val = float(parts[1])
            if 0.2 <= val <= 5.0:
                STATE["risk_pct"] = val
                send_telegram(f"Risk per trade update ho kar <b>{val}%</b> set ho gaya hai.", chat_id)
            else:
                send_telegram("Safety ke liye risk 0.2% se 5.0% ke beech rakhein.", chat_id)
        except ValueError:
            send_telegram("Sahi format bhejein, jaise: /risk 1.5", chat_id)

    elif cmd == "/leverage" and len(parts) > 1:
        try:
            val = int(parts[1])
            if 1 <= val <= 20:
                STATE["leverage"] = val
                send_telegram(f"Leverage update ho kar <b>{val}x</b> set ho gaya hai.", chat_id)
            else:
                send_telegram("Safety ke liye leverage 1x se 20x ke beech rakhein.", chat_id)
        except ValueError:
            send_telegram("Sahi format bhejein, jaise: /leverage 10", chat_id)

    elif cmd == "/scan":
        send_telegram("BTCUSD aur XRPUSD ka live M5 scan chal raha hai...", chat_id)
        found = run_scan(manual=True)
        if not found:
            send_telegram("Abhi BTC ya XRP par koi high-accuracy M5 Sniper setup nahi bana hai.", chat_id)

    elif cmd == "/closeall":
        res = delta.close_all_positions()
        with STATE_LOCK:
            STATE["active_trades"].clear()
            STATE["auto_trade"] = False
            STATE["paused_by_kill_switch"] = False
        send_telegram(f"<b>EMERGENCY CLOSE TRIGGERED</b>\nAuto-Trade OFF kar diya gaya hai.\nResponse: <code>{str(res)[:250]}</code>", chat_id)

    elif cmd == "/ai" and len(parts) > 1:
        q = text[4:].strip()
        ans = ask_gemini(f"Hinglish mein short aur direct jawab do: {q}")
        send_telegram(ans, chat_id)


def telegram_polling_loop():
    offset = 0
    while True:
        if not TELEGRAM_TOKEN:
            time.sleep(10)
            continue
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
            r = requests.get(url, params={"timeout": 30, "offset": offset}, timeout=35)
            data = r.json()
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                txt = msg.get("text", "")
                cid = msg.get("chat", {}).get("id")
                if cid and txt.startswith("/"):
                    handle_command(cid, txt)
        except Exception as e:
            print(f"TG polling error: {e}", flush=True)
            time.sleep(5)


# ==========================================
# 10. MAIN STARTUP
# ==========================================
if __name__ == "__main__":
    print(f"Starting Delta Crypto M5 Sniper Bot | Mode: {DELTA_MODE} | Auto-Trade: {STATE['auto_trade']} | URL: {DELTA_BASE_URL}", flush=True)
    threading.Thread(target=start_web_server, daemon=True).start()
    threading.Thread(target=scanner_loop, daemon=True).start()
    threading.Thread(target=trade_monitor_loop, daemon=True).start()
    telegram_polling_loop()







