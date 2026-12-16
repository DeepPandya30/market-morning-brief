"""Price-history derived analytics: NIFTY 50 pivot table and index indicators.

Everything here is computed from daily OHLC pulled in bulk from Yahoo Finance.
NSE's own equity-stockIndices endpoint is blocked from datacenter IPs (the same
reason the option-chain fetch has fallbacks), so yfinance is the primary source
for constituent prices as well as the index series.
"""

from __future__ import annotations

import csv
import io
import math
from typing import Any

import pandas as pd
import yfinance as yf

from .config import (
    BSE_INDICES,
    CM_BHAVCOPY_URL,
    INDEX_SERIES_BARS,
    INDEX_TECHNICAL_TICKERS,
    INDIA_VIX_LOOKBACK,
    INDIA_VIX_TICKER,
    LOOKBACK_SESSIONS,
    MA_PERIODS,
    NIFTY50_CONSTITUENTS,
)


def _round(value: Any, digits: int = 2) -> float | None:
    """Coerce a pandas/numpy scalar to a JSON-safe rounded float."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return round(number, digits)


def _download(tickers: list[str], period: str) -> pd.DataFrame:
    return yf.download(
        tickers,
        period=period,
        interval="1d",
        group_by="ticker",
        auto_adjust=False,
        progress=False,
        threads=True,
    )


def _extract(frame: pd.DataFrame, ticker: str) -> pd.DataFrame | None:
    """Pull one ticker's OHLC frame out of a (possibly multi-index) download."""
    if frame is None or frame.empty:
        return None
    try:
        sub = frame[ticker] if isinstance(frame.columns, pd.MultiIndex) else frame
    except KeyError:
        return None
    if "Close" not in sub.columns:
        return None
    sub = sub.dropna(subset=["Close"])
    return sub if not sub.empty else None


def _change_pct(closes: pd.Series, sessions: int) -> float | None:
    """Percent change over N completed sessions (5 ~ a week, 21 ~ a month)."""
    if len(closes) <= sessions:
        return None
    past = float(closes.iloc[-(sessions + 1)])
    if not past:
        return None
    return (float(closes.iloc[-1]) - past) / past * 100


def _rsi(closes: pd.Series, period: int = 14) -> pd.Series:
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, pd.NA)
    return 100 - (100 / (1 + rs))


def _macd(closes: pd.Series) -> tuple[pd.Series, pd.Series, pd.Series]:
    fast = closes.ewm(span=12, adjust=False).mean()
    slow = closes.ewm(span=26, adjust=False).mean()
    macd = fast - slow
    signal = macd.ewm(span=9, adjust=False).mean()
    return macd, signal, macd - signal


def _bollinger(closes: pd.Series, period: int = 20, width: float = 2.0):
    mid = closes.rolling(period).mean()
    std = closes.rolling(period).std()
    return mid + width * std, mid, mid - width * std


def _atr(frame: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = frame["High"], frame["Low"], frame["Close"]
    prev_close = close.shift(1)
    true_range = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    return true_range.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()


def _pivot_levels(high: float, low: float, close: float) -> dict[str, float | None]:
    """Classic (floor trader) pivot levels from the last completed session."""
    pivot = (high + low + close) / 3
    span = high - low
    return {
        "pivot": _round(pivot),
        "r1": _round(2 * pivot - low),
        "r2": _round(pivot + span),
        "r3": _round(high + 2 * (pivot - low)),
        "s1": _round(2 * pivot - high),
        "s2": _round(pivot - span),
        "s3": _round(low - 2 * (high - pivot)),
    }


def fetch_nifty50_pivots(
    warnings: list[str],
    client: Any | None = None,
    session_date: str | None = None,
) -> dict[str, Any]:
    """Pivot levels plus daily/weekly/monthly change for every NIFTY 50 stock.

    With an NSE client and the latest session date, a constituent whose Yahoo
    history stops one session short is completed from NSE's cash-market
    bhavcopy, so the pivots are computed from the session that just closed.
    """
    result: dict[str, Any] = {"as_of": None, "rows": [], "sectors": [], "nse_filled": []}
    bhav = _cm_bhavcopy(client, session_date, warnings)
    symbols = list(NIFTY50_CONSTITUENTS)
    tickers = [f"{symbol}.NS" for symbol in symbols]

    try:
        frame = _download(tickers, period="6mo")
    except Exception as exc:
        warnings.append(f"nifty50_pivots: {exc}")
        return result

    rows: list[dict[str, Any]] = []
    for symbol in symbols:
        name, sector = NIFTY50_CONSTITUENTS[symbol]
        sub = _extract(frame, f"{symbol}.NS")
        if sub is None or len(sub) < 2:
            warnings.append(f"nifty50_{symbol}: no usable price history")
            continue
        sub, filled = _fill_stock_session(sub, symbol, session_date, bhav)
        if filled:
            result["nse_filled"].append(symbol)

        closes = sub["Close"]
        last = sub.iloc[-1]
        close = float(closes.iloc[-1])
        prev_close = float(closes.iloc[-2])
        high = float(last["High"])
        low = float(last["Low"])
        rsi_series = _rsi(closes)

        row: dict[str, Any] = {
            "symbol": symbol,
            "name": name,
            "sector": sector,
            "date": str(sub.index[-1].date()),
            "close": _round(close),
            "prev_close": _round(prev_close),
            "high": _round(high),
            "low": _round(low),
            "change": _round(close - prev_close),
            "change_pct": _round((close - prev_close) / prev_close * 100 if prev_close else None),
            "week_pct": _round(_change_pct(closes, LOOKBACK_SESSIONS["week"])),
            "month_pct": _round(_change_pct(closes, LOOKBACK_SESSIONS["month"])),
            "rsi": _round(rsi_series.iloc[-1] if len(rsi_series) else None, 1),
            "volume": _round(last.get("Volume"), 0),
        }
        row.update(_pivot_levels(high, low, close))
        pivot = row.get("pivot")
        row["vs_pivot_pct"] = _round((close - pivot) / pivot * 100 if pivot else None)
        row["zone"] = _pivot_zone(close, row)
        rows.append(row)

    if not rows:
        warnings.append("nifty50_pivots: no constituent data returned")
        return result

    rows.sort(key=lambda r: r["change_pct"] if r["change_pct"] is not None else -999999, reverse=True)
    result["rows"] = rows
    # The oldest constituent date, so one stock left behind still shows up.
    result["as_of"] = min(row["date"] for row in rows)
    result["sectors"] = _sector_rollup(rows)
    result["breadth"] = _breadth(rows)
    return result


def _cm_bhavcopy(client: Any | None, session_date: str | None, warnings: list[str]) -> dict[str, dict[str, float]]:
    """EQ-series OHLC by symbol from the NSE cash-market bhavcopy, or {}."""
    if client is None or not session_date:
        return {}
    url = CM_BHAVCOPY_URL.format(ddmmyyyy=pd.Timestamp(session_date).strftime("%d%m%Y"))
    try:
        content = client.get_file(url, referer="https://www.nseindia.com/all-reports")
    except Exception as exc:
        warnings.append(f"nifty50_pivots: CM bhavcopy for {session_date} unavailable ({exc})")
        return {}
    if not content:
        return {}
    bars: dict[str, dict[str, float]] = {}
    reader = csv.DictReader(io.StringIO(content.decode("utf-8", errors="replace")))
    for raw in reader:
        row = {str(k).strip(): str(v).strip() for k, v in raw.items() if k}
        if row.get("SERIES") != "EQ":
            continue
        try:
            if pd.Timestamp(row["DATE1"]).date().isoformat() != session_date:
                continue
            bars[row["SYMBOL"]] = {
                "open": float(row["OPEN_PRICE"]),
                "high": float(row["HIGH_PRICE"]),
                "low": float(row["LOW_PRICE"]),
                "close": float(row["CLOSE_PRICE"]),
                "prev_close": float(row["PREV_CLOSE"]),
                "volume": float(row["TTL_TRD_QNTY"]),
            }
        except (KeyError, ValueError):
            continue
    return bars


# A bhavcopy bar is spliced on only when its previous close is Yahoo's last
# close, i.e. exactly one session is missing and no corporate action sits in
# between (Yahoo's raw closes are unadjusted, matching NSE's PREV_CLOSE).
_STOCK_SPLICE_REL = 0.002


def _fill_stock_session(
    sub: pd.DataFrame, symbol: str, session_date: str | None, bhav: dict[str, dict[str, float]]
) -> tuple[pd.DataFrame, bool]:
    bar = bhav.get(symbol)
    if not bar or not session_date:
        return sub, False
    last = _naive_dates(sub.index[-1:])[0]
    session_ts = pd.Timestamp(session_date)
    if session_ts <= last or (session_ts - last).days > _SPLICE_MAX_GAP_DAYS:
        return sub, False
    last_close = float(sub["Close"].iloc[-1])
    if not last_close or abs(bar["prev_close"] - last_close) > last_close * _STOCK_SPLICE_REL:
        return sub, False
    stamp = session_ts.tz_localize(sub.index.tz) if sub.index.tz is not None else session_ts
    values = {
        "Open": bar["open"], "High": bar["high"], "Low": bar["low"],
        "Close": bar["close"], "Adj Close": bar["close"], "Volume": bar["volume"],
    }
    extra = pd.DataFrame([values], index=pd.DatetimeIndex([stamp], name=sub.index.name))
    return pd.concat([sub, extra.reindex(columns=sub.columns)]), True


def _pivot_zone(close: float, levels: dict[str, Any]) -> str:
    """Which pivot band the last close sits in — the trade-planning read."""
    r1, r2, s1, s2, pivot = (levels.get(k) for k in ("r1", "r2", "s1", "s2", "pivot"))
    if r2 is not None and close >= r2:
        return "Above R2"
    if r1 is not None and close >= r1:
        return "R1 - R2"
    if pivot is not None and close >= pivot:
        return "Pivot - R1"
    if s1 is not None and close >= s1:
        return "S1 - Pivot"
    if s2 is not None and close >= s2:
        return "S2 - S1"
    return "Below S2"


def _sector_rollup(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Average change per sector bucket — the pivot-table group-by view."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        buckets.setdefault(row["sector"], []).append(row)

    summary = []
    for sector, members in buckets.items():
        summary.append(
            {
                "sector": sector,
                "count": len(members),
                "change_pct": _round(_mean(members, "change_pct")),
                "week_pct": _round(_mean(members, "week_pct")),
                "month_pct": _round(_mean(members, "month_pct")),
                "advancing": sum(1 for m in members if (m.get("change_pct") or 0) > 0),
            }
        )
    summary.sort(key=lambda r: r["change_pct"] if r["change_pct"] is not None else -999999, reverse=True)
    return summary


def _mean(rows: list[dict[str, Any]], key: str) -> float | None:
    values = [row[key] for row in rows if row.get(key) is not None]
    return sum(values) / len(values) if values else None


def _breadth(rows: list[dict[str, Any]]) -> dict[str, Any]:
    advancing = sum(1 for r in rows if (r.get("change_pct") or 0) > 0)
    declining = sum(1 for r in rows if (r.get("change_pct") or 0) < 0)
    return {
        "advancing": advancing,
        "declining": declining,
        "unchanged": len(rows) - advancing - declining,
        "above_pivot": sum(1 for r in rows if r.get("vs_pivot_pct") is not None and r["vs_pivot_pct"] >= 0),
        "avg_change_pct": _round(_mean(rows, "change_pct")),
        "avg_week_pct": _round(_mean(rows, "week_pct")),
        "avg_month_pct": _round(_mean(rows, "month_pct")),
    }


# NSE's previousClose must equal Yahoo's last close (both carry the official
# NSE close, so they agree to rounding) before an NSE bar is spliced on.
# Otherwise more than one session is missing and appending one bar would
# silently skip a day. A percentage tolerance is not safe: a flat session
# (+0.04%) would pass it.
_SPLICE_TOLERANCE_ABS = 0.006
_SPLICE_TOLERANCE_REL = 1e-5
# Calendar days the NSE session may be ahead of Yahoo's last bar (covers a
# weekend plus a two-day holiday).
_SPLICE_MAX_GAP_DAYS = 6


def _missing_nse_session(
    last_date: Any,
    last_close: float,
    label: str,
    nse_indices: dict[str, Any] | None,
    warnings: list[str],
    context: str,
) -> tuple[pd.Timestamp, dict[str, Any]] | None:
    """The NSE session bar Yahoo's daily history is missing, if exactly one is.

    Around 07:50 IST Yahoo's daily candles for NSE indices often lack the
    previous session even though NSE (and Yahoo itself, a few hours later)
    has it, which left the technicals and VIX regime one session stale on
    most mornings. NSE allIndices carries that session's OHLC.
    """
    if not nse_indices:
        return None
    session = nse_indices.get("session_date")
    row = next(
        (r for r in nse_indices.get("indices") or [] if str(r.get("name", "")).upper() == label.upper()),
        None,
    )
    if not session or not row:
        return None

    session_ts = pd.Timestamp(session)
    last_ts = pd.Timestamp(last_date).tz_localize(None).normalize()
    if session_ts <= last_ts:
        return None

    values = [row.get(key) for key in ("open", "high", "low", "last", "prev_close")]
    if any(v is None or not v > 0 for v in values):
        warnings.append(f"{context}: Yahoo stops at {last_ts.date()}, NSE {session} bar incomplete — not filled")
        return None
    prev_close = row["prev_close"]
    gap_days = (session_ts - last_ts).days
    tolerance = max(_SPLICE_TOLERANCE_ABS, abs(last_close) * _SPLICE_TOLERANCE_REL)
    if gap_days > _SPLICE_MAX_GAP_DAYS or abs(prev_close - last_close) > tolerance:
        warnings.append(
            f"{context}: Yahoo stops at {last_ts.date()} (close {last_close:.2f}) but NSE's {session} "
            f"bar follows a close of {prev_close:.2f} — more than one session missing, not filled"
        )
        return None
    return session_ts, row


def _naive_dates(index: pd.Index) -> pd.DatetimeIndex:
    index = pd.DatetimeIndex(index)
    if index.tz is not None:
        index = index.tz_localize(None)
    return index.normalize()


def _nse_bars(rows: list[tuple[pd.Timestamp, dict[str, float]]], like: pd.DataFrame) -> pd.DataFrame:
    """NSE bars as a frame with `like`'s columns, timezone and index name."""
    stamps = [ts.tz_localize(like.index.tz) if like.index.tz is not None else ts for ts, _ in rows]
    values = [
        {"Open": b["open"], "High": b["high"], "Low": b["low"], "Close": b["close"], "Adj Close": b["close"]}
        for _, b in rows
    ]
    frame = pd.DataFrame(values, index=pd.DatetimeIndex(stamps, name=like.index.name))
    return frame.reindex(columns=like.columns)


# Yahoo and NSE closes agree to rounding (checked over two years: max 0.005).
# A larger gap on any shared day means the feeds disagree, and mixing them
# would be worse than either alone.
_HISTORY_MATCH_ABS = 0.02
_HISTORY_MATCH_REL = 2e-5
_HISTORY_MIN_OVERLAP = 20


def _merge_nse_history(
    frame: pd.DataFrame, history: list[dict[str, Any]] | None, context: str, warnings: list[str]
) -> tuple[pd.DataFrame, list[str]]:
    """Insert NSE sessions Yahoo lacks: special sessions and a late last bar."""
    if not history:
        return frame, []
    hist = pd.DataFrame(history)
    hist.index = pd.DatetimeIndex(pd.to_datetime(hist["date"]))
    yahoo_dates = _naive_dates(frame.index)
    common = hist.index.intersection(yahoo_dates)
    if len(common) < _HISTORY_MIN_OVERLAP:
        warnings.append(f"{context}: NSE history overlaps Yahoo on only {len(common)} days — not merged")
        return frame, []

    yahoo_close = pd.Series(frame["Close"].to_numpy(dtype=float), index=yahoo_dates).loc[common]
    nse_close = hist.loc[common, "close"].astype(float)
    tolerance = (nse_close.abs() * _HISTORY_MATCH_REL).clip(lower=_HISTORY_MATCH_ABS)
    mismatched = common[((yahoo_close - nse_close).abs() > tolerance).to_numpy()]
    if len(mismatched):
        day = mismatched[-1]
        warnings.append(
            f"{context}: Yahoo and NSE closes disagree on {len(mismatched)} day(s), e.g. {day.date()} "
            f"(Yahoo {yahoo_close.loc[day]:.2f}, NSE {nse_close.loc[day]:.2f}) — NSE history not merged"
        )
        return frame, []

    missing = hist.index.difference(yahoo_dates)
    missing = missing[missing > yahoo_dates[0]]
    if not len(missing):
        return frame, []
    bars = _nse_bars([(ts, hist.loc[ts].to_dict()) for ts in missing], frame)
    return pd.concat([frame, bars]).sort_index(), [ts.date().isoformat() for ts in missing]


def _fill_from_nse(
    frame: pd.DataFrame,
    label: str,
    nse_indices: dict[str, Any] | None,
    nse_history: list[dict[str, Any]] | None,
    warnings: list[str],
    context: str,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Complete Yahoo's daily history from NSE.

    First official NSE history (special sessions, and usually the late last
    bar); then, if the latest session is still missing, the allIndices bar.
    Returns the frame and provenance for the payload.
    """
    yahoo_dates = set(_naive_dates(frame.index))
    frame, added = _merge_nse_history(frame, nse_history, context, warnings)

    found = _missing_nse_session(
        frame.index[-1], float(frame["Close"].iloc[-1]), label, nse_indices, warnings, context
    )
    if found is not None:
        session_ts, row = found
        bar = {"open": row["open"], "high": row["high"], "low": row["low"], "close": row["last"]}
        frame = pd.concat([frame, _nse_bars([(session_ts, bar)], frame)])
        added.append(session_ts.date().isoformat())

    last = _naive_dates(frame.index[-1:])[0]
    if last not in yahoo_dates:
        warnings.append(
            f"{context}: Yahoo had no {last.date()} bar yet — latest session taken from NSE"
        )
    return frame, {
        "last_bar_source": "yahoo" if last in yahoo_dates else "nse",
        "nse_filled_dates": added,
    }


def fetch_index_technicals(
    warnings: list[str],
    nse_indices: dict[str, Any] | None = None,
    nse_history: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Moving averages, oscillators and chart series for Nifty and Bank Nifty.

    nse_indices (fetch_nse_indices) and nse_history (fetch_nse_index_history per
    label) complete Yahoo's history where it lacks NSE sessions.
    """
    result: dict[str, Any] = {}
    tickers = list(INDEX_TECHNICAL_TICKERS.values())

    try:
        frame = _download(tickers, period="2y")
    except Exception as exc:
        warnings.append(f"index_technicals: {exc}")
        return result

    for label, ticker in INDEX_TECHNICAL_TICKERS.items():
        sub = _extract(frame, ticker)
        if sub is None or len(sub) < 30:
            warnings.append(f"index_technicals_{label}: insufficient history for {ticker}")
            continue
        sub, provenance = _fill_from_nse(
            sub, label, nse_indices, (nse_history or {}).get(label), warnings, f"index_technicals_{label}"
        )
        session = (nse_indices or {}).get("session_date")
        if label in BSE_INDICES and session:
            sub, provenance = _fill_bse_close_from_quote(sub, frame, ticker, session, provenance, warnings, label)
        result[label] = _index_snapshot(label, ticker, sub)
        result[label].update(provenance)
        if label in BSE_INDICES and session and result[label]["date"] < session:
            # No second source for BSE indices: say it is late rather than
            # leave it looking as current as the NSE indices beside it.
            result[label]["behind_session"] = session
            warnings.append(
                f"index_technicals_{label}: Yahoo's latest bar is {result[label]['date']}, "
                f"behind the {session} session — Yahoo's quote could not complete it either"
            )
    return result


def _fill_bse_close_from_quote(
    sub: pd.DataFrame,
    raw: pd.DataFrame | None,
    ticker: str,
    session: str,
    provenance: dict[str, Any],
    warnings: list[str],
    label: str,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Complete a BSE index's latest session from Yahoo's quote.

    At 07:50 IST Yahoo's daily row for the last Sensex session often has its
    open, high and low but no close yet, so it is dropped as incomplete. The
    quote endpoint already carries the official close (regularMarketPrice,
    stamped after the 15:30 IST close), which completes that row.
    """
    last = _naive_dates(sub.index[-1:])[0]
    session_ts = pd.Timestamp(session)
    if session_ts <= last or (session_ts - last).days > _SPLICE_MAX_GAP_DAYS:
        return sub, provenance
    try:
        meta = yf.Ticker(ticker).get_history_metadata() or {}
    except Exception as exc:
        warnings.append(f"index_technicals_{label}: Yahoo quote fallback failed ({exc})")
        return sub, provenance
    price, stamp = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if not price or not stamp:
        return sub, provenance
    quoted = pd.Timestamp(stamp, unit="s", tz="UTC").tz_convert("Asia/Kolkata")
    if quoted.date() != session_ts.date() or (quoted.hour, quoted.minute) < _QUOTE_AFTER_CLOSE:
        return sub, provenance

    partial = _partial_row(raw, ticker, session_ts)
    high = meta.get("regularMarketDayHigh") or (partial or {}).get("High")
    low = meta.get("regularMarketDayLow") or (partial or {}).get("Low")
    open_ = (partial or {}).get("Open")
    if not all(v and v > 0 for v in (open_, high, low)):
        return sub, provenance
    bar = {"open": float(open_), "high": float(high), "low": float(low), "close": float(price)}
    sub = pd.concat([sub, _nse_bars([(session_ts, bar)], sub)])
    warnings.append(
        f"index_technicals_{label}: Yahoo's {session} daily bar had no close yet — "
        "close taken from Yahoo's quote"
    )
    return sub, {**provenance, "last_bar_source": "yahoo_quote"}


# The quote is a closing price only once the 15:30 IST close has passed.
_QUOTE_AFTER_CLOSE = (15, 30)


def _partial_row(raw: pd.DataFrame | None, ticker: str, session_ts: pd.Timestamp) -> dict[str, float] | None:
    """The session's row from the raw download, before NaN closes are dropped."""
    if raw is None or raw.empty:
        return None
    try:
        frame = raw[ticker] if isinstance(raw.columns, pd.MultiIndex) else raw
    except KeyError:
        return None
    rows = frame[_naive_dates(frame.index) == session_ts]
    if rows.empty:
        return None
    row = rows.iloc[-1]
    return {key: float(row[key]) for key in ("Open", "High", "Low") if key in row and pd.notna(row[key])}

def _index_snapshot(label: str, ticker: str, frame: pd.DataFrame) -> dict[str, Any]:
    closes = frame["Close"]
    close = float(closes.iloc[-1])
    prev_close = float(closes.iloc[-2])

    smas = {period: closes.rolling(period).mean() for period in MA_PERIODS}
    emas = {period: closes.ewm(span=period, adjust=False).mean() for period in MA_PERIODS}
    rsi = _rsi(closes)
    macd, signal, hist = _macd(closes)
    bb_upper, bb_mid, bb_lower = _bollinger(closes)
    atr = _atr(frame)

    moving_averages = []
    for period in MA_PERIODS:
        sma_value = _round(smas[period].iloc[-1])
        moving_averages.append(
            {
                "period": period,
                "sma": sma_value,
                "ema": _round(emas[period].iloc[-1]),
                "distance_pct": _round((close - sma_value) / sma_value * 100 if sma_value else None),
                "position": "Above" if sma_value is not None and close >= sma_value else "Below" if sma_value is not None else "N/A",
            }
        )

    last_macd = _round(macd.iloc[-1])
    last_signal = _round(signal.iloc[-1])
    last_rsi = _round(rsi.iloc[-1], 1)
    upper, lower = _round(bb_upper.iloc[-1]), _round(bb_lower.iloc[-1])

    indicators = [
        {
            "name": "RSI (14)",
            "value": last_rsi,
            "status": _rsi_status(last_rsi),
            "note": "Overbought above 70, oversold below 30",
        },
        {
            "name": "MACD (12,26,9)",
            "value": last_macd,
            "status": "Bullish" if last_macd is not None and last_signal is not None and last_macd >= last_signal else "Bearish" if last_macd is not None else "N/A",
            "note": f"Signal {last_signal if last_signal is not None else 'N/A'} · Histogram {_round(hist.iloc[-1])}",
        },
        {
            "name": "Bollinger (20,2)",
            "value": _round(bb_mid.iloc[-1]),
            "status": _bollinger_status(close, upper, lower),
            "note": f"Upper {upper if upper is not None else 'N/A'} · Lower {lower if lower is not None else 'N/A'}",
        },
        {
            "name": "ATR (14)",
            "value": _round(atr.iloc[-1]),
            "status": "Volatility",
            "note": f"{_round(atr.iloc[-1] / close * 100 if close else None)}% of spot — expected daily range",
        },
    ]

    day_open = _round(frame["Open"].iloc[-1]) if "Open" in frame.columns else None
    snapshot = {
        "label": label,
        "ticker": ticker,
        "date": str(frame.index[-1].date()),
        "close": _round(close),
        "open": day_open,
        # The overnight gap, which is the part of the session a pre-market
        # brief is actually calling.
        "gap_pct": _round((day_open - prev_close) / prev_close * 100 if day_open and prev_close else None),
        "change": _round(close - prev_close),
        "change_pct": _round((close - prev_close) / prev_close * 100 if prev_close else None),
        "week_pct": _round(_change_pct(closes, LOOKBACK_SESSIONS["week"])),
        "month_pct": _round(_change_pct(closes, LOOKBACK_SESSIONS["month"])),
        "year_high": _round(closes.tail(250).max()),
        "year_low": _round(closes.tail(250).min()),
        "moving_averages": moving_averages,
        "indicators": indicators,
        "trend": _ma_trend(close, moving_averages),
        "series": _chart_series(frame, closes, smas, rsi, macd, signal, hist, bb_upper, bb_lower),
    }
    snapshot.update(
        {
            "levels": _pivot_levels(float(frame["High"].iloc[-1]), float(frame["Low"].iloc[-1]), close),
        }
    )
    return snapshot


def _rsi_status(value: float | None) -> str:
    if value is None:
        return "N/A"
    if value >= 70:
        return "Overbought"
    if value <= 30:
        return "Oversold"
    if value >= 55:
        return "Bullish"
    if value <= 45:
        return "Bearish"
    return "Neutral"


def _bollinger_status(close: float, upper: float | None, lower: float | None) -> str:
    if upper is None or lower is None:
        return "N/A"
    if close >= upper:
        return "Upper band breakout"
    if close <= lower:
        return "Lower band breakdown"
    return "Inside bands"


def _ma_trend(close: float, moving_averages: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise price against the MA stack into one headline verdict."""
    available = [ma for ma in moving_averages if ma["sma"] is not None]
    if not available:
        return {"label": "N/A", "above": 0, "total": 0, "note": "Not enough history"}
    above = sum(1 for ma in available if close >= ma["sma"])
    ratio = above / len(available)
    if ratio == 1:
        label = "Strong uptrend"
    elif ratio >= 0.5:
        label = "Mild uptrend"
    elif ratio > 0:
        label = "Mild downtrend"
    else:
        label = "Strong downtrend"
    return {
        "label": label,
        "above": above,
        "total": len(available),
        "note": f"Spot above {above} of {len(available)} moving averages",
    }


def _chart_series(
    frame: pd.DataFrame,
    closes: pd.Series,
    smas: dict[int, pd.Series],
    rsi: pd.Series,
    macd: pd.Series,
    signal: pd.Series,
    hist: pd.Series,
    bb_upper: pd.Series,
    bb_lower: pd.Series,
) -> list[dict[str, Any]]:
    """Trailing window of price + indicator values for the dashboard charts."""
    tail = min(INDEX_SERIES_BARS, len(frame))
    dates = [str(value.date()) for value in frame.index[-tail:]]
    series = []
    for offset, date in enumerate(dates):
        idx = len(frame) - tail + offset
        point = {
            "date": date,
            "close": _round(closes.iloc[idx]),
            "rsi": _round(rsi.iloc[idx], 1),
            "macd": _round(macd.iloc[idx]),
            "signal": _round(signal.iloc[idx]),
            "hist": _round(hist.iloc[idx]),
            "bb_upper": _round(bb_upper.iloc[idx]),
            "bb_lower": _round(bb_lower.iloc[idx]),
        }
        for period, values in smas.items():
            point[f"sma{period}"] = _round(values.iloc[idx])
        series.append(point)
    return series


def fetch_vix_regime(
    warnings: list[str],
    nse_indices: dict[str, Any] | None = None,
    nse_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """India VIX today against its own trailing range.

    A fixed "VIX < 15" threshold is a constant in a low-volatility regime, so the
    bias model prefers a percentile read. Returns an empty dict when the series
    cannot be fetched, which makes the model fall back to absolute thresholds.
    """
    try:
        frame = yf.download(
            INDIA_VIX_TICKER,
            period=INDIA_VIX_LOOKBACK,
            interval="1d",
            progress=False,
            auto_adjust=False,
        )
    except Exception as exc:
        warnings.append(f"vix_regime: {exc}")
        return {}

    if frame is None or frame.empty or "Close" not in frame.columns:
        warnings.append("vix_regime: no India VIX history returned")
        return {}

    closes = frame["Close"]
    # A single-ticker download can still come back column-wise as a frame.
    if isinstance(closes, pd.DataFrame):
        closes = closes.iloc[:, 0]
    closes = closes.dropna()
    if len(closes) < 60:
        warnings.append(f"vix_regime: only {len(closes)} sessions of India VIX history")
        return {}

    completed, provenance = _fill_from_nse(
        closes.to_frame("Close"), "INDIA VIX", nse_indices, nse_history, warnings, "vix_regime"
    )
    closes = completed["Close"]

    level = float(closes.iloc[-1])
    percentile = float((closes <= level).sum()) / len(closes) * 100
    return {
        "ticker": INDIA_VIX_TICKER,
        "date": str(closes.index[-1].date()),
        "level": _round(level),
        "percentile": _round(percentile, 1),
        "low": _round(closes.min()),
        "high": _round(closes.max()),
        "median": _round(closes.median()),
        "sessions": int(len(closes)),
        "lookback": INDIA_VIX_LOOKBACK,
        **provenance,
    }
