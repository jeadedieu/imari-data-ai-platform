-- Monthly prudential indicators per institution (a periodic snapshot fact).
-- Only returns the latest quality run CHECKED and passed are published: an allow-list
-- (certified, needs_review), never a deny-list, so a new or unexpected status stays out.
select
    w.institution_code,
    w.period_start,
    w.total_assets,
    w.total_loans,
    w.npl,
    w.liquid_assets,
    w.total_deposits,
    w.total_liabilities,
    w.total_equity,
    w.tier1_capital,
    w.risk_weighted_assets,
    w.net_income,
    round(w.npl / nullif(w.total_loans, 0), 6)                    as npl_ratio,
    round(w.tier1_capital / nullif(w.risk_weighted_assets, 0), 6) as tier1_capital_ratio,
    round(w.liquid_assets / nullif(w.total_assets, 0), 6)         as liquid_assets_ratio,
    round(w.total_loans / nullif(w.total_deposits, 0), 6)         as loan_to_deposit_ratio,
    round(w.net_income / nullif(w.total_assets, 0), 6)            as return_on_assets_monthly,
    q.quality_status,
    w.submission_id
from {{ ref('int_returns_wide') }} w
join {{ ref('int_returns_quality_status') }} q using (institution_code, period_start)
where q.quality_status in ('certified', 'needs_review')
