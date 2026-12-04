-- One row per supervised institution.
select institution_code, institution_name, institution_type, licensed_on, is_active
from {{ ref('stg_institution') }}
