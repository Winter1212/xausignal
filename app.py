import os
import json
import math
import time
import calendar
import threading
import numpy as np
import requests
import pandas as pd
from flask import Flask, jsonify, request, Response

app = Flask(__name__)
from ea_control import register_ea_control
inject_ea_ui = register_ea_control(app)

# =====================================================================
#  SYNCED WITH "Gold Signal Terminal v4.0 — Trend + SMC/ICT + Flow + HTF EMA
#                                         + Market-Structure Breakout"
#
#  v4.0 changes (bot):
#   - Long-horizon market structure (MS_SWING pivots, BOS / CHoCH) ported
#     from the indicator (AlgoAlpha logic).
#   - SMC score is now 0-8: +1 when the market-structure direction agrees.
#   - FORCED vote now has all 9 votes (market-structure direction added).
#   - NEW trade type "BREAKOUT": enters on the BOS/CHoCH bar (or within
#     BK_VALID_BARS), needs HTF agreement + RSI + BK_MIN_SCORE, SL beyond
#     the broken level (clamped to Min/Max SL), normal TP1/TP2.
#   - Breakout can share the "only after Forced trade closes" lock.
#   - FORCED trade: optional fixed SL (FQ_FIXED_SL / FQ_SL_PTS), like the indicator.
#   - Breakout W/N stats, Telegram + dashboard support.
#   - ALL defaults re-aligned with the indicator inputs (RSI 80/40, HTF 2h,
#     gate score 3, FVG 1.5 ATR, TP = SL x RR instead of a fixed 23 pts, ...).
#   - NOT ported: optional lower-timeframe volume delta (indicator default OFF);
#     the bot keeps the tick-volume proxy.
#
#  Run gunicorn with ONE worker.
# =====================================================================


def _env_bool(name, default):
    return os.environ.get(name, str(default)).strip().lower() == "true"


def _env_int(name, default):
    return int(os.environ.get(name, default))


def _env_float(name, default):
    return float(os.environ.get(name, default))


# ---------------------- CONFIG (env vars, set these in Render) ----------------------
CAPITAL_API_KEY    = os.environ.get("CAPITAL_API_KEY", "")
CAPITAL_IDENTIFIER = os.environ.get("CAPITAL_IDENTIFIER", "")
CAPITAL_PASSWORD   = os.environ.get("CAPITAL_PASSWORD", "")
CAPITAL_BASE_URL   = os.environ.get("CAPITAL_BASE_URL", "https://demo-api-capital.backend-capital.com")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")
SYMBOL             = os.environ.get("SYMBOL", "GOLD")
TIMEFRAME          = os.environ.get("TIMEFRAME", "5min")

# Used for the session filters, day filter, month-end pause AND the daily
# guarantee (the indicator's "Session Timezone" and "Force-Entry Timezone"
# are both Asia/Phnom_Penh by default).
FORCE_TIMEZONE = os.environ.get("FORCE_TIMEZONE", "Asia/Phnom_Penh")

# ---------------------- TRADE METHODS (ON/OFF) ----------------------
ENABLE_TREND    = _env_bool("ENABLE_TREND", True)
ENABLE_SMC      = _env_bool("ENABLE_SMC",   _env_bool("USE_SMC_TRIGGER", True))
ENABLE_BREAKOUT = _env_bool("ENABLE_BREAKOUT", True)
ENABLE_FORCE    = _env_bool("ENABLE_FORCE", _env_bool("GUARANTEE_DAILY_TRADE", True))
# SMC only after the forced trade of the day has closed
SMC_AFTER_FORCE = _env_bool("SMC_AFTER_FORCE", True)
# Breakout uses the same lock (indicator: "BREAKOUT Also Waits For Forced Trade To Close")
BK_AFTER_FORCE  = _env_bool("BK_AFTER_FORCE", True)

# ---------------------- SESSION FILTERS ----------------------
DISABLE_WEEKEND_SIGNALS = _env_bool("DISABLE_WEEKEND_SIGNALS", True)

USE_TRADING_HOURS    = _env_bool("USE_TRADING_HOURS", True)
TRADING_START_HOUR   = _env_int("TRADING_START_HOUR", 7)
TRADING_START_MINUTE = _env_int("TRADING_START_MINUTE", 0)
TRADING_END_HOUR     = _env_int("TRADING_END_HOUR", 23)
TRADING_END_MINUTE   = _env_int("TRADING_END_MINUTE", 0)

USE_DAY_FILTER = _env_bool("USE_DAY_FILTER", True)
TRADE_MON = _env_bool("TRADE_MON", False)
TRADE_TUE = _env_bool("TRADE_TUE", True)
TRADE_WED = _env_bool("TRADE_WED", True)
TRADE_THU = _env_bool("TRADE_THU", True)
TRADE_FRI = _env_bool("TRADE_FRI", True)
TRADE_SAT = _env_bool("TRADE_SAT", False)
TRADE_SUN = _env_bool("TRADE_SUN", False)

_DAY_FLAGS_BY_WEEKDAY = {
    0: TRADE_MON, 1: TRADE_TUE, 2: TRADE_WED, 3: TRADE_THU,
    4: TRADE_FRI, 5: TRADE_SAT, 6: TRADE_SUN,
}
_DAY_LABEL_FLAGS = [
    ("Monday", TRADE_MON), ("Tuesday", TRADE_TUE), ("Wednesday", TRADE_WED),
    ("Thursday", TRADE_THU), ("Friday", TRADE_FRI), ("Saturday", TRADE_SAT),
    ("Sunday", TRADE_SUN),
]

USE_MONTH_END_PAUSE   = _env_bool("USE_MONTH_END_PAUSE", True)
MONTH_END_PAUSE_DAYS  = _env_int("MONTH_END_PAUSE_DAYS", 1)

# ---------------------- SIGNAL ENGINE ----------------------
FAST_LEN = _env_int("FAST_LEN", 30)
SLOW_LEN = _env_int("SLOW_LEN", 60)
USE_RSI  = _env_bool("USE_RSI", True)
RSI_LEN  = _env_int("RSI_LEN", 30)
RSI_OB   = _env_int("RSI_OB", 70)
RSI_OS   = _env_int("RSI_OS", 30)

ST_ATR_PERIOD   = _env_int("ST_ATR_PERIOD", 10)
ST_FACTOR       = _env_float("ST_FACTOR", 2.0)
ST_CONFIRM_BARS = _env_int("ST_CONFIRM_BARS", 2)

USE_HTF        = _env_bool("USE_HTF", True)
HTF_TIMEFRAME  = os.environ.get("HTF_TIMEFRAME", "1h")
HTF_ATR_PERIOD = _env_int("HTF_ATR_PERIOD", 4)
HTF_FACTOR     = _env_float("HTF_FACTOR", 8)

# ---------------------- HTF EMA TREND LINE ----------------------
USE_HTF_EMA       = _env_bool("USE_HTF_EMA", True)
HTF_EMA_TIMEFRAME = os.environ.get("HTF_EMA_TIMEFRAME", "4h")
HTF_EMA_LEN       = _env_int("HTF_EMA_LEN", 50)
EMA_SLOPE_REQ     = _env_bool("EMA_SLOPE_REQ", False)

# ---------------------- MARKET STRUCTURE BREAKOUT (v4) ----------------------
MS_SWING      = _env_int("MS_SWING", 25)                       # pivot bars left/right
_ms_conf      = os.environ.get("MS_CONF_TYPE", "Wicks").strip().lower()
MS_USE_WICKS  = _ms_conf in ("wicks", "wick")                  # "Candle Close" (default) or "Wicks"
USE_MS_SCORE  = _env_bool("USE_MS_SCORE", True)                # +1 SMC score when structure agrees
BK_ONLY_CHOCH = _env_bool("BK_ONLY_CHOCH", False)              # breakout trades: only CHoCH breaks
BK_VALID_BARS = _env_int("BK_VALID_BARS", 1)                   # breakout stays valid N bars (0 = signal bar only)
BK_MIN_SCORE  = _env_int("BK_MIN_SCORE", 2)                    # min SMC score (0-8) for a breakout trade

# ---------------------- SMC ----------------------
USE_SMC_GATE      = _env_bool("USE_SMC_GATE", True)
GATE_MIN_SCORE    = _env_int("GATE_MIN_SCORE", 2)
TRIG_MIN_SCORE    = _env_int("TRIG_MIN_SCORE", 2)
SWING_LEN         = _env_int("SWING_LEN", 4)
SWEEP_LOOKBACK    = _env_int("SWEEP_LOOKBACK", 4)
FVG_MIN_ATR       = _env_float("FVG_MIN_ATR", 0.3)
ZONE_MAX_AGE      = _env_int("ZONE_MAX_AGE", 35)
PD_LEN            = _env_int("PD_LEN", 40)
USE_STRUCTURE_SL  = _env_bool("USE_STRUCTURE_SL", True)
SL_BUFFER_PTS     = _env_float("SL_BUFFER_PTS", 2.0)

USE_TL_SCORE      = _env_bool("USE_TL_SCORE", True)    # +1 score: pivot trend line respected
USE_KZ_SCORE      = _env_bool("USE_KZ_SCORE", True)    # +1 score: London/NY killzone (NY time)

USE_FLOW          = _env_bool("USE_FLOW", True)
FLOW_LEN          = _env_int("FLOW_LEN", 15)
REQUIRE_VOL_SPIKE = _env_bool("REQUIRE_VOL_SPIKE", True)
VOL_MULT          = _env_float("VOL_MULT", 1.5)

# ---------------------- ENTRY TIMING ----------------------
USE_PULLBACK_ENTRY    = _env_bool("USE_PULLBACK_ENTRY", True)
PULLBACK_MAX_ATR      = _env_float("PULLBACK_MAX_ATR", 1.25)
PULLBACK_TIMEOUT_BARS = _env_int("PULLBACK_TIMEOUT_BARS", 4)
USE_EXTENSION_FILTER  = _env_bool("USE_EXTENSION_FILTER", True)
MAX_EXTENSION_ATR     = _env_float("MAX_EXTENSION_ATR", 2)

# ---------------------- DAILY TRADE GUARANTEE (FORCED method settings) ----------------------
FORCE_HOUR   = _env_int("FORCE_HOUR", 9)
FORCE_MINUTE = _env_int("FORCE_MINUTE", 0)
FORCE_REQUIRE_QUALITY_FILTERS = _env_bool("FORCE_REQUIRE_QUALITY_FILTERS", True)
FORCE_HARD_HOUR   = _env_int("FORCE_HARD_HOUR", 10)
FORCE_HARD_MINUTE = _env_int("FORCE_HARD_MINUTE", 0)
FORCE_SKIP_IF_NEVER_VALID = _env_bool("FORCE_SKIP_IF_NEVER_VALID", False)

# ---------------------- FORCED TRADE CONFIRMATION ----------------------
FC_EMA_ALIGN    = _env_bool("FC_EMA_ALIGN", True)     # Fast EMA vs Slow EMA agrees with the direction
FC_PRICE_SIDE   = _env_bool("FC_PRICE_SIDE", True)    # close on the correct side of the Fast EMA
FC_HTF          = _env_bool("FC_HTF", True)           # HTF Supertrend (+ HTF EMA) agrees
FC_ST_HOLD      = _env_bool("FC_ST_HOLD", True)       # Supertrend flip confirmed + agrees
FC_CANDLE       = _env_bool("FC_CANDLE", False)       # confirmation candle (close beyond prev close)
FC_PULLBACK     = _env_bool("FC_PULLBACK", False)     # price near Fast EMA (pullback OK)
FC_MIN_SCORE    = _env_int("FC_MIN_SCORE", 5)         # min SMC score (0 = off)
FC_MIN_CONFIRMS = max(1, min(7, _env_int("FC_MIN_CONFIRMS", 7)))   # how many enabled checks must pass

# ---------------------- FORCED TRADE QUALITY ----------------------
FQ_VOTE      = _env_bool("FQ_VOTE", True)        # majority-vote direction (9 votes)
FQ_WAIT_PULL = _env_bool("FQ_WAIT_PULL", True)   # wait for pullback + confirmation candle inside the window
FQ_PULL_ATR  = _env_float("FQ_PULL_ATR", 1.0)    # pullback: max distance from fast EMA (x ATR)
FQ_STRUCT_SL = _env_bool("FQ_STRUCT_SL", True)   # forced SL beyond last swing (ignored while FQ_FIXED_SL is on)
FQ_FIXED_SL  = _env_bool("FQ_FIXED_SL", True)    # forced SL = fixed points (overrides swing SL and Min/Max clamp)
FQ_SL_PTS    = _env_float("FQ_SL_PTS", 10)        # forced SL distance (points)
FQ_USE_RR    = _env_bool("FQ_USE_RR", True)      # smaller reward multiple for forced trades
FQ_RR        = _env_float("FQ_RR", 1.4)

# ---------------------- RISK MANAGEMENT ----------------------
ATR_LEN    = _env_int("ATR_LEN", 12)
SL_MULT    = _env_float("SL_MULT", 0)
SL_MIN_PTS = _env_float("SL_MIN_PTS", 10)
SL_MAX_PTS = _env_float("SL_MAX_PTS", 10)
RR1 = _env_float("RR1", 2.2)
RR2 = _env_float("RR2", 2.0)
LOCK_PTS   = _env_float("LOCK_PTS", 0)
SPREAD_PTS = _env_float("SPREAD_PTS", 0)

# Optional fixed take-profit distance (price points) for NON-forced trades.
# 0 (default, same as the indicator) = use SL distance x RR1 / RR2.
TP1_PTS = _env_float("TP1_PTS", 2.2)

# "tp1_only"  = full size closes at TP1   (DEFAULT, indicator: "Full Size @ TP1 Only")
# "ratchet"   = lock SL after TP1, close whole trade at TP2
# "first_hit" = full size closes at whichever TP is hit first
PNL_MODE = os.environ.get("PNL_MODE", "tp1_only").strip().lower()
if PNL_MODE not in ("ratchet", "tp1_only", "first_hit"):
    PNL_MODE = "tp1_only"

MAX_LOSSES_PER_DAY = _env_int("MAX_LOSSES_PER_DAY", 2)   # 0 = unlimited
COOLDOWN_BARS      = _env_int("COOLDOWN_BARS", 8)

LOT_SIZE      = _env_float("LOT_SIZE", 1)
UNITS_PER_LOT = _env_float("UNITS_PER_LOT", 100)

# ---------------------- ENTRY PRICE / ALERT TIMING ----------------------
# "live"         = current ask (BUY) / bid (SELL) when the alert is sent
# "signal_close" = close of the signal candle (indicator behaviour)
ENTRY_MODE = os.environ.get("ENTRY_MODE", "live").strip().lower()
if ENTRY_MODE not in ("live", "signal_close"):
    ENTRY_MODE = "live"

# Shown in the alert: do not chase the trade if price is already this many
# points past the alert entry (0 = hide the line)
MAX_CHASE_PTS = _env_float("MAX_CHASE_PTS", 2.0)

# Background scheduler: run /check a few seconds after every candle close
AUTO_CHECK           = _env_bool("AUTO_CHECK", True)
AUTO_CHECK_DELAY_SEC = _env_float("AUTO_CHECK_DELAY_SEC", 3)
AUTO_CHECK_RETRIES   = _env_int("AUTO_CHECK_RETRIES", 6)

STATE_FILE = "state.json"
_CHECK_LOCK = threading.Lock()

# ---------------------- CAPITAL.COM DATA FETCHING ----------------------
_CAPITAL_RESOLUTION_MAP = {
    "1min": "MINUTE", "5min": "MINUTE_5", "15min": "MINUTE_15", "30min": "MINUTE_30",
    "45min": "MINUTE_30",
    "1h": "HOUR", "4h": "HOUR_4",
    "1day": "DAY", "1week": "WEEK",
}
_RESAMPLE_FROM = {"2h": ("1h", 2)}
_INTERVAL_MINUTES = {
    "1min": 1, "5min": 5, "15min": 15, "30min": 30, "45min": 30,
    "1h": 60, "2h": 120, "4h": 240, "1day": 1440, "1week": 10080,
}


def _capital_resolution(interval):
    return _CAPITAL_RESOLUTION_MAP.get(interval, interval)


def _capital_session_headers():
    if not (CAPITAL_API_KEY and CAPITAL_IDENTIFIER and CAPITAL_PASSWORD):
        raise RuntimeError(
            "Missing Capital.com credentials. Set CAPITAL_API_KEY, "
            "CAPITAL_IDENTIFIER (your login/email), and CAPITAL_PASSWORD."
        )
    url = f"{CAPITAL_BASE_URL}/api/v1/session"
    headers = {"X-CAP-API-KEY": CAPITAL_API_KEY, "Content-Type": "application/json"}
    body = {"identifier": CAPITAL_IDENTIFIER, "password": CAPITAL_PASSWORD, "encryptedPassword": False}
    r = requests.post(url, headers=headers, json=body, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"Capital.com session error ({r.status_code}): {r.text}")
    cst = r.headers.get("CST")
    security_token = r.headers.get("X-SECURITY-TOKEN")
    if not cst or not security_token:
        raise RuntimeError("Capital.com session response was missing CST/X-SECURITY-TOKEN headers.")
    return {"CST": cst, "X-SECURITY-TOKEN": security_token}


def _local_naive_to_utc_naive(dt_local):
    ts = pd.Timestamp(dt_local)
    if ts.tzinfo is None:
        ts = ts.tz_localize(FORCE_TIMEZONE)
    return ts.tz_convert("UTC").tz_localize(None).to_pydatetime()


def _capital_prices_to_df(payload):
    prices = payload.get("prices", [])
    if not prices:
        raise RuntimeError("Capital.com returned no candles for this request.")
    rows = []
    for p in prices:
        o, c, h, l = p["openPrice"], p["closePrice"], p["highPrice"], p["lowPrice"]
        rows.append({
            "datetime": p["snapshotTimeUTC"],
            "open": o["bid"], "high": h["bid"], "low": l["bid"], "close": c["bid"],
            "close_ask": c.get("ask", c["bid"]),   # used for BUY entries (you buy at the ask)
            "volume": p.get("lastTradedVolume", 0) or 0,
        })
    df = pd.DataFrame(rows)
    df["datetime"] = (
        pd.to_datetime(df["datetime"]).dt.tz_localize("UTC")
        .dt.tz_convert(FORCE_TIMEZONE).dt.tz_localize(None)
    )
    return df.sort_values("datetime").reset_index(drop=True)


def _resample_candles(df, hours):
    tmp = df.copy()
    tmp["utc"] = (
        tmp["datetime"]
        .dt.tz_localize(FORCE_TIMEZONE, ambiguous="NaT", nonexistent="shift_forward")
        .dt.tz_convert("UTC")
    )
    tmp = tmp.dropna(subset=["utc"]).set_index("utc")
    rule = f"{hours}h"
    agg = tmp.resample(rule, origin="start_day").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    counts = tmp["close"].resample(rule, origin="start_day").count()
    agg = agg[counts > 0].dropna()
    counts = counts[counts > 0]
    if len(agg) > 1 and counts.iloc[0] < hours:
        agg = agg.iloc[1:]
    agg.index = agg.index.tz_convert(FORCE_TIMEZONE).tz_localize(None)
    agg.index.name = "datetime"
    return agg.reset_index()[["datetime", "open", "high", "low", "close", "volume"]]


def fetch_candles(interval, outputsize=500, session_headers=None):
    if interval in _RESAMPLE_FROM:
        base_interval, factor = _RESAMPLE_FROM[interval]
        base_df = fetch_candles(base_interval, outputsize=min(outputsize * factor, 1000),
                                session_headers=session_headers)
        return _resample_candles(base_df, factor)
    headers = session_headers or _capital_session_headers()
    params = {"resolution": _capital_resolution(interval), "max": min(outputsize, 1000)}
    r = requests.get(f"{CAPITAL_BASE_URL}/api/v1/prices/{SYMBOL}", headers=headers, params=params, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"Capital.com prices error ({r.status_code}): {r.text}")
    return _capital_prices_to_df(r.json())


def fetch_live_quote(headers):
    """Latest (bid, ask) from the Capital.com market snapshot, or None if it
    cannot be read (the caller then falls back to the forming candle)."""
    try:
        r = requests.get(f"{CAPITAL_BASE_URL}/api/v1/markets/{SYMBOL}", headers=headers, timeout=10)
        if r.status_code == 200:
            snap = r.json().get("snapshot", {}) or {}
            bid, ask = snap.get("bid"), snap.get("offer")
            if bid and ask:
                return float(bid), float(ask)
    except Exception as e:
        print("live quote error:", e)
    return None


def fetch_candles_range(interval, start_date, end_date, session_headers=None):
    """Paginated range fetch: halves the window when Capital.com answers
    error.invalid.max.daterange."""
    if interval in _RESAMPLE_FROM:
        base_interval, factor = _RESAMPLE_FROM[interval]
        base_df = fetch_candles_range(
            base_interval, pd.Timestamp(start_date) - pd.Timedelta(hours=factor), end_date,
            session_headers=session_headers,
        )
        return _resample_candles(base_df, factor)

    own_session = session_headers is None
    headers = session_headers or _capital_session_headers()
    resolution = _capital_resolution(interval)
    interval_minutes = _INTERVAL_MINUTES.get(interval, 5)
    max_chunk_span = pd.Timedelta(minutes=interval_minutes * 1000)

    start_utc = _local_naive_to_utc_naive(start_date)
    end_utc = _local_naive_to_utc_naive(end_date)

    frames = []
    cur_start = start_utc
    chunk_span = max_chunk_span

    while cur_start < end_utc:
        cur_end = min(cur_start + chunk_span, end_utc)
        while True:
            params = {
                "resolution": resolution, "max": 1000,
                "from": cur_start.strftime("%Y-%m-%dT%H:%M:%S"),
                "to": cur_end.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            r = requests.get(f"{CAPITAL_BASE_URL}/api/v1/prices/{SYMBOL}", headers=headers, params=params, timeout=30)
            if r.status_code in (401, 403) and own_session:
                headers = _capital_session_headers()
                r = requests.get(f"{CAPITAL_BASE_URL}/api/v1/prices/{SYMBOL}", headers=headers, params=params, timeout=30)
            if r.status_code == 400 and "error.invalid.max.daterange" in r.text:
                new_span = (cur_end - cur_start) / 2
                if new_span < pd.Timedelta(minutes=interval_minutes):
                    raise RuntimeError(
                        f"Capital.com prices range error ({r.status_code}): {r.text} "
                        f"(still rejected after shrinking the window down to {new_span})"
                    )
                cur_end = cur_start + new_span
                chunk_span = new_span
                continue
            if r.status_code != 200:
                raise RuntimeError(f"Capital.com prices range error ({r.status_code}): {r.text}")
            break

        payload = r.json()
        if payload.get("prices"):
            frames.append(_capital_prices_to_df(payload))
        cur_start = cur_end
        chunk_span = min(chunk_span, max_chunk_span)

    if not frames:
        raise RuntimeError("Capital.com returned no candles for this request.")
    return (
        pd.concat(frames, ignore_index=True)
        .drop_duplicates(subset="datetime").sort_values("datetime").reset_index(drop=True)
    )


# ---------------------- INDICATORS ----------------------
def ema(series, length):
    return series.ewm(span=length, adjust=False).mean()


def rsi(series, length):
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def true_range(df):
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    return pd.concat([
        (high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs(),
    ], axis=1).max(axis=1)


def atr(df, length):
    return true_range(df).ewm(alpha=1 / length, adjust=False).mean()


def supertrend(df, period, factor):
    """Pine ta.supertrend. direction here: 1 = bullish, -1 = bearish
    (Pine's own sign is the opposite: <0 bullish)."""
    hl2 = ((df["high"] + df["low"]) / 2).tolist()
    close = df["close"].tolist()
    atr_val = true_range(df).ewm(alpha=1 / period, adjust=False).mean().tolist()

    n = len(df)
    final_upper = [0.0] * n
    final_lower = [0.0] * n
    direction = [0] * n
    st = [0.0] * n

    for i in range(n):
        upper = hl2[i] + factor * atr_val[i]
        lower = hl2[i] - factor * atr_val[i]
        if i == 0:
            final_upper[i] = upper
            final_lower[i] = lower
            direction[i] = -1
        else:
            prev_upper = final_upper[i - 1]
            prev_lower = final_lower[i - 1]
            final_lower[i] = lower if (lower > prev_lower or close[i - 1] < prev_lower) else prev_lower
            final_upper[i] = upper if (upper < prev_upper or close[i - 1] > prev_upper) else prev_upper
            if direction[i - 1] == -1:
                direction[i] = 1 if close[i] > final_upper[i] else -1
            else:
                direction[i] = -1 if close[i] < final_lower[i] else 1
        st[i] = final_lower[i] if direction[i] == 1 else final_upper[i]

    return (
        pd.Series(st, index=df.index, dtype="float64"),
        pd.Series(direction, index=df.index, dtype="int64"),
    )


def add_indicators(df):
    df["emaFast"] = ema(df["close"], FAST_LEN)
    df["emaSlow"] = ema(df["close"], SLOW_LEN)
    df["rsi"] = rsi(df["close"], RSI_LEN)
    df["atr"] = atr(df, ATR_LEN)
    st_series, dir_series = supertrend(df, ST_ATR_PERIOD, ST_FACTOR)
    df["st"] = st_series
    df["st_dir"] = dir_series

    # bars since the last Supertrend flip (Pine: bar_index - stFlipBar)
    d = df["st_dir"].tolist()
    out, last_flip = [], None
    for i, x in enumerate(d):
        if i > 0 and x != d[i - 1]:
            last_flip = i
        out.append(9999 if last_flip is None else i - last_flip)
    df["bars_since_flip"] = out
    return df


def attach_htf_direction(df, htf_df):
    """
    Pine: request.security(htf, supertrend()[1], lookahead_on) -> while a chart
    bar sits inside HTF candle H it sees the supertrend of candle H-1 (the
    previous COMPLETED HTF candle). Shifting each HTF timestamp (candle open)
    by one full HTF candle and doing a backward as-of merge reproduces that.
    Used by BOTH the live check and the backtest.
    """
    _, d = supertrend(htf_df, HTF_ATR_PERIOD, HTF_FACTOR)
    h = htf_df[["datetime"]].copy()
    h["htf_st_dir"] = d.values
    h["datetime"] = h["datetime"] + pd.Timedelta(minutes=_INTERVAL_MINUTES.get(HTF_TIMEFRAME, 120))
    out = pd.merge_asof(df.sort_values("datetime"), h.sort_values("datetime"),
                        on="datetime", direction="backward")
    out["htf_st_dir"] = out["htf_st_dir"].fillna(0).astype(int)
    return out.reset_index(drop=True)


def attach_htf_ema(df, htf_df):
    """
    Pine: close[1], ema[1], ema[2] on the HTF with lookahead_on = values of the
    last CLOSED HTF candle. Same one-candle shift + backward as-of merge as
    attach_htf_direction. htf_ema_dir: 1 = close above EMA, -1 = below, 0 = n/a.
    """
    e = ema(htf_df["close"], HTF_EMA_LEN)
    h = pd.DataFrame({
        "datetime": htf_df["datetime"] + pd.Timedelta(minutes=_INTERVAL_MINUTES.get(HTF_EMA_TIMEFRAME, 240)),
        "_c": htf_df["close"].values,
        "_e": e.values,
        "_ep": e.shift(1).values,
    })
    out = pd.merge_asof(df.sort_values("datetime"), h.sort_values("datetime"),
                        on="datetime", direction="backward")
    up = out["_c"] > out["_e"]
    dn = out["_c"] < out["_e"]
    if EMA_SLOPE_REQ:
        up = up & (out["_e"] > out["_ep"])
        dn = dn & (out["_e"] < out["_ep"])
    out["htf_ema_dir"] = np.where(up, 1, np.where(dn, -1, 0))
    return out.drop(columns=["_c", "_e", "_ep"]).reset_index(drop=True)


def trend_arrow(d):
    return "▲" if d == 1 else "▼" if d == -1 else "→"


# ---------------------- SESSION / DAY / MONTH FILTERS ----------------------
def is_weekend_bar(bar_dt):
    return bar_dt.weekday() >= 5


def is_outside_trading_hours(bar_dt):
    if not USE_TRADING_HOURS:
        return False
    minutes_now = bar_dt.hour * 60 + bar_dt.minute
    start_min = TRADING_START_HOUR * 60 + TRADING_START_MINUTE
    end_min = TRADING_END_HOUR * 60 + TRADING_END_MINUTE
    return not (start_min <= minutes_now <= end_min)


def is_day_blocked(bar_dt):
    if not USE_DAY_FILTER:
        return False
    return not _DAY_FLAGS_BY_WEEKDAY.get(bar_dt.weekday(), False)


def is_month_end_blocked(bar_dt):
    if not USE_MONTH_END_PAUSE:
        return False
    dim = calendar.monthrange(bar_dt.year, bar_dt.month)[1]
    return bar_dt.day > (dim - MONTH_END_PAUSE_DAYS)


def is_new_entries_blocked(bar_dt):
    weekend = DISABLE_WEEKEND_SIGNALS and is_weekend_bar(bar_dt)
    outside_hours = is_outside_trading_hours(bar_dt)
    day_blocked = is_day_blocked(bar_dt)
    month_blocked = is_month_end_blocked(bar_dt)
    return weekend, outside_hours, day_blocked, month_blocked, (weekend or outside_hours or day_blocked or month_blocked)


# ---------------------- SMC ENGINE (port of the Pine SMC + market-structure block) ----------------------
def _ok(x):
    return x is not None and x == x  # not None / not NaN


class SMCEngine:
    """
    Bar-by-bar port of the indicator's SMC section (pivot trend lines, killzone
    points) PLUS the v4 long-horizon market structure (BOS / CHoCH breakouts).
    SMC score is 0-8. Call step(i) for every bar in order. After an entry
    fires call reset_sweeps() (Pine sets lastSweepLowBar / lastSweepHighBar /
    lastBkLongBar / lastBkShortBar := na when a trade opens).
    """

    def __init__(self, df):
        n = len(df)
        self.n = n
        self.o = df["open"].to_numpy(dtype=float)
        self.h = df["high"].to_numpy(dtype=float)
        self.l = df["low"].to_numpy(dtype=float)
        self.c = df["close"].to_numpy(dtype=float)
        self.atr = df["atr"].to_numpy(dtype=float)
        vol = df["volume"].to_numpy(dtype=float) if "volume" in df.columns else np.zeros(n)

        rng = self.h - self.l
        with np.errstate(divide="ignore", invalid="ignore"):
            buy = np.where(rng > 0, vol * (self.c - self.l) / rng, vol * 0.5)
        delta = buy - (vol - buy)
        self.flow_avg = pd.Series(delta).rolling(FLOW_LEN).mean().to_numpy()
        self.vol_spike = vol > (pd.Series(vol).rolling(20).mean().to_numpy() * VOL_MULT)
        self.range_hi = pd.Series(self.h).rolling(PD_LEN).max().to_numpy()
        self.range_lo = pd.Series(self.l).rolling(PD_LEN).min().to_numpy()

        # Killzones: London 02:00-05:00, New York 07:00-10:00 (New York time, DST-safe)
        ny = (pd.to_datetime(df["datetime"])
              .dt.tz_localize(FORCE_TIMEZONE, ambiguous="NaT", nonexistent="shift_forward")
              .dt.tz_convert("America/New_York"))
        m = (ny.dt.hour * 60 + ny.dt.minute).fillna(-1).to_numpy()
        self.kz = ((m >= 120) & (m < 300)) | ((m >= 420) & (m < 600))

        nan = math.nan
        self.sw_h = nan; self.sw_l = nan
        self.sw_h_used = False; self.sw_l_used = False
        self.struct_dir = 0
        self.last_sweep_low_bar = None; self.last_sweep_high_bar = None
        self.sweep_low_px = nan; self.sweep_high_px = nan
        self.b_top = nan; self.b_bot = nan; self.b_bar = -1
        self.s_top = nan; self.s_bot = nan; self.s_bar = -1
        self.last_bear_hi = nan; self.last_bear_lo = nan
        self.last_bull_hi = nan; self.last_bull_lo = nan
        self.bull_top = nan; self.bull_bot = nan; self.bull_bar = -1
        self.bear_top = nan; self.bear_bot = nan; self.bear_bar = -1
        # pivot trend-line points: (price, bar_index); 1 = older, 2 = newer
        self.tlh1 = None; self.tlh2 = None
        self.tll1 = None; self.tll2 = None

        # v4: long-horizon market structure + breakout memory
        self.ms_prev_high = nan; self.ms_prev_low = nan
        self.ms_high_active = False; self.ms_low_active = False
        self.ms_dir = 0
        self.last_bk_long_bar = None; self.last_bk_short_bar = None
        self.bk_long_lvl = nan; self.bk_short_lvl = nan
        self.bk_long_choch = False; self.bk_short_choch = False

    def reset_sweeps(self):
        """Pine: after an entry lastSweep*Bar and lastBk*Bar are set to na."""
        self.last_sweep_low_bar = None
        self.last_sweep_high_bar = None
        self.last_bk_long_bar = None
        self.last_bk_short_bar = None

    def step(self, i):
        o, h, l, c = self.o, self.h, self.l, self.c
        L = SWING_LEN
        nan = math.nan

        # swing pivots (confirmed L bars later) + trend-line pivot memory
        if i >= 2 * L:
            ci = i - L
            if h[ci] == h[i - 2 * L:i + 1].max():
                self.sw_h = h[ci]; self.sw_h_used = False
                self.tlh1 = self.tlh2; self.tlh2 = (h[ci], ci)
            if l[ci] == l[i - 2 * L:i + 1].min():
                self.sw_l = l[ci]; self.sw_l_used = False
                self.tll1 = self.tll2; self.tll2 = (l[ci], ci)

        # BOS (short-horizon swing structure)
        bos_up = _ok(self.sw_h) and (not self.sw_h_used) and c[i] > self.sw_h
        bos_dn = _ok(self.sw_l) and (not self.sw_l_used) and c[i] < self.sw_l
        if bos_up:
            self.struct_dir = 1; self.sw_h_used = True
        if bos_dn:
            self.struct_dir = -1; self.sw_l_used = True

        # ---- v4: long-horizon market structure (AlgoAlpha logic) ----
        S = MS_SWING
        if i >= 2 * S:
            cj = i - S
            win_h = h[i - 2 * S:i + 1]
            win_l = l[i - 2 * S:i + 1]
            if h[cj] == win_h.max():
                self.ms_prev_high = h[cj]; self.ms_high_active = True
            if l[cj] == win_l.min():
                self.ms_prev_low = l[cj]; self.ms_low_active = True
        high_src = h[i] if MS_USE_WICKS else c[i]
        low_src = l[i] if MS_USE_WICKS else c[i]
        ms_high_broken = bool(self.ms_high_active and high_src > self.ms_prev_high)
        ms_low_broken = bool(self.ms_low_active and low_src < self.ms_prev_low)
        if ms_high_broken:
            self.ms_high_active = False
        if ms_low_broken:
            self.ms_low_active = False

        if ms_high_broken:
            self.bk_long_choch = (self.ms_dir == -1)
            self.bk_long_lvl = self.ms_prev_high
            self.last_bk_long_bar = i
            self.ms_dir = 1
        if ms_low_broken:
            self.bk_short_choch = (self.ms_dir == 1)
            self.bk_short_lvl = self.ms_prev_low
            self.last_bk_short_bar = i
            self.ms_dir = -1

        recent_bk_long = self.last_bk_long_bar is not None and (i - self.last_bk_long_bar) <= BK_VALID_BARS
        recent_bk_short = self.last_bk_short_bar is not None and (i - self.last_bk_short_bar) <= BK_VALID_BARS

        # pivot trend lines: rising lows + price above support / falling highs + price below resistance
        tl_up = False
        tl_down = False
        if USE_TL_SCORE:
            if self.tll1 and self.tll2 and self.tll2[1] != self.tll1[1]:
                slope = (self.tll2[0] - self.tll1[0]) / (self.tll2[1] - self.tll1[1])
                proj = self.tll2[0] + slope * (i - self.tll2[1])
                tl_up = bool(slope > 0 and c[i] > proj)
            if self.tlh1 and self.tlh2 and self.tlh2[1] != self.tlh1[1]:
                slope = (self.tlh2[0] - self.tlh1[0]) / (self.tlh2[1] - self.tlh1[1])
                proj = self.tlh2[0] + slope * (i - self.tlh2[1])
                tl_down = bool(slope < 0 and c[i] < proj)

        # liquidity sweeps
        sweep_low = _ok(self.sw_l) and l[i] < self.sw_l and c[i] > self.sw_l
        sweep_high = _ok(self.sw_h) and h[i] > self.sw_h and c[i] < self.sw_h
        if sweep_low:
            self.last_sweep_low_bar = i; self.sweep_low_px = l[i]
        if sweep_high:
            self.last_sweep_high_bar = i; self.sweep_high_px = h[i]
        recent_low = self.last_sweep_low_bar is not None and (i - self.last_sweep_low_bar) <= SWEEP_LOOKBACK
        recent_high = self.last_sweep_high_bar is not None and (i - self.last_sweep_high_bar) <= SWEEP_LOOKBACK

        # fair value gaps
        a = self.atr[i]
        if i >= 2:
            if l[i] > h[i - 2] and (l[i] - h[i - 2]) >= FVG_MIN_ATR * a and c[i - 1] > o[i - 1]:
                self.b_top, self.b_bot, self.b_bar = l[i], h[i - 2], i
            if h[i] < l[i - 2] and (l[i - 2] - h[i]) >= FVG_MIN_ATR * a and c[i - 1] < o[i - 1]:
                self.s_top, self.s_bot, self.s_bar = l[i - 2], h[i], i
        if _ok(self.b_bot) and (c[i] < self.b_bot or i - self.b_bar > ZONE_MAX_AGE):
            self.b_top = nan; self.b_bot = nan
        if _ok(self.s_top) and (c[i] > self.s_top or i - self.s_bar > ZONE_MAX_AGE):
            self.s_top = nan; self.s_bot = nan

        # order blocks (last opposite candle before a BOS)
        if bos_up and _ok(self.last_bear_lo):
            self.bull_top, self.bull_bot, self.bull_bar = self.last_bear_hi, self.last_bear_lo, i
        if bos_dn and _ok(self.last_bull_lo):
            self.bear_top, self.bear_bot, self.bear_bar = self.last_bull_hi, self.last_bull_lo, i
        if c[i] < o[i]:
            self.last_bear_hi, self.last_bear_lo = h[i], l[i]
        if c[i] > o[i]:
            self.last_bull_hi, self.last_bull_lo = h[i], l[i]
        if _ok(self.bull_bot) and (c[i] < self.bull_bot or i - self.bull_bar > ZONE_MAX_AGE):
            self.bull_top = nan; self.bull_bot = nan
        if _ok(self.bear_top) and (c[i] > self.bear_top or i - self.bear_bar > ZONE_MAX_AGE):
            self.bear_top = nan; self.bear_bot = nan

        in_bull_fvg = _ok(self.b_top) and i > self.b_bar and l[i] <= self.b_top and c[i] >= self.b_bot
        in_bear_fvg = _ok(self.s_bot) and i > self.s_bar and h[i] >= self.s_bot and c[i] <= self.s_top
        in_bull_ob = _ok(self.bull_top) and i > self.bull_bar and l[i] <= self.bull_top and c[i] >= self.bull_bot
        in_bear_ob = _ok(self.bear_bot) and i > self.bear_bar and h[i] >= self.bear_bot and c[i] <= self.bear_top
        in_bull_zone = in_bull_fvg or in_bull_ob
        in_bear_zone = in_bear_fvg or in_bear_ob

        # premium / discount
        eq = (self.range_hi[i] + self.range_lo[i]) / 2
        in_discount = bool(c[i] < eq)
        in_premium = bool(c[i] > eq)

        # delta proxy
        fa = self.flow_avg[i]
        flow_bull = USE_FLOW and bool(fa > 0)
        flow_bear = USE_FLOW and bool(fa < 0)
        kz_pt = int(USE_KZ_SCORE and bool(self.kz[i]))
        ms_pt_long = int(USE_MS_SCORE and self.ms_dir == 1)
        ms_pt_short = int(USE_MS_SCORE and self.ms_dir == -1)

        # SMC score (0-8): structure, sweep, zone, P/D, delta, trend line, killzone, MS direction
        score_long = (int(self.struct_dir == 1) + int(recent_low) + int(in_bull_zone) + int(in_discount)
                      + int(flow_bull) + int(tl_up) + kz_pt + ms_pt_long)
        score_short = (int(self.struct_dir == -1) + int(recent_high) + int(in_bear_zone) + int(in_premium)
                       + int(flow_bear) + int(tl_down) + kz_pt + ms_pt_short)

        return {
            "score_long": score_long, "score_short": score_short,
            "recent_sweep_low": recent_low, "recent_sweep_high": recent_high,
            "sweep_low_px": self.sweep_low_px, "sweep_high_px": self.sweep_high_px,
            # bar indexes of the last sweeps (used by the "SMC only after Forced" freshness check)
            "sweep_low_bar": self.last_sweep_low_bar, "sweep_high_bar": self.last_sweep_high_bar,
            "vol_spike": bool(self.vol_spike[i]), "struct_dir": self.struct_dir,
            # forced-trade vote + structure SL
            "tl_up": tl_up, "tl_down": tl_down,
            "flow_avg": float(fa) if fa == fa else 0.0,
            "sw_h": self.sw_h, "sw_l": self.sw_l,
            "killzone": bool(self.kz[i]),
            # v4 market structure / breakout
            "ms_dir": self.ms_dir,
            "ms_high_broken": ms_high_broken, "ms_low_broken": ms_low_broken,
            "recent_bk_long": recent_bk_long, "recent_bk_short": recent_bk_short,
            "bk_long_bar": self.last_bk_long_bar, "bk_short_bar": self.last_bk_short_bar,
            "bk_long_lvl": self.bk_long_lvl, "bk_short_lvl": self.bk_short_lvl,
            "bk_long_choch": self.bk_long_choch, "bk_short_choch": self.bk_short_choch,
        }


# ---------------------- STATE ----------------------
DEFAULT_STATS = {
    "total_trades": 0, "wins": 0, "losses": 0, "sum_pnl": 0.0,
    "best_trade": None, "worst_trade": None,
    "trend_n": 0, "trend_w": 0, "smc_n": 0, "smc_w": 0,
    "bk_n": 0, "bk_w": 0, "forced_n": 0, "forced_w": 0,
}

DEFAULT_STATE = {
    "last_signal_bar": None,
    "last_closed_bar_time": None,
    "position": None,
    "history": [],
    "stats": dict(DEFAULT_STATS),
    "current_day": None,
    "traded_today": False,
    "force_attempted_today": False,
    "force_skipped_today": False,
    "force_skipped_bar_time": None,
    "force_fired_today": False,
    "force_closed_today": False,
    "force_closed_bar_time": None,
    "losses_today": 0,
    "last_exit_bar_time": None,
    "smc_reset_times": [],
    "pending_dir": None,
    "pending_bar_time": None,
}


def fresh_state():
    return json.loads(json.dumps(DEFAULT_STATE))


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
        for k, v in DEFAULT_STATE.items():
            state.setdefault(k, json.loads(json.dumps(v)))
        for k, v in DEFAULT_STATS.items():
            state["stats"].setdefault(k, v)
        return state
    return fresh_state()


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, default=str)


# ---------------------- TELEGRAM ----------------------
def send_telegram(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=15)
    return resp.json()


def _notify_requested():
    return request.args.get("notify", "").strip().lower() in ("1", "true", "yes", "on")


def _fmt_price(v):
    return f"{v:.2f}" if isinstance(v, (int, float)) else "—"


def _fmt_money(v):
    if v is None:
        return "—"
    return f"{'+' if v >= 0 else ''}{v:.2f}"


def _methods_text():
    return (f"Trend {'ON' if ENABLE_TREND else 'OFF'} | SMC {'ON' if ENABLE_SMC else 'OFF'} | "
            f"Breakout {'ON' if ENABLE_BREAKOUT else 'OFF'} | Forced {'ON' if ENABLE_FORCE else 'OFF'}")


def _trend_emoji(d):
    return "🟢 ▲ Up" if d == 1 else "🔴 ▼ Down" if d == -1 else "⚪ → Flat"


def _force_status_text(fc, state):
    """One-line forced-trade status for the check message (None = nothing to show)."""
    if not ENABLE_FORCE or not fc:
        return None
    if state.get("traded_today"):
        return "Traded today"
    if state.get("force_skipped_today"):
        return "Skipped (never valid)"
    if not fc.get("past_force_time"):
        return "Not yet due"
    if fc.get("all_ok"):
        return "Ready to fire"
    if fc.get("quality_ok") and fc.get("confirm_ok") and not fc.get("timing_ok", True):
        return "Waiting pullback + confirm candle"
    return f"Waiting confirm {fc.get('passed', 0)}/{fc.get('needed', 0)}"


def build_entry_message(entry, smc, bar_time, delay_sec, tag, htf_line):
    """The Telegram alert for a new entry (emoji layout, easy to scan)."""
    side = entry["side"]
    sgn = 1 if side == "BUY" else -1
    side_icon = "🟢" if side == "BUY" else "🔴"
    setup_icon = {"TREND": "📈", "SMC": "🧠", "FORCED": "⏰", "BREAKOUT": "🚀"}.get(entry["setup"], "📈")
    line = "━━━━━━━━━━━━━━"

    L = [
        f"{side_icon}{side_icon} {side} XAUUSD {side_icon}{side_icon}",
        f"{setup_icon} {entry['setup']} {tag}",
        line,
    ]

    # --- trade levels ---
    if ENTRY_MODE == "live":
        px_name = "ask" if side == "BUY" else "bid"
        L.append(f"⚡ ENTER NOW: {entry['entry']:.2f} ({px_name})")
    else:
        L.append(f"📍 Entry: {entry['entry']:.2f}")

    L.append(f"🛑 SL: {entry['sl']:.2f}  ({entry['sl_dist']:.1f} pts)")
    if PNL_MODE == "tp1_only":
        L.append(f"🎯 TP: {entry['tp1']:.2f}  ({entry['tp1_dist']:.1f} pts · full close)")
    else:
        L.append(f"🎯 TP1: {entry['tp1']:.2f}  ({entry['tp1_dist']:.1f} pts)")
        L.append(f"🏆 TP2: {entry['tp2']:.2f}  ({entry['tp2_dist']:.1f} pts)")

    if ENTRY_MODE == "live" and MAX_CHASE_PTS > 0:
        worst = entry["entry"] + sgn * MAX_CHASE_PTS
        way = "above" if side == "BUY" else "below"
        L.append(f"🚧 Max chase: {worst:.2f}")
        L.append(f"   ↳ skip if price is already {way} this")
    L.append("💡 Set SL/TP as POINTS from your own fill")

    # --- analysis ---
    L.append(line)
    L.append(f"📊 Supertrend ({TIMEFRAME}): {_trend_emoji(entry['st_dir'])}")
    if htf_line:
        L.append(f"🔭 HTF ({HTF_TIMEFRAME}): {_trend_emoji(entry['htf_dir'])}")
    if USE_HTF_EMA:
        L.append(f"📐 HTF EMA ({HTF_EMA_TIMEFRAME} {HTF_EMA_LEN}): {_trend_emoji(entry.get('htf_ema_dir', 0))}")
    L.append(f"🧱 Market structure ({MS_SWING}): {_trend_emoji(smc.get('ms_dir', 0))}")
    L.append(f"🧠 SMC score (0-8)  Long {smc['score_long']} | Short {smc['score_short']}")
    fc = entry.get("force_confirm")
    if entry["setup"] == "FORCED" and fc:
        if fc.get("checks", 0) > 0:
            L.append(f"✅ Forced confirm: {fc['passed']}/{fc['needed']} checks")
        L.append(f"🗳 Forced vote: {fc.get('vote', 0):+d} (-9..+9)")

    # --- timing ---
    L.append(line)
    if "signal_close" in entry:
        slip = (entry["entry"] - entry["signal_close"]) * sgn
        L.append(f"🕯 Candle close: {entry['signal_close']:.2f} (live vs close {slip:+.2f} pts)")
    if delay_sec is not None:
        L.append(f"⏱ Sent {delay_sec:.0f}s after candle close")
    L.append(f"🕒 {bar_time} ({FORCE_TIMEZONE})")
    return "\n".join(L)


def build_check_telegram_message(result, state):
    lines = ["📊 [Manual Check] XAUUSD", f"Bar: {result.get('bar_time')} ({FORCE_TIMEZONE})"]
    event = result.get("event")
    if event == "entry":
        lines.append(f"Result: NEW {result.get('side')} signal opened this check ({result.get('setup')}).")
    elif event == "position_update":
        lines.append("Result: open position was updated this check (TP/SL — see the alert above).")
    elif result.get("weekend_skipped"):
        lines.append("Result: weekend — new-signal checks skipped (existing position, if any, still managed).")
    elif result.get("trading_hours_skipped"):
        lines.append("Result: outside trading hours — new-signal checks skipped (existing position, if any, still managed).")
    elif result.get("day_skipped"):
        lines.append("Result: today isn't a selected trading day — new-signal checks skipped.")
    elif result.get("month_skipped"):
        lines.append("Result: month-end pause active — new-signal checks skipped.")
    else:
        pending = state.get("pending_dir")
        if pending:
            lines.append(f"Result: no new signal on this bar. Pending {'LONG' if pending == 1 else 'SHORT'} signal armed, waiting for pullback.")
        else:
            lines.append("Result: no new signal on this bar.")
    lines.append(f"Methods: {_methods_text()}")
    smc_info = result.get("smc") or {}
    if "ms_dir" in smc_info:
        lines.append(f"Market structure ({MS_SWING}): {trend_arrow(smc_info['ms_dir'])}")
    if SMC_AFTER_FORCE and ENABLE_FORCE and (ENABLE_SMC or ENABLE_BREAKOUT) and "unlocked" in smc_info:
        lines.append(f"SMC/Breakout lock: {'UNLOCKED' if smc_info['unlocked'] else 'locked (waiting on Forced)'}")
    force_txt = _force_status_text(result.get("force"), state)
    if force_txt:
        lines.append(f"Forced trade: {force_txt}")
        fc = result.get("force") or {}
        if "vote" in fc:
            lines.append(f"Forced vote: {fc['vote']:+d} → {trend_arrow(fc.get('direction', 0))}")

    pos = state.get("position")
    if pos:
        side = "BUY" if pos["dir"] == 1 else "SELL"
        if PNL_MODE == "tp1_only":
            tp_txt = f"TP {_fmt_price(pos['tp1'])}"
        else:
            tp_txt = f"TP1 {_fmt_price(pos['tp1'])} TP2 {_fmt_price(pos['tp2'])}"
        lines.append(
            f"Open position: {side} ({pos.get('setup', '')}) @ {_fmt_price(pos['entry'])} | "
            f"SL {_fmt_price(pos['sl'])} | {tp_txt}"
        )
    else:
        lines.append("No open position.")
    return "\n".join(lines)


def build_stats_telegram_message(payload, state):
    lines = [
        "📈 [Manual Stats] XAUUSD Bot",
        f"Win rate: {payload['win_rate']}% ({payload['wins']}W / {payload['losses']}L / {payload['total_trades']} total)",
        f"Net P&L: {_fmt_money(payload['net_pnl'])}",
        f"Best trade: {_fmt_money(payload['best_trade'])} | Worst trade: {_fmt_money(payload['worst_trade'])}",
    ]
    ss = payload.get("setup_stats", {})
    lines.append(
        f"Trend {ss.get('trend_w', 0)}/{ss.get('trend_n', 0)} | SMC {ss.get('smc_w', 0)}/{ss.get('smc_n', 0)} | "
        f"Breakout {ss.get('bk_w', 0)}/{ss.get('bk_n', 0)} | Forced {ss.get('forced_w', 0)}/{ss.get('forced_n', 0)}"
    )
    lines.append(f"Methods: {_methods_text()}")
    sl_ = payload.get("smc_lock", {})
    if sl_.get("enabled"):
        lines.append(
            f"SMC/Breakout-after-Forced: forced fired today {'yes' if sl_.get('forced_fired_today') else 'no'}, "
            f"closed {'yes' if sl_.get('forced_closed_today') else 'no'}"
        )
    pos = payload.get("position")
    if pos:
        side = "BUY" if pos["dir"] == 1 else "SELL"
        lines.append(f"Open position: {side} @ {_fmt_price(pos['entry'])} | SL {_fmt_price(pos['sl'])}")
    else:
        lines.append("No open position.")
    dg = payload["daily_guarantee"]
    lines.append(
        f"Daily guarantee: {'ON' if dg['enabled'] else 'OFF'} @ "
        f"{dg['force_hour']:02d}:{dg['force_minute']:02d} {dg['force_timezone']} | "
        f"traded today: {'yes' if dg['traded_today'] else 'no'}"
    )
    fcfg = dg.get("confirmation", {})
    if dg["enabled"] and fcfg:
        lines.append(f"Forced confirmation: need {fcfg.get('min_confirms')} of {fcfg.get('enabled_checks')} checks")
    rg = payload.get("risk_guard", {})
    lines.append(f"Losses today: {rg.get('losses_today', 0)} / {rg.get('max_losses_per_day') or '∞'}")
    th = payload.get("trading_hours", {})
    if th.get("enabled"):
        lines.append(
            f"Trading hours: {th['start_hour']:02d}:{th['start_minute']:02d}"
            f"-{th['end_hour']:02d}:{th['end_minute']:02d} {th['timezone']}"
        )
    dayf = payload.get("day_filter", {})
    if dayf.get("enabled"):
        lines.append(f"Day filter: {', '.join(dayf.get('selected_days', [])) or 'none'}")
    return "\n".join(lines)


# ---------------------- TRADE LOG / SETTLEMENT ----------------------
def settle_trade(state, pos, exit_price, result_label, bar_time):
    """Mirror of Pine closeTrade(): spread is deducted from the points."""
    raw = (exit_price - pos["entry"]) if pos["dir"] == 1 else (pos["entry"] - exit_price)
    points = raw - SPREAD_PTS
    pnl = points * LOT_SIZE * UNITS_PER_LOT
    setup = pos.get("setup", "TREND")

    state["history"].insert(0, {
        "side": "BUY" if pos["dir"] == 1 else "SELL", "setup": setup,
        "entry": pos["entry"], "sl": pos["sl"], "tp1": pos["tp1"], "tp2": pos["tp2"],
        "exit": exit_price, "result": result_label,
        "points": round(points, 2), "pnl": round(pnl, 2),
    })
    state["history"] = state["history"][:50]

    s = state["stats"]
    s["sum_pnl"] += pnl
    s["total_trades"] += 1
    is_win = pnl > 0
    if is_win:
        s["wins"] += 1
    else:
        s["losses"] += 1
        state["losses_today"] = state.get("losses_today", 0) + 1
    key = {"SMC": "smc", "FORCED": "forced", "BREAKOUT": "bk"}.get(setup, "trend")
    s[f"{key}_n"] = s.get(f"{key}_n", 0) + 1
    if is_win:
        s[f"{key}_w"] = s.get(f"{key}_w", 0) + 1
    s["best_trade"] = pnl if s["best_trade"] is None else max(s["best_trade"], pnl)
    s["worst_trade"] = pnl if s["worst_trade"] is None else min(s["worst_trade"], pnl)

    # A FORCED trade only unlocks today's SMC/Breakout if it was ENTERED the same
    # calendar day it closed (a forced trade carried past midnight must not
    # unlock the new day's SMC).
    if setup == "FORCED" and str(pos.get("entry_time", ""))[:10] == str(bar_time)[:10]:
        state["force_closed_today"] = True
        state["force_closed_bar_time"] = str(bar_time)

    state["last_exit_bar_time"] = bar_time
    state["position"] = None
    return pnl


def open_position(e, entry_time):
    return {
        "dir": 1 if e["side"] == "BUY" else -1,
        "entry": e["entry"], "sl": e["sl"], "tp1": e["tp1"], "tp2": e["tp2"],
        "tp3": None, "tp4": None,   # kept so the dashboard still renders
        "setup": e["setup"], "entry_time": entry_time,
        "tp1_hit": False, "lock_bar": None, "remaining_size": 1.0,
    }


def commit_entry(state, e, bar_time, entry_time=None):
    """bar_time   = open time of the SIGNAL candle (used for the sweep/breakout reset memory)
       entry_time = candle the trade was actually opened in. Exits are only evaluated
                    on candles AFTER it (defaults to bar_time)."""
    state["position"] = open_position(e, entry_time or bar_time)
    state["traded_today"] = True
    state["force_attempted_today"] = True
    if e.get("setup") == "FORCED":
        state["force_fired_today"] = True
    state["pending_dir"] = None
    state["pending_bar_time"] = None
    resets = state.setdefault("smc_reset_times", [])
    resets.append(bar_time)
    state["smc_reset_times"] = resets[-200:]


# ---------------------- POSITION MANAGEMENT ----------------------
def manage_position(state, candle, silent=False):
    """
    Exits are only evaluated on bars AFTER the entry bar (like the indicator).
    Ratchet mode: TP1 -> SL moves to entry +/- LOCK_PTS (the bar that locks is
    not checked again for SL/TP2, same as Pine's if/else chain), TP2 closes
    the whole trade. silent=True is used by the backtest.
    """
    pos = state["position"]
    if pos is None:
        return False

    bar_t = str(candle["datetime"])
    if bar_t <= str(pos["entry_time"]):
        return False
    if pos.get("tp1_hit") and pos.get("lock_bar") and bar_t <= str(pos["lock_bar"]):
        return False  # candle that already locked TP1 (re-polled forming candle)

    high, low = candle["high"], candle["low"]
    d = pos["dir"]
    events = []

    def close_(price, label):
        pnl = settle_trade(state, pos, price, label, bar_t)
        events.append((label, price, pnl))

    hit_sl = (low <= pos["sl"]) if d == 1 else (high >= pos["sl"])
    hit_tp1 = (high >= pos["tp1"]) if d == 1 else (low <= pos["tp1"])
    hit_tp2 = (high >= pos["tp2"]) if d == 1 else (low <= pos["tp2"])

    if PNL_MODE == "tp1_only":
        if hit_sl:
            close_(pos["sl"], "SL Hit")
        elif hit_tp1:
            close_(pos["tp1"], "TP Hit (Full Close)")
    elif PNL_MODE == "first_hit":
        if hit_sl:
            close_(pos["sl"], "SL Hit")
        elif hit_tp2:
            close_(pos["tp2"], "TP2 Hit (Full Close)")
        elif hit_tp1:
            close_(pos["tp1"], "TP1 Hit (Full Close)")
    else:  # ratchet
        if not pos["tp1_hit"]:
            if hit_sl:
                close_(pos["sl"], "SL Hit")
            elif hit_tp2:
                close_(pos["tp2"], "TP2 Hit (Gap, Full Size)")
            elif hit_tp1:
                pos["tp1_hit"] = True
                pos["lock_bar"] = bar_t
                pos["sl"] = pos["entry"] + LOCK_PTS if d == 1 else pos["entry"] - LOCK_PTS
                events.append(("TP1 Hit (SL->Locked Profit)", pos["tp1"], None))
        else:
            if hit_sl:
                close_(pos["sl"], f"SL After TP1 (Locked +{LOCK_PTS})")
            elif hit_tp2:
                close_(pos["tp2"], "TP2 Hit (Final)")

    if not silent:
        side = "BUY" if d == 1 else "SELL"
        side_icon = "🟢" if d == 1 else "🔴"
        line = "━━━━━━━━━━━━━━"
        for label, price, pnl in events:
            if pnl is None:  # TP1 hit, SL moved (ratchet mode)
                msg = (f"🔒 {side_icon} XAUUSD {side} — TP1 HIT\n{line}\n"
                       f"📍 Price: {price:.2f}\n"
                       f"🛡 SL moved to locked profit\n"
                       f"⏳ Position still open")
            elif pnl > 0:
                msg = (f"✅🏆 {side_icon} XAUUSD {side} — {label}\n{line}\n"
                       f"📍 Exit: {price:.2f}\n"
                       f"💰 Profit: +${pnl:.2f}")
            elif pnl < 0:
                msg = (f"❌ {side_icon} XAUUSD {side} — {label}\n{line}\n"
                       f"📍 Exit: {price:.2f}\n"
                       f"💸 Loss: -${abs(pnl):.2f}")
            else:
                msg = (f"⚪ {side_icon} XAUUSD {side} — {label}\n{line}\n"
                       f"📍 Exit: {price:.2f}\n"
                       f"➖ Break-even: $0.00")
            send_telegram(msg)

    return len(events) > 0


# ---------------------- DAILY / FORCE HELPERS ----------------------
def roll_daily_guarantee_state(state, bar_dt):
    day_str = bar_dt.strftime("%Y-%m-%d")
    if state.get("current_day") != day_str:
        state["current_day"] = day_str
        state["traded_today"] = False
        state["force_attempted_today"] = False
        state["force_skipped_today"] = False
        state["force_skipped_bar_time"] = None
        state["force_fired_today"] = False
        state["force_closed_today"] = False
        state["force_closed_bar_time"] = None
        state["losses_today"] = 0


def compute_force_confirmation(force_direction, ema_fast, ema_slow, close_, htf_bullish, htf_bearish,
                               st_dir, st_flip_confirmed, bull_confirm, bear_confirm,
                               pullback_ok, score_long, score_short):
    """
    Port of the indicator's "FORCED TRADE CONFIRMATION" block.
    Returns (checks, passed, needed, confirm_ok).
      checks = how many confirmation checks are enabled
      passed = how many of them pass right now
      needed = min(FC_MIN_CONFIRMS, checks)
    """
    d_long = force_direction == 1
    checks = 0
    passed = 0

    if FC_EMA_ALIGN:
        checks += 1
        passed += int(bool(ema_fast > ema_slow) if d_long else bool(ema_fast < ema_slow))
    if FC_PRICE_SIDE:
        checks += 1
        passed += int(bool(close_ > ema_fast) if d_long else bool(close_ < ema_fast))
    if FC_HTF:   # HTF Supertrend AND HTF EMA (each only if enabled)
        checks += 1
        passed += int(bool(htf_bullish) if d_long else bool(htf_bearish))
    if FC_ST_HOLD:
        checks += 1
        passed += int(bool(st_flip_confirmed) and st_dir == force_direction)
    if FC_CANDLE:
        checks += 1
        passed += int(bool(bull_confirm) if d_long else bool(bear_confirm))
    if FC_PULLBACK:
        checks += 1
        passed += int(bool(pullback_ok))
    if FC_MIN_SCORE > 0:
        checks += 1
        passed += int((score_long if d_long else score_short) >= FC_MIN_SCORE)

    needed = min(FC_MIN_CONFIRMS, checks)
    confirm_ok = checks == 0 or passed >= needed
    return checks, passed, needed, confirm_ok


def compute_force_entry(state, bar_dt, bar, smc, h_dir, e_dir, htf_bullish, htf_bearish,
                        extension_atr, risk_ok, st_flip_confirmed, bull_confirm, bear_confirm,
                        pullback_ok):
    """
    Returns (force_entry_now, force_direction, fc_info).
    fc_info is None when the forced method is disabled.
    Majority-vote direction (9 votes incl. market structure) + wait for
    pullback / confirmation candle until the hard cutoff.
    """
    if not ENABLE_FORCE:
        return False, 0, None

    st_dir = int(bar["st_dir"])
    ema_fast_last, ema_slow_last = bar["emaFast"], bar["emaSlow"]
    close_ = bar["close"]
    rsi_val = bar["rsi"]

    # old rule (also the fallback on a tied vote)
    if st_dir in (1, -1):
        dir_old = st_dir
    elif h_dir in (1, -1):
        dir_old = h_dir
    else:
        dir_old = 1 if ema_fast_last >= ema_slow_last else -1

    # v4 majority vote of 9 votes (range -9..+9):
    # entry ST, HTF ST, HTF EMA, EMA cross, price vs fast EMA, delta, swing structure,
    # market-structure direction, trend line
    fa = smc.get("flow_avg", 0.0)
    vote = (st_dir + h_dir + e_dir
            + (1 if ema_fast_last > ema_slow_last else -1)
            + (1 if close_ > ema_fast_last else -1)
            + (1 if fa > 0 else -1 if fa < 0 else 0)
            + int(smc["struct_dir"])
            + int(smc.get("ms_dir", 0))
            + int(bool(smc.get("tl_up"))) - int(bool(smc.get("tl_down"))))
    if FQ_VOTE:
        force_direction = 1 if vote > 0 else -1 if vote < 0 else dir_old
    else:
        force_direction = dir_old

    mins = bar_dt.hour * 60 + bar_dt.minute
    is_past_force_time = mins >= (FORCE_HOUR * 60 + FORCE_MINUTE)
    is_past_hard_time = mins >= (FORCE_HARD_HOUR * 60 + FORCE_HARD_MINUTE)

    force_rsi_ok = (not USE_RSI) or (rsi_val < RSI_OB if force_direction == 1 else rsi_val > RSI_OS)
    force_extension_ok = (not USE_EXTENSION_FILTER) or extension_atr <= MAX_EXTENSION_ATR
    force_quality_ok = (not FORCE_REQUIRE_QUALITY_FILTERS) or (force_rsi_ok and force_extension_ok)

    # --- confirmation layer ---
    checks, passed, needed, confirm_ok = compute_force_confirmation(
        force_direction, ema_fast_last, ema_slow_last, close_, htf_bullish, htf_bearish,
        st_dir, st_flip_confirmed, bull_confirm, bear_confirm,
        pullback_ok, smc["score_long"], smc["score_short"],
    )

    # --- timing: inside the window wait for a pullback near the fast EMA
    # AND a confirmation candle in the trade direction. At/after the hard
    # cutoff this is always true, so it never causes a skipped day.
    near_ema = extension_atr <= FQ_PULL_ATR
    dir_candle = bull_confirm if force_direction == 1 else bear_confirm
    timing_ok = (not FQ_WAIT_PULL) or is_past_hard_time or (near_ema and bool(dir_candle))

    force_all_ok = bool(force_quality_ok and confirm_ok and timing_ok)

    if (is_past_hard_time and not force_all_ok
            and FORCE_SKIP_IF_NEVER_VALID and not state["traded_today"]):
        if not state.get("force_skipped_today"):
            state["force_skipped_bar_time"] = str(bar_dt)
        state["force_skipped_today"] = True

    force_can_fire_now = force_all_ok or (is_past_hard_time and not FORCE_SKIP_IF_NEVER_VALID)

    force_entry_now = (
        is_past_force_time
        and not state["force_attempted_today"]
        and not state["traded_today"]
        and state["position"] is None
        and risk_ok                       # Pine: forced entries also need entryOk (cooldown / loss cap)
        and force_can_fire_now
        and not state.get("force_skipped_today", False)
    )

    fc_info = {
        "direction": int(force_direction), "vote": int(vote),
        "checks": int(checks), "passed": int(passed), "needed": int(needed),
        "quality_ok": bool(force_quality_ok), "confirm_ok": bool(confirm_ok),
        "timing_ok": bool(timing_ok), "all_ok": force_all_ok,
        "past_force_time": bool(is_past_force_time),
        "past_hard_time": bool(is_past_hard_time),
    }
    return bool(force_entry_now), force_direction, fc_info


# ---------------------- SMC / BREAKOUT LOCK (only after Forced closes) ----------------------
def _to_ts(v):
    return pd.to_datetime(v) if v else None


def smc_lock_status(state, bar_dt):
    """
    Mirror of the indicator's smcUnlocked + unlock-bar logic (also used by the
    v4 breakout lock). Returns (unlocked, min_incl, min_excl). A sweep/breakout
    formed at time t may only trigger if (min_incl is None or t >= min_incl)
    and (min_excl is None or t > min_excl).
    Must be called when the bot is flat (evaluate_entry only runs when flat).
      - feature off / forced disabled -> always unlocked, every sweep counts
      - before the force time         -> locked
      - forced fired and closed today -> unlocked from the bar AFTER the exit
      - forced skipped today          -> unlocked from the skip bar
      - Trend trade pre-empted forced and has closed -> unlocked from the bar
        after that exit (and not before the force time)
    """
    if not SMC_AFTER_FORCE or not ENABLE_FORCE:
        return True, None, None

    mins = bar_dt.hour * 60 + bar_dt.minute
    if mins < (FORCE_HOUR * 60 + FORCE_MINUTE):
        return False, None, None

    force_dt = bar_dt.normalize() + pd.Timedelta(hours=FORCE_HOUR, minutes=FORCE_MINUTE)

    if state.get("force_closed_today"):
        return True, force_dt, _to_ts(state.get("force_closed_bar_time"))
    if state.get("force_skipped_today"):
        return True, _to_ts(state.get("force_skipped_bar_time")) or force_dt, None
    if (state.get("traded_today") and not state.get("force_fired_today")
            and state.get("position") is None):
        return True, force_dt, _to_ts(state.get("last_exit_bar_time"))
    return False, None, None


# ---------------------- PULLBACK STATE ----------------------
def bars_since_pending_armed(df, i, pending_bar_time):
    if pending_bar_time is None:
        return None
    arr = df["datetime"].values
    target = np.datetime64(pd.to_datetime(pending_bar_time))
    pos = arr.searchsorted(target)
    if pos >= len(arr) or arr[pos] != target:
        return PULLBACK_TIMEOUT_BARS + 1
    return i - pos


def roll_pullback_state(state, df, i, bar_time, st_bullish, st_bearish, htf_bullish, htf_bearish,
                        base_long_cond, base_short_cond, entries_blocked=False):
    if base_long_cond:
        state["pending_dir"] = 1
        state["pending_bar_time"] = bar_time
    if base_short_cond:
        state["pending_dir"] = -1
        state["pending_bar_time"] = bar_time

    bars_since = bars_since_pending_armed(df, i, state["pending_bar_time"])
    timed_out = bars_since is not None and bars_since > PULLBACK_TIMEOUT_BARS

    if state["pending_dir"] == 1:
        if not st_bullish or not htf_bullish or timed_out or entries_blocked:
            state["pending_dir"] = None
            state["pending_bar_time"] = None
    elif state["pending_dir"] == -1:
        if not st_bearish or not htf_bearish or timed_out or entries_blocked:
            state["pending_dir"] = None
            state["pending_bar_time"] = None


# ---------------------- TAKE-PROFIT DISTANCES / LIVE ENTRY ----------------------
def _tp_dists(risk, forced=False):
    """(tp1_distance, tp2_distance) in price points.
    Forced trades use their own (smaller) reward multiple FQ_RR (indicator logic)."""
    if forced and FQ_USE_RR:
        tp1_d = risk * FQ_RR
        tp2_d = risk * max(FQ_RR, RR2)
    else:
        tp1_d = TP1_PTS if TP1_PTS > 0 else risk * RR1
        tp2_d = max(risk * RR2, tp1_d)
    return float(tp1_d), float(tp2_d)


def apply_live_entry(e, bid, ask):
    """Re-base an entry onto the live price: BUY fills at the ask, SELL at the bid.
    SL / TP keep the same point distances from the new entry."""
    sgn = 1 if e["side"] == "BUY" else -1
    px = float(ask if e["side"] == "BUY" else bid)
    out = dict(e)
    out["signal_close"] = float(e["entry"])
    out["entry"] = px
    out["sl"] = px - sgn * e["sl_dist"]
    out["tp1"] = px + sgn * e["tp1_dist"]
    out["tp2"] = px + sgn * e["tp2_dist"]
    return out


# ---------------------- ENTRY EVALUATION (shared by /check and the backtest) ----------------------
def evaluate_entry(state, df, i, smc, bars_since_exit):
    """
    Evaluate bar i (a CLOSED bar) the way the indicator does. The caller must
    only call this when flat. Returns (entry_dict_or_None, info_dict).
    df needs: emaFast, emaSlow, rsi, atr, st_dir, bars_since_flip, htf_st_dir, htf_ema_dir.
    Each method (TREND / SMC / BREAKOUT / FORCED) is gated by its ENABLE_* switch.
    SMC and BREAKOUT are additionally gated by the "only after Forced closes" lock.
    Priority when several fire on the same bar (same as Pine): TREND > SMC > BREAKOUT > FORCED.
    """
    bar = df.iloc[i]
    prev = df.iloc[i - 1]
    bar_dt = bar["datetime"]
    bar_time = str(bar_dt)

    weekend, outside, day_blk, month_blk, blocked = is_new_entries_blocked(bar_dt)
    info = {"weekend": weekend, "outside_hours": outside, "day_blocked": day_blk,
            "month_blocked": month_blk, "blocked": blocked}
    if blocked:
        state["pending_dir"] = None
        state["pending_bar_time"] = None
        return None, info

    cooldown_ok = bars_since_exit is None or bars_since_exit >= COOLDOWN_BARS
    loss_ok = MAX_LOSSES_PER_DAY == 0 or state.get("losses_today", 0) < MAX_LOSSES_PER_DAY
    risk_ok = cooldown_ok and loss_ok
    info["risk_ok"] = risk_ok

    close_, open_ = bar["close"], bar["open"]
    ema_cross_up = prev["emaFast"] <= prev["emaSlow"] and bar["emaFast"] > bar["emaSlow"]
    ema_cross_down = prev["emaFast"] >= prev["emaSlow"] and bar["emaFast"] < bar["emaSlow"]
    rsi_ok_long = (not USE_RSI) or bar["rsi"] < RSI_OB
    rsi_ok_short = (not USE_RSI) or bar["rsi"] > RSI_OS

    st_bullish = bar["st_dir"] == 1
    st_bearish = bar["st_dir"] == -1
    st_flip_confirmed = bar["bars_since_flip"] >= ST_CONFIRM_BARS

    # combined higher-timeframe bias: HTF Supertrend AND HTF EMA (each optional)
    h_dir = int(bar["htf_st_dir"])
    e_dir = int(bar["htf_ema_dir"]) if "htf_ema_dir" in bar.index else 0
    htf_bullish = ((not USE_HTF) or h_dir == 1) and ((not USE_HTF_EMA) or e_dir == 1)
    htf_bearish = ((not USE_HTF) or h_dir == -1) and ((not USE_HTF_EMA) or e_dir == -1)

    extension_atr = (abs(close_ - bar["emaFast"]) / bar["atr"]) if bar["atr"] > 0 else 0.0
    extension_ok = (not USE_EXTENSION_FILTER) or extension_atr <= MAX_EXTENSION_ATR
    pullback_ok = extension_atr <= PULLBACK_MAX_ATR

    # confirmation candles (used by the SMC trigger AND the forced-trade confirmation)
    bull_confirm = close_ > open_ and close_ > prev["close"]
    bear_confirm = close_ < open_ and close_ < prev["close"]

    base_long_cond = ema_cross_up and rsi_ok_long and st_bullish and st_flip_confirmed and htf_bullish
    base_short_cond = ema_cross_down and rsi_ok_short and st_bearish and st_flip_confirmed and htf_bearish

    roll_pullback_state(state, df, i, bar_time, st_bullish, st_bearish, htf_bullish, htf_bearish,
                        base_long_cond, base_short_cond, entries_blocked=False)

    gate_long = (not USE_SMC_GATE) or smc["score_long"] >= GATE_MIN_SCORE
    gate_short = (not USE_SMC_GATE) or smc["score_short"] >= GATE_MIN_SCORE

    if USE_PULLBACK_ENTRY:
        trend_long_core = state["pending_dir"] == 1 and pullback_ok and st_bullish and htf_bullish and rsi_ok_long
        trend_short_core = state["pending_dir"] == -1 and pullback_ok and st_bearish and htf_bearish and rsi_ok_short
    else:
        trend_long_core, trend_short_core = base_long_cond, base_short_cond

    # TREND method (EMA-cross), gated by the SMC score
    long_cond = ENABLE_TREND and extension_ok and risk_ok and gate_long and trend_long_core
    short_cond = ENABLE_TREND and extension_ok and risk_ok and gate_short and trend_short_core

    # FORCED method (returns False when ENABLE_FORCE is off). Evaluated BEFORE the
    # SMC / breakout blocks because it can set force_skipped_today, which unlocks them.
    force_entry_now, force_direction, fc_info = compute_force_entry(
        state, bar_dt, bar, smc, h_dir, e_dir, htf_bullish, htf_bearish, extension_atr, risk_ok,
        st_flip_confirmed, bull_confirm, bear_confirm, pullback_ok,
    )
    force_long = force_entry_now and force_direction == 1
    force_short = force_entry_now and force_direction == -1

    # SMC / BREAKOUT lock: locked until the forced trade has closed, and only
    # sweeps / breakouts formed after the unlock count.
    smc_unlocked, min_incl, min_excl = smc_lock_status(state, bar_dt)
    lock_active = SMC_AFTER_FORCE and ENABLE_FORCE

    def _after_unlock(idx):
        t = df["datetime"].iloc[idx]
        return (min_incl is None or t >= min_incl) and (min_excl is None or t > min_excl)

    def _fresh(idx):                       # SMC sweeps
        if idx is None:
            return False
        return True if not lock_active else _after_unlock(idx)

    def _fresh_bk(idx):                    # breakouts (own on/off switch, same lock)
        if idx is None:
            return False
        if not BK_AFTER_FORCE or not lock_active:
            return True
        return _after_unlock(idx)

    fresh_low = _fresh(smc.get("sweep_low_bar"))
    fresh_high = _fresh(smc.get("sweep_high_bar"))
    fresh_bk_long = _fresh_bk(smc.get("bk_long_bar"))
    fresh_bk_short = _fresh_bk(smc.get("bk_short_bar"))
    bk_lock_ok = (not BK_AFTER_FORCE) or smc_unlocked

    vol_ok = (not REQUIRE_VOL_SPIKE) or smc["vol_spike"]
    smc_long = (ENABLE_SMC and smc_unlocked and risk_ok and smc["recent_sweep_low"] and fresh_low
                and bull_confirm and htf_bullish and rsi_ok_long and vol_ok
                and smc["score_long"] >= TRIG_MIN_SCORE)
    smc_short = (ENABLE_SMC and smc_unlocked and risk_ok and smc["recent_sweep_high"] and fresh_high
                 and bear_confirm and htf_bearish and rsi_ok_short and vol_ok
                 and smc["score_short"] >= TRIG_MIN_SCORE)

    # v4: market-structure BREAKOUT (BOS / CHoCH): HTF + RSI + score agreement
    bk_long = (ENABLE_BREAKOUT and bk_lock_ok and risk_ok and smc["recent_bk_long"] and fresh_bk_long
               and (not BK_ONLY_CHOCH or smc["bk_long_choch"]) and htf_bullish and rsi_ok_long
               and smc["score_long"] >= BK_MIN_SCORE)
    bk_short = (ENABLE_BREAKOUT and bk_lock_ok and risk_ok and smc["recent_bk_short"] and fresh_bk_short
                and (not BK_ONLY_CHOCH or smc["bk_short_choch"]) and htf_bearish and rsi_ok_short
                and smc["score_short"] >= BK_MIN_SCORE)

    info["pending_dir"] = state["pending_dir"]
    info["extension_atr"] = round(float(extension_atr), 3)
    info["extension_ok"] = bool(extension_ok)
    info["htf_dir"] = h_dir
    info["htf_ema_dir"] = e_dir
    info["st_dir"] = int(bar["st_dir"])
    info["smc_unlocked"] = bool(smc_unlocked)
    info["force_confirm"] = fc_info

    is_long = long_cond or smc_long or bk_long or force_long
    is_short = short_cond or smc_short or bk_short or force_short
    if not (is_long or is_short):
        return None, info

    sl_dist = min(max(bar["atr"] * SL_MULT, SL_MIN_PTS), SL_MAX_PTS)
    entry = close_
    is_choch = False

    if is_long:
        is_smc = smc_long and not long_cond
        is_bk = bk_long and not long_cond and not smc_long
        is_forced = force_long and not long_cond and not smc_long and not bk_long
        if is_smc and USE_STRUCTURE_SL and _ok(smc["sweep_low_px"]):
            sl_dist = min(max(close_ - smc["sweep_low_px"] + SL_BUFFER_PTS, SL_MIN_PTS), SL_MAX_PTS)
        if is_bk and _ok(smc["bk_long_lvl"]):
            sl_dist = min(max(close_ - smc["bk_long_lvl"] + SL_BUFFER_PTS, SL_MIN_PTS), SL_MAX_PTS)
            is_choch = bool(smc["bk_long_choch"])
        if is_forced:
            if FQ_FIXED_SL:
                sl_dist = FQ_SL_PTS
            elif FQ_STRUCT_SL and _ok(smc["sw_l"]):
                sl_dist = min(max(close_ - smc["sw_l"] + SL_BUFFER_PTS, SL_MIN_PTS), SL_MAX_PTS)
        side, sgn = "BUY", 1
    else:
        is_smc = smc_short and not short_cond
        is_bk = bk_short and not short_cond and not smc_short
        is_forced = force_short and not short_cond and not smc_short and not bk_short
        if is_smc and USE_STRUCTURE_SL and _ok(smc["sweep_high_px"]):
            sl_dist = min(max(smc["sweep_high_px"] - close_ + SL_BUFFER_PTS, SL_MIN_PTS), SL_MAX_PTS)
        if is_bk and _ok(smc["bk_short_lvl"]):
            sl_dist = min(max(smc["bk_short_lvl"] - close_ + SL_BUFFER_PTS, SL_MIN_PTS), SL_MAX_PTS)
            is_choch = bool(smc["bk_short_choch"])
        if is_forced:
            if FQ_FIXED_SL:
                sl_dist = FQ_SL_PTS
            elif FQ_STRUCT_SL and _ok(smc["sw_h"]):
                sl_dist = min(max(smc["sw_h"] - close_ + SL_BUFFER_PTS, SL_MIN_PTS), SL_MAX_PTS)
        side, sgn = "SELL", -1

    tp1_dist, tp2_dist = _tp_dists(sl_dist, forced=is_forced)
    sl = entry - sgn * sl_dist
    tp1 = entry + sgn * tp1_dist
    tp2 = entry + sgn * tp2_dist

    setup = "FORCED" if is_forced else "SMC" if is_smc else "BREAKOUT" if is_bk else "TREND"
    entry_dict = {
        "side": side, "setup": setup, "entry": float(entry), "sl": float(sl),
        "tp1": float(tp1), "tp2": float(tp2),
        "sl_dist": float(sl_dist), "tp1_dist": float(tp1_dist), "tp2_dist": float(tp2_dist),
        "forced": setup == "FORCED", "smc": setup == "SMC", "breakout": setup == "BREAKOUT",
        "choch": bool(is_choch),
        "pullback": USE_PULLBACK_ENTRY and setup == "TREND",
        "htf_dir": h_dir, "htf_ema_dir": e_dir, "st_dir": int(bar["st_dir"]),
        "force_confirm": fc_info,
    }
    return entry_dict, info


# ---------------------- SIGNAL-COUNT BACKTEST (last N signals) ----------------------
def run_signal_backtest(target_count=120, initial_days=30, max_days=730):
    """
    Replays the bot's own logic (Trend / SMC / Breakout / Forced, honouring the
    ENABLE_* switches, the forced confirmation layer and the SMC/Breakout-after-
    Forced lock) on closed bars only, with the same HTF handling, spread,
    cooldown, loss cap and SMC engine as live, until `target_count` signals
    are found. (Entries use the signal candle close.)
    """
    headers = _capital_session_headers()
    days = initial_days
    df = None
    start_idx = 0
    all_signals = []

    while True:
        end_date = pd.Timestamp.now(tz=FORCE_TIMEZONE).tz_localize(None)
        fetch_start = end_date - pd.Timedelta(days=days + 6)

        df = fetch_candles_range(TIMEFRAME, fetch_start, end_date, session_headers=headers)
        if len(df) > 1:
            df = df.iloc[:-1].reset_index(drop=True)  # drop the still-forming candle
        if len(df) < 50:
            if days >= max_days:
                return {"error": f"Not enough candles returned ({len(df)}) even at the {max_days}-day cap."}
            days = min(days * 2, max_days)
            continue

        add_indicators(df)
        if USE_HTF:
            htf_df = fetch_candles_range(HTF_TIMEFRAME, fetch_start, end_date, session_headers=headers)
            df = attach_htf_direction(df, htf_df)
        else:
            df["htf_st_dir"] = 0
        if USE_HTF_EMA:
            ema_df = fetch_candles_range(HTF_EMA_TIMEFRAME, fetch_start, end_date, session_headers=headers)
            df = attach_htf_ema(df, ema_df)
        else:
            df["htf_ema_dir"] = 0

        cutoff = end_date - pd.Timedelta(days=days)
        cutoff_matches = df.index[df["datetime"] >= cutoff]
        start_idx = int(cutoff_matches[0]) if len(cutoff_matches) else max(0, len(df) - 1)
        start_idx = max(start_idx, 1)

        bt = fresh_state()
        engine = SMCEngine(df)
        all_signals = []
        open_signal_idx = None
        last_exit_idx = None

        for i in range(len(df)):
            smc = engine.step(i)
            if i < start_idx:
                continue

            bar = df.iloc[i]
            bar_dt = bar["datetime"]
            roll_daily_guarantee_state(bt, bar_dt)

            if bt["position"] is not None:
                manage_position(bt, bar, silent=True)
                if bt["position"] is None:
                    last_exit_idx = i
                    if open_signal_idx is not None:
                        closed = bt["history"][0]
                        all_signals[open_signal_idx].update({
                            "status": "closed", "exit": closed["exit"], "result": closed["result"],
                            "points": closed["points"], "pnl": closed["pnl"],
                        })
                        open_signal_idx = None
                continue  # no new entry on a bar where a position was open

            bars_since_exit = None if last_exit_idx is None else i - last_exit_idx
            entry, _info = evaluate_entry(bt, df, i, smc, bars_since_exit)
            if entry:
                commit_entry(bt, entry, str(bar_dt))
                engine.reset_sweeps()
                all_signals.append({
                    "entry_time": str(bar_dt), "side": entry["side"], "setup": entry["setup"],
                    "entry": round(entry["entry"], 2), "sl": round(entry["sl"], 2),
                    "tp1": round(entry["tp1"], 2), "tp2": round(entry["tp2"], 2),
                    "forced": entry["forced"], "smc": entry["smc"], "breakout": entry["breakout"],
                    "pullback": entry["pullback"],
                    "status": "open", "exit": None, "result": None, "points": None, "pnl": None,
                })
                open_signal_idx = len(all_signals) - 1

        if len(all_signals) >= target_count or days >= max_days:
            break
        days = min(days * 2, max_days)

    last_signals = all_signals[-target_count:] if len(all_signals) > target_count else all_signals
    closed = [s for s in last_signals if s["status"] == "closed"]
    wins = sum(1 for s in closed if s["pnl"] is not None and s["pnl"] > 0)
    losses = len(closed) - wins
    net_pnl = sum(s["pnl"] for s in closed) if closed else 0.0
    win_rate = round((wins / len(closed) * 100), 1) if closed else 0
    pnl_values = [s["pnl"] for s in closed]

    by_setup = {}
    for name in ("TREND", "SMC", "BREAKOUT", "FORCED"):
        grp = [s for s in closed if s["setup"] == name]
        by_setup[name] = {"n": len(grp), "wins": sum(1 for s in grp if s["pnl"] > 0),
                          "net_pnl": round(sum(s["pnl"] for s in grp), 2)}

    return {
        "requested_signal_count": target_count,
        "signals_found_in_window": len(all_signals),
        "signals_returned": len(last_signals),
        "days_scanned": days,
        "data_covers_from": str(df.iloc[start_idx]["datetime"]),
        "data_covers_to": str(df.iloc[-1]["datetime"]),
        "closed_trades": len(closed),
        "still_open": len(last_signals) - len(closed),
        "wins": wins, "losses": losses, "win_rate": win_rate,
        "net_pnl": round(net_pnl, 2),
        "best_trade": max(pnl_values) if pnl_values else None,
        "worst_trade": min(pnl_values) if pnl_values else None,
        "by_setup": by_setup,
        "signals": last_signals,
    }


# ---------------------- CORE CHECK ----------------------
def _check_impl():
    if not (CAPITAL_API_KEY and CAPITAL_IDENTIFIER and CAPITAL_PASSWORD) or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return jsonify({"error": "Missing required environment variables"}), 500

    headers = _capital_session_headers()          # one session reused for every request below
    df = fetch_candles(TIMEFRAME, outputsize=1000, session_headers=headers)
    add_indicators(df)

    # Newest candle is still forming: NEW SIGNALS use the last CLOSED bar only;
    # the forming candle is only used to catch SL/TP touches.
    live = df.iloc[-1]
    sig_df = df.iloc[:-1].reset_index(drop=True)
    if len(sig_df) < 3:
        return jsonify({"error": "Not enough closed candles returned."}), 500
    last = sig_df.iloc[-1]
    bar_time = str(last["datetime"])

    state = load_state()
    result = {"bar_time": bar_time, "live_bar_time": str(live["datetime"]), "event": None}

    last_closed_str = state.get("last_closed_bar_time")
    if last_closed_str:
        closed_backlog = sig_df[sig_df["datetime"] > pd.to_datetime(last_closed_str)]
    else:
        closed_backlog = sig_df.iloc[0:0]

    any_managed_event = False
    flat_before_signal_bar = None

    # (a) backfill closed bars not processed yet
    for _, bar in closed_backlog.iterrows():
        if str(bar["datetime"]) == bar_time:
            flat_before_signal_bar = state["position"] is None
        roll_daily_guarantee_state(state, bar["datetime"])
        if state["position"] is not None:
            any_managed_event = manage_position(state, bar) or any_managed_event
        state["last_closed_bar_time"] = str(bar["datetime"])

    if flat_before_signal_bar is None:
        flat_before_signal_bar = state["position"] is None
    if state.get("last_closed_bar_time") is None:
        state["last_closed_bar_time"] = bar_time
    roll_daily_guarantee_state(state, last["datetime"])

    # (b) always re-check the forming candle for intrabar SL/TP touches
    if state["position"] is not None:
        any_managed_event = manage_position(state, live) or any_managed_event

    if any_managed_event:
        result["event"] = "position_update"
    save_state(state)

    weekend_now, outside_now, day_now, month_now, blocked_now = is_new_entries_blocked(last["datetime"])
    if blocked_now:
        state["last_signal_bar"] = bar_time
        state["pending_dir"] = None
        state["pending_bar_time"] = None
        result["weekend_skipped"] = weekend_now
        result["trading_hours_skipped"] = outside_now
        result["day_skipped"] = day_now
        result["month_skipped"] = month_now
        save_state(state)

    elif state.get("last_signal_bar") != bar_time:
        state["last_signal_bar"] = bar_time

        if flat_before_signal_bar and state["position"] is None:
            if USE_HTF:
                htf_df = fetch_candles(HTF_TIMEFRAME, outputsize=500, session_headers=headers)
                sig_df = attach_htf_direction(sig_df, htf_df)
            else:
                sig_df["htf_st_dir"] = 0
            if USE_HTF_EMA:
                ema_df = fetch_candles(HTF_EMA_TIMEFRAME, outputsize=500, session_headers=headers)
                sig_df = attach_htf_ema(sig_df, ema_df)
            else:
                sig_df["htf_ema_dir"] = 0

            # Replay the SMC + market-structure engine over the fetched window.
            # Entries wipe the sweep/breakout memory, so re-apply those wipes at
            # the stored entry times.
            engine = SMCEngine(sig_df)
            reset_times = set(state.get("smc_reset_times", []))
            smc = None
            for j in range(len(sig_df)):
                smc = engine.step(j)
                if str(sig_df.at[j, "datetime"]) in reset_times and j < len(sig_df) - 1:
                    engine.reset_sweeps()

            bars_since_exit = None
            if state.get("last_exit_bar_time"):
                exit_ts = pd.to_datetime(state["last_exit_bar_time"])
                bars_since_exit = int((sig_df["datetime"] > exit_ts).sum())

            i = len(sig_df) - 1
            entry, info = evaluate_entry(state, sig_df, i, smc, bars_since_exit)
            result["pending"] = {
                "dir": state["pending_dir"],
                "extension_atr": info.get("extension_atr"),
                "extension_ok": info.get("extension_ok"),
            }
            result["smc"] = {"score_long": smc["score_long"], "score_short": smc["score_short"],
                             "structure": smc["struct_dir"], "ms_dir": smc["ms_dir"],
                             "unlocked": info.get("smc_unlocked"),
                             "killzone": smc.get("killzone")}
            result["htf_ema_dir"] = info.get("htf_ema_dir")
            result["force"] = info.get("force_confirm")

            if entry:
                # how long after the signal candle closed are we?
                bar_close_dt = last["datetime"] + pd.Timedelta(minutes=_INTERVAL_MINUTES.get(TIMEFRAME, 5))
                now_local = pd.Timestamp.now(tz=FORCE_TIMEZONE).tz_localize(None)
                delay_sec = max(0.0, (now_local - bar_close_dt).total_seconds())

                entry_time_for_pos = bar_time
                if ENTRY_MODE == "live":
                    quote = fetch_live_quote(headers)
                    if quote is None:   # fall back to the forming candle
                        live_bid = float(live["close"])
                        live_ask = float(live["close_ask"]) if "close_ask" in live.index else live_bid
                        quote = (live_bid, live_ask)
                    entry = apply_live_entry(entry, quote[0], quote[1])
                    # the forming candle already contains price action from before our entry,
                    # so only judge SL/TP from the NEXT candle on
                    entry_time_for_pos = str(live["datetime"])

                commit_entry(state, entry, bar_time, entry_time=entry_time_for_pos)
                if entry["setup"] == "BREAKOUT":
                    tag = "(Breakout CHoCH)" if entry.get("choch") else "(Breakout BOS)"
                else:
                    tag = {"FORCED": "(Forced Daily)", "SMC": "(SMC Sweep)"}.get(
                        entry["setup"], "(Trend, Pullback)" if entry["pullback"] else "(Trend)")
                htf_line = f"HTF Supertrend ({HTF_TIMEFRAME}): {trend_arrow(entry['htf_dir'])}" if USE_HTF else ""
                msg = build_entry_message(entry, smc, bar_time, delay_sec, tag, htf_line)
                send_telegram(msg)
                result.update({
                    "event": "entry", "side": entry["side"], "setup": entry["setup"],
                    "forced": entry["forced"], "smc_entry": entry["smc"],
                    "breakout_entry": entry["breakout"], "choch": entry.get("choch", False),
                    "pullback": entry["pullback"],
                    "message": msg, "entry": entry["entry"], "sl": entry["sl"],
                    "tp1": entry["tp1"], "tp2": entry["tp2"],
                    "signal_close": entry.get("signal_close"), "delay_sec": round(delay_sec, 1),
                    "entry_mode": ENTRY_MODE,
                })

        save_state(state)

    state = load_state()
    result["position"] = state.get("position")
    result["trade_methods"] = {"trend": ENABLE_TREND, "smc": ENABLE_SMC,
                               "breakout": ENABLE_BREAKOUT, "forced": ENABLE_FORCE}
    result["smc_after_force"] = SMC_AFTER_FORCE
    if result.get("force") is not None:
        result["force_status"] = _force_status_text(result["force"], state)

    if _notify_requested():
        send_telegram(build_check_telegram_message(result, state))
        result["telegram_notified"] = True

    return jsonify(result)


@app.route("/check", methods=["GET"])
def check():
    # one /check at a time (cron + background scheduler must not overlap)
    with _CHECK_LOCK:
        return _check_impl()


def _force_confirmation_config():
    enabled_checks = (int(FC_EMA_ALIGN) + int(FC_PRICE_SIDE) + int(FC_HTF) + int(FC_ST_HOLD)
                      + int(FC_CANDLE) + int(FC_PULLBACK) + int(FC_MIN_SCORE > 0))
    return {
        "ema_align": FC_EMA_ALIGN, "price_side": FC_PRICE_SIDE, "htf": FC_HTF,
        "st_hold": FC_ST_HOLD, "candle": FC_CANDLE, "pullback": FC_PULLBACK,
        "min_score": FC_MIN_SCORE,
        "enabled_checks": enabled_checks,
        "min_confirms": min(FC_MIN_CONFIRMS, enabled_checks) if enabled_checks else 0,
    }


def _breakout_config():
    return {
        "enabled": ENABLE_BREAKOUT, "ms_swing": MS_SWING,
        "confirmation": "Wicks" if MS_USE_WICKS else "Candle Close",
        "only_choch": BK_ONLY_CHOCH, "valid_bars": BK_VALID_BARS,
        "min_score": BK_MIN_SCORE, "after_force": BK_AFTER_FORCE,
        "ms_score_point": USE_MS_SCORE,
    }


@app.route("/stats", methods=["GET"])
def stats():
    state = load_state()
    s = state["stats"]
    win_rate = (s["wins"] / s["total_trades"] * 100) if s["total_trades"] else 0
    selected_days = [name for name, flag in _DAY_LABEL_FLAGS if flag]
    payload = {
        "position": state["position"],
        "win_rate": round(win_rate, 1),
        "total_trades": s["total_trades"],
        "wins": s["wins"], "losses": s["losses"],
        "net_pnl": round(s["sum_pnl"], 2),
        "best_trade": s["best_trade"], "worst_trade": s["worst_trade"],
        "setup_stats": {k: s.get(k, 0) for k in
                        ("trend_n", "trend_w", "smc_n", "smc_w", "bk_n", "bk_w", "forced_n", "forced_w")},
        "trade_methods": {"trend": ENABLE_TREND, "smc": ENABLE_SMC,
                          "breakout": ENABLE_BREAKOUT, "forced": ENABLE_FORCE},
        "breakout": _breakout_config(),
        "smc_lock": {
            "enabled": bool(SMC_AFTER_FORCE and ENABLE_FORCE),
            "forced_fired_today": state.get("force_fired_today", False),
            "forced_closed_today": state.get("force_closed_today", False),
            "forced_skipped_today": state.get("force_skipped_today", False),
        },
        "recent_log": state["history"][:10],
        "daily_guarantee": {
            "enabled": ENABLE_FORCE,
            "force_hour": FORCE_HOUR, "force_minute": FORCE_MINUTE,
            "force_timezone": FORCE_TIMEZONE,
            "current_day": state.get("current_day"),
            "traded_today": state.get("traded_today"),
            "force_attempted_today": state.get("force_attempted_today"),
            "force_skipped_today": state.get("force_skipped_today", False),
            "require_quality_filters": FORCE_REQUIRE_QUALITY_FILTERS,
            "hard_cutoff_hour": FORCE_HARD_HOUR, "hard_cutoff_minute": FORCE_HARD_MINUTE,
            "skip_if_never_valid": FORCE_SKIP_IF_NEVER_VALID,
            "confirmation": _force_confirmation_config(),
            "quality": {
                "vote": FQ_VOTE, "wait_pullback": FQ_WAIT_PULL, "pullback_atr": FQ_PULL_ATR,
                "structure_sl": FQ_STRUCT_SL, "fixed_sl": FQ_FIXED_SL, "fixed_sl_pts": FQ_SL_PTS,
                "use_rr": FQ_USE_RR, "rr": FQ_RR,
            },
        },
        "risk_guard": {
            "losses_today": state.get("losses_today", 0),
            "max_losses_per_day": MAX_LOSSES_PER_DAY,
            "cooldown_bars": COOLDOWN_BARS,
        },
        "pending_signal": {"dir": state.get("pending_dir"), "armed_bar_time": state.get("pending_bar_time")},
        "weekend_guard": {"enabled": DISABLE_WEEKEND_SIGNALS},
        "month_end_pause": {"enabled": USE_MONTH_END_PAUSE, "days": MONTH_END_PAUSE_DAYS},
        "trading_hours": {
            "enabled": USE_TRADING_HOURS,
            "start_hour": TRADING_START_HOUR, "start_minute": TRADING_START_MINUTE,
            "end_hour": TRADING_END_HOUR, "end_minute": TRADING_END_MINUTE,
            "timezone": FORCE_TIMEZONE,
        },
        "day_filter": {"enabled": USE_DAY_FILTER, "selected_days": selected_days, "timezone": FORCE_TIMEZONE},
    }
    if _notify_requested():
        send_telegram(build_stats_telegram_message(payload, state))
        payload["telegram_notified"] = True
    return jsonify(payload)


@app.route("/signals", methods=["GET"])
def signals_history():
    """GET /signals?count=120[&notify=true] -- replay the bot's logic on history."""
    if not (CAPITAL_API_KEY and CAPITAL_IDENTIFIER and CAPITAL_PASSWORD):
        return jsonify({"error": "Missing Capital.com credentials (CAPITAL_API_KEY / CAPITAL_IDENTIFIER / CAPITAL_PASSWORD)"}), 500

    count = int(request.args.get("count", 120))
    try:
        result = run_signal_backtest(target_count=count)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if "error" in result:
        return jsonify(result), 400

    if _notify_requested():
        bs = result["by_setup"]
        msg = (
            f"📊 [Last {result['signals_returned']} Signals] XAUUSD\n"
            f"Scanned back {result['days_scanned']}d "
            f"({result['closed_trades']} closed, {result['still_open']} still open)\n"
            f"Win rate: {result['win_rate']}% ({result['wins']}W / {result['losses']}L)\n"
            f"Net P&L: {'+' if result['net_pnl'] >= 0 else '-'}${abs(result['net_pnl']):.2f}\n"
            f"Trend {bs['TREND']['wins']}/{bs['TREND']['n']} | SMC {bs['SMC']['wins']}/{bs['SMC']['n']} | "
            f"Breakout {bs['BREAKOUT']['wins']}/{bs['BREAKOUT']['n']} | "
            f"Forced {bs['FORCED']['wins']}/{bs['FORCED']['n']}\n"
            f"Methods: {_methods_text()}"
        )
        send_telegram(msg)
        result["telegram_notified"] = True
    return jsonify(result)


@app.route("/test", methods=["GET"])
def test_signal():
    if not (CAPITAL_API_KEY and CAPITAL_IDENTIFIER and CAPITAL_PASSWORD) or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return jsonify({"error": "Missing required environment variables"}), 500

    df = fetch_candles(TIMEFRAME, outputsize=100)
    df["atr"] = atr(df, ATR_LEN)
    last = df.iloc[-1]
    entry = last["close"]
    sl_dist = min(max(last["atr"] * SL_MULT, SL_MIN_PTS), SL_MAX_PTS)
    sl = entry - sl_dist
    tp1_dist, tp2_dist = _tp_dists(sl_dist)
    if PNL_MODE == "tp1_only":
        tp_txt = f"TP: {entry + tp1_dist:.2f}"
    else:
        tp_txt = f"TP1: {entry + tp1_dist:.2f}\nTP2: {entry + tp2_dist:.2f}"
    msg = (
        f"[TEST] XAUUSD BUY signal (Trend)\n"
        f"Entry: {entry:.2f}\nSL: {sl:.2f}\n"
        f"{tp_txt}\n"
        f"Bar: {last['datetime']} ({FORCE_TIMEZONE})\n"
        f"(This is a forced test message, not a real signal)"
    )
    send_telegram(msg)
    return jsonify({"status": "test message sent", "message": msg})


@app.route("/capital-status", methods=["GET"])
def capital_status():
    if not (CAPITAL_API_KEY and CAPITAL_IDENTIFIER and CAPITAL_PASSWORD):
        return jsonify({"configured": False, "error": "CAPITAL_API_KEY / CAPITAL_IDENTIFIER / CAPITAL_PASSWORD not fully set"}), 500
    try:
        headers = _capital_session_headers()
        r = requests.get(
            f"{CAPITAL_BASE_URL}/api/v1/prices/{SYMBOL}",
            headers=headers, params={"resolution": "MINUTE", "max": 1}, timeout=15,
        )
        symbol_available = r.status_code == 200 and bool(r.json().get("prices"))
        quote = fetch_live_quote(headers)
    except Exception as e:
        return jsonify({"configured": True, "connected": False, "error": str(e)}), 500
    return jsonify({
        "configured": True, "connected": True, "base_url": CAPITAL_BASE_URL,
        "symbol": SYMBOL, "symbol_available": symbol_available,
        "live_quote": {"bid": quote[0], "ask": quote[1]} if quote else None,
    })


@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "synced_with": "Gold Signal Terminal v4.0 (Trend + SMC + Flow Proxy + HTF EMA + MS Breakout + Forced)",
        "data_provider": "Capital.com",
        "capital_configured": bool(CAPITAL_API_KEY and CAPITAL_IDENTIFIER and CAPITAL_PASSWORD),
        "capital_base_url": CAPITAL_BASE_URL,
        "symbol": SYMBOL,
        "timeframe": TIMEFRAME,
        "signals_evaluated_on": "last closed bar",
        "trade_methods": {"trend": ENABLE_TREND, "smc": ENABLE_SMC,
                          "breakout": ENABLE_BREAKOUT, "forced": ENABLE_FORCE},
        "smc_after_force": SMC_AFTER_FORCE,
        "breakout": _breakout_config(),
        "supertrend": f"ATR {ST_ATR_PERIOD} / factor {ST_FACTOR}",
        "rsi": f"len {RSI_LEN}, block buys > {RSI_OB}, block sells < {RSI_OS}",
        "ema": f"{FAST_LEN}/{SLOW_LEN}",
        "use_htf": USE_HTF,
        "htf": f"{HTF_TIMEFRAME} ATR {HTF_ATR_PERIOD} / factor {HTF_FACTOR}" if USE_HTF else None,
        "htf_ema": f"{HTF_EMA_TIMEFRAME} EMA {HTF_EMA_LEN}" if USE_HTF_EMA else None,
        "st_confirm_bars": ST_CONFIRM_BARS,
        "smc": {
            "gate": USE_SMC_GATE, "gate_min_score": GATE_MIN_SCORE,
            "trigger": ENABLE_SMC, "trigger_min_score": TRIG_MIN_SCORE,
            "swing_len": SWING_LEN, "sweep_lookback": SWEEP_LOOKBACK,
            "structure_sl": USE_STRUCTURE_SL, "flow_proxy": USE_FLOW,
            "score_max": 8, "trendline_point": USE_TL_SCORE, "killzone_point": USE_KZ_SCORE,
            "market_structure_point": USE_MS_SCORE,
        },
        "use_pullback_entry": USE_PULLBACK_ENTRY,
        "pullback_max_atr": PULLBACK_MAX_ATR,
        "pullback_timeout_bars": PULLBACK_TIMEOUT_BARS,
        "use_extension_filter": USE_EXTENSION_FILTER,
        "max_extension_atr": MAX_EXTENSION_ATR,
        "risk": {"sl_mult": SL_MULT, "sl_min": SL_MIN_PTS, "sl_max": SL_MAX_PTS,
                 "rr1": RR1, "rr2": RR2, "tp1_pts": TP1_PTS, "lock_pts": LOCK_PTS,
                 "spread_pts": SPREAD_PTS, "lot": LOT_SIZE, "pnl_mode": PNL_MODE},
        "execution": {"entry_mode": ENTRY_MODE, "max_chase_pts": MAX_CHASE_PTS,
                      "auto_check": AUTO_CHECK, "auto_check_delay_sec": AUTO_CHECK_DELAY_SEC},
        "risk_guard": {"max_losses_per_day": MAX_LOSSES_PER_DAY, "cooldown_bars": COOLDOWN_BARS},
        "guarantee_daily_trade": ENABLE_FORCE,
        "force": f"{FORCE_HOUR:02d}:{FORCE_MINUTE:02d} {FORCE_TIMEZONE}, hard {FORCE_HARD_HOUR:02d}:{FORCE_HARD_MINUTE:02d}",
        "force_require_quality_filters": FORCE_REQUIRE_QUALITY_FILTERS,
        "force_skip_if_never_valid": FORCE_SKIP_IF_NEVER_VALID,
        "force_confirmation": _force_confirmation_config(),
        "force_quality": {"vote": FQ_VOTE, "wait_pullback": FQ_WAIT_PULL, "pullback_atr": FQ_PULL_ATR,
                          "structure_sl": FQ_STRUCT_SL, "fixed_sl": FQ_FIXED_SL, "fixed_sl_pts": FQ_SL_PTS,
                          "use_rr": FQ_USE_RR, "rr": FQ_RR},
        "disable_weekend_signals": DISABLE_WEEKEND_SIGNALS,
        "trading_hours": f"{TRADING_START_HOUR:02d}:{TRADING_START_MINUTE:02d}-{TRADING_END_HOUR:02d}:{TRADING_END_MINUTE:02d}" if USE_TRADING_HOURS else None,
        "selected_days": [name for name, flag in _DAY_LABEL_FLAGS if flag] if USE_DAY_FILTER else None,
        "month_end_pause_days": MONTH_END_PAUSE_DAYS if USE_MONTH_END_PAUSE else None,
        "dashboard": "/dashboard",
        "signals_endpoint": "/signals?count=120",
    })


@app.route("/dashboard", methods=["GET"])
def dashboard():
    return Response(inject_ea_ui(DASHBOARD_HTML), mimetype="text/html")


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>XAUUSD Signal Desk</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root{
    --bg:#0b0e11;
    --surface:#12161c;
    --surface-2:#181e26;
    --border:#242b34;
    --gold:#d4af6a;
    --gold-dim:#8a7346;
    --gold-glow:rgba(212,175,106,.16);
    --buy:#3fbf7f;
    --buy-glow:rgba(63,191,127,.14);
    --sell:#e0574c;
    --sell-glow:rgba(224,87,76,.14);
    --text:#eef1f5;
    --text-dim:#8b93a1;
    --text-faint:#5b6472;
    --mono:'JetBrains Mono',monospace;
    --sans:'Inter',sans-serif;
    --display:'Space Grotesk',sans-serif;
  }
  *{box-sizing:border-box;}
  body{
    margin:0;
    background:
      radial-gradient(circle at 12% -10%, rgba(212,175,106,.10), transparent 45%),
      radial-gradient(circle at 100% 0%, rgba(63,191,127,.06), transparent 40%),
      var(--bg);
    color:var(--text);
    font-family:var(--sans);
    min-height:100vh;
    padding:28px 18px 60px;
  }
  .wrap{max-width:920px;margin:0 auto;}

  header{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;}
  .brand{display:flex;align-items:center;gap:12px;}
  .brand .mark{
    width:38px;height:38px;border-radius:10px;
    background:linear-gradient(155deg, var(--gold), #a7823f);
    display:flex;align-items:center;justify-content:center;
    font-family:var(--display);font-weight:700;color:#0b0e11;font-size:15px;
    box-shadow:0 0 0 1px rgba(212,175,106,.35), 0 8px 20px -6px rgba(212,175,106,.5);
  }
  .brand h1{font-family:var(--display);font-size:19px;margin:0;font-weight:600;letter-spacing:.2px;}
  .brand .sub{font-family:var(--mono);font-size:11px;color:var(--text-faint);letter-spacing:.4px;text-transform:uppercase;}
  .live-pill{
    display:flex;align-items:center;gap:7px;
    font-family:var(--mono);font-size:11.5px;color:var(--text-dim);
    background:var(--surface);border:1px solid var(--border);
    padding:7px 12px;border-radius:100px;
  }
  .dot{width:7px;height:7px;border-radius:50%;background:var(--buy);box-shadow:0 0 0 3px var(--buy-glow);animation:pulse 2s infinite;}
  @keyframes pulse{0%,100%{opacity:1;}50%{opacity:.4;}}

  .divider{display:flex;align-items:flex-end;gap:3px;height:34px;margin:22px 0 26px;opacity:.9;}
  .divider .bar{flex:1;max-width:9px;border-radius:2px 2px 0 0;background:var(--border);}
  .divider .bar.up{background:linear-gradient(180deg, var(--buy), transparent);}
  .divider .bar.down{background:linear-gradient(180deg, var(--sell), transparent);}
  .divider .bar.gold{background:linear-gradient(180deg, var(--gold), transparent);}

  .actions{display:grid;grid-template-columns:1fr 1fr;gap:16px;}
  @media (max-width:600px){.actions{grid-template-columns:1fr;}}
  .card{
    background:linear-gradient(180deg, var(--surface), var(--surface-2));
    border:1px solid var(--border);border-radius:14px;padding:20px;
    display:flex;flex-direction:column;gap:14px;
  }
  .card h2{font-family:var(--display);font-size:15px;margin:0;font-weight:600;}
  .card p.desc{margin:0;font-size:12.5px;color:var(--text-dim);line-height:1.5;}
  .toggle-row{display:flex;align-items:center;justify-content:space-between;gap:10px;}
  .toggle-label{font-size:12.5px;color:var(--text-dim);display:flex;align-items:center;gap:7px;}
  .toggle-label svg{width:14px;height:14px;opacity:.8;}
  .switch{position:relative;width:38px;height:22px;flex:none;}
  .switch input{opacity:0;width:0;height:0;}
  .slider{position:absolute;inset:0;background:#252b34;border-radius:20px;cursor:pointer;transition:.2s;border:1px solid var(--border);}
  .slider::before{content:"";position:absolute;width:16px;height:16px;left:2px;top:2px;background:var(--text-faint);border-radius:50%;transition:.2s;}
  .switch input:checked + .slider{background:var(--gold-glow);border-color:var(--gold-dim);}
  .switch input:checked + .slider::before{transform:translateX(16px);background:var(--gold);}
  button.run{
    margin-top:auto;
    background:var(--gold);color:#141008;border:none;border-radius:9px;
    font-family:var(--sans);font-weight:600;font-size:13.5px;
    padding:11px 16px;cursor:pointer;transition:.15s;
    display:flex;align-items:center;justify-content:center;gap:8px;
  }
  button.run:hover{filter:brightness(1.08);transform:translateY(-1px);}
  button.run:active{transform:translateY(0);}
  button.run:disabled{opacity:.55;cursor:progress;transform:none;}
  button.run.secondary{background:transparent;border:1px solid var(--gold-dim);color:var(--gold);}
  .spinner{width:13px;height:13px;border-radius:50%;border:2px solid rgba(20,16,8,.35);border-top-color:#141008;animation:spin .7s linear infinite;display:none;}
  button.run.loading .spinner{display:inline-block;}
  @keyframes spin{to{transform:rotate(360deg);}}
  .field-row{display:flex;align-items:center;justify-content:space-between;gap:10px;}
  .field-row label{font-size:12.5px;color:var(--text-dim);}
  .field-row input[type="number"]{
    width:70px;background:var(--surface-2);border:1px solid var(--border);color:var(--text);
    font-family:var(--mono);font-size:13px;border-radius:7px;padding:6px 8px;text-align:right;
  }

  .results{margin-top:20px;}
  .empty{
    border:1px dashed var(--border);border-radius:14px;padding:32px 20px;
    text-align:center;color:var(--text-faint);font-size:13px;font-family:var(--mono);
  }
  .panel{
    background:var(--surface);border:1px solid var(--border);border-radius:14px;
    overflow:hidden;
  }
  .panel-head{
    display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;
    padding:14px 18px;border-bottom:1px solid var(--border);background:var(--surface-2);
  }
  .panel-head .title{font-family:var(--display);font-size:13.5px;font-weight:600;display:flex;align-items:center;gap:9px;}
  .badge{
    font-family:var(--mono);font-size:10.5px;font-weight:600;letter-spacing:.4px;
    padding:3px 9px;border-radius:100px;text-transform:uppercase;
  }
  .badge.buy{background:var(--buy-glow);color:var(--buy);}
  .badge.sell{background:var(--sell-glow);color:var(--sell);}
  .badge.neutral{background:var(--gold-glow);color:var(--gold);}
  .badge.muted{background:#20262e;color:var(--text-faint);}
  .timestamp{font-family:var(--mono);font-size:11px;color:var(--text-faint);}

  .panel-body{padding:18px;}
  .grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;}
  .grid5{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;}
  @media (max-width:560px){.grid4{grid-template-columns:repeat(2,1fr);} .grid5{grid-template-columns:repeat(2,1fr);}}
  .stat-box{background:var(--surface-2);border:1px solid var(--border);border-radius:10px;padding:12px;}
  .stat-box .k{font-size:10.5px;color:var(--text-faint);text-transform:uppercase;letter-spacing:.4px;margin-bottom:5px;}
  .stat-box .v{font-family:var(--mono);font-size:16px;font-weight:600;}
  .v.pos{color:var(--buy);} .v.neg{color:var(--sell);} .v.gold{color:var(--gold);}

  .kv{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--border);font-size:12.5px;}
  .kv:last-child{border-bottom:none;}
  .kv .k{color:var(--text-dim);}
  .kv .v{font-family:var(--mono);font-weight:600;}

  table{width:100%;border-collapse:collapse;margin-top:6px;font-size:12px;}
  thead th{
    text-align:left;color:var(--text-faint);font-weight:500;font-size:10.5px;
    text-transform:uppercase;letter-spacing:.3px;padding:6px 8px;border-bottom:1px solid var(--border);
  }
  tbody td{padding:8px;border-bottom:1px solid var(--border);font-family:var(--mono);}
  tbody tr:last-child td{border-bottom:none;}
  .side-tag{font-weight:700;font-size:11px;}
  .side-tag.buy{color:var(--buy);} .side-tag.sell{color:var(--sell);}
  .scroll-x{overflow-x:auto;}

  .section-label{font-size:11px;text-transform:uppercase;letter-spacing:.5px;color:var(--text-faint);margin:18px 0 8px;font-family:var(--mono);}
  .error-box{background:var(--sell-glow);border:1px solid rgba(224,87,76,.3);color:#ff9d95;padding:12px 16px;border-radius:10px;font-size:12.5px;font-family:var(--mono);}

  footer{text-align:center;margin-top:34px;font-size:11px;color:var(--text-faint);font-family:var(--mono);}
</style>
</head>
<body>
<div class="wrap">

  <header>
    <div class="brand">
      <div class="mark">Au</div>
      <div>
        <h1>XAUUSD Signal Desk</h1>
        <div class="sub">Trend + SMC + Breakout + Flow proxy + HTF EMA engine</div>
      </div>
    </div>
    <div class="live-pill"><span class="dot"></span> engine online</div>
  </header>

  <div class="divider" id="divider"></div>

  <div class="actions">
    <div class="card">
      <h2>Run Check</h2>
      <p class="desc">Pulls the latest bar, evaluates entry/exit conditions and updates any open position.</p>
      <div class="toggle-row">
        <span class="toggle-label">Send result to Telegram</span>
        <label class="switch"><input type="checkbox" id="notifyCheck"><span class="slider"></span></label>
      </div>
      <button class="run" id="btnCheck" onclick="runCheck()">
        <span class="spinner"></span><span class="label">Run Check</span>
      </button>
    </div>

    <div class="card">
      <h2>Get Stats</h2>
      <p class="desc">Win rate, net P&amp;L, open position and the daily-trade-guarantee status.</p>
      <div class="toggle-row">
        <span class="toggle-label">Send result to Telegram</span>
        <label class="switch"><input type="checkbox" id="notifyStats"><span class="slider"></span></label>
      </div>
      <button class="run secondary" id="btnStats" onclick="runStats()">
        <span class="spinner"></span><span class="label">Get Stats</span>
      </button>
    </div>

    <div class="card">
      <h2>Last N Signals</h2>
      <p class="desc">Walks back through history (past the 1000-candle-per-request cap, as far as needed) and replays the bot's own logic until it has this many trade signals, then reports the result.</p>
      <div class="field-row">
        <label for="signalCount">How many signals</label>
        <input type="number" id="signalCount" value="120" min="1" max="1000" step="1">
      </div>
      <div class="toggle-row">
        <span class="toggle-label">Send result to Telegram</span>
        <label class="switch"><input type="checkbox" id="notifySignals"><span class="slider"></span></label>
      </div>
      <button class="run secondary" id="btnSignals" onclick="runSignals()">
        <span class="spinner"></span><span class="label">Get Last N Signals</span>
      </button>
    </div>
  </div>

  <div class="results" id="results">
    <div class="empty">Run a check, pull stats, or fetch signal history to see live output here.</div>
  </div>

  <footer>state persists server-side · times shown in bot's FORCE_TIMEZONE</footer>
</div>

<script>
function buildDivider(){
  const el = document.getElementById('divider');
  const pattern = ['gold','up','up','down','up','down','down','up','gold','up','down','up','up','gold','down','up','down','up','gold','up'];
  el.innerHTML = pattern.map((cls,i)=>{
    const h = 8 + Math.round(Math.sin(i*1.3)*8 + 14);
    return `<div class="bar ${cls}" style="height:${h}px"></div>`;
  }).join('');
}
buildDivider();

function setLoading(btn, loading){
  btn.disabled = loading;
  btn.classList.toggle('loading', loading);
}

function fmtMoney(v){
  if(v === null || v === undefined) return '—';
  const s = v >= 0 ? '+' : '';
  return `${s}$${Number(v).toFixed(2)}`;
}
function fmtPrice(v){
  if(v === null || v === undefined) return '—';
  return Number(v).toFixed(2);
}
function esc(s){
  return String(s).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
}
function arrow(d){ return d === 1 ? '▲' : d === -1 ? '▼' : '→'; }

async function runCheck(){
  const btn = document.getElementById('btnCheck');
  const notify = document.getElementById('notifyCheck').checked;
  setLoading(btn, true);
  try{
    const res = await fetch(`/check?notify=${notify ? 1 : 0}`);
    const data = await res.json();
    if(!res.ok){ renderError(data.error || 'Request failed'); return; }
    renderCheck(data);
  }catch(e){
    renderError('Could not reach the server: ' + e.message);
  }finally{
    setLoading(btn, false);
  }
}

async function runStats(){
  const btn = document.getElementById('btnStats');
  const notify = document.getElementById('notifyStats').checked;
  setLoading(btn, true);
  try{
    const res = await fetch(`/stats?notify=${notify ? 1 : 0}`);
    const data = await res.json();
    if(!res.ok){ renderError(data.error || 'Request failed'); return; }
    renderStats(data);
  }catch(e){
    renderError('Could not reach the server: ' + e.message);
  }finally{
    setLoading(btn, false);
  }
}

async function runSignals(){
  const btn = document.getElementById('btnSignals');
  const notify = document.getElementById('notifySignals').checked;
  const count = document.getElementById('signalCount').value || 120;
  setLoading(btn, true);
  try{
    const res = await fetch(`/signals?count=${encodeURIComponent(count)}&notify=${notify ? 1 : 0}`);
    const data = await res.json();
    if(!res.ok){ renderError(data.error || 'Request failed'); return; }
    renderSignals(data);
  }catch(e){
    renderError('Could not reach the server: ' + e.message);
  }finally{
    setLoading(btn, false);
  }
}

function renderError(msg){
  document.getElementById('results').innerHTML = `<div class="error-box">⚠ ${esc(msg)}</div>`;
}

function eventBadge(event, weekendSkipped, hoursSkipped, daySkipped, monthSkipped){
  if(event === 'entry') return `<span class="badge neutral">New Entry</span>`;
  if(event === 'position_update') return `<span class="badge muted">Position Updated</span>`;
  if(weekendSkipped) return `<span class="badge muted">Weekend — Skipped</span>`;
  if(hoursSkipped) return `<span class="badge muted">Outside Trading Hours</span>`;
  if(daySkipped) return `<span class="badge muted">Day Not Selected</span>`;
  if(monthSkipped) return `<span class="badge muted">Month-End Pause</span>`;
  return `<span class="badge muted">No Signal</span>`;
}

function methodsKv(m){
  if(!m) return '';
  const on = v => v ? 'ON' : 'OFF';
  return `
    <div class="section-label">Trade Methods</div>
    <div class="kv"><span class="k">Trend (EMA-cross)</span><span class="v">${on(m.trend)}</span></div>
    <div class="kv"><span class="k">SMC (Sweep)</span><span class="v">${on(m.smc)}</span></div>
    <div class="kv"><span class="k">Breakout (BOS / CHoCH)</span><span class="v">${on(m.breakout)}</span></div>
    <div class="kv"><span class="k">Forced daily</span><span class="v">${on(m.forced)}</span></div>
  `;
}

function positionKv(pos){
  if(!pos) return `<div class="kv"><span class="k">Open position</span><span class="v">None</span></div>`;
  const side = pos.dir === 1 ? 'BUY' : 'SELL';
  const sideClass = pos.dir === 1 ? 'buy' : 'sell';
  return `
    <div class="kv"><span class="k">Side</span><span class="v side-tag ${sideClass}">${side}${pos.setup ? ' (' + esc(pos.setup) + ')' : ''}</span></div>
    <div class="kv"><span class="k">Entry</span><span class="v">${fmtPrice(pos.entry)}</span></div>
    <div class="kv"><span class="k">Stop Loss</span><span class="v">${fmtPrice(pos.sl)}${pos.tp1_hit ? ' (locked)' : ''}</span></div>
    <div class="kv"><span class="k">TP1 / TP2</span><span class="v">${fmtPrice(pos.tp1)} / ${fmtPrice(pos.tp2)}</span></div>
  `;
}

function renderCheck(data){
  const notifiedBadge = data.telegram_notified ? `<span class="badge neutral">Sent to Telegram</span>` : '';
  let entryBlock = '';
  if(data.event === 'entry'){
    const sideClass = data.side === 'BUY' ? 'buy' : 'sell';
    const mark = data.forced ? ' ⚡' : (data.smc_entry ? ' ◆' : (data.breakout_entry ? ' 🚀' : ''));
    entryBlock = `
      <div class="section-label">New Signal</div>
      <div class="grid5">
        <div class="stat-box"><div class="k">Side</div><div class="v side-tag ${sideClass}">${data.side}${mark}</div></div>
        <div class="stat-box"><div class="k">Setup</div><div class="v gold" style="font-size:13px">${esc(data.setup || '—')}</div></div>
        <div class="stat-box"><div class="k">Entry</div><div class="v gold">${fmtPrice(data.entry)}</div></div>
        <div class="stat-box"><div class="k">Stop Loss</div><div class="v neg">${fmtPrice(data.sl)}</div></div>
        <div class="stat-box"><div class="k">TP1 / TP2</div><div class="v pos" style="font-size:12.5px">${fmtPrice(data.tp1)} · ${fmtPrice(data.tp2)}</div></div>
      </div>
      ${data.forced ? `<p style="font-size:11.5px;color:var(--text-faint);margin-top:8px;">⚡ Opened by the Daily Trade Guarantee fallback (vote direction, confirmation checks + pullback timing), not the organic signal stack.</p>` : ''}
      ${data.smc_entry ? `<p style="font-size:11.5px;color:var(--text-faint);margin-top:8px;">◆ Standalone SMC setup: liquidity sweep + confirmation candle.</p>` : ''}
      ${data.breakout_entry ? `<p style="font-size:11.5px;color:var(--text-faint);margin-top:8px;">🚀 Market-structure breakout (${data.choch ? 'CHoCH — direction change' : 'BOS — continuation'}); SL beyond the broken level.</p>` : ''}
      ${data.pullback ? `<p style="font-size:11.5px;color:var(--text-faint);margin-top:8px;">↩ Opened after a pullback confirmation, not on the initial cross bar.</p>` : ''}
    `;
  }

  let pendingBlock = '';
  if(data.event !== 'entry' && data.pending && data.pending.dir){
    const dirLabel = data.pending.dir === 1 ? 'LONG' : 'SHORT';
    pendingBlock = `<div class="kv"><span class="k">Pending signal</span><span class="v">${dirLabel} (waiting for pullback)</span></div>`;
  }
  let smcBlock = '';
  if(data.smc){
    smcBlock = `<div class="kv"><span class="k">SMC score L / S (0-8)</span><span class="v">${data.smc.score_long} / ${data.smc.score_short}</span></div>`;
    if(data.smc.ms_dir !== undefined && data.smc.ms_dir !== null){
      smcBlock += `<div class="kv"><span class="k">Market structure (BOS / CHoCH)</span><span class="v">${arrow(data.smc.ms_dir)}</span></div>`;
    }
    if(data.smc.killzone !== undefined && data.smc.killzone !== null){
      smcBlock += `<div class="kv"><span class="k">Killzone (London / NY)</span><span class="v">${data.smc.killzone ? 'Inside' : '—'}</span></div>`;
    }
    if(data.htf_ema_dir !== undefined && data.htf_ema_dir !== null){
      smcBlock += `<div class="kv"><span class="k">HTF EMA trend</span><span class="v">${arrow(data.htf_ema_dir)}</span></div>`;
    }
    if(data.smc_after_force && data.trade_methods && data.trade_methods.forced && data.smc.unlocked !== undefined && data.smc.unlocked !== null){
      smcBlock += `<div class="kv"><span class="k">SMC / Breakout lock (after Forced)</span><span class="v">${data.smc.unlocked ? 'UNLOCKED' : 'Locked (waiting on Forced)'}</span></div>`;
    }
  }

  let forceBlock = '';
  if(data.force && data.trade_methods && data.trade_methods.forced){
    const f = data.force;
    forceBlock = `
      <div class="kv"><span class="k">Forced trade</span><span class="v">${esc(data.force_status || '—')}</span></div>
      <div class="kv"><span class="k">Forced vote (-9..+9)</span><span class="v">${f.vote > 0 ? '+' : ''}${f.vote} ${arrow(f.direction)}</span></div>
      <div class="kv"><span class="k">Forced confirm (passed / needed)</span><span class="v">${f.passed} / ${f.needed} of ${f.checks} checks</span></div>
      <div class="kv"><span class="k">Forced quality (RSI + extension)</span><span class="v">${f.quality_ok ? 'OK' : 'Blocked'}</span></div>
      <div class="kv"><span class="k">Forced timing (pullback + candle)</span><span class="v">${f.timing_ok ? 'OK' : 'Waiting'}</span></div>
    `;
  }

  let sessionBlock = '';
  if(data.weekend_skipped){
    sessionBlock = `<p style="font-size:11.5px;color:var(--text-faint);margin-top:4px;">🌙 Weekend — new-signal checks are paused. Any open position is still tracked.</p>`;
  }else if(data.trading_hours_skipped){
    sessionBlock = `<p style="font-size:11.5px;color:var(--text-faint);margin-top:4px;">🌙 Outside trading hours — new-signal checks are paused. Any open position is still tracked.</p>`;
  }else if(data.day_skipped){
    sessionBlock = `<p style="font-size:11.5px;color:var(--text-faint);margin-top:4px;">📅 Today isn't a selected trading day — new-signal checks are paused. Any open position is still tracked.</p>`;
  }else if(data.month_skipped){
    sessionBlock = `<p style="font-size:11.5px;color:var(--text-faint);margin-top:4px;">📅 Month-end pause — new-signal checks are paused. Any open position is still tracked.</p>`;
  }

  document.getElementById('results').innerHTML = `
    <div class="panel">
      <div class="panel-head">
        <div class="title">Check Result ${eventBadge(data.event, data.weekend_skipped, data.trading_hours_skipped, data.day_skipped, data.month_skipped)} ${notifiedBadge}</div>
        <div class="timestamp">${esc(data.bar_time || '—')}</div>
      </div>
      <div class="panel-body">
        ${entryBlock}
        ${sessionBlock}
        ${pendingBlock}
        ${smcBlock}
        ${forceBlock}
        ${methodsKv(data.trade_methods)}
        <div class="section-label">Current Position</div>
        ${positionKv(data.position)}
      </div>
    </div>
  `;
}

function renderStats(data){
  const notifiedBadge = data.telegram_notified ? `<span class="badge neutral">Sent to Telegram</span>` : '';
  const pnlClass = data.net_pnl > 0 ? 'pos' : (data.net_pnl < 0 ? 'neg' : '');
  const rows = (data.recent_log || []).map(t => {
    const sideClass = t.side === 'BUY' ? 'buy' : 'sell';
    const pnlC = t.pnl > 0 ? 'pos' : (t.pnl < 0 ? 'neg' : '');
    return `
      <tr>
        <td class="side-tag ${sideClass}">${esc(t.side)}</td>
        <td>${esc(t.setup || '')}</td>
        <td>${fmtPrice(t.entry)}</td>
        <td>${fmtPrice(t.exit)}</td>
        <td>${esc(t.result)}</td>
        <td class="${pnlC}">${fmtMoney(t.pnl)}</td>
      </tr>
    `;
  }).join('') || `<tr><td colspan="6" style="color:var(--text-faint);text-align:center;">No trades logged yet</td></tr>`;

  const dg = data.daily_guarantee || {};
  const fcfg = dg.confirmation || {};
  const ps = data.pending_signal || {};
  const th = data.trading_hours || {};
  const df = data.day_filter || {};
  const ss = data.setup_stats || {};
  const rg = data.risk_guard || {};
  const sl = data.smc_lock || {};
  const bk = data.breakout || {};

  document.getElementById('results').innerHTML = `
    <div class="panel">
      <div class="panel-head">
        <div class="title">Performance ${notifiedBadge}</div>
        <div class="timestamp">${dg.current_day || ''} · ${esc(dg.force_timezone || '')}</div>
      </div>
      <div class="panel-body">
        <div class="grid4">
          <div class="stat-box"><div class="k">Win Rate</div><div class="v gold">${data.win_rate}%</div></div>
          <div class="stat-box"><div class="k">Record</div><div class="v">${data.wins}W – ${data.losses}L</div></div>
          <div class="stat-box"><div class="k">Net P&amp;L</div><div class="v ${pnlClass}">${fmtMoney(data.net_pnl)}</div></div>
          <div class="stat-box"><div class="k">Total Trades</div><div class="v">${data.total_trades}</div></div>
        </div>

        ${methodsKv(data.trade_methods)}

        <div class="section-label">SMC / Breakout Lock (only after Forced closes)</div>
        <div class="kv"><span class="k">Lock enabled</span><span class="v">${sl.enabled ? 'Yes' : 'No'}</span></div>
        <div class="kv"><span class="k">Forced fired today</span><span class="v">${sl.forced_fired_today ? 'Yes' : 'No'}</span></div>
        <div class="kv"><span class="k">Forced closed today</span><span class="v">${sl.forced_closed_today ? 'Yes' : 'No'}</span></div>
        <div class="kv"><span class="k">Forced skipped today</span><span class="v">${sl.forced_skipped_today ? 'Yes' : 'No'}</span></div>

        <div class="section-label">By Setup (wins / trades)</div>
        <div class="kv"><span class="k">Trend</span><span class="v">${ss.trend_w || 0} / ${ss.trend_n || 0}</span></div>
        <div class="kv"><span class="k">SMC</span><span class="v">${ss.smc_w || 0} / ${ss.smc_n || 0}</span></div>
        <div class="kv"><span class="k">Breakout</span><span class="v">${ss.bk_w || 0} / ${ss.bk_n || 0}</span></div>
        <div class="kv"><span class="k">Forced</span><span class="v">${ss.forced_w || 0} / ${ss.forced_n || 0}</span></div>

        <div class="section-label">Breakout Settings</div>
        <div class="kv"><span class="k">Structure pivots / confirmation</span><span class="v">${bk.ms_swing || '—'} / ${esc(bk.confirmation || '—')}</span></div>
        <div class="kv"><span class="k">Min score / valid bars / only CHoCH</span><span class="v">${bk.min_score ?? '—'} / ${bk.valid_bars ?? '—'} / ${bk.only_choch ? 'Yes' : 'No'}</span></div>

        <div class="section-label">Current Position</div>
        ${positionKv(data.position)}

        <div class="section-label">Pending Signal</div>
        <div class="kv"><span class="k">Armed</span><span class="v">${ps.dir ? (ps.dir === 1 ? 'LONG (waiting for pullback)' : 'SHORT (waiting for pullback)') : 'None'}</span></div>

        <div class="section-label">Risk Guard</div>
        <div class="kv"><span class="k">Losses today / cap</span><span class="v">${rg.losses_today || 0} / ${rg.max_losses_per_day ? rg.max_losses_per_day : '∞'}</span></div>

        <div class="section-label">Daily Trade Guarantee</div>
        <div class="kv"><span class="k">Status</span><span class="v">${dg.enabled ? 'Enabled' : 'Disabled'} @ ${String(dg.force_hour).padStart(2,'0')}:${String(dg.force_minute).padStart(2,'0')}</span></div>
        <div class="kv"><span class="k">Traded today</span><span class="v">${dg.traded_today ? 'Yes' : 'No'}</span></div>
        <div class="kv"><span class="k">Confirmation needed</span><span class="v">${fcfg.min_confirms !== undefined ? fcfg.min_confirms + ' of ' + fcfg.enabled_checks + ' checks' : '—'}</span></div>

        <div class="section-label">Trading Hours</div>
        <div class="kv"><span class="k">Window</span><span class="v">${th.enabled ? `${String(th.start_hour).padStart(2,'0')}:${String(th.start_minute).padStart(2,'0')}-${String(th.end_hour).padStart(2,'0')}:${String(th.end_minute).padStart(2,'0')}` : 'Off (24h)'}</span></div>

        <div class="section-label">Day Filter</div>
        <div class="kv"><span class="k">Selected days</span><span class="v">${df.enabled ? (df.selected_days && df.selected_days.length ? df.selected_days.join(', ') : 'None selected') : 'Off (all days)'}</span></div>

        <div class="section-label">Recent Trades</div>
        <div class="scroll-x">
          <table>
            <thead><tr><th>Side</th><th>Setup</th><th>Entry</th><th>Exit</th><th>Result</th><th>P&amp;L</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    </div>
  `;
}

function renderSignals(data){
  const notifiedBadge = data.telegram_notified ? `<span class="badge neutral">Sent to Telegram</span>` : '';
  const pnlClass = data.net_pnl > 0 ? 'pos' : (data.net_pnl < 0 ? 'neg' : '');
  const bs = data.by_setup || {};
  const rows = (data.signals || []).map(s => {
    const sideClass = s.side === 'BUY' ? 'buy' : 'sell';
    const pnlC = s.pnl > 0 ? 'pos' : (s.pnl < 0 ? 'neg' : '');
    const tag = s.forced ? ' ⚡' : (s.smc ? ' ◆' : (s.breakout ? ' 🚀' : (s.pullback ? ' ↩' : '')));
    const statusLabel = s.status === 'open' ? '<span class="badge neutral">Open</span>' : esc(s.result || '—');
    return `
      <tr>
        <td>${esc(s.entry_time)}</td>
        <td class="side-tag ${sideClass}">${esc(s.side)}${tag}</td>
        <td>${fmtPrice(s.entry)}</td>
        <td>${s.exit !== null ? fmtPrice(s.exit) : '—'}</td>
        <td>${statusLabel}</td>
        <td class="${pnlC}">${s.pnl !== null ? fmtMoney(s.pnl) : '—'}</td>
      </tr>
    `;
  }).join('') || `<tr><td colspan="6" style="color:var(--text-faint);text-align:center;">No signals found in the scanned window</td></tr>`;

  const setupLine = ['TREND','SMC','BREAKOUT','FORCED'].map(k => {
    const b = bs[k] || {n:0,wins:0,net_pnl:0};
    return `${k} ${b.wins}/${b.n} (${fmtMoney(b.net_pnl)})`;
  }).join(' · ');

  document.getElementById('results').innerHTML = `
    <div class="panel">
      <div class="panel-head">
        <div class="title">Last ${data.signals_returned} Signals ${notifiedBadge}</div>
        <div class="timestamp">${esc(data.data_covers_from || '')} → ${esc(data.data_covers_to || '')}</div>
      </div>
      <div class="panel-body">
        <div class="grid4">
          <div class="stat-box"><div class="k">Win Rate</div><div class="v gold">${data.win_rate}%</div></div>
          <div class="stat-box"><div class="k">Record</div><div class="v">${data.wins}W – ${data.losses}L</div></div>
          <div class="stat-box"><div class="k">Net P&amp;L</div><div class="v ${pnlClass}">${fmtMoney(data.net_pnl)}</div></div>
          <div class="stat-box"><div class="k">Days Scanned</div><div class="v">${data.days_scanned}</div></div>
        </div>
        <p style="font-size:11.5px;color:var(--text-faint);margin-top:10px;">
          ${data.closed_trades} closed${data.still_open ? `, ${data.still_open} still open` : ''} ·
          best ${fmtMoney(data.best_trade)} · worst ${fmtMoney(data.worst_trade)}
        </p>
        <p style="font-size:11.5px;color:var(--text-faint);margin-top:4px;">${setupLine}</p>
        <div class="section-label">Signal Log</div>
        <div class="scroll-x">
          <table>
            <thead><tr><th>Bar Time</th><th>Side</th><th>Entry</th><th>Exit</th><th>Result</th><th>P&amp;L</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    </div>
  `;
}
</script>
</body>
</html>
"""


# ---------------------- BACKGROUND SCHEDULER (runs /check right after each candle close) ----------------------
def _expected_closed_bar_time(boundary_epoch, step_sec):
    """Open time (FORCE_TIMEZONE, naive, as str) of the candle that closed at boundary_epoch."""
    ts = pd.Timestamp(boundary_epoch - step_sec, unit="s", tz="UTC").tz_convert(FORCE_TIMEZONE).tz_localize(None)
    return str(ts)


def _run_check_once():
    """Call the /check logic in-process (same lock as the HTTP route)."""
    with app.test_request_context("/check"):
        out = check()
    resp = out[0] if isinstance(out, tuple) else out
    return resp.get_json(silent=True) or {}


def _scheduler_loop():
    step = _INTERVAL_MINUTES.get(TIMEFRAME, 5) * 60
    print(f"[auto-check] started: every {step // 60} min, +{AUTO_CHECK_DELAY_SEC}s after candle close")
    while True:
        now = time.time()
        boundary = (math.floor(now / step) + 1) * step
        time.sleep(max(0.2, boundary + AUTO_CHECK_DELAY_SEC - time.time()))
        want = _expected_closed_bar_time(boundary, step)
        for _attempt in range(AUTO_CHECK_RETRIES + 1):
            try:
                data = _run_check_once()
                if data.get("bar_time") == want:
                    break                      # the new closed candle was processed
            except Exception as e:
                print("[auto-check] error:", e)
            time.sleep(2)                      # candle not available yet -> retry shortly


_scheduler_started = False


def start_scheduler():
    global _scheduler_started
    if _scheduler_started or not AUTO_CHECK:
        return
    _scheduler_started = True
    threading.Thread(target=_scheduler_loop, daemon=True, name="auto-check").start()


start_scheduler()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
