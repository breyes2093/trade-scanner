"""
Brandon's Breakout Scanner
Watches the most traded US stocks over $5 and sends a phone alert (ntfy app)
when a stock breaks out of a flat area ("the ball bouncing up").

It NEVER places trades. It only alerts you. You do the buying yourself.

Ways to run:
  python scanner.py --loop      PC mode: checks every minute, 9:25am to 4:05pm ET, all day every weekday
  python scanner.py --once      run one check right now
  python scanner.py --backup    one check, but only if the PC is off
  python scanner.py --cloud     cloud mode: stays on for hours, scans every minute while the PC is off
  python scanner.py --test      sends a test alert to your phone
"""

import os
import sys
import time
import json
import math
import datetime as dt
from zoneinfo import ZoneInfo

import requests
import pandas as pd
import yfinance as yf
import logging
logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # hide harmless "failed download" noise

# ===================== YOUR SETTINGS (change these anytime) =====================
MAX_LOSS = 10.00        # most you're okay losing on one trade, in dollars
ACCOUNT_SIZE = 100.00   # most to spend on one trade (so you can hold a few different stocks)
MIN_PRICE = 5.00        # skip penny stocks under this price
REWARD_TO_RISK = 2.25   # target = 2.25 times your risk
UNIVERSE_SIZE = 500     # how many of the most traded stocks to watch
SKIP_TICKERS = set()    # stocks you never want alerts for, e.g. {"PCG"}
MIN_MOVE = 0.0035       # skip slow stocks: candles must move at least 0.35% on average
# ===============================================================================

# Breakout rules (the "ball bouncing" pattern on 5 minute candles)
ZONE_BARS = 8           # flat area = last 8 candles (40 minutes)
MAX_ZONE_RANGE = 0.015  # flat means the area is no taller than 1.5% of the price
VOLUME_BOOST = 2.0      # breakout candle has 2x the normal buying volume (stronger signals only)
MAX_CHASE = 0.01        # skip if it already ran more than 1% above the flat area
EARLIEST = dt.time(9, 45)   # no alerts in the first 15 minutes (too jumpy)
LATEST = dt.time(15, 30)    # no alerts after 3:30pm (not enough time to hit target)
SPY_MAX_DROP = 0.005        # no alerts when the whole market (SPY) is down more than 0.5% today
MAX_ALERTS_PER_CHECK = 3    # only send the best few at a time

ET = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(HERE, "scanner_log.txt")
NTFY = "https://ntfy.sh"

FALLBACK_TICKERS = """
AAPL MSFT NVDA AMZN GOOGL GOOG META TSLA AMD INTC F SOFI PLTR NIO BAC T PFE AAL CCL UBER
SNAP RIVN LCID WBD XOM CSCO KO C WFC JPM VZ MU HOOD MARA RIOT COIN SHOP PYPL DIS NFLX
BABA JD PDD GM UAL DAL KMI CMCSA ORCL QCOM AVGO TSM ARM SMCI DELL HPE HPQ MRVL ON WOLF
LUMN SIRI KVUE KHC MO PM CVX OXY DVN HAL SLB APA BP SHEL VALE BBD ITUB PBR NU GRAB
AFRM UPST DKNG RBLX ABNB DASH LYFT CHPT PLUG FCEL RUN ENPH FSLR SEDG BE QS JOBY ACHR
SPY QQQ IWM TQQQ SQQQ SOXL SOXS TNA TZA UVXY XLF XLE XLK GDX GDXJ SLV GLD USO KRE ARKK
CLSK BITF HUT IREN CIFR WULF MSTR SOUN BBAI IONQ RGTI QBTS AI PATH U SNOW NET CRWD PANW
ZS OKTA DDOG MDB TEAM NOW CRM ADBE INTU WDAY ROKU PINS SPOT TTD ETSY EBAY W CHWY CVNA
WMT TGT COST HD LOW NKE SBUX MCD CMG LULU GPS ANF AEO M KSS JWN BBY DG DLTR
KR WBA CVS UNH HUM CI ELV MRK ABBV LLY BMY GILD AMGN MRNA BNTX NVAX TEVA VTRS JNJ ABT
MDT BSX ISRG DXCM HOLX BA LMT RTX NOC GE GEV HON CAT DE MMM UPS FDX CSX UNP NSC
X CLF AA FCX NEM GOLD KGC AU HL CDE PAAS AG NUE STLD MOS CF NTR ADM
USB PNC TFC KEY RF HBAN FITB CFG ZION MTB SCHW MS GS BK STT AXP COF SYF ALLY DFS V MA
"""


def now_et():
    return dt.datetime.now(ET)


def log(msg):
    line = f"{now_et():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def get_topic():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        path = os.path.join(HERE, "topic.txt")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                topic = f.read().strip()
    if not topic:
        log("ERROR: no alert topic. Put your ntfy topic name in topic.txt")
        sys.exit(1)
    return topic


def in_window(t=None):
    """True from 9:25am to 4:05pm ET, Monday to Friday."""
    t = t or now_et()
    if t.weekday() >= 5:
        return False
    return dt.time(9, 25) <= t.time() <= dt.time(16, 5)


# ---------------------------- alerts (ntfy) ----------------------------

def _read(name):
    path = os.path.join(HERE, name)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    return ""


def telegram_token():
    raw = os.environ.get("TELEGRAM_TOKEN", "") or _read("telegram.txt") or ""
    return "".join(raw.split())  # drop any spaces or line breaks from copy/paste


_tg_chat = {"id": None}


def telegram_chat(token):
    """Your Telegram chat id. Found automatically after you message your bot once."""
    if _tg_chat["id"]:
        return _tg_chat["id"]
    chat = os.environ.get("TELEGRAM_CHAT", "").strip() or _read("telegram_chat.txt")
    if not chat:
        try:
            r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15).json()
            if not r.get("ok"):
                log(f"Telegram rejected the token: {r.get('description')}")
            for u in reversed(r.get("result", [])):
                msg = u.get("message") or u.get("edited_message") or {}
                if msg.get("chat", {}).get("id"):
                    chat = str(msg["chat"]["id"])
                    break
            if chat:
                try:
                    with open(os.path.join(HERE, "telegram_chat.txt"), "w", encoding="utf-8") as f:
                        f.write(chat)
                except Exception:
                    pass
        except Exception as e:
            log(f"Telegram lookup failed: {e}")
    _tg_chat["id"] = chat or None
    return _tg_chat["id"]


def send_telegram(title, message):
    token = telegram_token()
    if not token:
        return False
    chat = telegram_chat(token)
    if not chat:
        log("Telegram: send your bot any message first so it knows where to reach you.")
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": f"{title}\n{message}"}, timeout=15)
        if r.status_code == 200:
            return True
        log(f"Telegram said {r.status_code} {r.text[:120]}")
    except Exception as e:
        log(f"Telegram failed: {e}")
    return False


def send_ntfy(topic, title, message, priority, tags):
    for attempt in range(2):
        try:
            r = requests.post(
                f"{NTFY}/{topic}",
                data=message.encode("utf-8"),
                headers={"Title": title, "Priority": priority, "Tags": tags},
                timeout=15,
            )
            if r.status_code == 200:
                return True
            log(f"ntfy said {r.status_code} {r.text[:100]}")
        except Exception as e:
            log(f"ntfy failed: {e}")
        time.sleep(3)
    return False


def send(topic, title, message, priority="high", tags="chart_with_upwards_trend"):
    """Send an alert: Telegram first (no daily limit), ntfy as backup. Returns True if delivered."""
    if send_telegram(title, message):
        # quiet record so the PC and the cloud never send the same alert twice
        try:
            requests.post(f"{NTFY}/{topic}-log", data=b"sent", headers={"Title": title}, timeout=10)
        except Exception:
            pass
        return True
    if send_ntfy(topic, title, message, priority, tags):
        return True
    log(f"ALERT NOT DELIVERED ({title})")
    return False


def recent_messages(topic, since):
    """Read messages already posted to a topic (used to avoid duplicate alerts)."""
    try:
        r = requests.get(f"{NTFY}/{topic}/json", params={"poll": "1", "since": since}, timeout=15)
        out = []
        for line in r.text.splitlines():
            try:
                m = json.loads(line)
                if m.get("event") == "message":
                    out.append(m)
            except Exception:
                pass
        return out
    except Exception:
        return []


def already_alerted_today(topic):
    start = int(dt.datetime.combine(now_et().date(), dt.time(0, 0), ET).timestamp())
    tickers = set()
    for t in (topic, f"{topic}-log"):
        for m in recent_messages(t, str(start)):
            title = m.get("title", "")
            if title.endswith(" breakout"):
                tickers.add(title.split()[0])
    return tickers


def scanner_on_sent_today(topic):
    start = int(dt.datetime.combine(now_et().date(), dt.time(0, 0), ET).timestamp())
    return any(m.get("title") == "Scanner on"
               for t in (topic, f"{topic}-log") for m in recent_messages(t, str(start)))


HEARTBEAT_EVERY = 600   # seconds between "I'm alive" pings (ntfy free plan allows ~250 messages a day)


def heartbeat(topic):
    try:
        requests.post(f"{NTFY}/{topic}-pc", data=b"alive", timeout=10)
    except Exception:
        pass


def pc_is_running(topic):
    return len(recent_messages(f"{topic}-pc", "15m")) > 0


def cloud_is_running(topic):
    return len(recent_messages(f"{topic}-cloud", "15m")) > 0


# ---------------------------- stock list ----------------------------

_universe_cache = {"date": None, "tickers": []}


def get_universe():
    today = now_et().date()
    if _universe_cache["date"] == today and _universe_cache["tickers"]:
        return _universe_cache["tickers"]
    tickers = []
    try:
        from yfinance import EquityQuery as Q
        q = Q("and", [
            Q("eq", ["region", "us"]),
            Q("gt", ["intradayprice", MIN_PRICE]),
            Q("gt", ["avgdailyvol3m", 1_000_000]),
        ])
        for offset in range(0, UNIVERSE_SIZE, 250):
            res = yf.screen(q, offset=offset, size=min(250, UNIVERSE_SIZE - offset),
                            sortField="avgdailyvol3m", sortAsc=False)
            for row in res.get("quotes", []):
                sym = row.get("symbol")
                if sym and "." not in sym and "^" not in sym:
                    tickers.append(sym)
    except Exception as e:
        log(f"Stock list lookup failed ({e}), using backup list")
    if len(tickers) < 100:
        tickers = FALLBACK_TICKERS.split()
    tickers = list(dict.fromkeys(tickers))
    _universe_cache.update(date=today, tickers=tickers)
    log(f"Watching {len(tickers)} stocks today")
    return tickers


# ---------------------------- price data ----------------------------

def download(tickers):
    frames = {}
    for i in range(0, len(tickers), 100):
        chunk = tickers[i:i + 100]
        try:
            data = yf.download(chunk, period="2d", interval="5m", group_by="ticker",
                               threads=True, progress=False, auto_adjust=False, prepost=False)
        except Exception as e:
            log(f"Download failed for a batch: {e}")
            continue
        for t in chunk:
            try:
                df = data[t] if len(chunk) > 1 else data
                df = df.dropna(subset=["Open", "High", "Low", "Close"])
                if len(df):
                    frames[t] = df
            except Exception:
                pass
    return frames


# ---------------------------- the breakout check ----------------------------

REJECTS = {}


def _no(reason):
    REJECTS[reason] = REJECTS.get(reason, 0) + 1
    return None


def check(ticker, df):
    """Returns an alert dict if the stock just broke out of a flat area, else None."""
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df = df.tz_convert(ET)
    now = now_et()
    # only use finished candles
    df = df[df.index + pd.Timedelta(minutes=5) <= now]
    today = df[df.index.date == now.date()]
    if len(today) < ZONE_BARS + 1:
        return _no("not enough candles yet")

    bar = today.iloc[-1]                      # the newest finished candle
    zone = today.iloc[-(ZONE_BARS + 1):-1]    # the flat area before it
    before = df[df.index < zone.index[0]].tail(24)

    if not (EARLIEST <= bar.name.time() <= LATEST):                  # bad time of day
        return _no("bad time of day")
    today_open = float(today["Open"].iloc[0])
    yesterday = df[df.index.date < now.date()]
    prev_close = float(yesterday["Close"].iloc[-1]) if len(yesterday) else None

    zone_high = float(zone["High"].max())
    zone_low = float(zone["Low"].min())
    price = float(bar["Close"])

    if price < MIN_PRICE or ticker in SKIP_TICKERS:
        return _no("under $5 or skipped")
    if price <= today_open or (prev_close is not None and price <= prev_close):  # down for the day
        return _no("down for the day")
    recent = df.tail(24)
    avg_move = float(((recent["High"] - recent["Low"]) / recent["Close"]).mean())
    if avg_move < MIN_MOVE:                                          # too slow
        return _no("too slow")
    if (zone_high - zone_low) / zone_low > MAX_ZONE_RANGE:          # not flat enough
        return _no("no flat area")
    if not (price > zone_high and price > float(bar["Open"])):      # no green break above
        return _no("no breakout")
    avg_vol = float(zone["Volume"].mean())
    if avg_vol <= 0 or float(bar["Volume"]) < VOLUME_BOOST * avg_vol:  # not enough buying
        return _no("not enough volume")
    if price > zone_high * (1 + MAX_CHASE):                          # already ran too far
        return _no("ran too far")

    stop = round(zone_low - max(0.01, zone_low * 0.002), 2)
    risk = price - stop
    if risk <= 0:
        return None
    max_buy = round(price + max(0.01, 0.2 * risk), 2)
    risk_at_max = max_buy - stop
    target = round(max_buy + REWARD_TO_RISK * risk_at_max, 2)
    shares = min(math.floor(MAX_LOSS / risk_at_max), math.floor(ACCOUNT_SIZE / max_buy))
    if shares < 1:
        return _no("too expensive")
    return {
        "ticker": ticker, "price": round(price, 2), "max_buy": max_buy, "stop": stop,
        "target": target, "shares": shares, "max_loss": round(shares * risk_at_max, 2),
        "cost": round(shares * max_buy, 2), "time": f"{bar.name:%I:%M %p}",
        "strength": float(bar["Volume"]) / avg_vol,
    }


def alert_text(a):
    return (
        f"Broke out at ${a['price']:.2f} ({a['time']} candle)\n"
        f"Don't buy above: ${a['max_buy']:.2f}\n"
        f"Stop loss: ${a['stop']:.2f}\n"
        f"Target: ${a['target']:.2f}\n"
        f"Shares: {a['shares']} (costs about ${a['cost']:.2f})\n"
        f"Max loss: ${a['max_loss']:.2f}\n"
        f"Check the chart before you buy."
    )


def market_ok(frames):
    """False when the whole market (SPY) is down too much today."""
    df = frames.get("SPY")
    if df is None or df.empty:
        return True
    try:
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        df = df.tz_convert(ET)
        today = df[df.index.date == now_et().date()]
        yesterday = df[df.index.date < now_et().date()]
        if today.empty or yesterday.empty:
            return True
        change = float(today["Close"].iloc[-1]) / float(yesterday["Close"].iloc[-1]) - 1
        return change > -SPY_MAX_DROP
    except Exception:
        return True


def scan_once(topic, alerted):
    tickers = get_universe()
    if "SPY" not in tickers:
        tickers = tickers + ["SPY"]
    frames = download(tickers)
    if not market_ok(frames):
        log(f"Market (SPY) is down more than {SPY_MAX_DROP:.1%} today. Skipping alerts.")
        return
    picks = []
    REJECTS.clear()
    for t, df in frames.items():
        if t in alerted:
            continue
        try:
            a = check(t, df)
        except Exception:
            a = None
        if a:
            picks.append(a)
    picks.sort(key=lambda a: a["strength"], reverse=True)
    for a in picks[:MAX_ALERTS_PER_CHECK]:
        t = a["ticker"]
        if send(topic, f"{t} breakout", alert_text(a)):
            alerted.add(t)
        log(f"ALERT {t}: buy up to {a['max_buy']}, stop {a['stop']}, target {a['target']}, {a['shares']} shares")
    log(f"Checked {len(frames)} stocks, {len(picks)} setups, sent the best {min(len(picks), MAX_ALERTS_PER_CHECK)}")
    if REJECTS:
        log("  Skipped because: " + ", ".join(f"{k} {v}" for k, v in sorted(REJECTS.items(), key=lambda x: -x[1])))


# ---------------------------- modes ----------------------------

def run_loop():
    topic = get_topic()
    me = os.path.abspath(__file__)
    started_mtime = os.path.getmtime(me)
    log("Scanner started (PC mode). Leave this window open.")
    alerted, started_today, last_beat = set(), None, 0
    while True:
        t0 = time.time()
        try:
            if os.path.getmtime(me) != started_mtime:
                log("Scanner was updated, restarting with the new version...")
                os.execv(sys.executable, [sys.executable, me, "--loop"])
        except Exception as e:
            log(f"Restart failed: {e}")
        if in_window():
            if time.time() - last_beat >= HEARTBEAT_EVERY:
                heartbeat(topic)
                last_beat = time.time()
            today = now_et().date()
            if started_today != today:
                alerted = already_alerted_today(topic)
                if not scanner_on_sent_today(topic):
                    send(topic, "Scanner on", "Your PC is watching the market today.",
                         priority="low", tags="white_check_mark")
                started_today = today
            try:
                scan_once(topic, alerted)
            except Exception as e:
                log(f"Scan error: {e}")
            time.sleep(max(5, 60 - (time.time() - t0)))
        else:
            time.sleep(30)


def run_once(backup=False):
    topic = get_topic()
    if not in_window():
        log("Market window closed, nothing to do.")
        return
    if backup and pc_is_running(topic):
        log("PC is running, backup not needed.")
        return
    alerted = already_alerted_today(topic)
    scan_once(topic, alerted)


def run_cloud():
    """Cloud backup: stays on for hours, scans every minute whenever the PC is off."""
    topic = get_topic()
    if cloud_is_running(topic):
        log("Another cloud backup is already on. Exiting.")
        return
    start = time.time()
    last_beat = 0
    log("Cloud backup on.")
    while time.time() - start < 5.7 * 3600:
        t0 = time.time()
        now = now_et()
        if now.weekday() >= 5 or now.time() > dt.time(16, 5):
            log("Market window over. Exiting.")
            return
        if time.time() - last_beat >= HEARTBEAT_EVERY:
            try:
                requests.post(f"{NTFY}/{topic}-cloud", data=b"alive", timeout=10)
            except Exception:
                pass
            last_beat = time.time()
        if in_window() and not pc_is_running(topic):
            try:
                scan_once(topic, already_alerted_today(topic))
            except Exception as e:
                log(f"Scan error: {e}")
        time.sleep(max(5, 60 - (time.time() - t0)))
    log("Time limit reached. The next scheduled backup takes over.")


def run_test():
    topic = get_topic()
    send(topic, "TEST breakout", alert_text({
        "ticker": "TEST", "price": 14.20, "max_buy": 14.35, "stop": 13.90, "target": 15.25,
        "shares": 13, "max_loss": 5.85, "cost": 186.55, "time": "10:45 AM"}).replace(
        "Check the chart", "This is only a test. Check the chart"))
    log("Test alert sent. Check your phone.")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--test" in args:
        run_test()
    elif "--loop" in args:
        run_loop()
    elif "--cloud" in args:
        run_cloud()
    else:
        run_once(backup="--backup" in args)
