-- Every return that SHOULD exist: each active institution x each closed period
-- (a period is closed once its due date has passed), and whether it arrived.
select
    i.institution_id,
    i.institution_code,
    p.period_start,
    p.due_date,
    w.submission_id is not null as received
from {{ ref('stg_institution') }} i
cross join {{ ref('stg_reporting_period') }} p
left join {{ ref('int_returns_wide') }} w
    on w.institution_id = i.institution_id and w.period_start = p.period_start
where i.is_active
  and p.due_date < current_date
  and p.period_start >= date_trunc('month', i.licensed_on)
