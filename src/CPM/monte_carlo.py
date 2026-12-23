# Copyright 2020, Battelle Energy Alliance, LLC
# ALL RIGHTS RESERVED
"""
Native Monte Carlo for resource-constrained outage schedules.

Each sample draws a duration for every activity that has a distribution, runs
the resource-constrained scheduler (:meth:`Pert.calculateScheduleWithResources`)
and records the project finish and the resource-constrained critical chain.
The result gives finish-date percentiles, the chance of finishing by a given
time and a per-activity criticality index.  Unlike the RAVEN workflow
(``BaseCPMmodel``), this runs in-process with no RAVEN install.

Duration distributions
----------------------
Each activity's uncertainty is a *distribution description* that records its
type, parameters and provenance (``source``, ``n_observations``), so the
choice made for small samples stays visible downstream:

- :class:`Empirical`: weighted past durations, used as they are (about 10 or
  more similar past jobs);
- :class:`ThreePoint`: optimistic / most likely / pessimistic values with fixed
  probabilities, by default Swanson's rule 0.3 / 0.4 / 0.3 (small samples or a
  planner's estimate);
- :class:`LogNormal`: a parametric fit, kept for continuity with earlier
  studies; build it from a median and a log-standard deviation or from P50
  and P80.

:func:`distribution_from_dict` reads the JSON form of each type, which is the
interface for callers such as DACKAR.

Priority policy
---------------
``priority_policy='baseline'`` (the default) fixes the task order once and
keeps it for every sample: the plan of record.  The plan is scheduled with the
rule on the *planned* durations, as a plain run would, and every sample then
dispatches the activities in the order that schedule started them.  The
planned schedule reported is that dispatch on the planned durations; it
matches the plain run in all but a few cases (5 of 520 plan-rule pairs tested,
all with resource-based rules, finishing within 1 h of it).  This models executing a
plan whose sequence was set before the durations were known, the usual
non-anticipative policy for stochastic RCPSP.

The order is taken from the schedule rather than from the rule's values
because many rules rank most activities equally (the default slack-based
ordering gives almost every activity off the critical path the same value).
With tied values, a sampled duration can change which activity wins a crew,
and the sample is scheduled to a different plan: even a sample in which every
activity runs longer can then finish *before* the plan.  ``pert.priorities``,
when set, is used as given instead.

``priority_policy='per_sample'`` recomputes the priorities from each sample's
durations, as ``BaseCPMmodel`` does.  It lets the dispatching rule "see"
durations that would not be known yet, so it tends to be optimistic; it is
also the only option for dynamic rules, whose ranking depends on the schedule
state.

Activities without a distribution keep their planned duration.

Incomplete samples
------------------
A sample is incomplete when the scheduler cannot finish every activity: an
activity missed all of its time windows (the scheduler drops it, and its
successors can never start), a budget ran out (e.g. a crew's dose budget
cannot cover the next task once earlier tasks ran long), or the run hit the
scheduler's time limit.  :attr:`MonteCarloResult.blocked` names the activities
that could not start, which usually points to the cause.  An incomplete
sample has no finish, so it is recorded as an infinite finish rather than
dropped: it counts as "not finished" in
:meth:`MonteCarloResult.probability_of_finishing_by`, and a percentile is
infinite when incomplete samples reach into its tail.  Leaving such samples
out would make the forecast look better than it is.  The criticality index and
the mean are computed over completed samples only.

Parallel runs
-------------
``n_workers`` spreads the samples over processes; ``n_workers='auto'`` uses
the machine's cores when the run is long enough to pay for starting them
(estimated from the planned schedule, which is run first).  The draws, and
the scheduler's ``random`` seed for every sample (used by the shuffled
strategy and the ``random`` rule), are fixed before the split, so the result
does not depend on the number of workers.  Where processes are started by
*spawning* (macOS, Windows, and Linux from Python 3.14), a script that calls
:func:`run_monte_carlo` with workers must guard its entry point with
``if __name__ == "__main__":``.  If the worker processes cannot be
started the run falls back to a single process, with a warning.
"""
from __future__ import annotations

import contextlib
import logging
import math
import multiprocessing
import os
import pickle
import random
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, Iterable, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

from .priority_rules import get_rule

logger = logging.getLogger(__name__)

SWANSON_PROBABILITIES: Tuple[float, float, float] = (0.3, 0.4, 0.3)
"""Swanson's rule: P10 / P50 / P90 weighted 0.3 / 0.4 / 0.3."""

DEFAULT_PERCENTILES: Tuple[int, ...] = (50, 80, 90)
"""Finish-date percentiles reported by default."""

FINISH_TOLERANCE_HOURS = 1e-9
"""A finish this close after a target time still counts as meeting it (float noise)."""

PRIORITY_POLICIES: Tuple[str, ...] = ('baseline', 'per_sample')
"""Accepted values of ``priority_policy``."""

_Z80 = 0.8416212335729143
"""Standard normal quantile at 0.80."""

_DUMMY_NAMES = frozenset(('START', 'END'))

#: ``n_workers='auto'`` stays in one process when the samples are estimated to
#: take less than this many seconds there (starting a worker costs about a
#: second).
AUTO_PARALLEL_MIN_SECONDS = 4.0

#: ``n_workers='auto'`` gives every worker at least this many samples.
AUTO_MIN_SAMPLES_PER_WORKER = 4


# ---------------------------------------------------------------------------
# Distributions
# ---------------------------------------------------------------------------

def _check_provenance(source, n_observations):
    if not isinstance(source, str):
        raise ValueError(f"source must be a string, got {source!r}")
    if n_observations is not None:
        if isinstance(n_observations, bool) or not isinstance(n_observations, int) \
                or n_observations < 0:
            raise ValueError(f"n_observations must be a non-negative int, got {n_observations!r}")


def _finite_nonneg(name, value):
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative, got {value!r}")
    return value


def _normalized_probabilities(name, probs, n):
    p = np.asarray(probs, dtype=float)
    if p.shape != (n,):
        raise ValueError(f"{name} must have {n} entries, got {len(p)}")
    if not np.all(np.isfinite(p)) or np.any(p < 0) or p.sum() <= 0:
        raise ValueError(f"{name} must be finite, non-negative and not all zero")
    return tuple(float(x) for x in p / p.sum())


@dataclass(frozen=True)
class Empirical:
    """
    Weighted empirical distribution of past durations (hours).

    Parameters
    ----------
    values : sequence of float
        Observed durations, each finite and non-negative.
    weights : sequence of float, optional
        Non-negative weights, e.g. analog similarity scores; normalized to sum
        to one.  Equal weights when omitted.
    source : str, optional
        Where the values came from (e.g. ``'analogs:WO-123,WO-456'``).
    n_observations : int, optional
        Number of past jobs behind the values; defaults to ``len(values)``.
    """
    values: Tuple[float, ...]
    weights: Optional[Tuple[float, ...]] = None
    source: str = ''
    n_observations: Optional[int] = None
    type_name = 'empirical'

    def __post_init__(self):
        vals = tuple(_finite_nonneg('values', v) for v in self.values)
        if not vals:
            raise ValueError("Empirical needs at least one value")
        object.__setattr__(self, 'values', vals)
        if self.weights is not None:
            object.__setattr__(self, 'weights',
                               _normalized_probabilities('weights', self.weights, len(vals)))
        if self.n_observations is None:
            object.__setattr__(self, 'n_observations', len(vals))
        _check_provenance(self.source, self.n_observations)

    def sample(self, rng: np.random.Generator, size: int) -> np.ndarray:
        """
        Draw durations.

        Parameters
        ----------
        rng : numpy.random.Generator
            Random stream to draw from.
        size : int
            Number of draws.

        Returns
        -------
        numpy.ndarray
            ``size`` durations (hours).
        """
        return rng.choice(np.asarray(self.values), size=size, p=self.weights)

    def mean(self) -> float:
        """
        Expected duration.

        Returns
        -------
        float
            Mean duration (hours).
        """
        return float(np.average(self.values, weights=self.weights))

    def to_dict(self) -> dict:
        """
        JSON form of the distribution.

        Returns
        -------
        dict
            ``{"type": ..., ...}``, readable by :func:`distribution_from_dict`.
        """
        d = {'type': self.type_name, 'values': list(self.values)}
        if self.weights is not None:
            d['weights'] = list(self.weights)
        return _with_provenance(d, self)


@dataclass(frozen=True)
class ThreePoint:
    """
    Three-point categorical distribution (hours).

    Parameters
    ----------
    low, mid, high : float
        Optimistic, most likely and pessimistic durations,
        ``0 <= low <= mid <= high``.  With analog data these are typically the
        P10, P50 and P90 of the similar past jobs.
    probabilities : tuple of float, optional
        Probabilities of ``(low, mid, high)``, normalized to sum to one;
        default :data:`SWANSON_PROBABILITIES`.
    source, n_observations
        Provenance, as for :class:`Empirical`.
    """
    low: float
    mid: float
    high: float
    probabilities: Tuple[float, float, float] = SWANSON_PROBABILITIES
    source: str = ''
    n_observations: Optional[int] = None
    type_name = 'three_point'

    def __post_init__(self):
        low = _finite_nonneg('low', self.low)
        mid = _finite_nonneg('mid', self.mid)
        high = _finite_nonneg('high', self.high)
        if not low <= mid <= high:
            raise ValueError(f"ThreePoint needs low <= mid <= high, got {low}, {mid}, {high}")
        object.__setattr__(self, 'low', low)
        object.__setattr__(self, 'mid', mid)
        object.__setattr__(self, 'high', high)
        object.__setattr__(self, 'probabilities',
                           _normalized_probabilities('probabilities', self.probabilities, 3))
        _check_provenance(self.source, self.n_observations)

    def sample(self, rng: np.random.Generator, size: int) -> np.ndarray:
        """
        Draw durations.

        Parameters
        ----------
        rng : numpy.random.Generator
            Random stream to draw from.
        size : int
            Number of draws.

        Returns
        -------
        numpy.ndarray
            ``size`` durations (hours).
        """
        return rng.choice(np.array([self.low, self.mid, self.high]), size=size,
                          p=self.probabilities)

    def mean(self) -> float:
        """
        Expected duration.

        Returns
        -------
        float
            Mean duration (hours).
        """
        return float(np.dot([self.low, self.mid, self.high], self.probabilities))

    def to_dict(self) -> dict:
        """
        JSON form of the distribution.

        Returns
        -------
        dict
            ``{"type": ..., ...}``, readable by :func:`distribution_from_dict`.
        """
        d = {'type': self.type_name, 'low': self.low, 'mid': self.mid, 'high': self.high,
             'probabilities': list(self.probabilities)}
        return _with_provenance(d, self)


@dataclass(frozen=True)
class LogNormal:
    """
    Lognormal duration distribution (hours).

    Parameters
    ----------
    median : float
        Median duration, positive.
    sigma : float
        Standard deviation of ``log(duration)``, non-negative.
    source, n_observations
        Provenance, as for :class:`Empirical`.
    """
    median: float
    sigma: float
    source: str = ''
    n_observations: Optional[int] = None
    type_name = 'lognormal'

    def __post_init__(self):
        median = float(self.median)
        sigma = float(self.sigma)
        if not math.isfinite(median) or median <= 0:
            raise ValueError(f"LogNormal median must be finite and positive, got {median!r}")
        if not math.isfinite(sigma) or sigma < 0:
            raise ValueError(f"LogNormal sigma must be finite and non-negative, got {sigma!r}")
        object.__setattr__(self, 'median', median)
        object.__setattr__(self, 'sigma', sigma)
        _check_provenance(self.source, self.n_observations)

    @classmethod
    def from_percentiles(cls, p50: float, p80: float, source: str = '',
                         n_observations: Optional[int] = None) -> 'LogNormal':
        """
        Lognormal through a given P50 and P80.

        Parameters
        ----------
        p50, p80 : float
            Median and 80th percentile (hours), ``0 < p50 <= p80``.
        source, n_observations
            Provenance, as for :class:`Empirical`.

        Returns
        -------
        LogNormal
            ``median = p50``, ``sigma = ln(p80 / p50) / z_0.8``.

        Raises
        ------
        ValueError
            If the percentiles are not ``0 < p50 <= p80`` and finite.
        """
        p50, p80 = float(p50), float(p80)
        if not (p50 > 0 and p80 >= p50 and math.isfinite(p80)):
            raise ValueError(f"LogNormal.from_percentiles needs 0 < p50 <= p80, got {p50}, {p80}")
        return cls(p50, math.log(p80 / p50) / _Z80, source=source, n_observations=n_observations)

    def sample(self, rng: np.random.Generator, size: int) -> np.ndarray:
        """
        Draw durations.

        Parameters
        ----------
        rng : numpy.random.Generator
            Random stream to draw from.
        size : int
            Number of draws.

        Returns
        -------
        numpy.ndarray
            ``size`` durations (hours).
        """
        return self.median * np.exp(self.sigma * rng.standard_normal(size))

    def mean(self) -> float:
        """
        Expected duration.

        Returns
        -------
        float
            Mean duration (hours).
        """
        return self.median * math.exp(0.5 * self.sigma ** 2)

    def to_dict(self) -> dict:
        """
        JSON form of the distribution.

        Returns
        -------
        dict
            ``{"type": ..., ...}``, readable by :func:`distribution_from_dict`.
        """
        return _with_provenance({'type': self.type_name, 'median': self.median,
                                 'sigma': self.sigma}, self)


Distribution = Union[Empirical, ThreePoint, LogNormal]


def _with_provenance(d: dict, dist) -> dict:
    if dist.source:
        d['source'] = dist.source
    if dist.n_observations is not None:
        d['n_observations'] = dist.n_observations
    return d


def distribution_from_dict(d: Mapping) -> Distribution:
    """
    Build a distribution from its JSON form.

    Accepted forms (``source`` and ``n_observations`` are optional in all)::

        {"type": "empirical",   "values": [...], "weights": [...]}
        {"type": "three_point", "low": 8, "mid": 12, "high": 20,
                                "probabilities": [0.3, 0.4, 0.3]}
        {"type": "lognormal",   "median": 12, "sigma": 0.3}
        {"type": "lognormal",   "p50": 12, "p80": 15}

    Parameters
    ----------
    d : mapping
        The JSON object.

    Returns
    -------
    Empirical, ThreePoint or LogNormal

    Raises
    ------
    ValueError
        If the type is unknown, keys are missing or unexpected, or values are
        invalid.
    """
    if not isinstance(d, Mapping):
        raise ValueError(f"distribution must be a mapping, got {type(d).__name__}")
    kind = d.get('type')
    prov = {k: d[k] for k in ('source', 'n_observations') if k in d}
    allowed = {
        'empirical': {'values', 'weights'},
        'three_point': {'low', 'mid', 'high', 'probabilities'},
        'lognormal': {'median', 'sigma', 'p50', 'p80'},
    }
    if kind not in allowed:
        raise ValueError(f"unknown distribution type {kind!r}; expected one of {sorted(allowed)}")
    extra = set(d) - allowed[kind] - {'type', 'source', 'n_observations'}
    if extra:
        raise ValueError(f"unexpected keys for {kind!r} distribution: {sorted(extra)}")
    for key in ('values', 'weights', 'probabilities'):
        if d.get(key) is not None and not isinstance(d[key], (list, tuple)):
            raise ValueError(f"{kind!r} distribution: {key!r} must be a list, "
                             f"got {type(d[key]).__name__}")
    # Text (and true/false) where a number belongs is refused, including
    # numeric text such as "12" that the constructors would otherwise accept.
    for key in ('values', 'weights', 'probabilities', 'low', 'mid', 'high',
                'median', 'sigma', 'p50', 'p80'):
        value = d.get(key)
        items = value if isinstance(value, (list, tuple)) else [value]
        if any(isinstance(x, (str, bool)) for x in items):
            raise ValueError(f"{kind!r} distribution: {key!r} must be a number, "
                             f"got {value!r}")
    try:
        if kind == 'empirical':
            w = d.get('weights')
            return Empirical(tuple(d['values']), None if w is None else tuple(w), **prov)
        if kind == 'three_point':
            return ThreePoint(d['low'], d['mid'], d['high'],
                              tuple(d.get('probabilities', SWANSON_PROBABILITIES)), **prov)
        if 'median' in d or 'sigma' in d:
            if 'p50' in d or 'p80' in d:
                raise ValueError("give either median/sigma or p50/p80 for a lognormal, not both")
            return LogNormal(d['median'], d['sigma'], **prov)
        return LogNormal.from_percentiles(d['p50'], d['p80'], **prov)
    except KeyError as exc:
        raise ValueError(f"{kind!r} distribution is missing key {exc.args[0]!r}") from None
    except TypeError as exc:            # e.g. a null or text value where a number belongs
        raise ValueError(f"{kind!r} distribution has an invalid value: {exc}") from None


def _as_distribution(task_id: str, dist) -> Distribution:
    if isinstance(dist, (Empirical, ThreePoint, LogNormal)):
        return dist
    if isinstance(dist, Mapping):
        try:
            return distribution_from_dict(dist)
        except ValueError as exc:
            raise ValueError(f"activity {task_id!r}: {exc}") from None
    raise ValueError(f"activity {task_id!r}: unsupported distribution {type(dist).__name__}")


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

@dataclass
class MonteCarloResult:
    """
    Outcome of :func:`run_monte_carlo`.

    Durations are hours from the outage start (``start_time``).

    Attributes
    ----------
    n_samples : int
        Number of samples run.
    sgs : str
        Schedule-generation strategy used.
    priority_rule : str
        Priority rule (``''``: the scheduler's default).
    priority_policy : str
        ``'baseline'`` or ``'per_sample'``.
    start_time : datetime
        Outage start; every hour is counted from it.
    elapsed_seconds : float
        Wall-clock time of the run.
    n_workers : int
        Processes the samples ran on.
    finish_hours : numpy.ndarray
        Project finish of every sample, ``inf`` for an incomplete one.
    planned_duration : float
        Resource-constrained finish with the planned durations and the same
        priority policy, i.e. the single-date plan; ``inf`` when that
        schedule does not complete every activity (``planned_complete``).
    planned_complete : bool
        Whether the planned schedule completes every activity.
    planned_cpm_duration : float
        Unconstrained critical-path length with the planned durations.
    criticality : dict
        ``{task_id: fraction of completed samples in which the activity is on
        the resource-constrained critical chain}``, for every activity except
        START/END.
    n_incomplete : int
        Samples in which the scheduler did not complete every activity.
    window_missed : dict
        ``{task_id: number of samples in which it missed all its time
        windows}``; such samples are among the incomplete ones.
    blocked : dict
        ``{task_id: number of incomplete samples in which the activity was
        ready (all predecessors done) but never started}``.
    seed : int
        Seed that reproduces the run (generated when none was given).
    distributions : dict
        ``{task_id: distribution JSON}`` actually used.
    """
    n_samples: int
    seed: int
    sgs: str
    priority_rule: str
    priority_policy: str
    start_time: datetime
    planned_duration: float
    planned_cpm_duration: float
    finish_hours: np.ndarray
    criticality: Dict[str, float]
    n_incomplete: int
    distributions: Dict[str, dict]
    elapsed_seconds: float = 0.0
    window_missed: Dict[str, int] = field(default_factory=dict)
    blocked: Dict[str, int] = field(default_factory=dict)
    n_workers: int = 1
    planned_complete: bool = True

    @property
    def n_completed(self) -> int:
        """Number of samples that completed every activity."""
        return int(np.isfinite(self.finish_hours).sum())

    def percentile(self, p: float) -> float:
        """
        Finish by which a fraction ``p``/100 of the samples are done.

        Uses the inverted empirical CDF, so the value is always one of the
        sampled finishes.

        Parameters
        ----------
        p : float
            Percentile, in ``[0, 100]``.

        Returns
        -------
        float
            Finish (hours); ``inf`` when incomplete samples reach the
            percentile.

        Raises
        ------
        ValueError
            If ``p`` is outside ``[0, 100]``.
        """
        if not 0 <= p <= 100:
            raise ValueError(f"percentile must be in [0, 100], got {p}")
        ordered = np.sort(self.finish_hours)
        idx = min(max(math.ceil(p / 100.0 * len(ordered)) - 1, 0), len(ordered) - 1)
        return float(ordered[idx])

    def percentiles(self, ps: Iterable[float] = DEFAULT_PERCENTILES) -> Dict[float, float]:
        """
        Several percentiles at once.

        Parameters
        ----------
        ps : iterable of float
            Percentiles, each in ``[0, 100]`` (default
            :data:`DEFAULT_PERCENTILES`).

        Returns
        -------
        dict
            ``{p: finish hours}``, as :meth:`percentile`.
        """
        return {p: self.percentile(p) for p in ps}

    def probability_of_finishing_by(self, hours: float) -> float:
        """
        Probability of finishing by a given time.

        Parameters
        ----------
        hours : float
            Hours from the outage start.

        Returns
        -------
        float
            Fraction of all samples (incomplete ones count as late) that finish
            at or before ``hours``, within :data:`FINISH_TOLERANCE_HOURS`.
        """
        return float(np.mean(self.finish_hours <= hours + FINISH_TOLERANCE_HOURS))

    def finish_datetime(self, hours: float) -> datetime:
        """
        Calendar time of a finish.

        Parameters
        ----------
        hours : float
            Hours from the outage start.

        Returns
        -------
        datetime
            ``start_time + hours``.
        """
        return self.start_time + timedelta(hours=float(hours))

    def most_critical(self, n: int = 10) -> Sequence[Tuple[str, float]]:
        """
        The activities most often on the critical chain.

        Parameters
        ----------
        n : int
            How many to return.

        Returns
        -------
        list of (str, float)
            ``(task_id, criticality)``, highest first; ties by id.
        """
        return sorted(self.criticality.items(), key=lambda kv: (-kv[1], kv[0]))[:n]

    def to_dict(self, ps: Iterable[float] = DEFAULT_PERCENTILES) -> dict:
        """
        JSON-ready summary of the run, without the per-sample arrays.

        Parameters
        ----------
        ps : iterable of float, optional
            Percentiles to report (default ``DEFAULT_PERCENTILES``).

        Returns
        -------
        dict
            The counts, settings and provenance fields of the result, the
            planned durations (``None`` for a planned schedule that did not
            complete), ``probability_of_meeting_plan``, the mean and standard
            deviation over completed samples, and ``percentiles`` as
            ``[{"p": ..., "hours": ..., "finish": ISO date}]`` with ``None``
            for a percentile no completed sample reaches.  Every value is a
            JSON type.
        """
        out = {
            'n_samples': self.n_samples,
            'n_completed': self.n_completed,
            'n_incomplete': self.n_incomplete,
            'window_missed': dict(self.window_missed),
            'blocked': dict(self.blocked),
            'seed': self.seed,
            'sgs': self.sgs,
            'priority_rule': self.priority_rule,
            'priority_policy': self.priority_policy,
            'start_time': self.start_time.isoformat(),
            'planned_complete': self.planned_complete,
            'planned_duration_hours': (self.planned_duration
                                       if math.isfinite(self.planned_duration) else None),
            'planned_cpm_duration_hours': self.planned_cpm_duration,
            'criticality': dict(self.criticality),
            'distributions': dict(self.distributions),
            'elapsed_seconds': self.elapsed_seconds,
            'n_workers': self.n_workers,
        }
        out['probability_of_meeting_plan'] = (
            self.probability_of_finishing_by(self.planned_duration)
            if math.isfinite(self.planned_duration) else None)
        done = self.finish_hours[np.isfinite(self.finish_hours)]
        out['mean_hours_completed'] = float(np.mean(done)) if len(done) else None
        out['std_hours_completed'] = float(np.std(done)) if len(done) else None
        out['percentiles'] = [
            {'p': p,
             'hours': h if math.isfinite(h) else None,
             'finish': self.finish_datetime(h).isoformat() if math.isfinite(h) else None}
            for p, h in self.percentiles(ps).items()]
        return out


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

_SCHEDULER_STREAM = 0x5C4ED


def _scheduler_seed(seed: int, sample: Optional[int]) -> int:
    """Seed for Python's ``random`` before one schedule run.

    The scheduler's randomized strategies (``sgs='max_use_res_shuffled'``,
    ``priority_rule='random'``) draw from the ``random`` module.  Seeding it
    from ``(seed, sample index)`` before every run makes each sample
    reproducible and the same in every worker, so results do not depend on
    ``n_workers``.  ``sample=None`` is the planned run.
    """
    key = 0 if sample is None else int(sample) + 1
    state = np.random.SeedSequence([seed, _SCHEDULER_STREAM, key]).generate_state(1, np.uint64)
    return int(state[0])


def _task_stream(seed: int, task_id: str) -> np.random.Generator:
    # One stream per activity, keyed by its id: adding or removing another
    # activity's distribution leaves this activity's draws unchanged (common
    # random numbers when comparing scenarios).
    # The id's bytes, with their length first, key the stream: two different
    # ids never share one (a 32-bit hash of the id could).
    raw = task_id.encode('utf-8')
    return np.random.default_rng([seed, len(raw), *raw])


def plan_order_priorities(starts: Mapping[str, Optional[float]],
                          tie_break: Optional[Mapping[str, float]] = None,
                          joined: Optional[Mapping[str, float]] = None) -> Dict[str, float]:
    """
    Priorities that dispatch a plan in the order of its schedule.

    Parameters
    ----------
    starts : mapping
        ``{task_id: start hour}`` of the scheduled plan (``None``: never
        started, ranked last).
    tie_break : mapping, optional
        ``{task_id: priority}`` (higher first) that orders activities with the
        same start, typically the rule's own values.
    joined : mapping, optional
        ``{task_id: ready hour}`` for activities added to the plan (e.g. an
        emergent job): each enters at its ready hour, after the planned
        activities that start at the same hour.

    Returns
    -------
    dict
        ``{task_id: value}``, higher first, all distinct, in ``(0, 1]``.
    """
    tie_break = tie_break or {}
    keys = [(math.inf if start is None else float(start), 0,
             -float(tie_break.get(name, 0.0)), name) for name, start in starts.items()]
    keys += [(float(hour), 1, 0.0, name) for name, hour in (joined or {}).items()]
    keys.sort()
    n = len(keys)
    return {key[3]: 1.0 - rank / n for rank, key in enumerate(keys)}


def schedule_start_hours(pert) -> Dict[str, Optional[float]]:
    """
    Start hours of the plan's last schedule run.

    Parameters
    ----------
    pert : Pert
        A plan that has been scheduled.

    Returns
    -------
    dict
        ``{task_id: hours from pert.startTime}``; ``None`` for an activity
        that did not start.
    """
    t0 = pert.startTime
    out: Dict[str, Optional[float]] = {}
    for name, act in _activity_map(pert).items():
        start = getattr(act, 'startTime', None)
        out[name] = (None if start is None or t0 is None
                     else (start - t0).total_seconds() / 3600.0)
    return out


def _plan_of_record(pert, priority_rule: str, sgs: str) -> Dict[str, float]:
    """Fixed order for the baseline policy: the plan's own schedule order.

    The plan is scheduled with the rule, exactly as a plain run would, and
    the order is the order that schedule started the activities; the rule's
    values only break ties between activities started at the same time.
    """
    if pert.priorities:
        return dict(pert.priorities)
    rule_values = _baseline_priorities(pert, priority_rule)   # also checks the rule is static
    pert.calculateScheduleWithResources(sgs, priority_rule=priority_rule)
    return plan_order_priorities(schedule_start_hours(pert), rule_values)


def _baseline_priorities(pert, priority_rule: str) -> Dict[str, float]:
    """Fixed ``{task_id: priority}`` (higher first) from the planned durations."""
    if pert.priorities:
        return dict(pert.priorities)
    if not priority_rule:
        # The scheduler's default slack-based ordering, frozen.
        pert._compute_priority_cache('TF_based')
        frozen = {a.returnName(): float(v) for a, v in pert._priority_cache.items()}
        pert._priority_cache = {}
        return frozen
    spec = get_rule(priority_rule)
    components = spec.components or (spec.key,)
    if any(get_rule(c).kind != 'static' for c in components):
        raise ValueError(
            f"priority rule {priority_rule!r} is not static, so it cannot be fixed "
            "from the planned durations; use priority_policy='per_sample'")
    ranked = pert.priority_calculation(list(pert.forwardDict), priority_rule)
    return {a.returnName(): float(w) for a, _, w in ranked}


def _activity_map(pert) -> Dict[str, object]:
    for act in pert.forwardDict:
        pert.task_to_activity.setdefault(act.name, act)
    return {act.name: act for act in pert.forwardDict}


@contextlib.contextmanager
def _quiet(logger_name: str, level: int = logging.ERROR):
    # The scheduler logs two INFO lines (and warnings already summarized in
    # the result) per run; silence them for the duration of the samples.
    lg = logging.getLogger(logger_name)
    old = lg.level
    lg.setLevel(max(level, old))
    try:
        yield
    finally:
        lg.setLevel(old)


def _run_samples(pert, ids, draws, columns, sgs, run_rule, seed) -> dict:
    """Run samples ``columns`` on ``pert``; return tallies.

    ``draws`` holds one column per entry of ``columns`` (in that order);
    ``columns`` are the samples' numbers, which key the scheduler's seed.
    """
    finishes = np.full(len(columns), np.inf)
    on_chain: Dict[str, int] = {}
    window_missed: Dict[str, int] = {}
    blocked: Dict[str, int] = {}
    n_incomplete = 0
    with _quiet(type(pert).__module__):
        for j, k in enumerate(columns):
            pert.set_durations({tid: float(draws[row, j]) for row, tid in enumerate(ids)},
                               extended_metrics=False)
            random.seed(_scheduler_seed(seed, k))
            res = pert.calculateScheduleWithResources(sgs, priority_rule=run_rule)
            for tid in {v.get('activity') for v in res.get('window_violations') or []}:
                if tid is not None:
                    window_missed[tid] = window_missed.get(tid, 0) + 1
            if res['n_completed'] < res['n_activities']:
                n_incomplete += 1
                for act in pert._ready:
                    blocked[act.name] = blocked.get(act.name, 0) + 1
                continue
            finishes[j] = float(res['scheduled_duration'])
            for act in pert.constrained_chain_set:
                on_chain[act.name] = on_chain.get(act.name, 0) + 1
    return {'columns': list(columns), 'finishes': finishes, 'on_chain': on_chain,
            'window_missed': window_missed, 'blocked': blocked,
            'n_incomplete': n_incomplete}


def _worker(pert_bytes, ids, draws, columns, sgs, run_rule, seed) -> dict:
    # Runs in a child process on its own copy of the plan.
    return _run_samples(pickle.loads(pert_bytes), ids, draws, columns, sgs, run_rule, seed)


def _merge_counts(into: Dict[str, int], part: Mapping[str, int]) -> None:
    for key, count in part.items():
        into[key] = into.get(key, 0) + count


def auto_workers(n_samples: int, seconds_per_sample: float,
                 cpu_count: Optional[int] = None) -> int:
    """
    Processes for ``n_workers='auto'``.

    One process when the samples would take less than
    ``AUTO_PARALLEL_MIN_SECONDS`` in one process; otherwise up to every core,
    keeping at least ``AUTO_MIN_SAMPLES_PER_WORKER`` samples per worker.

    Parameters
    ----------
    n_samples : int
        Number of samples to run.
    seconds_per_sample : float
        Estimated time of one sample (the planned schedule's run time).
    cpu_count : int, optional
        Cores to use; default ``os.cpu_count()``.

    Returns
    -------
    int
        Number of processes, at least 1.
    """
    cores = cpu_count or os.cpu_count() or 1
    if cores < 2 or n_samples * max(seconds_per_sample, 0.0) < AUTO_PARALLEL_MIN_SECONDS:
        return 1
    return max(1, min(cores, n_samples // AUTO_MIN_SAMPLES_PER_WORKER))


def _starting_worker() -> bool:
    """True while this process is a worker still importing the main script."""
    return bool(getattr(multiprocessing.current_process(), '_inheriting', False))


def _run_parallel(pert, ids, draws, n_samples, n_workers, sgs, run_rule, seed):
    """Samples split over ``n_workers`` processes; ``None`` if they cannot start."""
    # The plan is pickled after the baseline priorities are set, so every
    # worker schedules with the same fixed order.
    pert_bytes = pickle.dumps(pert)
    chunks = np.array_split(np.arange(n_samples), n_workers)
    try:
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            # Each worker gets only its own samples' draws.
            return list(pool.map(_worker, [pert_bytes] * n_workers, [ids] * n_workers,
                                 [draws[:, c] for c in chunks], [c.tolist() for c in chunks],
                                 [sgs] * n_workers, [run_rule] * n_workers,
                                 [seed] * n_workers))
    except (BrokenProcessPool, OSError) as exc:
        # Only failures to run the workers fall back; an error raised by a
        # sample itself (in the worker) propagates as it would in one process.
        if _starting_worker():
            # Inside a worker that is importing an unguarded script: fail fast so
            # the worker exits and only the main process falls back.
            raise
        logger.warning(
            "Monte Carlo: worker processes could not run (%s: %s); running the %d samples "
            "in one process.  A script that uses workers where processes are spawned (macOS, "
            "Windows, and Linux from Python 3.14) needs an "
            "'if __name__ == \"__main__\":' guard.", type(exc).__name__, exc, n_samples)
        return None


def run_monte_carlo(pert, distributions: Mapping[str, Union[Distribution, Mapping]],
                    n_samples: int = 1000, seed: Optional[int] = None, *,
                    sgs: str = 'max_use_res_ranked', priority_rule: str = '',
                    priority_policy: str = 'baseline',
                    n_workers: Union[int, str] = 1) -> MonteCarloResult:
    """
    Monte Carlo of the resource-constrained schedule.

    Parameters
    ----------
    pert : Pert
        Plan with resource pools and ``startTime`` set.  Its durations and
        priorities are restored on return; its schedule state (start/end
        times) is that of the last run in this process (the last sample with
        one process, the planned schedule with several), so rerun the
        scheduler to get the planned schedule back.
    distributions : mapping
        ``{task_id: distribution}``, each an :class:`Empirical`,
        :class:`ThreePoint` or :class:`LogNormal`, or its JSON form (see
        :func:`distribution_from_dict`).  Other activities keep their planned
        duration.
    n_samples : int, optional
        Number of samples (default 1000).
    seed : int, optional
        Seed for reproducible runs; generated (and reported in the result)
        when omitted.  It also seeds Python's ``random`` module before the
        planned run and every sample (for the randomized strategies); the
        caller's ``random`` state is restored on return.  The module is
        global, so other threads that use ``random`` while a run is in
        progress share and disturb that stream: run Monte Carlo and other
        ``random`` users in separate threads only when neither needs
        reproducible draws.
    sgs : str, optional
        Schedule generation scheme passed to the scheduler.
    priority_rule : str, optional
        Named priority rule; empty uses the scheduler's default slack-based
        ordering.  Ignored when ``pert.priorities`` is set, which then fixes
        the order.
    priority_policy : {'baseline', 'per_sample'}, optional
        ``'baseline'`` (default) dispatches every sample in the order the
        planned schedule started the activities (the plan of record);
        ``'per_sample'`` recomputes the rule's priorities from each sample's
        durations (see the module docstring).
    n_workers : int or 'auto', optional
        Processes to spread the samples over (default 1: run in this
        process).  ``'auto'`` uses up to every core when the samples are
        estimated to take more than ``AUTO_PARALLEL_MIN_SECONDS`` in one
        process, and one process otherwise (see the module docstring).
        Each worker gets its own copy of the plan; the draws and the
        scheduler's random seed are fixed per sample before the split, so
        the result does not depend on ``n_workers``.

    Returns
    -------
    MonteCarloResult

    Raises
    ------
    ValueError
        If arguments or distributions are invalid, or the rule cannot be fixed
        under the baseline policy.
    KeyError
        If a distribution names an activity that is not in the plan.
    """
    if isinstance(n_samples, bool) or not isinstance(n_samples, int) or n_samples < 1:
        raise ValueError(f"n_samples must be a positive int, got {n_samples!r}")
    if n_workers != 'auto' and (isinstance(n_workers, bool) or not isinstance(n_workers, int)
                                or n_workers < 1):
        raise ValueError(f"n_workers must be a positive int or 'auto', got {n_workers!r}")
    if priority_policy not in PRIORITY_POLICIES:
        raise ValueError(f"priority_policy must be one of {PRIORITY_POLICIES}, "
                         f"got {priority_policy!r}")
    if not pert.startTime:
        raise ValueError("pert.startTime must be set before running the Monte Carlo")
    if not distributions:
        raise ValueError("distributions is empty: give at least one activity a distribution")

    acts = _activity_map(pert)
    missing = sorted(set(distributions) - set(acts))
    if missing:
        raise KeyError(f"distributions name activities not in the plan: {missing}")
    dists = {tid: _as_distribution(tid, distributions[tid]) for tid in sorted(distributions)}
    if priority_rule:
        try:
            get_rule(priority_rule)  # fail fast on an unknown rule
        except IOError as exc:
            raise ValueError(str(exc)) from None

    if seed is None:
        seed = int(np.random.SeedSequence().entropy % (2 ** 63))
    elif isinstance(seed, bool) or not isinstance(seed, (int, np.integer)) or seed < 0:
        raise ValueError(f"seed must be a non-negative int, got {seed!r}")
    seed = int(seed)

    ids = list(dists)
    draws = np.empty((len(ids), n_samples))
    for row, tid in enumerate(ids):
        draws[row] = np.maximum(dists[tid].sample(_task_stream(seed, tid), n_samples), 0.0)

    planned = {tid: float(acts[tid].duration) for tid in ids}
    original_priorities = None if pert.priorities is None else dict(pert.priorities)
    names = sorted(n for n in acts if n.upper() not in _DUMMY_NAMES)
    finishes = np.full(n_samples, np.inf)
    on_chain: Dict[str, int] = {}
    window_missed: Dict[str, int] = {}
    blocked: Dict[str, int] = {}
    n_incomplete = 0
    t0 = time.perf_counter()
    random_state = random.getstate()      # restored on return: the caller's stream is untouched

    try:
        pert.generateInfo()
        random.seed(_scheduler_seed(seed, None))
        if priority_policy == 'baseline':
            pert.priorities = _plan_of_record(pert, priority_rule, sgs)
            run_rule = ''
        else:
            run_rule = priority_rule
        random.seed(_scheduler_seed(seed, None))
        t_base = time.perf_counter()
        base = pert.calculateScheduleWithResources(sgs, priority_rule=run_rule)
        seconds_per_sample = time.perf_counter() - t_base
        planned_complete = base['n_completed'] >= base['n_activities']
        planned_duration = float(base['scheduled_duration']) if planned_complete else math.inf
        planned_cpm = float(base['cpm_duration'])
        if not planned_complete:
            logger.warning(
                "Monte Carlo: the planned schedule itself completes only %d of %d activities; "
                "its finish is reported as not finished (inf)",
                base['n_completed'], base['n_activities'])

        if n_workers == 'auto':
            n_workers = auto_workers(n_samples, seconds_per_sample)
        n_workers = min(n_workers, n_samples)
        parts = None
        if n_workers > 1:
            parts = _run_parallel(pert, ids, draws, n_samples, n_workers, sgs, run_rule, seed)
            if parts is None:
                n_workers = 1
        if parts is None:
            parts = [_run_samples(pert, ids, draws, range(n_samples), sgs, run_rule, seed)]
        for part in parts:
            finishes[part['columns']] = part['finishes']
            n_incomplete += part['n_incomplete']
            _merge_counts(on_chain, part['on_chain'])
            _merge_counts(window_missed, part['window_missed'])
            _merge_counts(blocked, part['blocked'])
    finally:
        pert.set_durations(planned)
        pert.priorities = original_priorities
        random.setstate(random_state)

    elapsed = time.perf_counter() - t0
    n_done = n_samples - n_incomplete
    if n_incomplete:
        logger.warning("Monte Carlo: %d of %d samples did not complete every activity "
                       "(recorded as not finished)", n_incomplete, n_samples)
    logger.info("Monte Carlo: %d samples (%d activities sampled) in %.1f s on %d process(es)",
                n_samples, len(ids), elapsed, n_workers)

    return MonteCarloResult(
        n_samples=n_samples,
        seed=seed,
        sgs=sgs,
        priority_rule=priority_rule,
        priority_policy=priority_policy,
        start_time=pert.startTime,
        planned_duration=planned_duration,
        planned_cpm_duration=planned_cpm,
        finish_hours=finishes,
        criticality={n: (on_chain.get(n, 0) / n_done if n_done else 0.0) for n in names},
        n_incomplete=n_incomplete,
        distributions={tid: d.to_dict() for tid, d in dists.items()},
        elapsed_seconds=elapsed,
        window_missed=window_missed,
        n_workers=n_workers,
        blocked=blocked,
        planned_complete=planned_complete,
    )
