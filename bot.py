"""Trader AI paper-trading bot for ALPACA PAPER accounts (fake money only).

Same score logic as the Trader AI web tool:
RSI(14) + MACD(12,26,9) + price vs SMA50 + SMA20 vs SMA50  ->  score -5..+5

Runs ONE pass per start (made for GitHub Actions, scheduled every few minutes).
It keeps no files: the open position and the account come from Alpaca itself.
Set LOOP=1 to run forever instead (for a server).

Long-only: buy when score >= BUY_SCORE, sell when score <= EXIT_SCORE.
Stop-loss / take-profit are checked on every pass. A daily loss limit blocks
new buys. After any trade, no new buy until the next candle has closed.
"""
import os, re, time, logging
from datetime import datetime, timedelta, timezone
import requests

# ---------- settings (override with environment variables) ----------
SYMBOL = os.getenv("SYMBOL", "BTC/USD")
INTERVAL_MIN = int(os.getenv("INTERVAL_MIN", "15"))          # 1..59 minutes
ORDER_USD = float(os.getenv("ORDER_USD", "50"))
BUY_SCORE = int(os.getenv("BUY_SCORE", "3"))
EXIT_SCORE = int(os.getenv("EXIT_SCORE", "-1"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "2"))
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "4"))
MAX_DAILY_LOSS_USD = float(os.getenv("MAX_DAILY_LOSS_USD", "20"))
LOOP = os.getenv("LOOP", "0") == "1"
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "30"))

API_KEY = os.getenv("ALPACA_KEY", "").strip()
API_SECRET = os.getenv("ALPACA_SECRET", "").strip()

# Fixed on purpose: this bot can never place real-money orders.
TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v1beta3/crypto/us"
POS_SYMBOL = SYMBOL.replace("/", "")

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


# ---------- Alpaca helpers ----------
def parse_ts(s):
    s = s.replace("Z", "+00:00")
    m = re.match(r"(.*\.\d{6})\d+(.*)", s)
    if m:
        s = m.group(1) + m.group(2)
    return datetime.fromisoformat(s)


def api(method, url, params=None, body=None, allow_404=False):
    r = requests.request(method, url, params=params, json=body, timeout=20,
                         headers={"APCA-API-KEY-ID": API_KEY, "APCA-API-SECRET-KEY": API_SECRET})
    if allow_404 and r.status_code == 404:
        return None
    if not r.ok:
        raise RuntimeError(f"{r.status_code} {r.text}")
    return r.json()


def closed_candles():
    """Closed candles (oldest first) as (start_time, close) pairs."""
    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=INTERVAL_MIN * 320)
    data = api("GET", f"{DATA}/bars", params={
        "symbols": SYMBOL, "timeframe": f"{INTERVAL_MIN}Min", "limit": 1000,
        "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "sort": "asc"})
    bars = (data.get("bars") or {}).get(SYMBOL) or []
    out = []
    for b in bars:
        t = parse_ts(b["t"])
        if t + timedelta(minutes=INTERVAL_MIN) <= now:
            out.append((t, float(b["c"])))
    return out


def get_position():
    p = api("GET", f"{TRADING}/positions/{POS_SYMBOL}", allow_404=True)
    if not p or float(p.get("market_value", 0)) < 1:   # ignore dust
        return None
    return {"entry": float(p["avg_entry_price"]), "price": float(p["current_price"]),
            "qty": float(p["qty"])}


def last_order_time():
    orders = api("GET", f"{TRADING}/orders",
                 params={"status": "all", "limit": 1, "direction": "desc", "symbols": SYMBOL})
    return parse_ts(orders[0]["submitted_at"]) if orders else None


def do_buy(sc):
    o = api("POST", f"{TRADING}/orders", body={
        "symbol": SYMBOL, "notional": f"{ORDER_USD:.2f}", "side": "buy",
        "type": "market", "time_in_force": "gtc"})
    log.info("BUY %s USD of %s (score %s) | order %s", f"{ORDER_USD:.2f}", SYMBOL, sc, o.get("id"))


def do_sell(pos, reason):
    o = api("DELETE", f"{TRADING}/positions/{POS_SYMBOL}")   # closes the whole position
    est = (pos["price"] - pos["entry"]) * pos["qty"]
    log.info("SELL %s %s (%s) | est. pnl %.2f USD | order %s", pos["qty"], SYMBOL, reason, est,
             (o or {}).get("id") if isinstance(o, dict) else "")


# ---------- one pass ----------
def run_once():
    acct = api("GET", f"{TRADING}/account")
    if acct.get("trading_blocked") or acct.get("account_blocked"):
        raise RuntimeError("Alpaca account is blocked for trading")
    day_pnl = float(acct["equity"]) - float(acct["last_equity"])
    pos = get_position()

    # 1) stop-loss / take-profit
    if pos:
        chg = (pos["price"] / pos["entry"] - 1) * 100
        if chg <= -STOP_LOSS_PCT:
            do_sell(pos, f"stop-loss {chg:.2f}%")
            return
        if chg >= TAKE_PROFIT_PCT:
            do_sell(pos, f"take-profit {chg:.2f}%")
            return

    # 2) score signal on the last CLOSED candle
    candles = closed_candles()
    res = score([c for _, c in candles]) if candles else None
    if not res:
        log.info("not enough candles yet (%d)", len(candles))
        return
    sc, r = res
    last_close_start = candles[-1][0]
    log.info("%s | close %.2f | RSI %.1f | score %+d | %s | equity change today %.2f USD",
             SYMBOL, candles[-1][1], r, sc,
             f"IN position (entry {pos['entry']:.2f})" if pos else "flat", day_pnl)

    if pos and sc <= EXIT_SCORE:
        do_sell(pos, f"score {sc}")
    elif not pos and sc >= BUY_SCORE:
        t = last_order_time()
        if day_pnl <= -MAX_DAILY_LOSS_USD:
            log.warning("daily loss limit reached (%.2f) - no new buys", day_pnl)
        elif t and t >= last_close_start + timedelta(minutes=INTERVAL_MIN):
            log.info("traded during this candle already - waiting for the next close")
        elif float(acct["cash"]) < ORDER_USD:
            log.warning("not enough cash")
        else:
            do_buy(sc)


def main():
    if not API_KEY or not API_SECRET:
        raise SystemExit("Set ALPACA_KEY and ALPACA_SECRET first.")
    log.info("ALPACA PAPER | %s %sMin | order %s USD | buy>=%s exit<=%s | SL %s%% TP %s%% | daily loss limit %s",
             SYMBOL, INTERVAL_MIN, ORDER_USD, BUY_SCORE, EXIT_SCORE,
             STOP_LOSS_PCT, TAKE_PROFIT_PCT, MAX_DAILY_LOSS_USD)
    if not LOOP:
        run_once()  # errors fail the run, so GitHub shows a red X
        return
    while True:
        try:
            run_once()
        except Exception as e:
            log.error("loop error: %s", e)
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()
