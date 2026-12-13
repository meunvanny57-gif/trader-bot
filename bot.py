"""Trader AI paper-trading bot (Binance Spot TESTNET only, fake money).

Uses the same score logic as the Trader AI web tool:
RSI(14) + MACD(12,26,9) + price vs SMA50 + SMA20 vs SMA50  ->  score -5..+5
Long-only spot: buy when score >= BUY_SCORE, sell when score <= EXIT_SCORE,
stop-loss / take-profit checked every loop, daily loss limit blocks new buys.
"""
import os, time, hmac, hashlib, json, math, logging
from datetime import datetime, timezone
from urllib.parse import urlencode
import requests

# ---------- settings (override with environment variables) ----------
SYMBOL = os.getenv("SYMBOL", "BTCUSDT")
INTERVAL = os.getenv("INTERVAL", "15m")
ORDER_USDT = float(os.getenv("ORDER_USDT", "50"))
BUY_SCORE = int(os.getenv("BUY_SCORE", "3"))
EXIT_SCORE = int(os.getenv("EXIT_SCORE", "-1"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "2"))
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "4"))
MAX_DAILY_LOSS_USDT = float(os.getenv("MAX_DAILY_LOSS_USDT", "20"))
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "30"))

API_KEY = os.getenv("BINANCE_TESTNET_KEY", "")
API_SECRET = os.getenv("BINANCE_TESTNET_SECRET", "")

# Fixed on purpose: this bot can never place real-money orders.
TESTNET = "https://testnet.binance.vision"
# Public real-market candles/prices used only to compute signals.
DATA = "https://data-api.binance.vision"
STATE_FILE = os.getenv("STATE_FILE", "state.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")


# ---------- indicators (same as the web tool) ----------
def sma(a, n):
    return [None if i < n - 1 else sum(a[i - n + 1:i + 1]) / n for i in range(len(a))]


def ema(a, n):
    k = 2 / (n + 1)
    o = []
    for i, v in enumerate(a):
        o.append(v if i == 0 else v * k + o[-1] * (1 - k))
    return o


def rsi(a, n=14):
    o = [None] * len(a)
    g = l = 0.0
    for i in range(1, len(a)):
        d = a[i] - a[i - 1]
        up, dn = max(d, 0), max(-d, 0)
        if i <= n:
            g += up
            l += dn
            if i == n:
                g /= n
                l /= n
                o[i] = 100 - 100 / (1 + g / l) if l else 100
        else:
            g = (g * (n - 1) + up) / n
            l = (l * (n - 1) + dn) / n
            o[i] = 100 - 100 / (1 + g / l) if l else 100
    return o


def macd(a):
    m = [x - y for x, y in zip(ema(a, 12), ema(a, 26))]
    return m, ema(m, 9)


def score(closes):
    """Return (score, rsi) for the last candle, or None if not enough data."""
    r = rsi(closes)[-1]
    s20, s50 = sma(closes, 20)[-1], sma(closes, 50)[-1]
    m, sg = macd(closes)
    if r is None or s20 is None or s50 is None:
        return None
    s = 2 if r < 30 else 1 if r < 40 else -2 if r > 70 else -1 if r > 60 else 0
    s += 1 if m[-1] > sg[-1] else -1
    s += 1 if closes[-1] > s50 else -1
    s += 1 if s20 > s50 else -1
    return s, r


# ---------- exchange helpers ----------
def public(base, path, params=None):
    r = requests.get(base + path, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def signed(method, path, params=None):
    p = dict(params or {})
    p["timestamp"] = int(time.time() * 1000)
    p["recvWindow"] = 5000
    q = urlencode(p)
    sig = hmac.new(API_SECRET.encode(), q.encode(), hashlib.sha256).hexdigest()
    r = requests.request(method, f"{TESTNET}{path}?{q}&signature={sig}",
                         headers={"X-MBX-APIKEY": API_KEY}, timeout=15)
    if not r.ok:
        raise RuntimeError(f"{r.status_code} {r.text}")
    return r.json()


def symbol_info():
    info = public(TESTNET, "/api/v3/exchangeInfo", {"symbol": SYMBOL})["symbols"][0]
    step = min_qty = 0.0
    min_notional = 10.0
    for f in info["filters"]:
        if f["filterType"] == "LOT_SIZE":
            step, min_qty = float(f["stepSize"]), float(f["minQty"])
        elif f["filterType"] in ("NOTIONAL", "MIN_NOTIONAL"):
            min_notional = float(f["minNotional"])
    return info["baseAsset"], info["quoteAsset"], step, min_qty, min_notional


def round_step(qty, step):
    if step <= 0:
        return f"{qty}"
    d = max(0, int(round(-math.log10(step))))
    return f"{math.floor(qty / step + 1e-9) * step:.{d}f}"


def free_balance(asset):
    for b in signed("GET", "/api/v3/account")["balances"]:
        if b["asset"] == asset:
            return float(b["free"])
    return 0.0


# ---------- state ----------
def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("entry", None)
    st.setdefault("day", "")
    st.setdefault("day_pnl", 0.0)
    return st


def save_state(st):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(st, f)
    except Exception as e:
        log.warning("cannot save state: %s", e)


# ---------- bot ----------
def main():
    if not API_KEY or not API_SECRET:
        raise SystemExit("Set BINANCE_TESTNET_KEY and BINANCE_TESTNET_SECRET first.")
    base, quote, step, min_qty, min_notional = symbol_info()
    st = load_state()
    last_candle = None
    log.info("Bot started on TESTNET | %s %s | order %s %s | buy>=%s exit<=%s | SL %s%% TP %s%% | daily loss limit %s",
             SYMBOL, INTERVAL, ORDER_USDT, quote, BUY_SCORE, EXIT_SCORE,
             STOP_LOSS_PCT, TAKE_PROFIT_PCT, MAX_DAILY_LOSS_USDT)

    def close_position(reason):
        qty = round_step(free_balance(base), step)
        if float(qty) < min_qty:
            return
        o = signed("POST", "/api/v3/order",
                   {"symbol": SYMBOL, "side": "SELL", "type": "MARKET", "quantity": qty})
        q = float(o["executedQty"])
        avg = float(o["cummulativeQuoteQty"]) / q if q else 0.0
        pnl = (avg - st["entry"]) * q if st["entry"] else 0.0
        st["day_pnl"] += pnl
        st["entry"] = None
        save_state(st)
        log.info("SELL %s @ %.4f (%s) | pnl %.2f %s | today %.2f", qty, avg, reason, pnl, quote, st["day_pnl"])

    def open_position(sc):
        o = signed("POST", "/api/v3/order",
                   {"symbol": SYMBOL, "side": "BUY", "type": "MARKET",
                    "quoteOrderQty": f"{ORDER_USDT:.2f}"})
        q = float(o["executedQty"])
        avg = float(o["cummulativeQuoteQty"]) / q if q else 0.0
        st["entry"] = avg
        save_state(st)
        log.info("BUY %.6f @ %.4f (score %s)", q, avg, sc)

    while True:
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if st["day"] != today:
                st["day"], st["day_pnl"] = today, 0.0
                save_state(st)

            price = float(public(DATA, "/api/v3/ticker/price", {"symbol": SYMBOL})["price"])
            in_pos = free_balance(base) * price >= min_notional
            if in_pos and st["entry"] is None:
                st["entry"] = price  # recovered after a restart
                save_state(st)
            if not in_pos:
                st["entry"] = None

            # 1) stop-loss / take-profit, every loop
            if in_pos and st["entry"]:
                chg = (price / st["entry"] - 1) * 100
                if chg <= -STOP_LOSS_PCT:
                    close_position(f"stop-loss {chg:.2f}%")
                    in_pos = False
                elif chg >= TAKE_PROFIT_PCT:
                    close_position(f"take-profit {chg:.2f}%")
                    in_pos = False

            # 2) score signal, once per newly closed candle
            k = public(DATA, "/api/v3/klines", {"symbol": SYMBOL, "interval": INTERVAL, "limit": 300})[:-1]
            if k and k[-1][0] != last_candle:
                last_candle = k[-1][0]
                res = score([float(x[4]) for x in k])
                if res:
                    sc, r = res
                    log.info("candle closed | price %.4f | RSI %.1f | score %+d", price, r, sc)
                    if in_pos and sc <= EXIT_SCORE:
                        close_position(f"score {sc}")
                    elif not in_pos and sc >= BUY_SCORE:
                        if st["day_pnl"] <= -MAX_DAILY_LOSS_USDT:
                            log.warning("daily loss limit reached (%.2f) - no new buys today", st["day_pnl"])
                        elif free_balance(quote) < ORDER_USDT:
                            log.warning("not enough %s balance", quote)
                        else:
                            open_position(sc)
        except Exception as e:
            log.error("loop error: %s", e)
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()
