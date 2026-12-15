"""F&O positioning parsing and classification (derivatives.py). Offline."""

from __future__ import annotations

import unittest

import pandas as pd

from market_brief import derivatives as D


def _fut(symbol, expiry, close, prev, oi, d_oi, kind="STF", trade="2026-12-15"):
    return {
        "TradDt": trade, "FinInstrmTp": kind, "TckrSymb": symbol, "XpryDt": expiry,
        "ClsPric": close, "PrvsClsgPric": prev, "UndrlygPric": close, "OpnIntrst": oi,
        "ChngInOpnIntrst": d_oi, "NewBrdLotQty": 100, "TtlTrfVal": 1e8,
    }


class Classify(unittest.TestCase):
    def test_quadrants(self):
        self.assertEqual(D.classify(1.0, 10), D.LONG_BUILDUP)
        self.assertEqual(D.classify(-1.0, 10), D.SHORT_BUILDUP)
        self.assertEqual(D.classify(1.0, -10), D.SHORT_COVERING)
        self.assertEqual(D.classify(-1.0, -10), D.LONG_UNWINDING)
        self.assertEqual(D.classify(0.0, 10), D.NEUTRAL)
        self.assertEqual(D.classify(None, 10), D.NEUTRAL)


class BuildBuildup(unittest.TestCase):
    def test_oi_summed_across_expiries_price_from_near_month(self):
        bhav = pd.DataFrame([
            # Rollover: near month loses 300, next month gains 400 -> net +100.
            _fut("ABC", "2026-12-29", 105.0, 100.0, 1000, -300),
            _fut("ABC", "2027-01-25", 106.0, 102.0, 900, 400),
            # Option rows must be ignored.
            {**_fut("ABC", "2026-12-29", 5.0, 9.0, 99999, 99999), "FinInstrmTp": "STO"},
        ])
        rows, expiry_day = D.build_buildup(bhav)
        self.assertFalse(expiry_day)
        (row,) = rows
        self.assertEqual(row["oi"], 1900)
        self.assertEqual(row["oi_change"], 100)
        self.assertAlmostEqual(row["oi_pct"], 100 / 1800 * 100, places=2)
        self.assertEqual(row["price_pct"], 5.0)  # near month, not next month
        self.assertEqual(row["category"], D.LONG_BUILDUP)

    def test_expiring_contract_not_used_for_price_and_flags_expiry_day(self):
        bhav = pd.DataFrame([
            _fut("XYZ", "2026-12-15", 50.0, 100.0, 0, -500),  # expires today
            _fut("XYZ", "2026-12-29", 98.0, 100.0, 800, 300),
        ])
        rows, expiry_day = D.build_buildup(bhav)
        self.assertTrue(expiry_day)
        self.assertEqual(rows[0]["price_pct"], -2.0)
        self.assertEqual(rows[0]["category"], D.LONG_UNWINDING)  # net OI -200

    def test_index_futures_kind(self):
        rows, _ = D.build_buildup(pd.DataFrame([_fut("NIFTY", "2026-12-29", 101.0, 100.0, 10, 1, kind="IDF")]))
        self.assertEqual(rows[0]["kind"], "index")


class Parsers(unittest.TestCase):
    def test_ban_list(self):
        text = "Securities in Ban For Trade Date 16-DEC-2026: \n1,AMBUJACEM\n2,KAYNES\n"
        self.assertEqual(D.parse_ban_list(text), {"trade_date": "2026-12-16", "symbols": ["AMBUJACEM", "KAYNES"]})

    def test_empty_ban_list(self):
        self.assertEqual(D.parse_ban_list("Securities in Ban For Trade Date 16-DEC-2026: NIL\n")["symbols"], [])

    def test_mwpl(self):
        frame = pd.DataFrame([{"NSE Symbol": " ABC", "MWPL": 1000, "Future Equivalent Open Interest": 870, "Limit for Next Day": "130"}])
        self.assertEqual(D.parse_mwpl(frame), {"ABC": {"mwpl_pct": 87.0, "limit_next_day": "130"}})


class Ideas(unittest.TestCase):
    def test_excludes_banned_and_weak_moves(self):
        base = {"kind": "stock", "category": D.LONG_BUILDUP}
        rows = [
            {**base, "symbol": "BANNED", "price_pct": 3.0, "oi_pct": 20.0},
            {**base, "symbol": "TINYMOVE", "price_pct": 0.1, "oi_pct": 20.0},
            {**base, "symbol": "TINYOI", "price_pct": 3.0, "oi_pct": 0.5},
            {**base, "symbol": "GOOD", "price_pct": 2.0, "oi_pct": 9.0},
        ]
        ideas = D.trade_ideas(rows, {"BANNED"})
        self.assertEqual([r["symbol"] for r in ideas["bullish"]], ["GOOD"])
        self.assertEqual(ideas["bearish"], [])


if __name__ == "__main__":
    unittest.main()
