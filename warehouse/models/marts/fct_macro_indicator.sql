-- Annual macroeconomic indicators (World Bank), published values only.
select indicator, indicator_id, country_iso3, country_name, year, value
from {{ ref('stg_wb_observation') }}
where value is not null
