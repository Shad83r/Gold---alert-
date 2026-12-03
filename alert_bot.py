"""
XAUUSD Liquidity Sweep + FVG  ->  TELEGRAM ALERT BOT
====================================================
Cloud pe chalta hai (GitHub Actions), PC/VPS ki zaroorat nahi. Order nahi lagata:
setup milne pe Telegram pe message bhejta hai, tum MT5 mobile app se trade lagate ho.

Har run (5 min me ek baar) ye karta hai:
  1. Gold ke 5-min candles laata hai (Twelve Data key ho to wo, warna Yahoo).
  2. Pichle kuch candles me liquidity SWEEP dhundta hai (PDH/PDL, Asian H/L, swing/equal H/L).
  3. Sweep ke baad bana displacement FVG dhundta hai (unmitigated) -> LIMIT entry FVG ke andar.
  4. Naya setup mile to Telegram alert (entry, SL, TP, lot, kab tak valid).
  5. Pehle bheje alerts ko track karta hai: TP / SL / expire / cancel -> result message + running stats.
  6. Roz ek "bot zinda hai" message.

Alert-only hai. Isliye strategy ka forward-test free me ho jata hai.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import numpy as np

# ============================ CONFIG ============================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TWELVEDATA_KEY = os.getenv("TWELVEDATA_KEY", "")     # optional, spot XAU/USD ke liye behtar
YAHOO_SYMBOLS = ["XAUUSD=X", "GC=F"]                 # GC=F futures hai: spot se price alag hota hai
STATE_FILE = "alert_state.json"

# Account / lot (alert me lot aur risk dikhane ke liye)
ACCOUNT_USD = 50.0
RISK_PCT = 3.0               # target risk per trade (% of account)
MAX_RISK_PCT = 6.0           # isse upar ho to alert pe warning (min lot ki wajah se)
MIN_LOT = 0.01
LOT_STEP = 0.01
CONTRACT_OZ = 100            # 1 lot = 100 oz (standard). Cent/micro account me apne broker ka dekho
RR = 2.0

# Sessions: UTC hours (start, end). IST = UTC + 5:30
SESSIONS_UTC = [(7, 11), (12, 17)]
ASIAN_RANGE_UTC = (0, 7)
DAY_ROLL_UTC = 22            # gold ka trading day lagbhag 22:00 UTC pe badalta hai
FRIDAY_NO_NEW_UTC = 16       # Friday is hour ke baad naya alert nahi
NEWS_TIMES_UTC = []          # jaise "2026-12-05 13:30"; us time ke aas-paas alert nahi
NEWS_BEFORE_MIN = 30
NEWS_AFTER_MIN = 20
MAX_ALERTS_PER_DAY = 4

# Liquidity / sweep
SWING_N = 3
EQ_TOL_ATR = 0.15
MIN_SWEEP_ATR = 0.10
MAX_SWEEP_ATR = 2.5
WICK_RATIO = 0.40
SL_BUFFER_ATR = 0.20
MIN_SL_ATR = 0.8
MAX_SL_ATR = 2.5
ATR_PERIOD = 14
TREND_FILTER = True          # H1 EMA50 ke direction me hi alert

# FVG
FVG_MIN_ATR = 0.15
FVG_MAX_ATR = 2.0
FVG_MIN_BODY = 0.55
FVG_ENTRY = 0.5              # 0 near edge, 0.5 midpoint, 1 far edge
FVG_WAIT_BARS = 12           # sweep ke baad itne M5 bars tak FVG chalega
ORDER_EXPIRY_BARS = 12       # limit entry itne M5 bars tak valid
RECENT_BARS = 2              # FVG itna taaza ho (late cron runs ke liye thoda margin)
MAX_HOLD_MIN = 240           # tracker: fill ke baad itne minute me result nahi to band maano
HEARTBEAT = True
# ================================================================

IST = timezone(timedelta(hours=5, minutes=30))
LEVEL_PRIO = {"PDH": 4, "PDL": 4, "AsiaH": 3, "AsiaL": 3, "EQH": 2, "EQL": 2, "SwingH": 1, "SwingL": 1}


# ------------------------- data -------------------------
def _http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


def fetch_yahoo(sym):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(sym)
           + "?interval=5m&range=5d&includePrePost=false")
    r = _http_json(url)["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    rows = [(int(t), o, h, l, c) for t, o, h, l, c in
            zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]) if None not in (o, h, l, c)]
    return rows


def fetch_twelvedata():
    url = ("https://api.twelvedata.com/time_series?symbol=XAU/USD&interval=5min&outputsize=1500"
           "&timezone=UTC&apikey=" + urllib.parse.quote(TWELVEDATA_KEY))
    d = _http_json(url)
    if "values" not in d:
        raise RuntimeError(f"twelvedata: {d.get('message', d)}")
    rows = []
    for v in reversed(d["values"]):                      # newest-first aata hai
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        rows.append((int(t.timestamp()), float(v["open"]), float(v["high"]),
                     float(v["low"]), float(v["close"])))
    return rows


def fetch_rows():
    """(rows, source_name). Pehle Twelve Data (key ho to), phir Yahoo symbols."""
    errs = []
    if TWELVEDATA_KEY:
        try:
            return fetch_twelvedata(), "TwelveData XAU/USD"
        except Exception as e:
            errs.append(f"twelvedata: {e}")
    for sym in YAHOO_SYMBOLS:
        try:
            rows = fetch_yahoo(sym)
            if len(rows) > 100:
                return rows, f"Yahoo {sym}"
            errs.append(f"{sym}: kam data ({len(rows)})")
        except Exception as e:
            errs.append(f"{sym}: {e}")
    raise RuntimeError("; ".join(errs))


def prepare(rows, now):
    """rows -> arrays; abhi ban rahi (forming) candle hata do."""
    rows = sorted(set(rows))
    if rows and rows[-1][0] + 300 > now:
        rows = rows[:-1]
    a = np.array(rows, dtype=float)
    return dict(t=a[:, 0].astype(np.int64), o=a[:, 1], h=a[:, 2], l=a[:, 3], c=a[:, 4])


def resample(b, sec):
    """M5 -> bada timeframe; sirf poori ban chuki candles."""
    t, o, h, l, c = b["t"], b["o"], b["h"], b["l"], b["c"]
    end = int(t[-1]) + 300
    keys = t // sec * sec
    res, i, n = [], 0, len(t)
    while i < n:
        j = i
        while j + 1 < n and keys[j + 1] == keys[i]:
            j += 1
        if keys[i] + sec <= end:
            res.append((keys[i], o[i], h[i:j + 1].max(), l[i:j + 1].min(), c[j]))
        i = j + 1
    a = np.array(res, dtype=float)
    return dict(t=a[:, 0].astype(np.int64), o=a[:, 1], h=a[:, 2], l=a[:, 3], c=a[:, 4])


# ------------------------- indicators / liquidity -------------------------
def atr_at(b, idx, period=ATR_PERIOD):
    lo = max(1, idx - period + 1)
    h, l, pc = b["h"][lo:idx + 1], b["l"][lo:idx + 1], b["c"][lo - 1:idx]
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    return float(tr.mean())


def trend_asof(h1, end):
    k = int(np.searchsorted(h1["t"] + 3600, end, side="right"))
    c = h1["c"][:k]
    if len(c) < 10:
        return None
    kk, ema = 2 / 51, c[0]
    for x in c[1:]:
        ema = x * kk + ema * (1 - kk)
    return "up" if c[-1] > ema else "down"


def levels_asof(m5, m15, s, a):
    """Bar s ke close tak jo liquidity levels maloom the."""
    end = int(m5["t"][s]) + 300
    k = int(np.searchsorted(m15["t"] + 900, end, side="right"))
    if k < 2 * SWING_N + 2:
        return []
    h, l, t = m15["h"][:k], m15["l"][:k], m15["t"][:k]
    sh, sl_ = [], []
    for i in range(SWING_N, k - SWING_N):
        if h[i] == h[i - SWING_N:i + SWING_N + 1].max():
            sh.append((float(h[i]), int(t[i])))
        if l[i] == l[i - SWING_N:i + SWING_N + 1].min():
            sl_.append((float(l[i]), int(t[i])))

    tol = EQ_TOL_ATR * a
    levels = []
    for p, ts in sh:
        eq = sum(1 for q, _ in sh if abs(q - p) <= tol) >= 2
        levels.append(dict(price=p, kind="high", time=ts, label="EQH" if eq else "SwingH"))
    for p, ts in sl_:
        eq = sum(1 for q, _ in sl_ if abs(q - p) <= tol) >= 2
        levels.append(dict(price=p, kind="low", time=ts, label="EQL" if eq else "SwingL"))

    roll = DAY_ROLL_UTC * 3600
    day0 = (end - roll) // 86400 * 86400 + roll
    prev = (t >= day0 - 86400) & (t < day0)
    if prev.any():
        levels.append(dict(price=float(h[prev].max()), kind="high", time=int(day0), label="PDH"))
        levels.append(dict(price=float(l[prev].min()), kind="low", time=int(day0), label="PDL"))

    cal0 = end // 86400 * 86400
    a0, a1 = cal0 + ASIAN_RANGE_UTC[0] * 3600, cal0 + ASIAN_RANGE_UTC[1] * 3600
    if end >= a1:
        asia = (t >= a0) & (t < a1)
        if asia.any():
            levels.append(dict(price=float(h[asia].max()), kind="high", time=int(a1), label="AsiaH"))
            levels.append(dict(price=float(l[asia].min()), kind="low", time=int(a1), label="AsiaL"))
    return levels


def level_unswept(lv, m5, s):
    i0 = int(np.searchsorted(m5["t"], lv["time"], side="right"))
    if i0 >= s:
        return True
    if lv["kind"] == "high":
        return float(m5["h"][i0:s].max()) <= lv["price"]
    return float(m5["l"][i0:s].min()) >= lv["price"]


def sweep_at(m5, m15, h1, s, used):
    """Bar s sweep candle hai? Best (sabse gehra) sweep return karta hai."""
    a = atr_at(m5, s)
    o, h, l, c = (float(m5[k][s]) for k in "ohlc")
    rng = h - l
    if rng <= 0:
        return None
    trend = trend_asof(h1, int(m5["t"][s]) + 300) if TREND_FILTER else None
    best = None
    for lv in levels_asof(m5, m15, s, a):
        key = f"{lv['label']}|{lv['price']:.2f}"
        if key in used or not level_unswept(lv, m5, s):
            continue
        if lv["kind"] == "high":
            depth = h - lv["price"]
            ok = (MIN_SWEEP_ATR * a <= depth <= MAX_SWEEP_ATR * a and c < lv["price"] and c < o
                  and (h - max(o, c)) / rng >= WICK_RATIO)
            if not ok or trend == "up":
                continue
            cand = dict(side="SELL", extreme=h)
        else:
            depth = lv["price"] - l
            ok = (MIN_SWEEP_ATR * a <= depth <= MAX_SWEEP_ATR * a and c > lv["price"] and c > o
                  and (min(o, c) - l) / rng >= WICK_RATIO)
            if not ok or trend == "down":
                continue
            cand = dict(side="BUY", extreme=l)
        cand.update(level=lv, key=key, depth=depth, s=s)
        if (best is None or depth > best["depth"] + 1e-9
                or (abs(depth - best["depth"]) <= 1e-9
                    and LEVEL_PRIO[lv["label"]] > LEVEL_PRIO[best["level"]["label"]])):
            best = cand                              # barabar depth pe PDH/PDL > Asia > EQ > Swing
    return best


def find_fvgs(m5, s, side, a):
    """Sweep bar s ke baad bane displacement FVGs, newest pehle. c2 index > s, sirf closed bars."""
    out, n = [], len(m5["t"])
    for i in range(n - 2, s, -1):                    # c1=i-1, c2=i, c3=i+1 <= n-1
        o2, h2, l2, c2 = (float(m5[k][i]) for k in "ohlc")
        if side == "BUY":
            lo, hi = float(m5["h"][i - 1]), float(m5["l"][i + 1])
            if c2 <= o2:
                continue
        else:
            lo, hi = float(m5["h"][i + 1]), float(m5["l"][i - 1])
            if c2 >= o2:
                continue
        size = hi - lo
        if size <= 0 or not (FVG_MIN_ATR * a <= size <= FVG_MAX_ATR * a):
            continue
        rng = h2 - l2
        if rng <= 0 or abs(c2 - o2) / rng < FVG_MIN_BODY:
            continue
        entry = hi - FVG_ENTRY * size if side == "BUY" else lo + FVG_ENTRY * size
        if i + 2 < n:                                # c3 ke baad price entry tak aaya? to mitigated
            if side == "BUY" and float(m5["l"][i + 2:].min()) <= entry:
                continue
            if side == "SELL" and float(m5["h"][i + 2:].max()) >= entry:
                continue
        out.append(dict(lo=lo, hi=hi, size=size, entry=entry, i2=i, c3=i + 1))
    return out


# ------------------------- alert building -------------------------
def lot_info(dist):
    per_lot = CONTRACT_OZ * dist                      # 1 lot pe $ loss agar SL lage
    raw = ACCOUNT_USD * RISK_PCT / 100.0 / per_lot
    lots = max(MIN_LOT, np.floor(raw / LOT_STEP + 1e-9) * LOT_STEP)
    risk_usd = lots * per_lot
    return round(float(lots), 3), float(risk_usd), float(risk_usd / ACCOUNT_USD * 100.0)


def scan(m5, m15, h1, state, now):
    """Naye alerts (list of dict). Stateless: har run pichle candles dobara dekhta hai, state se dedupe."""
    n = len(m5["t"])
    if n < 80:
        return []
    used = set(state["used"])
    alerts = []
    a_now = atr_at(m5, n - 1)
    for s in range(max(60, n - 3 - FVG_WAIT_BARS - RECENT_BARS), n - 2):
        skey = f"S|{int(m5['t'][s])}"                 # ek sweep candle pe ek hi alert
        if skey in used:
            continue
        sig = sweep_at(m5, m15, h1, s, used)
        if not sig:
            continue
        side, ext = sig["side"], sig["extreme"]
        after = m5["c"][s + 1:]
        if (side == "SELL" and (after > ext).any()) or (side == "BUY" and (after < ext).any()):
            continue                                  # sweep ka extreme toot gaya
        for fvg in find_fvgs(m5, s, side, a_now):
            if fvg["c3"] < n - RECENT_BARS or fvg["c3"] - s > FVG_WAIT_BARS:
                continue
            entry = fvg["entry"]
            sl = ext + SL_BUFFER_ATR * a_now if side == "SELL" else ext - SL_BUFFER_ATR * a_now
            dist = abs(entry - sl)
            if (side == "SELL" and sl <= entry) or (side == "BUY" and sl >= entry):
                continue
            if not (MIN_SL_ATR * a_now <= dist <= MAX_SL_ATR * a_now):
                continue
            tp = entry - RR * dist if side == "SELL" else entry + RR * dist
            lots, risk_usd, risk_pct = lot_info(dist)
            t_c3 = int(m5["t"][fvg["c3"]])
            alert = dict(
                id=f"{sig['key']}|{side}|{t_c3}", side=side, level=sig["level"]["label"],
                level_price=sig["level"]["price"], extreme=ext, entry=entry, sl=sl, tp=tp, dist=dist,
                fvg_lo=fvg["lo"], fvg_hi=fvg["hi"], lots=lots, risk_usd=risk_usd, risk_pct=risk_pct,
                t_c3=t_c3, valid_until=t_c3 + 300 + ORDER_EXPIRY_BARS * 300,
                price_now=float(m5["c"][-1]), key=sig["key"], skey=skey,
            )
            alerts.append(alert)
            used.add(sig["key"])
            used.add(skey)
            break
    return alerts


def fmt_ist(ts):
    return datetime.fromtimestamp(ts, tz=IST).strftime("%H:%M")


def alert_text(al, src):
    arrow = "🟢 BUY LIMIT" if al["side"] == "BUY" else "🔴 SELL LIMIT"
    warn = ""
    if al["risk_pct"] > MAX_RISK_PCT:
        warn = (f"\n⚠️ Risk {al['risk_pct']:.1f}% (cap {MAX_RISK_PCT:.0f}%) se upar. "
                f"Real account pe skip karo, demo/practice ke liye hi.")
    fut = "\n⚠️ Futures price hai (spot se alag). Entry/SL ko broker ke XAUUSD price ke hisab se shift karo." \
        if "GC=F" in src else ""
    return (
        f"{arrow} XAUUSD\n"
        f"Setup: {al['level']} {al['level_price']:.2f} sweep + FVG {al['fvg_lo']:.2f}-{al['fvg_hi']:.2f}\n"
        f"Entry: {al['entry']:.2f}\n"
        f"SL: {al['sl']:.2f}  ({al['dist']:.2f} door)\n"
        f"TP: {al['tp']:.2f}  (RR 1:{RR:g})\n"
        f"Lot: {al['lots']:.2f} -> risk ${al['risk_usd']:.2f} ({al['risk_pct']:.1f}% of ${ACCOUNT_USD:.0f})"
        f"{warn}\n"
        f"Price abhi: {al['price_now']:.2f}\n"
        f"Valid: {fmt_ist(al['valid_until'])} IST tak. Entry touch na ho to order cancel kar do.\n"
        f"Trade me: 1R pe SL entry pe, {MAX_HOLD_MIN // 60} ghante baad band.\n"
        f"Data: {src}{fut}"
    )


# ------------------------- tracking -------------------------
def simulate(al, m5):
    """Alert ka result. Return (status, R) ya None (abhi chal raha). Conservative: ek hi candle me SL aur TP dono -> SL."""
    t, o, h, l, c = (m5[k] for k in "tohlc")
    side, entry, sl, tp = al["side"], al["entry"], al["sl"], al["tp"]
    risk = abs(entry - sl)
    i0 = int(np.searchsorted(t, al["t_c3"], side="right"))
    filled_t = None
    for i in range(i0, len(t)):
        ti = int(t[i])
        if filled_t is None:
            if ti >= al["valid_until"]:
                return "EXPIRED", 0.0
            hit = l[i] <= entry if side == "BUY" else h[i] >= entry
            if hit:
                filled_t = ti
                sl_hit = l[i] <= sl if side == "BUY" else h[i] >= sl
                if sl_hit:
                    return "SL", -1.0
                continue
            if (side == "BUY" and c[i] < al["extreme"]) or (side == "SELL" and c[i] > al["extreme"]):
                return "CANCEL", 0.0
        else:
            sl_hit = l[i] <= sl if side == "BUY" else h[i] >= sl
            tp_hit = h[i] >= tp if side == "BUY" else l[i] <= tp
            if sl_hit:
                return "SL", -1.0
            if tp_hit:
                return "TP", float(RR)
            if ti - filled_t >= MAX_HOLD_MIN * 60:
                r = ((c[i] - entry) if side == "BUY" else (entry - c[i])) / risk
                return "TIMEOUT", float(r)
    return None


def result_text(al, status, r, st):
    head = {"TP": "✅ TP hit", "SL": "❌ SL hit", "EXPIRED": "⌛ Expire (entry touch nahi hui)",
            "CANCEL": "🚫 Cancel (sweep ka level toot gaya)", "TIMEOUT": "⏱ Time-stop"}[status]
    line = f"{head}: {al['side']} {al['entry']:.2f}"
    if status in ("TP", "SL", "TIMEOUT"):
        line += f" ({r:+.2f}R)"
    return line + "\n" + stats_text(st)


def stats_text(st):
    s = st["stats"]
    return (f"Stats: {s['tp']}W {s['sl']}L {s['timeout']}T | {s['expired']} expire, {s['cancel']} cancel "
            f"| total {s['r']:+.1f}R")


def track(state, m5, send):
    keep = []
    for al in state["open"]:
        res = simulate(al, m5)
        if res is None:
            keep.append(al)
            continue
        status, r = res
        key = {"TP": "tp", "SL": "sl", "EXPIRED": "expired", "CANCEL": "cancel", "TIMEOUT": "timeout"}[status]
        state["stats"][key] += 1
        state["stats"]["r"] = round(state["stats"]["r"] + r, 2)
        send(result_text(al, status, r, state))
    state["open"] = keep


# ------------------------- filters / state / telegram -------------------------
def new_state():
    return dict(used={}, alerted=[], open=[], hb="", fails=0, day="", day_alerts=0,
                stats=dict(tp=0, sl=0, timeout=0, expired=0, cancel=0, r=0.0))


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        base = new_state()
        base.update(st)
        return base
    except Exception:
        return new_state()


def save_state(state):
    s = json.dumps(state, indent=1, sort_keys=True)
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            if f.read() == s:
                return
    except Exception:
        pass
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(s)


def in_session(now):
    h = datetime.fromtimestamp(now, tz=timezone.utc).hour
    return any(a <= h < b for a, b in SESSIONS_UTC)


def blocked_reason(now):
    d = datetime.fromtimestamp(now, tz=timezone.utc)
    if d.weekday() >= 5:
        return "weekend"
    if d.weekday() == 4 and d.hour >= FRIDAY_NO_NEW_UTC:
        return "Friday cutoff"
    for s in NEWS_TIMES_UTC:
        try:
            t = datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if t - NEWS_BEFORE_MIN * 60 <= now <= t + NEWS_AFTER_MIN * 60:
            return "news window"
    return None


def send_telegram(text):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        print("[TELEGRAM keys nahi hain, print kar raha hu]\n" + text + "\n")
        return
    data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode()
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20).read()
    except Exception as e:
        print("Telegram send fail:", e)


# ------------------------- main -------------------------
def run(now=None, rows_src=None, send=None):
    now = int(now or time.time())
    send = send or send_telegram
    state = load_state()
    try:
        rows, src = rows_src if rows_src else fetch_rows()
        m5 = prepare(rows, now)
        if len(m5["t"]) < 120:
            raise RuntimeError(f"data kam: {len(m5['t'])} candles")
        if now - int(m5["t"][-1]) > 1800 and blocked_reason(now) is None:
            raise RuntimeError("data purana hai (market band ya feed atka)")
        state["fails"] = 0
    except Exception as e:
        state["fails"] += 1
        print("DATA ERROR:", e)
        if state["fails"] == 6:                       # ~30 min lagatar fail
            send(f"⚠️ Gold data nahi aa raha (6 run lagatar fail): {e}")
        save_state(state)
        return state

    m15, h1 = resample(m5, 900), resample(m5, 3600)

    track(state, m5, send)                             # purane alerts ka result

    today = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
    if state["day"] != today:
        state["day"], state["day_alerts"] = today, 0
    state["used"] = {k: v for k, v in state["used"].items() if now - v < 3 * 86400}

    if HEARTBEAT and state["hb"] != today and in_session(now) and blocked_reason(now) != "weekend":
        state["hb"] = today
        send(f"✅ Bot zinda hai | XAUUSD {m5['c'][-1]:.2f} ({src})\n{stats_text(state)}")

    if in_session(now) and not blocked_reason(now):
        for al in scan(m5, m15, h1, dict(state, used=list(state["used"])), now):
            if al["id"] in state["alerted"] or state["day_alerts"] >= MAX_ALERTS_PER_DAY:
                continue
            send(alert_text(al, src))
            state["alerted"] = (state["alerted"] + [al["id"]])[-50:]
            state["used"][al["key"]] = now
            state["used"][al["skey"]] = now
            state["day_alerts"] += 1
            state["open"].append(al)

    save_state(state)
    return state


if __name__ == "__main__":
    if "--test" in sys.argv:
        send_telegram("🔔 Test: gold alert bot ka Telegram connection chal raha hai.")
    else:
        run()
