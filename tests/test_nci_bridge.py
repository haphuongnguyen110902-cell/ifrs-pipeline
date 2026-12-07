"""
tests/test_nci_bridge.py

Enterprise value used to be market cap + net debt, and the DCF's equity value EV - net debt: both left out
non-controlling interests. EBITDA, EBIT and the free cash flow count 100% of every subsidiary (IFRS 10), the market cap
prices only the parent owners' share, so the two sides of every multiple covered different things. Found 2026-12-07 on
the live data: EV understated by 4.8% for AB InBev (Ambev's other shareholders, EV/EBITDA 9.9x instead of 10.4x), 5.0%
for Eni, 4.9% for Heineken; Kering's DCF equity overstated by 3.0%. No database, no network.
"""
import ast
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

REPO = Path(__file__).parent.parent


@pytest.fixture(scope="module")
def r11(load_script):
    return load_script("11_ratio_engine.py")


@pytest.fixture(scope="module")
def v19(load_script):
    return load_script("19_valuation.py")


@pytest.fixture(scope="module")
def dcf(load_script):
    return load_script("22_dcf.py")


def nci_of(r11, **lines):
    return r11.non_controlling_interests(pd.DataFrame([{"company": "X", "company_id": 1, "year": 2025, **lines}])).iloc[0]


class TestWhereTheFigureComesFrom:
    def test_the_printed_line_comes_first(self, r11):
        """Danone 2025 prints 52; its two rounded equity totals differ by 53."""
        assert nci_of(r11, noncontrolling_interests=52.0, equity=16970.0,
                      equity_attributable_to_owners_of_parent=16917.0) == 52.0

    def test_total_equity_less_the_owners_equity(self, r11):
        assert nci_of(r11, equity=20614.0, equity_attributable_to_owners_of_parent=17978.0) == 2636.0

    def test_a_deficit_keeps_its_sign(self, r11):
        """DiaSorin 2025: the other owners' share of the subsidiaries' equity is negative (-7.7M)."""
        assert nci_of(r11, noncontrolling_interests=-7.7) == -7.7

    def test_zero_when_the_balance_sheet_leaves_no_room(self, r11):
        """JM 2024 (SEK M): 25,163 = 16,993 of liabilities + 8,170 of owners' equity."""
        assert nci_of(r11, equity_and_liabilities=25163.0, liabilities=16993.0,
                      equity_attributable_to_owners_of_parent=8170.0) == 0.0

    def test_rounding_is_not_a_minority_interest(self, r11):
        """Arjo 2025 (SEK M): 14,977 - 3,757 - 3,762 - 7,457 = 1, the rounding of four printed lines."""
        assert nci_of(r11, equity_and_liabilities=14977.0, noncurrent_liabilities=3757.0, current_liabilities=3762.0,
                      equity_attributable_to_owners_of_parent=7457.0) == 0.0

    def test_a_gap_that_is_not_rounding_is_not_guessed(self, r11):
        """The gap could be minorities or liabilities held for sale printed apart: blank, not a number."""
        assert np.isnan(nci_of(r11, equity_and_liabilities=1000.0, liabilities=600.0,
                               equity_attributable_to_owners_of_parent=370.0))

    def test_nothing_printed_is_blank_never_zero(self, r11):
        assert np.isnan(nci_of(r11, equity=500.0))

    def test_the_engine_hands_it_on_from_the_year_s_own_report(self, r11):
        assert "_nci" in r11.AS_REPORTED_COLUMNS
        wide = pd.DataFrame([{"company": "X", "company_id": 1, "year": 2025, "noncontrolling_interests": 10.0}])
        assert r11.compute_ratios(wide)["_nci"].iloc[0] == 10.0


class TestTheBridge:
    def test_ev_adds_net_debt_and_the_other_owners_share(self, v19):
        assert v19.enterprise_value(100.0, 50.0, 8.0) == 158.0

    def test_equity_is_the_same_bridge_backwards(self, v19):
        assert v19.equity_value(158.0, 50.0, 8.0) == 100.0

    @pytest.mark.parametrize("missing", [None, float("nan"), np.float64("nan")])
    def test_a_company_whose_statements_show_none(self, v19, missing):
        assert v19.enterprise_value(100.0, 50.0, missing) == 150.0
        assert v19.equity_value(150.0, 50.0, missing) == 100.0

    def test_unknown_net_debt_still_means_unknown_ev(self, v19):
        assert np.isnan(v19.enterprise_value(100.0, float("nan"), 8.0))

    def test_comps_rows_carry_it(self, v19, monkeypatch):
        """AB InBev's shape: reports in USD, quoted in EUR - the balance is converted at the closing rate."""
        monkeypatch.setattr(v19, "fetch_market_data", lambda ticker: {"market_cap": 1000.0})
        monkeypatch.setattr(v19, "fetch_live_fx_rate", lambda ccy: 1.0)
        f = pd.DataFrame([{"company": "ABI", "year": 2025, "db_ticker": "ABI.BR", "db_ticker_currency": "EUR",
                           "report_ccy": "USD", "_revenue": 600.0, "_ebitda": 220.0, "_ebit": 165.0, "_net_debt": 587.5,
                           "_nci": 117.5, "_net_income": 60.0}])
        fx = {("USD", 2025): {"avg_rate": 1.10, "closing_rate": 1.175}}
        row = v19.build_comps(f, fx).iloc[0]
        assert row["nci_eur"] == pytest.approx(100.0)
        assert row["ev_eur"] == pytest.approx(1000.0 + 500.0 + 100.0)
        assert row["ev_ebitda"] == pytest.approx(1600.0 / 200.0)

    def test_the_peer_implied_premium_takes_it_out_again(self, v19):
        """Peers at 10x, own EBITDA 100 -> implied EV 1,000, less 200 net debt and 100 minorities -> equity 700."""
        row = {"sector": "S", "ebitda_eur": 100.0, "ebit_eur": None, "net_debt_eur": 200.0}
        comps = pd.DataFrame([
            {**row, "company": "X", "ev_ebitda": 10.0, "market_cap_eur": 700.0, "nci_eur": 100.0},
            {**row, "company": "A", "ev_ebitda": 10.0, "market_cap_eur": 800.0, "nci_eur": 0.0},
            {**row, "company": "B", "ev_ebitda": 10.0, "market_cap_eur": 800.0, "nci_eur": None}])
        out = v19.add_implied_valuation(comps)
        assert out["premium_vs_peers_pct"].tolist() == pytest.approx([0.0, 0.0, 0.0])


class TestTheDcf:
    BASE = {"base_year": 2025, "revenue": 1.0, "ebit": 1.0, "capex": 1.0, "da_total": 1.0, "net_debt": 1.0,
            "receivables": 1.0, "inventory": 1.0, "payables": 1.0, "history_years": [], "history_revenue": []}
    FX = {("SEK", 2025): {"avg_rate": 11.0, "closing_rate": 10.0}}

    def test_converted_at_the_closing_rate_like_net_debt(self, dcf):
        assert dcf.convert_base_to_eur({**self.BASE, "nci": 2110.0}, "SEK", self.FX)["nci"] == pytest.approx(211.0)

    def test_unknown_stays_unknown(self, dcf):
        assert np.isnan(dcf.convert_base_to_eur({**self.BASE, "nci": float("nan")}, "SEK", self.FX)["nci"])
        assert "nci" not in dcf.convert_base_to_eur(self.BASE, "SEK", self.FX)

    def test_equity_value_is_computed_by_the_shared_bridge(self):
        """The script's main block is not importable: lock the call in by its source."""
        source = (REPO / "scripts" / "22_dcf.py").read_text(encoding="utf-8")
        assert 'val19.equity_value(dcf_result["enterprise_value"], base["net_debt"], base.get("nci"))' in source
        assert '"nci": latest["_nci"]' in (REPO / "scripts" / "21_three_statement_model.py").read_text(encoding="utf-8")


class TestStoredAndShown:
    def test_the_columns_are_added_additively(self):
        assert "ADD COLUMN IF NOT EXISTS nci_eur" in (REPO / "sql" / "schema_valuation.sql").read_text(encoding="utf-8")
        assert "ADD COLUMN IF NOT EXISTS nci " in (REPO / "sql" / "schema_dcf.sql").read_text(encoding="utf-8")

    @pytest.fixture
    def caption(self):
        tree = ast.parse((REPO / "webapp" / "app.py").read_text(encoding="utf-8"))
        fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("nci_caption", "format_eur")]
        ns = {"pd": pd}
        exec(compile(ast.Module(body=fns, type_ignores=[]), "app.py", "exec"), ns)
        return ns["nci_caption"]

    def test_the_tab_shows_the_bridge_it_used(self, caption):
        text = caption(pd.Series({"nci_eur": 2.636e9}), "nci_eur", "ev")
        assert text.startswith("Enterprise value = market cap + net debt + non-controlling interests (€2.6bn, book value)")
        text = caption(pd.Series({"nci": 8.09e8}), "nci", "equity")
        assert text.startswith("Equity value = enterprise value - net debt - non-controlling interests (€809m, book value)")

    def test_none_shown_is_said(self, caption):
        assert "show no such interests" in caption(pd.Series({"nci_eur": None}), "nci_eur", "ev")

    def test_a_database_without_the_column_makes_no_claim(self, caption):
        """Rows written before the change were built without non-controlling interests."""
        assert caption(pd.Series({"ev_eur": 1.0}), "nci_eur", "ev") is None
