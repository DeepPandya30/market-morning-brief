"""Second sources for late data: CM bhavcopy pivots, Sensex quote close, EIA history.

Offline, synthetic data. Run: python -m unittest discover tests
"""

from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest import mock

import pandas as pd

from market_brief import petroleum as P
from market_brief import technicals as T
from market_brief.config import PETROLEUM_ACTIVITY_ROWS, PETROLEUM_STOCK_ROWS


def _daily(dates: list[str], closes: list[float]) -> pd.DataFrame:
    index = pd.DatetimeIndex(pd.to_datetime(dates), name="Date")
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 10 for c in closes],
            "Low": [c - 10 for c in closes],
            "Close": closes,
            "Adj Close": closes,
            "Volume": [100.0] * len(closes),
        },
        index=index,
    )


BHAV_CSV = (
    "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE,"
    " AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
    "RELIANCE, EQ, 15-Dec-2026, 1280.00, 1281.00, 1289.50, 1270.60, 1274.10, 1274.00,"
    " 1279.00, 5000, 1.0, 10, 1, 1\n"
    "RELIANCE, BL, 15-Dec-2026, 1280.00, 9999.00, 9999.00, 9999.00, 9999.00, 9999.00,"
    " 1279.00, 5, 1.0, 1, 1, 1\n"
)


class FakeClient:
    def __init__(self, content: bytes | None) -> None:
        self.content = content

    def get_file(self, url: str, referer: str = "") -> bytes | None:
        return self.content


class CmBhavcopyTests(unittest.TestCase):
    def test_parses_eq_rows_with_padded_headers(self) -> None:
        bars = T._cm_bhavcopy(FakeClient(BHAV_CSV.encode()), "2026-12-15", [])
        self.assertEqual(
            bars["RELIANCE"],
            {"open": 1281.0, "high": 1289.5, "low": 1270.6, "close": 1274.0, "prev_close": 1280.0, "volume": 5000.0},
        )

    def test_unpublished_file_gives_nothing(self) -> None:
        self.assertEqual(T._cm_bhavcopy(FakeClient(None), "2026-12-15", []), {})
        self.assertEqual(T._cm_bhavcopy(None, "2026-12-15", []), {})


class StockSpliceTests(unittest.TestCase):
    bhav = {"RELIANCE": {"open": 1281.0, "high": 1289.5, "low": 1270.6, "close": 1274.0, "prev_close": 1280.0, "volume": 5000.0}}

    def test_appends_missing_session(self) -> None:
        sub = _daily(["2026-12-11", "2026-12-14"], [1275.0, 1280.0])
        out, filled = T._fill_stock_session(sub, "RELIANCE", "2026-12-15", self.bhav)
        self.assertTrue(filled)
        self.assertEqual(str(out.index[-1].date()), "2026-12-15")
        self.assertEqual(out["Close"].iloc[-1], 1274.0)
        self.assertEqual(out["High"].iloc[-1], 1289.5)

    def test_refuses_when_prev_close_disagrees(self) -> None:
        # A split or bonus between the two sources: the closes no longer line up.
        sub = _daily(["2026-12-11", "2026-12-14"], [2550.0, 2560.0])
        out, filled = T._fill_stock_session(sub, "RELIANCE", "2026-12-15", self.bhav)
        self.assertFalse(filled)
        self.assertEqual(len(out), 2)

    def test_leaves_current_history_alone(self) -> None:
        sub = _daily(["2026-12-14", "2026-12-15"], [1280.0, 1274.0])
        _, filled = T._fill_stock_session(sub, "RELIANCE", "2026-12-15", self.bhav)
        self.assertFalse(filled)


def _stamp(text: str) -> int:
    return int(pd.Timestamp(text, tz="Asia/Kolkata").timestamp())


class SensexQuoteTests(unittest.TestCase):
    def _run(self, meta: dict, raw: pd.DataFrame | None = None):
        sub = _daily(["2026-12-11", "2026-12-14"], [84605.19, 84602.55])
        if raw is None:
            raw = pd.concat([sub, _daily(["2026-12-15"], [84907.71])])
            raw.loc[raw.index[-1], ["Close", "Adj Close"]] = float("nan")
        ticker = mock.Mock()
        ticker.get_history_metadata.return_value = meta
        warnings: list[str] = []
        with mock.patch.object(T.yf, "Ticker", return_value=ticker):
            out, prov = T._fill_bse_close_from_quote(
                sub, raw, "^BSESN", "2026-12-15", {"last_bar_source": "yahoo"}, warnings, "SENSEX"
            )
        return out, prov, warnings

    def test_completes_row_with_quote_close(self) -> None:
        out, prov, warnings = self._run({
            "regularMarketPrice": 84489.31,
            "regularMarketTime": _stamp("2026-12-15 15:42"),
            "regularMarketDayHigh": 84984.44,
            "regularMarketDayLow": 84212.8,
        })
        self.assertEqual(prov["last_bar_source"], "yahoo_quote")
        self.assertEqual(str(out.index[-1].date()), "2026-12-15")
        self.assertEqual(out["Close"].iloc[-1], 84489.31)
        self.assertEqual(out["Open"].iloc[-1], 84907.71)
        self.assertEqual(len(warnings), 1)

    def test_refuses_mid_session_quote(self) -> None:
        out, prov, _ = self._run({"regularMarketPrice": 84500.0, "regularMarketTime": _stamp("2026-12-15 13:00")})
        self.assertEqual(prov["last_bar_source"], "yahoo")
        self.assertEqual(len(out), 2)

    def test_refuses_quote_for_another_day(self) -> None:
        out, _, _ = self._run({"regularMarketPrice": 84602.55, "regularMarketTime": _stamp("2026-12-14 15:40")})
        self.assertEqual(len(out), 2)


def _weekly(end: date, values: list[float]) -> dict[date, float]:
    """Values for consecutive Fridays ending at `end`, oldest first."""
    return {end - timedelta(weeks=len(values) - 1 - i): v for i, v in enumerate(values)}


class PetroleumHistoryTests(unittest.TestCase):
    def _series(self) -> dict[str, dict[date, float]]:
        week = date(2026, 12, 4)
        series = {sid: _weekly(week, [1000.0] * 60) for _, sid, _ in PETROLEUM_STOCK_ROWS}
        series.update({sid: _weekly(week, [100.0] * 60) for _, sid, _, _ in PETROLEUM_ACTIVITY_ROWS})
        # Commercial crude, thousand barrels: year-ago, then the last four weeks.
        crude = PETROLEUM_STOCK_ROWS[0][1]
        series[crude][week - timedelta(days=364)] = 430000.0
        for back, value in enumerate([424555.0, 422194.0, 418906.0, 420000.0]):
            series[crude][week - timedelta(weeks=back)] = value
        production = PETROLEUM_ACTIVITY_ROWS[0][1]
        for back, value in enumerate([14215.0, 14088.0, 14065.0, 14032.0]):
            series[production][week - timedelta(weeks=back)] = value
        return series

    def test_builds_week_prior_year_ago_and_average(self) -> None:
        payload = P._build_payload(self._series())
        self.assertEqual(payload["week_ending"], "2026-12-04")
        self.assertEqual(payload["prior_week_ending"], "2026-11-27")
        self.assertEqual(payload["year_ago_week_ending"], "2025-12-05")
        crude = payload["by_key"]["crude_commercial"]
        self.assertEqual(crude["stocks"], 424.555)  # thousand -> million barrels
        self.assertEqual(crude["prior"], 422.194)
        self.assertEqual(crude["change"], 2.361)
        self.assertEqual(crude["year_ago"], 430.0)
        production = payload["by_key"]["production"]
        self.assertEqual(production["value"], 14215.0)
        self.assertEqual(production["change"], 127.0)
        self.assertEqual(production["four_week_avg"], 14100.0)

    def test_workbook_parsing_reads_series_by_id(self) -> None:
        sheet = pd.DataFrame([
            ["Back to Contents", "Data 1: Stocks", None],
            ["Sourcekey", "WCESTUS1", "WOTHER"],
            ["Date", "desc", "desc"],
            [pd.Timestamp("2026-11-27"), 422194, 1],
            [pd.Timestamp("2026-12-04"), 424555, None],
        ])
        with mock.patch.object(P.pd, "read_excel", return_value={"Contents": pd.DataFrame(), "Data 1": sheet}):
            found = P._parse_workbook(b"", {"WCESTUS1"})
        self.assertEqual(found, {"WCESTUS1": {date(2026, 11, 27): 422194.0, date(2026, 12, 4): 424555.0}})

    def test_fetch_failure_falls_back_to_cache_and_says_so(self) -> None:
        warnings: list[str] = []
        with mock.patch.object(P, "_download_series", side_effect=RuntimeError("403")), \
                mock.patch.object(P, "_load_cache", return_value={"week_ending": "2026-11-27"}):
            payload = P.fetch_petroleum_status(warnings)
        self.assertTrue(payload["from_cache"])
        self.assertIn("403", warnings[0])


if __name__ == "__main__":
    unittest.main()
