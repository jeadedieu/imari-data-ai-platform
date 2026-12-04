-- The quality verdict for every current return, from the LATEST data quality run:
--   unchecked     = the latest run did not check this return version (it arrived later, or the
--                   run could not complete a critical rule) -> must not be used
--   rejected      = breaks at least one critical rule -> must not be used
--   needs_review  = passed every critical rule, has warnings
--   certified     = checked, and passed every rule
-- FAIL CLOSED: "no failures found" only means "passed" if the return was actually checked.
with latest as (
    select max(run_id) as run_id from {{ source('meta', 'dq_run') }} where finished_at is not null
),
checked as (
    select submission_id from {{ source('meta', 'dq_run_scope') }}
    where run_id = (select run_id from latest)
),
critical_rule_errors as (   -- a critical rule that errored checked nothing
    select count(*) as n
    from {{ source('meta', 'dq_result') }} res
    join {{ source('meta', 'dq_rule') }} r using (rule_id)
    where res.run_id = (select run_id from latest) and res.error is not null and r.severity = 'critical'
),
issues as (
    select f.record_key ->> 'institution_code'            as institution_code,
           (f.record_key ->> 'period_start')::date         as period_start,
           count(*) filter (where r.severity = 'critical') as critical_failures,
           count(*) filter (where r.severity = 'warning')  as warnings,
           string_agg(f.rule_id, ', ' order by f.rule_id)  as rules_failed
    from {{ source('meta', 'dq_failure') }} f
    join {{ source('meta', 'dq_rule') }} r using (rule_id)
    where f.run_id = (select run_id from latest) and f.record_key ? 'period_start'
    group by 1, 2
)
select
    w.institution_code,
    w.period_start,
    w.submission_id,
    coalesce(i.critical_failures, 0) as critical_failures,
    coalesce(i.warnings, 0)          as warnings,
    i.rules_failed,
    case when c.submission_id is null
              or (select n from critical_rule_errors) > 0 then 'unchecked'
         when coalesce(i.critical_failures, 0) > 0 then 'rejected'
         when coalesce(i.warnings, 0) > 0 then 'needs_review'
         else 'certified' end        as quality_status
from {{ ref('int_returns_wide') }} w
left join checked c using (submission_id)
left join issues i using (institution_code, period_start)
