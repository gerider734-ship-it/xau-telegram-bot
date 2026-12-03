import os
import requests
import pandas as pd
import numpy as np

from datetime import datetime, timezone, timedelta
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes


# ============================================================
# CONFIG
# ============================================================

BOT_TOKEN = os.environ["BOT_TOKEN"]
TWELVE_DATA_API_KEY = os.environ["TWELVE_DATA_API_KEY"]

# Wajib ada agar bot tidak trading tanpa pengecekan berita
TRADING_ECONOMICS_API_KEY = os.getenv("TRADING_ECONOMICS_API_KEY", "")

SYMBOL = "XAU/USD"

TIMEFRAMES = {
    "5min": "5min",
    "15min": "15min",
    "1h": "1h",
    "4h": "4h",
}

MIN_SCORE = 75

# News blackout
NEWS_BEFORE_MINUTES = 30
NEWS_AFTER_MINUTES = 15


# ============================================================
# DATA PRICE
# ============================================================

def get_price_data(interval, outputsize=250):
    url = "https://api.twelvedata.com/time_series"

    params = {
        "symbol": SYMBOL,
        "interval": interval,
        "outputsize": outputsize,
        "apikey": TWELVE_DATA_API_KEY,
        "format": "JSON"
    }

    response = requests.get(url, params=params, timeout=15)
    response.raise_for_status()

    data = response.json()

    if "values" not in data:
        raise Exception(f"Twelve Data error: {data}")

    df = pd.DataFrame(data["values"])

    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["datetime"] = pd.to_datetime(df["datetime"], utc=True)

    df = df.sort_values("datetime").reset_index(drop=True)

    return df


# ============================================================
# MARKET STRUCTURE
# ============================================================

def add_swings(df, lookback=2):
    df = df.copy()

    df["swing_high"] = False
    df["swing_low"] = False

    for i in range(lookback, len(df) - lookback):

        high = df.loc[i, "high"]
        low = df.loc[i, "low"]

        left_high = df.loc[i-lookback:i-1, "high"].max()
        right_high = df.loc[i+1:i+lookback, "high"].max()

        left_low = df.loc[i-lookback:i-1, "low"].min()
        right_low = df.loc[i+1:i+lookback, "low"].min()

        if high > left_high and high > right_high:
            df.loc[i, "swing_high"] = True

        if low < left_low and low < right_low:
            df.loc[i, "swing_low"] = True

    return df


def get_last_swings(df):
    highs = df[df["swing_high"]]
    lows = df[df["swing_low"]]

    last_high = highs.iloc[-1]["high"] if len(highs) else None
    last_low = lows.iloc[-1]["low"] if len(lows) else None

    return last_high, last_low


def market_bias(df):
    df = add_swings(df)

    highs = df[df["swing_high"]]["high"].tail(3).tolist()
    lows = df[df["swing_low"]]["low"].tail(3).tolist()

    if len(highs) < 2 or len(lows) < 2:
        return "NEUTRAL"

    higher_high = highs[-1] > highs[-2]
    higher_low = lows[-1] > lows[-2]

    lower_high = highs[-1] < highs[-2]
    lower_low = lows[-1] < lows[-2]

    if higher_high and higher_low:
        return "BULLISH"

    if lower_high and lower_low:
        return "BEARISH"

    return "NEUTRAL"


# ============================================================
# LIQUIDITY SWEEP
# ============================================================

def detect_liquidity_sweep(df):
    df = add_swings(df)

    if len(df) < 20:
        return None

    last = df.iloc[-1]

    previous_high = df.iloc[-15:-2]["high"].max()
    previous_low = df.iloc[-15:-2]["low"].min()

    # Sell-side liquidity taken, then bullish close
    if last["low"] < previous_low and last["close"] > previous_low:
        return "BULLISH_SWEEP"

    # Buy-side liquidity taken, then bearish close
    if last["high"] > previous_high and last["close"] < previous_high:
        return "BEARISH_SWEEP"

    return None


# ============================================================
# DISPLACEMENT
# ============================================================

def detect_displacement(df):
    if len(df) < 20:
        return None

    df = df.copy()

    df["range"] = df["high"] - df["low"]
    avg_range = df["range"].iloc[-20:-1].mean()

    last = df.iloc[-1]

    if avg_range <= 0:
        return None

    body = abs(last["close"] - last["open"])

    # Strong bullish displacement
    if body > avg_range * 1.5 and last["close"] > last["open"]:
        return "BULLISH"

    # Strong bearish displacement
    if body > avg_range * 1.5 and last["close"] < last["open"]:
        return "BEARISH"

    return None


# ============================================================
# FVG
# ============================================================

def detect_fvg(df):
    if len(df) < 5:
        return None

    a = df.iloc[-3]
    b = df.iloc[-2]
    c = df.iloc[-1]

    # Bullish FVG
    if c["low"] > a["high"]:
        return {
            "type": "BULLISH",
            "low": a["high"],
            "high": c["low"]
        }

    # Bearish FVG
    if c["high"] < a["low"]:
        return {
            "type": "BEARISH",
            "low": c["high"],
            "high": a["low"]
        }

    return None


# ============================================================
# PREMIUM / DISCOUNT
# ============================================================

def premium_discount(df):
    recent = df.tail(50)

    high = recent["high"].max()
    low = recent["low"].min()

    equilibrium = (high + low) / 2
    price = df.iloc[-1]["close"]

    if price < equilibrium:
        zone = "DISCOUNT"
    elif price > equilibrium:
        zone = "PREMIUM"
    else:
        zone = "EQUILIBRIUM"

    return zone, high, low


# ============================================================
# NEWS FILTER
# ============================================================

def get_high_impact_news():
    if not TRADING_ECONOMICS_API_KEY:
        return None, "NEWS API KEY BELUM ADA"

    url = (
        "https://api.tradingeconomics.com/calendar/country/"
        "united%20states"
    )

    params = {
        "c": TRADING_ECONOMICS_API_KEY,
        "importance": 3,
        "f": "json"
    }

    try:
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()

        events = response.json()

        if not isinstance(events, list):
            return None, "NEWS DATA ERROR"

        return events, None

    except Exception as e:
        return None, f"NEWS ERROR: {e}"


def news_filter():
    events, error = get_high_impact_news()

    if error:
        return {
            "safe": False,
            "reason": error,
            "event": None,
            "minutes": None
        }

    now = datetime.now(timezone.utc)

    closest = None
    closest_minutes = None

    for event in events:

        try:
            event_time = pd.to_datetime(
                event["Date"],
                utc=True
            ).to_pydatetime()

        except Exception:
            continue

        difference = (event_time - now).total_seconds() / 60

        if (
            -NEWS_AFTER_MINUTES
            <= difference
            <= NEWS_BEFORE_MINUTES
        ):
            if closest_minutes is None or abs(difference) < abs(closest_minutes):
                closest = event
                closest_minutes = difference

    if closest:
        return {
            "safe": False,
            "reason": "HIGH IMPACT NEWS",
            "event": closest.get("Event", "USD NEWS"),
            "minutes": closest_minutes
        }

    return {
        "safe": True,
        "reason": "NO HIGH IMPACT NEWS",
        "event": None,
        "minutes": None
    }


# ============================================================
# SIGNAL ENGINE
# ============================================================

def analyze():

    # Get multi timeframe data
    df_4h = get_price_data("4h")
    df_1h = get_price_data("1h")
    df_15m = get_price_data("15min")
    df_5m = get_price_data("5min")

    bias_4h = market_bias(df_4h)
    bias_1h = market_bias(df_1h)
    bias_15m = market_bias(df_15m)

    sweep = detect_liquidity_sweep(df_5m)
    displacement = detect_displacement(df_5m)
    fvg = detect_fvg(df_5m)

    zone, range_high, range_low = premium_discount(df_15m)

    price = float(df_5m.iloc[-1]["close"])

    score = 0
    reasons = []

    # --------------------------------------------------------
    # HTF BIAS
    # --------------------------------------------------------

    if bias_4h == bias_1h and bias_4h in ["BULLISH", "BEARISH"]:
        score += 15
        reasons.append(f"HTF {bias_4h}")

    if bias_15m == bias_4h and bias_15m in ["BULLISH", "BEARISH"]:
        score += 10
        reasons.append("15M aligned")

    # --------------------------------------------------------
    # LIQUIDITY SWEEP
    # --------------------------------------------------------

    if sweep:
        score += 20
        reasons.append(sweep)

    # --------------------------------------------------------
    # DISPLACEMENT
    # --------------------------------------------------------

    if displacement:
        score += 10
        reasons.append(f"Displacement {displacement}")

    # --------------------------------------------------------
    # FVG
    # --------------------------------------------------------

    if fvg:
        score += 10
        reasons.append(f"FVG {fvg['type']}")

    # --------------------------------------------------------
    # PREMIUM / DISCOUNT
    # --------------------------------------------------------

    if (
        sweep == "BULLISH_SWEEP"
        and zone == "DISCOUNT"
    ):
        score += 10
        reasons.append("Bullish setup in discount")

    if (
        sweep == "BEARISH_SWEEP"
        and zone == "PREMIUM"
    ):
        score += 10
        reasons.append("Bearish setup in premium")

    # --------------------------------------------------------
    # NEWS
    # --------------------------------------------------------

    news = news_filter()

    if not news["safe"]:
        return {
            "signal": "NO TRADE",
            "score": score,
            "price": price,
            "reason": news["reason"],
            "news": news,
            "bias_4h": bias_4h,
            "bias_1h": bias_1h,
            "bias_15m": bias_15m
        }

    score += 5
    reasons.append("News clear")

    # --------------------------------------------------------
    # DIRECTION
    # --------------------------------------------------------

    direction = None

    if (
        bias_4h == "BULLISH"
        and bias_1h == "BULLISH"
        and sweep == "BULLISH_SWEEP"
        and displacement == "BULLISH"
    ):
        direction = "BUY"

    if (
        bias_4h == "BEARISH"
        and bias_1h == "BEARISH"
        and sweep == "BEARISH_SWEEP"
        and displacement == "BEARISH"
    ):
        direction = "SELL"

    if direction is None or score < MIN_SCORE:
        return {
            "signal": "NO TRADE",
            "score": score,
            "price": price,
            "reason": "Setup belum memenuhi syarat",
            "news": news,
            "bias_4h": bias_4h,
            "bias_1h": bias_1h,
            "bias_15m": bias_15m
        }

    # --------------------------------------------------------
    # SL / TP
    # --------------------------------------------------------

    if direction == "BUY":

        sl = float(df_5m.tail(10)["low"].min())

        risk = price - sl

        if risk <= 0:
            return {
                "signal": "NO TRADE",
                "score": score,
                "price": price,
                "reason": "Invalid risk structure"
            }

        tp1 = price + risk * 2
        tp2 = price + risk * 3

    else:

        sl = float(df_5m.tail(10)["high"].max())

        risk = sl - price

        if risk <= 0:
            return {
                "signal": "NO TRADE",
                "score": score,
                "price": price,
                "reason": "Invalid risk structure"
            }

        tp1 = price - risk * 2
        tp2 = price - risk * 3

    return {
        "signal": direction,
        "score": score,
        "price": price,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "risk_reward": "1:2 / 1:3",
        "reasons": reasons,
        "news": news,
        "bias_4h": bias_4h,
        "bias_1h": bias_1h,
        "bias_15m": bias_15m,
        "zone": zone
    }


# ============================================================
# TELEGRAM
# ============================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "🥇 XAU/USD SMC + ICT BOT\n\n"
        "Bot berhasil terhubung.\n\n"
        "/signal - Analisis XAU/USD\n"
        "/status - Status bot\n"
        "/help - Bantuan"
    )


async def signal(update: Update, context: ContextTypes.DEFAULT_TYPE):

    try:

        result = analyze()

        signal_name = result["signal"]

        if signal_name == "NO TRADE":

            news_text = result.get("reason", "")

            message = (
                "🥇 XAU/USD\n\n"
                "⚪ NO TRADE\n\n"
                f"Price: {result['price']:.2f}\n"
                f"Score: {result['score']}/100\n\n"
                f"4H: {result.get('bias_4h', '-')}\n"
                f"1H: {result.get('bias_1h', '-')}\n"
                f"15M: {result.get('bias_15m', '-')}\n\n"
                f"Reason: {news_text}"
            )

            await update.message.reply_text(message)
            return

        emoji = "🟢" if signal_name == "BUY" else "🔴"

        reasons = "\n".join(
            f"✓ {x}" for x in result["reasons"]
        )

        message = (
            f"🥇 XAU/USD — {signal_name}\n\n"
            f"{emoji} SIGNAL: {signal_name}\n\n"
            f"Entry: {result['price']:.2f}\n"
            f"SL: {result['sl']:.2f}\n"
            f"TP1: {result['tp1']:.2f}\n"
            f"TP2: {result['tp2']:.2f}\n\n"
            f"R:R: {result['risk_reward']}\n"
            f"Score: {result['score']}/100\n\n"
            f"4H: {result['bias_4h']}\n"
            f"1H: {result['bias_1h']}\n"
            f"15M: {result['bias_15m']}\n"
            f"Zone: {result['zone']}\n\n"
            f"CONFIRMATION:\n{reasons}\n\n"
            "⚠️ Signal edukasi. Bukan jaminan profit."
        )

        await update.message.reply_text(message)

    except Exception as e:

        await update.message.reply_text(
            "❌ Analisis gagal.\n\n"
            f"Error: {str(e)[:500]}"
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):

    news_status = (
        "✅ News API tersedia"
        if TRADING_ECONOMICS_API_KEY
        else
        "❌ News API belum dipasang"
    )

    await update.message.reply_text(
        "🤖 XAU/USD BOT STATUS\n\n"
        "Telegram: ✅\n"
        "Price API: ✅ configured\n"
        f"News API: {news_status}\n\n"
        "Mode: SMC + ICT\n"
        "Auto trading: ❌ OFF"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "📚 COMMAND\n\n"
        "/start - Mulai bot\n"
        "/signal - Analisis XAU/USD\n"
        "/status - Status bot\n"
        "/help - Bantuan\n\n"
        "Bot menggunakan
