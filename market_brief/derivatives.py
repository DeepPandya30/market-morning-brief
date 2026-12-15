"""F&O positioning: futures OI buildup per stock, the ban list and MWPL usage.

Everything comes from NSE's archive files rather than live APIs:

* The UDiFF F&O bhavcopy carries, for every futures contract, the session's
  close, the previous close, OI and the change in OI. Price change and OI
  change therefore always describe the same session, which a mix of Yahoo
  prices and NSE OI would not (Yahoo is often a session late at 07:50 IST).
* fo_secban.csv lists the stocks in the ban period for the next trade date.
* combineoi_<date> gives each stock's open interest against its market-wide
  position limit (MWPL), which shows the stocks about to enter the ban.

OI is summed across all expiries so a rollover (OI moving from the near to the
next month) does not read as unwinding; price change is the nearest futures
contract that is not expiring that day.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from .config import (
    FO_BAN_URL,
    FO_BHAVCOPY_URL,
    FO_IDEA_COUNT,
    FO_IDEA_MIN_OI_PCT,
    FO_IDEA_MIN_PRICE_PCT,
    FO_LOOKBACK_DAYS,
    FO_MWPL_URL,
    FO_NEAR_BAN_PCT,
)
from .nse_client import NSEClient
from .utils import now_ist

FUTURES_TYPES = {"STF": "stock", "IDF": "index"}

LONG_BUILDUP = "Long buildup"
SHORT_BUILDUP = "Short buildup"
SHORT_COVERING = "Short covering"
LONG_UNWINDING = "Long unwinding"
NEUTRAL = "Neutral"

# What each buildup says about the next session, for the dashboard.
CATEGORY_READ = {
    LONG_BUILDUP: "Fresh longs: price up with rising OI — bullish",
    SHORT_BUILDUP: "Fresh shorts: price down with rising OI — bearish",
    SHORT_COVERING: "Shorts exiting: price up with falling OI — bullish but weaker",
    LONG_UNWINDING: "Longs exiting: price down with falling OI — bearish but weaker",
    NEUTRAL: "No clear positioning change",
}


def _round(value: Any, digits: int = 2) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(number):
        return None
    return round(number, digits)


def classify(price_pct: float | None, oi_change: float | None) -> str:
    """The classic price/OI quadrant."""
    if price_pct is None or oi_change is None or price_pct == 0 or oi_change == 0:
        return NEUTRAL
    if oi_change > 0:
        return LONG_BUILDUP if price_pct > 0 else SHORT_BUILDUP
    return SHORT_COVERING if price_pct > 0 else LONG_UNWINDING


def _read_zipped_csv(content: bytes) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        name = next(n for n in archive.namelist() if n.lower().endswith(".csv"))
        frame = pd.read_csv(archive.open(name))
    frame.columns = [str(c).strip() for c in frame.columns]
    return frame


def _latest_bhavcopy(
    client: NSEClient, today: date, warnings: list[str]
) -> tuple[pd.DataFrame | None, date | None]:
    """The most recent published F&O bhavcopy on or before today."""
    day = today
    for _ in range(FO_LOOKBACK_DAYS + 1):
        if day.weekday() < 5:
            try:
                content = client.get_file(FO_BHAVCOPY_URL.format(yyyymmdd=day.strftime("%Y%m%d")))
            except Exception as exc:
                warnings.append(f"fo_bhavcopy: {exc}")
                return None, None
            if content:
                try:
                    return _read_zipped_csv(content), day
                except Exception as exc:
                    warnings.append(f"fo_bhavcopy: unreadable file for {day}: {exc}")
                    return None, None
        day -= timedelta(days=1)
    warnings.append(f"fo_bhavcopy: none published in the {FO_LOOKBACK_DAYS} days to {today}")
    return None, None


def build_buildup(bhav: pd.DataFrame) -> tuple[list[dict[str, Any]], bool]:
    """One row per F&O underlying; and whether the session was an expiry day."""
    futures = bhav[bhav["FinInstrmTp"].isin(FUTURES_TYPES)].copy()
    if futures.empty:
        return [], False
    futures["XpryDt"] = pd.to_datetime(futures["XpryDt"])
    futures["TradDt"] = pd.to_datetime(futures["TradDt"])
    expiry_day = bool((futures["XpryDt"] == futures["TradDt"]).any())

    rows: list[dict[str, Any]] = []
    for symbol, group in futures.groupby("TckrSymb"):
        live = group[group["XpryDt"] > group["TradDt"]]
        near = (live if not live.empty else group).sort_values("XpryDt").iloc[0]

        close = float(near["ClsPric"])
        prev_close = float(near["PrvsClsgPric"])
        price_pct = (close - prev_close) / prev_close * 100 if prev_close > 0 else None

        oi = float(group["OpnIntrst"].sum())
        oi_change = float(group["ChngInOpnIntrst"].sum())
        prev_oi = oi - oi_change
        oi_pct = oi_change / prev_oi * 100 if prev_oi > 0 else None

        rows.append(
            {
                "symbol": str(symbol),
                "kind": FUTURES_TYPES[str(near["FinInstrmTp"])],
                "near_expiry": near["XpryDt"].date().isoformat(),
                "fut_close": _round(close),
                "fut_prev_close": _round(prev_close),
                "price_pct": _round(price_pct),
                "underlying": _round(near.get("UndrlygPric")),
                "oi": int(oi),
                "oi_change": int(oi_change),
                "oi_pct": _round(oi_pct),
                "lot_size": int(near["NewBrdLotQty"]) if pd.notna(near.get("NewBrdLotQty")) else None,
                "turnover_cr": _round(float(group["TtlTrfVal"].sum()) / 1e7),
                "category": classify(_round(price_pct), oi_change),
            }
        )
    rows.sort(key=lambda r: abs(r["oi_pct"] or 0), reverse=True)
    return rows, expiry_day


def parse_ban_list(text: str) -> dict[str, Any]:
    """fo_secban.csv: a 'Securities in Ban For Trade Date 16-DEC-2026:' header, then 'n,SYMBOL' lines."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    trade_date = None
    symbols: list[str] = []
    for line in lines:
        if "trade date" in line.lower():
            stamp = line.split("Date", 1)[-1].strip(" :")
            try:
                trade_date = datetime.strptime(stamp, "%d-%b-%Y").date().isoformat()
            except ValueError:
                trade_date = None
            continue
        parts = [p.strip() for p in line.split(",")]
        symbol = parts[-1].upper() if parts else ""
        if symbol and symbol not in {"NIL", "NONE"} and not symbol.isdigit():
            symbols.append(symbol)
    return {"trade_date": trade_date, "symbols": symbols}


def parse_mwpl(frame: pd.DataFrame) -> dict[str, dict[str, Any]]:
    """Symbol -> MWPL usage from a combineoi csv."""
    out: dict[str, dict[str, Any]] = {}
    for _, row in frame.iterrows():
        symbol = str(row.get("NSE Symbol", "")).strip().upper()
        mwpl = pd.to_numeric(row.get("MWPL"), errors="coerce")
        fut_eq = pd.to_numeric(row.get("Future Equivalent Open Interest"), errors="coerce")
        if not symbol or pd.isna(mwpl) or mwpl <= 0 or pd.isna(fut_eq):
            continue
        out[symbol] = {
            "mwpl_pct": _round(fut_eq / mwpl * 100, 1),
            "limit_next_day": str(row.get("Limit for Next Day", "")).strip() or None,
        }
    return out


def trade_ideas(rows: list[dict[str, Any]], banned: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Strongest fresh positioning per side, excluding banned stocks."""
    def pick(category: str) -> list[dict[str, Any]]:
        chosen = [
            r
            for r in rows
            if r["kind"] == "stock"
            and r["category"] == category
            and r["symbol"] not in banned
            and abs(r["price_pct"] or 0) >= FO_IDEA_MIN_PRICE_PCT
            and (r["oi_pct"] or 0) >= FO_IDEA_MIN_OI_PCT
        ]
        chosen.sort(key=lambda r: r["oi_pct"] or 0, reverse=True)
        return chosen[:FO_IDEA_COUNT]

    return {"bullish": pick(LONG_BUILDUP), "bearish": pick(SHORT_BUILDUP)}


def fetch_fo_positioning(
    client: NSEClient, warnings: list[str], today: date | None = None
) -> dict[str, Any]:
    today = today or now_ist().date()
    result: dict[str, Any] = {
        "session_date": None,
        "expiry_day": False,
        "ban": {"trade_date": None, "symbols": []},
        "near_ban": [],
        "index_rows": [],
        "rows": [],
        "ideas": {"bullish": [], "bearish": []},
        "counts": {},
        "criteria": {
            "min_price_pct": FO_IDEA_MIN_PRICE_PCT,
            "min_oi_pct": FO_IDEA_MIN_OI_PCT,
            "near_ban_pct": FO_NEAR_BAN_PCT,
        },
        "category_read": CATEGORY_READ,
    }

    try:
        content = client.get_file(FO_BAN_URL)
        if content:
            result["ban"] = parse_ban_list(content.decode("utf-8", errors="replace"))
        else:
            warnings.append("fo_ban: ban list not published")
    except Exception as exc:
        warnings.append(f"fo_ban: {exc}")
    ban_date = result["ban"]["trade_date"]
    if ban_date and ban_date < today.isoformat():
        warnings.append(f"fo_ban: latest ban list is for {ban_date}, not {today} — may be out of date")
    banned = set(result["ban"]["symbols"])

    bhav, session = _latest_bhavcopy(client, today, warnings)
    if bhav is None or session is None:
        return result
    result["session_date"] = session.isoformat()

    mwpl: dict[str, dict[str, Any]] = {}
    try:
        content = client.get_file(FO_MWPL_URL.format(ddmmyyyy=session.strftime("%d%m%Y")))
        if content:
            mwpl = parse_mwpl(_read_zipped_csv(content))
        else:
            warnings.append(f"fo_mwpl: MWPL file for {session} not published")
    except Exception as exc:
        warnings.append(f"fo_mwpl: {exc}")

    try:
        rows, expiry_day = build_buildup(bhav)
    except Exception as exc:
        warnings.append(f"fo_buildup: {exc}")
        return result

    for row in rows:
        usage = mwpl.get(row["symbol"]) or {}
        row["mwpl_pct"] = usage.get("mwpl_pct")
        row["banned"] = row["symbol"] in banned
        row["near_ban"] = (not row["banned"]) and (row["mwpl_pct"] or 0) >= FO_NEAR_BAN_PCT

    result["expiry_day"] = expiry_day
    result["index_rows"] = [r for r in rows if r["kind"] == "index"]
    result["rows"] = [r for r in rows if r["kind"] == "stock"]
    result["ideas"] = trade_ideas(result["rows"], banned)
    result["near_ban"] = sorted(
        (
            {"symbol": s, **u}
            for s, u in mwpl.items()
            if s not in banned and (u["mwpl_pct"] or 0) >= FO_NEAR_BAN_PCT
        ),
        key=lambda r: r["mwpl_pct"],
        reverse=True,
    )
    counts: dict[str, int] = {}
    for row in result["rows"]:
        counts[row["category"]] = counts.get(row["category"], 0) + 1
    result["counts"] = counts
    return result
