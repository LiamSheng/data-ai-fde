{#
  route_delay_summary: the trusted answer to "how late is route X on day type Y between
  hours A and B" (ADR 0001). It only filters, applies the Sufficient evidence gate and
  aggregates; every measurement rule lives in fct_trip_delay_sample. Deployed after
  dbt build by `dbt run-operation deploy_route_delay_summary`; tested offline by
  `dev/duckdb_check.py function`, which compiles route_delay_summary_ddl() and runs
  its body on DuckDB with literal arguments.
#}

{% macro deploy_route_delay_summary() %}
    {% do run_query(route_delay_summary_ddl()) %}
    {% do log("Deployed " ~ route_delay_summary_name(), info=true) %}
{% endmacro %}

{% macro route_delay_summary_name() -%}
    {%- set fct = ref('fct_trip_delay_sample') -%}
    {{ fct.database }}.{{ fct.schema }}.route_delay_summary
{%- endmacro %}

{% macro route_delay_summary_ddl() -%}
create or replace function {{ route_delay_summary_name() }}(
    route string comment 'Route display name such as 99 or Expo Line, or an alias in route_aliases such as B-Line',
    day_type string comment 'weekday, saturday or sunday',
    start_hour int comment 'First America/Vancouver observation hour, included',
    end_hour int comment 'Observation hour where the window ends, excluded',
    min_trips int default {{ var('sufficient_evidence_min_trips') | int }}
        comment 'Sufficient evidence: distinct trips needed',
    min_service_dates int default {{ var('sufficient_evidence_min_service_dates') | int }}
        comment 'Sufficient evidence: service dates needed'
)
returns table (
    route_display_name string,
    day_type string,
    start_hour int,
    end_hour int,
    sample_count bigint,
    trip_count bigint,
    service_date_count bigint,
    first_service_date date,
    last_service_date date,
    is_sufficient boolean,
    median_delay_seconds int,
    p90_delay_seconds int,
    late_sample_share double
)
comment 'Current delay summary of a route by day type and observation hours; percentiles and late share only with Sufficient evidence'
return
{{ route_delay_summary_query() }}
{%- endmacro %}

{#
  Parameters are named route_delay_summary.<name>: Databricks resolves an unqualified
  name to a column first, and day_type is also a column of the fact.

  [2026-11-30] The body is route_delay_summary_rows() over a one-row request, so the
  function and the agent snapshot (models/gold/agent_route_hour_delay.sql) share one
  definition (M2). Calling the function per row with LATERAL is not an option: on a
  SQL warehouse Photon fails to compile it (PHOTON_EXPR_COMPILATION_FAILED, XX000).
#}
{% macro route_delay_summary_query() -%}
{%- set param = 'route_delay_summary.' -%}
select {{ route_delay_summary_columns() }}
from (
{{ route_delay_summary_rows(
    "select 0 as request_id, " ~ param ~ "route as route, " ~ param ~ "day_type as day_type, "
    ~ param ~ "start_hour as start_hour, " ~ param ~ "end_hour as end_hour, "
    ~ param ~ "min_trips as min_trips, " ~ param ~ "min_service_dates as min_service_dates"
) }}
) as summary
{%- endmacro %}

{% macro route_delay_summary_columns() -%}
route_display_name, day_type, start_hour, end_hour,
    sample_count, trip_count, service_date_count,
    first_service_date, last_service_date,
    is_sufficient, median_delay_seconds, p90_delay_seconds, late_sample_share
{%- endmacro %}

{#
  The route a request's route string names: its display name without leading zeros
  ("099" is "99"), or an alias as written; both ignore case and surrounding spaces.
  `request` must have request_id and route_key (lowered and trimmed).
#}
{% macro route_delay_summary_resolve(request) -%}
    select q.request_id, d.route_id, d.route_display_name
    from {{ request }} q
    join {{ ref('dim_routes') }} d
        on lower(d.route_display_name)
            = coalesce(nullif(trim(LEADING '0' FROM q.route_key), ''), q.route_key)
    union
    select q.request_id, d.route_id, d.route_display_name
    from {{ request }} q
    join {{ ref('route_aliases') }} a on lower(trim(a.alias)) = q.route_key
    join {{ ref('dim_routes') }} d on a.route_id = d.route_id
{%- endmacro %}

{#
  One summary row per request, also for a request whose route matches nothing (a
  null route_display_name) or that has no samples (zero counts). `requests` is a
  query with request_id, route, day_type, start_hour, end_hour, min_trips and
  min_service_dates. It only filters, applies the Sufficient evidence gate and
  aggregates; every measurement rule lives in fct_trip_delay_sample.
#}
{% macro route_delay_summary_rows(requests) -%}
with request as (
    select
        request_id, start_hour, end_hour, min_trips, min_service_dates,
        lower(trim(route)) as route_key,
        lower(trim(day_type)) as day_type
    from ({{ requests }}) as requested
),
routes as (
{{ route_delay_summary_resolve('request') }}
),
samples as (
    select
        q.request_id, s.service_date, s.trip_id, s.current_delay_seconds,
        s.is_suspect_delay, s.is_late
    from request q
    join routes r on r.request_id = q.request_id
    join {{ ref('fct_trip_delay_sample') }} s on s.route_id = r.route_id
    where s.day_type = q.day_type
        and s.observation_hour >= q.start_hour
        and s.observation_hour < q.end_hour
),
-- Aggregated over the samples present, then joined back to every request: a
-- request without samples gets zero counts rather than no row.
evidence as (
    select
        request_id,
        count(*) as sample_count,
        -- A trip is a trip_id on one service date; the same trip_id runs every day.
        count(distinct service_date, trip_id) as trip_count,
        count(distinct service_date) as service_date_count,
        min(service_date) as first_service_date,
        max(service_date) as last_service_date,
        -- Suspect delays count as samples but are never ranked.
        percentile_approx(
            case when not is_suspect_delay then current_delay_seconds end, 0.5
        ) as median_delay_seconds,
        percentile_approx(
            case when not is_suspect_delay then current_delay_seconds end, 0.9
        ) as p90_delay_seconds,
        avg(case when is_late then 1 else 0 end) as late_sample_share
    from samples
    group by request_id
),
names as (
    select
        request_id,
        nullif(array_join(sort_array(collect_set(route_display_name)), ', '), '')
            as route_display_name
    from routes
    group by request_id
),
judged as (
    select
        q.request_id,
        n.route_display_name,
        q.day_type,
        q.start_hour,
        q.end_hour,
        coalesce(e.sample_count, 0) as sample_count,
        coalesce(e.trip_count, 0) as trip_count,
        coalesce(e.service_date_count, 0) as service_date_count,
        e.first_service_date,
        e.last_service_date,
        coalesce(e.trip_count, 0) >= q.min_trips
            and coalesce(e.service_date_count, 0) >= q.min_service_dates as is_sufficient,
        e.median_delay_seconds,
        e.p90_delay_seconds,
        e.late_sample_share
    from request q
    left join evidence e on e.request_id = q.request_id
    left join names n on n.request_id = q.request_id
)
select
    request_id, route_display_name, day_type, start_hour, end_hour,
    sample_count, trip_count, service_date_count,
    first_service_date, last_service_date,
    is_sufficient,
    case when is_sufficient then median_delay_seconds end as median_delay_seconds,
    case when is_sufficient then p90_delay_seconds end as p90_delay_seconds,
    case when is_sufficient then late_sample_share end as late_sample_share
from judged
{%- endmacro %}
