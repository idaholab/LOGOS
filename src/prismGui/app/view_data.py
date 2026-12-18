"""Pure view-data builders: table/CSV rows, label maps, and graph-data shapers."""
from __future__ import annotations

import csv
import io
import math
from itertools import product
from typing import Optional

from prismGui.domain.results import TF_ZERO_TOL, FloatClass, Freshness, RunResultStatus
from prismGui.domain.run_config import EvaluationWeights, ModeSelection
from prismGui.domain.scenario import Scenario
from prismGui.domain.hashing import hash_scenario
from prismGui.domain.serialization import hours_to_datetime, iso_to_hours, parse_project_start
from prismGui.app.edit_model import _dependency_options, _task_options


def _evaluation_weights(
    alpha: float, beta: float, gamma: float, delta: float
) -> Optional[EvaluationWeights]:
    """Assemble the four sidebar fitness-weight inputs into an ``EvaluationWeights``, or ``None``
    when all four equal the engine/dataclass defaults (1.0/0.5/0.3/2.0). Returning ``None`` at the
    defaults keeps a GUI "defaults" run byte-identical to the no-weights path — same run_config_hash,
    same engine fitness — so this control is strictly additive and invisible until a weight is actually
    customized. (The weights are post-hoc COMPARISON weights: they re-score a completed schedule's
    composite fitness, they do NOT change the search.) Pure — a frozen domain dataclass, no ``st``."""
    weights = EvaluationWeights(alpha=alpha, beta=beta, gamma=gamma, delta=delta)
    return None if weights == EvaluationWeights() else weights


# =============================================================================
# rendering (all st.* lives below this line)
# =============================================================================

_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}

def _issue_rows(issues) -> list[dict]:
    rows = [
        {
            "severity": i.severity.value,
            "code": i.code_value,
            "category": i.category.value,
            "entity": f"{i.entity_type or ''}:{i.entity_id or ''}".strip(":"),
            "field": i.field_path or "",
            "message": i.message,
        }
        for i in issues
    ]
    rows.sort(key=lambda r: _SEVERITY_ORDER.get(r["severity"], 9))
    return rows

def _gantt_rows(schedule, start=None) -> list[dict]:
    """One streamlit-free row per scheduled activity for the Gantt: numeric hour-offsets
    plus the float-class / chain metadata that drive bar color and the chain highlight.
    Ordered as the schedule is (start-sorted), so the chart reads top-to-bottom by start.

    With ``start`` (the project-start datetime) each row also carries ``start_clock`` /
    ``end_clock`` wall-clock companions for the two instants (``start`` / ``end``); the
    span fields (``duration`` / ``delay``) stay bare hours. ``start=None`` reproduces the
    historical row shape byte-for-byte (the multi-run Gantt threads ``start`` through)."""
    rows: list[dict] = []
    for a in schedule.activities:
        row = {
            "task": a.task_id,
            "start": a.start_hour,
            "end": a.end_hour,
            "duration": a.duration,
            "delay": a.delay_hours,
            "float_class": a.float_class.value if a.float_class is not None else "",
            "on_chain": bool(a.on_constrained_chain),
            "description": a.description or "",
        }
        if start is not None:
            row["start_clock"] = _fmt_clock(a.start_hour, start)
            row["end_clock"] = _fmt_clock(a.end_hour, start)
        rows.append(row)
    return rows

def _resource_util_rows(util) -> list[dict]:
    """Flatten a ResourceUtilizationDTO (series × intervals) into one streamlit-free row
    per interval for the step chart. A run without a utilization timeline (``util is
    None``) yields ``[]`` — the render helper then shows a caption, not an empty chart."""
    if util is None:
        return []
    return [
        {
            "skill": series.skill_type,
            "start_hour": iv.start_hour,
            "end_hour": iv.end_hour,
            "demand": iv.demand,
            "available": iv.available,
        }
        for series in util.series
        for iv in series.intervals
    ]

# Gantt bar color by float class (the old Altair chart auto-colored the categories; Plotly
# needs the mapping stated). Keys are FloatClass.value; unknown/empty falls back to grey.
_FLOAT_CLASS_COLORS = {
    "critical": "#e74c3c",
    "zero_float": "#f39c12",
    "positive_float": "#2ecc71",
    "": "#7f8c8d",
}

def _step_series(rows: list[dict]) -> tuple[list, list, list]:
    """Interval rows -> (x, demand, available) points for a step (``line_shape='hv'``) plot:
    one point per interval start (the level held until the next start) plus a closing point
    at the last interval's end, reproducing the former Altair ``step-after`` area."""
    rows = sorted(rows, key=lambda r: r["start_hour"])
    xs, dem, avail = [], [], []
    for r in rows:
        xs.append(r["start_hour"])
        dem.append(r["demand"])
        avail.append(r["available"])
    if rows:
        xs.append(rows[-1]["end_hour"])
        dem.append(rows[-1]["demand"])
        avail.append(rows[-1]["available"])
    return xs, dem, avail

# -----------------------------------------------------------------------------
# Wall-clock / calendar surfacing (shared, streamlit-free). The engine, hashing,
# provenance and every analyst diagnostic speak "hours since project start"; these
# builders ADD a human-facing calendar reading ALONGSIDE the hours (never replacing
# them) for the outage manager, anchored at the project ``start`` (a tz-aware UTC
# datetime; ``outage.start_date`` is date-only, so hour 0 is midnight). ``start`` may
# be ``None`` (a payload we could not time-anchor) — every builder degrades to empty so
# the caller keeps its numeric rendering. See ``hours_to_datetime`` in serialization.
# -----------------------------------------------------------------------------

# Day-stripe / night-shade fills for the time charts: subtle so the calendar rhythm
# reads WITHOUT competing with the bars/step lines drawn on top (all bands sit below).
# _DAY_BAND_FILL is (even-day, odd-day); even is fully transparent so only alternate
# days carry a wash. Night is a muted slate matching the "#7f8c8d" reference-line grey.
_DAY_BAND_FILL = ("rgba(0,0,0,0.00)", "rgba(0,0,0,0.035)")
_NIGHT_BAND_FILL = "rgba(52,73,94,0.06)"

# Ascending "nice" strides for date ticks: whole-day multiples for a multi-day horizon
# (managers read day boundaries), sub-day hours for a short one. The first stride whose
# tick count fits ``max_ticks`` wins, so a long horizon thins to a readable handful.
_DATE_TICK_DAY_STEPS = (1, 2, 3, 5, 7, 10, 14, 21, 30, 60, 90)
_DATE_TICK_SUBDAY_STEPS = (1, 2, 3, 6, 12)

def _fmt_clock(hours, start) -> str:
    """One hour-offset as a wall-clock ``"YYYY-MM-DD HH:MM"`` string (naive plant-local,
    UTC-anchored — the schema carries no timezone). ``""`` when either input is ``None``
    (an unscheduled value or a payload without an anchor), so a caller can drop it into a
    caption/table cell unconditionally. Companion to the hours, never a replacement."""
    if hours is None or start is None:
        return ""
    return hours_to_datetime(hours, start).strftime("%Y-%m-%d %H:%M")

def _date_ticks(start, min_h, max_h, max_ticks: int = 12) -> dict:
    """Wall-clock tick labels for a numeric "hours since project start" axis — the house
    convention (``_graph_layout``) keeps x in real hours and labels it via
    ``tickmode="array"``, so this returns ``{"vals": [hours], "text": [str]}`` for exactly
    that, never a Plotly date axis. A span of two days or more gets day-aligned ticks at
    calendar midnights labelled ``MM-DD``; a shorter span gets sub-day ticks labelled
    ``MM-DD HH:MM``. Ticks thin to ``<= max_ticks``. Degenerate/empty span or no anchor ->
    empty, and the caller keeps its bare-hours axis."""
    if start is None or min_h is None or max_h is None or max_h <= min_h:
        return {"vals": [], "text": []}
    span = max_h - min_h
    # Hours from hour 0 to the first wall-clock midnight (0 when start is midnight, the
    # date-only norm; the offset handles a datetime start defensively).
    hod = start.hour + start.minute / 60.0 + start.second / 3600.0 + start.microsecond / 3.6e9
    first_midnight = (-hod) % 24.0
    if span >= 48.0:
        k0 = math.ceil((min_h - first_midnight) / 24.0)
        mids, h = [], first_midnight + k0 * 24.0
        while h <= max_h + 1e-9:
            if h >= min_h - 1e-9:
                mids.append(h)
            h += 24.0
        step = next((s for s in _DATE_TICK_DAY_STEPS if len(mids[::s]) <= max_ticks),
                    _DATE_TICK_DAY_STEPS[-1])
        vals, fmt = mids[::step], "%m-%d"
    else:
        step = next((s for s in _DATE_TICK_SUBDAY_STEPS if int(span // s) + 1 <= max_ticks),
                    _DATE_TICK_SUBDAY_STEPS[-1])
        first = math.ceil(min_h / step) * step
        vals, h = [], float(first)
        while h <= max_h + 1e-9:
            vals.append(h)
            h += step
        fmt = "%m-%d %H:%M"
    return {"vals": vals, "text": [hours_to_datetime(v, start).strftime(fmt) for v in vals]}

def _day_bands(start, min_h, max_h, working_hours_per_day, shift_start_hour=None) -> list[dict]:
    """Calendar-day (and, when the plant is not 24 h, day/night shift) bands for a time
    chart, as ``[{"x0","x1","kind"}]`` in HOURS. ``kind`` is ``"day_even"``/``"day_odd"``
    for the alternating calendar-day stripes (parity keyed off the date, so it stays stable
    as the window pans) plus ``"night"`` for the off-shift complement when
    ``working_hours_per_day < 24`` (the shift is ``[shift_start_hour, +working_hours_per_day)``
    each day; ``shift_start_hour`` defaults to 0). ``working_hours_per_day >= 24`` (the
    continuous-ops default) yields day stripes only. No anchor / degenerate span -> ``[]``."""
    if start is None or min_h is None or max_h is None or max_h <= min_h:
        return []
    hod = start.hour + start.minute / 60.0 + start.second / 3600.0 + start.microsecond / 3.6e9
    first_midnight = (-hod) % 24.0
    bands: list[dict] = []
    # Alternating calendar-day stripes, clipped to [min_h, max_h].
    k = math.floor((min_h - first_midnight) / 24.0)
    while first_midnight + k * 24.0 < max_h:
        day_start = first_midnight + k * 24.0
        x0, x1 = max(day_start, min_h), min(day_start + 24.0, max_h)
        if x1 > x0:
            parity = hours_to_datetime(day_start, start).date().toordinal() % 2
            bands.append({"x0": x0, "x1": x1,
                          "kind": "day_even" if parity == 0 else "day_odd"})
        k += 1
    # Night = the off-shift complement of the working intervals, as CONTINUOUS blocks that
    # cross midnight (e.g. a 06:00 12 h shift leaves one night 18:00->06:00 next day).
    if working_hours_per_day < 24.0:
        shift0 = shift_start_hour or 0.0
        works, kk = [], math.floor((min_h - first_midnight) / 24.0) - 1
        while first_midnight + kk * 24.0 < max_h + 24.0:
            ws = first_midnight + kk * 24.0 + shift0
            works.append((ws, ws + working_hours_per_day))
            kk += 1
        cursor = min_h
        for ws, we in works:
            if ws > cursor:
                nx1 = min(ws, max_h)
                if nx1 > cursor:
                    bands.append({"x0": cursor, "x1": nx1, "kind": "night"})
            cursor = max(cursor, min(we, max_h))
            if cursor >= max_h:
                break
        if cursor < max_h:
            bands.append({"x0": cursor, "x1": max_h, "kind": "night"})
    return bands

# -----------------------------------------------------------------------------
# Project-page SUPPLY series (input side): renewable-pool availability and
# consumable cumulative supply over time. These read the raw INPUT payload
# (baseline + any materialized overlay) — never a RunResult — so they carry NO
# usage/demand. Demand-vs-capacity and inventory drawdown are OUTPUT and live in
# the Results resource-utilization chart (``_resource_util_rows``). Pure: no st.
# -----------------------------------------------------------------------------

def _supply_horizon(payload: dict, start) -> float:
    """Right edge (hours from project start) for the supply plots: the latest availability-window
    end and the latest consumable restock delivery, or 0.0 when the plan carries neither. Lets a
    restock-free consumable (a flat supply line) and every series share one x-axis extent."""
    hours = [0.0]
    for pool in payload.get("resources") or []:
        for p in pool.get("availability_periods") or []:
            if p.get("end_date") is not None:
                hours.append(iso_to_hours(p["end_date"], start))
    for c in payload.get("consumables") or []:
        for r in c.get("restocks") or []:
            if r.get("delivery_hour") is not None:
                hours.append(float(r["delivery_hour"]))
    return max(hours)

def _resource_supply_series(payload: dict) -> list[dict]:
    """Renewable-pool AVAILABILITY over time — the plan INPUT, before any run. One series per
    ``resources[]`` pool, each ``{skill_type, hours, counts}`` shaped for a step (``line_shape='hv'``)
    plot in "hours since project start". The level over any interval is the SUM of the
    ``available_count`` of the availability periods covering it, so disjoint windows read as their
    own count, a gap between windows sits at 0, and a rare overlap reads as the combined crew. This
    is SUPPLY only — demand/consumption is output and lives on the Results page.

    Returns ``[]`` when the plan defines no pools (or cannot be time-anchored); the render helper
    then shows a caption rather than an empty chart. Pure — no ``st``."""
    resources = payload.get("resources") or []
    if not resources:
        return []
    raw_start = (payload.get("outage") or {}).get("start_date")
    if raw_start is None:
        return []
    start = parse_project_start(raw_start)
    series: list[dict] = []
    for pool in resources:
        ivs = []
        for p in pool.get("availability_periods") or []:
            if p.get("start_date") is None or p.get("end_date") is None:
                continue
            if p.get("available_count") is None:
                continue
            s = iso_to_hours(p["start_date"], start)
            e = iso_to_hours(p["end_date"], start)
            if e > s:
                ivs.append((s, e, float(p["available_count"])))
        if not ivs:
            continue
        bounds = sorted({b for s, e, _ in ivs for b in (s, e)})
        hours, counts = [], []
        for i in range(len(bounds) - 1):
            b0, b1 = bounds[i], bounds[i + 1]
            counts.append(sum(c for s, e, c in ivs if s <= b0 and e >= b1))
            hours.append(b0)
        hours.append(bounds[-1])              # close the final step flat at its window end
        counts.append(counts[-1])
        series.append({"skill_type": pool.get("skill_type", ""), "hours": hours, "counts": counts})
    return series

def _consumable_supply_series(payload: dict) -> list[dict]:
    """Non-renewable (consumable) CUMULATIVE SUPPLY over time — the plan INPUT. One series per
    ``consumables[]`` item, each ``{item_id, hours, quantities}`` shaped for a step
    (``line_shape='hv'``) curve that starts at ``total_quantity`` on hour 0 and steps UP by each
    restock's ``quantity`` at its ``delivery_hour`` (hours from start, not a date). Every series is
    extended flat to the shared ``_supply_horizon`` so a restock-free item still draws a line.
    SUPPLY only — drawdown from task demand is output (Results). Pure — no ``st``.

    Returns ``[]`` when the plan defines no consumables (or cannot be time-anchored)."""
    consumables = payload.get("consumables") or []
    if not consumables:
        return []
    raw_start = (payload.get("outage") or {}).get("start_date")
    if raw_start is None:
        return []
    start = parse_project_start(raw_start)
    horizon = _supply_horizon(payload, start)
    series: list[dict] = []
    for c in consumables:
        total = c.get("total_quantity")
        if total is None:
            continue
        restocks = sorted(
            (r for r in (c.get("restocks") or [])
             if r.get("delivery_hour") is not None and r.get("quantity") is not None),
            key=lambda r: float(r["delivery_hour"]))
        hours, quantities = [0.0], [float(total)]
        running = float(total)
        for r in restocks:
            running += float(r["quantity"])
            hours.append(float(r["delivery_hour"]))
            quantities.append(running)
        if horizon > hours[-1]:               # extend the final level flat to the shared right edge
            hours.append(horizon)
            quantities.append(running)
        series.append({"item_id": c.get("item_id", ""), "hours": hours, "quantities": quantities})
    return series

def _schedule_csv(schedule, start=None) -> str:
    """The full schedule as CSV text (stdlib ``csv``), including the columns the on-screen
    table omits: ``tf_actual_hours``, ``wbs_group``, and the resolved ``actual_resources``
    serialized as ``MECHANIC:2;HP_TECH:1``. Streamlit-free — returns a string; the download
    button is the render helper.

    When ``start`` (the project-start datetime) is given, ``start`` / ``end`` wall-clock
    columns are inserted beside the hour offsets — additive only, so the default
    ``start=None`` call is byte-for-byte the historical CSV."""
    header = [
        "task_id", "start_hour", "end_hour", "duration", "delay_hours",
        "float_class", "on_constrained_chain", "tf_actual_hours", "wbs_group",
        "actual_resources", "description",
    ]
    if start is not None:
        header = header[:2] + ["start"] + header[2:3] + ["end"] + header[3:]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for a in schedule.activities:
        resources = ";".join(f"{r.skill_type}:{r.crew_count}" for r in a.actual_resources)
        row = [
            a.task_id, a.start_hour, a.end_hour, a.duration, a.delay_hours,
            a.float_class.value if a.float_class is not None else "",
            a.on_constrained_chain,
            "" if a.tf_actual_hours is None else a.tf_actual_hours,
            a.wbs_group or "",
            resources,
            a.description or "",
        ]
        if start is not None:
            row = row[:2] + [_fmt_clock(a.start_hour, start)] + row[2:3] \
                + [_fmt_clock(a.end_hour, start)] + row[3:]
        writer.writerow(row)
    return buf.getvalue()

_DISPOSITION_INDICATOR_LABELS = (
    ("input_valid", "Input valid"),
    ("schedule_complete", "Schedule complete"),
    ("hard_feasible", "Hard-constraint feasible"),
    ("has_unscheduled_tasks", "Has unscheduled tasks"),
    ("has_window_violations", "Has window violations"),
    ("audit_passed", "Audit passed"),
)

def _disposition_rows(disposition) -> list[dict]:
    """The 6 tri-state disposition indicators as streamlit-free rows ``{indicator, state}``
    (state == ``Tri.value``), in a stable display order."""
    ind = disposition.indicators
    return [
        {"indicator": label, "state": getattr(ind, attr).value}
        for attr, label in _DISPOSITION_INDICATOR_LABELS
    ]

_FRESHNESS_LABEL = {
    Freshness.CURRENT: "🟢 current",
    Freshness.STALE: "🔴 stale (inputs changed since this run)",
    Freshness.DIFFERENT_CONFIG: "🟠 different config than selected",
}

_FRESHNESS_REASON_LABEL = {
    "baseline_changed": "baseline plan changed since this run",
    "scenario_changed": "scenario changed since this run",
    "config_differs": "run config differs from the one now selected",
}

_PROVENANCE_FIELD_LABELS = (
    ("baseline_snapshot_hash", "Baseline snapshot"),
    ("effective_plan_hash", "Effective plan"),
    ("run_config_hash", "Run config"),
    ("schema_version", "Schema version"),
    ("canonicalization_version", "Canonicalization version"),
    ("app_version", "App version"),
    ("prism_version", "PRISM version"),
    ("run_id", "Run id"),
    ("timestamp", "Timestamp"),
    ("scenario_delta_hash", "Scenario delta"),
)

def _provenance_rows(provenance) -> list[dict]:
    """The 10 provenance fields as streamlit-free ``{field, value}`` rows in declaration
    order. The timestamp is rendered ISO-8601; a ``None`` scenario delta (no scenario
    applied) shows as an empty string, never the literal ``None``. A replan run appends an
    11th "As-of hour" row (the checkpoint T it rescheduled from); a normal run has no
    checkpoint, so it keeps its 10 rows."""
    rows: list[dict] = []
    for attr, label in _PROVENANCE_FIELD_LABELS:
        value = getattr(provenance, attr)
        if attr == "timestamp":
            value = value.isoformat()
        elif value is None:
            value = ""
        rows.append({"field": label, "value": str(value)})
    checkpoint = getattr(provenance, "checkpoint_hour", None)
    if checkpoint is not None:
        rows.append({"field": "As-of hour", "value": f"{checkpoint:g} h"})
    return rows

def _scenario_hash_labels(scenarios) -> dict[str, str]:
    """``{hash_scenario(s): s.name or s.scenario_id}`` for the live session scenarios — the
    forward-hash map used to resolve a run's ``provenance.scenario_delta_hash`` back to a human
    label. Resolution is FORWARD (the direction ``services.current_freshness`` already uses): a
    provenance hash cannot be decoded, because the canonical scenario payload deliberately omits the
    id/name, so we re-hash the live scenarios and match. Pure — hashing is stdlib SHA-256, no ``st``."""
    return {hash_scenario(s): (s.name or s.scenario_id) for s in scenarios}

def _comparison_rows(results, scenario_labels, freshness_by_run, start=None) -> list[dict]:
    """One streamlit-free row per run for the side-by-side comparison table, in the given order —
    ``{run_id, scenario, status, makespan_hours, cpm_lower_bound_hours, optimism_gap_hours, fitness,
    disposition, freshness}``. The ``scenario`` label resolves ``provenance.scenario_delta_hash``
    against ``scenario_labels`` (``None`` → ``"Baseline"``; unmatched → ``"scenario <8-char prefix>"``,
    i.e. that scenario was edited/removed since the run). Schedule metrics are ``None`` for a run with
    no schedule (FAILED/CANCELLED — the ``status`` column explains the blanks, per the "no data → None
    cell" convention); ``fitness`` is ``None`` unless a ``FitnessDTO`` rides ``diagnostics``. The
    ``freshness`` cell maps ``freshness_by_run[run_id]`` (a ``{run_id: Freshness}`` map the caller
    computes via ``services`` — kept out of this module so it stays ``st``/``services``-free) through
    ``_FRESHNESS_LABEL``, empty string when a run is absent from the map.

    ``start`` (the project-start datetime) adds a ``makespan_finish`` companion column next to
    ``makespan_hours`` and a ``cpm_floor_finish`` next to ``cpm_lower_bound_hours`` — both are finish
    INSTANTS (finish measured from hour 0 → a projected-finish date), ``""`` for a run with no
    schedule; the optimism-gap SPAN stays bare hours. ``start=None`` reproduces the historical
    columns byte-for-byte. Pure — no ``st``."""
    rows: list[dict] = []
    for r in results:
        h = r.provenance.scenario_delta_hash
        scenario = "Baseline" if h is None else scenario_labels.get(h, f"scenario {h[:8]}")
        sched = r.schedule
        fitness = None
        if r.diagnostics is not None and r.diagnostics.fitness is not None:
            fitness = r.diagnostics.fitness.composite
        row = {
            "run_id": r.run_id,
            "scenario": scenario,
            "status": r.status.value,
            "makespan_hours": None if sched is None else sched.makespan_hours,
        }
        if start is not None:
            row["makespan_finish"] = "" if sched is None else _fmt_clock(sched.makespan_hours, start)
        row["cpm_lower_bound_hours"] = None if sched is None else sched.cpm_lower_bound_hours
        if start is not None:
            row["cpm_floor_finish"] = "" if sched is None else _fmt_clock(sched.cpm_lower_bound_hours, start)
        row["optimism_gap_hours"] = None if sched is None else sched.optimism_gap_hours
        row["fitness"] = fitness
        row["disposition"] = r.disposition.overall.value if r.disposition is not None else None
        row["freshness"] = _FRESHNESS_LABEL.get(freshness_by_run.get(r.run_id), "")
        rows.append(row)
    return rows

def _augmentation_candidates(util) -> list[dict]:
    """One row per resource pool from a ``ResourceUtilizationDTO``, ranked bottleneck-first, to guide
    a resource-augmentation what-if — ``{skill_type, current_count, saturated_hours, peak_shortfall,
    time_varying}``. ``current_count`` is the pool's availability over the interval covering hour 0
    (the whole-outage bump's baseline); ``saturated_hours`` sums the interval lengths where
    the pool is tight **with real demand** (``demand > 0 and demand >= available`` — so an idle
    ``0``-of-``0`` pool is never mistaken for a bottleneck, the trap the example_10 smoke exposed) and
    ``peak_shortfall`` is the largest ``demand - available`` (0 when never over-subscribed) — an
    aggregate/heuristic pressure signal (kin to ``_saturated_skills``), NOT the
    authoritative per-task binding resource. ``time_varying`` flags a pool whose availability changes
    across intervals (a from-hour-0 bump flattens it to one count). Sorted by ``(saturated_hours,
    peak_shortfall, skill_type)`` so the tightest pool leads (the selectbox default). ``util is None``
    (or a pool with no intervals) contributes nothing → ``[]``. Pure — no ``st``."""
    if util is None:
        return []
    rows: list[dict] = []
    for series in util.series:
        intervals = series.intervals
        if not intervals:
            continue
        covering = next((iv for iv in intervals if iv.start_hour <= 0 < iv.end_hour), intervals[0])
        saturated_hours = sum(
            iv.end_hour - iv.start_hour for iv in intervals
            if iv.demand > 0 and iv.demand >= iv.available)
        peak_shortfall = max(0, max(iv.demand - iv.available for iv in intervals))
        rows.append({
            "skill_type": series.skill_type,
            "current_count": covering.available,
            "saturated_hours": saturated_hours,
            "peak_shortfall": peak_shortfall,
            "time_varying": len({iv.available for iv in intervals}) > 1,
        })
    rows.sort(key=lambda r: (-r["saturated_hours"], -r["peak_shortfall"], r["skill_type"]))
    return rows

_CLOCK_METRICS = {"makespan_hours"}  # augmentation-delta rows whose before/after are datable finish instants

def _augmentation_delta(before, after, start=None) -> list[dict]:
    """Before/after rows for a resource-augmentation what-if — one dict per headline metric
    ``{metric, before, after, delta, pct}`` with ``delta = after - before`` and ``pct = delta /
    before`` (``None`` when ``before`` is missing or zero). Reads ``makespan_hours`` and
    ``optimism_gap_hours`` off each run's ``schedule`` and the composite off ``diagnostics.fitness``;
    a missing schedule/fitness (a FAILED side, a bare ``DiagnosticsDTO``) yields ``None`` cells rather
    than raising (the "no data → None cell" convention). ``cpm_lower_bound_hours`` is omitted — it is
    logical and unchanged by resources.

    ``start`` (the project-start datetime) adds ``before_finish`` / ``after_finish`` companion cells
    to the ``makespan_hours`` row ONLY — that metric's before/after are finish INSTANTS (→ a
    projected-finish date); the optimism-gap SPAN and the unitless fitness composite get ``""`` there.
    ``start=None`` reproduces the historical rows byte-for-byte. Pure — takes two ``RunResult`` DTOs,
    no ``st``/``services``."""
    def _sched(run, attr):
        s = run.schedule
        return None if s is None else getattr(s, attr)

    def _fitness(run):
        d = run.diagnostics
        return d.fitness.composite if (d is not None and d.fitness is not None) else None

    specs = (
        ("makespan_hours", _sched(before, "makespan_hours"), _sched(after, "makespan_hours")),
        ("optimism_gap_hours", _sched(before, "optimism_gap_hours"), _sched(after, "optimism_gap_hours")),
        ("fitness_composite", _fitness(before), _fitness(after)),
    )
    rows: list[dict] = []
    for metric, b, a in specs:
        numeric = isinstance(b, (int, float)) and isinstance(a, (int, float))
        delta = (a - b) if numeric else None
        pct = (delta / b) if (numeric and b) else None
        row = {"metric": metric, "before": b, "after": a, "delta": delta, "pct": pct}
        if start is not None:
            datable = metric in _CLOCK_METRICS
            row["before_finish"] = _fmt_clock(b, start) if datable else ""
            row["after_finish"] = _fmt_clock(a, start) if datable else ""
        rows.append(row)
    return rows

def _sweep_rows(results, label_by_run, freshness_by_run, label_key="priority_rule", start=None) -> list[dict]:
    """Leaderboard rows for a config sweep (Phase-4.3) — one dict per swept run, ranked
    shortest-makespan-first, ``{<label_key>, status, makespan_hours, optimism_gap_hours, fitness,
    delta_vs_best, freshness}``. The sweep varies ONE ``RunConfig`` axis (priority rule / SGS variant /
    seed) across otherwise-identical BASELINE runs; the swept value is NOT recoverable from the stored
    ``RunResult`` (provenance keeps only the one-way ``run_config_hash``), so the caller tracks
    ``{run_id: label}`` at sweep time and passes it as ``label_by_run``, naming the label column via
    ``label_key`` (``"priority_rule"`` / ``"sgs"`` / ``"seed"``; default preserves the priority-rule
    shape); a run absent from that map labels ``""``. Labels are always strings (seed → ``str(seed)``) so
    the tiebreak stays type-homogeneous. ``delta_vs_best`` is ``makespan_hours - best`` where ``best`` is
    the smallest makespan among runs that have one (``0`` for the winner, ``None`` when this run — or every
    run — has no makespan). ``fitness`` is the composite when a ``FitnessDTO`` is present else ``None``;
    ``freshness`` maps the supplied ``{run_id: Freshness}`` through ``_FRESHNESS_LABEL`` (the SAME dict 4.1
    uses; missing → ``""``). Sorted so completed/with-a-makespan runs lead in ascending makespan and any
    FAILED runs sink to the bottom (label tiebreak). ``results == []`` → ``[]``.

    ``start`` (the project-start datetime) adds a ``makespan_finish`` companion column next to
    ``makespan_hours`` — a finish INSTANT (→ a projected-finish date), ``""`` for a run with no
    makespan; the optimism-gap and delta-vs-best SPANS stay bare hours and the sort keys are
    unaffected. ``start=None`` reproduces the historical columns byte-for-byte. Pure — takes DTOs +
    the two maps, no ``st``/``services``."""
    makespans = [r.schedule.makespan_hours for r in results
                 if r.schedule is not None and r.schedule.makespan_hours is not None]
    best = min(makespans) if makespans else None
    rows: list[dict] = []
    for r in results:
        sched = r.schedule
        makespan = None if sched is None else sched.makespan_hours
        fitness = (r.diagnostics.fitness.composite
                   if (r.diagnostics is not None and r.diagnostics.fitness is not None) else None)
        delta_vs_best = (makespan - best) if (makespan is not None and best is not None) else None
        row = {
            label_key: label_by_run.get(r.run_id, ""),
            "status": r.status.value,
            "makespan_hours": makespan,
        }
        if start is not None:
            row["makespan_finish"] = "" if makespan is None else _fmt_clock(makespan, start)
        row["optimism_gap_hours"] = None if sched is None else sched.optimism_gap_hours
        row["fitness"] = fitness
        row["delta_vs_best"] = delta_vs_best
        row["freshness"] = _FRESHNESS_LABEL.get(freshness_by_run.get(r.run_id), "")
        rows.append(row)
    rows.sort(key=lambda row: (row["makespan_hours"] is None,
                               row["makespan_hours"] if row["makespan_hours"] is not None else 0.0,
                               row[label_key]))
    return rows

def _makespan_bar_rows(labeled_results, start=None) -> list[dict]:
    """Streamlit-free rows for the overlaid makespan bar chart shared by the three Phase-4
    orchestration views (Compare runs / Augment resources / Sweep) — one dict per labeled run, in the
    given order, ``{label, status, cpm_lower_bound_hours, optimism_gap_hours, makespan_hours,
    is_best}``. ``labeled_results`` is a list of ``(label, RunResult)`` pairs; the caller supplies the
    label (a run/scenario name, a swept value) since it is not recoverable from the run itself. The
    three schedule metrics are read straight off ``r.schedule`` so the bar's CPM-floor + optimism-gap
    segments always sum to its makespan (``cpm_lower_bound_hours + optimism_gap_hours ==
    makespan_hours``); a run with no schedule (FAILED/CANCELLED) yields ``None`` for all three (the
    render helper drops it from the bars). ``is_best`` is ``True`` for every run whose makespan equals
    the smallest makespan among runs that have one (ties → multiple ``True``; all ``False`` when no run
    completed).

    ``start`` (the project-start datetime) adds ``makespan_clock`` and ``cpm_lower_bound_clock``
    companion fields (finish INSTANTS → projected-finish dates), ``""`` for a run with no schedule; the
    optimism-gap SPAN stays bare hours. ``start=None`` reproduces the historical rows byte-for-byte.
    Pure — takes DTOs, no ``st``/Plotly."""
    makespans = [r.schedule.makespan_hours for _label, r in labeled_results
                 if r.schedule is not None and r.schedule.makespan_hours is not None]
    best = min(makespans) if makespans else None
    rows: list[dict] = []
    for label, r in labeled_results:
        sched = r.schedule
        makespan = None if sched is None else sched.makespan_hours
        row = {
            "label": label,
            "status": r.status.value,
            "cpm_lower_bound_hours": None if sched is None else sched.cpm_lower_bound_hours,
            "optimism_gap_hours": None if sched is None else sched.optimism_gap_hours,
            "makespan_hours": makespan,
            "is_best": makespan is not None and best is not None and makespan == best,
        }
        if start is not None:
            row["makespan_clock"] = "" if sched is None else _fmt_clock(makespan, start)
            row["cpm_lower_bound_clock"] = "" if sched is None else _fmt_clock(sched.cpm_lower_bound_hours, start)
        rows.append(row)
    return rows

def _multi_gantt_rows(labeled_results, start=None) -> list[dict]:
    """Streamlit-free rows for the aligned multi-run Gantt (Compare runs / Augment resources) — the
    per-activity ``_gantt_rows`` of each run's schedule, each tagged with the caller-supplied
    ``run_label`` and concatenated in the given run order: ``{run_label, task, start, end, duration,
    delay, float_class, on_chain, description}``. ``labeled_results`` is a list of ``(label,
    RunResult)`` pairs. Because every run's time fields are hour-offsets from project start (0), the
    rows share one numeric x-axis with no alignment transform — the render helper facets one subplot
    per run over that shared axis. A run with no schedule (FAILED/CANCELLED) contributes zero rows (the
    render helper names it instead); within a run the rows stay start-sorted (inherited from
    ``_gantt_rows``).

    ``start`` (the project-start datetime) is threaded straight into ``_gantt_rows`` so each row
    carries ``start_clock`` / ``end_clock`` companions for the wall-clock hover; ``start=None`` keeps
    the historical hours-only rows. Pure — delegates to ``_gantt_rows``, no ``st``/Plotly."""
    rows: list[dict] = []
    for label, r in labeled_results:
        if r.schedule is None:
            continue
        for g in _gantt_rows(r.schedule, start):
            rows.append({"run_label": label, **g})
    return rows

def _mode_sweep_variants(mode_options, selected_task_ids, base_selections=(), cap=None) -> dict:
    """Streamlit-free enumeration for the Phase-4.3 **mode** sweep axis: the cartesian product of each
    SELECTED multi-mode task's modes, as ready-to-run ``RunConfig.mode_selections`` inputs.

    ``mode_options`` is the ``_mode_options(payload)`` shape — one row per task with >1 mode,
    ``{"task_id", "modes":[{"mode_name","duration"}, ...]}``. ``selected_task_ids`` names which of those
    tasks to VARY (order preserved; an id absent from ``mode_options`` is skipped defensively).
    ``base_selections`` is the current picks (a ``tuple[ModeSelection, ...]``): every UNSELECTED
    multi-mode task keeps its base pick while the swept tasks are overridden per combination, so a
    variant's selection is the FULL merged set — a swept run never silently reverts an unselected task
    to its default mode. Base picks are filtered to tasks still in ``mode_options`` so a stale pick can
    neither ride into a run nor trip ``INVALID_MODE``.

    Returns ``{"variants", "total", "capped", "base_label"}``:
      - ``variants``: ``list[(label, tuple[ModeSelection, ...])]`` — the label names only the swept
        tasks (e.g. ``"C104=crash, C105=fast"``) so it stays short/comparable; the tuple is the full
        merged selection. Empty when capped.
      - ``total``: the product size BEFORE the cap (an empty selection → the empty product → ``1``).
      - ``capped``: ``True`` when ``cap is not None and total > cap`` — the caller then refuses to run
        (``variants`` is empty), never truncates.
      - ``base_label``: the label of the combination equal to the current picks (each swept task at its
        base pick, or its FIRST mode when unset) — always one of the variant labels, so the leaderboard's
        winner banner can compare against it.

    The run-config hash folds selections as ``{task_id: mode_name}``, so each distinct combination is a
    distinct verified run with no new validation surface. Pure — ``itertools`` + the ``ModeSelection``
    domain record only, no ``st``."""
    modes_by_task = {row["task_id"]: [m["mode_name"] for m in row["modes"]] for row in mode_options}
    swept = [t for t in selected_task_ids if t in modes_by_task]
    base = {ms.task_id: ms.mode_name for ms in base_selections if ms.task_id in modes_by_task}

    total = 1
    for t in swept:
        total *= len(modes_by_task[t])
    if cap is not None and total > cap:
        return {"variants": [], "total": total, "capped": True, "base_label": ""}

    def _label(pairs) -> str:
        return ", ".join(f"{t}={m}" for t, m in pairs)

    variants: list = []
    for combo in product(*[modes_by_task[t] for t in swept]):
        pairs = list(zip(swept, combo))
        merged = dict(base)
        merged.update(dict(pairs))
        selection = tuple(ModeSelection(task_id=t, mode_name=m) for t, m in merged.items())
        variants.append((_label(pairs), selection))

    base_label = _label([(t, base.get(t, modes_by_task[t][0])) for t in swept])
    return {"variants": variants, "total": total, "capped": False, "base_label": base_label}

def _data_viewer_rows(tasks: list[dict]) -> list[dict]:
    """One streamlit-free overview row per activity: scalar fields verbatim, nested/list fields
    summarized to a ``{n}`` / ``[n]`` count so the table stays scannable. Full per-field detail
    is the JSON expander's job (``_render_data_viewer``)."""
    rows: list[dict] = []
    for t in tasks:
        row: dict = {}
        for k, v in t.items():
            if isinstance(v, dict):
                row[k] = f"{{{len(v)}}}"
            elif isinstance(v, list):
                row[k] = f"[{len(v)}]"
            else:
                row[k] = v
        rows.append(row)
    return rows

# =============================================================================
# graph builders (streamlit-free): node/edge/position data for the Graphs tab
# =============================================================================
# Two pictures the analyst can explore before any run, both derived purely from the
# INPUT lineage: the current schedule's activity/dependency DAG (task precedence) and the
# baseline → scenarios relation graph (how each what-if hangs off the baseline). Both
# builders are pure — nodes, edges, AND positions in plain Python (no plotly/networkx, so
# the module still imports without either and group M can unit-test the layout). The two
# ``_render_*_graph`` helpers are the only ``st.*``/Plotly sites.

_BASELINE_NODE_ID = "__baseline__"      # synthetic id for the baseline node (never a task id)

# The scenario overlay families whose staged deltas make a scenario non-empty — the count
# shown on each relation-graph node (mirrors the Scenario dataclass's optional tuple fields).
_OVERLAY_FIELDS = (
    "duration_overrides", "resource_changes", "equipment_changes", "location_changes",
    "hold_point_release_overrides", "emergent_tasks", "emergent_dependencies",
    "task_suppressions", "dependency_suppressions",
)

def _overlay_count(scenario: Scenario) -> int:
    """How many individual deltas the scenario stages across all overlay families (0 == an
    empty overlay, i.e. a run would use the plain baseline)."""
    return sum(len(getattr(scenario, f) or ()) for f in _OVERLAY_FIELDS)

def _relation_graph_data(baseline, scenarios, current_id: Optional[str]) -> dict:
    """Nodes + edges + positions for the baseline → scenarios relation graph: one central
    baseline node and one node per scenario on a circle around it. Each scenario's edge points
    to its LINEAGE parent — the scenario it was branched from (``derived_from``) when that parent
    is still present, else the baseline (a root scenario, or an orphan whose parent was deleted, so
    no node ever floats disconnected). ``current_id`` (the current-schedule pointer; None == the
    baseline) flags exactly one node ``is_current``. Pure — positions are a manual star, no layout
    library."""
    nodes = [{
        "id": _BASELINE_NODE_ID, "kind": "baseline", "label": baseline.plan_id,
        "is_current": current_id is None, "overlay_count": None, "x": 0.0, "y": 0.0,
    }]
    edges: list[tuple[str, str]] = []
    scenarios = tuple(scenarios)
    present = {s.scenario_id for s in scenarios}
    n = len(scenarios)
    for k, s in enumerate(scenarios):
        angle = 2.0 * math.pi * k / n if n else 0.0
        parent = s.derived_from if s.derived_from in present else None
        nodes.append({
            "id": s.scenario_id, "kind": "scenario", "label": s.name or s.scenario_id,
            "is_current": s.scenario_id == current_id, "overlay_count": _overlay_count(s),
            "derived_from": parent, "x": math.cos(angle), "y": math.sin(angle),
        })
        edges.append((parent if parent is not None else _BASELINE_NODE_ID, s.scenario_id))
    return {"nodes": nodes, "edges": edges}

def _activity_graph_data(raw_tree) -> dict:
    """Nodes + edges + positions for the current schedule's activity/dependency DAG: one node
    per task, one edge per precedence link (reusing ``_dependency_options``, so both successor
    schema forms are handled). Nodes are laid out left→right by longest-path DEPTH (a DAG feel)
    and spread vertically within each depth layer. Edges to/from a non-task id are dropped, and
    a cycle (never in a valid baseline) degrades gracefully — the offending nodes keep depth 0
    and ``has_cycle`` is set — rather than raising. Pure — no plotly/networkx."""
    from collections import deque

    tasks = _task_options(raw_tree)
    ids = [t["task_id"] for t in tasks]
    id_set = set(ids)
    edges = [(d["predecessor"], d["successor"]) for d in _dependency_options(raw_tree)
             if d["predecessor"] in id_set and d["successor"] in id_set]

    # Longest-path depth via a Kahn topological sweep (depth = longest chain of predecessors).
    succs: dict[str, list[str]] = {i: [] for i in ids}
    indeg: dict[str, int] = {i: 0 for i in ids}
    for p, s in edges:
        succs[p].append(s)
        indeg[s] += 1
    depth = {i: 0 for i in ids}
    queue = deque(i for i in ids if indeg[i] == 0)
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        for s in succs[node]:
            depth[s] = max(depth[s], depth[node] + 1)
            indeg[s] -= 1
            if indeg[s] == 0:
                queue.append(s)
    has_cycle = visited < len(ids)

    # Position: x = depth; y spreads the layer's nodes, centered on 0 (document order within).
    layers: dict[int, list[str]] = {}
    for i in ids:
        layers.setdefault(depth[i], []).append(i)
    pos: dict[str, tuple[float, float]] = {}
    for d, layer in layers.items():
        offset = (len(layer) - 1) / 2.0
        for j, i in enumerate(layer):
            pos[i] = (float(d), float(j) - offset)

    dur_by_id = {t["task_id"]: t["duration"] for t in tasks}
    nodes = [{
        "id": i, "label": i, "duration": dur_by_id.get(i), "depth": depth[i],
        "x": pos[i][0], "y": pos[i][1],
    } for i in ids]
    return {"nodes": nodes, "edges": edges, "has_cycle": has_cycle}

def _dag_node_color(float_class) -> str:
    """DAG node fill for a float class — the SAME mapping the Gantt uses (``_FLOAT_CLASS_COLORS``,
    keyed by ``FloatClass.value``), so both views agree: red = constrained-chain critical, orange
    = zero-float, green = positive-float. This reproduces the engine ``_node_color`` RULE via the
    shared ``classify_float`` bucket (not a re-derived tolerance); unknown/None falls back to grey."""
    key = float_class.value if float_class is not None else ""
    return _FLOAT_CLASS_COLORS.get(key, _FLOAT_CLASS_COLORS[""])

def _dag_hover(n: dict) -> str:
    """Hover tooltip for one activity-DAG node. A scheduled (enriched) node gets the run overlay:
    CPM ES/LS/slack — labeled "(CPM)" so they read as project-start-axis values — the scheduled
    start/end, plus the float class + actual total float, and the CPM-critical / constrained flags.
    A structural node (pre-run, or an un-timed/unscheduled task with no DTO) falls back to the
    duration/depth line.

    When ``_activity_graph_enriched`` was given a project start, each DATABLE instant on the node
    (ES/LS/start/end) also carries a wall-clock companion (``es_clock`` / ``ls_clock`` /
    ``start_clock`` / ``end_clock``), rendered here as ``42h (2025-04-09 06:00)`` beside the hours;
    the ``slack`` and ``TF actual`` SPANS stay bare hours. Without those companions every instant
    renders as bare hours exactly as before. Pure — string formatting only."""
    label = n.get("label", n["id"])
    if not n.get("scheduled"):
        return f"{label}<br>duration: {n.get('duration')}h<br>depth: {n.get('depth')}"

    def _h(v) -> str:
        return "—" if v is None else f"{v:g}h"

    def _c(hkey: str, ckey: str) -> str:
        """Hours plus a parenthetical wall-clock date when the enriched builder supplied one."""
        h = _h(n.get(hkey))
        clock = n.get(ckey)
        return f"{h} ({clock})" if clock else h

    lines = [f"<b>{label}</b>"]
    if n.get("description"):
        lines.append(str(n["description"]))
    lines.append(f"ES (CPM): {_c('es_hours', 'es_clock')} · LS (CPM): {_c('ls_hours', 'ls_clock')} · "
                 f"slack: {_h(n.get('cpm_slack_hours'))}")
    lines.append(f"start: {_c('start_hour', 'start_clock')} · end: {_c('end_hour', 'end_clock')}")
    lines.append(f"float: {n.get('float_class') or '—'} · "
                 f"TF actual: {_h(n.get('tf_actual_hours'))}")
    flags = [f for f, on in (("CPM-critical", n.get("cpm_critical")),
                             ("Constrained", n.get("on_constrained_chain"))) if on]
    if flags:
        lines.append(" · ".join(flags))
    return "<br>".join(lines)

def _cpm_path_edges(cpm_critical_path) -> list[tuple[str, str]]:
    """Consecutive (predecessor, successor) pairs along the ordered CPM critical path, so the DAG
    can highlight the path the same way it draws ``contention_edges``. A path of fewer than two
    nodes has no edges. Pure — no filtering to known ids (``_activity_graph_enriched`` guards that
    against synthetic CPM START/END nodes the input topology omits)."""
    path = tuple(cpm_critical_path)
    return [(path[i], path[i + 1]) for i in range(len(path) - 1)]

def _cpm_path_label(cpm_critical_path) -> str:
    """The ordered CPM (logical) critical path as a readable ``A → B → C`` string for the results
    header; an empty path yields ``""`` (the caller then shows nothing). Pure — string join only."""
    return " → ".join(cpm_critical_path)

def _activity_graph_enriched(raw_tree, schedule, layer_by: str = "topo", start=None) -> dict:
    """The activity DAG ENRICHED with a selected run's analytics: the same structural nodes/edges
    as ``_activity_graph_data`` (built from the current INPUT schedule), overlaid — keyed by
    task_id — with the run's chain-coloring, CPM ES/LS/slack, CPM-critical / constrained flags,
    and the resource-contention arcs. ``layer_by`` chooses the x axis: ``schedule`` (the default —
    actual start hour), ``topo`` (longest-path depth, the base layout), or ``es`` / ``ls`` (CPM
    time, project start = 0), each falling back to depth for a node with no value. Regardless of x,
    **y encodes distance from the constrained spine**: the constrained-chain ∪ CPM-critical nodes
    lie on a straight horizontal spine (y=0), off-chain scheduled tasks fan ABOVE it in bounded
    slack tiers (nearer-critical lower), and unscheduled/grey tasks sit one band BELOW — so both the
    gold CPM path and the resource-constrained chain read as one straight line and no two nodes share
    a point. ``schedule`` additionally remaps its distinct start hours to EVENLY-SPACED ORDINAL
    columns (so proportional-time clustering can't overlap nodes); each node then carries
    ``x_value`` (its true start hour) and the result carries ``x_ticks`` (``{vals, text}`` mapping
    ordinal columns back to hours, thinned for a wide axis). Every mode returns ``x_columns`` (the
    sorted distinct x values, post-remap) so the caller can window a wide DAG and arm a range-slider.
    Two asymmetries are tolerated without raising: the DTO carries synthetic START/END the input
    topology omits (ignored — no node), and an un-timed task has no DTO (stays structural/grey,
    ``scheduled=False``). Contention arcs are filtered to pairs whose endpoints are both nodes (same
    guard as ``_activity_graph_data``).

    ``start`` (the project-start datetime) adds wall-clock companions to each SCHEDULED node's
    datable instants — ``start_clock`` / ``end_clock`` / ``es_clock`` / ``ls_clock`` (``_dag_hover``
    renders them beside the hours) — and swaps the schedule-mode ``x_ticks`` text to compact
    ``MM-DD HH:MM`` dates (the ordinal ``vals`` are unchanged; the axis stays ordinal-remapped, so
    the tick TEXT is dated in place rather than routed through ``_date_ticks``). ``start=None`` adds
    NO keys and keeps the historical bare-hour ticks — byte-identical to today. Pure — stdlib only."""
    base = _activity_graph_data(raw_tree)
    by_task = {a.task_id: a for a in schedule.activities}
    cpm = set(schedule.cpm_critical_path)
    id_set = {n["id"] for n in base["nodes"]}

    nodes: list[dict] = []
    for n in base["nodes"]:
        node = dict(n)                       # copy structural fields (id/label/duration/depth/x/y)
        a = by_task.get(n["id"])
        if a is not None:
            node.update(
                scheduled=True,
                color=_dag_node_color(a.float_class),
                float_class=a.float_class.value,
                es_hours=a.es_hours, ls_hours=a.ls_hours, cpm_slack_hours=a.cpm_slack_hours,
                cpm_critical=n["id"] in cpm,
                on_constrained_chain=a.on_constrained_chain,
                tf_actual_hours=a.tf_actual_hours,
                start_hour=a.start_hour, end_hour=a.end_hour,
                description=a.description,
            )
            if start is not None:
                node.update(
                    start_clock=_fmt_clock(a.start_hour, start),
                    end_clock=_fmt_clock(a.end_hour, start),
                    es_clock=_fmt_clock(a.es_hours, start),
                    ls_clock=_fmt_clock(a.ls_hours, start),
                )
            if layer_by == "schedule" and a.start_hour is not None:
                node["x"] = float(a.start_hour)          # actual scheduled start (wall-clock hours)
            elif layer_by == "es" and a.es_hours is not None:
                node["x"] = float(a.es_hours)
            elif layer_by == "ls" and a.ls_hours is not None:
                node["x"] = float(a.ls_hours)
            # else: keep the base longest-path depth as x
            #   (schedule also falls back to depth for a node with no start_hour —
            #    an un-scheduled task keeps its structural depth column.)
        else:
            node.update(
                scheduled=False, color=_FLOAT_CLASS_COLORS[""], float_class=None,
                es_hours=None, ls_hours=None, cpm_slack_hours=None, cpm_critical=False,
                on_constrained_chain=False, tf_actual_hours=None,
                start_hour=None, end_hour=None, description=None,
            )
        nodes.append(node)

    # Re-lane the y-axis so it encodes DISTANCE FROM THE CONSTRAINED SPINE (the base
    # ``_activity_graph_data`` places y by document order within a depth layer — arbitrary relative to
    # the run — so nodes pile up and the gold line jumps lane-to-lane). The rule is the same for every
    # ``layer_by`` (only x differs):
    #
    #   • band 0 — the SPINE (y=0): every node on the constrained chain OR CPM-critical. Pinning the
    #     spine to CHAIN MEMBERSHIP (not float class) keeps BOTH the gold CPM (logical) path and the
    #     resource-constrained chain reading as one straight horizontal line — a CPM-critical task that
    #     carries resource slack still sits on the spine, so the gold line never weaves.
    #   • bands 1..N ABOVE the spine — off-chain SCHEDULED tasks, bucketed by ACTUAL total float into a
    #     few slack TIERS (least slack just above the spine, most slack highest): "how close is this
    #     task to being on the constrained path?". Terciles of the distinct off-spine floats bound the
    #     height regardless of the float spread (never one band per distinct float).
    #   • band -1 BELOW the spine — unscheduled / grey (no run classification).
    #
    # Within a (band, x-column) group the highest-priority node (CPM-critical, then constrained, then
    # the rest) holds the band centre and peers fan outward (+1, -1, +2 …); band spacing is sized from
    # the busiest group so a fan never reaches a neighbour. Distinct x-columns never collide and a fan
    # gives distinct y within a column, so no two nodes ever share a point. The run's CPM/chain flags
    # exist only in this enriched path — the structural pre-run graph keeps its doc-order lanes.
    def _lane_priority(n: dict) -> int:
        if n.get("cpm_critical"):
            return 0
        if n.get("on_constrained_chain"):
            return 1
        return 2

    def _fan(k: int) -> float:                        # 0, +1, -1, +2, -2, … around a centre
        return 0.0 if k == 0 else (float((k + 1) // 2) if k % 2 else -float(k // 2))

    x_ticks = None                                   # schedule mode fills this (ordinal → true hour)
    if layer_by == "schedule":
        # --- non-uniform (ORDINAL) time axis --------------------------------------------------
        # x is the ACTUAL start hour, but PROPORTIONAL time crams distinct-yet-close starts within a
        # marker's width wherever they bunch up (measured: 100% of node overlaps are horizontal
        # time-clustering, worst on the big plans). Remap the distinct start hours to EVENLY-SPACED
        # column indices so no two columns can collapse onto each other; the true hour rides on
        # ``x_value`` (hover) and on the axis TICK LABELS the caller builds from ``x_ticks``. Order
        # is preserved — earlier starts stay left — so the timeline reading survives; only the
        # visual gap between columns becomes uniform instead of proportional. (The Earliest / Latest
        # start layouts keep proportional CPM time, for when true distances matter.)
        distinct = sorted({round(float(n["x"]), 6) for n in nodes})
        ordinal = {v: i for i, v in enumerate(distinct)}
        for node in nodes:
            node["x_value"] = round(float(node["x"]), 6)   # true start hour (or depth fallback)
            node["x"] = float(ordinal[node["x_value"]])     # even-spaced column index
        # Tick labels: map ordinal columns back to their true hour, thinned to ≤ ~18 labels so a
        # wide axis stays readable (Plotly rotates what remains). Caller applies these in schedule.
        stride = max(1, (len(distinct) + 17) // 18)
        if start is not None:
            # Axis is ordinal-remapped (not continuous hours), so we can't route through
            # ``_date_ticks``; date the tick TEXT in place — compact ``MM-DD HH:MM`` for the true
            # start hour each retained column maps back to. The ordinal ``vals`` are untouched.
            text = [hours_to_datetime(distinct[i], start).strftime("%m-%d %H:%M")
                    for i in range(0, len(distinct), stride)]
        else:
            text = [f"{distinct[i]:g}" for i in range(0, len(distinct), stride)]
        x_ticks = {"vals": [float(i) for i in range(0, len(distinct), stride)], "text": text}

    # --- y = distance from the constrained spine (every enriched layout) ----------------------
    def _is_spine(n: dict) -> bool:
        return bool(n.get("cpm_critical") or n.get("on_constrained_chain"))

    # Off-spine SCHEDULED floats → up to _SLACK_TIERS bands by tercile POSITION among the distinct
    # off-spine floats, so the plot height stays bounded no matter how wide the float range is; a
    # scheduled node with no float sorts to the top tier ("most slack / farthest from the chain").
    _SLACK_TIERS = 3
    _off_floats = sorted({round(float(n["tf_actual_hours"]), 6) for n in nodes
                          if n.get("scheduled") and not _is_spine(n)
                          and n.get("tf_actual_hours") is not None})

    def _slack_tier(tf) -> int:
        if not _off_floats:
            return 1
        if tf is None:
            return _SLACK_TIERS
        rank = sum(1 for v in _off_floats if v < round(float(tf), 6))    # 0-based position
        return min(_SLACK_TIERS, 1 + (rank * _SLACK_TIERS) // len(_off_floats))

    def _band(n: dict) -> int:
        if not n.get("scheduled"):
            return -1                                 # grey / unscheduled → below the spine
        if _is_spine(n):
            return 0                                  # the constrained / CPM spine
        return _slack_tier(n.get("tf_actual_hours"))  # 1.._SLACK_TIERS above the spine

    # Group by (band, x-column) so co-located nodes fan within their band; spacing (below) keeps a
    # fan from reaching a neighbouring band, and distinct x-columns never collide → no shared points.
    groups: dict[tuple[int, float], list[dict]] = {}
    for node in nodes:
        groups.setdefault((_band(node), round(float(node["x"]), 6)), []).append(node)
    # Spacing wide enough that the busiest fan (max |offset| ≈ half its size) never reaches the
    # neighbouring band centre: size + 1 leaves ≥ 1 unit of clear air between adjacent bands.
    max_in_group = max((len(g) for g in groups.values()), default=1)
    spacing = float(max_in_group) + 1.0
    for (band, _x), group in groups.items():
        centre = band * spacing
        for k, node in enumerate(sorted(group, key=_lane_priority)):  # stable → doc order in tie
            node["y"] = centre + _fan(k)

    contention = [(p, s) for p, s in schedule.contention_edges
                  if p in id_set and s in id_set]
    # CPM (logical) critical path as edge pairs, filtered to known nodes so synthetic CPM
    # START/END ids the input topology omits drop out cleanly (same guard as contention).
    cpm_path = [(p, s) for p, s in _cpm_path_edges(schedule.cpm_critical_path)
                if p in id_set and s in id_set]
    # Distinct x-columns (post-remap) — the caller windows a wide DAG and arms the range-slider off
    # this count, mode-agnostically (ordinal columns for schedule, real CPM-time values for es/ls).
    x_columns = sorted({round(float(n["x"]), 6) for n in nodes})
    return {"nodes": nodes, "edges": base["edges"], "contention_edges": contention,
            "cpm_path_edges": cpm_path, "has_cycle": base["has_cycle"],
            "enriched": True, "layer_by": layer_by, "x_ticks": x_ticks, "x_columns": x_columns}

# =============================================================================
# per-task inspector builders (streamlit-free): the "why isn't this task
# starting sooner?" decomposition, fusing a run's DTOs with the plan's edges
# =============================================================================
# All three are pure (stdlib + domain DTOs only, no ``st``) and derive the
# inspector entirely from data already on the output DTOs — no engine call. The
# authoritative NAMED binding resource / delaying predecessor is computed by the
# engine but not surfaced today; ``_saturated_skills`` is a clearly-labeled
# aggregate stand-in, not that per-task attribution (a documented Tier-B follow-up).

def _task_slip(activity) -> dict:
    """Decompose one scheduled task's lateness against its CPM early start into the two
    buckets the DTOs let us separate. Total lateness ``start_hour - es_hours`` splits into
    ``contention_delay`` (``delay_hours`` — the engine's eligible-but-waiting-on-resources
    portion, measured AFTER precedence/window/calendar gates cleared) and ``other_gating``
    (the remainder — precedence / time-window / shift-calendar gating), clamped at 0 so
    calendar-rounding never yields a spurious negative. ``lateness_vs_es`` / ``other_gating``
    are ``None`` when the task has no CPM early start (``es_hours is None``); ``contention_delay``
    is always the raw ``delay_hours``. Pure — arithmetic only."""
    delay = activity.delay_hours
    if activity.es_hours is None:
        return {"lateness_vs_es": None, "contention_delay": delay, "other_gating": None}
    lateness = activity.start_hour - activity.es_hours
    return {"lateness_vs_es": lateness, "contention_delay": delay,
            "other_gating": max(0.0, lateness - delay)}

def _task_neighbors(raw_tree, schedule, task_id: str, start=None) -> dict:
    """Predecessor/successor slack-attribution rows for one task, fusing the plan's precedence
    edges (``_dependency_options`` — both successor schema forms) with each neighbor's timing/
    float from the run's ``ScheduledActivityDTO``s (keyed by task_id). Returns
    ``{"predecessors": [...], "successors": [...]}``. A predecessor row carries its ``lag_hours``,
    ``end_hour``, the finish-to-start ready time ``fs_ready = end_hour + lag_hours``, CPM slack,
    actual TF, float class, and ``is_driver`` — the flag on the predecessor(s) whose ``fs_ready``
    is the maximum (the latest finish that gated this task's eligibility). A successor row carries
    its ``lag_hours``, ``start_hour``, CPM slack, actual TF, and float class. A neighbor with no
    matching DTO (un-timed) is still listed, with ``None`` timing and ``is_driver=False``; preds
    with an unknown finish never win the driver flag (``fs_ready is None``).

    ``start`` (the project-start datetime) adds wall-clock companions to the DATABLE instants only —
    predecessors gain ``end_clock`` and ``fs_ready_clock``, successors gain ``start_clock`` (``""``
    when the instant is ``None``); the ``lag`` / ``cpm_slack`` / ``tf_actual`` SPANS stay bare hours.
    ``start=None`` reproduces the historical rows byte-for-byte. Pure — no ``st``."""
    by_task = {a.task_id: a for a in schedule.activities}
    deps = _dependency_options(raw_tree)

    def _float(a):
        return a.float_class.value if (a is not None and a.float_class is not None) else None

    preds: list[dict] = []
    for d in deps:
        if d["successor"] != task_id:
            continue
        a = by_task.get(d["predecessor"])
        end = a.end_hour if a is not None else None
        fs_ready = (end + d["lag_hours"]) if end is not None else None
        row = {
            "task_id": d["predecessor"], "lag_hours": d["lag_hours"], "end_hour": end,
            "fs_ready": fs_ready,
            "cpm_slack_hours": a.cpm_slack_hours if a is not None else None,
            "tf_actual_hours": a.tf_actual_hours if a is not None else None,
            "float_class": _float(a), "is_driver": False,
        }
        if start is not None:
            row["end_clock"] = _fmt_clock(end, start)
            row["fs_ready_clock"] = _fmt_clock(fs_ready, start)
        preds.append(row)
    ready = [p["fs_ready"] for p in preds if p["fs_ready"] is not None]
    if ready:
        driving = max(ready)
        for p in preds:
            if p["fs_ready"] == driving:      # flag every predecessor tied at the latest finish
                p["is_driver"] = True

    succs: list[dict] = []
    for d in deps:
        if d["predecessor"] != task_id:
            continue
        a = by_task.get(d["successor"])
        start_hour = a.start_hour if a is not None else None
        row = {
            "task_id": d["successor"], "lag_hours": d["lag_hours"],
            "start_hour": start_hour,
            "cpm_slack_hours": a.cpm_slack_hours if a is not None else None,
            "tf_actual_hours": a.tf_actual_hours if a is not None else None,
            "float_class": _float(a),
        }
        if start is not None:
            row["start_clock"] = _fmt_clock(start_hour, start)
        succs.append(row)
    return {"predecessors": preds, "successors": succs}

def _saturated_skills(util, lo: float, hi: float) -> list[str]:
    """The sorted, unique skill pools whose demand met or exceeded capacity at any point over the
    half-open window ``[lo, hi)`` — a HEURISTIC, AGGREGATE resource-pressure readout (which pools
    were tight while a task waited), NOT the authoritative per-task binding resource. Reads a
    ``ResourceUtilizationDTO``; a skill counts when one of its intervals overlaps ``[lo, hi)`` with
    ``demand >= available``. Returns ``[]`` when ``util is None`` or nothing overlaps/saturates.
    Pure — no ``st``."""
    if util is None:
        return []
    saturated: set[str] = set()
    for series in util.series:
        for iv in series.intervals:
            if iv.start_hour < hi and iv.end_hour > lo and iv.demand >= iv.available:
                saturated.add(series.skill_type)
    return sorted(saturated)

def _chain_sets(schedule) -> dict:
    """Overlap of a single run's three criticality sets, computed from the schedule DTO alone.

    The three sets:
      - cpm         : ``ScheduleDTO.cpm_critical_path`` — the LOGICAL critical path (resources ignored)
      - constrained : ``ScheduleDTO.constrained_chain`` — the RESOURCE-constrained chain (the red chain)
      - zero_tf     : activities with ``float_class`` in ``{CRITICAL, ZERO_FLOAT}`` — no scheduling slack
                      (by construction constrained ⊆ zero_tf, since every chain task is CRITICAL)

    The headline partition is CPM vs constrained (the engine's ``print_chain_sets_summary`` semantics):
      - ``both``             : critical for BOTH reasons (precedence AND resources)
      - ``only_cpm``         : precedence-critical, but resources do not gate them
      - ``only_constrained`` : on the constrained chain but NOT the CPM path — critical because of
                               RESOURCE contention, not precedence logic. THE leverage points.

    Returns ``{"cpm", "constrained", "zero_tf": tuple[str], "n_cpm", "n_constrained", "n_zero_tf": int,
    "only_cpm", "only_constrained", "both": tuple[str] (sorted), "rows": [{task_id, on_cpm,
    on_constrained, zero_tf, float_class, tf_actual_hours}, ...] (over the union, sorted by task_id),
    "all_rows": same row shape over EVERY scheduled activity (sorted) — the superset the view's
    "All activities" filter draws on (tasks on no set carry three False flags)}``.
    ``cpm``/``constrained`` keep the DTO's order; the partitions and ``zero_tf`` are sorted for stable
    display. Pure — set arithmetic + ``FloatClass`` only, no ``st``."""
    cpm_set = set(schedule.cpm_critical_path)
    constrained_set = set(schedule.constrained_chain)
    zero_tf = {a.task_id for a in schedule.activities
               if a.float_class in (FloatClass.CRITICAL, FloatClass.ZERO_FLOAT)}
    by_task = {a.task_id: a for a in schedule.activities}
    def _row(tid: str) -> dict:
        a = by_task.get(tid)
        return {
            "task_id": tid,
            "on_cpm": tid in cpm_set,
            "on_constrained": tid in constrained_set,
            "zero_tf": tid in zero_tf,
            "float_class": a.float_class.value if (a is not None and a.float_class is not None) else None,
            "tf_actual_hours": a.tf_actual_hours if a is not None else None,
        }
    # ``rows`` covers only the criticality UNION (back-compat); ``all_rows`` is every scheduled
    # activity (sorted), so the view's "All activities" filter can surface tasks on NO set — the
    # positive-float, off-both-chains tasks that ``rows`` deliberately omits.
    rows = [_row(tid) for tid in sorted(cpm_set | constrained_set | zero_tf)]
    all_rows = [_row(a.task_id) for a in sorted(schedule.activities, key=lambda a: a.task_id)]
    return {
        "cpm": tuple(schedule.cpm_critical_path),
        "constrained": tuple(schedule.constrained_chain),
        "zero_tf": tuple(sorted(zero_tf)),
        "n_cpm": len(cpm_set),
        "n_constrained": len(constrained_set),
        "n_zero_tf": len(zero_tf),
        "only_cpm": tuple(sorted(cpm_set - constrained_set)),
        "only_constrained": tuple(sorted(constrained_set - cpm_set)),
        "both": tuple(sorted(cpm_set & constrained_set)),
        "rows": rows,
        "all_rows": all_rows,
    }

# Regulatory time-window grace -- mirrors schedule_validator._PREC_TOL (timedelta(milliseconds=1))
# so this pre-flight agrees with the engine's post-run _check_time_windows verdict.
_WINDOW_TOL_HOURS = 1e-3 / 3600.0    # 1 ms in hours ~= 2.7778e-7

def _window_preflight(raw_tree, schedule, start=None) -> dict:
    """Per-task regulatory time-window compliance for one run, fusing each task's AUTHORED windows
    (payload ``time_windows`` rows ``{earliest, latest}``, hours from outage start) with the run's
    scheduled ``start_hour``/``end_hour`` (``ScheduledActivityDTO``). Replicates the engine's rule
    (``schedule_validator._check_time_windows``): an activity is compliant iff it fits in AT LEAST ONE
    window (``start >= earliest - tol`` AND ``end <= latest + tol``), OR across the task's window list,
    with a ``_WINDOW_TOL_HOURS`` quantization grace -- so the verdict agrees with the post-run audit, but
    is computed directly from the schedule (always available, structured per task; the DTOs otherwise
    carry only an aggregate count). Only windowed tasks appear in ``rows`` (unconstrained tasks are
    excluded and not counted). For each windowed activity the CLOSEST window (min total miss) is reported
    with its ``start_short`` (hours the start is before ``earliest``) and ``end_over`` (hours the end is
    past ``latest``), each 0.0 when that edge is satisfied.

    Returns ``{"n_windowed": int, "n_violations": int, "violations": tuple[str] (sorted),
    "tol_hours": float, "rows": [{task_id, start_hour, end_hour, fits, n_windows, best_window,
    best_earliest, best_latest, start_short, end_over, windows}, ...]}`` -- rows are windowed tasks,
    violations first then by task_id. Reads only the multi-window list form (the GUI's domain); the
    engine's legacy scalar window fields are not represented in the GUI plan.

    ``start`` (the project-start datetime) adds wall-clock companions to the DATABLE instants only --
    ``start_clock``, ``end_clock``, ``best_earliest_clock``, ``best_latest_clock``, and a
    ``windows_clock`` string (the ``[date -- date]`` form of the bare-hours ``windows``); the
    ``start_short`` / ``end_over`` SPANS stay bare hours. ``start=None`` reproduces the historical rows
    byte-for-byte. Pure -- arithmetic only, no ``st``."""
    tol = _WINDOW_TOL_HOURS

    def _windows_for(task) -> list[tuple[float, float]]:
        wins: list[tuple[float, float]] = []
        for w in (task.get("time_windows") or []):
            try:
                lo, hi = float(w["earliest"]), float(w["latest"])
            except (KeyError, TypeError, ValueError):
                continue                      # skip a mid-draft/raw-editor window with bad bounds
            if math.isfinite(lo) and math.isfinite(hi):
                wins.append((lo, hi))
        return wins

    windows_by_task = {
        t.get("task_id"): _windows_for(t) for t in (raw_tree.get("tasks") or [])
    }

    rows: list[dict] = []
    for a in schedule.activities:
        wins = windows_by_task.get(a.task_id) or []
        if not wins:
            continue                          # unconstrained -- not pre-flighted, not counted
        # Per window: the RAW distance outside it (start_short/end_over, reported un-fudged like the
        # engine's audit detail) and whether it fits within the tolerance grace (the fit DECISION only).
        misses = []                           # (not fits_win, total_raw_miss, start_short, end_over, lo, hi)
        for lo, hi in wins:
            start_short = max(0.0, lo - a.start_hour)
            end_over = max(0.0, a.end_hour - hi)
            fits_win = a.start_hour >= lo - tol and a.end_hour <= hi + tol
            misses.append((not fits_win, start_short + end_over, start_short, end_over, lo, hi))
        best = min(misses, key=lambda m: (m[0], m[1]))   # a fitting window first, else the closest one
        fits = not best[0]
        row = {
            "task_id": a.task_id, "start_hour": a.start_hour, "end_hour": a.end_hour,
            "fits": fits, "n_windows": len(wins),
            "best_window": misses.index(best), "best_earliest": best[4], "best_latest": best[5],
            "start_short": best[2], "end_over": best[3],
            "windows": ", ".join(f"[{lo:g}h-{hi:g}h]" for lo, hi in wins),
        }
        if start is not None:
            row["start_clock"] = _fmt_clock(a.start_hour, start)
            row["end_clock"] = _fmt_clock(a.end_hour, start)
            row["best_earliest_clock"] = _fmt_clock(best[4], start)
            row["best_latest_clock"] = _fmt_clock(best[5], start)
            row["windows_clock"] = ", ".join(
                f"[{_fmt_clock(lo, start)} – {_fmt_clock(hi, start)}]" for lo, hi in wins)
        rows.append(row)

    rows.sort(key=lambda r: (r["fits"], r["task_id"]))     # violations first, then stable by id
    violations = tuple(sorted(r["task_id"] for r in rows if not r["fits"]))
    return {
        "n_windowed": len(rows),
        "n_violations": len(violations),
        "violations": violations,
        "tol_hours": tol,
        "rows": rows,
    }

def _replan_diff(original_schedule, replan_schedule, checkpoint_hour,
                 start=None, tol=_WINDOW_TOL_HOURS) -> dict:
    """The RESIDUAL of a replan against its original run (Phase-5 Row 2, Results **Replan vs
    original** segment): full-outer-join the two schedules' activities by ``task_id`` and, for each
    task, report where it landed before vs after the as-of hour ``checkpoint_hour`` (T) and how far it
    moved. A replan freezes the work already underway at T and re-solves the remainder; when the
    original is the matching from-hour-0 baseline (same ``effective_plan_hash`` + ``run_config_hash``),
    the frozen prefix is byte-identical and the tail is exactly the residual of the deltas applied at T.

    Returns ``{rows, n_frozen, n_rescheduled, n_moved, n_emergent, n_dropped, checkpoint_hour}`` where
    each row is ``{task_id, in_original, in_replan, frozen, orig_start, orig_end, new_start, new_end,
    start_delta, end_delta, moved}``:

      * ``frozen = in_replan and (new_start < checkpoint_hour - tol)`` — the completed + in-progress
        union the engine holds fixed across the reschedule (a task starting exactly at T counts as
        RESCHEDULED, not frozen; see the module note on the boundary). ``n_rescheduled`` is the
        in-replan complement.
      * ``start_delta``/``end_delta`` = ``new - orig`` when the task is in BOTH schedules (else
        ``None`` — the "no data → None cell" convention shared with ``_augmentation_delta``);
        ``moved = in both and abs(start_delta) > tol``.
      * ``n_emergent`` counts replan-only tasks (new work introduced at T); ``n_dropped`` counts
        original-only tasks (present before, absent after).

    Rows are sorted by ``(new_start if in_replan else orig_start, task_id)`` — every row is in at least
    one schedule, so that key is always a real number.

    ``start`` (the project-start datetime) adds wall-clock companions to the DATABLE instants only —
    ``orig_start_clock`` / ``orig_end_clock`` / ``new_start_clock`` / ``new_end_clock`` (``""`` when
    the instant is ``None``); the ``start_delta`` / ``end_delta`` SPANS stay bare hours. ``start=None``
    reproduces the historical rows byte-for-byte. Pure: reads two ``ScheduleDTO`` (or ``None``) plus
    the scalar T, no ``st``/``services``/PRISM."""
    orig_by = {a.task_id: a for a in
               (original_schedule.activities if original_schedule is not None else ())}
    new_by = {a.task_id: a for a in
              (replan_schedule.activities if replan_schedule is not None else ())}

    rows: list[dict] = []
    n_frozen = n_rescheduled = n_moved = n_emergent = n_dropped = 0
    for tid in set(orig_by) | set(new_by):
        o = orig_by.get(tid)
        n = new_by.get(tid)
        in_original = o is not None
        in_replan = n is not None
        orig_start = o.start_hour if in_original else None
        orig_end = o.end_hour if in_original else None
        new_start = n.start_hour if in_replan else None
        new_end = n.end_hour if in_replan else None
        frozen = in_replan and (new_start < checkpoint_hour - tol)
        in_both = in_original and in_replan
        start_delta = (new_start - orig_start) if in_both else None
        end_delta = (new_end - orig_end) if in_both else None
        moved = in_both and abs(start_delta) > tol

        if in_replan and not in_original:
            n_emergent += 1
        elif in_original and not in_replan:
            n_dropped += 1
        if in_replan:
            if frozen:
                n_frozen += 1
            else:
                n_rescheduled += 1
        if moved:
            n_moved += 1

        row = {
            "task_id": tid, "in_original": in_original, "in_replan": in_replan,
            "frozen": frozen, "orig_start": orig_start, "orig_end": orig_end,
            "new_start": new_start, "new_end": new_end,
            "start_delta": start_delta, "end_delta": end_delta, "moved": moved,
        }
        if start is not None:
            row["orig_start_clock"] = _fmt_clock(orig_start, start)
            row["orig_end_clock"] = _fmt_clock(orig_end, start)
            row["new_start_clock"] = _fmt_clock(new_start, start)
            row["new_end_clock"] = _fmt_clock(new_end, start)
        rows.append(row)

    rows.sort(key=lambda r: (r["new_start"] if r["in_replan"] else r["orig_start"], r["task_id"]))
    return {
        "rows": rows, "n_frozen": n_frozen, "n_rescheduled": n_rescheduled,
        "n_moved": n_moved, "n_emergent": n_emergent, "n_dropped": n_dropped,
        "checkpoint_hour": checkpoint_hour,
    }

def _default_original_run_id(runs, replan_run) -> Optional[str]:
    """Pick the DEFAULT "original" run to pair a replan against (Phase-5 Row 2). Among ``runs`` (a
    ``list_run_results()`` tuple, insertion-ordered) excluding the replan itself and keeping only
    COMPLETED runs, prefer — in order —

      1. the most recent clean from-hour-0 baseline that IS the replan's counterfactual: its
         ``checkpoint_hour is None`` AND both ``effective_plan_hash`` and ``run_config_hash`` equal the
         replan's provenance (same starting plan + config → its frozen prefix aligns byte-for-byte);
      2. else the most recent clean from-hour-0 run (``checkpoint_hour is None``) regardless of hashes;
      3. else the most recent remaining COMPLETED run;

    returning ``None`` when no candidate exists. "Most recent" is last in insertion order. Pure: reads
    only ``RunResult`` status + provenance fields, no ``st``/``services``."""
    prov = replan_run.provenance
    candidates = [r for r in runs
                  if r.run_id != replan_run.run_id and r.status is RunResultStatus.COMPLETED]
    if not candidates:
        return None
    exact = [r for r in candidates
             if r.provenance.checkpoint_hour is None
             and r.provenance.effective_plan_hash == prov.effective_plan_hash
             and r.provenance.run_config_hash == prov.run_config_hash]
    if exact:
        return exact[-1].run_id
    non_replan = [r for r in candidates if r.provenance.checkpoint_hour is None]
    if non_replan:
        return non_replan[-1].run_id
    return candidates[-1].run_id

def _buffer_burn(runs, tol=_WINDOW_TOL_HOURS, *, chain_run_ids=None) -> dict:
    """The temporal buffer-consumption series (Phase-5 Row 3): track, across the plan-of-record baseline
    and its successive replans, how the projected finish burns against the committed finish — the
    leading indicator ``notes_3`` calls "burn tracked over time".

    ``chain_run_ids`` (rolling plan-of-record): when given, the burn family is the from-hour-0 anchor
    plus EXACTLY the adopted-chain runs it names, in that explicit (T-ordered) order — the committed
    plan of record. This is the correct family under rolling PoR, where every replan (adopted or a
    rejected counterfactual) shares the baseline-mirror ``effective_plan_hash`` and the implicit filter
    below would sweep them all in. ``None`` (no PoR) keeps the implicit behaviour: the anchor plus every
    completed replan sharing its ``effective_plan_hash``, sorted by ``(as_of_hour, timestamp, run_id)``.

    There is **no** authored deadline and **no** CCPM buffer activity in the DTOs (that machinery is
    Phase 6), so the "buffer" here is the schedule's margin against the **plan-of-record finish** ``M0``
    — the makespan of the session's FIRST completed from-hour-0 baseline. Each replan at as-of hour T
    re-projects the finish to ``M(T)``; ``slippage = M(T) - M0`` is margin consumed (negative = margin
    recovered, e.g. added crew).

    Consumes only ``RunResult`` DTOs already in the session (``list_run_results()``): the burn family is
    the anchor baseline plus every COMPLETED replan sharing its ``effective_plan_hash`` (same
    plan-of-record — the Row-2 comparability filter, so sweep / augmentation / unrelated-plan runs never
    pollute the trend), ordered by ``(as_of_hour, timestamp, run_id)``. Pure — stdlib + DTO reads only,
    no ``st``/``services``/PRISM; ``None`` cells for absent data (module convention).

    Returns ``{rows, baseline_run_id, baseline_makespan, n_replans, overall_status, peak_slippage_hours,
    latest_makespan_hours}`` where each row carries ``{run_id, as_of_hour, is_baseline, makespan_hours,
    cpm_lower_bound_hours, slippage_hours, slippage_pct, pct_complete, constrained_chain_len,
    min_positive_float_hours, same_config, status}``. ``status`` bands the row's ``slippage_pct``
    (heuristic, echoed in the caption): ``<= 0`` on_track · ``<= 0.10`` watch · else at_risk; ``n/a``
    when ``slippage_pct`` is undefined."""
    empty = {"rows": [], "baseline_run_id": None, "baseline_makespan": None, "n_replans": 0,
             "overall_status": None, "peak_slippage_hours": None, "latest_makespan_hours": None}
    completed = [r for r in runs
                 if r.status is RunResultStatus.COMPLETED and r.schedule is not None]
    anchor = next((r for r in completed if r.provenance.checkpoint_hour is None), None)
    if anchor is None:
        return empty
    m0 = anchor.schedule.makespan_hours
    a_prov = anchor.provenance
    if chain_run_ids is not None:
        # PoR-aware: anchor + exactly the adopted-chain runs, in the given (T-ordered) order.
        by_id = {r.run_id: r for r in completed}
        family = [anchor] + [by_id[rid] for rid in chain_run_ids
                             if rid in by_id and by_id[rid] is not anchor]
    else:
        family = [anchor] + [
            r for r in completed
            if r.provenance.checkpoint_hour is not None
            and r.provenance.effective_plan_hash == a_prov.effective_plan_hash]
        family.sort(key=lambda r: ((r.provenance.checkpoint_hour or 0.0),
                                   r.provenance.timestamp, r.run_id))

    def _status(slip_pct):
        if slip_pct is None:
            return "n/a"
        if slip_pct <= 0:
            return "on_track"
        if slip_pct <= 0.10:
            return "watch"
        return "at_risk"

    rows: list[dict] = []
    for r in family:
        sched = r.schedule
        as_of = r.provenance.checkpoint_hour or 0.0
        is_baseline = r.provenance.checkpoint_hour is None
        acts = sched.activities
        n_acts = len(acts)
        n_frozen = 0
        min_pos_tf = None
        for a in acts:
            if not is_baseline and a.start_hour < as_of - tol:
                n_frozen += 1
            if (not a.on_constrained_chain and a.tf_actual_hours is not None
                    and a.tf_actual_hours > TF_ZERO_TOL):
                min_pos_tf = (a.tf_actual_hours if min_pos_tf is None
                              else min(min_pos_tf, a.tf_actual_hours))
        slip = sched.makespan_hours - m0
        slip_pct = (slip / m0) if m0 > 0 else None
        rows.append({
            "run_id": r.run_id,
            "as_of_hour": as_of,
            "is_baseline": is_baseline,
            "makespan_hours": sched.makespan_hours,
            "cpm_lower_bound_hours": sched.cpm_lower_bound_hours,
            "slippage_hours": slip,
            "slippage_pct": slip_pct,
            "pct_complete": (n_frozen / n_acts) if n_acts else 0.0,
            "constrained_chain_len": len(sched.constrained_chain),
            "min_positive_float_hours": min_pos_tf,
            "same_config": r.provenance.run_config_hash == a_prov.run_config_hash,
            "status": _status(slip_pct),
        })
    return {
        "rows": rows,
        "baseline_run_id": anchor.run_id,
        "baseline_makespan": m0,
        "n_replans": len(family) - 1,
        "overall_status": rows[-1]["status"] if rows else None,
        "peak_slippage_hours": max((row["slippage_hours"] for row in rows), default=None),
        "latest_makespan_hours": rows[-1]["makespan_hours"] if rows else None,
    }

def _graph_layout(fig, height: int, x_title: str | None = None, x_ticks: dict | None = None,
                  x_range=None, rangeslider: bool = False, legend: bool = False) -> None:
    """Common styling for a network-scatter figure: hidden axes, tight margins —
    so the nodes/edges read as a graph, not a chart. Mutates ``fig`` in place.

    ``x_title`` opts the x-axis back IN as a real measured scale (ticks + gridlines + this title):
    the *schedule* DAG layout puts (evenly-spaced) start hours on x, so that axis is meaningful and
    worth showing. ``x_ticks`` (``{"vals", "text"}``) labels that ordinal axis with the true hours.
    ``x_range`` sets the INITIAL visible x-window and ``rangeslider`` adds Plotly's overview/pan bar
    beneath the plot — together they let a long DAG be read in portions (drag the bar to pan/zoom)
    while the bar shows the whole extent for context; the caller sizes ``height`` to leave room for
    it. ``legend`` opts a compact horizontal legend back IN (above the plot) — the enriched Activity
    DAG uses it to key node colors + edge types via proxy traces; default OFF so the relation graph
    and every other caller stay legend-less. The y-axis stays hidden throughout — it encodes slack
    bands / fan lanes, not a numeric quantity — so bottom margin grows only when an x-title is drawn."""
    fig.update_layout(
        height=height, showlegend=legend,
        margin=dict(l=10, r=10, t=(46 if legend else 10), b=(40 if x_title else 10)),
        hovermode="closest", plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)")
    if legend:
        fig.update_layout(legend=dict(orientation="h", yanchor="bottom", y=1.02,
                                      xanchor="left", x=0, font=dict(size=11)))
    hidden = dict(showgrid=False, zeroline=False, showticklabels=False)
    if x_title:
        xcfg = dict(showgrid=True, gridcolor="rgba(0,0,0,0.06)", zeroline=False,
                    showticklabels=True, title_text=x_title)
        if x_ticks:
            xcfg.update(tickmode="array", tickvals=x_ticks["vals"], ticktext=x_ticks["text"])
        fig.update_xaxes(**xcfg)
    else:
        fig.update_xaxes(**hidden)
    if x_range is not None:
        fig.update_xaxes(range=list(x_range))            # initial window; slider spans the full data
    if rangeslider:
        fig.update_xaxes(rangeslider=dict(visible=True, thickness=0.10,
                                          bgcolor="rgba(0,0,0,0.03)"))
    fig.update_yaxes(**hidden)
