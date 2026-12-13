"""Trader AI paper-trading bot (Binance Spot TESTNET only, fake money).

Same score logic as the Trader AI web tool:
RSI(14) + MACD(12,26,9) + price vs SMA50 + SMA20 vs SMA50  ->  score -5..+5

Runs ONE pass per start (made for GitHub Actions, scheduled every few minutes).
It keeps no files: the open position and today's PnL are rebuilt from the
bot's own trade history on the Binance testnet account.
Set LOOP=1 to run forever instead (for a server such as Render).

Long-only spot: buy when score >= BUY_SCORE, sell when score <= EXIT_SCORE.
Stop-loss / take-profit are checked on every pass. A daily loss limit blocks
new buys. After any sell, no new buy until the next candle has closed.
"""
import os, time, hmac, hashlib, math, logging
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
LOOP = os.getenv("LOOP", "0") == "1"
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "30"))

API_KEY = os.getenv("BINANCE_TESTNET_KEY", "").strip()
API_SECRET = os.getenv("BINANCE_TESTNET_SECRET", "").strip()

# Fixed on purpose: this bot can never place real-money orders.
TESTNET = "https://testnet.binance.vision"
# Public real-market candles/prices used only to compute signals.
DATA = "https://data-api.binance.vision"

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
    for f in info["filters"]:
        if f["filterType"] == "LOT_SIZE":
            step, min_qty = float(f["stepSize"]), float(f["minQty"])
    return info["baseAsset"], info["quoteAsset"], step, min_qty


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


# ---------- position + PnL rebuilt from trade history (no state file) ----------
def read_state(base):
    """Return (position or None, realized PnL today in quote, time of last trade in ms).

    position = {"entry": avg buy price, "qty": quantity received after fees}
    Only quantity bought by this bot counts as the position, so any starting
    testnet balance is ignored.
    """
    trades = signed("GET", "/api/v3/myTrades", {"symbol": SYMBOL, "limit": 500})
    groups = {}
    for t in trades:
        g = groups.setdefault(t["orderId"], {"buy": t["isBuyer"], "qty": 0.0, "quote": 0.0,
                                             "fee_base": 0.0, "time": 0})
        g["qty"] += float(t["qty"])
        g["quote"] += float(t["quoteQty"])
        if t.get("commissionAsset") == base:
            g["fee_base"] += float(t["commission"])
        g["time"] = max(g["time"], int(t["time"]))
    today0 = int(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
                 .timestamp() * 1000)
    pos, buy_avg, day_pnl, last_time = None, None, 0.0, 0
    for g in sorted(groups.values(), key=lambda x: x["time"]):
        avg = g["quote"] / g["qty"] if g["qty"] else 0.0
        if g["buy"]:
            buy_avg = avg
            pos = {"entry": avg, "qty": g["qty"] - g["fee_base"]}
        else:
            if buy_avg is not None and g["time"] >= today0:
                day_pnl += (avg - buy_avg) * g["qty"]
            pos = None
        last_time = g["time"]
    return pos, day_pnl, last_time


# ---------- orders ----------
def do_buy(sc):
    o = signed("POST", "/api/v3/order",
               {"symbol": SYMBOL, "side": "BUY", "type": "MARKET",
                "quoteOrderQty": f"{ORDER_USDT:.2f}"})
    q = float(o["executedQty"])
    avg = float(o["cummulativeQuoteQty"]) / q if q else 0.0
    log.info("BUY %.6f @ %.4f (score %s)", q, avg, sc)


def do_sell(base, step, min_qty, pos, reason):
    qty = round_step(min(pos["qty"], free_balance(base)), step)
    if float(qty) < min_qty:
        log.warning("nothing to sell (qty %s below minimum %s)", qty, min_qty)
        return
    o = signed("POST", "/api/v3/order",
               {"symbol": SYMBOL, "side": "SELL", "type": "MARKET", "quantity": qty})
    q = float(o["executedQty"])
    avg = float(o["cummulativeQuoteQty"]) / q if q else 0.0
    log.info("SELL %s @ %.4f (%s) | pnl %.2f", qty, avg, reason, (avg - pos["entry"]) * q)


# ---------- one pass ----------
def run_once(base, quote, step, min_qty):
    price = float(public(DATA, "/api/v3/ticker/price", {"symbol": SYMBOL})["price"])
    pos, day_pnl, last_trade_ms = read_state(base)

    # 1) stop-loss / take-profit
    if pos:
        chg = (price / pos["entry"] - 1) * 100
        if chg <= -STOP_LOSS_PCT:
            do_sell(base, step, min_qty, pos, f"stop-loss {chg:.2f}%")
            return
        if chg >= TAKE_PROFIT_PCT:
            do_sell(base, step, min_qty, pos, f"take-profit {chg:.2f}%")
            return

    # 2) score signal on the last CLOSED candle
    k = public(DATA, "/api/v3/klines", {"symbol": SYMBOL, "interval": INTERVAL, "limit": 300})[:-1]
    res = score([float(x[4]) for x in k]) if k else None
    if not res:
        log.info("not enough candles yet")
        return
    sc, r = res
    log.info("price %.4f | RSI %.1f | score %+d | %s | today pnl %.2f", price, r, sc,
             f"IN position (entry {pos['entry']:.2f})" if pos else "flat", day_pnl)

    if pos and sc <= EXIT_SCORE:
        do_sell(base, step, min_qty, pos, f"score {sc}")
    elif not pos and sc >= BUY_SCORE:
        if day_pnl <= -MAX_DAILY_LOSS_USDT:
            log.warning("daily loss limit reached (%.2f) - no new buys today", day_pnl)
        elif last_trade_ms > k[-1][6]:
            log.info("traded during this candle already - waiting for the next close")
        elif free_balance(quote) < ORDER_USDT:
            log.warning("not enough %s balance", quote)
        else:
            do_buy(sc)


def main():
    if not API_KEY or not API_SECRET:
        raise SystemExit("Set BINANCE_TESTNET_KEY and BINANCE_TESTNET_SECRET first.")
    base, quote, step, min_qty = symbol_info()
    log.info("TESTNET | %s %s | order %s %s | buy>=%s exit<=%s | SL %s%% TP %s%% | daily loss limit %s",
             SYMBOL, INTERVAL, ORDER_USDT, quote, BUY_SCORE, EXIT_SCORE,
             STOP_LOSS_PCT, TAKE_PROFIT_PCT, MAX_DAILY_LOSS_USDT)
    if not LOOP:
        run_once(base, quote, step, min_qty)  # errors fail the run, so GitHub shows a red X
        return
    while True:
        try:
            run_once(base, quote, step, min_qty)
        except Exception as e:
            log.error("loop error: %s", e)
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()
