# Copyright 2020, Battelle Energy Alliance, LLC
# ALL RIGHTS RESERVED
"""
Adapter that lets DACKAR's outage Stage E use the LOGOS scheduler.

DACKAR's schedule-impact stage (``ScheduleImpactAssessor``) takes three
injected dependencies and never imports LOGOS:

- ``schedule_loader(outage_id, version=...)`` returning the plan
  (an :class:`~CPM.outage_data.OutageData`);
- ``schedule_graph_builder.build(outage_data)`` returning a :class:`~CPM.pert.Pert`
  with its critical-path data computed;
- ``schedule_engine.assess_insertion(request)`` returning the
  resource-constrained impact of inserting one emergent job.

:class:`LogosScheduleAdapter` implements all three, so a caller (for example
the PRISM GUI) builds one adapter and injects it::

    adapter = LogosScheduleAdapter({"RF-22": "rf22_schedule.json"})
    stage_e = ScheduleImpactAssessor(
        schedule_loader=adapter.load,
        schedule_graph_builder=adapter,
        schedule_engine=adapter,
    )

The request and response of :meth:`LogosScheduleAdapter.assess_insertion` are
plain JSON-ready dicts; the contract is documented on that method and in
DACKAR's ``dackar.outage.schedule_engine`` module.

.. note:: **Keep the two sides of the contract in step.**  DACKAR's
   ``src/dackar/outage/schedule_engine.py`` (module docstring and
   ``RESPONSE_REQUIRED_KEYS``) defines the request and response; DACKAR's
   tests use a fake engine.  ``tests/unit_tests/CPM/test_dackar_adapter.py``
   checks this implementation against a copy of the required keys; when
   DACKAR is importable its ``TestDackarContract`` also runs DACKAR's own
   ``validate_response`` and ``validate_planned_schedule`` on the adapter's
   output, and its end-to-end tests run DACKAR's Stage E through this adapter
   (they are skipped otherwise).  The ``dackar-integration`` CI workflow runs
   them against a pinned DACKAR commit.  Change both repositories together.

Plan versions: a mapping keyed only by ``outage_id`` serves ``'working'``
and ``'baseline'`` (see :data:`KNOWN_VERSIONS`); the baseline is then the
working plan, which is logged and noted in later responses.  Any other
version must be keyed explicitly, by ``(outage_id, version)``, or it raises
``ValueError``.

Plans are validated against ``outage_schema.json`` when loaded from a path or
a dict, and the scheduling network built from a plan is reused only while its
source is unchanged (same file modification time, or same dict content), so
an updated working schedule is picked up on the next call.

What the engine computes
------------------------
The emergent job is inserted after ``insertion.after_task_id`` and before
``insertion.before_task_id`` (a permit or approval lead time, when given, is
inserted ahead of it as a task that needs no resources).  Then:

- ``baseline_finish_hours``: resource-constrained finish of the plan *without*
  the job, planned durations;
- ``planned_finish_hours``: resource-constrained finish *with* the job at its
  planned duration; ``None`` when that plan cannot finish (for example, the job
  needs more crew than the plan ever has);
- ``finish_hours``: P50 / P80 / P90 finish from :func:`~CPM.monte_carlo.run_monte_carlo`,
  sampling only the job's duration; ``None`` where incomplete samples reach
  the percentile;
- ``emergent_criticality``: fraction of completed samples in which the job is
  on the resource-constrained critical chain; 0.0 when no sample completes
  (the P50 is then ``None`` and DACKAR does not read it).

A missing ``before_task_id`` inserts the job before END and a missing
``after_task_id`` after START; inserting after END or before START is
rejected.  A plan that cannot finish even without the job raises
``ValueError``, so DACKAR's Stage E falls back to its critical-path
calculation with a note instead of blaming the job.

All finishes are hours from the outage start.  Only the emergent job is
uncertain here; plan-wide uncertainty is a separate forecast.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import re
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

import networkx as nx

from .monte_carlo import (PRIORITY_POLICIES, _baseline_priorities, distribution_from_dict,
                          run_monte_carlo)
from .outage_data import OutageData
from .pert import Pert
from .validate_outage_data import OutageDataValidator

logger = logging.getLogger(__name__)

ENGINE_NAME = 'logos.CPM.dackar_adapter'
METHOD = 'resource_constrained_monte_carlo'

CONTRACT_VERSION = '1.2'
"""Version of DACKAR's schedule-engine contract this adapter implements
(``dackar.outage.schedule_engine.CONTRACT_VERSION``).  1.1 adds the optional
``insertion.earliest_start_hours`` and ``contract_version``; 1.2 adds the
optional :meth:`LogosScheduleAdapter.planned_schedule`."""

_CONTRACT_VERSION_FORM = re.compile(r'^[0-9]+\.[0-9]+$')
"""A ``contract_version`` is ``<major>.<minor>``, for example ``"1.2"``."""

KNOWN_VERSIONS = ('working', 'baseline')
"""Versions an outage-only mapping serves; others need an explicit
``(outage_id, version)`` key."""

DEFAULT_SKILL_ALIASES: Dict[str, str] = {
    'MECH': 'MECHANIC',
    'MECHANICAL': 'MECHANIC',
    'ELEC': 'ELECTRICIAN',
    'ELECTRICAL': 'ELECTRICIAN',
    'WELD': 'WELDER',
    'RP': 'RCT',
    'HP': 'RCT',
}
"""DACKAR discipline codes mapped to LOGOS skill types.  Extended or replaced
with ``skill_aliases``; a skill already used by the plan (in any letter case)
is kept as it is."""

PlanSource = Union[str, os.PathLike, Mapping, OutageData]
PlanSpec = Union[Mapping[Any, PlanSource], Callable[[str, str], PlanSource]]

SCHEMA_PATH = str(Path(__file__).with_name('outage_schema.json'))

DEFAULT_N_SAMPLES = 1000

FINISH_TOLERANCE_HOURS = 1e-6
"""Finishes closer than this (3.6 ms) count as equal: meeting the baseline, or
finishing earlier than it."""


def _finite(value: Any, name: str) -> float:
    """``value`` as a finite float, or ``ValueError`` naming the field.

    Only real numbers are accepted: a string such as ``"20"`` or a bool is
    rejected rather than converted, since DACKAR always sends JSON numbers.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    x = float(value)
    if not math.isfinite(x):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return x


def _validate_plan(raw: Mapping, label: str) -> None:
    """Check a plan against ``outage_schema.json``; ``ValueError`` listing up to 20 errors."""
    ok, errors, _warnings = OutageDataValidator(schema_path=SCHEMA_PATH).validate(dict(raw))
    if not ok:
        shown = "\n".join(f"- {e}" for e in errors[:20])
        raise ValueError(f"plan {label} failed outage_schema.json validation:\n{shown}")


def _plan_from_source(source: PlanSource, validate: bool = True) -> OutageData:
    """Read a plan from a path, a JSON dict or an ``OutageData`` (copied, never shared)."""
    if isinstance(source, OutageData):
        return copy.deepcopy(source)
    if isinstance(source, Mapping):
        raw = copy.deepcopy(dict(source))
        label = 'given as a dict'
    else:
        with open(source, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        label = repr(os.fspath(source))
    if validate:
        _validate_plan(raw, label)
    return OutageData.from_dict(raw)


def _fingerprint(source: PlanSource) -> Optional[tuple]:
    """Identity of a plan source, for reuse of its built network; ``None`` = never reuse."""
    if isinstance(source, OutageData):
        return None
    if isinstance(source, Mapping):
        blob = json.dumps(source, sort_keys=True, default=str).encode('utf-8')
        return ('dict', hashlib.sha256(blob).hexdigest())
    st = os.stat(source)
    return ('path', os.path.realpath(source), st.st_mtime_ns, st.st_size)


def _start_hours(pert) -> Dict[str, Optional[float]]:
    """``{task_id: start hour}`` of a scheduled plan (``None`` if never started)."""
    t0 = pert.startTime
    out: Dict[str, Optional[float]] = {}
    for name, act in pert.task_to_activity.items():
        start = getattr(act, 'startTime', None)
        out[name] = None if start is None or t0 is None else (start - t0).total_seconds() / 3600.0
    return out


def _plan_order_priorities(starts: Mapping[str, Optional[float]],
                           tie_break: Optional[Mapping[str, float]],
                           joined: Mapping[str, float]) -> Dict[str, float]:
    """
    Priorities that dispatch a plan in its baseline start order.

    Planned activities are ranked by baseline start (ties: the rule's own
    priority, then id); each ``joined`` task enters at its ready hour, after
    the planned work that starts at the same hour.  Returns ``{task_id: value}``
    with higher values first, all distinct, in ``(0, 1]``.
    """
    tie_break = tie_break or {}
    keys = []
    for name, start in starts.items():
        keys.append((math.inf if start is None else start, 0,
                     -float(tie_break.get(name, 0.0)), name))
    for name, hour in joined.items():
        keys.append((hour, 1, 0.0, name))
    keys.sort()
    n = len(keys)
    return {key[3]: 1.0 - rank / n for rank, key in enumerate(keys)}


def _plan_horizon_hours(plan: Pert) -> Optional[float]:
    """End of the plan's last availability period, in hours from its start.

    Parameters
    ----------
    plan : Pert
        The plan.

    Returns
    -------
    float or None
        The latest ``end_date`` over every crew, equipment and location
        availability period; None when the plan has no periods or no start.
    """
    t0 = getattr(plan, 'startTime', None)
    if t0 is None:
        return None
    ends = []
    for pool_attr, ids, items in (('crew_pool', 'get_all_skills', 'resources'),
                                  ('equipment_pool', 'get_all_equipment_ids', 'equipment'),
                                  ('location_pool', 'get_all_location_ids', 'locations')):
        pool = getattr(plan, pool_attr, None)
        if not pool:
            continue
        for key in getattr(pool, ids)():
            ends.extend(p['end_date'] for p in getattr(pool, items)[key].get_all_periods())
    return (max(ends) - t0).total_seconds() / 3600.0 if ends else None


def _check_within_horizon(plan: Pert, earliest: float) -> None:
    """Refuse an earliest start the plan cannot represent.

    Parameters
    ----------
    plan : Pert
        The plan.
    earliest : float
        ``insertion.earliest_start_hours``.

    Raises
    ------
    ValueError
        If it is past the end of the plan's last availability period (no crew,
        equipment or location exists then), or past the latest date the
        calendar can hold.
    """
    horizon = _plan_horizon_hours(plan)
    if horizon is not None and earliest > horizon + FINISH_TOLERANCE_HOURS:
        raise ValueError(f"request.insertion.earliest_start_hours {earliest:g} is past the plan's "
                         f"horizon ({horizon:g} h, the end of its last availability period)")
    t0 = getattr(plan, 'startTime', None)
    if t0 is not None:
        try:
            t0 + timedelta(hours=earliest)
        except OverflowError:
            raise ValueError(f"request.insertion.earliest_start_hours {earliest:g} is past the "
                             "latest date the plan's calendar can hold") from None


def _source_calendar_note(plan: Pert) -> Optional[str]:
    """A note when the plan keeps a shorter source calendar's working hours.

    A plan converted from P6 with ``calendar='continuous'`` keeps P6's working
    hours as elapsed hours, so on a calendar shorter than 24 x 7 its finishes
    come out shorter than P6's.  The converter records the project calendar in
    ``outage.source_calendar``.

    Parameters
    ----------
    plan : Pert
        The plan.

    Returns
    -------
    str or None
        The note, or None when the plan was stretched to elapsed time, ran on a
        24 x 7 calendar, or records no source calendar.
    """
    config = getattr(getattr(plan, 'outage_data', None), 'outage_config', None) or {}
    cal = config.get('source_calendar') or {}
    if cal.get('conversion') != 'continuous':
        return None
    week, day = cal.get('hours_per_week'), cal.get('hours_per_day')
    factor = 168.0 / week if week else (24.0 / day if day else 1.0)
    if factor <= 1.0 + 1e-9:
        return None
    hours = ', '.join(f"{v:g} h a {unit}" for v, unit in ((day, 'day'), (week, 'week')) if v)
    return (f"The plan was converted from a schedule whose calendar works {hours} without "
            "stretching to elapsed time (calendar 'continuous'): durations are working hours, "
            f"so its finishes can be up to {factor:.3g} times shorter than in the source "
            "schedule.")


class LogosScheduleAdapter:
    """
    LOGOS implementation of the schedule dependencies of DACKAR's Stage E.

    Parameters
    ----------
    plans : mapping or callable
        Where the plans come from.  A mapping keyed by ``outage_id`` or by
        ``(outage_id, version)`` (the more specific key wins), whose values are
        a path to an outage JSON file, the JSON as a dict, or an
        :class:`OutageData`; or a callable ``(outage_id, version) -> source``.
    sgs : str, optional
        Schedule generation scheme for the resource-constrained scheduler.
    priority_rule : str, optional
        Named priority rule; empty (default) uses the scheduler's slack-based
        ordering.
    priority_policy : {'baseline', 'per_sample'}, optional
        Passed to :func:`run_monte_carlo`.
    n_workers : int, optional
        Processes for the Monte Carlo (default 1).
    skill_aliases : mapping, optional
        Extra discipline-to-skill-type aliases, merged over
        :data:`DEFAULT_SKILL_ALIASES`.
    validate : bool, optional
        Validate plans loaded from a path or dict against
        ``outage_schema.json`` (default True).
    """

    def __init__(self, plans: PlanSpec, *, sgs: str = 'max_use_res_ranked',
                 priority_rule: str = '', priority_policy: str = 'baseline',
                 n_workers: int = 1,
                 skill_aliases: Optional[Mapping[str, str]] = None,
                 validate: bool = True) -> None:
        if not callable(plans) and not isinstance(plans, Mapping):
            raise TypeError("plans must be a mapping or a callable (outage_id, version) -> source")
        if priority_policy not in PRIORITY_POLICIES:
            raise ValueError(f"priority_policy must be one of {PRIORITY_POLICIES}, "
                             f"got {priority_policy!r}")
        self._plans = plans
        self.sgs = sgs
        self.priority_rule = priority_rule
        self.priority_policy = priority_policy
        self.n_workers = n_workers
        self.skill_aliases = {**DEFAULT_SKILL_ALIASES,
                              **{k.upper(): v for k, v in (skill_aliases or {}).items()}}
        self.validate = validate
        self._pert_cache: Dict[Tuple[str, str], Tuple[tuple, Pert]] = {}
        # Outages whose 'baseline' was served from the working plan by load().
        self._baseline_fallbacks: set = set()

    # ── Stage E: schedule_loader ──────────────────────────────────────────

    def load(self, outage_id: str, version: str = 'working') -> OutageData:
        """Return the plan for ``outage_id`` at ``version``.

        A mapping keyed only by ``outage_id`` serves ``'working'`` and
        ``'baseline'``, so for ``version='baseline'`` (DACKAR's default
        baseline) it returns the working plan and DACKAR then compares the
        plan with itself; this is logged, and later responses for the outage
        carry a note.  Key the mapping by ``(outage_id, 'baseline')`` to give
        a separate baseline.  Any other version needs its own key.

        Parameters
        ----------
        outage_id : str
            The outage.
        version : str, optional
            The schedule version (default ``'working'``).

        Returns
        -------
        OutageData
            A fresh copy of the plan, with ``version_id`` set when absent.

        Raises
        ------
        KeyError
            If no plan is configured for the outage.
        ValueError
            If the version is not configured (see :data:`KNOWN_VERSIONS`), or
            the plan fails schema validation.
        """
        source = self._source(outage_id, version)
        if self._outage_only_source(outage_id, version):
            logger.warning("no plan configured for version %r of %r; the outage's plan is used",
                           version, outage_id)
            self._baseline_fallbacks.add(outage_id)
        return self._load_source(outage_id, version, source)

    def _outage_only_source(self, outage_id: str, version: str) -> bool:
        """True when a non-working ``version`` falls back to the outage's plan."""
        return (version != 'working' and not self._callable_plans()
                and (outage_id, version) not in self._plans and outage_id in self._plans)

    def _callable_plans(self) -> bool:
        """True when plans come from a callable rather than a mapping.

        Returns
        -------
        bool
            Whether ``plans`` was given as ``(outage_id, version) -> source``.
        """
        return callable(self._plans) and not isinstance(self._plans, Mapping)

    def _source(self, outage_id: str, version: str) -> PlanSource:
        """The configured source for ``(outage_id, version)``.

        Parameters
        ----------
        outage_id, version : str
            The plan asked for.

        Returns
        -------
        PlanSource
            The path, dict or :class:`OutageData` configured for it.

        Raises
        ------
        KeyError
            If no plan is configured for the outage.
        ValueError
            If the outage has a plan but not for ``version``: a mapping keyed
            only by outage serves :data:`KNOWN_VERSIONS` only.
        """
        if self._callable_plans():
            source = self._plans(outage_id, version)
        elif (outage_id, version) in self._plans:
            source = self._plans[(outage_id, version)]
        elif outage_id in self._plans:
            if version not in KNOWN_VERSIONS:
                raise ValueError(
                    f"no plan configured for version {version!r} of {outage_id!r}: an "
                    f"outage-only plan serves {', '.join(KNOWN_VERSIONS)}; key other versions "
                    "by (outage_id, version)")
            source = self._plans[outage_id]
        else:
            source = None
        if source is None:
            raise KeyError(f"no plan configured for outage {outage_id!r} (version {version!r})")
        return source

    def _load_source(self, outage_id: str, version: str, source: PlanSource) -> OutageData:
        """Load a configured source as a fresh :class:`OutageData`.

        Parameters
        ----------
        outage_id, version : str
            The plan, used for its default ``version_id``.
        source : PlanSource
            Path, dict or :class:`OutageData`; validated against the schema
            unless validation is off.

        Returns
        -------
        OutageData
            A copy, with ``outage_config['version_id']`` set when absent.

        Raises
        ------
        ValueError
            If the plan fails schema validation.
        """
        data = _plan_from_source(source, validate=self.validate)
        data.outage_config.setdefault('version_id', f"{outage_id}::{version}")
        return data

    __call__ = load

    # ── Stage E: schedule_graph_builder ──────────────────────────────────

    def build(self, outage_data: OutageData) -> Pert:
        """Build the scheduling network for a plan.

        Parameters
        ----------
        outage_data : OutageData
            The plan, as returned by :meth:`load`.

        Returns
        -------
        Pert
            The network, with its critical-path data computed.
        """
        pert = Pert(outage_data=outage_data)
        pert.generateInfo()
        return pert

    # ── Stage E: schedule_engine ─────────────────────────────────────────

    def planned_schedule(self, outage_id: str, schedule_version: str = 'working') -> Dict[str, Any]:
        """
        The plan's resource-constrained schedule, without any emergent job.

        DACKAR's Stage E uses it to choose where the job goes: the task
        running when the job starts, and whether the job starts after the
        planned finish.  It is the same baseline :meth:`assess_insertion`
        measures against (same generation scheme, rule and order policy).

        Parameters
        ----------
        outage_id : str
            Outage whose plan to schedule.
        schedule_version : str
            Plan version, as in a request.

        Returns
        -------
        dict
            ``{"finish_hours": float, "tasks": {task_id: {"start_hours",
            "finish_hours"}}}``, hours from the outage start; every scheduled
            task, START and END included.

        Raises
        ------
        KeyError
            If there is no plan for the outage.
        ValueError
            If the version is not configured, or the plan cannot finish.
        """
        version = schedule_version or 'working'
        plan = self._plan_pert(outage_id, version)
        if self._outage_only_source(outage_id, version):
            logger.warning("no plan configured for version %r of %r; the planned schedule is "
                           "the outage's plan", version, outage_id)
        baseline, finish = self._schedule_baseline(plan, outage_id)
        t0 = baseline.startTime
        tasks: Dict[str, Dict[str, float]] = {}
        for name, act in baseline.task_to_activity.items():
            start, end = getattr(act, 'startTime', None), getattr(act, 'endTime', None)
            if start is None or end is None or t0 is None:
                continue
            tasks[name] = {'start_hours': (start - t0).total_seconds() / 3600.0,
                           'finish_hours': (end - t0).total_seconds() / 3600.0}
        return {'finish_hours': finish, 'tasks': tasks}

    def assess_insertion(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """
        Resource-constrained impact of inserting one emergent job.

        Parameters
        ----------
        request : mapping
            JSON-ready request::

                {
                  "outage_id": "RF-22",
                  "schedule_version": "working",          # optional
                  "emergent_task": {
                    "task_id": "EA::ACT-1",
                    "description": "...",                 # optional
                    "planned_duration_hours": 12.0,
                    "duration_distribution": {...},       # LOGOS JSON form, optional
                    "required_resources": [{"skill_type": "MECH", "crew_count": 2}],
                    "location_id": null                   # optional
                  },
                  "insertion": {"after_task_id": "T11", "before_task_id": "END",
                                "lead_hours": 0.0,
                                "earliest_start_hours": 30.0},  # optional
                  "n_samples": 1000,
                  "seed": 42,
                  "contract_version": "1.2"                # optional
                }

            ``planned_duration_hours`` (above 0, as DACKAR's contract
            requires) is the job's duration used for the planned schedule and
            when no distribution is given; DACKAR sends Stage D's P50 (or P80)
            estimate.  ``crew_count`` must be a
            positive whole number; skills are matched case-insensitively,
            then through :data:`DEFAULT_SKILL_ALIASES`.  Without
            ``duration_distribution`` one run at the planned duration is the
            only sample (``n_samples`` 1; ``finish_hours`` then all equal
            ``planned_finish_hours``).  ``earliest_start_hours`` (hours from
            the outage start) holds the job, or its lead-time task, until
            then: the job starts no earlier than it plus ``lead_hours``; it is
            noted only when it is later than the job could otherwise start,
            and it must lie within the plan's horizon (the end of its last
            crew, equipment or location availability period).
            ``contract_version`` must read ``<major>.<minor>``; a different
            major version is noted.

        Returns
        -------
        dict
            ``engine``, ``method``, ``baseline_finish_hours``,
            ``planned_finish_hours``, ``finish_hours`` (``p50``/``p80``/``p90``,
            ``None`` when unreachable), ``probability_of_meeting_baseline``,
            ``emergent_criticality``, ``n_samples``, ``n_incomplete``,
            ``blocked``, ``seed``, ``sgs``, ``priority_rule``,
            ``priority_policy``, ``elapsed_seconds``, ``contract_version``,
            ``working_hours_per_day`` and ``notes``.  Every number is finite
            or ``None``.

        Raises
        ------
        KeyError
            If the plan or an insertion task does not exist.
        ValueError
            If the request is malformed, the version is not configured, the
            earliest start is past the plan's horizon, the insertion point is
            after END or before START or makes a cycle, or the plan cannot
            finish even without the job.
        """
        req = self._parse_request(request)
        outage_id, version, task_id = req['outage_id'], req['version'], req['task_id']
        plan = self._plan_pert(outage_id, version)
        for tid in (req['after_id'], req['before_id']):
            if tid is not None and tid not in plan.task_to_activity:
                raise KeyError(f"insertion task {tid!r} is not in the plan for {outage_id!r}")
        after_id, before_id = self._insertion_point(plan, req['after_id'], req['before_id'])
        if task_id in plan.task_to_activity:
            raise ValueError(f"emergent task id {task_id!r} already exists in the plan")

        if req['earliest'] is not None:
            _check_within_horizon(plan, req['earliest'])

        notes: List[str] = []
        requested = req['contract_version']
        if requested is not None and requested.split('.')[0] != CONTRACT_VERSION.split('.')[0]:
            notes.append(f"The request uses contract version {requested}; this adapter "
                         f"implements {CONTRACT_VERSION}.")
        # A working day under 24 h is reported in ``working_hours_per_day``;
        # DACKAR's Stage E notes it, comparing its two baselines.
        day = float(getattr(plan, 'working_hours_per_day', 24) or 24)
        calendar_note = _source_calendar_note(plan)
        if calendar_note:
            notes.append(calendar_note)
        if self._outage_only_source(outage_id, version):
            notes.append(f"No plan is configured for version {version!r} of {outage_id!r}; "
                         "the outage's plan was used.")
        elif outage_id in self._baseline_fallbacks and version != 'baseline':
            notes.append(f"No 'baseline' plan is configured for {outage_id!r}: DACKAR's baseline "
                         "was the working plan, so its schedule variance compares the plan with "
                         "itself.")
        resources = self._map_resources(req['task'].get('required_resources') or [], plan, notes)
        location = req['task'].get('location_id')
        locations = getattr(getattr(plan, 'location_pool', None), 'locations', None) or {}
        if location and location not in locations:
            notes.append(f"Location {location!r} is not in the plan; the job is modelled "
                         "without a location.")
            location = None

        baseline, baseline_finish = self._schedule_baseline(plan, outage_id)
        modified = self._plan_with_job(plan, baseline, req, after_id, before_id, resources,
                                       location, notes)

        dist = req['distribution']
        # The plan with the job at its planned duration, same order as the
        # samples: a job that can never start has no planned finish.
        res = modified.calculateScheduleWithResources(self.sgs, priority_rule=self.priority_rule)
        planned_complete = res['n_completed'] >= res['n_activities']
        planned_finish = float(res['scheduled_duration']) if planned_complete else None
        if not planned_complete:
            notes.append(
                "With the job at its planned duration the plan cannot finish: the scheduler "
                f"completes {res['n_completed']} of {res['n_activities']} activities, so there "
                "is no planned finish.")
        if dist:
            finish, out = self._sample(modified, task_id, dist, req, baseline_finish, notes)
        else:
            finish, out = self._single_run(modified, task_id, planned_finish, baseline_finish)
            notes.append("No duration distribution given: the job keeps its planned "
                         "duration and one run at that duration counts as the only sample.")

        if planned_finish is not None and planned_finish < baseline_finish - FINISH_TOLERANCE_HOURS:
            # Greedy dispatch is not monotone: the job can hold back a planned
            # task and so free a crew for work that matters more.
            notes.append(
                f"With the job inserted the plan finishes {baseline_finish - planned_finish:g} h "
                "earlier than the baseline: holding back planned work let the scheduler find a "
                "better sequence, so the baseline sequence itself can likely be improved. "
                "Treat the impact as about zero.")

        return {
            'engine': ENGINE_NAME,
            'method': METHOD,
            'outage_id': outage_id,
            'schedule_version': version,
            'emergent_task_id': task_id,
            'baseline_finish_hours': baseline_finish,
            'planned_finish_hours': planned_finish,
            'finish_hours': finish,
            **out,
            'sgs': self.sgs,
            'priority_rule': self.priority_rule,
            'priority_policy': self.priority_policy,
            'priority_order': 'plan_of_record' if self._fix_order else 'reranked',
            'contract_version': CONTRACT_VERSION,
            'working_hours_per_day': day,
            'notes': notes,
        }

    @property
    def _fix_order(self) -> bool:
        # Under the baseline policy the plan of record keeps its sequence: the
        # existing activities are dispatched in the order they start in the
        # baseline schedule, and the job (and its lead time) joins that order
        # when it becomes ready.  Re-ranking with the rule instead lets the job
        # change which planned task wins a crew, and with a tie-heavy rule that
        # can flip the whole plan to a different schedule: the "impact" then
        # mixes the job's effect with a different plan and can even come out
        # negative.
        return self.priority_policy == 'baseline'

    @staticmethod
    def _parse_request(request: Mapping[str, Any]) -> Dict[str, Any]:
        """Check an :meth:`assess_insertion` request and return its fields.

        Parameters
        ----------
        request : mapping
            The request.

        Returns
        -------
        dict
            ``outage_id``, ``version``, ``task`` (the emergent task dict),
            ``task_id``, ``planned``, ``after_id``, ``before_id``, ``lead``,
            ``earliest`` (None when not given), ``n_samples``, ``seed``,
            ``distribution`` and ``contract_version`` (None when not given).

        Raises
        ------
        ValueError
            If a field is missing or out of range.
        """
        outage_id = request.get('outage_id')
        if not outage_id:
            raise ValueError("request.outage_id is required")
        task = dict(request.get('emergent_task') or {})
        task_id = task.get('task_id')
        if not task_id:
            raise ValueError("request.emergent_task.task_id is required")
        planned = _finite(task.get('planned_duration_hours'),
                          "request.emergent_task.planned_duration_hours")
        if planned <= 0:
            raise ValueError("request.emergent_task.planned_duration_hours must be > 0")
        insertion = dict(request.get('insertion') or {})
        lead = _finite(insertion.get('lead_hours') or 0.0, "request.insertion.lead_hours")
        if lead < 0:
            raise ValueError("request.insertion.lead_hours must be >= 0")
        earliest = insertion.get('earliest_start_hours')
        if earliest is not None:
            earliest = _finite(earliest, "request.insertion.earliest_start_hours")
            if earliest < 0:
                raise ValueError("request.insertion.earliest_start_hours must be >= 0")
        version_req = request.get('contract_version')
        if version_req is not None and (not isinstance(version_req, str)
                                        or not _CONTRACT_VERSION_FORM.match(version_req)):
            raise ValueError("request.contract_version must be a string '<major>.<minor>', "
                             f"got {version_req!r}")
        n_samples = request.get('n_samples')
        if n_samples is None:
            n_samples = DEFAULT_N_SAMPLES
        if isinstance(n_samples, bool) or not isinstance(n_samples, int) or n_samples < 1:
            raise ValueError(f"request.n_samples must be a positive int, got {n_samples!r}")
        dist = task.get('duration_distribution')
        if dist:
            distribution_from_dict(dist)  # fail fast with a clear message
        return {'outage_id': outage_id, 'version': request.get('schedule_version') or 'working',
                'task': task, 'task_id': task_id, 'planned': planned,
                'after_id': insertion.get('after_task_id'),
                'before_id': insertion.get('before_task_id'), 'lead': lead,
                'earliest': earliest, 'n_samples': n_samples, 'seed': request.get('seed'),
                'distribution': dist, 'contract_version': version_req}

    def _schedule_baseline(self, plan: Pert, outage_id: str) -> Tuple[Pert, float]:
        """Schedule the plan without the job.

        Returns
        -------
        tuple of (Pert, float)
            The scheduled copy and its finish (hours).

        Raises
        ------
        ValueError
            If the plan cannot finish even without the job (every sample would
            be incomplete and the job would be blamed for it).
        """
        baseline = plan.clone_for_analysis()
        if self._fix_order:
            baseline.priorities = _baseline_priorities(baseline, self.priority_rule)
        res = baseline.calculateScheduleWithResources(self.sgs, priority_rule=self.priority_rule)
        if res['n_completed'] < res['n_activities']:
            raise ValueError(
                f"the plan for {outage_id!r} cannot finish even without the emergent job: "
                f"the scheduler completes {res['n_completed']} of "
                f"{res['n_activities']} activities")
        return baseline, float(res['scheduled_duration'])

    def _plan_with_job(self, plan: Pert, baseline: Pert, req: Mapping[str, Any],
                       after_id: Optional[str], before_id: Optional[str],
                       resources: List[dict], location: Optional[str],
                       notes: List[str]) -> Pert:
        """A copy of the plan with the job (and its lead time) inserted.

        Under the baseline policy its priorities dispatch the plan in the
        baseline's start order, with the job joining when it becomes ready.
        With an earliest start, the first inserted task (the lead time, else
        the job) gets it as ``window_earliest_start_hours``.

        Raises
        ------
        ValueError
            If the insertion makes a cycle.
        """
        task_id, lead, earliest = req['task_id'], req['lead'], req['earliest']
        release = earliest if earliest is not None and earliest > 0 else None
        modified = plan.clone_for_analysis()
        job_after = after_id
        try:
            if lead > 0:
                lead_id = f"{task_id}::LEAD"
                lead_task = {'task_id': lead_id, 'duration': lead,
                             'description': 'Permit / approval lead time',
                             'successors': [before_id] if before_id else []}
                if release is not None:
                    lead_task['window_earliest_start_hours'] = release
                modified.insert_task(lead_task, after_task_id=after_id, before_task_id=before_id)
                job_after = lead_id
                notes.append(f"Permit/approval lead time of {lead:g} h modelled as a task "
                             "with no resources ahead of the emergent job.")
            job = {'task_id': task_id, 'duration': req['planned'],
                   'description': req['task'].get('description') or task_id,
                   'successors': [before_id] if before_id else [],
                   'required_resources': resources}
            if release is not None and lead <= 0:
                job['window_earliest_start_hours'] = release
            if location:
                job['location_id'] = location
            modified.insert_task(job, after_task_id=job_after, before_task_id=before_id)
            modified.resetInfo()
            modified.generateInfo()
        except nx.NetworkXUnfeasible as exc:
            raise ValueError(f"inserting {task_id!r} after {after_id!r} and before "
                             f"{before_id!r} makes a cycle: {before_id!r} already leads to "
                             f"{after_id!r}") from exc
        plan_starts = _start_hours(baseline)
        ready = 0.0
        if after_id is not None:
            after_start = plan_starts.get(after_id)
            ready = (math.inf if after_start is None
                     else after_start + float(plan.task_to_activity[after_id].duration))
        if release is not None and release > ready + FINISH_TOLERANCE_HOURS:
            # Only when it binds: later than the job could start after its
            # predecessor in the plan without it.
            notes.append(f"The job cannot start before {release:g} h (its detection or "
                         "actual start), later than its predecessor allows: it is held until "
                         "then" + (", and its lead time runs from then." if lead > 0 else "."))
        if self._fix_order:
            if release is not None:
                ready = max(ready, release)
            joined = {}
            if lead > 0:
                joined[f"{task_id}::LEAD"] = ready
            joined[task_id] = ready + lead
            modified.priorities = _plan_order_priorities(plan_starts, baseline.priorities, joined)
        return modified

    def _sample(self, modified: Pert, task_id: str, dist: Mapping, req: Mapping[str, Any],
                baseline_finish: float, notes: List[str]) -> Tuple[dict, dict]:
        """Monte Carlo over the job's duration: ``(finish_hours, response fields)``."""
        result = run_monte_carlo(modified, {task_id: dist}, n_samples=req['n_samples'],
                                 seed=req['seed'], sgs=self.sgs, priority_rule=self.priority_rule,
                                 priority_policy=self.priority_policy, n_workers=self.n_workers)
        pct = result.percentiles([50, 80, 90])
        finish = {f"p{int(p)}": (h if math.isfinite(h) else None) for p, h in pct.items()}
        if result.n_incomplete:
            notes.append(f"{result.n_incomplete} of {result.n_samples} samples could not "
                         "finish every activity; they count as not finished.")
        return finish, {
            'probability_of_meeting_baseline': result.probability_of_finishing_by(baseline_finish),
            'emergent_criticality': float(result.criticality.get(task_id, 0.0)),
            'n_samples': result.n_samples,
            'n_incomplete': result.n_incomplete,
            'blocked': dict(result.blocked),
            'seed': result.seed,
            'elapsed_seconds': result.elapsed_seconds,
        }

    @staticmethod
    def _single_run(modified: Pert, task_id: str, planned_finish: Optional[float],
                    baseline_finish: float) -> Tuple[dict, dict]:
        """The planned run as the only sample (DACKAR's contract needs ``n_samples >= 1``)."""
        complete = planned_finish is not None
        on_chain = any(a.name == task_id for a in modified.constrained_chain_set)
        finish = {k: (planned_finish if complete else None) for k in ('p50', 'p80', 'p90')}
        meets = complete and planned_finish <= baseline_finish + FINISH_TOLERANCE_HOURS
        return finish, {
            'probability_of_meeting_baseline': float(meets),
            'emergent_criticality': float(on_chain) if complete else 0.0,
            'n_samples': 1,
            'n_incomplete': 0 if complete else 1,
            'blocked': {} if complete else {a.name: 1 for a in modified._ready},
            'seed': None,
            'elapsed_seconds': 0.0,
        }

    # ── helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _insertion_point(plan: Pert, after_id: Optional[str],
                         before_id: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        """Resolve the insertion point against the plan's START and END.

        A missing ``before_task_id`` means the job ends on the plan's finish,
        so it is inserted before END (a job with no successor would not be on
        the path to the finish, and its delay would not count); a missing
        ``after_task_id`` means it can start at the outage start.  Inserting
        after END, before START, or between a task and itself is rejected.
        """
        start = plan.startActivity.name if plan.startActivity is not None else None
        end = plan.endActivity.name if plan.endActivity is not None else None
        if end is not None and after_id == end:
            raise ValueError(f"cannot insert a job after {end!r}, the plan's finish")
        if start is not None and before_id == start:
            raise ValueError(f"cannot insert a job before {start!r}, the plan's start")
        if after_id is not None and after_id == before_id:
            raise ValueError(f"insertion.after_task_id and before_task_id are both {after_id!r}")
        if before_id is None:
            before_id = end
        if after_id is None:
            after_id = start
        return after_id, before_id

    def _plan_pert(self, outage_id: str, version: str) -> Pert:
        """Built network for the plan, rebuilt whenever its source changed.

        Plans from a callable, or given as an ``OutageData``, are never
        reused: they can change without notice.
        """
        key = (outage_id, version)
        source = self._source(outage_id, version)
        fp = None if self._callable_plans() else _fingerprint(source)
        cached = self._pert_cache.get(key)
        if fp is not None and cached is not None and cached[0] == fp:
            return cached[1]
        pert = self.build(self._load_source(outage_id, version, source))
        if fp is not None:
            self._pert_cache[key] = (fp, pert)
        else:
            self._pert_cache.pop(key, None)
        return pert

    def _map_resources(self, requirements, plan: Pert, notes: List[str]) -> List[dict]:
        """Map DACKAR crew requirements onto the plan's skill types.

        Parameters
        ----------
        requirements : list of dict
            ``{'skill_type' or 'discipline': str, 'crew_count' or 'crew_size': int}``.
        plan : Pert
            The plan, for its crews.
        notes : list of str
            Skills the plan does not use, and crews larger than the plan ever
            has, are noted here.

        Returns
        -------
        list of dict
            ``{'skill_type', 'crew_count'}`` with the plan's skill names.

        Raises
        ------
        ValueError
            If a crew count is not a positive whole number.
        """
        pool = getattr(getattr(plan, 'crew_pool', None), 'resources', None) or {}
        known = set(pool)
        mapped: List[dict] = []
        by_upper = {k.upper(): k for k in known}
        for req in requirements:
            raw = req.get('skill_type') or req.get('discipline')
            if not raw:
                continue
            given = req.get('crew_count', req.get('crew_size', 1))
            count = _finite(1 if given is None else given, f"crew_count of {raw!r}")
            if count < 1 or count != int(count):
                raise ValueError(f"crew_count of {raw!r} must be a positive whole number, "
                                 f"got {given!r}")
            count = int(count)
            skill = by_upper.get(str(raw).upper()) or self.skill_aliases.get(str(raw).upper(), raw)
            if skill not in known:
                notes.append(f"Skill {raw!r} is not used by the plan; the job is modelled "
                             "without that crew requirement.")
                continue
            peak = pool[skill].get_max_availability()
            if count > peak:
                notes.append(f"The job needs {count} {skill} but the plan never has more than "
                             f"{peak}; it cannot start, so every sample will be incomplete.")
            mapped.append({'skill_type': skill, 'crew_count': count})
        return mapped


__all__ = ['LogosScheduleAdapter', 'DEFAULT_SKILL_ALIASES', 'ENGINE_NAME', 'METHOD']
