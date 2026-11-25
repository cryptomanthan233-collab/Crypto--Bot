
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
ACCOUNT_BALANCE = 600.0
RISK_PERCENT = 1.5
# ------------------------------------

last_alert_candles = {}
last_update_id = None

class DummyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"AI-Powered Crypto Bot is Running!")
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
    """Gemini 2.5 API Call (Active Models Only)"""
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY Render Environment mein set nahi hai."
    models = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro"]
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
                    df = df.set_index("open_time")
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


