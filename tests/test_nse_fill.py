"""Completing Yahoo's daily index history from NSE (technicals.py).

Offline, synthetic data. Run: python -m unittest discover tests
"""

from __future__ import annotations

import unittest

import pandas as pd

from market_brief import technicals as T


def _yahoo(dates: list[str], closes: list[float]) -> pd.DataFrame:
    index = pd.DatetimeIndex(pd.to_datetime(dates), name="Date")
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 10 for c in closes],
            "Low": [c - 10 for c in closes],
            "Close": closes,
            "Adj Close": closes,
            "Volume": [0.0] * len(closes),
        },
        index=index,
    )


def _history(dates: list[str], closes: list[float]) -> list[dict]:
    return [
        {"date": d, "open": c, "high": c + 10, "low": c - 10, "close": c}
        for d, c in zip(dates, closes)
    ]


def _nse_indices(session: str, last: float, prev_close: float, name: str = "NIFTY 50") -> dict:
    row = {
        "name": name,
        "last": last,
        "open": last * 0.999,
        "high": last * 1.01,
        "low": last * 0.99,
        "prev_close": prev_close,
    }
    return {"session_date": session, "indices": [row]}


# 25 weekday sessions from 2026-11-02, skipping weekends.
DATES = [d.date().isoformat() for d in pd.bdate_range("2026-11-02", periods=25)]
CLOSES = [25000.0 + 10 * i for i in range(25)]


class FillFromNse(unittest.TestCase):
    def test_late_last_bar_from_all_indices(self):
        frame = _yahoo(DATES[:-1], CLOSES[:-1])
        warnings: list[str] = []
        out, info = T._fill_from_nse(
            frame, "NIFTY 50", _nse_indices(DATES[-1], CLOSES[-1], CLOSES[-2]), None, warnings, "t"
        )
        self.assertEqual(out.index[-1].date().isoformat(), DATES[-1])
        self.assertEqual(out["Close"].iloc[-1], CLOSES[-1])
        self.assertEqual(info, {"last_bar_source": "nse", "nse_filled_dates": [DATES[-1]]})
        self.assertTrue(any("taken from NSE" in w for w in warnings))

    def test_refuses_when_two_sessions_missing_even_on_a_flat_day(self):
        # The skipped session moved only 0.01%: a percentage tolerance passed this.
        closes = CLOSES[:-2] + [CLOSES[-3] * 1.0001, CLOSES[-1]]
        frame = _yahoo(DATES[:-2], closes[:-2])
        warnings: list[str] = []
        out, info = T._fill_from_nse(
            frame, "NIFTY 50", _nse_indices(DATES[-1], closes[-1], closes[-2]), None, warnings, "t"
        )
        self.assertEqual(len(out), len(frame))
        self.assertEqual(info["last_bar_source"], "yahoo")
        self.assertTrue(any("more than one session missing" in w for w in warnings))

    def test_history_inserts_special_and_late_sessions(self):
        muhurat = "2026-11-08"  # a Sunday, as NSE's Muhurat session is
        hist_dates = sorted(DATES + [muhurat])
        hist_closes = {d: c for d, c in zip(DATES, CLOSES)}
        hist_closes[muhurat] = 25055.5
        frame = _yahoo(DATES[:-1], CLOSES[:-1])  # Yahoo lacks Muhurat and the last session
        out, info = T._fill_from_nse(
            frame, "NIFTY 50", None, _history(hist_dates, [hist_closes[d] for d in hist_dates]), [], "t"
        )
        self.assertEqual([d.date().isoformat() for d in out.index], hist_dates)
        self.assertEqual(out.loc[muhurat, "Close"], 25055.5)
        self.assertEqual(info["nse_filled_dates"], [muhurat, DATES[-1]])
        self.assertEqual(info["last_bar_source"], "nse")
        self.assertTrue(out.index.is_monotonic_increasing)

    def test_history_not_merged_when_feeds_disagree(self):
        frame = _yahoo(DATES[:-1], CLOSES[:-1])
        bad = list(CLOSES)
        bad[5] += 3.0
        warnings: list[str] = []
        out, info = T._fill_from_nse(frame, "NIFTY 50", None, _history(DATES, bad), warnings, "t")
        self.assertEqual(len(out), len(frame))
        self.assertEqual(info["nse_filled_dates"], [])
        self.assertTrue(any("disagree" in w for w in warnings))

    def test_nothing_to_do_when_yahoo_is_current(self):
        frame = _yahoo(DATES, CLOSES)
        warnings: list[str] = []
        out, info = T._fill_from_nse(
            frame, "NIFTY 50", _nse_indices(DATES[-1], CLOSES[-1], CLOSES[-2]), _history(DATES, CLOSES), warnings, "t"
        )
        self.assertTrue(out.equals(frame))
        self.assertEqual(info, {"last_bar_source": "yahoo", "nse_filled_dates": []})
        self.assertEqual(warnings, [])

    def test_timezone_aware_index_keeps_its_timezone(self):
        frame = _yahoo(DATES[:-1], CLOSES[:-1])
        frame.index = frame.index.tz_localize("Asia/Kolkata")
        out, _ = T._fill_from_nse(
            frame, "NIFTY 50", _nse_indices(DATES[-1], CLOSES[-1], CLOSES[-2]), None, [], "t"
        )
        self.assertEqual(str(out.index.tz), "Asia/Kolkata")
        self.assertEqual(out.index[-1].date().isoformat(), DATES[-1])

    def test_close_only_series_for_vix(self):
        closes = pd.Series([14.0 + i / 100 for i in range(24)], index=pd.to_datetime(DATES[:-1])).to_frame("Close")
        out, info = T._fill_from_nse(
            closes, "INDIA VIX", _nse_indices(DATES[-1], 15.5, 14.23, name="INDIA VIX"), None, [], "vix"
        )
        self.assertEqual(list(out.columns), ["Close"])
        self.assertEqual(out["Close"].iloc[-1], 15.5)
        self.assertEqual(info["last_bar_source"], "nse")


if __name__ == "__main__":
    unittest.main()
