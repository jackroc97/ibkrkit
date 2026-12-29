"""
Tests for the webapp's option greeks and strategy panel, run against a stand-in
for the IB connection (no gateway needed):

    python -m unittest discover tests
"""
import asyncio
import json
import os
import sys
import unittest
import unittest.mock
from types import SimpleNamespace

from ib_async import Future, FuturesOption, OptionComputation, Position, Ticker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from ibkrkit.ibkr_webapp import IbkrWebapp  # noqa: E402

ES = Future(conId=99, symbol="ES", localSymbol="ESH7", lastTradeDateOrContractMonth="20270319")


def option(con_id, strike, right="P"):
    return FuturesOption(conId=con_id, symbol="ES", lastTradeDateOrContractMonth="20261230",
                         strike=strike, right=right, multiplier="50", exchange="CME")


def ticker(delta, theta=-1.5, iv=0.2):
    t = Ticker()
    t.modelGreeks = OptionComputation(0, impliedVol=iv, delta=delta, optPrice=1.0, pvDividend=0,
                                      gamma=0.002, vega=0.5, theta=theta, undPrice=7000.0)
    return t


class FakeIB:
    """The parts of ib_async.IB the greeks and panel code use."""

    def __init__(self, positions):
        self._positions = positions
        self.detail_requests = 0

    def positions(self):
        return list(self._positions)

    def isConnected(self):
        return True

    async def reqContractDetailsAsync(self, contract):
        self.detail_requests += 1
        return [SimpleNamespace(underConId=ES.conId)]

    async def qualifyContractsAsync(self, *contracts):
        known = {ES.conId: ES, **{p.contract.conId: p.contract for p in self._positions}}
        return [known.get(c.conId) for c in contracts]


class WebappPanelTest(unittest.TestCase):
    def setUp(self):
        self.short, self.long = option(1, 6970), option(2, 6920)
        self.app = IbkrWebapp("Test", "0")
        self.app.ib = FakeIB([Position("DU0", self.short, -1, 150.0), Position("DU0", self.long, 1, 50.0)])
        self.app._bid_ask_tickers = {1: ticker(-0.25), 2: ticker(-0.08, theta=-1.0)}

    def test_greeks_are_json_safe(self):
        self.app._bid_ask_tickers[1].modelGreeks = OptionComputation(
            0, impliedVol=float("nan"), delta=-0.25, optPrice=None, pvDividend=0,
            gamma=None, vega=0.5, theta=-1.5, undPrice=7000.0)
        g = self.app._option_greeks(1)
        self.assertIsNone(g["iv"])
        self.assertIsNone(g["gamma"])
        json.dumps(g, allow_nan=False)
        self.assertIsNone(self.app._option_greeks(12345))  # no ticker

    def test_portfolio_greeks_in_dollars(self):
        row, = self.app._collect_portfolio_greeks()
        self.assertEqual(row["symbol"], "ES")
        # (-1 x -0.25 + 1 x -0.08) x 50 = +8.50 per point
        self.assertAlmostEqual(row["delta"], 8.5)
        # (-1 x -1.5 + 1 x -1.0) x 50 = +25 per day
        self.assertAlmostEqual(row["theta"], 25.0)
        self.assertEqual((row["legs"], row["missing"]), (2, 0))

    def test_legs_without_greeks_are_counted(self):
        del self.app._bid_ask_tickers[2]
        row, = self.app._collect_portfolio_greeks()
        self.assertEqual(row["missing"], 1)
        self.assertAlmostEqual(row["delta"], 12.5)

    def test_strategy_lines_drawn_on_the_underlying(self):
        async def provider():
            return {
                "header": [{"label": "VIX", "value": "16.0"}],
                "price_lines": [
                    {"con_id": 1, "price": 6970.0, "label": "short", "color": "#ef5350"},
                    {"con_id": 99, "price": 7050.0, "label": "level", "style": "dashed"},
                    {"con_id": 1, "price": float("nan"), "label": "unknown yet"},
                ],
            }
        self.app.set_strategy_panel(provider)
        self.app._breakevens = {99: [{"price": 6967.4, "label": "BE"}]}
        panel = asyncio.run(self.app._collect_strategy_panel())
        self.assertEqual(panel["header"][0]["value"], "16.0")

        lines = self.app._app.test_client().get("/price_lines/99").get_json()
        self.assertEqual([(l["label"], l["price"], l["style"]) for l in lines], [
            ("BE", 6967.4, "solid"), ("short", 6970.0, "solid"), ("level", 7050.0, "dashed"),
        ])
        # The option's underlying is looked up once, then cached.
        asyncio.run(self.app._collect_strategy_panel())
        self.assertEqual(self.app.ib.detail_requests, 1)

    def test_failing_provider_is_shown_not_raised(self):
        def provider():
            raise RuntimeError("boom")
        self.app.set_strategy_panel(provider)
        with unittest.mock.patch("ibkrkit.ibkr_webapp.log"):
            panel = asyncio.run(self.app._collect_strategy_panel())
        self.assertIn("boom", panel["error"])

    def test_page_renders_with_panel_and_greeks(self):
        self.app.set_strategy_panel(lambda: {
            "header": [{"label": "VIX", "value": "16.0"}],
            "cards": [{"id": "s1", "title": "PUT 6970/6920", "tone": "warn",
                       "rows": [["To short", "+30 pts", "bad"]],
                       "detail": {"columns": ["Leg", "Δ"], "rows": [["SHO 6970P", "-0.25"]]}}],
        })
        panel = asyncio.run(self.app._collect_strategy_panel())
        self.app._data_store.update("Connected", [], [], [], [], {},
                                    self.app._collect_portfolio_greeks(), panel)
        snapshot = self.app._data_store.get_snapshot()
        json.dumps(snapshot, allow_nan=False)  # what /events sends
        page = self.app._app.test_client().get("/")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('id="strategy-strip"', html)
        self.assertIn('id="portfolio-greeks-body"', html)


if __name__ == "__main__":
    unittest.main()
