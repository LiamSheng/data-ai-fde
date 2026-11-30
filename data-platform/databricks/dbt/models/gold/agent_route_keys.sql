-- Every string the function resolves to exactly one route, for the agent's delay
-- snapshot: short names as published ("099"), display names, long names and aliases,
-- each put through the function's own resolution (route_delay_summary_resolve), so
-- the agent matches a line exactly as the function would (M2). A key that names
-- several routes (a group alias) is left out: the agent asks about one line.
with candidates as (
    select distinct lower(trim(k)) as route_key
    from (
        select route_short_name as k from {{ ref('dim_routes') }}
        union all
        select route_long_name from {{ ref('dim_routes') }}
        union all
        select route_display_name from {{ ref('dim_routes') }}
        union all
        select alias from {{ ref('route_aliases') }}
    ) keys
    where k is not null and trim(k) != ''
),
request as (
    select route_key as request_id, route_key from candidates
),
resolved as (
{{ route_delay_summary_resolve('request') }}
)
select request_id as route_key, min(route_display_name) as route_display_name
from resolved
group by request_id
having count(distinct route_display_name) = 1
