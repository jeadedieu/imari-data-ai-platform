-- ONE row per institution and period: the CURRENT version of its return, one column
-- per item, plus last month's figures (for change and staleness checks), timing facts
-- and how many items were reported. This is the shape most quality rules check.
with current_sub as (
    select * from {{ ref('stg_submission') }} where is_current
),

first_sub as (   -- timeliness is judged on the FIRST version received
    select institution_id, period_start, min(submitted_at) as first_submitted_at, max(version) as versions
    from {{ ref('stg_submission') }}
    group by 1, 2
),

pivoted as (
    select
        s.submission_id,
        s.institution_id,
        s.institution_code,
        s.period_start,
        count(l.item_code)                                                     as items_reported,
        max(l.value) filter (where l.item_code = 'TOTAL_ASSETS')         as total_assets,
        max(l.value) filter (where l.item_code = 'TOTAL_LOANS')          as total_loans,
        max(l.value) filter (where l.item_code = 'NPL')                  as npl,
        max(l.value) filter (where l.item_code = 'LIQUID_ASSETS')        as liquid_assets,
        max(l.value) filter (where l.item_code = 'TOTAL_DEPOSITS')       as total_deposits,
        max(l.value) filter (where l.item_code = 'TOTAL_LIABILITIES')    as total_liabilities,
        max(l.value) filter (where l.item_code = 'TOTAL_EQUITY')         as total_equity,
        max(l.value) filter (where l.item_code = 'TIER1_CAPITAL')        as tier1_capital,
        max(l.value) filter (where l.item_code = 'RISK_WEIGHTED_ASSETS') as risk_weighted_assets,
        max(l.value) filter (where l.item_code = 'NET_INCOME')           as net_income,
        min(l.value)                                                     as min_value
    from current_sub s
    left join {{ ref('stg_submission_line') }} l using (submission_id)
    group by 1, 2, 3, 4
)

select
    p.*,
    f.first_submitted_at,
    f.versions,
    rp.due_date,
    (f.first_submitted_at at time zone '{{ var("local_timezone") }}')::date - rp.due_date as days_late,
    lag(p.period_start)  over w as prev_period_start,
    lag(p.total_assets)  over w as prev_total_assets,
    lag(p.total_loans)   over w as prev_total_loans,
    lag(p.npl)           over w as prev_npl,
    lag(p.total_deposits) over w as prev_total_deposits,
    lag(p.total_equity)  over w as prev_total_equity,
    lag(p.net_income)    over w as prev_net_income
from pivoted p
join first_sub f using (institution_id, period_start)
join {{ ref('stg_reporting_period') }} rp using (period_start)
window w as (partition by p.institution_id order by p.period_start)
