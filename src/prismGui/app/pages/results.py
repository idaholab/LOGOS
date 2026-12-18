"""Results page: run header, plots, schedule table/export, activity graph."""
from __future__ import annotations

from dataclasses import replace

from prismGui.app._streamlit import st
from prismGui.application import services
from prismGui.domain.results import DispositionOverall, Freshness, RunResultStatus
from prismGui.domain.run_config import PRIORITY_RULES, SGSVariant
from prismGui.app.components import _render_issues
from prismGui.app.edit_model import _mode_options
from prismGui.app.scenario_model import _add_resource_change, _current_schedule_payload, _mint_scenario
from prismGui.app.plan_of_record_model import _por_chain_run_ids
from prismGui.app.view_data import _DAY_BAND_FILL, _FLOAT_CLASS_COLORS, _FRESHNESS_LABEL, _FRESHNESS_REASON_LABEL, _NIGHT_BAND_FILL, _activity_graph_data, _activity_graph_enriched, _augmentation_candidates, _augmentation_delta, _buffer_burn, _chain_sets, _comparison_rows, _cpm_path_label, _dag_hover, _date_ticks, _day_bands, _default_original_run_id, _disposition_rows, _fmt_clock, _gantt_rows, _graph_layout, _makespan_bar_rows, _mode_sweep_variants, _multi_gantt_rows, _provenance_rows, _replan_diff, _resource_util_rows, _saturated_skills, _scenario_hash_labels, _schedule_csv, _step_series, _sweep_rows, _task_neighbors, _task_slip, _window_preflight


def _render_plots(result, meta=None) -> None:
    """Gantt + per-skill resource utilization on ONE shared, scrollable time axis.

    Builds a single Plotly figure (``make_subplots`` with ``shared_xaxes=True``) so the Gantt
    (row 1) and each skill's demand-vs-available step chart (rows 2..) line up perfectly on
    the same "hours since project start" x-axis; a range slider on the bottom axis gives
    horizontal scrolling for long-horizon schedules. Fed by the streamlit-free ``_gantt_rows``
    / ``_resource_util_rows`` builders; Plotly is imported lazily (the discipline the former
    Altair charts followed) so the module still imports with neither Streamlit nor Plotly
    installed. The Plots tab needs Plotly present in the run environment.

    ``meta`` (the baseline ``PlanMeta``) opts in the wall-clock overlay: the bottom axis gets
    calendar date ticks, the horizon is banded into alternating calendar days (with day/night
    shift shading when ``working_hours_per_day < 24``), and each Gantt bar's hover names its
    start/end instant. Hours stay the axis scale throughout — dates are added alongside. Absent
    ``meta`` (or an un-anchored plan) leaves the original bare-hours rendering untouched."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    start = meta.start_date if meta is not None else None
    schedule = result.schedule
    g_rows = _gantt_rows(schedule)
    util = result.diagnostics.resource_utilization if result.diagnostics is not None else None
    u_rows = _resource_util_rows(util)
    skills = sorted({r["skill"] for r in u_rows})

    if not g_rows:
        st.caption("No scheduled activities to chart.")
    else:
        n_rows = 1 + len(skills)
        # Per-band PIXEL budget → row-height fractions + a matching figure height, so every skill
        # row keeps a readable, fixed band. The old ``[0.5, 0.5/n, …]`` split divided a fixed height
        # N ways, collapsing the lower skill rows to a few px each on resource-rich plans (example_30
        # has 11 skills) — the bottom row then vanished under the range slider. The Gantt gets a
        # taller band; skill rows scroll within the page when there are many.
        gantt_px, skill_px = 300, 120
        px = [gantt_px, *([skill_px] * len(skills))] if skills else [gantt_px]
        row_heights = [h / sum(px) for h in px]
        gap = min(0.03, 0.3 / max(n_rows - 1, 1))     # keep inter-row gaps from eating the rows
        fig = make_subplots(
            rows=n_rows, cols=1, shared_xaxes=True, vertical_spacing=gap,
            row_heights=row_heights,
            subplot_titles=["Gantt", *[f"{s} — crew" for s in skills]])

        # --- row 1: Gantt — one horizontal bar per activity ------------------
        for r in g_rows:
            clock = (f"<br>{_fmt_clock(r['start'], start)} → {_fmt_clock(r['end'], start)}"
                     if start is not None else "")
            fig.add_trace(
                go.Bar(
                    x=[r["end"] - r["start"]], base=[r["start"]], y=[r["task"]],
                    orientation="h", width=0.6,
                    marker_color=_FLOAT_CLASS_COLORS.get(r["float_class"], "#7f8c8d"),
                    marker_line_color="#111", marker_line_width=1.0,
                    opacity=1.0 if r["on_chain"] else 0.55, showlegend=False,
                    hovertemplate=(
                        f"<b>{r['task']}</b><br>start {r['start']:g}h · end {r['end']:g}h"
                        f" · dur {r['duration']:g}h{clock}<br>float {r['float_class'] or '—'}"
                        f"{' · on chain' if r['on_chain'] else ''}<extra></extra>")),
                row=1, col=1)
        fig.update_yaxes(autorange="reversed", row=1, col=1)  # first activity on top

        # Float-class color legend (the Gantt bars themselves carry no legend — one swatch per class
        # actually present, in severity order, as zero-data marker traces so they add no geometry).
        for fc, label in (("critical", "Critical — on constrained chain"),
                          ("zero_float", "Zero float"), ("positive_float", "Positive float"),
                          ("", "No float class")):
            if any((r["float_class"] or "") == fc for r in g_rows):
                fig.add_trace(
                    go.Scatter(x=[None], y=[None], mode="markers", name=label,
                               marker=dict(size=11, symbol="square",
                                           color=_FLOAT_CLASS_COLORS.get(fc, "#7f8c8d")),
                               showlegend=True, hoverinfo="skip"),
                    row=1, col=1)

        # --- rows 2..: one demand/available step chart per skill -------------
        for i, skill in enumerate(skills, start=2):
            xs, dem, avail = _step_series([r for r in u_rows if r["skill"] == skill])
            fig.add_trace(
                go.Scatter(x=xs, y=dem, mode="lines", line_shape="hv",
                           line_color="#3498db", fill="tozeroy",
                           fillcolor="rgba(52,152,219,0.35)", name="demand",
                           legendgroup="demand", showlegend=(i == 2)),
                row=i, col=1)
            fig.add_trace(
                go.Scatter(x=xs, y=avail, mode="lines", line_shape="hv",
                           line_color="#e67e22", line_dash="dash", name="available",
                           legendgroup="available", showlegend=(i == 2)),
                row=i, col=1)
            fig.update_yaxes(title_text="crew", rangemode="tozero", row=i, col=1)

        # No range slider: pinned to the bottom x-axis, it swallowed the last (thin) skill row's
        # y-axis on resource-rich plans. Native drag-to-zoom on the shared x-axis covers long horizons.
        # Wall-clock overlay (only with an anchor): label the shared bottom axis with calendar dates
        # and wash the horizon into alternating calendar days (+ day/night shift shading), so a manager
        # reads the schedule against real dates. The axis stays a real hours scale (tickmode="array" —
        # the house convention), so every bar/step position is unchanged.
        x_title = "hours since project start"
        if start is not None:
            starts = [r["start"] for r in g_rows] + [r["start_hour"] for r in u_rows]
            ends = [r["end"] for r in g_rows] + [r["end_hour"] for r in u_rows]
            min_h, max_h = min(starts, default=0.0), max(ends, default=0.0)
            for b in _day_bands(start, min_h, max_h, meta.working_hours_per_day,
                                meta.shift_start_hour):
                fill = (_NIGHT_BAND_FILL if b["kind"] == "night"
                        else _DAY_BAND_FILL[1] if b["kind"] == "day_odd" else _DAY_BAND_FILL[0])
                if fill == "rgba(0,0,0,0.00)":
                    continue                                   # transparent even-day: skip the shape
                # xref="x" + yref="paper": one rect spanning the full stacked height, aligned to the
                # shared x-axis (analog of add_hline's reference line; no add_vrect subplot precedent).
                fig.add_shape(type="rect", xref="x", yref="paper", x0=b["x0"], x1=b["x1"],
                              y0=0, y1=1, fillcolor=fill, line_width=0, layer="below")
            ticks = _date_ticks(start, min_h, max_h)
            if ticks["vals"]:
                fig.update_xaxes(tickmode="array", tickvals=ticks["vals"],
                                 ticktext=ticks["text"], row=n_rows, col=1)
                x_title = "date (hover shows hours since project start)"
        fig.update_xaxes(title_text=x_title, row=n_rows, col=1)
        fig.update_layout(
            height=int(sum(px) * 1.15) + 40, bargap=0.2,
            margin=dict(l=10, r=10, t=40, b=10),
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1))
        st.plotly_chart(fig, use_container_width=True)
        st.caption("Bar color = float class; faded bars are off the resource-constrained chain.")

    st.markdown("**Schedule**")
    _render_schedule_table(schedule, start)
    _render_schedule_export(schedule, start)

def _render_schedule_table(schedule, start=None) -> None:
    """The schedule as an on-screen table. With ``start`` (the project-start datetime) each
    activity gets ``start`` / ``end`` wall-clock columns beside the hour offsets; without it
    the historical hours-only table is unchanged."""
    def row(a) -> dict:
        r = {"task": a.task_id, "start (h)": a.start_hour}
        if start is not None:
            r["start"] = _fmt_clock(a.start_hour, start)
        r["end (h)"] = a.end_hour
        if start is not None:
            r["end"] = _fmt_clock(a.end_hour, start)
        r.update({
            "duration (h)": a.duration,
            "delay (h)": a.delay_hours,
            "float": a.float_class.value if a.float_class is not None else "",
            "on chain": "★" if a.on_constrained_chain else "",
            "description": a.description or "",
        })
        return r
    st.dataframe([row(a) for a in schedule.activities],
                 use_container_width=True, hide_index=True)

def _render_schedule_export(schedule, start=None) -> None:
    st.download_button(
        "Download schedule (CSV)",
        data=_schedule_csv(schedule, start),
        file_name="prism_schedule.csv",
        mime="text/csv",
    )

def _render_disposition_badge(disposition) -> None:
    overall = disposition.overall
    if overall is DispositionOverall.READY:
        st.success("✅ READY")
    elif overall is DispositionOverall.READY_WITH_WARNINGS:
        st.warning("⚠️ READY — with warnings")
    else:
        st.error("⛔ BLOCKED")

def _render_dependency_violations(diagnostics) -> None:
    """The dependency-feasibility verdict as a DISTINCT output (not the generic audit list): the
    engine's ``check_dependency_violations()`` result rides ``DiagnosticsDTO.dependency_violations``.
    A clean run states so explicitly (that is the point of a distinct check); violations get a red
    headline + the focused issue list in an open expander. (These issues also appear, undifferentiated,
    in the header's full 'Audit findings' expander — this section is the feasibility-focused view.)"""
    if diagnostics is None:
        return
    violations = diagnostics.dependency_violations
    if not violations:
        st.success("✅ No dependency violations.")
        return
    st.error(f"⛔ {len(violations)} dependency violation(s)")
    with st.expander("Dependency violations", expanded=True):
        _render_issues(violations)

def _render_provenance_freshness(result, freshness, reasons) -> None:
    """The freshness badge + the *why* (reason codes) as a caption, plus the full 10-field
    provenance record in a collapsed expander (an audit surface, not front-and-center)."""
    label = _FRESHNESS_LABEL.get(freshness, freshness.value)
    if reasons:
        why = "; ".join(_FRESHNESS_REASON_LABEL.get(r, r) for r in reasons)
        st.caption(f"Freshness: {label} — {why}")
    else:
        st.caption(f"Freshness: {label}")
    with st.expander("Provenance", expanded=False):
        st.dataframe(_provenance_rows(result.provenance),
                     use_container_width=True, hide_index=True)

def _render_results_header(result, session, baseline, run_config) -> None:
    """The persistent run summary shown above the tabs whenever a run is selected: disposition
    badge + headline metrics, with the 6-indicator disposition grid, provenance/freshness and
    audit findings tucked into expanders so the header stays compact. A non-COMPLETED run shows
    the failure and its diagnostics here (there is nothing to plot)."""
    st.subheader(f"Result — run `{result.run_id}`")
    if result.status is not RunResultStatus.COMPLETED:
        st.error(f"Run {result.status.value}.")
        _render_issues(result.issues, empty_msg="No diagnostics.")
        return

    s = result.schedule
    _render_disposition_badge(result.disposition)
    c1, c2, c3 = st.columns(3)
    c1.metric("Makespan (h)", f"{s.makespan_hours:g}")
    c2.metric("CPM lower bound (h)", f"{s.cpm_lower_bound_hours:g}")
    c3.metric("Optimism gap (h)", f"{s.optimism_gap_hours:g}")

    # Wall-clock reading of the two finish spans (makespan / CPM floor are offsets from the
    # project start, so they ARE finish instants): a manager reads a return-to-service date, not
    # an hour count. Hours stay the metrics above; this is the calendar companion. Anchor-guarded.
    start = baseline.content.meta.start_date if baseline is not None else None
    if start is not None:
        st.caption(
            f"Start {_fmt_clock(0.0, start)} · projected finish "
            f"**{_fmt_clock(s.makespan_hours, start)}** · earliest possible "
            f"{_fmt_clock(s.cpm_lower_bound_hours, start)}")

    # CPM (logical) critical path — the PATH behind the lower-bound number, distinct from the
    # resource-constrained chain the DAG/Gantt color red. Shown for any completed run.
    if s.cpm_critical_path:
        st.caption(f"Critical path (CPM): {_cpm_path_label(s.cpm_critical_path)}")

    # Dependency feasibility as its own verdict (distinct from the generic audit findings below).
    _render_dependency_violations(result.diagnostics)

    freshness, reasons = services.current_freshness_detail(
        result, baseline=baseline, scenario=session.get_scenario(), run_config=run_config)

    with st.expander("Disposition detail", expanded=False):
        st.dataframe(_disposition_rows(result.disposition),
                     use_container_width=True, hide_index=True)
    _render_provenance_freshness(result, freshness, reasons)  # freshness caption + provenance

    if result.issues:
        with st.expander(f"Audit findings ({len(result.issues)})", expanded=False):
            _render_issues(result.issues)

    if result.diagnostics is not None and result.diagnostics.fitness is not None:
        f = result.diagnostics.fitness
        st.caption(
            f"fitness: composite={f.composite:g} · makespan_ratio={f.makespan_ratio:g} · "
            f"delay_ratio={f.delay_ratio:g} · criticality_ratio={f.criticality_ratio:g} · "
            f"window_violations={f.n_window_violations}"
        )
        # Echo the custom weights that produced this composite — only when the selected run is
        # CURRENT (so run_config's weights ARE the run-time weights) and non-default (else no info;
        # a stale/different-config run is already flagged by the freshness badge above).
        w = run_config.evaluation_weights
        if w is not None and freshness is Freshness.CURRENT:
            st.caption(
                f"weights: makespan α={w.alpha:g} · delay β={w.beta:g} · "
                f"criticality γ={w.gamma:g} · window δ={w.delta:g}")

def _render_activity_graph(session, baseline, result=None) -> None:
    """The current schedule's activity/dependency DAG (Plotly network scatter): tasks as nodes,
    precedence links as edges, fed by the MATERIALIZED current schedule (a scenario's duration
    override / emergent task is reflected). When ``result`` is a COMPLETED run whose schedule
    matches the CURRENT lineage, the graph is ENRICHED — nodes colored by float class, a "Layer
    by" control lays them out (default **schedule**: x = actual start hour; or dependency depth /
    CPM ES / LS), with y = distance from the constrained spine in every mode; the run's contention
    arcs ride the tooltip/overlay; and a legend keys node colors + edge types. Otherwise it degrades
    to the structural pre-run graph. Labels are dropped on large plans (kept hover-only) so the
    picture stays legible."""
    import plotly.graph_objects as go

    start = baseline.content.meta.start_date if baseline is not None else None
    scenario = session.get_scenario()
    payload, warning = _current_schedule_payload(baseline, scenario)
    if warning:
        st.warning(warning)

    # Enrich only when a COMPLETED run's schedule matches the CURRENT lineage. run_config is
    # omitted from the compare (lineage only), so a config-only difference still enriches; only
    # a baseline/scenario change (STALE) suppresses. ``not warning`` covers the materialization
    # fallback, where the shown topology is the baseline rather than the run's scenario.
    enrich = (
        result is not None
        and result.status is RunResultStatus.COMPLETED
        and result.schedule is not None
        and not warning
        and services.current_freshness(
            result, baseline=baseline, scenario=scenario) is Freshness.CURRENT
    )

    layer_by = "schedule"
    if enrich:
        # Default to the SCHEDULE layout: x = each task's ACTUAL start hour (distinct starts remapped to
        # evenly-spaced columns so time-clustered tasks can't overlap — the tick labels carry the true
        # hour). In EVERY layout y = distance from the constrained spine: the gold CPM (logical) path AND
        # the resource-constrained chain both read as one straight horizontal SPINE at y=0, off-chain
        # tasks fan ABOVE it by slack (nearer-critical lower), unscheduled below. EARLIEST / LATEST start
        # put proportional CPM time on x (project start = 0) for when true distances matter — but the
        # schedule's ready-at-0 tasks pile into one x-column there. DEPENDENCY DEPTH uses structural
        # longest-path depth, which can DOUBLE BACK when a critical task is reached via a non-precedence
        # link (e.g. example_30's T007). All four stay on the picker.
        layer_by = st.selectbox(
            "Layer by", ["schedule", "es", "ls", "topo"], key="prism_dag_layer_by",
            format_func=lambda m: {"schedule": "Schedule time (actual start)",
                                   "es": "Earliest start (CPM)", "ls": "Latest start (CPM)",
                                   "topo": "Dependency depth"}[m])
        data = _activity_graph_enriched(payload, result.schedule, layer_by=layer_by, start=start)
    else:
        data = _activity_graph_data(payload)
        st.caption("Structural (pre-run) graph — no completed run selected for the current "
                   "schedule (or the selected run is stale).")

    nodes = data["nodes"]
    if not nodes:
        st.info("This plan has no activities to graph.")
        return
    by_id = {n["id"]: n for n in nodes}

    ex: list = []
    ey: list = []
    for src, dst in data["edges"]:
        ex += [by_id[src]["x"], by_id[dst]["x"], None]
        ey += [by_id[src]["y"], by_id[dst]["y"], None]

    fig = go.Figure()
    if ex:
        fig.add_trace(go.Scatter(x=ex, y=ey, mode="lines", line=dict(color="#b0b7c3", width=1),
                                 hoverinfo="skip", showlegend=False))
    # Resource-contention overlay: the arcs the constrained schedule ADDED beyond plan precedence,
    # drawn dashed-red beneath the nodes (endpoints already filtered to known ids by the builder).
    cx: list = []
    cy: list = []
    for src, dst in data.get("contention_edges", []):
        cx += [by_id[src]["x"], by_id[dst]["x"], None]
        cy += [by_id[src]["y"], by_id[dst]["y"], None]
    if cx:
        fig.add_trace(go.Scatter(x=cx, y=cy, mode="lines", hoverinfo="skip", showlegend=False,
                                 line=dict(color="#d62728", width=1, dash="dash")))
    # CPM (logical) critical-path overlay: the path behind the lower-bound number, drawn solid gold
    # beneath the nodes. Distinct from the red constrained-chain node coloring and the dashed-red
    # contention arcs. Endpoints already filtered to known ids by the enriched builder.
    px: list = []
    py: list = []
    for src, dst in data.get("cpm_path_edges", []):
        px += [by_id[src]["x"], by_id[dst]["x"], None]
        py += [by_id[src]["y"], by_id[dst]["y"], None]
    if px:
        fig.add_trace(go.Scatter(x=px, y=py, mode="lines", hoverinfo="skip", showlegend=False,
                                 line=dict(color="#f1c40f", width=2.5)))
    show_labels = len(nodes) <= 60          # cap labels; hover always carries the detail
    enriched = data.get("enriched", False)
    marker_color = [n["color"] for n in nodes] if enriched else "#1f77b4"
    fig.add_trace(go.Scatter(
        x=[n["x"] for n in nodes], y=[n["y"] for n in nodes],
        mode="markers+text" if show_labels else "markers",
        text=[n["label"] for n in nodes] if show_labels else None,
        textposition="top center", textfont=dict(size=11),
        marker=dict(size=18, color=marker_color, line=dict(color="#0d3b66", width=1)),
        hovertext=[_dag_hover(n) for n in nodes],
        hoverinfo="text", showlegend=False))
    # Legend (enriched only): the node trace uses a color ARRAY and the edges are single multi-point
    # traces, so neither can label itself — draw invisible PROXY traces (``x=[None]``) that carry the
    # legend swatches instead, one per element ACTUALLY drawn. Edge types first (line swatches), then
    # the node float classes present in this run (marker swatches, keyed off the exact node palette).
    if enriched:
        def _legend_line(name: str, color: str, dash=None, width=2):
            fig.add_trace(go.Scatter(x=[None], y=[None], mode="lines", name=name,
                                     line=dict(color=color, width=width, dash=dash)))

        def _legend_marker(name: str, color: str):
            fig.add_trace(go.Scatter(x=[None], y=[None], mode="markers", name=name,
                                     marker=dict(size=12, color=color,
                                                 line=dict(color="#0d3b66", width=1))))

        if ex:
            _legend_line("Precedence", "#b0b7c3", width=1)
        if px:
            _legend_line("CPM critical path", "#f1c40f", width=2.5)
        if cx:
            _legend_line("Contention arc", "#d62728", dash="dash", width=1)
        _CLASS_LABEL = {"critical": "Critical / constrained", "zero_float": "Zero float",
                        "positive_float": "Positive float", "": "Unscheduled"}
        present = {n.get("float_class") or "" for n in nodes}
        for key in ("critical", "zero_float", "positive_float", ""):
            if key in present:
                _legend_marker(_CLASS_LABEL[key], _FLOAT_CLASS_COLORS[key])
    # Sizing & scrolling. A DAG that fits the page renders squeeze-to-fit (full width, no scroll —
    # every current small example). A BIG one — an outage with hundreds of activities — is instead
    # sized to its NATURAL extent (px per time-column across, px per y-lane down) and dropped in a
    # fixed-height, ``overflow:auto`` container so a HORIZONTAL *and* a VERTICAL scroll bar engage:
    # the nodes keep a legible size and the user scrolls the panel rather than squinting at a graph
    # squeezed into the page width. ``x_columns`` is post-remap (even ordinals in schedule mode, real
    # CPM-time in es/ls), so its count is a fair width proxy for every mode. (No range-slider overview
    # bar — its squished full-graph thumbnail read as a confusing "second DAG" with every node atop.)
    COL_PX, LANE_PX, VIEWPORT_PX, FIT_W = 46, 36, 640, 1000
    cols = data.get("x_columns") or sorted({n["x"] for n in nodes})
    ys = [n["y"] for n in nodes]
    y_span = (max(ys) - min(ys)) if ys else 1.0
    natural_w = len(cols) * COL_PX
    # ~36 px per y-lane leaves room for a node's (top-centre) label to clear the marker one lane up —
    # the fix for labels landing on the node above in a fanned column. Same height in fit and scroll
    # mode; the 460 floor keeps small DAGs from spreading too thin.
    natural_h = max(460, int(LANE_PX * (y_span + 2)))
    overflow_x = enriched and natural_w > FIT_W
    overflow_y = enriched and natural_h > VIEWPORT_PX
    scroll = overflow_x or overflow_y
    # Schedule mode alone puts a measured quantity (start hour) on x, so reveal + label that axis;
    # the CPM/topology modes stay a pure node-graph with both axes hidden.
    # Schedule mode alone puts a measured quantity on x; when anchored its tick labels are calendar
    # dates (the enriched builder dated the x_ticks text in place), else the true start hour.
    sched_x_title = ("start date (project time, evenly spaced)" if start is not None
                     else "start hour (project time, evenly spaced)")
    _graph_layout(
        fig, height=natural_h, legend=enriched,
        x_title=sched_x_title if layer_by == "schedule" else None,
        x_ticks=data.get("x_ticks") if layer_by == "schedule" else None)
    if overflow_x:
        fig.update_layout(width=natural_w)               # explicit width > panel ⇒ horizontal scroll
    if enriched:
        # The legend keys the colors now; the caption carries only the POSITION reading and the one
        # honest caveat (a CPM-critical task can carry resource slack yet still sits on the spine,
        # because the spine is chain MEMBERSHIP, not float class — so the gold line never weaves).
        if layer_by == "schedule":
            _real = "date" if start is not None else "hour"
            x_note = ("**x = start " + _real + "** (distinct starts spaced *evenly*, not "
                      "proportionally — the tick labels carry the real " + _real + ")")
        else:
            x_note = ("**x = " + {"es": "earliest start", "ls": "latest start",
                                  "topo": "dependency depth"}[layer_by] + "**")
        st.caption(f"Position: {x_note}; **y = distance from the constrained spine** — the CPM path "
                   "and the resource-constrained chain share the straight centre line (y≈0), off-chain "
                   "tasks fan *above* it by slack (nearer-critical lower), unscheduled *below*. A task "
                   "can be CPM-critical yet carry resource slack — it still sits on the spine. Use "
                   "**Layer by** to switch the x-axis.")
    if data["has_cycle"]:
        st.warning("The dependency graph contains a cycle — the layout is approximate.")
    if scroll:
        # ``overflow:auto`` panel — the fixed height clips the tall extent (vertical scroll) and the
        # explicit figure width (set above) overflows the panel width (horizontal scroll). When only
        # the height overflows we still stretch to the panel width; +24px gutters the horizontal bar.
        panel_h = VIEWPORT_PX if overflow_y else natural_h + 24
        with st.container(height=panel_h):
            st.plotly_chart(fig, use_container_width=not overflow_x)
        st.caption(f"Large DAG — {len(nodes)} tasks across {len(cols)} time columns. "
                   "**Scroll inside the panel** (horizontal + vertical) to navigate; "
                   "zoom / reset with the toolbar.")
    else:
        st.plotly_chart(fig, use_container_width=True)

def _render_task_inspector(session, baseline, result) -> None:
    """Per-task drill-down — "why isn't this task starting sooner?" — built ENTIRELY from the
    selected run's output DTOs plus the current-schedule precedence edges (no engine call). A task
    selector, a summary (timing / CPM float / actual TF / crews), a slip decomposition (lateness vs
    CPM early start split into a resource-contention portion and a precedence/time-window/calendar
    portion), predecessor / successor slack-attribution tables with the finish-driving predecessor
    flagged, and a clearly-labeled AGGREGATE resource-pressure readout.

    Honesty boundaries (load-bearing): the summary and slip come from ``result.schedule`` alone and
    show regardless of freshness; the neighbor tables are gated on the run being CURRENT for the
    current schedule (so the plan's edges match the run). The resource-pressure line is aggregate
    demand≥capacity over the wait window, NOT attributed to this task, and the authoritative NAMED
    binding resource / delaying predecessor is a documented Tier-B follow-up (the engine computes it
    but does not surface it) — this panel never presents an aggregate reading, nor a contention
    overlap/coupling, as an authoritative per-task blocker."""
    schedule = result.schedule
    activities = schedule.activities
    if not activities:
        st.info("This run scheduled no activities to inspect.")
        return
    by_task = {a.task_id: a for a in activities}
    task_id = st.selectbox("Task", [a.task_id for a in activities], key="prism_inspector_task")
    activity = by_task[task_id]

    # --- summary: self-consistent from the run's own schedule; shown regardless of freshness -----
    start = baseline.content.meta.start_date if baseline is not None else None
    if activity.description:
        st.caption(activity.description)
    c1, c2, c3 = st.columns(3)
    c1.metric("Start (h)", f"{activity.start_hour:g}")
    c2.metric("End (h)", f"{activity.end_hour:g}")
    c3.metric("Duration (h)", f"{activity.duration:g}")

    def _h(v):
        return "—" if v is None else f"{v:g}"

    # Wall-clock companion for the two datable instants (start/end) + the CPM ES/LS instants;
    # duration/slack/TF stay hours. Anchor-guarded — hours remain the metrics/caption above.
    if start is not None:
        st.caption(
            f"Wall-clock — start **{_fmt_clock(activity.start_hour, start)}** · "
            f"end **{_fmt_clock(activity.end_hour, start)}**  ·  "
            f"ES {_fmt_clock(activity.es_hours, start) or '—'} · "
            f"LS {_fmt_clock(activity.ls_hours, start) or '—'} (CPM)")

    st.caption(
        f"CPM: ES {_h(activity.es_hours)} · LS {_h(activity.ls_hours)} · "
        f"slack {_h(activity.cpm_slack_hours)} (h)  ·  actual TF {_h(activity.tf_actual_hours)} h  ·  "
        f"float **{activity.float_class.value if activity.float_class is not None else '—'}**"
        f"{'  ·  on constrained chain' if activity.on_constrained_chain else ''}")
    crews = ";".join(f"{r.skill_type}:{r.crew_count}" for r in activity.actual_resources)
    st.caption(f"Assigned crews: {crews or '—'}")

    # --- slip decomposition (lateness vs CPM early start) ----------------------------------------
    slip = _task_slip(activity)
    if slip["lateness_vs_es"] is None:
        st.caption("No CPM early start recorded for this task — slip decomposition unavailable.")
    elif slip["lateness_vs_es"] <= 0:
        clk = f", {_fmt_clock(activity.start_hour, start)}" if start is not None else ""
        st.success(f"Starts at its CPM-earliest ({activity.start_hour:g} h{clk}) — no slip.")
    else:
        st.markdown(
            f"**Slip:** started {activity.start_hour:g} h vs CPM-earliest {activity.es_hours:g} h "
            f"→ **{slip['lateness_vs_es']:g} h late** = {slip['contention_delay']:g} h waiting on "
            f"resources + {slip['other_gating']:g} h predecessor / time-window / calendar gating.")

    # --- predecessor / successor slack attribution (needs the plan's edges to match the run) -----
    scenario = session.get_scenario()
    payload, warning = _current_schedule_payload(baseline, scenario)
    current = (
        not warning
        and services.current_freshness(
            result, baseline=baseline, scenario=scenario) is Freshness.CURRENT
    )
    if not current:
        st.caption("Dependency attribution hidden — the selected run isn't current for the current "
                   "schedule (re-run, or revert edits, to align them).")
    else:
        neighbors = _task_neighbors(payload, schedule, task_id, start=start)
        preds, succs = neighbors["predecessors"], neighbors["successors"]

        def _prow(p) -> dict:
            r = {"★": "★" if p["is_driver"] else "", "task": p["task_id"],
                 "lag (h)": p["lag_hours"], "end (h)": p["end_hour"]}
            if start is not None:
                r["end"] = p["end_clock"]
            r["FS-ready (h)"] = p["fs_ready"]
            if start is not None:
                r["FS-ready"] = p["fs_ready_clock"]
            r.update({"CPM slack (h)": p["cpm_slack_hours"],
                      "actual TF (h)": p["tf_actual_hours"], "float": p["float_class"] or ""})
            return r

        def _srow(s) -> dict:
            r = {"task": s["task_id"], "lag (h)": s["lag_hours"], "start (h)": s["start_hour"]}
            if start is not None:
                r["start"] = s["start_clock"]
            r.update({"CPM slack (h)": s["cpm_slack_hours"], "actual TF (h)": s["tf_actual_hours"],
                      "float": s["float_class"] or ""})
            return r

        st.markdown("**Predecessors**")
        if not preds:
            st.caption("None — this task has no predecessors in the current plan.")
        else:
            st.dataframe([_prow(p) for p in preds],
                         use_container_width=True, hide_index=True)
            drivers = [p["task_id"] for p in preds if p["is_driver"]]
            if drivers:
                st.caption("★ finish-driving predecessor(s) — latest finish-to-start ready time, "
                           "the finish that gated this task's eligibility: " + ", ".join(drivers) + ".")
        st.markdown("**Successors**")
        if not succs:
            st.caption("None — nothing in the current plan depends on this task.")
        else:
            st.dataframe([_srow(s) for s in succs],
                         use_container_width=True, hide_index=True)

    # --- aggregate resource pressure over the wait window (heuristic, NOT task-attributed) -------
    if activity.delay_hours and activity.delay_hours > 0:
        util = result.diagnostics.resource_utilization if result.diagnostics is not None else None
        lo = activity.start_hour - activity.delay_hours
        hot = _saturated_skills(util, lo, activity.start_hour)
        if hot:
            st.caption(
                f"Over its {activity.delay_hours:g} h resource wait ([{lo:g}, "
                f"{activity.start_hour:g}) h) these pools were at/over capacity: **{', '.join(hot)}** "
                "— aggregate demand ≥ capacity during the wait, NOT attributed to this task.")
        elif util is not None:
            st.caption(
                f"No pool was at capacity over its resource wait ([{lo:g}, {activity.start_hour:g}) "
                f"h) — the {activity.delay_hours:g} h wait isn't explained by aggregate saturation.")
        st.caption("The authoritative NAMED binding resource / delaying predecessor is a deferred "
                   "Tier-B item — the engine computes it but does not surface it yet.")

def _render_chain_sets(result) -> None:
    """Within-run overlap of the selected COMPLETED run's three criticality sets — the CPM logical
    critical path, the resource-constrained chain, and the zero-float set. Schedule-only, shown
    regardless of freshness (reads ``result.schedule`` alone, like the inspector's summary/slip):
    three size metrics, the CPM-vs-constrained partition with the resource-vs-logic leverage-point
    framing, and a per-task membership table with a roster FILTER (Any critical set / All activities /
    On the CPM path / On the resource chain) that narrows only the table — the metrics and partition
    caption stay whole-run facts. This QUANTIFIES membership — the Activity DAG already *draws* the two
    chains; here we name the tasks that are critical because of resource contention rather than
    precedence (on the constrained chain but off the CPM path — the true leverage points)."""
    schedule = result.schedule
    if not schedule.activities:
        st.info("This run scheduled no activities to analyze.")
        return
    cs = _chain_sets(schedule)
    c1, c2, c3 = st.columns(3)
    c1.metric("CPM path", cs["n_cpm"])
    c2.metric("Constrained chain", cs["n_constrained"])
    c3.metric("Zero-float set", cs["n_zero_tf"])
    if cs["only_constrained"]:
        st.markdown(f"**Resource leverage points ({len(cs['only_constrained'])}):** "
                    f"{', '.join(cs['only_constrained'])}")
        st.caption("On the resource-constrained chain but NOT the CPM logical path — critical because "
                   "of resource contention, not precedence. Adding crew or re-sequencing here moves the "
                   "makespan; a classic CPM read misses them.")
    else:
        st.caption("The constrained chain and CPM path coincide — no resource-only leverage points; "
                   "precedence logic drives the schedule.")
    st.caption(f"Both (precedence + resources): {len(cs['both'])} · only CPM (precedence-critical, "
               f"resources don't gate): {len(cs['only_cpm'])} · only constrained (resource-driven): "
               f"{len(cs['only_constrained'])}.")
    # Table filter: which roster to LIST. The metrics + partition caption above are whole-run facts
    # and stay fixed; this narrows only the per-task table. Every row keeps all three membership
    # columns, so the CPM-vs-resource overlap stays legible inside any filtered view.
    all_rows = cs["all_rows"]
    ANY, ALL, CPM, RES = ("Any critical set", "All activities", "On the CPM path",
                          "On the resource chain")
    choice = st.radio("Show", (ANY, ALL, CPM, RES), index=0, horizontal=True,
                      key="prism_chain_filter",
                      help="'Any critical set' = on the CPM path, the resource chain, OR zero-float "
                           "(the union — a task can be resource-tight without being on either chain).")
    if choice == ALL:
        shown = all_rows
    elif choice == CPM:
        shown = [r for r in all_rows if r["on_cpm"]]
    elif choice == RES:
        shown = [r for r in all_rows if r["on_constrained"]]
    else:  # ANY = CPM ∪ resource chain ∪ zero-float (the default; matches the prior union view)
        shown = [r for r in all_rows if r["on_cpm"] or r["on_constrained"] or r["zero_tf"]]
    st.caption(f"Showing {len(shown)} of {len(all_rows)} scheduled activities.")
    st.dataframe(
        [{"task": r["task_id"], "CPM path": "✓" if r["on_cpm"] else "",
          "constrained": "✓" if r["on_constrained"] else "", "zero-float": "✓" if r["zero_tf"] else "",
          "float": r["float_class"] or "", "actual TF (h)": r["tf_actual_hours"]}
         for r in shown],
        use_container_width=True, hide_index=True)

def _render_window_preflight(session, baseline, result) -> None:
    """Per-task regulatory time-window pre-flight for the selected COMPLETED run: each scheduled task's
    start/end checked against its AUTHORED windows (fit ANY one window + a 1 ms grace — the engine's
    rule), computed directly from the schedule so it is always available and structured per task (the
    DTOs otherwise carry only an aggregate violation count / free-text audit strings). FRESHNESS-GATED
    like the inspector's neighbor tables: it fuses the plan's windows with the run's scheduled times, so
    it is hidden unless the run is CURRENT for the current schedule (else new windows would be checked
    against old scheduled times)."""
    schedule = result.schedule
    if not schedule.activities:
        st.info("This run scheduled no activities to check.")
        return
    start = baseline.content.meta.start_date if baseline is not None else None
    scenario = session.get_scenario()
    payload, warning = _current_schedule_payload(baseline, scenario)
    current = (
        not warning
        and services.current_freshness(result, baseline=baseline, scenario=scenario)
        is Freshness.CURRENT
    )
    if not current:
        st.caption("Time-window pre-flight hidden — the selected run isn't current for the current "
                   "schedule (re-run, or revert edits, to align the scheduled times with the plan's "
                   "windows).")
        return
    pf = _window_preflight(payload, schedule, start)
    if pf["n_windowed"] == 0:
        st.info("No task in this plan declares a regulatory time window — nothing to pre-flight.")
        return
    c1, c2 = st.columns(2)
    c1.metric("Windowed tasks", pf["n_windowed"])
    c2.metric("Window violations", pf["n_violations"])
    if pf["n_violations"] == 0:
        st.success(f"All {pf['n_windowed']} windowed task(s) fit an authored time window.")
    else:
        st.warning(f"**{pf['n_violations']} task(s) violate their time window(s):** "
                   f"{', '.join(pf['violations'])} — scheduled outside every authored window "
                   "(start before earliest, or finish after latest).")
    def _wrow(r) -> dict:
        d = {"task": r["task_id"], "fits": "✓" if r["fits"] else "✗", "start (h)": r["start_hour"]}
        if start is not None:
            d["start"] = r["start_clock"]
        d["end (h)"] = r["end_hour"]
        if start is not None:
            d["end"] = r["end_clock"]
        d["nearest window"] = f"[{r['best_earliest']:g}–{r['best_latest']:g}]"
        if start is not None:
            d["nearest window (dates)"] = f"[{r['best_earliest_clock']} – {r['best_latest_clock']}]"
        d.update({"start early (h)": r["start_short"] or "", "finish late (h)": r["end_over"] or "",
                  "# windows": r["n_windows"], "all windows": r["windows"]})
        if start is not None:
            d["all windows (dates)"] = r["windows_clock"]
        return d
    st.dataframe([_wrow(r) for r in pf["rows"]], use_container_width=True, hide_index=True)
    anchor = ("Windows are hours from outage start, with wall-clock date companions alongside."
              if start is not None else "Windows are hours from outage start (not dates).")
    st.caption("A task is compliant if it fits ANY one of its authored windows (start ≥ earliest and "
               "finish ≤ latest), matching the engine's post-run audit with a 1 ms grace. " + anchor +
               " Computed directly from the schedule — available without running the full audit; the "
               "DTOs otherwise expose only an aggregate count.")

# --- Phase-4 chart helpers: the deferred visual half shared by the three orchestration views. Both
#     take the same ``labeled_results`` primitive — a list of ``(label, RunResult)`` — so Compare /
#     Augment / Sweep feed them from the DTOs they already hold. Plotly is imported lazily (the
#     _render_plots discipline) so the module still imports with neither Streamlit nor Plotly present;
#     the pure ``_makespan_bar_rows`` / ``_multi_gantt_rows`` builders do the streamlit-free shaping. ---
def _render_makespan_bars(labeled_results, start=None) -> None:
    """Overlaid makespan bar chart: one stacked horizontal bar per run — a CPM lower-bound floor plus
    the optimism-gap segment on top, so the total width is the makespan and the split shows how much is
    the irreducible critical-path floor vs resource-induced slack. The shortest bar(s) are outlined
    green and flagged. Runs that did not complete (no schedule) are named in a caption, not charted.

    ``start`` (the project-start datetime) opts in the wall-clock companions: the CPM-floor hover names
    its floor-finish instant and each bar's makespan annotation names its projected-finish date. The
    x-axis stays a bare hours scale (the optimism-gap segment is a span); hours remain everywhere."""
    import plotly.graph_objects as go

    rows = _makespan_bar_rows(labeled_results, start)
    charted = [r for r in rows if r["makespan_hours"] is not None]
    if not charted:
        st.caption("No completed runs to chart.")
        return

    labels = [r["label"] for r in charted]
    line_colors = ["#2ecc71" if r["is_best"] else "#111" for r in charted]
    line_widths = [2.5 if r["is_best"] else 1.0 for r in charted]
    fig = go.Figure()
    floor_hover = "%{y}<br>CPM lower bound %{x:g} h"
    if start is not None:
        floor_hover += " (%{customdata})"
    fig.add_trace(go.Bar(
        y=labels, x=[r["cpm_lower_bound_hours"] for r in charted], orientation="h", name="CPM floor",
        marker_color="#3498db", marker_line_color=line_colors, marker_line_width=line_widths,
        customdata=([r["cpm_lower_bound_clock"] for r in charted] if start is not None else None),
        hovertemplate=floor_hover + "<extra></extra>"))
    fig.add_trace(go.Bar(
        y=labels, x=[r["optimism_gap_hours"] for r in charted], orientation="h", name="optimism gap",
        marker_color=_FLOAT_CLASS_COLORS["zero_float"], marker_line_color=line_colors,
        marker_line_width=line_widths,
        hovertemplate="%{y}<br>optimism gap %{x:g} h<extra></extra>"))
    for r in charted:  # makespan total at each bar's end; the shortest is flagged
        clk = f" ({r['makespan_clock']})" if (start is not None and r.get("makespan_clock")) else ""
        label_txt = f"  {r['makespan_hours']:g} h{clk}"
        if r["is_best"]:
            label_txt += " ◄ shortest"
        fig.add_annotation(
            x=r["makespan_hours"], y=r["label"], xanchor="left", showarrow=False,
            text=label_txt,
            font=dict(color="#2ecc71" if r["is_best"] else "#444"))
    fig.update_layout(
        barmode="stack", height=90 + 46 * len(charted), margin=dict(l=10, r=90, t=30, b=10),
        xaxis_title="hours since project start",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1))
    fig.update_yaxes(autorange="reversed")  # first run on top
    st.plotly_chart(fig, use_container_width=True)

    dropped = [r["label"] for r in rows if r["makespan_hours"] is None]
    if dropped:
        st.caption(f"Not charted (no schedule): {', '.join(dropped)}.")

def _render_multi_gantt(labeled_results, meta=None) -> None:
    """Aligned multi-run Gantt: one faceted subplot per run over the shared "hours since project start"
    x-axis (every run's times are hour-offsets from 0, so no alignment transform is needed), bars
    colored by float class exactly as the single-run Plots Gantt and a range slider on the bottom axis.
    Runs with no scheduled activities (a FAILED run, or an empty schedule) are named in a caption, not
    faceted.

    ``meta`` (the baseline ``PlanMeta``) opts in the wall-clock overlay — the twin of the single-run
    Plots Gantt: each bar's hover names its start/end instant, the shared bottom axis gets calendar
    date ticks, and the horizon is washed into alternating calendar days (+ day/night shift shading
    when ``working_hours_per_day < 24``). The axis stays a real hours scale (tickmode="array"); absent
    ``meta`` the original bare-hours rendering is untouched."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    start = meta.start_date if meta is not None else None
    rows = _multi_gantt_rows(labeled_results, start)
    labels = list(dict.fromkeys(r["run_label"] for r in rows))  # facet order = run order, deduped
    if not labels:
        st.caption("No scheduled activities to chart.")
        return

    n = len(labels)
    fig = make_subplots(rows=n, cols=1, shared_xaxes=True, vertical_spacing=0.06,
                        subplot_titles=labels)
    for i, label in enumerate(labels, start=1):
        for r in (row for row in rows if row["run_label"] == label):
            clock = (f"<br>{r['start_clock']} → {r['end_clock']}" if r.get("start_clock") else "")
            fig.add_trace(
                go.Bar(
                    x=[r["end"] - r["start"]], base=[r["start"]], y=[r["task"]],
                    orientation="h", width=0.6,
                    marker_color=_FLOAT_CLASS_COLORS.get(r["float_class"], "#7f8c8d"),
                    marker_line_color="#111", marker_line_width=1.0,
                    opacity=1.0 if r["on_chain"] else 0.55, showlegend=False,
                    hovertemplate=(
                        f"<b>{r['task']}</b><br>start {r['start']:g}h · end {r['end']:g}h"
                        f" · dur {r['duration']:g}h{clock}<br>float {r['float_class'] or '—'}"
                        f"{' · on chain' if r['on_chain'] else ''}<extra></extra>")),
                row=i, col=1)
        fig.update_yaxes(autorange="reversed", row=i, col=1)  # first activity on top
    # Wall-clock overlay (only with an anchor): date the shared bottom axis and wash the horizon into
    # alternating calendar days (+ day/night shift shading) — the twin of the single-run Plots Gantt.
    # xref="x" + yref="paper" spans the full stacked height over the shared x-axis (same idiom as
    # _render_plots). The axis stays a real hours scale, so every bar position is unchanged.
    x_title = "hours since project start"
    if start is not None and rows:
        min_h = min(r["start"] for r in rows)
        max_h = max(r["end"] for r in rows)
        for b in _day_bands(start, min_h, max_h, meta.working_hours_per_day, meta.shift_start_hour):
            fill = (_NIGHT_BAND_FILL if b["kind"] == "night"
                    else _DAY_BAND_FILL[1] if b["kind"] == "day_odd" else _DAY_BAND_FILL[0])
            if fill == "rgba(0,0,0,0.00)":
                continue                                   # transparent even-day: skip the shape
            fig.add_shape(type="rect", xref="x", yref="paper", x0=b["x0"], x1=b["x1"],
                          y0=0, y1=1, fillcolor=fill, line_width=0, layer="below")
        ticks = _date_ticks(start, min_h, max_h)
        if ticks["vals"]:
            fig.update_xaxes(tickmode="array", tickvals=ticks["vals"],
                             ticktext=ticks["text"], row=n, col=1)
            x_title = "date (hover shows hours since project start)"
    fig.update_xaxes(title_text=x_title, row=n, col=1)
    fig.update_xaxes(rangeslider=dict(visible=True, thickness=0.06), row=n, col=1)
    fig.update_layout(height=120 + 160 * n, bargap=0.2, margin=dict(l=10, r=10, t=40, b=10))
    st.plotly_chart(fig, use_container_width=True)

    charted = set(labels)
    dropped = [lbl for lbl, _r in labeled_results if lbl not in charted]
    if dropped:
        st.caption(f"Not charted (no scheduled activities): {', '.join(dropped)}.")

def _render_run_comparison(session, baseline, run_config) -> None:
    """Side-by-side diff of 2..N stored runs (Phase-4 keystone) — the first consumer of
    ``session.list_run_results()``. A keyed multiselect picks the runs; the table shows makespan /
    CPM lower bound / optimism gap / fitness / disposition / status, each row labeled by resolving its
    provenance ``scenario_delta_hash`` back to a scenario name (or "Baseline"), plus a freshness column
    relative to the CURRENTLY selected baseline / scenario / run config. GUI-only: every metric is read
    off the stored ``RunResult`` DTOs — no engine call, no session-API change. Freshness is computed
    here (it needs ``services``) and handed to the pure ``_comparison_rows`` as a ``{run_id: Freshness}``
    map so the view-data layer stays ``st``/``services``-free."""
    runs = session.list_run_results()
    if len(runs) < 2:
        st.info("Run at least two schedules to compare them here (sidebar → Run).")
        return

    # Wall-clock anchor (dual, never replace): the comparison table + makespan bars + aligned Gantt
    # gain finish-date companions when the baseline carries a start_date. start=None ⇒ hours only.
    start = baseline.content.meta.start_date if baseline is not None else None
    scenario_labels = _scenario_hash_labels(session.list_scenarios())

    def _label(run_id):
        r = session.get_run_result(run_id)
        h = r.provenance.scenario_delta_hash if r is not None else None
        scen = "Baseline" if h is None else scenario_labels.get(h, f"scenario {h[:8]}")
        return f"{run_id} · {scen}"

    ids = [r.run_id for r in runs]
    chosen = st.multiselect(
        "Runs to compare", ids, default=ids[-2:], format_func=_label, key="prism_compare_runs")
    if len(chosen) < 2:
        st.info("Select at least two runs to compare.")
        return

    selected = [r for r in (session.get_run_result(rid) for rid in chosen) if r is not None]
    scenario = session.get_scenario()
    freshness_by_run = {
        r.run_id: services.current_freshness_detail(
            r, baseline=baseline, scenario=scenario, run_config=run_config)[0]
        for r in selected
    }
    st.dataframe(
        _comparison_rows(selected, scenario_labels, freshness_by_run, start=start),
        use_container_width=True, hide_index=True)
    st.caption(
        "Freshness is relative to the currently selected baseline / scenario / run config. A scenario "
        "label of “scenario <hash>” means that scenario was edited or removed since the run.")
    for r in selected:
        with st.expander(f"Provenance — run `{r.run_id}`", expanded=False):
            st.dataframe(_provenance_rows(r.provenance), use_container_width=True, hide_index=True)

    # --- charts: overlaid makespan bars + an aligned multi-run Gantt over the compared runs ---
    labeled = [(_label(r.run_id), r) for r in selected]
    st.markdown("**Makespan**")
    _render_makespan_bars(labeled, start=start)
    with st.expander("Aligned Gantt", expanded=False):
        _render_multi_gantt(labeled, meta=baseline.content.meta if baseline is not None else None)

def _render_replan_vs_original(session, baseline, result, run_config) -> None:
    """Original-vs-replanned comparison (Phase-5 Row 2, Results **Replan vs original** segment): show
    the selected REPLAN run beside an analyst-picked ORIGINAL run and surface the RESIDUAL — which work
    froze at the as-of hour T, which rescheduled, and how far the tail moved. The original defaults to
    the replan's matching from-hour-0 baseline (same effective-plan + run-config hash → its frozen
    prefix aligns byte-for-byte, so the tail is a clean counterfactual of the deltas applied at T); the
    analyst can pick any other completed run, with a caption calling out when the pick does not share
    the replan's plan/config. ``result`` is guaranteed COMPLETED with a ``checkpoint_hour`` by the
    dispatch gate. GUI-only: every number is read off the stored ``RunResult`` DTOs — no engine call, no
    session-API change (mirrors ``_render_run_comparison``, reusing its label + chart helpers)."""
    T = result.provenance.checkpoint_hour
    # Wall-clock anchor (dual, never replace): the as-of T captions, headline delta, per-task residual,
    # makespan bars and aligned Gantt gain date companions when start_date is set. start=None ⇒ hours only.
    start = baseline.content.meta.start_date if baseline is not None else None
    _asof_clk = f" ({_fmt_clock(T, start)})" if start is not None else ""
    runs = session.list_run_results()
    candidates = [r for r in runs
                  if r.run_id != result.run_id and r.status is RunResultStatus.COMPLETED]
    if not candidates:
        st.info("Run a baseline schedule first (sidebar → Run), then compare the replan against it.")
        return

    scenario_labels = _scenario_hash_labels(session.list_scenarios())

    def _label(run_id):
        r = session.get_run_result(run_id)
        h = r.provenance.scenario_delta_hash if r is not None else None
        scen = "Baseline" if h is None else scenario_labels.get(h, f"scenario {h[:8]}")
        return f"{run_id} · {scen}"

    ids = [r.run_id for r in candidates]
    default_id = _default_original_run_id(runs, result)
    default_index = ids.index(default_id) if default_id in ids else 0
    chosen = st.selectbox(
        "Original run", ids, index=default_index, format_func=_label,
        key="prism_replan_vs_original")
    original = session.get_run_result(chosen)
    if original is None:
        st.info("The selected original run is no longer available.")
        return

    # Comparability: the residual is a clean counterfactual only when the original shares the replan's
    # starting plan + run config (then the frozen prefix is byte-identical, so the tail isolates T's deltas).
    same_plan = original.provenance.effective_plan_hash == result.provenance.effective_plan_hash
    same_config = original.provenance.run_config_hash == result.provenance.run_config_hash
    if same_plan and same_config:
        st.caption(f"Comparing the replan (as-of hour {T:g} h{_asof_clk}) against a matching original run "
                   "— the frozen prefix aligns, so the tail is a clean residual of the deltas applied at T.")
    else:
        differ = " and ".join(
            w for w, ok in (("plan", same_plan), ("run config", same_config)) if not ok)
        st.warning(f"The selected original differs in {differ} from the replan, so the frozen prefix "
                   "will not align — the per-task deltas below are not a clean counterfactual.")

    # Headline metric delta (before = original, after = replan).
    st.markdown("**Headline metrics**")
    st.dataframe(_augmentation_delta(original, result, start=start),
                 use_container_width=True, hide_index=True)

    # The residual: per-task frozen/rescheduled split + slip.
    d = _replan_diff(original.schedule, result.schedule, T, start=start)
    st.markdown("**Per-task residual**")
    st.caption(
        f"{d['n_frozen']} frozen · {d['n_rescheduled']} rescheduled · {d['n_moved']} moved · "
        f"{d['n_emergent']} emergent · {d['n_dropped']} dropped "
        f"(frozen = starts before the as-of hour {T:g} h{_asof_clk}).")
    st.dataframe(d["rows"], use_container_width=True, hide_index=True)

    # Provenance for both runs (the replan side carries the "As-of hour" row).
    for tag, r in (("original", original), ("replan", result)):
        with st.expander(f"Provenance — {tag} run `{r.run_id}`", expanded=False):
            st.dataframe(_provenance_rows(r.provenance), use_container_width=True, hide_index=True)

    # Charts: overlaid makespan bars + an aligned Gantt (mirrors Compare runs).
    labeled = [("Original", original), ("Replanned", result)]
    st.markdown("**Makespan**")
    _render_makespan_bars(labeled, start=start)
    with st.expander("Aligned Gantt", expanded=False):
        _render_multi_gantt(labeled, meta=baseline.content.meta if baseline is not None else None)

def _render_buffer_burn(session) -> None:
    """Buffer-consumption early-warning monitoring (Phase-5 Row 3, Results **Buffer burn** segment):
    track, across the plan-of-record baseline and its successive replans, how the projected finish is
    burning against the committed finish — the temporal leading indicator, not a single snapshot. Like
    *Compare runs* / *Sweep* this is a **history** view over ``session.list_run_results()``, NOT gated on
    the selected run. "Buffer" here is the schedule's margin vs. the plan-of-record makespan ``M0`` (the
    session's first completed from-hour-0 baseline) — there is no authored deadline and no CCPM project
    buffer in the DTOs (that is Phase 6). GUI-only: every number is read off stored ``RunResult`` DTOs
    via the pure ``_buffer_burn`` builder — no engine call, no session-API change.

    Under a rolling plan of record the burn family is the EXPLICIT adopted chain (anchor + the
    adopted runs in T-order), not the implicit "every replan sharing the effective hash" — so the
    trend tracks the committed plan of record, never the rejected counterfactual replans (which all
    share the baseline-mirror effective hash under rolling PoR). No PoR ⇒ the implicit family."""
    d = _buffer_burn(session.list_run_results(),
                     chain_run_ids=_por_chain_run_ids(session.get_plan_of_record()))
    if d["baseline_run_id"] is None:
        st.info("Run a baseline schedule (sidebar → Run) to anchor buffer monitoring, then run replans "
                "(Replan page) to track how the projected finish burns against it.")
        return

    m0 = d["baseline_makespan"]
    latest = d["latest_makespan_hours"]
    slip = latest - m0
    c1, c2, c3 = st.columns(3)
    c1.metric("Plan-of-record finish", f"{m0:g} h")
    c2.metric("Latest projected finish", f"{latest:g} h")
    c3.metric("Slippage", f"{slip:+g} h", delta=f"{slip:+g} h", delta_color="inverse")

    # Wall-clock reading of the two finish spans (both are hours-from-start offsets): the
    # committed return-to-service date vs. the latest projection. Anchor from the session baseline.
    _bl = session.get_baseline()
    start = _bl.content.meta.start_date if _bl is not None else None
    if start is not None:
        st.caption(f"Plan-of-record finish **{_fmt_clock(m0, start)}** · latest projected finish "
                   f"**{_fmt_clock(latest, start)}**")

    status = d["overall_status"]
    if status == "at_risk":
        st.error(f"⛔ At risk — projected finish has slipped {slip:+g} h vs the plan of record.")
    elif status == "watch":
        st.warning(f"🟠 Watch — projected finish has slipped {slip:+g} h vs the plan of record.")
    else:  # on_track / n/a
        st.success(f"✅ On track — projected finish is {slip:+g} h vs the plan of record.")

    if d["n_replans"] == 0:
        st.caption("No replans of this baseline yet — run a replan (Replan page → Run replan) to start "
                   "tracking buffer burn; the row below is the reference finish.")

    st.dataframe(d["rows"], use_container_width=True, hide_index=True)

    # Finish-trajectory chart: projected finish vs the as-of hour, against the M0 reference + CPM floor.
    rows = d["rows"]
    if len(rows) >= 2:
        import plotly.graph_objects as go
        xs = [r["as_of_hour"] for r in rows]
        fin = [r["makespan_hours"] for r in rows]
        cpm = [r["cpm_lower_bound_hours"] for r in rows]
        # Wall-clock companions (only with an anchor): both axes are hours-from-start, so as-of and
        # projected-finish both read as dates. customdata carries the formatted instants into hover.
        as_of_c = [_fmt_clock(x, start) for x in xs] if start is not None else [""] * len(xs)
        fin_c = [_fmt_clock(y, start) for y in fin] if start is not None else [""] * len(fin)
        cpm_c = [_fmt_clock(y, start) for y in cpm] if start is not None else [""] * len(cpm)
        por_label = f"plan of record {m0:g} h" + (f" ({_fmt_clock(m0, start)})" if start is not None else "")
        fig = go.Figure()
        fig.add_hline(y=m0, line=dict(color="#7f8c8d", dash="dash"),
                      annotation_text=por_label, annotation_position="top left")
        fig.add_trace(go.Scatter(
            x=xs, y=fin, mode="lines+markers",
            name="projected finish", line=dict(color="#e67e22", width=2),
            customdata=list(zip(as_of_c, fin_c)),
            hovertemplate="as-of %{x:g} h (%{customdata[0]})<br>"
                          "projected finish %{y:g} h (%{customdata[1]})<extra></extra>"))
        fig.add_trace(go.Scatter(
            x=xs, y=cpm, mode="lines+markers",
            name="CPM lower bound", line=dict(color="#3498db", width=1.5, dash="dot"),
            customdata=list(zip(as_of_c, cpm_c)),
            hovertemplate="as-of %{x:g} h (%{customdata[0]})<br>"
                          "CPM lower bound %{y:g} h (%{customdata[1]})<extra></extra>"))
        fig.update_layout(
            height=340, margin=dict(l=10, r=10, t=30, b=10),
            xaxis_title="as-of hour (outage progression)", yaxis_title="hours since project start",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1))
        # Calendar tick labels on both hours axes (tickmode="array"; the axes stay numeric hours).
        if start is not None:
            xt = _date_ticks(start, min(xs), max(xs))
            if xt["vals"]:
                fig.update_xaxes(tickmode="array", tickvals=xt["vals"], ticktext=xt["text"])
            yv = fin + cpm + [m0]
            yt = _date_ticks(start, min(yv), max(yv))
            if yt["vals"]:
                fig.update_yaxes(tickmode="array", tickvals=yt["vals"], ticktext=yt["text"])
        st.plotly_chart(fig, use_container_width=True)

    note = ("Buffer = margin vs the plan-of-record baseline finish (no authored deadline / CCPM project "
            "buffer — that is Phase 6). Slippage > 0 means the projected finish is trending later; the "
            "status bands (on track / watch ≤ 10% / at risk) are heuristic. “% complete” is the share "
            "of work frozen before each replan's as-of hour.")
    if any(not r["same_config"] for r in rows):
        note += (" ⚠️ Some replans ran under a different run config than the plan of record, so their "
                 "finish is not a like-for-like comparison.")
    st.caption(note)

# Rendered on the REPLAN page (imported by pages/replan.py), NOT Results: augmentation is a replan
# action — build a resource what-if from the run's bottlenecks and re-run. It physically stays here
# beside the comparison renderers it reuses (_render_makespan_bars / _render_multi_gantt, shared with
# Compare runs / Sweep) so relocating the tab did not drag those into a new module.
def _render_run_augmentation(session, baseline, result, run_config, run_plan) -> None:
    """Guided resource-augmentation what-if (Phase-4.2): pick the bottleneck pool + N crew, then one
    button clones the baseline, reruns with that pool SET to (current + N) crew from hour 0, and shows a
    VERIFIED before/after delta — both sides actually re-run. The bottleneck ranking and the shown crew
    count are ADVISORY, read off the selected run's aggregate resource utilization (the same heuristic as
    the Task inspector — NOT the authoritative named binding resource, a deferred Tier-B item); the
    bump's arithmetic is recomputed against the freshly-run baseline, so the delta is honest regardless
    of which run was selected. ``run_plan`` is the composition-root seam — a callable
    ``run_plan(run_config=None, scenario=None) -> PipelineResult`` running the current baseline through the
    shared store+executor (here called with only ``scenario=``, so it uses the live run config); ``None``
    means the page was built without wiring (defensive; never in the app)."""
    if run_plan is None:
        st.info("Augmentation is unavailable — the runner is not wired.")
        return
    if result is None or result.status is not RunResultStatus.COMPLETED:
        st.info("Run a schedule first (sidebar) to see resource bottlenecks to augment.")
        return
    util = result.diagnostics.resource_utilization if result.diagnostics is not None else None
    cands = _augmentation_candidates(util)
    if not cands:
        st.info("This run has no resource-utilization data to guide augmentation.")
        return

    # Wall-clock anchor (dual, never replace): the verified before/after delta, makespan bars, aligned
    # Gantt and full-comparison table gain finish-date companions when start_date is set.
    start = baseline.content.meta.start_date if baseline is not None else None
    by_skill = {c["skill_type"]: c for c in cands}
    pool = st.selectbox(
        "Resource pool", [c["skill_type"] for c in cands], key="prism_augment_pool",
        format_func=lambda s: (
            f"{s} — {by_skill[s]['current_count']} crew · saturated "
            f"{by_skill[s]['saturated_hours']:g} h · peak short {by_skill[s]['peak_shortfall']}"))
    n = int(st.number_input("Add crew (N)", min_value=1, value=1, step=1, key="prism_augment_n"))
    current = by_skill[pool]["current_count"]
    st.caption(f"Rerun with **{current + n}** {pool} crew (currently {current}).")
    if by_skill[pool]["time_varying"]:
        st.caption(f"⚠️ {pool} has time-varying availability — a from-hour-0 bump flattens it to "
                   f"{current + n} crew for the whole outage.")
    st.caption("Bottleneck ranking is aggregate demand ≥ capacity (heuristic), NOT the authoritative "
               "named binding resource (deferred Tier B); the counts above are from the selected run.")

    if st.button(f"Clone baseline & rerun with +{n} {pool} crew", type="primary"):
        before = run_plan(scenario=None)
        if not before.ok:
            st.error(f"Baseline run blocked at {before.stage}.")
            _render_issues(before.issues)
            return
        # Authoritative current count read off the freshly-run baseline (guidance value as fallback).
        base_util = (before.result.diagnostics.resource_utilization
                     if before.result.diagnostics is not None else None)
        base_counts = {c["skill_type"]: c["current_count"] for c in _augmentation_candidates(base_util)}
        base_current = base_counts.get(pool, current)
        scn = _add_resource_change(
            _mint_scenario(baseline, existing_ids=[s.scenario_id for s in session.list_scenarios()],
                           name=f"{pool} +{n}"),
            baseline, pool, 0.0, base_current + n)
        after = run_plan(scenario=scn)
        if not after.ok:
            st.error(f"Augmented run blocked at {after.stage}.")
            _render_issues(after.issues)
            return
        session.add_run_result(before.result)
        session.add_run_result(after.result)
        session.add_scenario(scn)      # additive — do NOT hijack the current-schedule pointer
        st.session_state["prism_augment_pair"] = (
            before.result.run_id, after.result.run_id, pool, n)

    # --- verified delta, rendered from the pinned pair so it survives the click's rerun ---
    pair = st.session_state.get("prism_augment_pair")
    if not pair:
        return
    before_id, after_id, done_pool, done_n = pair
    before = session.get_run_result(before_id)
    after = session.get_run_result(after_id)
    if before is None or after is None:
        return

    st.markdown(f"**Verified delta — {done_pool} +{done_n} crew**")
    delta_rows = _augmentation_delta(before, after, start=start)
    by_metric = {r["metric"]: r for r in delta_rows}
    m1, m2 = st.columns(2)
    for col, (metric, label) in zip(
            (m1, m2),
            (("makespan_hours", "Makespan (h)"), ("optimism_gap_hours", "Optimism gap (h)"))):
        row = by_metric.get(metric)
        if row is None or row["before"] is None or row["after"] is None:
            col.metric(label, "—")
        else:
            d = row["delta"]
            col.metric(label, f"{row['after']:g}",
                       delta=None if d is None else f"{d:g}", delta_color="inverse")  # shorter = good

    st.dataframe(delta_rows, use_container_width=True, hide_index=True)
    st.caption(f"Verified: both sides were actually re-run. The bump SET {done_pool} to its baseline "
               f"hour-0 count + {done_n} crew, held flat from hour 0.")

    # --- charts: baseline-vs-augmented makespan bars + an aligned before/after Gantt ---
    labeled = [("baseline", before), (f"{done_pool} +{done_n}", after)]
    st.markdown("**Makespan**")
    _render_makespan_bars(labeled, start=start)
    with st.expander("Aligned Gantt", expanded=False):
        _render_multi_gantt(labeled, meta=baseline.content.meta if baseline is not None else None)

    with st.expander("Full comparison & provenance", expanded=False):
        scenario_labels = _scenario_hash_labels(session.list_scenarios())
        scenario = session.get_scenario()
        freshness_by_run = {
            r.run_id: services.current_freshness_detail(
                r, baseline=baseline, scenario=scenario, run_config=run_config)[0]
            for r in (before, after)}
        st.dataframe(_comparison_rows([before, after], scenario_labels, freshness_by_run, start=start),
                     use_container_width=True, hide_index=True)
        for r in (before, after):
            st.markdown(f"Provenance — run `{r.run_id}`")
            st.dataframe(_provenance_rows(r.provenance), use_container_width=True, hide_index=True)

# The classic/interpretable rules the priority-rule axis offers by default; the multiselect exposes all 22.
_SWEEP_DEFAULT_RULES = ("lf", "ls", "ef", "es", "duration")
# The SGS variants offered by default on the SGS axis; the multiselect exposes all five.
_SWEEP_DEFAULT_SGS = ("max_use_res_ranked", "max_use_res_shuffled", "first")
# The mode axis fans out the CARTESIAN PRODUCT of the selected tasks' modes; since each combination is a
# full solve, refuse (never truncate) above this many. A tuning detail, not a domain limit.
_MODE_SWEEP_CAP = 24

def _render_run_sweep(session, baseline, run_config, run_plan) -> None:
    """Config sweep (Phase-4.3): re-run the baseline once per value of ONE chosen ``RunConfig`` axis
    (priority rule / SGS variant / random seed / execution-mode combination) and rank the results
    shortest-makespan-first, so the
    analyst can see which config yields the tightest schedule. The second Phase-4 *orchestration* — where
    4.2 varies the scenario, this varies the RunConfig — it fans the clone→rerun→delta loop out N ways into
    a leaderboard. Every value is ACTUALLY solved (verified) through the composition-root ``run_plan`` seam
    and the shared store+executor, so run ids increment and never collide. Each swept run is a plain
    BASELINE run (``scenario=None``) whose only difference is the one varied field; that value is NOT
    recoverable from the stored run (provenance keeps only the one-way ``run_config_hash``), so we track
    ``{run_id: label}`` at sweep time, pin it in session state, and hand it to the pure ``_sweep_rows``
    builder (freshness/services stay here). Swept runs are stored additively, so they also appear in
    **Compare runs** — the path for full provenance/cross-diff, keeping this segment focused on the
    leaderboard. ``run_plan`` ``None`` means unwired (defensive)."""
    if run_plan is None:
        st.info("Sweep is unavailable — the runner is not wired.")
        return

    # Wall-clock anchor (dual, never replace): the leaderboard's makespan gains a finish-date companion
    # column and the winner/base callouts a projected-finish date. start=None ⇒ hours only.
    start = baseline.content.meta.start_date if baseline is not None else None

    axis = st.radio("Sweep axis", ["Priority rule", "SGS variant", "Seed", "Modes"],
                    horizontal=True, key="prism_sweep_axis")

    # Each axis builds a common ``variants`` list of (label_str, RunConfig) plus the leaderboard column
    # name (``label_key``), a singular display noun (``axis_label``), and the current selection's label.
    if axis == "Priority rule":
        label_key, axis_label, base_label = "priority_rule", "rule", run_config.priority_rule
        default = [r for r in PRIORITY_RULES if r in set(_SWEEP_DEFAULT_RULES) | {base_label}]
        picked = st.multiselect(
            "Priority rules to sweep", list(PRIORITY_RULES), default=default, key="prism_sweep_rules")
        st.caption(f"Each value is a full solve; all {len(PRIORITY_RULES)} engine rules are selectable. "
                   f"The current rule is **{base_label}**.")
        variants = [(r, replace(run_config, priority_rule=r)) for r in picked]
    elif axis == "SGS variant":
        label_key, axis_label, base_label = "sgs", "SGS variant", run_config.sgs.value
        options = [v.value for v in SGSVariant]
        default = [v for v in options if v in set(_SWEEP_DEFAULT_SGS) | {base_label}]
        picked = st.multiselect(
            "SGS variants to sweep", options, default=default, key="prism_sweep_sgs")
        st.caption(f"Each value is a full solve; all {len(options)} schedule-generation schemes are "
                   f"selectable. The current variant is **{base_label}**.")
        variants = [(v, replace(run_config, sgs=SGSVariant(v))) for v in picked]
    elif axis == "Seed":
        label_key, axis_label, base_label = "seed", "seed", str(run_config.seed)
        n = int(st.number_input("Number of seeds to try", min_value=2, value=3, step=1,
                                key="prism_sweep_nseeds"))
        seeds = [run_config.seed + i for i in range(n)]
        st.caption(f"Each value is a full solve; sweeps seeds {seeds[0]}–{seeds[-1]} from the current "
                   f"seed **{run_config.seed}**.")
        variants = [(str(s), replace(run_config, seed=s)) for s in seeds]
    else:  # Modes — cartesian product of the SELECTED multi-mode tasks' modes (capped), holding every
           # unselected multi-mode task at its current pick. Combinatorial, so the enumeration + labelling
           # + cap + base-merge live in the pure ``_mode_sweep_variants`` builder; this branch stays thin.
        label_key, axis_label, base_label = "modes", "mode combination", ""
        payload, _warn = _current_schedule_payload(baseline, session.get_scenario())
        mode_opts = _mode_options(payload)
        if not mode_opts:
            st.info("No multi-mode tasks in this plan — add a second mode to a task in the Plan editor "
                    "(Execution modes) to sweep them.")
            return
        picked = st.multiselect("Multi-mode tasks to sweep", [r["task_id"] for r in mode_opts],
                                default=[r["task_id"] for r in mode_opts], key="prism_sweep_mode_tasks")
        if not picked:
            st.info("Select at least one multi-mode task to sweep.")
            return
        built = _mode_sweep_variants(mode_opts, picked, base_selections=run_config.mode_selections,
                                     cap=_MODE_SWEEP_CAP)
        st.caption(f"Each combination is a full solve; sweeps the product of the selected tasks' modes "
                   f"({built['total']} combination(s), cap {_MODE_SWEEP_CAP}). Unselected multi-mode "
                   f"tasks stay at their current pick.")
        if built["capped"]:
            st.warning(f"{built['total']} combinations exceeds the cap of {_MODE_SWEEP_CAP} — "
                       f"deselect some tasks.")
            return
        base_label = built["base_label"]
        variants = [(lbl, replace(run_config, mode_selections=ms)) for lbl, ms in built["variants"]]

    if len(variants) < 2:
        st.info(f"Pick at least two {axis_label}s to sweep.")
        return

    if st.button(f"Run sweep over {len(variants)} {axis_label}s", type="primary"):
        run_ids: list[str] = []
        label_by_run: dict[str, str] = {}
        blocked: list[tuple[str, str]] = []
        with st.spinner(f"Solving {len(variants)} {axis_label}s…"):
            for label, rc2 in variants:
                res = run_plan(run_config=rc2)
                if res.ok:
                    run_ids.append(res.result.run_id)
                    label_by_run[res.result.run_id] = label
                    session.add_run_result(res.result)   # additive; no scenario (baseline runs)
                else:
                    blocked.append((label, res.stage))
        st.session_state["prism_sweep"] = {
            "run_ids": run_ids, "label_by_run": label_by_run, "blocked": blocked,
            "base_label": base_label, "label_key": label_key, "axis_label": axis_label}

    # --- leaderboard, rendered from the pinned sweep so it survives the click's rerun. Only render it
    #     under the axis that produced it (one pinned slot), so no stale cross-axis table appears. ---
    sweep = st.session_state.get("prism_sweep")
    if not sweep or sweep["label_key"] != label_key:
        return
    results = [r for r in (session.get_run_result(i) for i in sweep["run_ids"]) if r is not None]
    if not results and not sweep["blocked"]:
        return
    scenario = session.get_scenario()
    freshness_by_run = {
        r.run_id: services.current_freshness_detail(
            r, baseline=baseline, scenario=scenario, run_config=run_config)[0]
        for r in results}
    key = sweep["label_key"]
    rows = _sweep_rows(results, sweep["label_by_run"], freshness_by_run, label_key=key, start=start)

    ranked = [row for row in rows if row["makespan_hours"] is not None]
    if ranked:
        winner = ranked[0]
        base = sweep["base_label"]
        noun = sweep["axis_label"]
        base_row = next((row for row in ranked if row[key] == base), None)
        _win_clk = f" ({winner['makespan_finish']})" if (
            start is not None and winner.get("makespan_finish")) else ""
        if base_row is not None and base_row is not winner:
            _base_clk = f" ({base_row['makespan_finish']})" if (
                start is not None and base_row.get("makespan_finish")) else ""
            st.success(
                f"Shortest makespan: **{winner[key]}** at {winner['makespan_hours']:g} h{_win_clk} "
                f"— {base_row['makespan_hours'] - winner['makespan_hours']:g} h shorter than the current "
                f"{noun} '{base}' ({base_row['makespan_hours']:g} h{_base_clk}).")
        else:
            st.success(
                f"Shortest makespan: **{winner[key]}** at {winner['makespan_hours']:g} h{_win_clk}"
                + (" (the current selection)." if base_row is winner else "."))

    st.dataframe(rows, use_container_width=True, hide_index=True)
    if sweep["blocked"]:
        st.warning("Blocked: "
                   + ", ".join(f"{label} ({stage})" for label, stage in sweep["blocked"]))
    st.caption("Verified: each value was actually re-run on the baseline. Δ vs best is hours above the "
               "shortest makespan. The swept runs are stored — open or diff them with full provenance on "
               "**Compare runs**.")

    # --- chart: overlaid makespan bars echoing the leaderboard order (no per-run Gantt — a wide sweep
    #     would be unreadable faceted; the aligned Gantt lives on Compare runs / Augment). ---
    labeled = [(sweep["label_by_run"].get(r.run_id, ""), r) for r in results]
    st.markdown("**Makespan**")
    _render_makespan_bars(labeled, start=start)

def _render_results_page(session, baseline, result, run_config, run_plan=None) -> None:
    """Results page: the selected run's summary header (or a prompt to run), then a segmented
    switch between the Gantt / resource *Plots*, the run-aware *Activity DAG*, and a per-task
    *Task inspector*. The DAG degrades to the structural pre-run graph when no completed, current
    run is selected; the inspector needs a completed run."""
    if result is not None:
        _render_results_header(result, session, baseline, run_config)
    else:
        st.info("Run a schedule (sidebar) to see results for the current schedule.")
    view = st.segmented_control(
        "View",
        ["Plots", "Activity DAG", "Task inspector", "Chain sets", "Time windows",
         "Replan vs original", "Buffer burn", "Compare runs", "Sweep"],
        default="Plots", key="prism_results_view")
    if view == "Activity DAG":
        _render_activity_graph(session, baseline, result)
    elif view == "Task inspector":
        if result is not None and result.status is RunResultStatus.COMPLETED:
            _render_task_inspector(session, baseline, result)
        elif result is not None:
            st.info("The selected run did not complete — no schedule to inspect.")
        else:
            st.info("Run a schedule (sidebar) to inspect individual tasks.")
    elif view == "Chain sets":
        if result is not None and result.status is RunResultStatus.COMPLETED:
            _render_chain_sets(result)
        elif result is not None:
            st.info("The selected run did not complete — no schedule to analyze.")
        else:
            st.info("Run a schedule (sidebar) to see the chain sets.")
    elif view == "Time windows":
        if result is not None and result.status is RunResultStatus.COMPLETED:
            _render_window_preflight(session, baseline, result)
        elif result is not None:
            st.info("The selected run did not complete — no schedule to check.")
        else:
            st.info("Run a schedule (sidebar) to pre-flight the time windows.")
    elif view == "Replan vs original":
        if result is not None and result.status is RunResultStatus.COMPLETED \
                and result.provenance.checkpoint_hour is not None:
            _render_replan_vs_original(session, baseline, result, run_config)
        elif result is not None:
            st.info("Select a replan run (Replan page → Run replan) to compare it against its original.")
        else:
            st.info("Run a replan (Replan page) to compare it against its original.")
    elif view == "Buffer burn":
        _render_buffer_burn(session)
    elif view == "Compare runs":
        _render_run_comparison(session, baseline, run_config)
    elif view == "Sweep":
        _render_run_sweep(session, baseline, run_config, run_plan)
    elif result is not None and result.status is RunResultStatus.COMPLETED:
        _render_plots(result, baseline.content.meta if baseline is not None else None)
    elif result is not None:
        st.info("The selected run did not complete — see the failure above.")
    else:
        st.info("Run a schedule (sidebar) to see the Gantt and resource plots.")
