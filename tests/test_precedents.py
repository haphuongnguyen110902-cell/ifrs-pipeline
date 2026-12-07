"""Precedent transactions: a deal's own disclosed figures, and no "control premium" against today's peers.

The dashboard showed an "Implied Control Premium" of -33% for EssilorLuxottica / GrandVision. It was the deal's 2019
EV/Sales over the median EV/Sales of listed peers on the day the script ran, and the only peer in that sector was
EssilorLuxottica itself. A control premium is the offer price over the target's share price before the offer; the
acquirer's announcement of 31 July 2019 states 33.1%."""
import ast
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).parent.parent
GONE = ("implied_control_premium_pct", "current_trading_comps_ev_sales_median")


@pytest.fixture(scope="module")
def prec(load_script):
    return load_script("20_precedents.py")


class FakeEngine:
    """Records what save_to_db executes."""

    def __init__(self):
        self.calls = []

    def begin(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params):
        self.calls.append((str(statement), params))


@pytest.mark.parametrize("path", ["scripts/20_precedents.py", "sql/schema_precedents.sql", "webapp/app.py"])
def test_nothing_computes_stores_or_shows_the_old_premium(path):
    source = (REPO / path).read_text(encoding="utf-8")
    assert not [name for name in GONE if name in source]


def test_the_table_is_the_deals_own_figures(prec):
    table = prec.build_precedents_table().set_index("deal")
    assert table.loc["L'Oreal / Aesop", "ev_sales"] == 4.7                  # disclosed
    grandvision = table.loc["EssilorLuxottica / GrandVision"]
    assert grandvision["ev_sales"] == pytest.approx(grandvision["ev_eur_m"] / grandvision["revenue_eur_m"])  # computed
    assert not [name for name in GONE if name in table.columns]


def test_a_corrected_figure_reaches_a_deal_already_stored(prec):
    """The upsert used to refresh only the two comparison columns, so a corrected EV stayed wrong in the database."""
    engine = FakeEngine()
    prec.save_to_db(engine, prec.build_precedents_table())
    update = engine.calls[0][0].split("DO UPDATE SET")[1]
    for column in ("ev_eur_m", "revenue_eur_m", "ev_sales", "ev_ebitda", "source"):
        assert f"{column} = EXCLUDED.{column}" in update


def test_a_multiple_that_is_not_disclosed_is_stored_as_null(prec):
    engine = FakeEngine()
    prec.save_to_db(engine, prec.build_precedents_table())
    stored = {params["deal"]: params for _, params in engine.calls}
    assert stored["EssilorLuxottica / GrandVision"]["evebitda"] is None
    assert stored["L'Oreal / Aesop"]["evebitda"] == 20.0


def test_the_dashboard_table_renders_without_the_premium(prec):
    tree = ast.parse((REPO / "webapp" / "app.py").read_text(encoding="utf-8"))
    fn = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "render_precedents"]
    shown = []

    class St:
        caption = info = staticmethod(lambda *a, **k: None)
        dataframe = staticmethod(lambda df, **k: shown.append(df))

    ns = {"pd": pd, "st": St}
    exec(compile(ast.Module(body=fn, type_ignores=[]), "app.py", "exec"), ns)
    columns = ["deal", "sector", "acquirer", "target", "announced", "ev_eur_m", "ev_sales", "ev_ebitda",
               "ev_ebitda_is_estimate", "source"]
    ns["render_precedents"](prec.build_precedents_table()[columns])
    assert list(shown[0].columns) == ["Deal", "Sector", "Acquirer", "Target", "Announced", "EV", "EV/Sales",
                                      "EV/EBITDA", "Source"]
