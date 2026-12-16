"""EIA Weekly Petroleum Status Report (WPSR) — the crude oil section.

EIA releases the data tables every Wednesday at 10:30 a.m. eastern and the
Highlights write-up at 1:00 p.m. eastern, both covering the week ending the
previous Friday. 1:00 p.m. ET is 22:30 IST (23:30 in US winter), so a Wednesday
morning brief can only ever carry the *previous* week's report: the daily
pipeline renders whatever the latest available release is, and a separate
Wednesday-evening job refreshes this section once the new week is out. When
Monday is a US federal holiday the whole release slips to Thursday.

Every number is read from EIA's weekly supply history workbook by series id
(see PETROLEUM_HISTORY_URL in config for why not the retired Table 9). Failures
fall back to the previous run's cache rather than blanking the dashboard
section.
"""

from __future__ import annotations

import io
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from .config import (
    NEWS_USER_AGENT,
    PETROLEUM_ACTIVITY_ROWS,
    PETROLEUM_BUILD_THRESHOLD_MMBBL,
    PETROLEUM_HIGHLIGHTS_URL,
    PETROLEUM_HISTORY_URL,
    PETROLEUM_LANDING_URL,
    PETROLEUM_SERIES_URL,
    PETROLEUM_STOCK_ROWS,
)
from .utils import now_ist

REQUEST_TIMEOUT = 60

# EIA data-browser workbooks: row 1 holds series ids, row 2 descriptions, and
# dated weekly values start on row 3 of each "Data N" sheet.
SERIES_ID_ROW = 1
FIRST_DATA_ROW = 3

# The year-ago column of the old Table 9 was the week 52 weeks earlier.
YEAR_AGO_DAYS = 364
FOUR_WEEKS = 4

Series = dict[date, float]


def fetch_petroleum_status(
    warnings: list[str],
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Build the crude oil payload, falling back to cache on failure."""
    cached = _load_cache(cache_path)

    try:
        payload = _build_payload(_download_series())
    except Exception as exc:
        warnings.append(f"petroleum_status: EIA weekly history fetch failed ({exc})")
        if cached:
            cached["from_cache"] = True
            cached["cache_reason"] = str(exc)
            return cached
        return _empty_payload()

    if not payload.get("stocks"):
        warnings.append("petroleum_status: EIA history parsed but carried no stock rows")
        if cached:
            cached["from_cache"] = True
            cached["cache_reason"] = "no stock rows in fetched history"
            return cached

    payload["signal"] = _build_signal(payload)
    payload["stats"] = _build_stats(payload)
    _write_cache(cache_path, payload)
    return payload


# ---------------------------------------------------------------------------
# Download and parse
# ---------------------------------------------------------------------------


def _needed_series() -> set[str]:
    return {row[1] for row in PETROLEUM_STOCK_ROWS} | {row[1] for row in PETROLEUM_ACTIVITY_ROWS}


def _download_series() -> dict[str, Series]:
    """Every configured series, from the workbook plus per-series fallbacks."""
    needed = _needed_series()
    series = _parse_workbook(_download(PETROLEUM_HISTORY_URL), needed)
    for series_id in sorted(needed - series.keys()):
        series.update(_parse_workbook(_download(PETROLEUM_SERIES_URL.format(series=series_id)), {series_id}))
    missing = needed - series.keys()
    if missing:
        raise ValueError(f"series missing from EIA history: {', '.join(sorted(missing))}")
    return series


def _download(url: str) -> bytes:
    response = requests.get(
        url,
        timeout=REQUEST_TIMEOUT,
        headers={"User-Agent": NEWS_USER_AGENT, "Accept": "*/*"},
    )
    response.raise_for_status()
    if response.content[:15].lstrip().lower().startswith((b"<!doctype", b"<html")):
        raise ValueError(f"{url} returned an HTML page, not a workbook")
    return response.content


def _parse_workbook(raw: bytes, wanted: set[str]) -> dict[str, Series]:
    sheets = pd.read_excel(io.BytesIO(raw), sheet_name=None, header=None)
    found: dict[str, Series] = {}
    for name, frame in sheets.items():
        if not str(name).startswith("Data") or frame.shape[0] <= FIRST_DATA_ROW:
            continue
        ids = [str(value).strip() for value in frame.iloc[SERIES_ID_ROW].tolist()]
        dates = pd.to_datetime(frame.iloc[FIRST_DATA_ROW:, 0], errors="coerce")
        for column, series_id in enumerate(ids):
            if series_id not in wanted or series_id in found:
                continue
            values = pd.to_numeric(frame.iloc[FIRST_DATA_ROW:, column], errors="coerce")
            found[series_id] = {
                stamp.date(): float(value)
                for stamp, value in zip(dates, values)
                if pd.notna(stamp) and pd.notna(value)
            }
    return found


def _build_payload(series: dict[str, Series]) -> dict[str, Any]:
    # The report week is the latest one the headline crude series carries;
    # every other series is read at that same week so a partial update can
    # never mix two reports.
    headline = series[PETROLEUM_STOCK_ROWS[0][1]]
    weeks = sorted(headline)
    if len(weeks) < 2:
        raise ValueError("EIA history has fewer than two weeks of crude stocks")
    week, prior = weeks[-1], weeks[-2]
    year_ago = _nearest_week(weeks, week - timedelta(days=YEAR_AGO_DAYS))

    payload = _empty_payload()
    payload.update(_release_dates(week, prior, year_ago))

    for key, series_id, name in PETROLEUM_STOCK_ROWS:
        values = _week_values(series[series_id], week, prior, year_ago)
        if values["latest"] is None:
            continue
        # Workbook stocks are thousand barrels; the dashboard shows millions.
        scaled = {k: None if v is None else v / 1000 for k, v in values.items()}
        payload["stocks"].append(_stock_entry(key, name, scaled))

    for key, series_id, name, unit in PETROLEUM_ACTIVITY_ROWS:
        values = _week_values(series[series_id], week, prior, year_ago)
        if values["latest"] is None:
            continue
        payload["activity"].append(_activity_entry(key, name, unit, values))

    payload["by_key"] = {row["key"]: row for row in payload["stocks"]}
    payload["by_key"].update({row["key"]: row for row in payload["activity"]})
    return payload


def _nearest_week(weeks: list[date], target: date) -> date | None:
    """The reported week closest to target, if one is within three days."""
    best = min(weeks, key=lambda day: abs((day - target).days), default=None)
    return best if best is not None and abs((best - target).days) <= 3 else None


def _week_values(values: Series, week: date, prior: date, year_ago: date | None) -> dict[str, float | None]:
    recent = [values.get(week - timedelta(weeks=n)) for n in range(FOUR_WEEKS)]
    return {
        "latest": values.get(week),
        "prior": values.get(prior),
        "year_ago": values.get(year_ago) if year_ago else None,
        "four_week_avg": sum(recent) / FOUR_WEEKS if None not in recent else None,
    }


def _round(value: float | None, digits: int = 3) -> float | None:
    return None if value is None else round(value, digits)


def _stock_entry(key: str, name: str, cells: dict[str, float | None]) -> dict[str, Any]:
    latest, prior, year_ago = cells["latest"], cells["prior"], cells["year_ago"]
    change = None if latest is None or prior is None else latest - prior
    year_ago_change = None if latest is None or year_ago is None else latest - year_ago
    return {
        "key": key,
        "name": name,
        "unit": "MMbbl",
        "stocks": _round(latest),
        "prior": _round(prior),
        "change": _round(change),
        "pct_change": _round(_pct(change, prior), 2),
        "year_ago": _round(year_ago),
        "year_ago_change": _round(year_ago_change),
        "year_ago_pct": _round(_pct(year_ago_change, year_ago), 2),
    }


def _activity_entry(key: str, name: str, unit: str, cells: dict[str, float | None]) -> dict[str, Any]:
    latest, prior, year_ago = cells["latest"], cells["prior"], cells["year_ago"]
    change = None if latest is None or prior is None else latest - prior
    return {
        "key": key,
        "name": name,
        "unit": unit,
        "value": _round(latest, 1),
        "prior": _round(prior, 1),
        "change": _round(change, 1),
        "year_ago": _round(year_ago, 1),
        "year_ago_change": _round(None if latest is None or year_ago is None else latest - year_ago, 1),
        "four_week_avg": _round(cells["four_week_avg"], 1),
    }


def _pct(change: float | None, base: float | None) -> float | None:
    if change is None or base in (None, 0):
        return None
    return change / abs(base) * 100


def _release_dates(week: date, prior: date | None, year_ago: date | None) -> dict[str, Any]:
    """Nominal release timing derived from the week-ending date.

    EIA publishes the week ending Friday on the following Wednesday, so the
    release date is inferred rather than scraped. A holiday week slips the real
    release to Thursday; the weekly job simply keeps retrying until the newer
    week appears, so an inferred date being a day early is harmless — it is a
    label, never a gate.
    """
    released = week + timedelta(days=(2 - week.weekday()) % 7 or 7)
    next_release = released + timedelta(days=7)
    today = now_ist().date()
    return {
        "week_ending": week.isoformat(),
        "week_ending_label": week.strftime("%d %b %Y"),
        "prior_week_ending": prior.isoformat() if prior else None,
        "prior_week_ending_label": prior.strftime("%d %b %Y") if prior else None,
        "year_ago_week_ending": year_ago.isoformat() if year_ago else None,
        "year_ago_label": year_ago.strftime("%d %b %Y") if year_ago else None,
        "released": released.isoformat(),
        "released_label": released.strftime("%d %b %Y"),
        # 1:00 p.m. ET, the Highlights slot, is 23:00 IST give or take the US
        # daylight-time shift.
        "released_ist_label": f"{released:%d %b %Y}, 11:00 PM IST",
        "next_release": next_release.isoformat(),
        "next_release_label": next_release.strftime("%d %b %Y"),
        "next_release_ist_label": f"{next_release:%d %b %Y}, 11:00 PM IST",
        "days_to_next_release": (next_release - today).days,
        "is_overdue": next_release < today,
    }


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def _build_signal(payload: dict[str, Any]) -> dict[str, Any]:
    """Turn the week's crude move into a read for an India-focused reader.

    A crude build points to softer oil prices, which is supportive for India as
    a net importer — the opposite of how the same print reads for an oil
    producer, so the note says which way it is being read.
    """
    lookup = payload.get("by_key") or {}
    crude = lookup.get("crude_commercial") or {}
    change = crude.get("change")
    if change is None:
        return {"label": "No read", "tone": "neutral", "note": "Crude stock change unavailable."}

    threshold = PETROLEUM_BUILD_THRESHOLD_MMBBL
    if change >= threshold:
        label, tone = "Crude build", "good"
        lead = f"Commercial crude stocks rose {abs(change):.1f} million barrels"
        read = "softer crude is supportive for India as a net importer"
    elif change <= -threshold:
        label, tone = "Crude draw", "bad"
        lead = f"Commercial crude stocks fell {abs(change):.1f} million barrels"
        read = "tighter crude lifts the import bill for India"
    else:
        label, tone = "Little changed", "neutral"
        lead = f"Commercial crude stocks moved {change:+.1f} million barrels"
        read = "too small to move the oil price on its own"

    parts = [f"{lead} — {read}"]

    gasoline = (lookup.get("gasoline") or {}).get("change")
    distillate = (lookup.get("distillate") or {}).get("change")
    if gasoline is not None and distillate is not None:
        parts.append(f"gasoline {gasoline:+.1f} and distillate {distillate:+.1f} million barrels")

    utilization = lookup.get("refinery_utilization") or {}
    if utilization.get("value") is not None:
        detail = f"refineries running at {utilization['value']:.1f}%"
        if utilization.get("change") is not None:
            detail += f" ({utilization['change']:+.1f} pt on the week)"
        parts.append(detail)

    return {"label": label, "tone": tone, "note": "; ".join(parts) + "."}


def _build_stats(payload: dict[str, Any]) -> dict[str, Any]:
    """Headline tiles: the numbers the Highlights leads with."""
    lookup = payload.get("by_key") or {}
    crude = lookup.get("crude_commercial") or {}
    cushing = lookup.get("cushing") or {}
    production = lookup.get("production") or {}
    utilization = lookup.get("refinery_utilization") or {}
    spr = lookup.get("spr") or {}
    return {
        "crude_stocks": crude.get("stocks"),
        "crude_change": crude.get("change"),
        "crude_vs_year_ago_pct": crude.get("year_ago_pct"),
        "cushing_stocks": cushing.get("stocks"),
        "cushing_change": cushing.get("change"),
        "production": production.get("value"),
        "production_change": production.get("change"),
        "refinery_utilization": utilization.get("value"),
        "refinery_utilization_change": utilization.get("change"),
        "spr_stocks": spr.get("stocks"),
        "spr_change": spr.get("change"),
    }


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def _empty_payload() -> dict[str, Any]:
    return {
        "source": "eia_wpsr",
        "title": "US Weekly Petroleum Status — Crude Oil",
        "landing_url": PETROLEUM_LANDING_URL,
        "highlights_url": PETROLEUM_HIGHLIGHTS_URL,
        "table_url": PETROLEUM_HISTORY_URL,
        "fetched_at": now_ist().strftime("%d %b %Y, %I:%M %p IST"),
        "fetched_at_iso": now_ist().isoformat(),
        "week_ending": None,
        "week_ending_label": None,
        "prior_week_ending": None,
        "prior_week_ending_label": None,
        "year_ago_week_ending": None,
        "year_ago_label": None,
        "released": None,
        "released_label": None,
        "released_ist_label": None,
        "next_release": None,
        "next_release_label": None,
        "next_release_ist_label": None,
        "days_to_next_release": None,
        "is_overdue": False,
        "stocks": [],
        "activity": [],
        "by_key": {},
        "signal": {},
        "stats": {},
        "from_cache": False,
    }


def _load_cache(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return cached if isinstance(cached, dict) else None


def _write_cache(path: Path | None, payload: dict[str, Any]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
    except Exception:
        # A cache write failure must never take the report down with it.
        pass
