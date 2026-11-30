-- The Day type of each date the agent may plan a trip for, by the rule
-- fct_trip_delay_sample uses (service_date_overrides first, then day of week), for
-- the agent's delay snapshot. From yesterday to 90 days ahead of the build: a
-- snapshot left unrefreshed for longer stops matching dates, and the agent then
-- reports an error for those legs instead of guessing a Day type.
-- The anchor and the span are vars so a unit test can use a fixed date.
{%- set start = var('agent_snapshot_from', 'current_date()') %}
{%- set days = var('agent_snapshot_days', 90) | int %}
with dates as (
    select cast(date_add({{ start }}, d.offset) as date) as service_date
    from (values {% for n in range(-1, days + 1) %}({{ n }}){{ ", " if not loop.last }}{% endfor %}) as d(offset)
)
select
    s.service_date,
    coalesce(o.day_type, {{ day_of_week_type('s.service_date') }}) as day_type
from dates s
left join {{ ref('service_date_overrides') }} o on o.service_date = s.service_date
