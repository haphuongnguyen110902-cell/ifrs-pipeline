"""
Ratio engine - V1.

Computes financial ratios across all loaded companies and years,
writes them to the ratio table in the database, and exports a
clean comps table to Excel.

RATIOS COMPUTED
---------------
Profitability (currency-neutral - comparable across EUR/SEK/USD):
  gross_margin          Gross Profit / Revenue
  operating_margin      Operating Profit / Revenue
  net_margin            Net Profit Attributable to Owners / Revenue

Efficiency (currency-neutral):
  cash_conversion       Cash Flow from Operations / Operating Profit
                        > 1.0 means profit turns into MORE cash than booked
                        < 1.0 means some profit is not yet collected/paid
  dso                   Days Sales Outstanding = Trade Receivables / Revenue * 365
                        How many days of sales are sitting uncollected.
  dio                   Days Inventory Outstanding = Inventories / COGS * 365
                        How many days of stock sit in inventory before selling.
  dpo                   Days Payables Outstanding = Trade Payables / COGS * 365
                        How many days the company takes to pay its suppliers.
  ccc                   Cash Conversion Cycle = DSO + DIO - DPO
                        Days between paying cash out (for inventory) and
                        collecting cash in (from customers). Lower is better -
                        it means less cash is tied up in working capital.
                        NOTE: uses ENDING balance sheet values, not the
                        average of opening+closing (the textbook-correct
                        version) - simpler, consistent with how net_debt/
                        equity are already computed here, but means DSO/DIO/
                        DPO will look slightly off for a year with a big
                        swing in receivables/inventory/payables right at
                        year-end. Fine for trend-watching, worth flagging if
                        used for a precise working-capital target.

Returns (currency-neutral):
  roic                  Operating Profit * (1 - tax_rate) / Invested Capital
                        where Invested Capital = Equity + Net Debt
  roe                   Net Profit / Equity Attributable to Owners

Leverage (NOT currency-neutral - only meaningful within one currency):
  net_debt_ebitda       Net Debt / Operating Profit
                        (proxy for EBITDA since we don't always have it)
  interest_cover        Operating Profit / Finance Costs (where available)

DESIGN NOTES
------------
- All ratios are computed from normalized_name concepts in the database,
  not from raw XBRL tags. This means a mapping fix automatically improves
  all downstream ratios on the next run.
- NULL inputs produce NULL outputs. We never fill gaps with zeros - a
  missing gross profit is different from a zero gross profit.
- Signs: XBRL filers are inconsistent about whether expenses are positive
  or negative. We take absolute values where needed and note this.
- One value per (company, year, concept), chosen DETERMINISTICALLY - see
  resolve_fact_conflicts(). The same fact routinely appears in several
  filings (each annual report repeats last year's comparatives), and it is
  not always the same number: restated comparatives, rounding, a flipped
  sign, or - found live on Recordati - an opening balance whose date is off
  by a day so that two different instants land in the same year. The old
  pivot took "first" over an un-ordered SQL result, so which one won was
  undefined. Rule: real value > NaN; the year's representative period (a
  ~365-day duration, or the latest instant); then the LATEST filing
  (restated comparatives supersede the original); then filing_id. Every
  contested key is reported, never silently absorbed.
- Currency-neutral ratios are valid for cross-company comparison now.
  Absolute-value ratios (net debt, revenue size) need FX conversion first.
- Some ratios are BLANKED on purpose for financial companies (gate_financial_
  ratios): working-capital, gross-margin, cash-conversion, ROIC and
  net-debt-vs-EBIT are built on cost-of-sales / trade-cycle / debt-as-
  financing ideas that mean nothing for a lender, insurer or payment
  processor (found live: Adyen showed DPO 1,018 days). A blank with a stored
  reason (ratio.note) is honest; a plausible-looking wrong number is not.

Usage:
    python scripts/11_ratio_engine.py
    python scripts/11_ratio_engine.py --company "L'Oreal"   # one company only
    python scripts/11_ratio_engine.py --no-db               # Excel only, no DB write
"""
import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

COMPANIES_YAML = Path(__file__).parent.parent / "data" / "companies.yaml"


# ---------------------------------------------------------------- fetch

ANNUAL_SPAN_DAYS = (300, 400)     # a duration this long is a fiscal year (52/53-week years included)


def fiscal_year_label(period_type, start_date, end_date) -> int:
    """The fiscal year a fact belongs to: the year the period ENDS (Arelle stores every end date one day
    late, hence the -1 day).

    Instants and annual durations therefore agree, so a company's P&L, cash flow and balance sheet for one
    fiscal year land in ONE row. Durations used to be labelled by the year they START, which is identical for
    a calendar-year filer but split a broken fiscal year in two: Pernod Ricard (FYE 30 June) had FY2025
    (1 Jul 2024 - 30 Jun 2025) revenue and EBIT under "2024" while its 30 Jun 2025 inventories and debt sat
    under "2025" - every ratio mixing flows and stocks (DIO, DPO, ROIC, net debt / EBITDA) was one year out.

    A duration that is not about a year long (a stub, a multi-year period from a filer defect such as
    Recordati's 2021-2033 one) keeps the start-year label it always had: it is never the annual figure, and
    moving it would create a phantom year."""
    end_year = (end_date - timedelta(days=1)).year
    if period_type == "instant" or start_date is None or pd.isna(start_date):
        return end_year
    lo, hi = ANNUAL_SPAN_DAYS
    return end_year if lo <= (end_date - start_date).days <= hi else start_date.year


def fetch_facts(engine, company_filter=None) -> pd.DataFrame:
    """Pull all facts from the database as a long-format DataFrame (one row
    per stored fact, with its filing_id so conflicts between filings can be
    resolved deterministically - see resolve_fact_conflicts())."""
    where = "WHERE c.name = :company" if company_filter else ""
    query = f"""
        SELECT
            c.name          AS company,
            c.company_id,
            fv.filing_id,
            ic.normalized_name,
            p.period_type,
            p.start_date,
            p.end_date,
            fv.value,
            fv.currency
        FROM fact_value fv
        JOIN ifrs_concept ic ON fv.concept_id = ic.concept_id
        JOIN period p        ON fv.period_id  = p.period_id
        JOIN filing fi       ON fv.filing_id  = fi.filing_id
        JOIN company c       ON fi.company_id = c.company_id
        {where}
    """
    params = {"company": company_filter} if company_filter else {}
    df = pd.read_sql(text(query), engine, params=params)
    if df.empty:
        return df

    df["year"] = [fiscal_year_label(pt, s, e)
                  for pt, s, e in zip(df["period_type"], df["start_date"], df["end_date"])]
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df


_KEY = ["company_id", "year", "normalized_name"]
# a relative difference below this between two filings' value for the SAME
# period is reported as rounding, not a restatement
ROUNDING_TOLERANCE = 1e-3
CONFLICT_COLUMNS = ["company", "company_id", "year", "normalized_name", "kind",
                    "chosen_value", "alt_value", "chosen_filing_id", "alt_filing_id"]


def filing_reporting_years(df: pd.DataFrame) -> pd.Series:
    """{filing_id: fiscal year the filing is primarily ABOUT}, derived from
    the filing's own facts - never from its filename or the archive's
    period_end label, both of which have been wrong in practice (the archive
    lists a Recordati FY2022 package as 2032-12-31).

    A filing repeats prior-year comparatives, so its own year is the LATEST
    end date that carries a substantial share (>= half) of its most
    populated end date. Requiring a substantial share is what stops one
    stray far-future-dated fact from making an old filing look like the
    newest one."""
    counts = df.groupby(["filing_id", "end_date"]).size().rename("n").reset_index()
    counts["max_n"] = counts.groupby("filing_id")["n"].transform("max")
    main = counts[counts["n"] >= 0.5 * counts["max_n"]]
    latest_end = main.groupby("filing_id")["end_date"].max()
    return latest_end.map(lambda d: (d - timedelta(days=1)).year)


REVENUE_ANCHORS = ("revenue", "revenue_from_contracts_with_customers")


def representing_filings(d: pd.DataFrame) -> set:
    """{(company_id, year, filing_id)}: later reports that present year Y on ANOTHER basis than Y's own report - their
    revenue for Y differs from the own report's by more than rounding (IFRS 5 re-presentation, a restatement). The
    as-reported basis never borrows a flow from them: Essity's FY2021 report has no discontinued operation, its FY2023
    report re-presents 2021 without Vinda (revenue 101,466 against 121,867), and borrowing that report's 2021
    discontinued result took Vinda out of a 2021 profit that still contains it. Needs `_filing_year`."""
    rev = d[d["normalized_name"].isin(REVENUE_ANCHORS) & d["period_type"].eq("duration") & d["value"].notna()]
    if rev.empty:
        return set()
    rank = {n: i for i, n in enumerate(REVENUE_ANCHORS)}
    rev = rev.assign(_rank=rev["normalized_name"].map(rank), _abs=rev["value"].abs()) \
        .sort_values(["_rank", "_gap"]).drop_duplicates(["company_id", "year", "filing_id"])
    own = rev[rev["_filing_year"] == rev["year"]].set_index(["company_id", "year"])["_abs"]
    own = own[~own.index.duplicated()]
    later = rev[rev["_filing_year"] > rev["year"]]
    out = set()
    for cid, year, fid, value in zip(later["company_id"], later["year"], later["filing_id"], later["_abs"]):
        base = own.get((cid, year))
        if base is not None and base > 0 and abs(value - base) / base > ROUNDING_TOLERANCE:
            out.add((cid, year, fid))
    return out


def resolve_fact_conflicts(df: pd.DataFrame, prefer_own_filing: bool = False, filing_years=None):
    """One row per (company_id, year, concept), chosen deterministically,
    plus a report of every key where the candidates disagreed.

    Selection order (first rule that separates the candidates wins):
      1. a real value beats NaN;
      2. the year's representative period: a duration closest to 365 days
         (a stub or multi-year period loses), and among instants the LATEST
         (the year-end balance beats an opening balance dated a day late -
         found live: Recordati's opening cash, dated 2021-01-02, was landing
         in the same year as its real 2021 close and being picked for it);
      3. the LATEST filing (by filing_reporting_years): restated comparatives
         supersede the number originally reported, so a trend is on one
         accounting basis;
      4. the highest filing_id, then the value - only so the result is a pure
         function of the data, never of row order.

    prefer_own_filing=True puts, before rule 3, the report closest after the fact's year: the year's own report,
    else the next one that has the line - every figure as first reported, not as a later report re-presented it.
    A later report that presents the year on another basis (representing_filings) never supplies one of its flows.
    That is the basis for ratios that combine a balance sheet with a flow - see AS_REPORTED_COLUMNS.

    Returns (resolved, conflicts). `resolved` has the same columns as `df`.
    `conflicts` has one row per NON-chosen candidate whose value differs from
    the chosen one, with kind:
      sign_flip     same period, |value| equal, opposite sign
      rounding      same period, relative difference < ROUNDING_TOLERANCE
      restated      same period, a genuinely different number
      other_period  a different period in the same year (resolved by rule 2)
    Identical repeats (the normal case: comparatives repeated verbatim) are
    not conflicts."""
    empty = pd.DataFrame(columns=CONFLICT_COLUMNS)
    if df.empty:
        return df.copy(), empty

    d = df.copy()
    if "filing_id" not in d.columns:
        d["filing_id"] = 0
    # `filing_years` (filing_reporting_years of the unfiltered facts) when the caller set some facts aside first
    d["_filing_year"] = d["filing_id"].map(filing_years if filing_years is not None else filing_reporting_years(d))
    start = pd.to_datetime(d["start_date"])
    end = pd.to_datetime(d["end_date"])
    is_duration = d["period_type"].eq("duration")
    span_days = (end - start).dt.days.where(is_duration)
    d["_gap"] = (span_days - 365).abs().fillna(0)
    d["_end"] = end
    d["_has_value"] = d["value"].notna()
    after = d["_filing_year"] - d["year"]
    d["_not_own"] = after.where(after >= 0, np.inf) if prefer_own_filing else 0   # an earlier report's stray fact: last
    if prefer_own_filing:
        other_basis = representing_filings(d)
        if other_basis:
            keys = list(zip(d["company_id"], d["year"], d["filing_id"]))
            d = d[~(is_duration & pd.Series([k in other_basis for k in keys], index=d.index))]

    d = d.sort_values(
        _KEY + ["_has_value", "_gap", "_end", "_not_own", "_filing_year", "filing_id", "value"],
        ascending=[True, True, True, False, True, False, True, False, False, True],
        na_position="last")
    chosen_mask = ~d.duplicated(_KEY, keep="first")
    chosen, alts = d[chosen_mask], d[~chosen_mask]

    if alts.empty:
        return chosen.drop(columns=["_filing_year", "_gap", "_end", "_has_value", "_not_own"]), empty

    m = alts.merge(
        chosen[_KEY + ["value", "start_date", "end_date", "filing_id"]],
        on=_KEY, suffixes=("_alt", "_chosen"))
    va, vc = m["value_alt"], m["value_chosen"]
    identical = (va == vc) | (va.isna() & vc.isna())
    same_period = (m["start_date_alt"].astype(str) == m["start_date_chosen"].astype(str)) & \
                  (m["end_date_alt"].astype(str) == m["end_date_chosen"].astype(str))
    flip = same_period & np.isclose(va.abs(), vc.abs(), rtol=1e-9) & (np.sign(va) != np.sign(vc))
    rel = (va - vc).abs() / np.maximum(va.abs(), vc.abs()).replace(0, np.nan)
    rounding = same_period & ~flip & (rel < ROUNDING_TOLERANCE)
    m["kind"] = np.select(
        [~same_period, flip, rounding], ["other_period", "sign_flip", "rounding"], default="restated")
    m = m[~identical & va.notna()]
    conflicts = m.rename(columns={"value_chosen": "chosen_value", "value_alt": "alt_value",
                                  "filing_id_chosen": "chosen_filing_id",
                                  "filing_id_alt": "alt_filing_id"})[CONFLICT_COLUMNS]
    return chosen.drop(columns=["_filing_year", "_gap", "_end", "_has_value", "_not_own"]), \
        conflicts.reset_index(drop=True)


def reporting_currencies(facts: pd.DataFrame) -> dict:
    """{(company_id, year): the currency most of that year's monetary facts are stored in} - the presentation
    currency (IAS 21) the figures are in. Figures are converted to EUR from THIS currency, never from the currency the
    shares are quoted in: Anheuser-Busch InBev and STMicroelectronics report in USD and trade in EUR, RELX reports in
    GBP. (19_valuation.py used the quote currency as a stand-in, true only for the first eleven companies.)"""
    if facts.empty or "currency" not in facts.columns:
        return {}
    m = facts[facts["currency"].astype(str).str.fullmatch(r"[A-Z]{3}")]
    return m.groupby(["company_id", "year"])["currency"].agg(lambda s: s.value_counts().idxmax()).to_dict()


def reporting_years(df: pd.DataFrame) -> pd.Series:
    """True for the facts whose (company, year) is a reporting year: one with an annual duration (300-400 days) or a
    balance. A fiscal year is named by the year its period ends, so a short period after the year end would otherwise
    open a year of its own: Unilever's FY2025 report tags the dividend declared on 12 February 2026 (IAS 10) on a
    one-day period, and a "2026" of two facts became Unilever's latest year - on the landing table and as the
    3-statement model's base year."""
    if df.empty:
        return pd.Series([], dtype=bool)
    start, end = pd.to_datetime(df["start_date"]), pd.to_datetime(df["end_date"])
    days = (end - start).dt.days
    anchors = df["period_type"].eq("instant") | days.between(300, 400)
    good = set(zip(df.loc[anchors, "company_id"], df.loc[anchors, "year"]))
    return pd.Series([k in good for k in zip(df["company_id"], df["year"])], index=df.index)


def fiscal_year_end_balances(df: pd.DataFrame) -> pd.Series:
    """False for a balance (instant) dated other than the end of its year's annual period; True for everything else.
    Mediobanca moved its year end from 30 June to 31 December and reported the six months to 31 December 2025 as a
    transition period (IAS 1.36): that report's 31 December 2025 balance sheet is labelled 2025 like the 30 June 2025
    one, and the later one won - fiscal year 2025 (to June) paired its income statement with a balance sheet six months
    later. In a year with an annual period the balance sheet is the one at that period's end; a year without one (an
    opening balance sheet) keeps its balances."""
    if df.empty:
        return pd.Series([], dtype=bool)
    start, end = pd.to_datetime(df["start_date"]), pd.to_datetime(df["end_date"])
    instant = df["period_type"].eq("instant")
    annual = ~instant & (end - start).dt.days.between(*ANNUAL_SPAN_DAYS)
    ends = {}
    for key, e in zip(zip(df.loc[annual, "company_id"], df.loc[annual, "year"]), end[annual]):
        ends.setdefault(key, set()).add(e)
    keep = [not is_instant or (cid, yr) not in ends or e in ends[(cid, yr)]
            for is_instant, cid, yr, e in zip(instant, df["company_id"], df["year"], end)]
    return pd.Series(keep, index=df.index)


def reportable_facts(df: pd.DataFrame) -> pd.DataFrame:
    """The facts that can feed a company-year (reporting_years and fiscal_year_end_balances). The ratio engine, the
    figure trace and the validator all resolve conflicts on THESE, so the trace names the fact the engine used."""
    if df.empty:
        return df
    return df[reporting_years(df) & fiscal_year_end_balances(df)]


def pivot_to_wide(df: pd.DataFrame, return_conflicts: bool = False, prefer_own_filing: bool = False):
    """
    Convert long-format facts into a wide table:
    one row per (company, year), one column per concept.

    Facts are first reduced to ONE row per (company, year, concept) by
    resolve_fact_conflicts() - a pure function of the data. (This used to
    pivot with aggfunc="first" over an un-ordered SQL result, so where two
    filings disagreed the winner was whatever the database happened to
    return first.)

    return_conflicts=True also returns the conflicts report, for callers
    (main) that want to print it; every other caller is unchanged.
    """
    # a report's own year is read from ALL its facts, before any is set aside for the pivot
    filing_years = filing_reporting_years(df) if not df.empty and "filing_id" in df.columns else None
    resolved, conflicts = resolve_fact_conflicts(reportable_facts(df), prefer_own_filing, filing_years)
    wide = resolved.pivot_table(
        index=["company", "company_id", "year"],
        columns="normalized_name",
        values="value",
        aggfunc="first",
    ).reset_index()
    return (wide, conflicts) if return_conflicts else wide


def print_conflict_summary(conflicts: pd.DataFrame):
    """Loud, per this project's convention (never a silent choice)."""
    if conflicts.empty:
        return
    by_kind = conflicts["kind"].value_counts().to_dict()
    print(f"Resolved {len(conflicts)} conflicting fact(s) deterministically "
          f"(latest filing wins): {by_kind}")
    flips = conflicts[conflicts["kind"] == "sign_flip"]
    if not flips.empty:
        print(f"*** {len(flips)} SIGN FLIP(S) between filings - the later filing's sign was used; "
              f"worth a look at the source:")
        for _, r in flips.head(10).iterrows():
            print(f"      {r['company']} {int(r['year'])} {r['normalized_name']}: "
                  f"chosen {r['chosen_value']:,.0f}, other filing {r['alt_value']:,.0f}")


# ---------------------------------------------------------------- ratio helpers

def safe_div(numerator, denominator, scale=1):
    """Divide two series safely. Returns NaN where denominator is 0 or NaN."""
    try:
        result = numerator / denominator.replace(0, float("nan")) * scale
        return result
    except Exception:
        return pd.Series([float("nan")] * len(numerator))


# The balance-sheet lines that make up financial debt, by normalized concept. Every one is a line a company
# prints (verified with scripts/reconcile_reports.py); the set follows the IFRS taxonomy's own elements.
NONCURRENT_DEBT_LINES = (
    "longterm_borrowings", "noncurrent_portion_of_noncurrent_bonds_issued",
    "noncurrent_portion_of_other_noncurrent_borrowings",
    "noncurrent_portion_of_noncurrent_loans_received",   # Webuild "Finanziamenti bancari e altri finanziamenti"
    "other_noncurrent_financial_liabilities",
    "noncurrent_lease_liabilities",
)
CURRENT_DEBT_LINES = (
    "shortterm_borrowings", "current_borrowings_and_current_portion_of_noncurrent_borr_etc",
    # the current portion of non-current borrowings, printed as its own line: beside short-term borrowings (Eni "Quote a
    # breve di passivita finanziarie a lungo termine" 3,434 next to 4,929 of short-term debt) or as the only current
    # borrowing line (AB InBev "Interest-bearing loans and borrowings" 885, Dometic "Kortfristig upplaning" 2,388)
    "current_portion_of_longterm_borrowings",
    "current_bank_overdrafts",   # AB InBev prints "Bank overdrafts" (14M) as a line of its own
    "current_bonds_issued_and_current_portion_of_noncurrent_bonds_etc",
    "other_current_borrowings_and_current_portion_of_other_noncur_etc", "other_current_financial_liabilities",
    "current_lease_liabilities",
)
# IAS 1.60: a company may present its balance sheet by liquidity, without a current / non-current split - Ferrari
# prints one "Debt" line (2,884M). Such a total is the whole of the borrowings, so it counts as complete on its own;
# it is used ONLY when no split borrowing line is stored (it would contain them).
UNCLASSIFIED_DEBT_TOTALS = ("borrowings",)
# IFRS "financial liabilities" SUBTOTALS (IAS 1.54(m)). Whether a printed subtotal CONTAINS the detail lines
# or sits BESIDE them (Amplifon prints 984M of non-current financial liabilities beside 364M of lease
# liabilities; Kering 13M beside 10,026M of borrowings) cannot be told from the numbers - only from the
# statement structure. So the rule is deliberately one-directional: a subtotal is used ONLY when no borrowing
# line is present on its side. It can understate (a small sibling is left out) but can never double count.
FINANCIAL_LIABILITY_TOTALS = {
    "noncurrent_financial_liabilities": ("longterm_borrowings", "noncurrent_portion_of_noncurrent_bonds_issued",
                                         "noncurrent_portion_of_other_noncurrent_borrowings"),
    "current_financial_liabilities": ("shortterm_borrowings", "current_borrowings_and_current_portion_of_noncurrent_borr_etc",
                                      "current_bonds_issued_and_current_portion_of_noncurrent_bonds_etc",
                                      "other_current_borrowings_and_current_portion_of_other_noncur_etc"),
}
# parent -> child: the taxonomy's "current borrowings and current portion of non-current borrowings" contains
# short-term borrowings, the current portion and overdrafts, and short-term borrowings may contain overdrafts, so a child
# stored beside its parent is dropped (no company stores both today): it can understate, never double count
CONTAINS = {"current_borrowings_and_current_portion_of_noncurrent_borr_etc": ("shortterm_borrowings",
                                                                              "current_portion_of_longterm_borrowings",
                                                                              "current_bank_overdrafts"),
            "shortterm_borrowings": ("current_bank_overdrafts",)}


def _financial_debt_row(row: pd.Series):
    """(financial debt, basis) for one company-year, or (NaN, '') when no debt line is stored."""
    used = {}
    for name in NONCURRENT_DEBT_LINES + CURRENT_DEBT_LINES:
        v = row.get(name)
        if pd.notna(v):
            used[name] = abs(float(v))
    for total, borrowing_lines in FINANCIAL_LIABILITY_TOTALS.items():
        t = row.get(total)
        if pd.notna(t) and not any(b in used for b in borrowing_lines):
            used[total] = abs(float(t))
    for parent, children in CONTAINS.items():
        if parent in used:
            for child in children:
                if child in used and used[parent] >= used[child]:
                    del used[child]
    if not used:
        for total in UNCLASSIFIED_DEBT_TOTALS:
            t = row.get(total)
            if pd.notna(t):
                return abs(float(t)), total, True
        return float("nan"), "", False
    non_current = set(NONCURRENT_DEBT_LINES) | {t for t in FINANCIAL_LIABILITY_TOTALS if t.startswith("noncurrent")}
    current = set(CURRENT_DEBT_LINES) | {t for t in FINANCIAL_LIABILITY_TOTALS if t.startswith("current")}
    complete = any(k in non_current for k in used) and any(k in current for k in used)
    return sum(used.values()), "+".join(sorted(used)), complete


def compute_financial_debt(wide: pd.DataFrame) -> pd.DataFrame:
    """Per row of the wide table: `financial_debt` (sum of the printed financial-liability lines, absolute
    values), `basis` (the concepts summed, for audit) and `complete` - True only when debt lines are stored on
    BOTH the non-current and the current side. Lease liabilities are included: they are IFRS 16 financial
    liabilities and EBIT/EBITDA are already stated after IFRS 16.

    `complete` exists because partial input yields a plausible-looking WRONG number: Recordati with only a
    24M current line stored looked like a net-cash company (-405M) while its printed loans make it about
    EUR 2.0bn of net debt. Where a side is missing, downstream net debt is blank, not a guess."""
    results = [_financial_debt_row(row) for _, row in wide.iterrows()]
    return pd.DataFrame({
        "financial_debt": pd.Series([r[0] for r in results], index=wide.index, dtype="float64"),
        "basis": pd.Series([r[1] for r in results], index=wide.index, dtype="object"),
        "complete": pd.Series([r[2] for r in results], index=wide.index, dtype="bool"),
    })


def get_col(wide: pd.DataFrame, name: str) -> pd.Series:
    """Return a column if it exists, else a NaN series of the same length."""
    if name in wide.columns:
        return wide[name]
    return pd.Series([float("nan")] * len(wide), index=wide.index)


def get_best(wide: pd.DataFrame, *names: str) -> pd.Series:
    """Try each name in order, combine_first so earlier names take priority.
    This is the core fix for concepts where companies use different tags
    for the same economic item (e.g. long-term borrowings, PBT).
    Returns NaN where none of the names exist.

    NOTE: we do NOT reverse here - first name listed has highest priority,
    combine_first(other) fills NaN positions from 'other', so we start
    with the highest-priority series and fill gaps from lower-priority ones.
    """
    result = pd.Series([float("nan")] * len(wide), index=wide.index)
    for name in reversed(names):  # reversed so first-listed name wins
        if name in wide.columns:
            result = wide[name].combine_first(result)
    return result


# How far the printed balance sheet may miss adding up because each line is rounded (Arjo 2025, SEK millions:
# 14,977 - 3,757 - 3,762 - 7,457 = 1), as a share of total equity and liabilities.
BALANCE_ROUNDING = 0.0002


def non_controlling_interests(wide: pd.DataFrame) -> pd.Series:
    """The equity that belongs to the subsidiaries' other owners (IAS 1.54(q)), signed, for the bridge between
    enterprise value and the owners' equity. In order:
      1. the line the company prints;
      2. total equity less the owners' equity, where it prints both;
      3. zero, where the printed balance sheet leaves no room for any: total equity and liabilities = liabilities +
         the owners' equity (Arjo and JM print the owners' equity as their only equity line).
    Blank otherwise - never assumed to be zero. (3) was checked on the 181 company-years that print both their
    non-controlling interests and these totals: it never gave zero where a figure was printed."""
    owners = get_col(wide, "equity_attributable_to_owners_of_parent")
    nci = get_col(wide, "noncontrolling_interests").combine_first(get_col(wide, "equity") - owners)
    total = get_col(wide, "equity_and_liabilities")
    liabilities = get_col(wide, "liabilities").combine_first(
        get_col(wide, "noncurrent_liabilities") + get_col(wide, "current_liabilities"))
    no_room = (total - liabilities - owners).abs() <= BALANCE_ROUNDING * total.abs()
    return nci.mask(nci.isna() & no_room, 0.0)


# ---------------------------------------------------------------- compute

PAYABLES_CONCEPTS = (
    "trade_and_other_current_payables_to_trade_suppliers",   # trade payables only - preferred
    "trade_and_other_payables_to_trade_suppliers",           # the same, tagged without "current" (SKF, Ferrari)
    "trade_and_other_current_payables",                      # broader: trade AND other payables
    "trade_and_other_payables",                              # the same, tagged without "current" (Carrefour)
    "other_current_payables",                                # weakest fallback
)
BROADER_PAYABLES = frozenset({"trade_and_other_current_payables", "trade_and_other_payables", "other_current_payables"})


DISCONTINUED_TO_OWNERS = ("income_from_discontinued_operations_attributable_to_owner_etc",
                          "profit_loss_from_discontinued_operations_attributable_to_ord_etc")
NET_BASIS_CONTINUING = "profit attributable to owners from continuing operations (IFRS 5)"
EBIT_BASIS_DERIVED = "profit before tax + finance costs (no operating profit printed)"
NET_UNSPLIT_NOTE = ("the report gives a discontinued operation's result only in total, not the owners' share "
                    "(IFRS 5.33(d)), so profit from continuing operations cannot be isolated")


def continuing_profit_to_owners(wide: pd.DataFrame, net: pd.Series):
    """(profit attributable to owners from CONTINUING operations, basis label, unsplit) - the net-margin numerator.

    IFRS 5.33 takes a discontinued operation out of revenue and every line above it, and shows its result as one
    line below; the owners' profit still includes it. Dividing that by continuing revenue mixes two perimeters:
    Essity 2024 (Vinda sold, a SEK 8,919M gain) came out at a 14.4% net margin against 8.2% on its continuing
    business; Kering 2025 showed a profit where its continuing operations made a loss.

    The owners' share of the discontinued result is subtracted when it is tagged, or derivable as total minus the
    non-controlling share. When only the total is tagged, the owners' share is unknown (IFRS 5.33(d) allows it in a
    note, which ESEF does not tag line by line): not available, never assumed. No discontinued line at all means
    none: IFRS 5.33(a) requires it on the face of the income statement, and ESEF tags every figure there.
    `unsplit` marks the rows left blank for that reason, so the stored ratio can say why (net_margin_notes)."""
    disc_owners, disc_total = _discontinued_to_owners(wide)
    unknown_split = disc_owners.isna() & disc_total.notna() & disc_total.ne(0)
    derived = (net - disc_owners.fillna(0)).mask(unknown_split)
    # the owners' continuing result as the company prints it (Solvay), when it does - a printed line before a derived one
    continuing = get_col(wide, CONTINUING_TO_OWNERS).combine_first(derived)
    basis = [NET_BASIS_CONTINUING if pd.notna(v) and v != 0 else "" for v in disc_owners]
    return continuing, basis, unknown_split & continuing.isna() & net.notna()


CONTINUING_TO_OWNERS = "income_from_continuing_operations_attributable_to_owners__etc"
EQUITY_BASIS_ZERO_NCI = "equity (no non-controlling interests)"
EQUITY_BASIS_LESS_NCI = "equity less non-controlling interests"


def _discontinued_to_owners(wide: pd.DataFrame):
    """(owners' share of the discontinued result - printed, or total less the non-controlling share -, total)."""
    disc_owners = get_best(wide, *DISCONTINUED_TO_OWNERS)
    disc_total = get_col(wide, "profit_loss_from_discontinued_operations")
    disc_nci = get_col(wide, "profit_loss_from_discontinued_operations_attributable_to__etc")
    return disc_owners.combine_first(disc_total - disc_nci), disc_total


def owners_profit(wide: pd.DataFrame, net: pd.Series) -> pd.Series:
    """Profit attributable to owners of the parent: the printed line, else the printed continuing and discontinued
    owners' shares added up (IFRS 5.33(d); IAS 1.81B). Solvay tags only the two shares. No discontinued line at all
    means none (IFRS 5.33(a)); a discontinued total whose owners' share is unknown leaves it blank."""
    disc_owners, disc_total = _discontinued_to_owners(wide)
    no_discontinued = disc_owners.isna() & (disc_total.isna() | disc_total.eq(0))
    # or profit less the non-controlling share (IAS 1.81B(a): the two shares make the profit) - Melexis prints no split
    # of its profit; its nil non-controlling share is a reviewed figure (reviewed_note_figures.yaml)
    by_share = get_col(wide, "profit_loss") - get_col(wide, "profit_loss_attributable_to_noncontrolling_interests")
    return net.combine_first(get_col(wide, CONTINUING_TO_OWNERS) + disc_owners.mask(no_discontinued, 0)).combine_first(by_share)


def net_margin_notes(ratios: pd.DataFrame) -> dict:
    """{(company_id, year, "net_margin"): why it is blank} for the rows continuing_profit_to_owners left blank -
    stored in ratio.note, which the dashboard shows as "blank on purpose", like the financial-company gate."""
    if "_net_unsplit" not in ratios.columns:
        return {}
    hit = ratios[ratios["_net_unsplit"].fillna(False).astype(bool)]
    return {(int(cid), int(y), "net_margin"): f"Net margin {int(y)}: {NET_UNSPLIT_NOTE}"
            for cid, y in zip(hit["company_id"], hit["year"])}


BY_NATURE_NOTE = ("The income statement classifies expenses by nature (IAS 1.99): it has no cost of sales, the base "
                  "of gross margin and of inventory and payables days (IAS 2.39)")
BY_NATURE_RATIOS = ("gross_margin", "dio", "dpo", "ccc")


def by_nature_notes(ratios: pd.DataFrame) -> dict:
    """{(company_id, year, ratio): why it is blank} for the cost-of-sales ratios of a company-year that classifies
    expenses by nature - only where the ratio is actually blank."""
    if "_by_nature" not in ratios.columns:
        return {}
    notes = {}
    hit = ratios[ratios["_by_nature"].fillna(False).astype(bool)]
    for _, row in hit.iterrows():
        for name in BY_NATURE_RATIOS:
            if name in row.index and pd.isna(row[name]):
                notes[(int(row["company_id"]), int(row["year"]), name)] = BY_NATURE_NOTE
    return notes


EBIT_NOT_POSITIVE_NOTE = "operating profit is zero or negative in this year, so a figure divided by it has no meaning"
EBIT_DIVIDED_RATIOS = ("cash_conversion", "net_debt_ebitda_proxy")


def ebit_not_positive_notes(ratios: pd.DataFrame) -> dict:
    """{(company_id, year, ratio): why it is blank} for the ratios divided by operating profit in a year where it is
    zero or negative - only where the ratio is actually blank."""
    if "_ebit_not_positive" not in ratios.columns:
        return {}
    notes = {}
    hit = ratios[ratios["_ebit_not_positive"].fillna(False).astype(bool)]
    for _, row in hit.iterrows():
        for name in EBIT_DIVIDED_RATIOS:
            if name in row.index and pd.isna(row[name]):
                notes[(int(row["company_id"]), int(row["year"]), name)] = EBIT_NOT_POSITIVE_NOTE
    return notes


def source_concepts_for(ratio_name: str, row) -> list | None:
    """The stored concepts a ratio was built from where that matters for reading it (ratio.source_concepts): DPO and
    the cash conversion cycle carry the payables line they were read from, ROIC/ROE the equity basis, net margin the
    continuing-operations basis when a discontinued operation was taken out, operating margin the derived EBIT when
    no operating profit is printed; nothing else is recorded."""
    if ratio_name == "net_margin":
        basis = row.get("_net_basis")
        return [basis] if isinstance(basis, str) and basis else None
    if ratio_name == "operating_margin":
        basis = row.get("_ebit_basis")
        return [basis] if isinstance(basis, str) and basis else None
    if ratio_name in ("dpo", "ccc"):
        basis = row.get("_payables_basis")
        return [basis] if isinstance(basis, str) and basis else None
    if ratio_name in ("roic", "roe"):
        basis = row.get("_equity_basis")
        return [basis] if isinstance(basis, str) and basis else None
    return None


# Ratios that divide a balance-sheet figure by a flow, or two flows from different statements, and the audit columns
# they carry. IFRS 5.34 re-presents prior years' income statement when a business is discontinued, but IFRS 5.40 does
# not re-present the balance sheet (and most filers leave the cash-flow statement as reported). A later report's
# restated revenue divided by the original receivables mixes two perimeters: Essity's FY2023 report re-presents 2021
# revenue without Vinda (101.5bn vs 121.9bn as reported) while its 2021 balance sheet still holds Vinda - DSO, DIO and
# DPO came out 20% too high. These use every figure as originally reported in that year's own report; margins, tax
# rate and growth keep the restated, like-for-like figures.
AS_REPORTED_COLUMNS = ("dso", "dio", "dpo", "ccc", "roic", "roe", "cash_conversion", "net_debt_ebitda_proxy",
                       "_payables_basis", "_equity_basis", "_net_debt", "_nci", "_debt_basis", "_ebitda", "_da_total",
                       "_da_basis", "_receivables", "_inventories", "_payables", "_ebit_not_positive")


def compute_ratios(wide: pd.DataFrame, wide_as_reported: pd.DataFrame = None) -> pd.DataFrame:
    """All ratios from `wide` (restated comparatives - pivot_to_wide's default). With `wide_as_reported`
    (pivot_to_wide(..., prefer_own_filing=True)) the AS_REPORTED_COLUMNS are taken from it instead."""
    r = _compute_ratios(wide)
    if wide_as_reported is None:
        return r
    own = _compute_ratios(wide_as_reported)
    cols = [c for c in AS_REPORTED_COLUMNS if c in own.columns]
    key = ["company_id", "year"]
    aligned = own.set_index(key)[cols].reindex(pd.MultiIndex.from_frame(r[key]))
    for c in cols:
        r[c] = aligned[c].set_axis(r.index)
    return r


def _compute_ratios(wide: pd.DataFrame) -> pd.DataFrame:
    """
    Compute all ratios from a wide-format DataFrame.
    Each ratio becomes a column. NaN = inputs were missing.

    Uses get_best() to try multiple normalized names for the same concept,
    because companies use different tags for economically identical items.
    Priority is left-to-right: first name found wins.
    """
    r = wide[["company", "company_id", "year"]].copy()

    # --- revenue ---
    # Found via a real run (22_dcf.py's fetch_base_year failing for 6 of 11
    # companies with "missing required inputs", most of it unrelated to
    # D&A): get_col(wide, "revenue") was checking ONLY the bare "revenue"
    # tag, with no fallback - unlike almost every other concept in this
    # function. Kering, Pernod Ricard and Amplifon never use that tag at
    # all, in ANY year - they exclusively tag "revenue_from_contracts_with_
    # customers" (the IFRS 15-specific contract-revenue concept), which is
    # the same top-line revenue figure, just a different taxonomy element.
    # Unlike the D&A tag situation, this isn't ambiguous - it's the
    # identical concept under IFRS 15's own naming - so it's safe to add
    # as a fallback rather than leave flagged.
    # an investment-property company's revenue is its rental income (IAS 40.75(f)(i): Cofinimmo tags no other line)
    rev = get_best(wide, "revenue", "revenue_from_contracts_with_customers", "rental_income_from_investment_property").abs()

    # --- accounting profit (IAS 12.5) ---
    # "Accounting profit is profit or loss for a period before deducting tax expense" (IAS 12.5), and the average
    # effective tax rate is tax expense over accounting profit (IAS 12.86). Built from the two printed lines, the same
    # way for every company - never from whichever subtotal a company prints (Danone and L'Oreal print a profit before
    # tax that EXCLUDES associates; Kering and Schneider show associates after tax) and never by counting a missing line
    # as zero: the old approximation (operating profit + financial result + associates, a missing financial result
    # taken as 0) put Danone's 2025 tax rate at 24.4% - its financial result is not one tagged line - against 741 on an
    # accounting profit of 2,628, 28.2%. A discontinued operation's result is net of its own tax, so the profit from
    # continuing operations is used (no discontinued line printed means none: IFRS 5.33(a)).
    tax = get_col(wide, "income_tax_expense_continuing_operations")
    continuing_profit = get_col(wide, "profit_loss_from_continuing_operations").combine_first(
        get_col(wide, "profit_loss") - get_col(wide, "profit_loss_from_discontinued_operations").fillna(0))
    pbt_printed = get_best(wide,
        "profit_loss_before_tax",
        "resultat_avant_impot_et_societes_mises_en_equivalence",             # L'Oreal: before associates
        "profit_loss_before_tax_before_share_of_profit_loss_of_associ_etc_x",  # Danone (dan:): before associates
        "dan_profit_loss_before_tax_before_share_associates",                  # Danone (DAN:, older reports)
    )
    accounting_profit = (continuing_profit + tax).combine_first(pbt_printed)

    # --- operating profit (EBIT) ---
    # The company's own operating-profit line. A company that prints none (Shell: its income statement goes from
    # "total revenue and other income" less "total expenditure" straight to income before taxation) gets EBIT as
    # profit before tax plus finance costs (IAS 1.82(b)) - both printed lines, the textbook "earnings before interest
    # and tax". The old Shell formula, revenue and other income less operating expense, WAS profit before tax (equal
    # to the unit in every year): interest expense was deducted from an "operating" profit. _ebit_basis says which.
    ebit_printed = get_best(wide,
        "profit_loss_from_operating_activities",                          # standard IFRS
        "resultat_dexploitation",                                          # L'Oreal
        "profit_loss_from_operating_activities_after_share_of_prof_etc",  # LVMH
        # operating profit after the share of associates "in operating activity" (Carrefour "Resultat operationnel",
        # Safran): after non-recurring items, like every other company's operating profit
        "profit_loss_from_operating_activities_after_share_of_prof_etc_v2",
    )
    finance_costs = get_best(wide, "finance_costs", "interest_expense").abs()
    ebit_derived = pbt_printed.combine_first(accounting_profit) + finance_costs
    ebit = ebit_printed.combine_first(ebit_derived)
    r["_ebit_basis"] = [EBIT_BASIS_DERIVED if pd.isna(p) and pd.notna(d) else ""
                        for p, d in zip(ebit_printed, ebit_derived)]
    r["operating_margin"] = safe_div(ebit, rev, scale=100)
    r["_ebit"] = ebit

    # --- gross margin ---
    # Gross Profit = Revenue - Cost of Sales is a textbook accounting
    # identity, not a judgment call like the D&A tag ambiguity - safe to
    # derive whichever of the two a company doesn't explicitly tag, AS
    # LONG AS the other one is actually present (never invents a number
    # from nothing). Found via a real run: Danone tags cost_of_sales but
    # never a distinct gross_profit subtotal (its income statement jumps
    # straight from Cost of Sales to Operating Profit); Essity does the
    # reverse - tags gross_profit but never cost_of_sales. Companies that
    # tag NEITHER (Amplifon, Shell - "by nature" P&L presentation, no
    # COGS/gross-profit split exists in their statements at all) correctly
    # stay NaN here - there's nothing to derive from.
    gp_tag = get_col(wide, "gross_profit")
    cogs_tag = get_col(wide, "cost_of_sales").abs()
    gp = gp_tag.combine_first(rev - cogs_tag)
    cogs = cogs_tag.combine_first(rev - gp_tag)
    r["gross_margin"] = safe_div(gp, rev, scale=100)
    # IAS 1.99: expenses are classified by nature or by function, and the function method must show cost of sales
    # (IAS 1.103) - so an income statement with revenue but neither cost of sales nor gross profit classifies by
    # nature (Heineken, Amplifon, Shell). IAS 2.39: such a company discloses raw materials, labour and other costs
    # INSTEAD of the cost of inventories sold, so gross margin and inventory/payables days have no IFRS base. They are
    # blank on purpose, and the reason is stored (by_nature_notes).
    r["_by_nature"] = rev.notna() & gp_tag.isna() & cogs_tag.isna()

    # --- net margin ---
    net = owners_profit(wide, get_col(wide, "profit_loss_attributable_to_owners_of_parent"))
    net_continuing, r["_net_basis"], r["_net_unsplit"] = continuing_profit_to_owners(wide, net)
    r["net_margin"] = safe_div(net_continuing, rev, scale=100)

    # --- cash conversion ---
    # CFO / operating profit, and net debt / operating profit below, mean nothing when operating profit is zero or
    # negative (an impairment year: Dometic and Umicore 2024) - the sign flips and a plausible-looking figure comes out
    # (Dometic: -11.9x "leverage" on SEK 13.4bn of net debt). Blank, with the reason stored (ebit_not_positive_notes).
    cfo = get_col(wide, "cash_flows_from_used_in_operating_activities")
    ebit_positive = ebit > 0
    r["_ebit_not_positive"] = ebit.notna() & ~ebit_positive
    r["cash_conversion"] = safe_div(cfo, ebit, scale=100).where(ebit_positive)

    # --- working capital: DSO / DIO / DPO / CCC ---
    # Controller's daily tool, not a bank's - this is exactly the kind of
    # ratio a Contrôleur de Gestion actually watches month to month.
    receivables = get_best(wide,
        "current_trade_receivables",              # specific tag - preferred
        "trade_and_other_current_receivables",    # broader fallback (includes non-trade)
        "trade_and_other_receivables",            # the same, tagged without "current" (Carrefour)
    )
    inventory = get_best(wide, "inventories", "inventories_total")
    payables = get_best(wide, *PAYABLES_CONCEPTS)
    # which line the payables were read from. The IFRS element "trade AND other payables" is used by some filers for
    # trade payables alone (printed rows checked: LVMH "Fournisseurs et comptes rattaches", Kering, Moncler "Debiti
    # commerciali") and by others for a broader line (Heineken and Shell "Trade and other payables", Schneider
    # "Fournisseurs et dettes d'exploitation"); the tag cannot tell which. Stored with the ratio (source_concepts) and
    # shown as a caption on the dashboard - never a silent difference in perimeter.
    r["_payables_basis"] = [next((n for n in PAYABLES_CONCEPTS if n in wide.columns and pd.notna(wide.at[i, n])), "")
                            for i in wide.index]
    # `cogs` already computed above (tagged cost_of_sales, or derived from
    # Revenue - Gross Profit when a company tags gross_profit but never
    # cost_of_sales directly - see that section's comment, e.g. Essity).

    r["dso"] = safe_div(receivables, rev, scale=365)
    r["dio"] = safe_div(inventory, cogs, scale=365)
    r["dpo"] = safe_div(payables, cogs, scale=365)
    r["ccc"] = r["dso"] + r["dio"] - r["dpo"]  # NaN if any component is NaN - never fake a CCC
    # the printed balances themselves: the 3-statement model grows working capital with revenue from them
    r["_receivables"] = receivables.abs()
    r["_inventories"] = inventory.abs()
    r["_payables"] = payables.abs()

    # --- effective tax rate (IAS 12.86): tax expense / accounting profit, see above ---
    # As the division gives it - never clipped: a 0-60% clip showed Heineken 2020 (tax 245 on an accounting profit of
    # 157, 156%) and Kering 2025 (90%, non-deductible impairments) as a plausible-looking 60.0%. Signed: a tax credit
    # on a loss (Shell 2020: -5,433 on -26,967) is a 20.1% rate, as IAS 12.86 has it. The 3-statement model projects
    # on a normalised rate instead (21_three_statement_model.normalised_tax_rate).
    r["tax_rate"] = safe_div(tax, accounting_profit, scale=100)

    # --- net debt ---
    # Financial debt = the financial-liability lines the company PRINTS on its balance sheet (IAS 1.54(m):
    # borrowings, bonds, lease liabilities, other financial liabilities; NOT derivatives, trade payables,
    # provisions or deferred tax), less cash and cash equivalents. See compute_financial_debt. Where no such
    # line is stored the result is blank - the old "use total non-current liabilities" fallback is gone: it
    # both included non-debt liabilities and missed all current debt (Recordati 2025: -8%, Danone 2024: -4% by
    # two offsetting mistakes) and ignored lease liabilities altogether (LVMH: EUR 17.8bn).
    debt = compute_financial_debt(wide)
    cash = get_col(wide, "cash_and_cash_equivalents").abs()
    # blank unless debt lines are stored on both sides; NaN stays NaN: debt unknown -> net debt unknown
    net_debt = debt["financial_debt"].where(debt["complete"]) - cash     # no cash line stored: blank, never gross debt
    r["_net_debt"] = net_debt
    r["_nci"] = non_controlling_interests(wide)      # enterprise value's other claim (19_valuation, 22_dcf)
    r["_debt_basis"] = debt["basis"].where(debt["complete"], "incomplete: " + debt["basis"])   # audit trail

    # --- ROIC ---
    nci_raw = get_col(wide, "noncontrolling_interests")
    equity_parent = get_col(wide, "equity_attributable_to_owners_of_parent")
    # A company that prints one combined "Equity" line, with no split, still lets ROIC/ROE be computed once a
    # reviewed note figure PROVES non-controlling interests are zero (never merely missing - a company that just
    # doesn't tag the split stays blank, as before). Total equity is then, by definition, all attributable to the
    # owners of the parent - a plain accounting identity, not a per-company guess (see reviewed_note_figures.yaml's
    # asm_no_noncontrolling_interests_* entries for what "proven" means here). _equity_basis is the audit trail
    # (ratio.source_concepts, like _payables_basis below), so the dashboard can caption it.
    # IAS 1.54(q)-(r): non-controlling interests are presented within equity, so where both are printed and the owners'
    # subtotal is not, the owners' share is total equity less them - an identity of two printed lines (Syensqo and
    # Solvay print "Total equity" and "Non-controlling interests" only). The proven-zero case above is the same
    # identity with a zero.
    total_equity = get_col(wide, "equity")
    via_proven_zero_nci = equity_parent.isna() & (nci_raw == 0)
    via_printed_nci = equity_parent.isna() & total_equity.notna() & nci_raw.notna() & (nci_raw != 0)
    r["_equity_basis"] = [EQUITY_BASIS_ZERO_NCI if z else EQUITY_BASIS_LESS_NCI if d else ""
                          for z, d in zip(via_proven_zero_nci, via_printed_nci)]
    equity_parent = equity_parent.fillna(total_equity - nci_raw)
    nci = nci_raw.fillna(0)
    invested_capital = equity_parent + nci + r["_net_debt"]
    nopat = ebit * (1 - r["tax_rate"].clip(0, 40) / 100)  # tax_rate is in %, divide back
    r["roic"] = safe_div(nopat, invested_capital, scale=100)

    # --- ROE ---
    r["roe"] = safe_div(net, equity_parent, scale=100)

    # --- Net Debt / Operating Profit ---
    r["net_debt_ebitda_proxy"] = safe_div(r["_net_debt"], ebit).where(ebit_positive)

    # --- absolute values kept for downstream use (valuation, EV multiples) ---
    # Prefixed with _ so RATIO_META (which drives print/DB/Excel) never picks
    # them up by accident - they're in native currency, not ratios.
    r["_revenue"] = rev
    r["_net_income"] = net

    # EBITDA proxy = EBIT + D&A add-back. IFRS filers don't tag "EBITDA"
    # directly (it's a non-GAAP/non-IFRS measure), so this reconstructs it
    # from whichever D&A line items are actually tagged. Missing pieces
    # default to 0 (fillna) rather than making the whole figure NaN - a
    # company that only discloses PP&E depreciation still gives a usable
    # (if slightly understated) EBITDA, which is better than nothing for
    # a trading-comps EV/EBITDA multiple.
    # D&A add-back for EBITDA reconstruction. Two disclosure styles exist
    # in practice: some companies (e.g. L'Oreal-style) break D&A into
    # granular sub-concepts (PP&E, right-of-use assets, intangibles);
    # others (e.g. Shell) report ONLY a single combined cash-flow-
    # statement adjustment line and never tag the granular breakdown at
    # all. Summing only the granular concepts silently gave Shell
    # _da_total=0 (none of the 3 granular concepts exist for it) - EBITDA
    # collapsed to just EBIT, understating it by ~$25-31bn/year and
    # roughly doubling the computed EV/EBITDA (10.2x vs the real ~4.3-5.2x
    # per GuruFocus/Multiples.vc/StockAnalysis/Investing.com). Fix:
    # PREFER the combined line when a company has one - it's already the
    # total, more complete than any sub-breakdown (captures exploration/
    # decommissioning-related D&A a granular PP&E/ROU/intangibles split
    # might miss) - and only fall back to summing the granular concepts
    # for companies that never disclose a combined total at all.
    # abs(): a D&A add-back is an expense added back, never a negative - filers differ in the sign they give a
    # cash-flow "adjustment" line (Essity's FY2020 filing stores 2019 and 2020 D&A as -7,529M / -7,671M, its
    # FY2021 filing +7,671M for 2020; with the sign kept, EBITDA 2019 came out ~SEK 15bn too low). Same
    # convention as cash and net debt above.
    da_ppe = get_col(wide, "depreciation_property_plant_and_equipment").abs().fillna(0)
    da_rou = get_col(wide, "depreciation_rightofuse_assets").abs().fillna(0)
    amort = get_col(wide, "amortisation_intangible_assets_other_than_goodwill").abs().fillna(0)
    granular_da_sum = da_ppe + da_rou + amort

    # Found via a real run (22_dcf.py on L'Oreal): _da_total was silently
    # coming out as 0 for 8 of the 11 companies (L'Oreal, LVMH, Kering,
    # EssilorLuxottica, Pernod Ricard, Essity, Moncler, Puig Brands), not
    # just Shell - the "combined vs. granular" split above only covers
    # two disclosure styles, but filers also use OTHER extension tags
    # for the same combined D&A line. Added
    # "adjustments_for_depreciation_and_amortisation_expense" (no
    # "_and_etc" suffix) as a third, LOWER-priority candidate - verified
    # sane (3.9-14.0% of revenue, in line with each company's known
    # capital intensity) for Pernod Ricard, Moncler and Puig Brands.
    # Deliberately NOT extended to cover L'Oreal, LVMH or Kering: their
    # only cash-flow line is BUNDLED with provisions (checked in each
    # company's own statement and against the anchors in its definition
    # linkbase), so no clean D&A exists on the face of the statements and
    # the da_total_is_fallback flag below is the honest answer.
    da_combined_names = (
        "adjustments_for_depreciation_and_amortisation_expense_and_etc",
        "depreciation_amortisation_and_impairment_loss_reversal_of_etc",
        "adjustments_for_depreciation_and_amortisation_expense",
    )
    da_combined = get_best(wide, *da_combined_names).abs()

    # Third style, found reading the printed statements (2026-09-21): the cash flow splits the adjustment into
    # a "depreciation" line and an "amortisation" line (Recordati, every year FY2020-FY2025; Schneider once its
    # extension lines are mapped to the same two concepts - their own anchors point at the D&A total). The two
    # printed lines ARE the D&A. Used only when BOTH are stored: one line alone (e.g. depreciation without the
    # amortisation) must never pass for the total.
    da_dep = get_col(wide, "adjustments_for_depreciation_expense").abs()
    da_amo = get_col(wide, "adjustments_for_amortisation_expense").abs()
    da_pair = da_dep + da_amo                                  # NaN unless both are stored
    da_printed = da_combined.combine_first(da_pair)
    r["_da_total"] = da_printed.where(da_printed.notna(), granular_da_sum)
    # which lines the D&A was built from, for the audit trail (never persisted: the leading underscore)
    basis = []
    for i in wide.index:
        combined = next((n for n in da_combined_names if n in wide.columns and pd.notna(wide.at[i, n])), None)
        if combined is not None:
            basis.append(combined)
        elif pd.notna(da_pair[i]):
            basis.append("adjustments_for_depreciation_expense+adjustments_for_amortisation_expense")
        else:
            parts = [n for n in ("depreciation_property_plant_and_equipment", "depreciation_rightofuse_assets",
                                 "amortisation_intangible_assets_other_than_goodwill")
                     if n in wide.columns and pd.notna(wide.at[i, n])]
            basis.append("+".join(parts))
    r["_da_basis"] = basis
    r["_ebitda"] = ebit + r["_da_total"]

    # --- banks and insurers (FINANCIAL_RATIO_META; stored for financial companies only) ---
    # A bank's income statement has no cost of sales and its borrowings are its raw material, so the corporate ratios
    # above are blanked for it (gate_financial_ratios). These are the measures its own statements support. A bank
    # that prints one of these lines under its own extension (BNP's "Revenues", the Italian banks' "Costi operativi")
    # has it mapped to the concept, with evidence, when it is loaded - never guessed here.
    operating_income = get_col(wide, "revenue_and_operating_income")            # "total operating income"
    operating_expenses = get_best(wide, "expense_by_nature", "bank_operating_expenses").abs()
    # a bank that prints no expense total but prints the pre-impairment subtotal (BNP: "gross operating income")
    operating_expenses = operating_expenses.combine_first(
        operating_income - get_col(wide, "operating_profit_before_impairment"))
    r["cost_income_ratio"] = safe_div(operating_expenses, operating_income, scale=100)
    customer_loans = get_col(wide, "loans_and_advances_to_customers")
    # IFRS 9 impairment losses (a reversal is negative) over year-end customer loans, in basis points
    r["cost_of_risk"] = safe_div(get_col(wide, "impairment_loss_ifrs_9"), customer_loans, scale=10_000)
    r["loan_to_deposit"] = safe_div(customer_loans, get_col(wide, "deposits_from_customers"), scale=100)
    r["equity_to_assets"] = safe_div(get_col(wide, "equity"), get_col(wide, "assets"), scale=100)
    # IFRS 17: insurance service expenses over insurance revenue - the claims-and-expenses share of what the insurance
    # contracts earned (the IFRS 17 counterpart of a combined ratio, before reinsurance)
    r["insurance_service_ratio"] = safe_div(get_col(wide, "insurance_service_expenses").abs(),
                                            get_col(wide, "insurance_revenue"), scale=100)
    return r


# ---------------------------------------------------------------- format

RATIO_META = {
    "gross_margin":         ("Gross Margin",              True,  "%"),
    "operating_margin":     ("Operating Margin",          True,  "%"),
    "net_margin":           ("Net Margin",                True,  "%"),
    "cash_conversion":      ("Cash Conversion",           True,  "%"),
    "dso":                  ("DSO (Days Sales Outstanding)",      True,  "days"),
    "dio":                  ("DIO (Days Inventory Outstanding)",  True,  "days"),
    "dpo":                  ("DPO (Days Payables Outstanding)",   True,  "days"),
    "ccc":                  ("Cash Conversion Cycle",     True,  "days"),
    "tax_rate":             ("Effective Tax Rate",        True,  "%"),
    "roic":                 ("ROIC",                      True,  "%"),
    "roe":                  ("ROE",                       True,  "%"),
    "net_debt_ebitda_proxy":("Net Debt vs Op. Profit",  False, "x"),
}


FINANCIAL_RATIO_META = {
    "cost_income_ratio":       ("Cost/Income Ratio",                          True, "%"),
    "cost_of_risk":            ("Cost of Risk (bp of customer loans)",        True, "bp"),
    "loan_to_deposit":         ("Customer Loans / Customer Deposits",         True, "%"),
    "equity_to_assets":        ("Equity / Total Assets",                      True, "%"),
    "insurance_service_ratio": ("Insurance Service Expenses / Revenue (IFRS 17)", True, "%"),
}


def financial_ratios_to_store(ratios: pd.DataFrame, financial: dict) -> set:
    """{(company_id, ratio)} of the FINANCIAL_RATIO_META measures to store: for financial companies only, and only a
    measure the company has at least one value for - a payment processor has no customer loans, and a row of blanks
    for every year would say nothing."""
    out = set()
    fin = ratios[ratios["company_id"].isin(list(financial))]
    for name in FINANCIAL_RATIO_META:
        if name in fin.columns:
            for cid in fin.loc[fin[name].notna(), "company_id"].unique():
                out.add((int(cid), name))
    return out


# ---------------------------------------------------------------- financial-sector gating
#
# A financial company's statements are not built like an industrial's, so
# ratios that assume one are blanked (NaN + a stored reason), never computed.
# Which ratios, and why - each is a judgement worth reviewing:
FINANCIAL_NOT_MEANINGFUL = {
    "gross_margin":          "a lender, insurer or payment processor has no cost of sales",
    "cash_conversion":       "operating cash flow includes customer-deposit, policyholder or merchant-payable flows",
    "dso":                   "trade receivables are not its operating cycle",
    "dio":                   "inventory is not its operating cycle",
    "dpo":                   "payables are measured against a cost of sales it does not have",
    "ccc":                   "built from DSO, DIO and DPO",
    "roic":                  "invested capital (equity + net debt) is undefined when deposits, insurance "
                             "liabilities or client money are operating liabilities",
    "net_debt_ebitda_proxy": "its debt funds lending or client money, and EBIT is not its earnings base",
}
# Deliberately NOT gated: operating_margin, net_margin, tax_rate, roe. Whether
# revenue-based margins make sense is company-specific (fine for a payments
# firm; for a bank the revenue tag is usually absent, so they are NaN anyway),
# and ROE / tax rate are meaningful for every kind of company.

# company.sector_std is yfinance's own sector field (PLAN.md WP3a)
FINANCIAL_SECTORS = {"Financial Services"}


def load_reporting_model_overrides(path=None) -> dict:
    """{company name: reason} for companies.yaml entries that declare
    `reporting_model: financial`. Needed because the free sector source
    misclassifies some (yfinance calls Adyen 'Technology' although its balance
    sheet is EUR 6.4bn of merchant payables against EUR 0.3bn of trade
    payables). The override lives in reviewable config, with a stated reason,
    not in code."""
    path = Path(path) if path else COMPANIES_YAML
    if not path.exists():
        return {}
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    overrides = {}
    for stem, entry in (cfg.get("companies") or {}).items():
        entry = entry or {}
        model = entry.get("reporting_model")
        if not model:
            continue
        if str(model).strip().lower() != "financial":
            print(f"*** companies.yaml: '{stem}' has unknown reporting_model {model!r} - "
                  f"ignored (only 'financial' is recognised)")
            continue
        overrides[entry.get("name", stem)] = (
            entry.get("reporting_model_reason") or "reporting_model: financial in companies.yaml")
    return overrides


def fetch_company_profiles(engine) -> pd.DataFrame:
    """company_id, name, sector_std. sector_std comes from migration 002, so a
    database built only from schema.sql lacks it - degrade LOUDLY (sector-based
    gating off, config overrides still apply) instead of crashing the whole
    ratio run."""
    try:
        return pd.read_sql(text("SELECT company_id, name, sector_std FROM company"), engine)
    except Exception as e:
        print(f"*** could not read company.sector_std ({type(e).__name__}) - sector-based "
              f"financial gating is OFF; only companies.yaml overrides apply")
        profiles = pd.read_sql(text("SELECT company_id, name FROM company"), engine)
        profiles["sector_std"] = None
        return profiles


def financial_company_reasons(profiles: pd.DataFrame, overrides: dict) -> dict:
    """{company_id: basis} for every company treated as financial. An explicit
    override (with its stated reason) outranks the sector label."""
    reasons = {}
    for _, row in profiles.iterrows():
        cid, name, sector = int(row["company_id"]), row["name"], row.get("sector_std")
        if name in overrides:
            reasons[cid] = overrides[name]
        elif isinstance(sector, str) and sector in FINANCIAL_SECTORS:
            reasons[cid] = f"sector_std is '{sector}'"
    return reasons


def gate_financial_ratios(ratios: pd.DataFrame, financial: dict):
    """Blank (NaN) the FINANCIAL_NOT_MEANINGFUL ratios for financial companies.

    Returns (gated, notes, n_blanked). `notes` maps (company_id, year,
    ratio_name) -> the stored reason for EVERY gated cell (so the dashboard can
    say why it reads n/a even where no value existed); `n_blanked` counts only
    the values that actually existed and were removed. Private `_` columns are
    left alone - valuation reads absolute values from them."""
    gated = ratios.copy()
    notes, n_blanked = {}, 0
    if not financial:
        return gated, notes, 0
    is_fin = gated["company_id"].isin(list(financial))
    for ratio_name in FINANCIAL_NOT_MEANINGFUL:
        if ratio_name in gated.columns:
            n_blanked += int((is_fin & gated[ratio_name].notna()).sum())
            gated.loc[is_fin, ratio_name] = float("nan")
    for _, row in gated.loc[is_fin, ["company_id", "year"]].iterrows():
        text_note = f"Not meaningful for a financial company ({financial[int(row['company_id'])]})"
        for ratio_name in FINANCIAL_NOT_MEANINGFUL:
            notes[(int(row["company_id"]), int(row["year"]), ratio_name)] = text_note
    return gated, notes, n_blanked


def format_ratio(value, unit):
    if pd.isna(value):
        return "n/a"
    if unit == "%":
        return f"{value:.1f}%"
    if unit == "x":
        return f"{value:.1f}x"
    if unit == "days":
        return f"{value:.0f}d"
    if unit == "bp":
        return f"{value:.0f}bp"
    return f"{value:.2f}"


def print_comps_table(ratios: pd.DataFrame):
    """Print a clean side-by-side comps table to the terminal."""
    for ratio_name, (label, neutral, unit) in RATIO_META.items():
        if ratio_name not in ratios.columns:
            continue
        subset = ratios[["company", "year", ratio_name]].dropna(subset=[ratio_name])
        if subset.empty:
            continue
        pivot = subset.pivot_table(
            index="company", columns="year",
            values=ratio_name, aggfunc="first"
        ).sort_index(axis=1)

        print(f"\n{label}" + ("  [currency-neutral]" if neutral else "  [NOT currency-neutral]"))
        print("-" * 70)
        for company, row in pivot.iterrows():
            vals = "  ".join(format_ratio(v, unit).rjust(10) for v in row)
            years = "  ".join(str(y).rjust(10) for y in pivot.columns)
            print(f"  {'':2s}{company:<22s} {vals}")
        # print year header once per ratio
        print(f"\n  {'':24s} {years}")


# ---------------------------------------------------------------- save

def save_to_db(engine, ratios: pd.DataFrame, company_ids: dict, notes: dict = None, financial_store: set = None):
    """Upsert ratios into the ratio table. `notes` maps (company_id, year,
    ratio_name) -> why that cell is blank on purpose (see
    gate_financial_ratios); rows without one get NULL, so a company that stops
    being gated loses its note on the next run."""
    notes = notes or {}
    # create the ratio table if it doesn't exist
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS ratio (
                ratio_id            SERIAL PRIMARY KEY,
                company_id          INTEGER REFERENCES company(company_id),
                year                INTEGER NOT NULL,
                ratio_name          TEXT NOT NULL,
                display_label       TEXT NOT NULL,
                value               NUMERIC,
                is_currency_neutral BOOLEAN DEFAULT TRUE,
                currency            TEXT,
                source_concepts     TEXT[],
                computed_at         TIMESTAMP DEFAULT now(),
                note                TEXT,
                UNIQUE(company_id, year, ratio_name)
            )
        """))
        # additive + idempotent: a table created before the gating fix lacks it
        conn.execute(text("ALTER TABLE ratio ADD COLUMN IF NOT EXISTS note TEXT"))
        conn.commit()

    rows_written = 0
    with engine.connect() as conn:
        for _, row in ratios.iterrows():
            cid = row.get("company_id")
            year = row["year"]
            metas = list(RATIO_META.items()) + [
                (n, m) for n, m in FINANCIAL_RATIO_META.items() if (int(cid), n) in (financial_store or set())]
            for ratio_name, (label, neutral, unit) in metas:
                if ratio_name not in row.index:
                    continue
                val = row[ratio_name]
                conn.execute(text("""
                    INSERT INTO ratio
                        (company_id, year, ratio_name, display_label,
                         value, is_currency_neutral, computed_at, note, source_concepts)
                    VALUES
                        (:cid, :year, :rn, :label, :val, :neutral, now(), :note, :src)
                    ON CONFLICT (company_id, year, ratio_name)
                    DO UPDATE SET
                        value = EXCLUDED.value,
                        display_label = EXCLUDED.display_label,
                        note = EXCLUDED.note,
                        source_concepts = EXCLUDED.source_concepts,
                        computed_at = now()
                """), {"cid": int(cid), "year": int(year), "rn": ratio_name,
                       "label": label, "val": None if pd.isna(val) else float(val),
                       "neutral": neutral, "note": notes.get((int(cid), int(year), ratio_name)),
                       "src": None if pd.isna(val) else source_concepts_for(ratio_name, row)})
                rows_written += 1
        # a year the engine no longer produces for a company must not stay in the table: Unilever's "2026" of a
        # dividend date (removed by reportable_facts) and a stray SKF "1981" were still shown after the fix. Scoped to the
        # companies in this run, so a --company run leaves the others alone.
        for cid, years in ratios.groupby("company_id")["year"]:
            conn.execute(text("DELETE FROM ratio WHERE company_id = :cid AND NOT (year = ANY(:yrs))"),
                         {"cid": int(cid), "yrs": sorted({int(y) for y in years})})
        conn.commit()
    return rows_written


def sanitize_sheet_name(name: str) -> str:
    """Excel sheet names can't contain \\ / ? * [ ] : and are capped at 31
    chars. Strip the illegal characters rather than trusting every future
    RATIO_META label to avoid them - this is exactly the kind of bug a new
    ratio's label (like DSO's original 'O/S' abbreviation) can reintroduce
    without anyone noticing until save_to_excel crashes AFTER the DB write
    already succeeded."""
    for ch in '\\/?*[]:':
        name = name.replace(ch, "")
    return name[:31]


def save_to_excel(ratios: pd.DataFrame, out_path: str):
    """Save one sheet per ratio, plus a summary sheet."""
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        # summary sheet: all ratios, all companies, most recent year
        most_recent = ratios.groupby("company")["year"].max().reset_index()
        most_recent.columns = ["company", "max_year"]
        latest = ratios.merge(most_recent, left_on=["company", "year"],
                              right_on=["company", "max_year"])
        ratio_cols = [c for c in RATIO_META if c in latest.columns]
        summary = latest[["company", "year"] + ratio_cols].set_index("company")
        # format for display
        display = summary.copy()
        for ratio_name, (label, neutral, unit) in RATIO_META.items():
            if ratio_name in display.columns:
                display[ratio_name] = display[ratio_name].apply(
                    lambda v: format_ratio(v, unit))
        display.columns = [RATIO_META.get(c, (c,))[0] if c in RATIO_META else c
                           for c in display.columns]
        display.to_excel(writer, sheet_name=sanitize_sheet_name("Summary (latest year)"))

        # one sheet per ratio showing all companies and years
        for ratio_name, (label, neutral, unit) in RATIO_META.items():
            if ratio_name not in ratios.columns:
                continue
            pivot = ratios.pivot_table(
                index="company", columns="year",
                values=ratio_name, aggfunc="first"
            ).sort_index(axis=1)
            pivot = pivot.map(lambda v: format_ratio(v, unit))
            sheet_name = sanitize_sheet_name(label)
            pivot.to_excel(writer, sheet_name=sheet_name)

    print(f"Saved to {out_path}")


# ---------------------------------------------------------------- main

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--company", help="Only compute ratios for this company")
    ap.add_argument("--no-db", action="store_true",
                    help="Skip writing to the database, produce Excel only")
    ap.add_argument("--out", default="data/raw/comps_ratios.xlsx",
                    help="Output Excel path")
    args = ap.parse_args()

    load_dotenv()
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("DATABASE_URL not found. Check your .env file.")
        sys.exit(1)

    engine = create_engine(db_url)

    print("Fetching facts from database...")
    df = fetch_facts(engine, company_filter=args.company)
    if df.empty:
        print("No data found. Check that companies are loaded.")
        sys.exit(1)

    print(f"Loaded {len(df)} facts across "
          f"{df['company'].nunique()} companies and "
          f"{df['year'].nunique()} years\n")

    wide, conflicts = pivot_to_wide(df, return_conflicts=True)
    print_conflict_summary(conflicts)
    ratios = compute_ratios(wide, pivot_to_wide(df, prefer_own_filing=True))

    financial = financial_company_reasons(fetch_company_profiles(engine), load_reporting_model_overrides())
    ratios, notes, n_blanked = gate_financial_ratios(ratios, financial)
    notes.update(net_margin_notes(ratios))
    for key, text_note in {**ebit_not_positive_notes(ratios), **by_nature_notes(ratios)}.items():
        notes.setdefault(key, text_note)              # a financial-company reason, if any, stays the stated one
    gated_names = sorted(ratios.loc[ratios["company_id"].isin(list(financial)), "company"].unique())
    if gated_names:
        print(f"Financial-sector gating: blanked {n_blanked} value(s) that are not meaningful for "
              f"{', '.join(gated_names)} (working-capital, gross-margin, cash-conversion, ROIC, "
              f"net-debt/EBIT - reason stored in ratio.note)\n")

    # print the comps table to terminal
    years = sorted(ratios["year"].unique())
    print(f"{'=' * 70}")
    print(f"COMPS TABLE  |  Companies: {ratios['company'].nunique()}  |  Years: {min(years)}-{max(years)}")
    print(f"{'=' * 70}")
    print_comps_table(ratios)

    # save to database
    if not args.no_db:
        rows = save_to_db(engine, ratios, {}, notes, financial_ratios_to_store(ratios, financial))
        print(f"\nWrote {rows} ratio rows to database")

    # save to Excel
    out_path = args.out
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    save_to_excel(ratios, out_path)
