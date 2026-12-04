-- How many 'current' versions each institution-period has (must be exactly 1).
select institution_code, period_start, count(*) as current_versions
from {{ ref('stg_submission') }}
where is_current
group by 1, 2
