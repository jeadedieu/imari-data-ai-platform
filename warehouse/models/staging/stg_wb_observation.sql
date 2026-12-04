-- World Bank values with our short indicator names and plausibility ranges.
select
    o.indicator_id,
    m.short_name                       as indicator,
    o.country_iso3,
    o.country_name,
    o.year,
    o.value,
    m.valid_min,
    m.valid_max,
    o.source_last_updated
from {{ source('raw', 'wb_observation') }} o
left join {{ ref('wb_indicator_map') }} m using (indicator_id)
