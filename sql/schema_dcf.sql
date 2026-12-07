-- DCF valuation results. Written by 22_dcf.py. One row per (company,
-- base_year) - re-running with the same base_year updates in place.

CREATE TABLE IF NOT EXISTS dcf_valuation (
    dcf_id                  SERIAL PRIMARY KEY,
    company                 TEXT NOT NULL,
    base_year               INTEGER NOT NULL,
    wacc                    NUMERIC,
    cost_of_equity          NUMERIC,
    after_tax_cost_of_debt  NUMERIC,
    enterprise_value        NUMERIC,
    equity_value            NUMERIC,
    pct_ev_from_terminal    NUMERIC,
    computed_at             TIMESTAMP DEFAULT now(),
    UNIQUE(company, base_year)
);

-- the beta the cost of equity was built on (22_dcf.py's dcf_beta): regression against STOXX Europe 600, Blume-adjusted
ALTER TABLE dcf_valuation ADD COLUMN IF NOT EXISTS beta_raw NUMERIC;
ALTER TABLE dcf_valuation ADD COLUMN IF NOT EXISTS beta_adjusted NUMERIC;
ALTER TABLE dcf_valuation ADD COLUMN IF NOT EXISTS beta_source TEXT;

-- non-controlling interests (book value) taken out of enterprise_value, with net debt, to reach equity_value since
-- 2026-12-07; NULL = the company's statements show none and do not prove there are none, so none was taken out
ALTER TABLE dcf_valuation ADD COLUMN IF NOT EXISTS nci NUMERIC;
