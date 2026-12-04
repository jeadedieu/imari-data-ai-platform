select item_code, name as item_name, description, category, unit, can_be_negative, is_required
from {{ source('raw', 'returns_report_item') }}
