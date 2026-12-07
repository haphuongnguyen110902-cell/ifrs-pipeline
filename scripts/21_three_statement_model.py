"""
scripts/21_three_statement_model.py

WHAT
----
A linked 3-statement projection (Income Statement, Working Capital, Cash
Flow, Debt Schedule) for one company, N years forward from its latest
actual year. This is the single most commonly-tested IB technical skill
("build me a 3-statement model") and the prerequisite for a real DCF
(Phase 6) - a DCF needs projected Free Cash Flow, and "project FCF"
properly means every line is LINKED, not independently guessed:

    Revenue growth -> EBIT (margin-driven) -> Interest Expense -> EBT
    -> Tax -> Net Income -> CFO (+D&A, -deltaWorkingCapital) -> FCF (-Capex)
    -> Debt paydown/draw -> new Debt balance -> Interest Expense (loop)

That last loop is CIRCULARITY: interest expense depends on the debt
balance, which depends on FCF, which depends on net income, which
depends on interest expense. Solved here the same way Excel's iterative
calculation does it - guess an interest expense, compute everything
downstream, get a new debt balance, recompute interest expense, repeat
until it stops changing. solve_circularity() does this with a plain
fixed-point loop (typically converges in under 10 iterations for any
reasonable interest rate).

WHY the simplifications below are stated, not hidden
------------------------------------------------------
- EBIT is driven directly from Revenue x operating_margin, not from a
  separately-modeled COGS/SG&A/D&A split - matches the granularity
  11_ratio_engine.py already computes across all 11 companies.
- One growth/margin/DSO/DIO/DPO assumption for the WHOLE projection
  horizon (not year-by-year fade curves toward some terminal state).
- A single blended net debt balance (not separate revolver/term loan/
  bond tranches) - the circularity mechanic is identical regardless of
  how many tranches a real company's capital structure actually has.
- Debt is allowed to go negative (net cash) with no revolver floor -
  keeps the debt/interest relationship a clean closed-form-solvable
  linear relationship, which is exactly what makes it possible to
  VERIFY the iterative solver against an algebraic solution (see the
  test file) rather than just trusting that it converged to something.

DEFAULTS (all overridable via CLI)
------------------------------------
- Revenue growth: CAGR from historical revenue (reuses
  16_forecasting.py's cagr_forecast)
- Operating margin, gross margin, tax rate, DSO/DIO/DPO: held flat at
  the latest actual year
- Capex: latest actual year's disclosed capex as a % of revenue
- D&A: latest actual year's _da_total as a % of revenue, held flat
- Interest rate on the net debt balance: 4% (generic investment-grade-
  ish assumption - override with --interest-rate)

EXAMPLE
-------
    python scripts/21_three_statement_model.py --company "L'Oreal"
    python scripts/21_three_statement_model.py --company "L'Oreal" --years 5 --growth 0.05 --interest-rate 0.03

Usage:
    python scripts/21_three_statement_model.py --company "COMPANY NAME"
    python scripts/21_three_statement_model.py --company "COMPANY NAME" --years 5
    python scripts/21_three_statement_model.py --company "COMPANY NAME" --growth 0.03 --interest-rate 0.045
    python scripts/21_three_statement_model.py --company "COMPANY NAME" --no-db
"""
import argparse
import importlib.util
import os
import sys
from pathlib import Path

import pandas as pd
import yaml
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

_THIS_DIR = Path(__file__).parent
_r11_spec = importlib.util.spec_from_file_location("ratio_engine_11", _THIS_DIR / "11_ratio_engine.py")
r11 = importlib.util.module_from_spec(_r11_spec)
_r11_spec.loader.exec_module(r11)

_f16_spec = importlib.util.spec_from_file_location("forecasting_16", _THIS_DIR / "16_forecasting.py")
f16 = importlib.util.module_from_spec(_f16_spec)
_f16_spec.loader.exec_module(f16)

MODEL_SCHEMA = Path(__file__).parent.parent / "sql" / "schema_three_statement.sql"

# Capex is what the cash-flow statement prints for buying long-lived assets, and filers print it two ways.
# ONE line that already covers PP&E and intangibles (or the company's own total): read that.
CAPEX_COMBINED = (
    "cash_outflow_for_total_cash_capital_expenditure",
    "purchase_of_property_plant_and_equipment_and_intangible_asse_etc",
    "purchase_of_property_plant_equipment_and_intangible_assets_o_etc",
    "purchase_of_property_plant_and_equipment_intangible_asset_etc",
)
# ... or SEPARATE lines - add up every one that is printed. Reading only the PP&E line (as this used to)
# left out the intangibles/capitalised development: -31% Schneider, -52% Amplifon, -53% ASM, -54% Recordati,
# -11% Heineken against the printed statements (2025).
CAPEX_COMPONENTS = (
    "purchase_of_property_plant_and_equipment_classified_as_inves_etc",
    "purchase_of_intangible_assets_classified_as_investing_activi_etc",
    "payments_for_development_project_expenditure",
)
CAPEX_CONCEPTS = CAPEX_COMBINED + CAPEX_COMPONENTS[:1]     # kept for callers that import the old name

DIVIDEND_CONCEPTS = (
    "dividends_paid_classified_as_financing_activities",
    "dividends_paid",
)

OVERRIDES_PATH = Path(__file__).parent.parent / "data" / "mappings" / "company_tag_overrides.yaml"


def capex_override(company: str, basis: str):
    """The reviewed company_tag_overrides.yaml entry behind `basis` - the concept(s) resolve_capex() read capex from -
    when it came from a per-company override rather than a standard tag (a company-defined figure, e.g. LVMH's
    "Investissements d'exploitation"), else None. Its printed_label names the line; its optional dashboard_note is the
    company-specific evidence sentence, kept in the data so the dashboard's own wording stays true for any company."""
    if not basis or not OVERRIDES_PATH.exists():
        return None
    data = yaml.safe_load(OVERRIDES_PATH.read_text(encoding="utf-8")) or {}
    basis_concepts = set(basis.split("+"))
    for e in data.get("overrides", []):
        if e.get("company") == company and e.get("statement") == "cash_flow" and e.get("concept") in basis_concepts:
            return e
    return None


def financial_company_names(engine) -> dict:
    """{name: reason} of companies treated as financial - the classification 11_ratio_engine.py, 19_valuation.py and
    24_credit.py already share. A projection of borrowings, working-capital days and net debt describes client money
    for a lender, insurer or payment processor, not the company's own financing (Adyen's first projection, built
    2026-09-23 when this model was run for every company, showed net debt of -16.8bn: merchants' funds)."""
    profiles = r11.fetch_company_profiles(engine)
    reasons = r11.financial_company_reasons(profiles, r11.load_reporting_model_overrides())
    return {row["name"]: reasons[int(row["company_id"])] for _, row in profiles.iterrows()
            if int(row["company_id"]) in reasons}


def select_base_year_row(ratios: pd.DataFrame):
    """Pick the latest year that actually HAS data, not just the
    numerically latest year - found via a real case: Pernod Ricard's
    "latest" year (2025) was completely empty (every ratio NaN - likely
    an incomplete/early-stage filing given its June 30 fiscal year end,
    see PERNOD_FYE_WARNING in 15_forensics.py), while 2024 had a full,
    real set of ratios. Blindly taking idxmax() on `year` silently picked
    the empty year and reported EVERYTHING as "missing", masking that a
    perfectly good prior year was sitting right there. Falls back to the
    old idxmax() behavior (and an honest "missing required inputs" error
    from the caller) only if NO year has both _revenue and _ebit - a
    company missing those in EVERY year has a real data gap, not a stale-
    year problem, and should still surface that error rather than being
    silently rescued by picking some other empty year."""
    candidates = ratios.sort_values("year", ascending=False)
    has_data = candidates[candidates["_revenue"].notna() & candidates["_ebit"].notna()]
    latest_idx = has_data.index[0] if not has_data.empty else ratios["year"].idxmax()
    return ratios.loc[latest_idx]


def resolve_capex(wide: pd.DataFrame) -> pd.DataFrame:
    """Per company-year row: capex (positive) and the basis it was read from, or NaN / "" when no capex line is
    stored. A combined line wins; otherwise the printed component lines are summed (a component that is not
    printed adds nothing - it is not a zero the company reported, and `basis` names exactly what was added)."""
    n = len(wide)
    capex = pd.Series([float("nan")] * n, index=wide.index)
    basis = pd.Series([""] * n, index=wide.index, dtype=object)
    for i in wide.index:
        row = wide.loc[i]
        combined = next((c for c in CAPEX_COMBINED if c in wide.columns and pd.notna(row[c])), None)
        if combined is not None:
            capex[i], basis[i] = abs(row[combined]), combined
            continue
        parts = [c for c in CAPEX_COMPONENTS if c in wide.columns and pd.notna(row[c])]
        if parts:
            capex[i] = sum(abs(row[c]) for c in parts)
            basis[i] = "+".join(parts)
    return pd.DataFrame({"capex": capex, "basis": basis})


def fetch_base_year(engine, company: str) -> dict:
    """Everything needed to project forward, from the company's latest
    actual fiscal year: growth rate (from history), margins, working
    capital days, capex, and starting balances (net debt, receivables/
    inventory/payables) to compute year-1's delta-Working-Capital against."""
    facts = r11.fetch_facts(engine, company)
    wide = r11.pivot_to_wide(facts)
    ratios = r11.compute_ratios(wide)
    if ratios.empty:
        return {}

    latest = select_base_year_row(ratios)
    latest_year = int(latest["year"])
    # the currency the base year's figures are in (IAS 21 presentation currency) - 22_dcf.py converts from it
    base_currency = r11.reporting_currencies(facts).get((int(latest["company_id"]), latest_year))

    capex_rows = resolve_capex(wide).loc[wide["year"] == latest_year]
    capex_value = capex_rows["capex"].iloc[0] if not capex_rows.empty and pd.notna(capex_rows["capex"].iloc[0]) else None
    capex_basis = capex_rows["basis"].iloc[0] if capex_value is not None else ""
    capex_entry = capex_override(company, capex_basis) or {}
    # a company-defined line only stands in for IFRS capex in the years it was checked (LVMH 2021: its net line was
    # 13.3% below the gross IAS 7.16(a) purchases) - None when capex comes from a standard tag
    capex_basis_checked = latest_year in (capex_entry.get("checked_years") or []) if capex_entry else None

    dividends = r11.get_best(wide, *DIVIDEND_CONCEPTS)
    dividends_latest = dividends.loc[wide["year"] == latest_year]
    dividends_value = abs(dividends_latest.iloc[0]) if not dividends_latest.empty and pd.notna(dividends_latest.iloc[0]) else None

    history = ratios[["year", "_revenue"]].dropna().sort_values("year")

    # Working capital is carried forward from the PRINTED balances as a share of revenue - no cost of sales needed,
    # so a company that classifies expenses by nature (IAS 1.99: Heineken, Amplifon, Shell) is modelled too. For a
    # function-method company this is the same projection as before: inventory = revenue x (1 - gross margin) x
    # DIO / 365 IS revenue x inventory / revenue when margin and days are held flat.
    required = ["_revenue", "_ebit", "_net_debt", "_da_total", "operating_margin",
                "_receivables", "_inventories", "_payables"]
    missing = [c for c in required if c not in latest.index or pd.isna(latest[c])]
    tax_rate, tax_years = normalised_tax_rate(ratios, latest_year)
    if tax_rate is None:
        missing.append("tax_rate")
    if missing:
        return {"error": f"missing required inputs for base year: {missing}"}

    # payout ratio: what fraction of net income actually leaves the
    # company as dividends, rather than being available for debt paydown/
    # cash buildup. Without this, EVERY dollar of FCF silently piles up
    # as debt paydown or cash forever - unrealistic for any dividend-
    # paying company (found via a real run: L'Oreal's projected net debt
    # went to -29bn EUR net cash after 5 years with payout_ratio=0,
    # which no real dividend-paying company would actually do).
    payout_ratio = None
    if dividends_value is not None and latest["_net_income"] and latest["_net_income"] > 0:
        payout_ratio = min(dividends_value / latest["_net_income"], 1.0)  # cap at 100%, never extrapolate beyond
    payout_ratio_is_fallback = payout_ratio is None
    if payout_ratio is None:
        payout_ratio = 0.0

    capex_final = capex_value if capex_value is not None else latest["_revenue"] * 0.03

    # _da_total is EXACTLY 0.0 (not NaN, so the `missing` check above
    # doesn't catch it) when none of 11_ratio_engine.py's D&A tag
    # candidates matched for this company (see that file's comment on
    # the D&A fix found via a real 22_dcf.py run) - no real company's
    # total depreciation & amortisation is actually zero, so silently
    # projecting da=0 forward would understate every year's FCF/FCFF.
    # Fallback: D&A ~= Capex, the standard "steady-state" assumption
    # (a mature company's reinvestment roughly offsets what it
    # depreciates) - more defensible than an arbitrary %-of-revenue
    # guess, and it's exactly the capex figure already computed above
    # (itself flagged if IT is a fallback too).
    da_is_fallback = not latest["_da_total"]
    da_final = latest["_da_total"] if not da_is_fallback else capex_final

    return {
        "company": company, "base_year": latest_year,
        "revenue": latest["_revenue"], "ebit": latest["_ebit"],
        "net_debt": latest["_net_debt"], "nci": latest["_nci"], "da_total": da_final,
        "da_total_is_fallback": da_is_fallback,
        "gross_margin": latest["gross_margin"], "operating_margin": latest["operating_margin"],
        "currency": base_currency,
        "tax_rate": tax_rate, "tax_rate_base_year": latest["tax_rate"], "tax_rate_years": tax_years,
        "dso": latest["dso"], "dio": latest["dio"],
        "dpo": latest["dpo"],
        "capex": capex_final,
        "capex_is_fallback": capex_value is None,
        "capex_basis": capex_basis,
        "capex_basis_label": capex_entry.get("printed_label"),
        "capex_basis_note": capex_entry.get("dashboard_note"),
        "capex_basis_checked": capex_basis_checked,
        "payout_ratio": payout_ratio, "payout_ratio_is_fallback": payout_ratio_is_fallback,
        "receivables": latest["_receivables"], "inventory": latest["_inventories"], "payables": latest["_payables"],
        # currency-neutral shares of revenue (22_dcf.py converts the balances, never these)
        "receivables_share": latest["_receivables"] / latest["_revenue"],
        "inventory_share": latest["_inventories"] / latest["_revenue"],
        "payables_share": latest["_payables"] / latest["_revenue"],
        "history_years": history["year"].tolist(),
        "history_revenue": history["_revenue"].tolist(),
    }


def default_growth_rate(base: dict) -> float:
    """CAGR from historical revenue, reusing 16_forecasting.py's
    cagr_forecast. Falls back to 3% if fewer than 2 years of history or
    CAGR is undefined (non-positive endpoint)."""
    years, values = base["history_years"], base["history_revenue"]
    if len(years) < 2:
        return 0.03
    cagr, _ = f16.cagr_forecast(years, values, horizon=1)
    return cagr if cagr is not None else 0.03


def solve_circularity(prev_debt, ebit, da, delta_wc, capex, tax_rate_pct,
                       interest_rate, payout_ratio=0.0, max_iterations=50, tolerance=1e-6):
    """Fixed-point solve for interest expense <-> debt balance, the same
    way Excel's iterative calculation resolves a circular reference.
    Debt is allowed to go negative (net cash), no revolver floor.

    payout_ratio: fraction of net income paid out as dividends BEFORE
    the remainder goes to debt paydown/cash buildup - without this,
    100% of FCF silently piles up as debt paydown forever, which is
    unrealistic for any dividend-paying company (found via a real run:
    L'Oreal's net debt projected to -29bn EUR net cash after 5 years
    with payout_ratio=0 - the circularity math was correct, the economic
    ASSUMPTION was the gap).

    Returns (interest_expense, new_debt, net_income, cfo, fcf,
    dividends) at convergence."""
    tax_rate = tax_rate_pct / 100
    interest_expense = interest_rate * prev_debt
    net_income = cfo = fcf = new_debt = dividends = None
    for _ in range(max_iterations):
        ebt = ebit - interest_expense
        tax = ebt * tax_rate
        net_income = ebt - tax
        cfo = net_income + da - delta_wc
        fcf = cfo - capex
        dividends = max(net_income, 0) * payout_ratio  # never pay dividends out of a projected loss
        cash_for_debt_paydown = fcf - dividends
        new_debt = prev_debt - cash_for_debt_paydown
        new_interest = interest_rate * (prev_debt + new_debt) / 2
        if abs(new_interest - interest_expense) < tolerance:
            interest_expense = new_interest
            break
        interest_expense = new_interest
    return interest_expense, new_debt, net_income, cfo, fcf, dividends


NORMALISED_TAX_YEARS = 5


def normalised_tax_rate(ratios: pd.DataFrame, base_year: int):
    """(rate, years used) for the projection: the median effective tax rate (IAS 12.86) of the latest
    NORMALISED_TAX_YEARS years up to the base year with a positive rate. One year's rate, applied to five projected
    years, carries its one-offs forward: Kering's FY2025 rate is 90% (non-deductible impairments) against 25-29% before;
    Heineken's FY2020 156%. The median of five years is the plain, stated way to leave such a year out."""
    hist = ratios[(ratios["year"] <= base_year) & (ratios["tax_rate"] > 0)].sort_values("year").tail(NORMALISED_TAX_YEARS)
    if hist.empty:
        return None, []
    return float(hist["tax_rate"].median()), [int(y) for y in hist["year"]]


def working_capital_shares(base: dict) -> tuple:
    """(receivables, inventory, payables) as shares of revenue. From the printed balances when the base carries them;
    otherwise from days and gross margin - the same numbers: receivables = revenue x DSO / 365, inventory = revenue x
    (1 - gross margin) x DIO / 365, payables = revenue x (1 - gross margin) x DPO / 365."""
    if "receivables_share" in base:
        return base["receivables_share"], base["inventory_share"], base["payables_share"]
    cost_share = 1 - base["gross_margin"] / 100
    return base["dso"] / 365, cost_share * base["dio"] / 365, cost_share * base["dpo"] / 365


def project(base: dict, years: int, growth: float, interest_rate: float) -> pd.DataFrame:
    rows = []
    prev_revenue = base["revenue"]
    prev_receivables, prev_inventory, prev_payables = (
        base["receivables"], base["inventory"], base["payables"])
    prev_debt = base["net_debt"]
    da_pct_of_revenue = base["da_total"] / base["revenue"]
    capex_pct_of_revenue = base["capex"] / base["revenue"]
    receivables_share, inventory_share, payables_share = working_capital_shares(base)

    for t in range(1, years + 1):
        year = base["base_year"] + t
        revenue = prev_revenue * (1 + growth)
        ebit = revenue * base["operating_margin"] / 100

        receivables = revenue * receivables_share
        inventory = revenue * inventory_share
        payables = revenue * payables_share
        delta_wc = (receivables + inventory - payables) - (prev_receivables + prev_inventory - prev_payables)

        da = revenue * da_pct_of_revenue
        capex = revenue * capex_pct_of_revenue

        interest_expense, new_debt, net_income, cfo, fcf, dividends = solve_circularity(
            prev_debt, ebit, da, delta_wc, capex, base["tax_rate"], interest_rate,
            payout_ratio=base.get("payout_ratio", 0.0))

        rows.append({
            "year": year, "revenue": revenue, "ebit": ebit,
            "interest_expense": interest_expense, "ebt": ebit - interest_expense,
            "tax": (ebit - interest_expense) * base["tax_rate"] / 100,
            "net_income": net_income, "da": da, "delta_wc": delta_wc,
            "cfo": cfo, "capex": capex, "fcf": fcf, "dividends": dividends,
            "net_debt_end": new_debt,
        })

        prev_revenue = revenue
        prev_receivables, prev_inventory, prev_payables = receivables, inventory, payables
        prev_debt = new_debt

    return pd.DataFrame(rows)


def ensure_model_table(engine):
    ddl = MODEL_SCHEMA.read_text(encoding="utf-8")
    with engine.begin() as conn:
        conn.execute(text(ddl))


def _get_company_id(conn, company: str):
    """See PLAN.md WP1 - three_statement_projection now has a real
    company_id FK alongside the legacy `company` TEXT column."""
    row = conn.execute(text("SELECT company_id FROM company WHERE name = :n"), {"n": company}).fetchone()
    return row[0] if row else None


def save_to_db(engine, company: str, base: dict, growth: float, interest_rate: float,
                projection: pd.DataFrame) -> int:
    rows_written = 0
    with engine.begin() as conn:
        company_id = _get_company_id(conn, company)
        if company_id is None:
            print(f"  *** no company_id found for '{company}' - not saved (run the loader first)")
            return 0
        for _, r in projection.iterrows():
            conn.execute(text("""
                INSERT INTO three_statement_projection
                    (company, company_id, base_year, forecast_year, growth_assumption, interest_rate_assumption,
                     revenue, ebit, interest_expense, net_income, dividends, payout_ratio_assumption,
                     fcf, net_debt_end, capex_basis, capex_basis_label, capex_basis_note, capex_basis_checked, computed_at)
                VALUES
                    (:company, :company_id, :base_year, :year, :growth, :ir, :rev, :ebit, :ie, :ni, :div, :payout,
                     :fcf, :nd, :cbasis, :cbasis_label, :cbasis_note, :cbasis_checked, now())
                ON CONFLICT (company_id, base_year, forecast_year)
                DO UPDATE SET company = EXCLUDED.company, growth_assumption = EXCLUDED.growth_assumption,
                              interest_rate_assumption = EXCLUDED.interest_rate_assumption,
                              revenue = EXCLUDED.revenue, ebit = EXCLUDED.ebit,
                              interest_expense = EXCLUDED.interest_expense,
                              net_income = EXCLUDED.net_income, dividends = EXCLUDED.dividends,
                              payout_ratio_assumption = EXCLUDED.payout_ratio_assumption,
                              fcf = EXCLUDED.fcf,
                              net_debt_end = EXCLUDED.net_debt_end, capex_basis = EXCLUDED.capex_basis,
                              capex_basis_label = EXCLUDED.capex_basis_label,
                              capex_basis_note = EXCLUDED.capex_basis_note,
                              capex_basis_checked = EXCLUDED.capex_basis_checked, computed_at = now()
            """), {
                "company": company, "company_id": company_id, "base_year": base["base_year"], "year": int(r["year"]),
                "growth": float(growth), "ir": float(interest_rate), "rev": float(r["revenue"]),
                "ebit": float(r["ebit"]), "ie": float(r["interest_expense"]),
                "ni": float(r["net_income"]), "div": float(r["dividends"]),
                "payout": float(base.get("payout_ratio", 0.0)),
                "fcf": float(r["fcf"]), "nd": float(r["net_debt_end"]),
                "cbasis": base.get("capex_basis") or None, "cbasis_label": base.get("capex_basis_label"),
                "cbasis_note": base.get("capex_basis_note"), "cbasis_checked": base.get("capex_basis_checked"),
            })
            rows_written += 1
    return rows_written


def save_to_excel(base: dict, projection: pd.DataFrame, out_path: str):
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        pd.DataFrame([base]).drop(columns=["history_years", "history_revenue"], errors="ignore") \
            .to_excel(writer, sheet_name="Assumptions", index=False)
        projection.to_excel(writer, sheet_name="Projection", index=False)
    print(f"Saved to {out_path}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--company", required=True)
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--growth", type=float, default=None,
                     help="Annual revenue growth rate as a decimal (e.g. 0.05 = 5%%). "
                          "Default: historical CAGR.")
    ap.add_argument("--interest-rate", type=float, default=0.04,
                     help="Annual interest rate on net debt balance (default 4%%)")
    ap.add_argument("--payout-ratio", type=float, default=None,
                     help="Dividend payout ratio as a decimal (e.g. 0.5 = 50%% of net income). "
                          "Default: computed from the base year's disclosed dividends/net income.")
    ap.add_argument("--no-db", action="store_true")
    ap.add_argument("--out", default="data/raw/three_statement_model.xlsx")
    args = ap.parse_args()

    load_dotenv()
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("DATABASE_URL not found. Check your .env file.")
        sys.exit(1)
    engine = create_engine(db_url)

    financial = financial_company_names(engine)
    if args.company in financial:
        print(f"Not built: {args.company} is treated as a financial company ({financial[args.company]}) - its "
              f"borrowings and net debt are client money, so a corporate projection would be meaningless.")
        sys.exit(0)

    print(f"Fetching base-year inputs for {args.company}...")
    base = fetch_base_year(engine, args.company)
    if not base or "error" in base:
        print(f"Cannot build a model: {base.get('error', 'no data found')}")
        sys.exit(1)
    if args.payout_ratio is not None:
        base["payout_ratio"] = args.payout_ratio
        base["payout_ratio_is_fallback"] = False

    growth = args.growth if args.growth is not None else default_growth_rate(base)
    print(f"Base year: {base['base_year']} | Growth: {growth:.1%} "
          f"({'CAGR from history' if args.growth is None else 'user override'}) | "
          f"Interest rate: {args.interest_rate:.1%} | Payout ratio: {base['payout_ratio']:.1%}")
    if not base["capex_is_fallback"]:
        print(f"Capex {base['capex']:,.0f} read from: {base['capex_basis']}")
        if base.get("capex_basis_checked") is False:
            print(f"*** Capex is the company's own line \"{base['capex_basis_label']}\", not verified against IFRS gross "
                  f"purchases for {base['base_year']} (see checked_years in company_tag_overrides.yaml).")
    if pd.notna(base["tax_rate_base_year"]) and abs(base["tax_rate"] - base["tax_rate_base_year"]) > 5:
        years = base["tax_rate_years"]
        print(f"*** Tax rate for the projection: {base['tax_rate']:.1f}%, the median of FY{years[0]}-FY{years[-1]}, not "
              f"FY{base['base_year']}'s {base['tax_rate_base_year']:.1f}% (see normalised_tax_rate).")
    if base["capex_is_fallback"]:
        print("*** No capex figure found in filings - using generic 3% of revenue fallback. "
              "Treat FCF/DCF outputs as illustrative only for this company.")
    if base["da_total_is_fallback"]:
        print("*** No D&A figure found in filings (no matching tag for this company - see "
              "11_ratio_engine.py's _da_total comment) - assuming D&A = Capex as a steady-state "
              "fallback. Treat FCF/DCF/EBITDA outputs as illustrative only for this company.")
    if base["payout_ratio_is_fallback"]:
        print("*** No dividend figure found in filings - assuming 0% payout (100% of FCF "
              "goes to debt paydown/cash buildup). For a real dividend-paying company this "
              "will overstate cash accumulation - override with --payout-ratio if known.")

    projection = project(base, args.years, growth, args.interest_rate)

    print(f"\n{'Year':>6s} {'Revenue':>12s} {'EBIT':>10s} {'Interest':>10s} "
          f"{'Net Income':>11s} {'Dividends':>10s} {'FCF':>10s} {'Net Debt':>10s}")
    for _, r in projection.iterrows():
        print(f"{int(r['year']):6d} {r['revenue']:12,.0f} {r['ebit']:10,.0f} "
              f"{r['interest_expense']:10,.0f} {r['net_income']:11,.0f} "
              f"{r['dividends']:10,.0f} {r['fcf']:10,.0f} {r['net_debt_end']:10,.0f}")

    if not args.no_db:
        ensure_model_table(engine)
        rows = save_to_db(engine, args.company, base, growth, args.interest_rate, projection)
        print(f"\nWrote {rows} projection row(s) to database")

    save_to_excel(base, projection, args.out)
