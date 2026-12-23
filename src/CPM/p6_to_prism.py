"""
Convert a Primavera P6 XER export into a PRISM outage plan.

The output follows ``outage_schema.json`` (next to this module) and is checked
against it by default.  No P6 software or third-party XER library is needed:
the export is read with the small reader below.

Three inputs
------------
``xer``
    The P6 export.  Read with the standard ``%T/%F/%R/%E`` table layout,
    UTF-8 or Windows-1252 (the usual P6 encoding) detected automatically.
``mapping`` (:class:`SiteMapping`, JSON)
    Where this site keeps the fields P6 has no standard place for: which
    activity codes and user-defined fields (UDFs) hold the work location,
    hold-point type, dose rate, zones, required system states, mobilization
    lead and work windows, and whether WBS groups come from the P6 WBS.
    Without a mapping only the standard P6 content is converted.
``supplement`` (JSON)
    Plant data P6 does not hold: ``locations`` (with their limits),
    ``plant_systems``, ``safety_functions``, ``consumables`` (stock and
    restocks), per-crew and per-equipment fields (``resources`` /
    ``equipment``, e.g. ``resource_type`` and ``dose_budget_per_worker_mrem``),
    ``outage`` fields, and ``task_overrides`` (fields replaced on named
    activities, e.g. ``modes`` or ``required_resources`` with
    ``alternative_skill_types``).

What is converted from standard P6
----------------------------------
* Activities (``TASK``): activity ID (``task_code``) → ``task_id``, name →
  ``description``, planned (or remaining) duration in hours.  Level-of-effort
  and WBS-summary activities are left out; milestones get a small positive
  duration (the plan format requires ``duration > 0``).
* Links (``TASKPRED``): finish-to-start with zero or positive lag.  LOGOS has
  no start-to-start, finish-to-finish or start-to-finish link and no negative
  lag; see ``non_fs_links`` and the report.
* Crews, equipment and materials (``RSRC`` by resource type) and their
  assignments (``TASKRSRC``): workers per hour → ``crew_count``.  Assignments
  made to a role with no resource named (``ROLES``) become crews named after
  the role.  Limits over time come from ``RSRCRATE`` for resources and
  ``ROLELIMIT`` (or ``ROLERATE``) for roles: ``max_qty_per_hr`` from each
  row's ``start_date`` until the next row; the last row runs to the end of the
  target end date.
* Date constraints (``cstr_type`` / ``cstr_type2``) → time windows in hours
  from the outage start.
* Project dates → ``outage``.  P6 calendars are not copied to
  ``working_hours_per_day`` (PRISM gates work to that many hours from
  midnight); work runs around the clock and ``calendar`` says whether P6
  working hours are stretched to elapsed time (the default) or kept.
  Activities on calendars shorter than 24 x 7 are reported either way, and a
  shorter project calendar is recorded in ``outage.source_calendar``.

Mid-outage exports
------------------
With ``duration_basis='remaining'`` the plan is a re-plan from the P6 data
date (``PROJECT.last_recalc_date``, never earlier than the planned start):
finished activities and their links are left out, activities in progress keep
their remaining duration, and nothing starts before the data date.  The plan
starts at midnight of the data-date day, so all hours, constraint dates
included, are measured from that midnight (a constraint at 06:00 the next day,
with a 14:00 data date, is hour 30, not 16).  A link from a finished activity still holds:
its successor waits for the actual finish (or start, for start-to-start and
start-to-finish links) plus the lag.  The plan starts on the data-date day, so hours
given from the first outage day (supplement task-override windows and restock
deliveries, P6 user-field windows) are moved back by the days that have
passed; windows already closed are dropped.  Consumable stock adds the
deliveries already made and takes off what finished and in-progress work used
(``TASKRSRC`` actual quantities, else target minus remaining).  Everything
moved, dropped or used up is reported.  Out-of-sequence progress is reported.

The report
----------
Every approximation, dropped item and unresolved reference is recorded in
:class:`ConversionReport` (``error`` / ``warning`` / ``info``), so nothing is
changed silently.  A plan with errors is still returned; check
``report.ok`` before using it.  Schema violations are reported as errors too.

Usage::

    from CPM.p6_to_prism import convert_xer
    result = convert_xer("export.xer", mapping="site_mapping.json",
                         supplement="plant_supplement.json")
    print(result.report.summary())
    plan = result.plan

    # or from the command line (from src/)
    python -m CPM.p6_to_prism export.xer \\
        --mapping site_mapping.json --supplement plant_supplement.json \\
        --out plan.json --report report.json

The round-trip fixture is the 68-activity outage demo written as a P6 export
(``doc/demos/rcpsp/p6_import/``).
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

import networkx as nx

JsonDict = Dict[str, Any]
PathLike = Union[str, Path]

NON_FS_POLICIES = ("fs", "drop", "error")
DURATION_BASES = ("planned", "remaining")
CALENDAR_MODES = ("continuous", "elapsed")
HOLD_POINT_TYPES = ("NRC", "QA", "Engineering", "Operations")
DEFAULT_MILESTONE_HOURS = 0.001
DEFAULT_EXCLUDED_TASK_TYPES = ("TT_LOE", "TT_WBS")
_MILESTONE_TYPES = {"tt_mile", "tt_finmile", "tt_startmile"}
DEFAULT_HORIZON_DAYS = 60       # limits run this long when the export has no finish date

# Tolerances.  A P6 quantity within _COUNT_TOLERANCE of a whole number is that
# number (no rounding reported); hours and calendar factors within
# _HOUR_TOLERANCE are equal.
_COUNT_TOLERANCE = 1e-6
_HOUR_TOLERANCE = 1e-9
_END_OF_DAY = timedelta(hours=23, minutes=59, seconds=59)   # a target end date runs to here

# PRISM task fields a site mapping can fill, and where from.
CODE_FIELDS = ("location_id", "hold_point_type", "wbs_group")
UDF_FIELDS = ("location_id", "hold_point_type", "zone_ids", "dose_rate_mrem_per_hour",
              "required_system_states", "mobilization_lead_hours", "time_windows", "wbs_group")
RESOURCE_CATEGORIES = ("crew", "equipment", "consumable", "ignore")
DEFAULT_RESOURCE_TYPES = {"RT_Labor": "crew", "RT_Equip": "equipment", "RT_Mat": "consumable"}

SUPPLEMENT_LISTS = ("locations", "plant_systems", "safety_functions", "consumables")
SUPPLEMENT_MAPS = ("resources", "equipment", "task_overrides", "outage")

_DATE_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d")
_OUT_DATETIME = "%Y-%m-%dT%H:%M:%S"
SCHEMA_PATH = Path(__file__).with_name("outage_schema.json")


class ConversionError(ValueError):
    """The export cannot be converted at all (no project, unreadable file, ...)."""


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@dataclass
class Issue:
    """One entry of the conversion report.

    Attributes
    ----------
    level : {'error', 'warning', 'info'}
        An error means the plan is wrong or incomplete; a warning, that it
        approximates P6; info, a note on what was done.
    category : str
        Where it applies: ``file``, ``project``, ``activities``, ``calendar``,
        ``constraints``, ``mapping``, ``resources``, ``links``, ``status``,
        ``supplement``, ``references`` or ``schema``.
    message : str
        What happened, in plain words.
    items : list of str
        The activities, links or resources concerned, sorted.
    """

    level: str
    category: str
    message: str
    items: List[str] = field(default_factory=list)

    def to_dict(self) -> JsonDict:
        """The issue as a JSON-ready dict."""
        return {"level": self.level, "category": self.category, "message": self.message,
                "items": list(self.items)}


@dataclass
class ConversionReport:
    """What the conversion did, approximated, dropped or could not resolve.

    Attributes
    ----------
    source : str
        Path of the export.
    encoding : str
        Encoding the export was read with.
    project : str
        The converted project (``proj_short_name``).
    issues : list of Issue
        Errors, warnings and notes, in the order they were found.
    counts : dict
        Sizes of the plan (``activities``, ``links``, ``crews``, ...) and of
        what was left out.
    """

    source: str = ""
    encoding: str = ""
    project: str = ""
    issues: List[Issue] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)

    def add(self, level: str, category: str, message: str, items: Iterable[str] = ()) -> None:
        """Record an issue.

        Parameters
        ----------
        level : {'error', 'warning', 'info'}
            How serious it is; any error makes ``ok`` false.
        category : str
            Where it applies (see :class:`Issue`).
        message : str
            What happened, in plain words.
        items : iterable of str, optional
            The activities, crews or other ids it concerns; de-duplicated and
            sorted.
        """
        self.issues.append(Issue(level, category, message, sorted({str(i) for i in items})))

    def _of(self, level: str) -> List[Issue]:
        """Issues of one level."""
        return [i for i in self.issues if i.level == level]

    @property
    def errors(self) -> List[Issue]:
        """Issues that make the plan wrong or incomplete."""
        return self._of("error")

    @property
    def warnings(self) -> List[Issue]:
        """Issues where the plan approximates P6."""
        return self._of("warning")

    @property
    def ok(self) -> bool:
        """True when there are no errors (warnings may remain)."""
        return not self.errors

    def to_dict(self) -> JsonDict:
        """The report as a JSON-ready dict (what ``--report`` writes)."""
        return {"source": self.source, "encoding": self.encoding, "project": self.project,
                "ok": self.ok, "counts": dict(self.counts),
                "issues": [i.to_dict() for i in self.issues]}

    def summary(self) -> str:
        """A plain-text summary: counts, then errors, warnings and notes.

        Each issue lists at most eight of its items.
        """
        c = self.counts
        lines = [
            f"P6 -> PRISM conversion of {self.project or '?'} "
            f"({Path(self.source).name or '?'}, {self.encoding or '?'})",
            f"  {c.get('activities', 0)} activities, {c.get('links', 0)} links, "
            f"{c.get('crews', 0)} crews, {c.get('equipment', 0)} equipment, "
            f"{c.get('consumables', 0)} consumables",
            f"  {len(self.errors)} error(s), {len(self.warnings)} warning(s), "
            f"{len(self._of('info'))} note(s)",
        ]
        for issue in sorted(self.issues, key=lambda i: ("error", "warning", "info").index(i.level)):
            shown = ", ".join(issue.items[:8]) + (" ..." if len(issue.items) > 8 else "")
            lines.append(f"  {issue.level.upper():7s} [{issue.category}] {issue.message}"
                         + (f" ({shown})" if shown else ""))
        return "\n".join(lines)


@dataclass
class Conversion:
    """The result of :func:`convert_xer`.

    Attributes
    ----------
    plan : dict
        The PRISM plan, in the ``outage_schema.json`` format.
    report : ConversionReport
        What was converted, approximated or left out.
    """

    plan: JsonDict
    report: ConversionReport


# ---------------------------------------------------------------------------
# Site mapping
# ---------------------------------------------------------------------------

@dataclass
class SiteMapping:
    """Where a site keeps plant fields in its P6 export.

    Attributes
    ----------
    activity_codes : dict
        PRISM field to P6 activity code type name; the code value's short
        name is used.  Fields allowed: :data:`CODE_FIELDS`.
    task_udfs : dict
        PRISM field to activity UDF label.  Fields allowed:
        :data:`UDF_FIELDS`.
    wbs_group : dict, optional
        ``{"source": "wbs", "level": n}`` to use the WBS element ``n`` levels
        below the project node as the PRISM WBS group.  WBS groups are a
        scheduling rule in PRISM, so this is off unless asked for.
    resource_types : dict
        P6 resource type to ``crew``, ``equipment``, ``consumable`` or
        ``ignore``; merged over :data:`DEFAULT_RESOURCE_TYPES`.
    excluded_task_types : tuple of str
        P6 activity types left out (default level of effort and WBS summary).

    Raises
    ------
    ValueError
        If a field cannot be filled, is mapped twice, or a value is invalid.
    """

    activity_codes: Dict[str, str] = field(default_factory=dict)
    task_udfs: Dict[str, str] = field(default_factory=dict)
    wbs_group: Optional[Dict[str, Any]] = None
    resource_types: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_RESOURCE_TYPES))
    excluded_task_types: Tuple[str, ...] = DEFAULT_EXCLUDED_TASK_TYPES

    def __post_init__(self) -> None:
        """Check the mapping; ``ValueError`` names what is wrong."""
        bad = set(self.activity_codes) - set(CODE_FIELDS)
        if bad:
            raise ValueError(f"activity_codes cannot fill {sorted(bad)}; allowed: {CODE_FIELDS}")
        bad = set(self.task_udfs) - set(UDF_FIELDS)
        if bad:
            raise ValueError(f"task_udfs cannot fill {sorted(bad)}; allowed: {UDF_FIELDS}")
        both = set(self.activity_codes) & set(self.task_udfs)
        if both:
            raise ValueError(f"{sorted(both)} mapped from both an activity code and a UDF")
        if self.wbs_group is not None:
            if "wbs_group" in self.activity_codes or "wbs_group" in self.task_udfs:
                raise ValueError("wbs_group mapped twice (wbs_group and a code/UDF)")
            if self.wbs_group.get("source") != "wbs":
                raise ValueError("wbs_group.source must be 'wbs'")
            level = self.wbs_group.get("level", 1)
            if not isinstance(level, int) or isinstance(level, bool) or level < 1:
                raise ValueError("wbs_group.level must be an integer >= 1")
        bad = {v for v in self.resource_types.values() if v not in RESOURCE_CATEGORIES}
        if bad:
            raise ValueError(f"resource_types values must be in {RESOURCE_CATEGORIES}")
        self.excluded_task_types = tuple(self.excluded_task_types)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SiteMapping":
        """A mapping from its JSON form.

        Parameters
        ----------
        data : mapping
            The fields of :class:`SiteMapping`, plus an optional
            ``description``; ``resource_types`` is merged over the defaults.

        Returns
        -------
        SiteMapping
            The mapping.

        Raises
        ------
        ValueError
            For an unknown key.
        """
        known = {"activity_codes", "task_udfs", "wbs_group", "resource_types",
                 "excluded_task_types", "description"}
        bad = set(data) - known
        if bad:
            raise ValueError(f"unknown mapping keys {sorted(bad)}")
        kwargs = {k: copy.deepcopy(v) for k, v in data.items() if k != "description"}
        if "resource_types" in kwargs:
            kwargs["resource_types"] = {**DEFAULT_RESOURCE_TYPES, **kwargs["resource_types"]}
        return cls(**kwargs)

    @classmethod
    def load(
        cls, mapping: Union[None, "SiteMapping", Mapping[str, Any], PathLike]
    ) -> "SiteMapping":
        """A mapping from None, a :class:`SiteMapping`, a dict or a JSON file.

        Parameters
        ----------
        mapping : None, SiteMapping, mapping or path
            None gives the default mapping; a :class:`SiteMapping` is
            returned as is.

        Returns
        -------
        SiteMapping
            The mapping.

        Raises
        ------
        ValueError
            For an unknown key in the dict or file.
        """
        if mapping is None:
            return cls()
        if isinstance(mapping, SiteMapping):
            return mapping
        if isinstance(mapping, Mapping):
            return cls.from_dict(mapping)
        return cls.from_dict(json.loads(Path(mapping).read_text(encoding="utf-8")))


def _load_supplement(supplement: Union[None, Mapping[str, Any], PathLike]) -> JsonDict:
    """The plant supplement from None, a dict or a JSON file path; checked for unknown keys."""
    if supplement is None:
        return {}
    if isinstance(supplement, Mapping):
        data = copy.deepcopy(dict(supplement))
    else:
        data = json.loads(Path(supplement).read_text(encoding="utf-8"))
    data.pop("description", None)
    bad = set(data) - set(SUPPLEMENT_LISTS) - set(SUPPLEMENT_MAPS)
    if bad:
        raise ValueError(f"unknown supplement keys {sorted(bad)}")
    for key in SUPPLEMENT_LISTS:
        if key in data and not isinstance(data[key], list):
            raise ValueError(f"supplement['{key}'] must be a list")
    for key in SUPPLEMENT_MAPS:
        if key in data and not isinstance(data[key], dict):
            raise ValueError(f"supplement['{key}'] must be an object")
    return data


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _detect_encoding(path: Path) -> str:
    """UTF-8 (with or without a byte-order mark) if the file decodes as it, else Windows-1252."""
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "cp1252"


def _undecodable(path: Path, encoding: str) -> int:
    """How many bytes of ``path`` do not decode as ``encoding``.

    They are read as U+FFFD.  Windows-1252 leaves five bytes undefined
    (0x81, 0x8D, 0x8F, 0x90, 0x9D), so even a file detected as Windows-1252
    can have some.  A U+FFFD already in the file is not counted.
    """
    raw = path.read_bytes()
    return (raw.decode(encoding, errors="replace").count("\ufffd")
            - raw.decode(encoding, errors="ignore").count("\ufffd"))


def _clean(value: Any) -> Optional[str]:
    """An XER cell as stripped text, or None when empty."""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    text = str(value).strip()
    return text or None


def _num(value: Any) -> Optional[float]:
    """An XER cell as a float, or None when empty or not a number."""
    text = _clean(value)
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_dt(value: Any) -> Optional[datetime]:
    """An XER date (``YYYY-MM-DD HH:MM`` and similar forms), or None."""
    text = _clean(value)
    if text is None:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _tidy(x: float) -> Union[int, float]:
    """Whole numbers as int, the rest rounded to 6 decimals."""
    r = round(float(x), 6)
    return int(r) if r == int(r) else r


def _code(value: Any, prefix: str) -> str:
    """'PR_SS' / 'SS' → 'SS'; 'CS_MSOA' / 'MSOA' → 'MSOA'."""
    text = (_clean(value) or "").upper()
    return text[len(prefix):] if text.startswith(prefix) else text


def read_xer(path: PathLike, encoding: str = "utf-8",
             problems: Optional[List[str]] = None) -> Dict[str, List[JsonDict]]:
    """Read an XER export into ``{table: [row, ...]}``.

    Table and field names are lower-cased; empty cells are ``None``.  Tables
    are introduced by ``%T``, their fields by ``%F`` and rows by ``%R``; ``%E``
    ends the file (P6 writes it once, at the end).

    Parameters
    ----------
    path : str or Path
        The export.
    encoding : str, optional
        Text encoding (default UTF-8); bytes that do not decode are read as
        U+FFFD.
    problems : list of str, optional
        Signs of a truncated or damaged file are appended here: no ``%E``
        end marker, rows outside a table or before its fields, rows with more
        cells than fields (the extra cells are dropped), and lines that are
        none of the above.  Rows with fewer cells are padded with ``None``, as
        P6 leaves trailing empty cells out.

    Returns
    -------
    dict
        Table name to its rows, each row a dict from field name to cell text.
    """
    tables: Dict[str, List[JsonDict]] = {}
    name: Optional[str] = None
    fields: List[str] = []
    ended = False
    stray: Dict[str, int] = defaultdict(int)
    with Path(path).open("r", encoding=encoding, errors="replace", newline="") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.rstrip("\r\n")
            if not line:
                continue
            parts = line.split("\t")
            marker = parts[0]
            if marker == "%T":
                name = parts[1].strip().lower() if len(parts) > 1 else "unknown"
                fields = []
                tables.setdefault(name, [])
            elif marker == "%F":
                fields = [f.strip().lower() for f in parts[1:]]
            elif marker == "%R":
                if name is None or not fields:
                    stray["rows outside a table or before its field list (ignored)"] += 1
                    continue
                values = parts[1:]
                if len(values) > len(fields):
                    stray[f"rows with more cells than fields in {name.upper()} (extra cells "
                          "dropped)"] += 1
                tables[name].append({f: _clean(values[i]) if i < len(values) else None
                                     for i, f in enumerate(fields)})
            elif marker == "%E":
                name, ended = None, True
            elif lineno > 1:
                stray["lines that are not %T / %F / %R / %E (ignored)"] += 1
    if problems is not None:
        if not ended:
            problems.append("No %E end marker: the file may be truncated, so tables at its end "
                            "may be incomplete or missing.")
        problems.extend(f"{n} {what}." for what, n in stray.items())
    return tables


def _rows(tables: Mapping[str, List[JsonDict]], name: str) -> List[JsonDict]:
    """The rows of one table (lower-case name), or an empty list."""
    return tables.get(name, [])


def _round_half_up(value: float) -> int:
    """Nearest whole number, halves rounded up (``round`` would round 2.5 to 2)."""
    return int(math.floor(value + 0.5))


def _count(value: float, what: str, task: str, rounded: List[str]) -> int:
    """A P6 quantity as a whole count of at least 1; a rounding is noted in ``rounded``."""
    n = _round_half_up(value)
    if abs(value - n) > _COUNT_TOLERANCE:
        rounded.append(f"{task}:{what}={_tidy(value)}")
    return max(n, 1)


# ---------------------------------------------------------------------------
# Converter
# ---------------------------------------------------------------------------

def convert_xer(
    xer: PathLike,
    mapping: Union[None, SiteMapping, Mapping[str, Any], PathLike] = None,
    supplement: Union[None, Mapping[str, Any], PathLike] = None,
    *,
    project: Optional[str] = None,
    non_fs_links: str = "fs",
    duration_basis: str = "planned",
    calendar: Optional[str] = None,
    milestone_hours: float = DEFAULT_MILESTONE_HOURS,
    add_start_end: bool = True,
    validate: bool = True,
    schema: Optional[PathLike] = None,
    encoding: Optional[str] = None,
) -> Conversion:
    """Convert a P6 XER export to a PRISM plan.

    Parameters
    ----------
    xer : str or Path
        The P6 export.
    mapping : SiteMapping, dict or path, optional
        Where the site keeps plant fields in P6 (see :class:`SiteMapping`);
        without it only standard P6 content is converted.
    supplement : dict or path, optional
        Plant data P6 does not hold: ``locations``, ``plant_systems``,
        ``safety_functions``, ``consumables``, per-crew and per-equipment
        fields (``resources``, ``equipment``), ``outage`` fields and
        ``task_overrides``.
    project : str, optional
        Project ID (``proj_short_name``) or internal ``proj_id`` to convert
        when the file holds several projects.
    non_fs_links : {'fs', 'drop', 'error'}
        Start-to-start, finish-to-finish and start-to-finish links, which
        LOGOS cannot represent: ``'fs'`` (default) converts them to
        finish-to-start with the same lag (conservative: the plan can only get
        longer), ``'drop'`` leaves them out, ``'error'`` refuses to convert.
        Each is reported.
    duration_basis : {'planned', 'remaining'}
        ``'planned'`` (default) uses each activity's planned duration;
        ``'remaining'`` uses the remaining duration, for a mid-outage export.
    calendar : {'elapsed', 'continuous'}, optional
        P6 durations and lags are working hours on the activity's calendar;
        PRISM runs work around the clock (``working_hours_per_day`` 24, since
        a shorter day would gate work from midnight).  ``'elapsed'`` stretches
        each duration and lag by its calendar's ``168 / week_hr_cnt`` (or
        ``24 / day_hr_cnt``), spreading the work evenly over the week, so the
        plan's length matches P6's; crew and equipment limits, and location
        periods that run to the end of the outage, are extended by the same
        factor so the stretched work can still be scheduled.  ``'continuous'``
        keeps the P6 hours, so work on a calendar shorter than 24 h a day,
        7 days a week, finishes sooner than in P6.  Both are reported.  The
        default is ``'elapsed'``, or ``'continuous'`` when the supplement sets
        ``outage.working_hours_per_day`` under 24 (that gate already models
        the shorter day); ``'elapsed'`` with such a supplement is refused, as
        it would count the calendar twice.  A supplement
        ``outage.working_hours_per_day`` is written as given.
    milestone_hours : float
        Duration given to milestones and zero-length activities, which the
        plan format does not allow (default 0.001 h).
    add_start_end : bool
        Add START / END milestones linked to the first and last activities when
        the export has no activities with those IDs.
    validate : bool
        Check the plan against the outage schema (default True); every
        violation is reported as an error.
    schema : path, optional
        Schema to check against (default: ``outage_schema.json`` next to this
        module).
    encoding : str, optional
        Text encoding of the export.  By default UTF-8 is used when the file
        decodes as UTF-8, else Windows-1252 (P6's usual encoding).  Bytes that
        do not decode are read as U+FFFD and counted in a warning.

    Returns
    -------
    Conversion
        The plan and the report.  The plan is returned even when the report
        has errors; check ``report.ok``.

    Raises
    ------
    ConversionError
        If the export cannot be converted at all: no such file, no TASK
        table, several projects and none chosen, no outage start, or (with
        ``non_fs_links='error'``) a link LOGOS cannot represent.
    ValueError
        For an invalid option, mapping or supplement, an unknown encoding, or
        ``calendar='elapsed'`` with a supplement working day under 24 h.
    """
    if non_fs_links not in NON_FS_POLICIES:
        raise ValueError(f"non_fs_links must be one of {NON_FS_POLICIES}")
    if duration_basis not in DURATION_BASES:
        raise ValueError(f"duration_basis must be one of {DURATION_BASES}")
    if calendar is not None and calendar not in CALENDAR_MODES:
        raise ValueError(f"calendar must be one of {CALENDAR_MODES}")
    if not (isinstance(milestone_hours, (int, float)) and milestone_hours > 0):
        raise ValueError("milestone_hours must be > 0")

    path = Path(xer)
    site = SiteMapping.load(mapping)
    extra = _load_supplement(supplement)
    report = ConversionReport(source=str(path))
    supplement_day = _num((extra.get("outage") or {}).get("working_hours_per_day"))
    gated = supplement_day is not None and supplement_day < 24
    if calendar is None:
        calendar = "continuous" if gated else "elapsed"
        if gated:
            report.add("info", "calendar", "calendar='continuous' (the default with a "
                       "supplement working day under 24 h): P6 hours are kept and the "
                       "supplement's day gates the work.")
    elif calendar == "elapsed" and gated:
        raise ValueError(
            "calendar='elapsed' with a supplement outage.working_hours_per_day under 24 would "
            "count the calendar twice (stretched durations, then gated to a shorter day); use "
            "calendar='continuous' or drop working_hours_per_day from the supplement")

    if not path.is_file():
        raise ConversionError(f"no such file: {path}")
    report.encoding = encoding or _detect_encoding(path)
    try:
        bad_bytes = _undecodable(path, report.encoding)
    except LookupError:
        raise ValueError(f"unknown encoding {report.encoding!r}") from None
    if bad_bytes:
        report.add("warning", "file", f"{bad_bytes} byte(s) do not decode as {report.encoding} and "
                   "were read as U+FFFD; check activity names and codes, or pass the export's "
                   "encoding.")
    with path.open("r", encoding=report.encoding, errors="replace") as fh:
        first = fh.readline()
    if not first.startswith("ERMHDR"):
        report.add(
            "warning", "file", "The file has no ERMHDR header line; it may not be a P6 XER export."
        )
    file_problems: List[str] = []
    tables = read_xer(path, report.encoding, file_problems)
    for msg in file_problems:
        report.add("warning", "file", msg)
    if "task" not in tables:
        raise ConversionError(f"{path.name} has no TASK table")

    # ── Project ──────────────────────────────────────────────────────────
    projects = _rows(tables, "project")
    task_rows_all = _rows(tables, "task")
    if projects:
        if project is not None:
            chosen = [
                p for p in projects if project in (p.get("proj_short_name"), p.get("proj_id"))
            ]
            if not chosen:
                raise ConversionError(
                    f"project {project!r} not in the file; it holds "
                    f"{sorted(p.get('proj_short_name') or p.get('proj_id') for p in projects)}")
        elif len(projects) > 1:
            raise ConversionError(
                "the file holds several projects; choose one with project=: "
                f"{sorted(p.get('proj_short_name') or p.get('proj_id') for p in projects)}")
        else:
            chosen = projects
        proj = chosen[0]
    else:
        ids = sorted({t.get("proj_id") for t in task_rows_all})
        if len(ids) > 1 and project is None:
            raise ConversionError(
                f"activities from several projects {ids}; choose one with project="
            )
        proj = {"proj_id": project or (ids[0] if ids else None)}
        report.add("warning", "project", "No PROJECT table; outage dates come from the activities.")
    proj_id = proj.get("proj_id")
    outage_id = proj.get("proj_short_name") or str(proj_id)
    report.project = outage_id
    task_rows = (
        [t for t in task_rows_all if t.get("proj_id") == proj_id] if proj_id else task_rows_all
    )
    if not task_rows:
        raise ConversionError(f"project {outage_id} has no activities")

    # ── Calendars, outage dates ──────────────────────────────────────────
    calendars = {c.get("clndr_id"): c for c in _rows(tables, "calendar")}

    def calendar_factor(clndr_id: Optional[str]) -> float:
        """Elapsed hours per working hour on a calendar (1 for 24 x 7 or unknown)."""
        cal = calendars.get(clndr_id) or {}
        week, day = _num(cal.get("week_hr_cnt")), _num(cal.get("day_hr_cnt"))
        if week and week > 0:
            return max(1.0, 168.0 / week)
        if day and day > 0:
            return max(1.0, 24.0 / day)
        return 1.0

    def calendar_label(clndr_id: Optional[str]) -> str:
        """The calendar's name and hours, for the report."""
        cal = calendars.get(clndr_id) or {}
        parts = [f"{_tidy(_num(cal.get(k)))} h/{unit}" for k, unit in
                 (("day_hr_cnt", "day"), ("week_hr_cnt", "week")) if _num(cal.get(k))]
        name = cal.get("clndr_name") or clndr_id
        return f"{name} ({', '.join(parts)})" if parts else str(name)

    # Supplement outage fields come first, so every hour below is measured
    # from the date actually written to the plan.
    outage_extra = copy.deepcopy(extra.get("outage", {}))
    replan = duration_basis == "remaining"
    data_date = _parse_dt(proj.get("last_recalc_date"))
    start_dt = _parse_dt(outage_extra.get("start_date")) or _parse_dt(proj.get("plan_start_date"))
    first_start = start_dt  # the start that supplement and user-field hours count from
    if replan:
        if data_date is None:
            raise ConversionError("duration_basis='remaining' needs the P6 data date "
                                  "(PROJECT.last_recalc_date), which the export does not have")
        if outage_extra.pop("start_date", None) is not None:
            report.add("warning", "supplement", "Supplement outage start_date ignored: a re-plan "
                       "starts at the P6 data date.")
        # As in P6: work is scheduled from the data date, but never before the
        # planned start of the outage.
        start_dt = max(data_date, start_dt) if start_dt else data_date
        data_date = start_dt
    if start_dt is None:
        starts = [d for d in (_parse_dt(t.get("target_start_date")) for t in task_rows) if d]
        if not starts:
            raise ConversionError(
                "no outage start: PROJECT.plan_start_date and activity dates are empty"
            )
        start_dt = min(starts)
        report.add("warning", "outage", "PROJECT.plan_start_date is empty; the outage starts "
                   "on the earliest activity start.")
    origin = datetime.combine(start_dt.date(), datetime.min.time())
    replan_offset = (data_date - origin).total_seconds() / 3600.0 if replan else 0.0
    # The plan starts at midnight; a later start time becomes "nothing starts before".
    start_offset = (start_dt - origin).total_seconds() / 3600.0
    # A re-plan moves the origin to the data-date day.  Hours that the supplement
    # and the P6 user fields give from the outage start still count from the
    # first day, so they are moved back by this much (see ``_rebase_hours``).
    first_origin = (datetime.combine(first_start.date(), datetime.min.time())
                    if first_start else origin)
    origin_shift = max(0.0, (origin - first_origin).total_seconds() / 3600.0) if replan else 0.0
    rebase = _Rebase(origin_shift, replan_offset)
    end_dt = (_parse_dt(outage_extra.get("target_end_date")) or _parse_dt(proj.get("plan_end_date"))
              or _parse_dt(proj.get("scd_end_date")))
    end_date: Optional[date] = end_dt.date() if end_dt else None

    # PRISM's working day is a single shift from midnight, which P6 calendars
    # do not match: work runs around the clock and the calendar is handled
    # through the durations (``calendar``).  Only a supplement sets it.
    hours_per_day = _num(outage_extra.get("working_hours_per_day"))
    if hours_per_day is None:
        hours_per_day = 24.0
    else:
        report.add("info", "calendar", f"working_hours_per_day {_tidy(hours_per_day)} from the "
                   "supplement (PRISM gates work to that many hours from midnight each day).")
    hours_per_day = max(1.0, min(24.0, hours_per_day))
    project_calendar = proj.get("clndr_id")

    outage: JsonDict = {
        "outage_id": outage_id,
        "start_date": origin.date().isoformat(),
        "target_end_date": end_date.isoformat() if end_date else None,
        "working_hours_per_day": _tidy(hours_per_day),
    }
    outage_extra.pop("start_date", None)
    outage_extra.pop("target_end_date", None)
    outage_extra.pop("working_hours_per_day", None)
    outage.update(outage_extra)
    project_cal = calendars.get(project_calendar) or {}
    if calendar_factor(project_calendar) > 1.0 + _HOUR_TOLERANCE and "source_calendar" not in outage:
        # Information for whoever reads the plan (the DACKAR adapter notes a
        # plan that kept these working hours).
        outage["source_calendar"] = {
            "name": str(project_cal.get("clndr_name") or project_calendar),
            **{key: _tidy(_num(project_cal.get(col))) for key, col in
               (("hours_per_day", "day_hr_cnt"), ("hours_per_week", "week_hr_cnt"))
               if _num(project_cal.get(col))},
            "conversion": calendar,
        }
    if start_offset > 0 and not replan:
        report.add("info", "outage", f"The outage starts at {start_dt.strftime('%H:%M')} on "
                   f"{outage['start_date']}: the plan starts at midnight and no work starts before "
                   f"hour {_tidy(start_offset)}.")
    if replan:
        report.add(
            "info",
            "status",
            f"Re-plan from the P6 data date {data_date.strftime('%Y-%m-%d %H:%M')}: "
            f"the plan starts on {outage['start_date']} and no work starts before hour "
            f"{_tidy(replan_offset)}.",
        )

    def hours_from_start(value: Any) -> Optional[float]:
        """Hours from the outage start to an XER date, or None."""
        dt = _parse_dt(value)
        return None if dt is None else (dt - origin).total_seconds() / 3600.0

    # ── WBS, activity codes, UDFs ────────────────────────────────────────
    wbs = {w.get("wbs_id"): w for w in _rows(tables, "projwbs")
           if not proj_id or w.get("proj_id") in (None, proj_id)}

    def wbs_path(wbs_id: Optional[str]) -> List[JsonDict]:
        """WBS elements from the project node down to ``wbs_id``."""
        chain, seen = [], set()
        while wbs_id in wbs and wbs_id not in seen:
            seen.add(wbs_id)
            node = wbs[wbs_id]
            chain.append(node)
            if (node.get("proj_node_flag") or "").upper() == "Y":
                break
            wbs_id = node.get("parent_wbs_id")
        return list(reversed(chain))        # root first

    code_types = {
        c.get("actv_code_type_id"): c.get("actv_code_type") for c in _rows(tables, "actvtype")
    }
    codes = {c.get("actv_code_id"): (c.get("actv_code_type_id"), c.get("short_name"))
             for c in _rows(tables, "actvcode")}
    task_codes: Dict[str, Dict[str, str]] = defaultdict(dict)
    for ta in _rows(tables, "taskactv"):
        type_id, value = codes.get(ta.get("actv_code_id"), (ta.get("actv_code_type_id"), None))
        name = code_types.get(type_id or ta.get("actv_code_type_id"))
        if name and value:
            task_codes[ta.get("task_id")][name] = value

    udf_types = {u.get("udf_type_id"): u for u in _rows(tables, "udftype")}
    task_udfs: Dict[str, Dict[str, Any]] = defaultdict(dict)
    for uv in _rows(tables, "udfvalue"):
        utype = udf_types.get(uv.get("udf_type_id"))
        if not utype or (utype.get("table_name") or "").upper() != "TASK":
            continue
        value = _num(uv.get("udf_number"))
        if value is None:
            value = uv.get("udf_text") or uv.get("udf_date")
        if value is not None:
            task_udfs[uv.get("fk_id")][
                utype.get("udf_type_label") or utype.get("udf_type_name")
            ] = value

    missing_codes = [n for n in site.activity_codes.values() if n not in set(code_types.values())]
    if missing_codes:
        report.add(
            "warning",
            "mapping",
            "Activity code types in the mapping are not in the export.",
            missing_codes,
        )
    labels = {u.get("udf_type_label") or u.get("udf_type_name") for u in udf_types.values()
              if (u.get("table_name") or "").upper() == "TASK"}
    missing_udfs = [n for n in site.task_udfs.values() if n not in labels]
    if missing_udfs:
        report.add("warning", "mapping", "Activity UDFs in the mapping are not in the export.",
                   missing_udfs)

    # ── Activities ───────────────────────────────────────────────────────
    excluded_types = {t.lower() for t in site.excluded_task_types}
    p6_to_id: Dict[str, str] = {}
    excluded_p6: Dict[str, str] = {}
    finished_p6: Dict[str, str] = {}      # re-plan only: done before the data date
    finished_rows: Dict[str, JsonDict] = {}
    unread: Dict[str, List[str]] = defaultdict(list)       # P6 content not converted
    tasks: Dict[str, JsonDict] = {}
    durations: Dict[str, float] = {}
    milestones, zero_length, in_progress, complete, duplicates = [], [], [], [], []
    duplicate_p6: Dict[str, str] = {}                           # dropped copies: P6 id -> code
    short_calendars: Dict[str, List[str]] = defaultdict(list)    # label -> activities
    factor_of: Dict[str, float] = {}                              # activity -> calendar factor
    calendar_factor_by_label: Dict[str, float] = {}
    calendars_used: Dict[Optional[str], List[str]] = defaultdict(list)   # clndr -> activities
    constraint_notes: Dict[str, List[str]] = defaultdict(list)
    bad_values: List[str] = []
    bad_holds: List[str] = []
    hold_points: List[str] = []

    for row in task_rows:
        p6_id, code = row.get("task_id"), row.get("task_code") or row.get("task_id")
        ttype = (row.get("task_type") or "TT_Task").lower()
        if ttype in excluded_types:
            excluded_p6[p6_id] = code
            continue
        if code in tasks:
            duplicates.append(code)
            duplicate_p6[p6_id] = code
            continue
        status = (row.get("status_code") or "").lower()
        if replan and status == "tk_complete":
            finished_p6[p6_id] = code
            finished_rows[p6_id] = row
            complete.append(code)
            continue
        p6_to_id[p6_id] = code
        if row.get("expect_end_date"):
            unread["Expected-finish dates are not read (P6 may set the remaining duration from "
                   "them); the duration in the export is used"].append(code)
        if row.get("suspend_date"):
            unread["Suspended work: the suspension is not modelled; the remaining duration runs "
                   "without the break"].append(code)
        elif row.get("resume_date"):
            unread["Resume dates without a suspend date are not read"].append(code)
        if ttype == "tt_rsrc":
            unread["Resource-dependent activities are scheduled as task-dependent (resource "
                   "calendars are not read)"].append(code)

        planned = _num(row.get("target_drtn_hr_cnt"))
        if planned is None:
            planned = _num(row.get("orig_drtn_hr_cnt"))
        if planned is None:
            planned = _num(row.get("remain_drtn_hr_cnt")) or 0.0
        remaining = _num(row.get("remain_drtn_hr_cnt"))
        if status == "tk_active":
            in_progress.append(code)
        elif status == "tk_complete":
            complete.append(code)
        hours = (remaining if remaining is not None else planned) if replan else planned
        if ttype in _MILESTONE_TYPES:
            milestones.append(code)
            hours = 0.0
        elif hours <= 0:
            zero_length.append(code)
        clndr = row.get("clndr_id") or project_calendar
        factor = calendar_factor(clndr)
        factor_of[code] = factor
        if hours > 0:
            calendars_used[clndr].append(code)
        if factor > 1.0 + _HOUR_TOLERANCE and hours > 0:
            short_calendars[calendar_label(clndr)].append(code)
            calendar_factor_by_label[calendar_label(clndr)] = factor
        durations[code] = hours if hours > 0 else float(milestone_hours)   # working hours
        if calendar == "elapsed" and hours > 0:
            hours *= factor
        duration = hours if hours > 0 else float(milestone_hours)

        task: JsonDict = {
            "task_id": code,
            "description": row.get("task_name") or code,
            "duration": float(duration),
            "successors": [],
            "location_id": None,
            "is_hold_point": False,
            "hold_point_type": None,
            "blocks_tasks": [],
            "required_resources": [],
            "required_equipment": [],
        }
        optional: JsonDict = {}

        # Plant fields from activity codes and UDFs.
        codes_here = task_codes.get(p6_id, {})
        udfs_here = task_udfs.get(p6_id, {})
        found: List[Tuple[str, Any]] = []
        for fld, type_name in site.activity_codes.items():
            if codes_here.get(type_name) is not None:
                found.append((fld, codes_here[type_name]))
        for fld, label in site.task_udfs.items():
            if label not in udfs_here:
                continue
            try:
                value = _parse_udf(fld, udfs_here[label])
            except ValueError as exc:
                bad_values.append(f"{code}:{label}: {exc}")
                continue
            if value is not None:
                found.append((fld, value))
        for fld, value in found:
            if fld == "hold_point_type":
                matched = next(
                    (h for h in HOLD_POINT_TYPES if h.lower() == str(value).lower()), None
                )
                if matched is None:
                    bad_holds.append(f"{code}={value}")
                else:
                    task["is_hold_point"], task["hold_point_type"] = True, matched
                    hold_points.append(code)
            elif fld == "location_id":
                task["location_id"] = value
            elif fld == "time_windows" and rebase.shift:
                windows = rebase.windows(value, code, f"user field {site.task_udfs[fld]}")
                if windows:
                    optional[fld] = windows
            else:
                optional[fld] = value
        if site.wbs_group is not None:
            chain = wbs_path(row.get("wbs_id"))
            level = site.wbs_group.get("level", 1)
            if len(chain) > level and chain[level].get("wbs_short_name"):
                optional["wbs_group"] = chain[level].get("wbs_short_name")

        # Date constraints → windows.
        earliest, latest = [], []
        for ctype_key, cdate_key in (("cstr_type", "cstr_date"), ("cstr_type2", "cstr_date2")):
            ctype = _code(row.get(ctype_key), "CS_")
            if not ctype:
                continue
            h = hours_from_start(row.get(cdate_key))
            if h is None and ctype not in ("ALAP",):
                constraint_notes["Constraint without a date; ignored"].append(code)
                continue
            if ctype == "MSOA":
                earliest.append(h)
            elif ctype in ("MSO", "MANDSTART"):
                earliest.append(h)
                constraint_notes[f"'{ctype}' treated as start on or after"].append(code)
            elif ctype == "MEOB":
                latest.append(h)
            elif ctype in ("MEO", "MANDFIN"):
                latest.append(h)
                constraint_notes[f"'{ctype}' treated as finish on or before"].append(code)
            elif ctype == "MSOB":
                latest.append(h + duration)
                constraint_notes["Start on or before converted to finish on or before "
                                 "(date + duration)"].append(code)
            elif ctype == "MEOA":
                earliest.append(h - duration)
                constraint_notes["Finish on or after converted to start on or after "
                                 "(date - duration)"].append(code)
            elif ctype == "ALAP":
                constraint_notes["'As late as possible' has no PRISM equivalent; ignored"].append(
                    code
                )
            else:
                constraint_notes[f"Unknown constraint type '{ctype}'; ignored"].append(code)
        if earliest:
            e = max(earliest)
            if e < 0:
                constraint_notes["Start constraint before the outage start; ignored"].append(code)
            elif e > 0:
                optional["window_earliest_start_hours"] = _tidy(e)
        if latest:
            lf = min(latest)
            if lf <= 0:
                constraint_notes["Finish constraint at or before the outage start; ignored"].append(
                    code
                )
            else:
                optional["window_latest_finish_hours"] = _tidy(lf)

        task.update(optional)
        tasks[code] = task

    report.counts["excluded_activities"] = len(excluded_p6)
    if excluded_p6:
        report.add("info", "activities", "Level-of-effort / WBS-summary activities left out "
                   "(they do not drive the schedule).", excluded_p6.values())
    if duplicates:
        report.add(
            "error", "activities", "Duplicate activity IDs; later copies left out.", duplicates
        )
    if milestones:
        report.add("info", "activities", f"Milestones given {_tidy(milestone_hours)} h "
                   "(the plan format needs a positive duration).", milestones)
    if zero_length:
        report.add(
            "warning",
            "activities",
            f"Activities with no duration given {_tidy(milestone_hours)} h.",
            zero_length,
        )
    if in_progress or complete:
        if not replan:
            report.add("warning", "status", "Activities already started or finished in P6; planned "
                       "durations used (convert with duration_basis='remaining' for a re-plan).",
                       in_progress + complete)
        else:
            if in_progress:
                report.add("info", "status", "Remaining durations used for activities in progress.",
                           in_progress)
            if complete:
                report.add(
                    "info", "status", "Finished activities left out, with their links.", complete
                )
    for msg, ids in unread.items():
        report.add("warning", "activities", msg + ".", ids)
    for cal, ids in short_calendars.items():
        if calendar == "elapsed":
            report.add(
                "warning",
                "calendar",
                f"Activities on calendar {cal}: durations and lags stretched to elapsed time "
                f"(x{_tidy(round(calendar_factor_by_label[cal], 4))}), spreading the work "
                "evenly over the week; which hours and days are worked is not modelled.",
                ids,
            )
        else:
            report.add(
                "warning",
                "calendar",
                f"Activities on calendar {cal}: P6 durations and lags are working hours on "
                "that calendar, but PRISM runs work around the clock, so these finish sooner "
                "than in P6 (calendar='elapsed' stretches them to elapsed time).",
                ids,
            )
    for clndr, ids in calendars_used.items():
        # Short calendars are reported above ("which hours and days are worked
        # is not modelled"); a 24 x 7 calendar with holidays would pass silently.
        if calendar_factor(clndr) <= 1.0 + _HOUR_TOLERANCE and _has_exceptions(
                (calendars.get(clndr) or {}).get("clndr_data")):
            report.add("warning", "calendar", f"Calendar {calendar_label(clndr)} has holidays or "
                       "other exceptions, which are not read: work runs through them.", ids)
    for note, ids in constraint_notes.items():
        report.add("warning" if "ignored" in note or "treated" in note else "info",
                   "constraints", note + ".", ids)
    if bad_values:
        report.add(
            "error", "mapping", "UDF values that could not be read; field left out.", bad_values
        )
    if bad_holds:
        report.add("error", "mapping", f"Hold-point codes not in {list(HOLD_POINT_TYPES)}; "
                   "not marked as hold points.", bad_holds)
    if hold_points:
        report.counts["hold_points"] = len(hold_points)

    # ── Resources and assignments ────────────────────────────────────────
    # A pool is a P6 resource ("rsrc", rsrc_id) or, for assignments made to a
    # role with no resource named, a P6 role ("role", role_id).  Both become
    # PRISM crews keyed by their short name.
    rsrc = {r.get("rsrc_id"): r for r in _rows(tables, "rsrc")}
    roles = {r.get("role_id"): r for r in _rows(tables, "roles")}
    categories = {k.upper(): v for k, v in site.resource_types.items()}

    def category(r: JsonDict) -> Optional[str]:
        """The PRISM category of a P6 resource (by ``rsrc_type``), or None."""
        t = (r.get("rsrc_type") or "").upper()
        return categories.get(t) or categories.get("RT_" + t)

    def pool_of(a: JsonDict) -> Optional[Tuple[str, str]]:
        """The resource, or the role when no resource is named, an assignment draws on."""
        if a.get("rsrc_id") is not None:
            return ("rsrc", a.get("rsrc_id"))
        if a.get("role_id") is not None:
            return ("role", a.get("role_id"))
        return None

    def pool_name(pool: Tuple[str, str]) -> str:
        """The crew or equipment name of a pool: its P6 short name."""
        kind, pid = pool
        row = (rsrc if kind == "rsrc" else roles).get(pid) or {}
        return (row.get("rsrc_short_name") if kind == "rsrc" else row.get("role_short_name")) or pid

    demand: Dict[Tuple[str, str], float] = defaultdict(float)
    used: Dict[Tuple[str, str], str] = {}          # pool → category
    consumed: Dict[str, float] = defaultdict(float)        # re-plan: item → used so far
    consumed_by: Dict[str, List[str]] = defaultdict(list)
    only_excluded: set = set()
    rounded: List[str] = []
    merged: List[str] = []
    unknown_rsrc, unknown_type, role_crews = [], [], []
    for a in _rows(tables, "taskrsrc"):
        p6_task, pool = a.get("task_id"), pool_of(a)
        if p6_task in excluded_p6:
            if pool is not None:
                only_excluded.add(pool)
            continue
        finished = p6_task in finished_p6
        if p6_task not in p6_to_id and not finished:
            continue                    # another project
        code = p6_to_id.get(p6_task) or finished_p6[p6_task]
        if pool is None:
            unknown_rsrc.append(f"{code}:(no resource or role)")
            continue
        kind, pid = pool
        if kind == "role":
            if pid not in roles:
                unknown_rsrc.append(f"{code}:role {pid}")
                continue
            cat = "crew"
            role_crews.append(f"{code}:{pool_name(pool)}")
        else:
            r = rsrc.get(pid)
            if r is None:
                unknown_rsrc.append(f"{code}:{pid}")
                continue
            cat = category(r)
            if cat is None:
                unknown_type.append(f"{r.get('rsrc_short_name')} ({r.get('rsrc_type')})")
                continue
        if cat == "ignore":
            continue
        name = pool_name(pool)
        if replan and cat == "consumable":
            spent = _spent_qty(a, finished)
            if spent > 0:
                consumed[name] += spent
                consumed_by[name].append(code)
        if finished:
            continue                    # finished in a re-plan: only what it used counts
        task = tasks[code]
        if cat == "consumable":
            if replan and _num(a.get("remain_qty")) is not None:
                qty = _num(a.get("remain_qty"))       # what is still to be used
            else:
                qty = next(
                    (q for q in (_num(a.get(k)) for k in ("target_qty", "remain_qty")) if q), 0.0
                )
            if qty <= 0:
                continue
            entry = {"item_id": name, "quantity_needed": _count(qty, name, code, rounded)}
            task.setdefault("required_consumables", []).append(entry)
            used[pool] = cat
            continue
        per_hr = _num(a.get("target_qty_per_hr"))
        if per_hr is None:
            per_hr = _num(a.get("remain_qty_per_hr"))
        if per_hr is None:
            qty = _num(a.get("target_qty"))
            per_hr = qty / durations[code] if qty and durations[code] > milestone_hours else None
        if not per_hr or per_hr <= 0:
            continue
        n = _count(per_hr, name, code, rounded)
        key, field_name, count_name = (("skill_type", "required_resources", "crew_count")
                                       if cat == "crew" else
                                       ("equipment_id", "required_equipment", "quantity_needed"))
        existing = next((e for e in task[field_name] if e[key] == name), None)
        if existing is not None:
            existing[count_name] += n
            merged.append(f"{code}:{name}")
        else:
            task[field_name].append({key: name, count_name: n})
        demand[pool] += n
        used[pool] = cat
    if rounded:
        report.add(
            "warning", "resources", "Units per hour rounded to whole workers / items.", rounded
        )
    if merged:
        report.add(
            "info",
            "resources",
            "Several assignments of one resource to an activity added up.",
            merged,
        )
    if unknown_rsrc:
        report.add(
            "error",
            "resources",
            "Assignments to resources or roles not in the export; left out.",
            unknown_rsrc,
        )
    if unknown_type:
        report.add("warning", "resources", "Resources of a type the mapping does not cover; their "
                   "assignments are left out.", unknown_type)
    if role_crews:
        report.add(
            "info",
            "resources",
            "Assignments made to a role (no resource named) become crews " "named after the role.",
            role_crews,
        )
    unused = sorted(pool_name(p) for p in only_excluded if p not in used)
    if unused:
        report.add(
            "info",
            "resources",
            "Resources assigned only to left-out activities; not in the plan.",
            unused,
        )

    # Limits over time: RSRCRATE for resources, ROLELIMIT (or ROLERATE rows that
    # carry max_qty_per_hr) for roles.
    rates: Dict[Tuple[str, str], List[Tuple[datetime, float]]] = defaultdict(list)
    with_rolelimit = {rr.get("role_id") for rr in _rows(tables, "rolelimit")}
    for kind, table_name, id_key in (
        ("rsrc", "rsrcrate", "rsrc_id"),
        ("role", "rolelimit", "role_id"),
        ("role", "rolerate", "role_id"),
    ):
        for rr in _rows(tables, table_name):
            if table_name == "rolerate" and rr.get(id_key) in with_rolelimit:
                continue                # ROLELIMIT gives this role's limits
            dt = _parse_dt(rr.get("start_date"))
            qty = _num(rr.get("max_qty_per_hr"))
            if dt is not None and qty is not None:
                rates[(kind, rr.get(id_key))].append((dt, qty))
    if end_date is not None:
        horizon_end = datetime.combine(end_date, datetime.min.time()) + _END_OF_DAY
    else:
        finishes = [d for d in (_parse_dt(t.get("target_end_date")) for t in task_rows) if d]
        horizon_end = max(finishes) if finishes else origin + timedelta(days=DEFAULT_HORIZON_DAYS)
        report.add("info", "outage", "No target end date (PROJECT.plan_end_date) in the export; "
                   f"crew and equipment limits run to {horizon_end.strftime('%Y-%m-%d %H:%M')}.")
    # Stretched work takes that much longer in elapsed time, so the limits
    # (and location periods that run to the end) must run that much longer
    # too, or it would be left unscheduled past the last limit.
    outage_horizon_end = horizon_end
    stretch = max(calendar_factor_by_label.values(), default=1.0) if calendar == "elapsed" else 1.0
    if stretch > 1.0 + _HOUR_TOLERANCE:
        horizon_end = origin + (horizon_end - origin) * stretch
    if stretch > 1.0 + _HOUR_TOLERANCE and (rates or extra.get("locations")):
        report.add("info", "calendar", f"Elapsed time: crew and equipment limits, and location "
                   "periods that run to the end of the outage, are extended to "
                   f"{horizon_end.strftime('%Y-%m-%d %H:%M')} (the outage horizon "
                   f"x{_tidy(round(stretch, 4))}, the longest stretch).")
    no_limit, zero_limit, rate_rounded, late_limit = [], [], [], []

    def periods(pool: Tuple[str, str], count_key: str) -> List[JsonDict]:
        """Availability periods of a pool from its P6 limit rows, clipped to the outage."""
        rows = sorted(rates.get(pool, []))
        name = pool_name(pool)
        out = []
        for i, (dt, qty) in enumerate(rows):
            stop = rows[i + 1][0] if i + 1 < len(rows) else horizon_end
            begin = max(dt, origin)
            if stop <= begin or begin >= horizon_end or qty <= 0:
                continue
            n = _round_half_up(qty)
            if abs(qty - n) > _COUNT_TOLERANCE:
                rate_rounded.append(name)
            out.append({"start_date": begin.strftime(_OUT_DATETIME),
                        "end_date": min(stop, horizon_end).strftime(_OUT_DATETIME),
                        count_key: n})
        if rows and rows[0][0] > start_dt and rows[0][0] < horizon_end:
            # No row covers the time work can first start (an explicit 0 row
            # would): the outage start, or a re-plan's data date.
            gap = (rows[0][0] - start_dt).total_seconds() / 3600
            late_limit.append(f"{name}: none for the first {_tidy(gap)} h")
        if not out:
            if rows:                  # limits given, but none above zero during the outage
                zero_limit.append(name)
                count = 0
            else:
                no_limit.append(name)
                count = max(1, int(math.ceil(demand.get(pool, 1))))
            out.append({"start_date": origin.strftime(_OUT_DATETIME),
                        "end_date": horizon_end.strftime(_OUT_DATETIME),
                        count_key: count})
        return out

    resources, equipment = [], []
    extra_rsrc, extra_eq = extra.get("resources", {}), extra.get("equipment", {})
    order = {("rsrc", k): i for i, k in enumerate(rsrc)}
    order.update({("role", k): len(rsrc) + i for i, k in enumerate(roles)})
    crew_names: Dict[str, Tuple[str, str]] = {}
    clashes = []
    for pool, cat in sorted(used.items(), key=lambda kv: order.get(kv[0], len(order))):
        name = pool_name(pool)
        if cat == "crew":
            if name in crew_names:
                # A role and a resource with the same short name: one crew.
                clashes.append(name)
                continue
            crew_names[name] = pool
            item = {"skill_type": name, "resource_type": "renewable",
                    "availability_periods": periods(pool, "available_count")}
            item.update(copy.deepcopy(extra_rsrc.get(name, {})))
            resources.append(item)
        elif cat == "equipment":
            r = rsrc[pool[1]]
            item = {"equipment_id": name, "description": r.get("rsrc_name") or name,
                    "availability_periods": periods(pool, "quantity_available")}
            item.update(copy.deepcopy(extra_eq.get(name, {})))
            equipment.append(item)
    if clashes:
        report.add("warning", "resources", "A role and a resource share a short name; both are one "
                   "crew, with the resource's limits.", clashes)
    if no_limit:
        report.add(
            "warning",
            "resources",
            "No limit in P6 (RSRCRATE / ROLELIMIT); capacity set to the "
            "total demand, so these never constrain the schedule.",
            no_limit,
        )
    rsrc_cals, shifts = defaultdict(list), []
    for (kind, pid), cat in used.items():
        r = rsrc.get(pid) if kind == "rsrc" else None
        if r is None or cat == "consumable":
            continue
        if calendar_factor(r.get("clndr_id")) > 1.0 + _HOUR_TOLERANCE:
            rsrc_cals[calendar_label(r.get("clndr_id"))].append(pool_name((kind, pid)))
        if r.get("shift_id"):
            shifts.append(pool_name((kind, pid)))
    for cal, names in rsrc_cals.items():
        report.add("warning", "resources", f"Resource calendar {cal} is not read: these crews and "
                   "equipment are available around the clock, within their limits.", names)
    if shifts:
        report.add("warning", "resources", "Shift-based limits (RSRC.shift_id) are not read: the "
                   "limits apply all day.", shifts)
    if late_limit:
        report.add("warning", "resources", "Limits that start after the outage start (the data date, "
                   "in a re-plan): these crews "
                   "and equipment have no capacity before their first limit row (P6 may instead "
                   "apply the earliest row from the start; check the resource's units table).",
                   late_limit)
    if zero_limit:
        report.add(
            "warning",
            "resources",
            "Assigned, but the P6 limit is zero for the whole outage; "
            "activities needing these cannot be scheduled.",
            zero_limit,
        )
    if rate_rounded:
        report.add("warning", "resources", "Resource limits rounded to whole units.",
                   rate_rounded)
    for key, given, present in (("resources", extra_rsrc, {r["skill_type"] for r in resources}),
                                ("equipment", extra_eq, {e["equipment_id"] for e in equipment})):
        stray = sorted(set(given) - present)
        if stray:
            report.add(
                "warning", "supplement", f"Supplement {key} not used by any activity.", stray
            )

    # ── Links ────────────────────────────────────────────────────────────
    links: Dict[Tuple[str, str], float] = {}
    to_excluded, external, leads, converted, dropped, duplicate_links = [], [], [], [], [], []
    to_duplicate: List[str] = []
    satisfied, out_of_sequence = 0, []
    # Progress, for the out-of-sequence check.  (A re-plan has already left
    # finished work out, above, so only in-progress work meets the check.)
    started = set(in_progress) | set(complete)
    releases: Dict[str, float] = {}             # re-plan: earliest start set by finished work
    released, no_actuals = [], []

    def _release_after_finished(lk: JsonDict, row: JsonDict, pred: str, succ: str) -> None:
        """A finished predecessor's link still holds: its actual dates plus the lag."""
        ltype = _code(lk.get("pred_type"), "PR_") or "FS"
        if ltype != "FS" and non_fs_links == "drop":
            return
        lag = _num(lk.get("lag_hr_cnt")) or 0.0
        if calendar == "elapsed" and lag > 0:
            lag *= calendar_factor(row.get("clndr_id") or project_calendar)
        from_start = ltype in ("SS", "SF")
        anchor = _parse_dt(row.get("act_start_date" if from_start else "act_end_date"))
        if anchor is None:
            if lag > 0:
                no_actuals.append(f"{pred}->{succ}")
            return
        release = (anchor - origin).total_seconds() / 3600.0 + lag
        if ltype in ("FF", "SF"):                   # on the successor's finish
            release -= float(tasks[succ]["duration"])
        if release > start_offset + _HOUR_TOLERANCE:
            releases[succ] = max(releases.get(succ, 0.0), release)
            released.append(f"{pred}->{succ} {ltype}{'+' if lag >= 0 else ''}{_tidy(lag)}h: "
                            f"from hour {_tidy(release)}")
    for lk in _rows(tables, "taskpred"):
        succ_p6, pred_p6 = lk.get("task_id"), lk.get("pred_task_id")
        if pred_p6 in finished_p6:
            satisfied += 1                           # re-plan: the predecessor is done
            if succ_p6 in p6_to_id and p6_to_id[succ_p6] not in started:
                _release_after_finished(lk, finished_rows[pred_p6], finished_p6[pred_p6],
                                        p6_to_id[succ_p6])
            continue
        if succ_p6 in finished_p6:
            if pred_p6 in p6_to_id:                  # finished before its predecessor
                out_of_sequence.append(f"{p6_to_id[pred_p6]}->{finished_p6[succ_p6]}")
            continue
        if succ_p6 in duplicate_p6 or pred_p6 in duplicate_p6:
            to_duplicate.append(f"{duplicate_p6.get(pred_p6, p6_to_id.get(pred_p6, pred_p6))}->"
                                f"{duplicate_p6.get(succ_p6, p6_to_id.get(succ_p6, succ_p6))}")
            continue
        if succ_p6 in excluded_p6 or pred_p6 in excluded_p6:
            to_excluded.append(f"{excluded_p6.get(pred_p6, p6_to_id.get(pred_p6, pred_p6))}->"
                               f"{excluded_p6.get(succ_p6, p6_to_id.get(succ_p6, succ_p6))}")
            continue
        if succ_p6 not in p6_to_id and pred_p6 not in p6_to_id:
            continue                                 # another project's link
        if succ_p6 not in p6_to_id or pred_p6 not in p6_to_id:
            external.append(f"{p6_to_id.get(pred_p6, pred_p6)}->{p6_to_id.get(succ_p6, succ_p6)}")
            continue
        pred, succ = p6_to_id[pred_p6], p6_to_id[succ_p6]
        if succ in started and pred not in started:
            out_of_sequence.append(f"{pred}->{succ}")
        ltype = _code(lk.get("pred_type"), "PR_") or "FS"
        lag = _num(lk.get("lag_hr_cnt")) or 0.0
        if calendar == "elapsed" and lag > 0:
            lag *= factor_of.get(pred, 1.0)          # P6's default lag calendar: the predecessor's
        label = f"{pred}->{succ} {ltype}{'+' if lag >= 0 else ''}{_tidy(lag)}h"
        if ltype != "FS":
            if non_fs_links == "drop":
                dropped.append(label)
                continue
            converted.append(label)
        if lag < 0:
            leads.append(label)
            lag = 0.0
        if (pred, succ) in links:
            duplicate_links.append(f"{pred}->{succ}")
            links[(pred, succ)] = max(links[(pred, succ)], lag)
        else:
            links[(pred, succ)] = lag
    if converted and non_fs_links == "error":
        raise ConversionError(
            f"{len(converted)} link(s) are not finish-to-start (e.g. {converted[0]}); LOGOS has no "
            "such link. Convert with non_fs_links='fs' or 'drop'.")
    if converted:
        report.add(
            "warning",
            "links",
            "Start-to-start / finish-to-finish / start-to-finish links "
            "converted to finish-to-start with the same lag; the plan may be longer than P6's.",
            converted,
        )
    if dropped:
        report.add("warning", "links", "Start-to-start / finish-to-finish / start-to-finish links "
                   "left out; the plan may be shorter than P6's.", dropped)
    if leads:
        report.add(
            "warning",
            "links",
            "Negative lags (leads) set to 0; the plan may be longer than P6's.",
            leads,
        )
    if to_excluded:
        report.add("info", "links", "Links to left-out activities dropped.", to_excluded)
    if to_duplicate:
        report.add("error", "activities", "Links to or from a left-out duplicate activity dropped; "
                   "fix the duplicate IDs in P6 and export again.", to_duplicate)
    if external:
        report.add("warning", "links", "Links to activities in other projects dropped.", external)
    if satisfied:
        report.counts["links_satisfied"] = satisfied
    if out_of_sequence:
        report.add(
            "warning",
            "links",
            "Out-of-sequence progress: work started or finished before its "
            "predecessor; links from unfinished predecessors are kept, so LOGOS waits for them.",
            out_of_sequence,
        )
    if duplicate_links:
        report.add(
            "info",
            "links",
            "Several links between the same activities merged (largest lag kept).",
            duplicate_links,
        )
    for (pred, succ), lag in links.items():
        tasks[pred]["successors"].append(
            succ if lag == 0 else {"task_id": succ, "lag_hours": _tidy(lag)}
        )
    report.counts["links"] = len(links)

    # ── START / END ──────────────────────────────────────────────────────
    if add_start_end:
        has_pred = {
            s if isinstance(s, str) else s["task_id"]
            for t in tasks.values()
            for s in t["successors"]
        }
        added = []
        if "START" not in tasks:
            sources = [t for t in tasks if t not in has_pred]
            start = _milestone("START", "Outage start", milestone_hours)
            start["successors"] = sources
            tasks = {"START": start, **tasks}
            added.append("START")
        if "END" not in tasks:
            sinks = [tid for tid, t in tasks.items() if not t["successors"] and tid != "START"]
            for tid in sinks:
                tasks[tid]["successors"].append("END")
            tasks["END"] = _milestone("END", "Outage end", milestone_hours)
            added.append("END")
        if added:
            report.add(
                "info",
                "activities",
                f"Added {' and '.join(added)} milestones "
                f"({_tidy(milestone_hours)} h) linked to the first / last activities.",
                added,
            )

    # ── Supplement: task overrides, plant lists ──────────────────────────
    overrides = extra.get("task_overrides", {})
    finished_codes = set(finished_p6.values())
    done = sorted(set(overrides) & finished_codes - set(tasks))
    if done:
        report.add("info", "supplement", "Task overrides for finished activities, which a "
                   "re-plan leaves out; not applied.", done)
    stray = sorted(set(overrides) - set(tasks) - finished_codes)
    if stray:
        report.add(
            "warning", "supplement", "Task overrides for activities not in the export.", stray
        )
    for tid, fields in overrides.items():
        if tid in tasks:
            fields = copy.deepcopy(fields)
            if rebase.shift:
                rebase.task_fields(fields, tid)
            tasks[tid].update(fields)

    # ── Nothing starts before the outage start time (a re-plan: the data
    #    date), nor before a finished predecessor's link allows ───────────
    floors = dict(releases)
    if start_offset > 0:
        has_pred = {
            s if isinstance(s, str) else s["task_id"]
            for t in tasks.values()
            for s in t["successors"]
        }
        for tid in tasks:
            if tid not in has_pred:
                floors[tid] = max(floors.get(tid, 0.0), start_offset)
    late_windows = []
    for tid, floor in floors.items():
        t = tasks[tid]
        t["window_earliest_start_hours"] = _tidy(
            max(float(t.get("window_earliest_start_hours") or 0), floor)
        )
        if t.get("time_windows"):
            kept = [{**w, "earliest": _tidy(max(float(w["earliest"]), floor))}
                    for w in t["time_windows"] if float(w["latest"]) > floor]
            if len(kept) < len(t["time_windows"]):
                late_windows.append(tid)
            if kept:
                t["time_windows"] = kept
            else:
                t.pop("time_windows")
    if released:
        report.add("info", "links", "Links from finished activities still hold: the successor "
                   "waits for the actual date plus the lag.", released)
    if no_actuals:
        report.add("warning", "links", "Finished predecessors with no actual date: their lag is "
                   "ignored.", no_actuals)
    if late_windows:
        report.add("warning", "constraints", "Work windows that close before the activity can "
                   "start; dropped.", late_windows)

    plan: JsonDict = {
        "outage": outage,
        "tasks": list(tasks.values()),
        "resources": resources,
        "equipment": equipment,
        "locations": copy.deepcopy(extra.get("locations", [])),
    }
    for key in ("consumables", "plant_systems", "safety_functions"):
        if key in extra:
            plan[key] = copy.deepcopy(extra[key])
    if horizon_end > outage_horizon_end:
        _extend_location_periods(plan["locations"], outage_horizon_end, horizon_end, report)
    _check_horizon(plan, (horizon_end - origin).total_seconds() / 3600.0
                   if resources or equipment else None, report)
    if replan and (plan.get("consumables") or consumed):
        _replan_stock(plan.get("consumables", []), consumed, consumed_by, rebase, report)
    rebase.report(report)

    _check_references(plan, report)
    if validate:
        _check_schema(plan, schema or SCHEMA_PATH, report)
    report.counts.update({
        "activities": len(plan["tasks"]),
        "crews": len(resources),
        "equipment": len(equipment),
        "consumables": len(plan.get("consumables", [])),
        "locations": len(plan["locations"]),
    })
    return Conversion(plan=plan, report=report)


_EXCEPTION = re.compile(r"Exceptions\(\)\(\s*\(0\|\|\d+\(d\|\d+")


def _has_exceptions(clndr_data: Any) -> bool:
    """True when a P6 ``clndr_data`` lists at least one exception date.

    Parameters
    ----------
    clndr_data : str or None
        The CALENDAR row's ``clndr_data`` text.

    Returns
    -------
    bool
        Whether its ``Exceptions`` block holds a dated entry.
    """
    return bool(clndr_data) and bool(_EXCEPTION.search(str(clndr_data)))


def _extend_location_periods(locations: List[JsonDict], outage_end: datetime,
                             horizon_end: datetime, report: ConversionReport) -> None:
    """Extend location periods that run to the end of the outage, in place.

    In elapsed mode the work takes longer than the outage dates in the
    export, so a location's last period, when it reaches the outage horizon
    (the target end date's end of day), is extended to the stretched horizon.

    Parameters
    ----------
    locations : list of dict
        The plan's locations (from the supplement).
    outage_end : datetime
        The outage horizon before stretching.
    horizon_end : datetime
        The stretched horizon.
    report : ConversionReport
        Extended locations are reported here.
    """
    extended = []
    for loc in locations:
        periods = loc.get("availability_periods") or []
        ends = [(_parse_dt(p.get("end_date")), i) for i, p in enumerate(periods)]
        ends = [(d, i) for d, i in ends if d is not None]
        if not ends:
            continue
        last, i = max(ends)
        if last.date() >= outage_end.date() and last < horizon_end:
            periods[i]["end_date"] = horizon_end.strftime(_OUT_DATETIME)
            extended.append(str(loc.get("location_id")))
    if extended:
        report.add("info", "calendar", "Location periods that run to the end of the outage, "
                   f"extended to {horizon_end.strftime('%Y-%m-%d %H:%M')} for the elapsed-time "
                   "work.", extended)


def _check_horizon(plan: JsonDict, horizon_hours: Optional[float],
                   report: ConversionReport) -> None:
    """Warn about work the critical path alone shows cannot be scheduled.

    Work that is ready after the last limit period has no capacity, and work
    whose deadline or last time window closes before its critical-path finish
    can never meet it; the scheduler leaves both unscheduled and shows them
    only as incomplete activities.  Resources can only make this later.

    Parameters
    ----------
    plan : dict
        The converted plan.
    horizon_hours : float or None
        End of the crew and equipment limit periods, in hours from the outage
        start; None when the plan has no limits.
    report : ConversionReport
        The warnings go here.
    """
    graph = nx.DiGraph()
    for t in plan["tasks"]:
        graph.add_node(t["task_id"], duration=float(t.get("duration") or 0.0),
                       earliest=float(t.get("window_earliest_start_hours") or 0.0))
    for t in plan["tasks"]:
        for succ in t.get("successors") or []:
            sid, lag = (succ, 0.0) if isinstance(succ, str) else (succ.get("task_id"),
                                                                  float(succ.get("lag_hours") or 0))
            if sid in graph:
                graph.add_edge(t["task_id"], sid, lag=lag)
    try:
        order = list(nx.topological_sort(graph))
    except nx.NetworkXUnfeasible:
        return                       # a loop is reported by the reference checks
    finish: Dict[str, float] = {}
    for n in order:
        start = max([graph.nodes[n]["earliest"]]
                    + [finish[p] + graph.edges[p, n]["lag"] for p in graph.predecessors(n)])
        finish[n] = start + graph.nodes[n]["duration"]
    missed = []
    for t in plan["tasks"]:
        tid, done = t["task_id"], finish.get(t["task_id"])
        if done is None:
            continue
        latest = [w.get("latest") for w in t.get("time_windows") or [] if w.get("latest") is not None]
        if t.get("window_latest_finish_hours") is not None:
            latest.append(t["window_latest_finish_hours"])
        if latest and done > max(latest) + _HOUR_TOLERANCE:
            missed.append(tid)
    if missed:
        report.add("warning", "constraints", "Deadlines or time windows that close before the "
                   "activity's critical-path finish: they cannot be met, and the scheduler leaves "
                   "the work, and what follows it, unscheduled. Check the constraint (or, for stretched work, whether "
                   "the window should move too).", missed)
    length = max(finish.values(), default=0.0)
    if horizon_hours is not None and length > horizon_hours + _HOUR_TOLERANCE:
        report.add("warning", "outage", f"The critical path ({_tidy(round(length, 1))} h) runs past "
                   f"the end of the crew and equipment limits ({_tidy(round(horizon_hours, 1))} h "
                   "from the outage start): work ready after that has no capacity and stays "
                   "unscheduled. Check the target end date and the limits.")


def _milestone(task_id: str, description: str, hours: float) -> JsonDict:
    """A PRISM task for an added START or END milestone."""
    return {"task_id": task_id, "description": description, "duration": float(hours),
            "successors": [], "location_id": None, "is_hold_point": False, "hold_point_type": None,
            "blocks_tasks": [], "required_resources": [], "required_equipment": []}


class _Rebase:
    """Move hours given from the first outage day to a re-plan's data-date day.

    Supplement hours (task-override windows, restock deliveries) and P6 user
    field windows count from the outage start the planner had in mind; a
    re-plan's plan starts on the data-date day, ``shift`` hours later.  Hours
    are moved back by ``shift`` and clamped at 0; a window that closes before
    work can start again (``offset``, the data date's hour) is dropped.
    Everything moved or dropped is reported.
    """

    def __init__(self, shift: float, offset: float):
        """``shift``: hours to move back; ``offset``: hour of the data date."""
        self.shift, self.offset = shift, offset
        self.moved: List[str] = []
        self.closed: Dict[str, List[str]] = defaultdict(list)

    def hour(self, h: float) -> float:
        """An hour moved back by ``shift``, clamped at 0."""
        return max(0.0, float(h) - self.shift)

    def windows(self, windows: List[JsonDict], code: str, source: str) -> List[JsonDict]:
        """Windows moved back, with those already closed dropped."""
        out = []
        for w in windows:
            latest = float(w["latest"]) - self.shift
            if latest <= self.offset:
                self.closed[f"{source}: window closed before the data date; dropped"].append(code)
                continue
            out.append({**w, "earliest": _tidy(self.hour(w["earliest"])), "latest": _tidy(latest)})
        if windows and not out:
            self.closed[f"{source}: every window closed before the data date; the activity is left "
                        "without one (it cannot meet any of them)"].append(code)
        self.moved.append(code)
        return out

    def task_fields(self, fields: JsonDict, code: str) -> None:
        """Rebase the hour fields of one task override, in place."""
        if fields.get("time_windows"):
            fields["time_windows"] = self.windows(fields["time_windows"], code, "task override")
        if fields.get("window_earliest_start_hours") is not None:
            fields["window_earliest_start_hours"] = _tidy(
                self.hour(fields["window_earliest_start_hours"])
            )
            self.moved.append(code)
        if fields.get("window_latest_finish_hours") is not None:
            lf = float(fields["window_latest_finish_hours"]) - self.shift
            if lf <= self.offset:
                self.closed["task override: finish-by hour already past at the data date; "
                            "dropped"].append(code)
                fields.pop("window_latest_finish_hours")
            else:
                fields["window_latest_finish_hours"] = _tidy(lf)
            self.moved.append(code)

    def report(self, report: "ConversionReport") -> None:
        """Add what was moved and dropped to the report."""
        if self.moved:
            report.add("info", "status", f"Re-plan: hours from the supplement and P6 user fields "
                       f"moved back {_tidy(self.shift)} h to the data-date day.",
                       sorted(set(self.moved)))
        for msg, ids in self.closed.items():
            report.add("warning", "status", f"Re-plan, {msg}.", ids)


def _spent_qty(a: JsonDict, finished: bool) -> float:
    """Quantity of one TASKRSRC row already used at the data date."""
    actual = sum(q for q in (_num(a.get(k)) for k in ("act_reg_qty", "act_ot_qty")) if q)
    if actual > 0:
        return actual
    target, remain = _num(a.get("target_qty")), _num(a.get("remain_qty"))
    if finished:
        return target or 0.0
    if target is not None and remain is not None:
        return max(0.0, target - remain)
    return 0.0


# Stock left when what finished work used exceeds what was there: the schema
# needs a positive amount, so a token one that no activity can draw on.
_EXHAUSTED_STOCK = 1e-6


def _replan_stock(items: List[JsonDict], consumed: Dict[str, float],
                  consumed_by: Dict[str, List[str]], rebase: "_Rebase",
                  report: "ConversionReport") -> None:
    """Re-plan stock: deliveries already made are added, what work used is taken off,
    later deliveries move to the data-date day."""
    for item in items:
        iid = item.get("item_id")
        stock = float(item.get("total_quantity") or 0)
        arrived, later = 0.0, []
        for r in item.get("restocks") or []:
            h = float(r["delivery_hour"]) - rebase.shift
            if h < rebase.offset:
                arrived += float(r["quantity"])
            else:
                later.append({**r, "delivery_hour": _tidy(h)})
        if "restocks" in item:
            item["restocks"] = later
        used = consumed.get(iid, 0.0)
        left = stock + arrived - used
        if arrived or used:
            report.add(
                "info",
                "status",
                f"Re-plan stock of {iid}: {_tidy(stock)} + {_tidy(arrived)} "
                f"delivered - {_tidy(used)} used so far = {_tidy(max(left, 0))}.",
                consumed_by.get(iid, []),
            )
        if left <= 0:
            report.add("warning", "status", f"Re-plan stock of {iid} is used up at the data date"
                       + (f" ({_tidy(-left)} more used than was there)" if left < 0 else "")
                       + "; written as a token amount, so only later deliveries can be drawn on.",
                       consumed_by.get(iid, []))
            left = _EXHAUSTED_STOCK
        item["total_quantity"] = _tidy(left)
    for iid in sorted(set(consumed) - {i.get("item_id") for i in items}):
        report.add(
            "warning",
            "status",
            f"Re-plan: {_tidy(consumed[iid])} of {iid} used so far, but "
            "the supplement gives no stock for it.",
            consumed_by[iid],
        )


def _parse_udf(fld: str, value: Any) -> Any:
    """Read one mapped UDF value into its PRISM field."""
    if fld in ("dose_rate_mrem_per_hour", "mobilization_lead_hours"):
        try:
            x = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"not a number: {value!r}") from None
        if x < 0:
            raise ValueError(f"negative: {value!r}")
        return _tidy(x)
    text = str(value).strip()
    if not text:
        return None
    if fld in ("location_id", "wbs_group", "hold_point_type"):
        return text
    if fld == "zone_ids":
        zones = [z.strip() for z in re.split(r"[,;]", text) if z.strip()]
        return list(dict.fromkeys(zones))
    if fld == "required_system_states":
        out = []
        for part in re.split(r"[;,]", text):
            if not part.strip():
                continue
            if "=" not in part:
                raise ValueError(f"expected SYSTEM=STATE, got {part.strip()!r}")
            system, state = (s.strip() for s in part.split("=", 1))
            if not system or not state:
                raise ValueError(f"expected SYSTEM=STATE, got {part.strip()!r}")
            out.append({"system_id": system, "required_state": state})
        return out
    if fld == "time_windows":
        out = []
        for part in re.split(r"[;,]", text):
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*", part)
            if not part.strip():
                continue
            if not m:
                raise ValueError(f"expected EARLIEST-LATEST hours, got {part.strip()!r}")
            lo, hi = float(m.group(1)), float(m.group(2))
            if hi <= lo:
                raise ValueError(f"window ends before it starts: {part.strip()!r}")
            out.append({"earliest": _tidy(lo), "latest": _tidy(hi)})
        return out
    raise ValueError(f"unsupported field {fld}")       # pragma: no cover - guarded by SiteMapping


def _check_references(plan: JsonDict, report: ConversionReport) -> None:
    """Report references the plan cannot resolve, and links that form a loop.

    LOGOS's :class:`~CPM.validate_outage_data.OutageDataValidator` checks the
    links, hold-point targets, crafts, equipment, work locations, unique IDs,
    availability periods and loops; its errors are reported as errors and its
    warnings as warnings.  The checks it does not make are added here: work
    zones, plant systems and their states, consumable stock, and substitute
    crafts.
    """
    from .validate_outage_data import OutageDataValidator

    validator = OutageDataValidator(str(SCHEMA_PATH))   # the schema is not used here
    # Its findings go to the report; keep its progress lines off the console.
    vlog = logging.getLogger(OutageDataValidator.__module__)
    level = vlog.level
    vlog.setLevel(logging.CRITICAL)
    try:
        validator.validate_referential_integrity(plan)
    finally:
        vlog.setLevel(level)
    if validator.errors:
        report.add("error", "references", "The plan does not pass LOGOS's reference checks.",
                   validator.errors)
    if validator.warnings:
        report.add("warning", "references", "LOGOS's reference checks warn about the plan.",
                   validator.warnings)

    locations = {loc.get("location_id") for loc in plan.get("locations", [])}
    systems = {
        s.get("system_id"): set(s.get("valid_states") or []) for s in plan.get("plant_systems", [])
    }
    items = {c.get("item_id") for c in plan.get("consumables", [])}
    crews = {r["skill_type"] for r in plan["resources"]}
    missing: Dict[str, List[str]] = defaultdict(list)
    for t in plan["tasks"]:
        tid = t["task_id"]
        for zone in t.get("zone_ids") or []:
            if zone and zone not in locations:
                missing["Work zones not defined in the supplement"].append(f"{tid}:{zone}")
        for req in t.get("required_system_states") or []:
            sid, state = req.get("system_id"), req.get("required_state")
            if sid not in systems:
                missing["Plant systems not defined in the supplement"].append(f"{tid}:{sid}")
            elif systems[sid] and state not in systems[sid]:
                missing["System states not listed for that system"].append(f"{tid}:{sid}={state}")
        for c in t.get("required_consumables") or []:
            if c.get("item_id") not in items:
                missing["Consumables without stock in the supplement"].append(
                    f"{tid}:{c.get('item_id')}"
                )
        for r in t.get("required_resources") or []:
            for skill in r.get("alternative_skill_types") or []:
                if skill not in crews:
                    missing["Substitute crafts not in the plan's crews"].append(f"{tid}:{skill}")
    for message, refs in missing.items():
        report.add("error", "references", message + ".", refs)


def _check_schema(plan: JsonDict, schema: PathLike, report: ConversionReport) -> None:
    """Validate the plan against the outage schema; violations are errors."""
    import jsonschema

    spec = json.loads(Path(schema).read_text(encoding="utf-8"))
    problems = []
    for err in sorted(
        jsonschema.Draft7Validator(spec).iter_errors(plan), key=lambda e: list(e.path)
    ):
        where = "/".join(str(p) for p in err.path) or "(plan)"
        problems.append(f"{where}: {err.message}")
    if problems:
        report.add("error", "schema", f"The plan does not match {Path(schema).name}.", problems)
    else:
        report.counts["schema_checked"] = 1


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    """Command line: convert an export and print the report summary.

    Parameters
    ----------
    argv : list of str, optional
        Arguments (default ``sys.argv[1:]``); ``--help`` lists them.

    Returns
    -------
    int
        0 for a clean conversion, 1 when the report has errors (the plan is
        still written), 2 when the export cannot be converted.
    """
    ap = argparse.ArgumentParser(description="Convert a Primavera P6 XER export to a PRISM plan.")
    ap.add_argument("xer", help="P6 XER export")
    ap.add_argument("--mapping", help="site mapping JSON (codes and UDFs holding plant fields)")
    ap.add_argument("--supplement", help="plant supplement JSON (locations, systems, ...)")
    ap.add_argument("--project", help="project ID when the file holds several")
    ap.add_argument("--non-fs-links", choices=NON_FS_POLICIES, default="fs")
    ap.add_argument("--duration-basis", choices=DURATION_BASES, default="planned")
    ap.add_argument("--calendar", choices=CALENDAR_MODES, default=None,
                    help="stretch P6 working hours to elapsed time (elapsed, the default) or "
                         "keep them (continuous; the default when the supplement sets a "
                         "working day under 24 h)")
    ap.add_argument("--milestone-hours", type=float, default=DEFAULT_MILESTONE_HOURS)
    ap.add_argument("--encoding", help="text encoding of the export (default: UTF-8 if it decodes, "
                    "else Windows-1252)")
    ap.add_argument("--no-start-end", action="store_true", help="do not add START/END milestones")
    ap.add_argument(
        "--no-validate", action="store_true", help="do not check the plan against the schema"
    )
    ap.add_argument(
        "--schema", help="schema to check against (default: the bundled outage_schema.json)"
    )
    ap.add_argument("-o", "--out", help="write the plan JSON here (default: stdout)")
    ap.add_argument("--report", help="write the conversion report JSON here")
    args = ap.parse_args(argv)
    try:
        result = convert_xer(
            args.xer,
            args.mapping,
            args.supplement,
            project=args.project,
            non_fs_links=args.non_fs_links,
            duration_basis=args.duration_basis,
            calendar=args.calendar,
            milestone_hours=args.milestone_hours,
            add_start_end=not args.no_start_end,
            validate=not args.no_validate,
            schema=args.schema,
            encoding=args.encoding,
        )
    except (ConversionError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(result.plan, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if args.report:
        Path(args.report).write_text(json.dumps(result.report.to_dict(), indent=2) + "\n",
                                     encoding="utf-8")
    print(result.report.summary(), file=sys.stderr)
    return 0 if result.report.ok else 1


if __name__ == "__main__":                       # pragma: no cover
    sys.exit(main())
