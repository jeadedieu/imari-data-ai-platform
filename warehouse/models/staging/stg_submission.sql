-- Every version of every submission, with SA-local dates.
select
    s.submission_id,
    s.institution_id,
    i.code                                                           as institution_code,
    s.period_start,
    s.version,
    s.status,
    s.status = 'current'                                             as is_current,
    s.submitted_at,
    (s.submitted_at at time zone '{{ var("local_timezone") }}')::date as submitted_date_local,
    s.submitted_by,
    s.updated_at
from {{ source('raw', 'returns_submission') }} s
join {{ source('raw', 'returns_institution') }} i using (institution_id)
