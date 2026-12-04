-- For each indicator and country: the latest year that has a published value.
select indicator_id, indicator, country_iso3, country_name,
       max(year) filter (where value is not null) as latest_year_with_value,
       max(source_last_updated)                   as source_last_updated
from {{ ref('stg_wb_observation') }}
group by 1, 2, 3, 4
