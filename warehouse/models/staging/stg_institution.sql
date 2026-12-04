select institution_id, code as institution_code, name as institution_name, institution_type,
       licensed_on, is_active
from {{ source('raw', 'returns_institution') }}
