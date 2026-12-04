select submission_id, item_code, value::numeric(18, 2) as value
from {{ source('raw', 'returns_submission_line') }}
