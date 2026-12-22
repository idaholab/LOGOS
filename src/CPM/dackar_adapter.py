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

What the engine computes
------------------------
The emergent job is inserted after ``insertion.after_task_id`` and before
``insertion.before_task_id`` (a permit or approval lead time, when given, is
inserted ahead of it as a task that needs no resources).  Then:

- ``baseline_finish_hours``: resource-constrained finish of the plan *without*
  the job, planned durations;
- ``planned_finish_hours``: resource-constrained finish *with* the job at its
  planned duration;
- ``finish_hours``: P50 / P80 / P90 finish from :func:`~CPM.monte_carlo.run_monte_carlo`,
  sampling only the job's duration; ``None`` where incomplete samples reach
  the percentile;
- ``emergent_criticality``: fraction of completed samples in which the job is
  on the resource-constrained critical chain.

All finishes are hours from the outage start.  Only the emergent job is
uncertain here; plan-wide uncertainty is a separate forecast.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from .monte_carlo import distribution_from_dict, run_monte_carlo
from .outage_data import OutageData
from .pert import Pert

logger = logging.getLogger(__name__)

ENGINE_NAME = 'logos.CPM.dackar_adapter'
METHOD = 'resource_constrained_monte_carlo'

DEFAULT_SKILL_ALIASES: Dict[str, str] = {
    'MECH': 'MECHANIC',
    'MECHANICAL': 'MECHANIC',
    'ELEC': 'ELECTRICIAN',
    'ELECTRICAL': 'ELECTRICIAN',
    'WELD': 'WELDER',
    'RP': 'RCT',
    'HP': 'RCT',
}
"""DACKAR discipline codes → LOGOS skill types.  Extended or replaced with
``skill_aliases``; a skill already used by the plan is kept as it is."""

PlanSource = Union[str, os.PathLike, Mapping, OutageData]
PlanSpec = Union[Mapping[Any, PlanSource], Callable[[str, str], PlanSource]]


def _plan_from_source(source: PlanSource) -> OutageData:
    if isinstance(source, OutageData):
        return copy.deepcopy(source)
    if isinstance(source, Mapping):
        return OutageData.from_dict(copy.deepcopy(dict(source)))
    with open(source, 'r', encoding='utf-8') as f:
        return OutageData.from_dict(json.load(f))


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
        Extra discipline → skill-type aliases, merged over
        :data:`DEFAULT_SKILL_ALIASES`.
    """

    def __init__(self, plans: PlanSpec, *, sgs: str = 'max_use_res_ranked',
                 priority_rule: str = '', priority_policy: str = 'baseline',
                 n_workers: int = 1,
                 skill_aliases: Optional[Mapping[str, str]] = None) -> None:
        if not callable(plans) and not isinstance(plans, Mapping):
            raise TypeError("plans must be a mapping or a callable (outage_id, version) -> source")
        self._plans = plans
        self.sgs = sgs
        self.priority_rule = priority_rule
        self.priority_policy = priority_policy
        self.n_workers = n_workers
        self.skill_aliases = {**DEFAULT_SKILL_ALIASES,
                              **{k.upper(): v for k, v in (skill_aliases or {}).items()}}
        self._pert_cache: Dict[Tuple[str, str], Pert] = {}

    # ── Stage E: schedule_loader ──────────────────────────────────────────

    def load(self, outage_id: str, version: str = 'working') -> OutageData:
        """Return the plan for ``outage_id`` at ``version``.

        Raises
        ------
        KeyError
            If no plan is configured for the outage.
        """
        if callable(self._plans) and not isinstance(self._plans, Mapping):
            source = self._plans(outage_id, version)
        elif (outage_id, version) in self._plans:
            source = self._plans[(outage_id, version)]
        elif outage_id in self._plans:
            source = self._plans[outage_id]
        else:
            raise KeyError(f"no plan configured for outage {outage_id!r} (version {version!r})")
        if source is None:
            raise KeyError(f"no plan configured for outage {outage_id!r} (version {version!r})")
        data = _plan_from_source(source)
        data.outage_config.setdefault('version_id', f"{outage_id}::{version}")
        return data

    __call__ = load

    # ── Stage E: schedule_graph_builder ──────────────────────────────────

    def build(self, outage_data: OutageData) -> Pert:
        """Return a :class:`Pert` for the plan, critical-path data computed."""
        pert = Pert(outage_data=outage_data)
        pert.generateInfo()
        return pert

    # ── Stage E: schedule_engine ─────────────────────────────────────────

    def assess_insertion(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """
        Resource-constrained impact of inserting one emergent job.

        Request (JSON-ready)::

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
                            "lead_hours": 0.0},
              "n_samples": 1000,
              "seed": 42
            }

        Without ``duration_distribution`` the job keeps its planned duration
        and no samples are drawn (``finish_hours`` then all equal
        ``planned_finish_hours``).

        Returns
        -------
        dict
            ``engine``, ``method``, ``baseline_finish_hours``,
            ``planned_finish_hours``, ``finish_hours`` (``p50``/``p80``/``p90``,
            ``None`` when unreachable), ``probability_of_meeting_baseline``,
            ``emergent_criticality``, ``n_samples``, ``n_incomplete``,
            ``blocked``, ``seed``, ``sgs``, ``priority_rule``,
            ``priority_policy``, ``elapsed_seconds`` and ``notes``.

        Raises
        ------
        KeyError
            If the plan or an insertion task does not exist.
        ValueError
            If the request is malformed.
        """
        outage_id = request.get('outage_id')
        if not outage_id:
            raise ValueError("request.outage_id is required")
        version = request.get('schedule_version') or 'working'
        task = dict(request.get('emergent_task') or {})
        task_id = task.get('task_id')
        if not task_id:
            raise ValueError("request.emergent_task.task_id is required")
        planned = task.get('planned_duration_hours')
        if planned is None or not math.isfinite(float(planned)) or float(planned) < 0:
            raise ValueError("request.emergent_task.planned_duration_hours must be a finite number >= 0")
        planned = float(planned)
        insertion = dict(request.get('insertion') or {})
        after_id = insertion.get('after_task_id')
        before_id = insertion.get('before_task_id')
        lead = float(insertion.get('lead_hours') or 0.0)
        if lead < 0:
            raise ValueError("request.insertion.lead_hours must be >= 0")
        n_samples = int(request.get('n_samples') or 1000)
        seed = request.get('seed')

        plan = self._plan_pert(outage_id, version)
        for tid in (after_id, before_id):
            if tid is not None and tid not in plan.task_to_activity:
                raise KeyError(f"insertion task {tid!r} is not in the plan for {outage_id!r}")
        if task_id in plan.task_to_activity:
            raise ValueError(f"emergent task id {task_id!r} already exists in the plan")

        notes: List[str] = []
        resources = self._map_resources(task.get('required_resources') or [], plan, notes)

        baseline = plan.clone_for_analysis()
        rule = self.priority_rule
        baseline_finish = float(
            baseline.calculateScheduleWithResources(self.sgs, priority_rule=rule)['scheduled_duration'])

        modified = plan.clone_for_analysis()
        job_after = after_id
        if lead > 0:
            lead_id = f"{task_id}::LEAD"
            modified.insert_task({'task_id': lead_id, 'duration': lead,
                                  'description': 'Permit / approval lead time',
                                  'successors': [before_id] if before_id else []},
                                 after_task_id=after_id, before_task_id=before_id)
            job_after = lead_id
            notes.append(f"Permit/approval lead time of {lead:g} h modelled as a task "
                         "with no resources ahead of the emergent job.")
        job = {'task_id': task_id, 'duration': planned,
               'description': task.get('description') or task_id,
               'successors': [before_id] if before_id else [],
               'required_resources': resources}
        if task.get('location_id'):
            job['location_id'] = task['location_id']
        modified.insert_task(job, after_task_id=job_after, before_task_id=before_id)
        modified.resetInfo()
        modified.generateInfo()

        dist = task.get('duration_distribution')
        if dist:
            distribution_from_dict(dist)  # fail fast with a clear message
            result = run_monte_carlo(modified, {task_id: dist}, n_samples=n_samples, seed=seed,
                                     sgs=self.sgs, priority_rule=rule,
                                     priority_policy=self.priority_policy,
                                     n_workers=self.n_workers)
            pct = result.percentiles([50, 80, 90])
            finish = {f"p{int(p)}": (h if math.isfinite(h) else None) for p, h in pct.items()}
            planned_finish = float(result.planned_duration)
            out = {
                'probability_of_meeting_baseline': result.probability_of_finishing_by(baseline_finish),
                'emergent_criticality': float(result.criticality.get(task_id, 0.0)),
                'n_samples': result.n_samples,
                'n_incomplete': result.n_incomplete,
                'blocked': dict(result.blocked),
                'seed': result.seed,
                'elapsed_seconds': result.elapsed_seconds,
            }
            if result.n_incomplete:
                notes.append(f"{result.n_incomplete} of {result.n_samples} samples could not "
                             "finish every activity; they count as not finished.")
        else:
            res = modified.calculateScheduleWithResources(self.sgs, priority_rule=rule)
            complete = res['n_completed'] >= res['n_activities']
            planned_finish = float(res['scheduled_duration'])
            on_chain = any(a.name == task_id for a in modified.constrained_chain_set)
            finish = {k: (planned_finish if complete else None) for k in ('p50', 'p80', 'p90')}
            out = {
                'probability_of_meeting_baseline': float(complete and planned_finish <= baseline_finish + 1e-9),
                'emergent_criticality': float(on_chain) if complete else 0.0,
                'n_samples': 0,
                'n_incomplete': 0 if complete else 1,
                'blocked': {} if complete else {a.name: 1 for a in modified._ready},
                'seed': None,
                'elapsed_seconds': 0.0,
            }
            notes.append("No duration distribution given: the job keeps its planned "
                         "duration and no samples were drawn.")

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
            'priority_rule': rule,
            'priority_policy': self.priority_policy,
            'notes': notes,
        }

    # ── helpers ──────────────────────────────────────────────────────────

    def _plan_pert(self, outage_id: str, version: str) -> Pert:
        key = (outage_id, version)
        if key not in self._pert_cache:
            self._pert_cache[key] = self.build(self.load(outage_id, version))
        return self._pert_cache[key]

    def _map_resources(self, requirements, plan: Pert, notes: List[str]) -> List[dict]:
        """Map DACKAR crew requirements onto the plan's skill types."""
        known = set(getattr(getattr(plan, 'crew_pool', None), 'resources', None) or {})
        mapped: List[dict] = []
        for req in requirements:
            raw = req.get('skill_type') or req.get('discipline')
            count = int(req.get('crew_count') or req.get('crew_size') or 1)
            if not raw:
                continue
            skill = raw if raw in known else self.skill_aliases.get(str(raw).upper(), raw)
            if skill not in known:
                notes.append(f"Skill {raw!r} is not used by the plan; the job is modelled "
                             "without that crew requirement.")
                continue
            mapped.append({'skill_type': skill, 'crew_count': count})
        return mapped


__all__ = ['LogosScheduleAdapter', 'DEFAULT_SKILL_ALIASES', 'ENGINE_NAME', 'METHOD']
