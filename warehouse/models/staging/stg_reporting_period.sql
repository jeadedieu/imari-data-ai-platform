select period_start, period_end, due_date
from {{ source('raw', 'returns_reporting_period') }}
