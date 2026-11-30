-- route_delay_summary's answer for every route, Day type and one-hour window, for
-- the agent's delay snapshot (contracts/agent-delay-snapshot). Built by the same
-- macro as the function's body, never re-derived (M2): the agent quotes exactly
-- what the function would answer. One row per route x day type x hour (~17k).
-- agent_snapshot_hours exists so a unit test can check a small grid.
{%- set hours = var('agent_snapshot_hours', range(24) | list) %}
with grid as (
    select
        row_number() over (order by d.route_display_name, t.day_type, h.hour) as request_id,
        d.route_display_name as route,
        t.day_type,
        h.hour as start_hour,
        h.hour + 1 as end_hour,
        {{ var('sufficient_evidence_min_trips') | int }} as min_trips,
        {{ var('sufficient_evidence_min_service_dates') | int }} as min_service_dates
    from (
        select distinct route_display_name
        from {{ ref('dim_routes') }}
        where route_display_name is not null
    ) d
    cross join (values ('weekday'), ('saturday'), ('sunday')) as t(day_type)
    cross join (values {% for h in hours %}({{ h | int }}){{ ", " if not loop.last }}{% endfor %}) as h(hour)
),
summary as (
{{ route_delay_summary_rows('select * from grid') }}
)
select
    g.route as requested_route,
    s.route_display_name, s.day_type, s.start_hour as hour,
    s.sample_count, s.trip_count, s.service_date_count,
    s.first_service_date, s.last_service_date,
    s.is_sufficient, s.median_delay_seconds, s.p90_delay_seconds, s.late_sample_share
from summary s
join grid g on g.request_id = s.request_id
