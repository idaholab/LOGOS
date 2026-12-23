"""
Availability Management Classes for Outage Planning

This module provides classes to manage time-based availability of resources,
equipment, and locations throughout a nuclear outage.
"""

import copy
import json
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple


class OutageData:
    """
    Container class for all outage planning data.

    Provides a single point of access to all outage information including
    tasks, resources, equipment, and locations.

    Parameters
    ----------
    outage_config : dict
        Outage configuration (ID, dates, etc.).
    tasks : list
        List of task dictionaries.
    crew_pool : ResourcePool
        Initialized resource pool.
    equipment_pool : EquipmentPool
        Initialized equipment pool.
    location_pool : LocationPool
        Initialized location pool.
    consumable_pool : ConsumablePool, optional
        Consumable inventory pool.  Defaults to an empty ConsumablePool
        (no consumable constraints).
    system_state_pool : SystemStatePool, optional
        Plant-system isolation state pool.  Defaults to an empty
        SystemStatePool (no state constraints).
    """

    def __init__(self, outage_config: Dict, tasks: List[Dict],
                 crew_pool: 'ResourcePool', equipment_pool: 'EquipmentPool',
                 location_pool: 'LocationPool',
                 consumable_pool: 'ConsumablePool' = None,
                 system_state_pool: 'SystemStatePool' = None):
        self.outage_config = outage_config
        self.tasks = tasks
        self.crew_pool = crew_pool
        self.equipment_pool = equipment_pool
        self.location_pool = location_pool
        self.consumable_pool = consumable_pool if consumable_pool is not None else ConsumablePool()
        self.system_state_pool = (
            system_state_pool if system_state_pool is not None else SystemStatePool()
        )

        # Parse outage dates
        self.outage_id = outage_config['outage_id']
        _sd = outage_config['start_date']
        self.start_date = datetime.fromisoformat(
            _sd if 'T' in _sd else _sd + 'T00:00:00'
        )
        self.target_end_date = None
        if outage_config.get('target_end_date'):
            _ed = outage_config['target_end_date']
            self.target_end_date = datetime.fromisoformat(
                _ed if 'T' in _ed else _ed + 'T23:59:59'
            )
        self.working_hours_per_day = outage_config['working_hours_per_day']

    @classmethod
    def from_json_file(cls, filepath: str) -> 'OutageData':
        """
        Load outage data from JSON file.

        Parameters
        ----------
        filepath : str
            Path to JSON file containing outage data.

        Returns
        -------
        OutageData
            Initialized outage data object with all pools.

        Raises
        ------
        FileNotFoundError
            If file doesn't exist.
        json.JSONDecodeError
            If file is not valid JSON.
        KeyError
            If required fields are missing.

        Examples
        --------
        >>> outage = OutageData.from_json_file('example_30.json')
        >>> print(outage.outage_id)
        'RFO_2025_SPRING'
        >>> print(outage.crew_pool.get_availability('MECHANIC', outage.start_date))
        20
        """
        with open(filepath, 'r') as f:
            data = json.load(f)

        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: Dict) -> 'OutageData':
        """
        Load outage data from dictionary.

        Parameters
        ----------
        data : dict
            Dictionary containing outage data (parsed JSON).

        Returns
        -------
        OutageData
            Initialized outage data object with all pools.

        Raises
        ------
        KeyError
            If required fields are missing.

        Examples
        --------
        >>> import json
        >>> with open('example_30.json', 'r') as f:
        ...     data = json.load(f)
        >>> outage = OutageData.from_dict(data)
        """
        # Extract main sections
        outage_config = data['outage']
        tasks = data['tasks']

        # Create pools from JSON data
        crew_pool  = ResourcePool.from_json(data['resources'])
        equipment_pool = EquipmentPool.from_json(data.get('equipment', []))
        location_pool  = LocationPool.from_json(data.get('locations', []))
        consumable_pool    = ConsumablePool.from_json(data.get('consumables', []))
        system_state_pool  = SystemStatePool.from_json(data.get('plant_systems', []))

        return cls(outage_config, tasks, crew_pool, equipment_pool,
                   location_pool, consumable_pool, system_state_pool)

    def get_task_by_id(self, task_id: str) -> Optional[Dict]:
        """
        Get task dictionary by ID.

        Parameters
        ----------
        task_id : str
            Task ID to find.

        Returns
        -------
        dict or None
            Task dictionary if found, None otherwise.
        """
        for task in self.tasks:
            if task['task_id'] == task_id:
                return task
        return None

    def get_all_task_ids(self) -> List[str]:
        """Return a list of all task ID strings."""
        return [task['task_id'] for task in self.tasks]

    def get_tasks_by_location(self, location_id: str) -> List[Dict]:
        """
        Get all tasks that occur at a specific location.

        Parameters
        ----------
        location_id : str
            Location ID to filter by.

        Returns
        -------
        list
            List of task dictionaries at that location.
        """
        return [task for task in self.tasks if task.get('location_id') == location_id]

    def get_hold_point_tasks(self) -> List[Dict]:
        """
        Get all tasks that are hold points.

        Returns
        -------
        list
            List of hold point task dictionaries.
        """
        return [task for task in self.tasks if task.get('is_hold_point', False)]

    def validate_data_consistency(self) -> Tuple[bool, List[str]]:
        """
        Perform basic validation on loaded data.

        Checks:
        - All task resource requirements reference existing skills
        - All task equipment requirements reference existing equipment
        - All task locations reference existing locations
        - All task consumable requirements reference existing consumable items
        - All successor task IDs reference tasks that exist in the task list
        - No intra-task system-state conflicts (same system, different states)

        Returns
        -------
        tuple
            ``(is_valid, list_of_errors)``.
        """
        errors = []

        all_task_ids = set(self.get_all_task_ids())

        # Check numeric bounds on duration and crew counts
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            duration = task.get('duration')
            if duration is None:
                errors.append(f"Task '{tid}' is missing 'duration'")
            else:
                try:
                    if float(duration) <= 0:
                        errors.append(
                            f"Task '{tid}' has non-positive duration {duration!r} "
                            f"(must be > 0)"
                        )
                except (TypeError, ValueError):
                    errors.append(
                        f"Task '{tid}' has non-numeric duration {duration!r}"
                    )
            for i, res_req in enumerate(task.get('required_resources', [])):
                crew = res_req.get('crew_count')
                if crew is not None:
                    try:
                        if float(crew) < 0:
                            errors.append(
                                f"Task '{tid}' required_resources[{i}] has "
                                f"negative crew_count {crew!r}"
                            )
                    except (TypeError, ValueError):
                        errors.append(
                            f"Task '{tid}' required_resources[{i}] has "
                            f"non-numeric crew_count {crew!r}"
                        )

        # Check resource references
        all_skills = self.crew_pool.get_all_skills()
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            for i, res_req in enumerate(task.get('required_resources', [])):
                skill = res_req.get('skill_type')
                if not skill:
                    errors.append(
                        f"Task '{tid}' required_resources[{i}] is missing 'skill_type'"
                    )
                elif skill not in all_skills:
                    errors.append(
                        f"Task '{tid}' requires skill '{skill}' "
                        f"which is not in resource pool"
                    )

        # Check equipment references
        all_equipment = self.equipment_pool.get_all_equipment_ids()
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            for i, eq_req in enumerate(task.get('required_equipment', [])):
                eq_id = eq_req.get('equipment_id')
                if not eq_id:
                    errors.append(
                        f"Task '{tid}' required_equipment[{i}] is missing 'equipment_id'"
                    )
                elif eq_id not in all_equipment:
                    errors.append(
                        f"Task '{tid}' requires equipment '{eq_id}' "
                        f"which is not in equipment pool"
                    )

        # Check location references
        all_locations = self.location_pool.get_all_location_ids()
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            loc_id = task.get('location_id')
            if loc_id and loc_id not in all_locations:
                errors.append(
                    f"Task '{tid}' references location '{loc_id}' "
                    f"which is not in location pool"
                )

        # Check consumable references
        all_consumables = self.consumable_pool.get_all_item_ids()
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            for i, req in enumerate(task.get('required_consumables', [])):
                item_id = req.get('item_id')
                if not item_id:
                    errors.append(
                        f"Task '{tid}' required_consumables[{i}] is missing 'item_id'"
                    )
                elif item_id not in all_consumables:
                    errors.append(
                        f"Task '{tid}' requires consumable '{item_id}' "
                        f"which is not in consumable pool"
                    )

        # Check equipment zone_id references (reuses all_locations defined above)
        for eq_id in self.equipment_pool.get_all_equipment_ids():
            eq_zone = self.equipment_pool.get_zone_id(eq_id)
            if eq_zone and eq_zone not in all_locations:
                errors.append(
                    f"Equipment '{eq_id}' has zone_id '{eq_zone}' "
                    f"which is not in location pool"
                )

        # Check system-state references
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            for req in task.get('required_system_states', []):
                sid   = req.get('system_id', '')
                state = req.get('required_state', '')
                if sid and not self.system_state_pool.has_system(sid):
                    errors.append(
                        f"Task '{tid}' references plant system '{sid}' "
                        f"which is not in plant_systems"
                    )
                elif sid and state:
                    valid = self.system_state_pool.systems[sid].get('valid_states', [])
                    if valid and state not in valid:
                        errors.append(
                            f"Task '{tid}' requires state '{state}' for "
                            f"system '{sid}' which is not in valid_states {valid}"
                        )

        # Check intra-activity system state conflicts:
        # The same system_id appearing twice with different required_state values is
        # physically impossible (a system cannot be in two states simultaneously).
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            seen: Dict[str, str] = {}  # system_id → first-seen required_state
            for req in task.get('required_system_states', []):
                sid   = req.get('system_id', '')
                state = req.get('required_state', '')
                if not sid:
                    continue
                if sid in seen and seen[sid] != state:
                    errors.append(
                        f"Task '{tid}' declares conflicting states "
                        f"'{seen[sid]}' and '{state}' for system '{sid}' "
                        f"(physically impossible — a system cannot be in two states "
                        f"simultaneously)"
                    )
                else:
                    seen[sid] = state

        # Check successor references: every declared successor must exist in the
        # task list.  The scheduler silently skips missing successors, which can
        # silently break dependency chains.
        for task in self.tasks:
            tid = task.get('task_id', '<unknown>')
            for entry in task.get('successors', []):
                succ_id = entry.get('task_id') if isinstance(entry, dict) else str(entry)
                if succ_id and succ_id not in all_task_ids:
                    errors.append(
                        f"Task '{tid}' declares successor '{succ_id}' "
                        f"which does not exist in the task list"
                    )

        return len(errors) == 0, errors

    def print_summary(self):
        """Print a summary of the loaded outage data."""
        print("=" * 70)
        print(f"OUTAGE DATA SUMMARY: {self.outage_id}")
        print("=" * 70)
        print(f"Start Date: {self.start_date.strftime('%Y-%m-%d')}")
        if self.target_end_date:
            print(f"Target End Date: {self.target_end_date.strftime('%Y-%m-%d')}")
        print(f"Working Hours/Day: {self.working_hours_per_day}")
        print()
        print(f"Tasks: {len(self.tasks)}")
        print(f"  - Hold Points: {len(self.get_hold_point_tasks())}")
        print()
        print(f"Resources: {len(self.crew_pool.get_all_skills())} skill types")
        for skill in sorted(self.crew_pool.get_all_skills()):
            max_avail = self.crew_pool.resources[skill].get_max_availability()
            print(f"  - {skill}: max {max_avail} workers")
        print()
        print(f"Equipment: {len(self.equipment_pool.get_all_equipment_ids())} types")
        for eq_id in sorted(self.equipment_pool.get_all_equipment_ids()):
            max_avail = self.equipment_pool.equipment[eq_id].get_max_availability()
            desc = self.equipment_pool.equipment[eq_id].description
            print(f"  - {eq_id}: max {max_avail} units ({desc})")
        print()
        print(f"Locations: {len(self.location_pool.get_all_location_ids())}")
        for loc_id in sorted(self.location_pool.get_all_location_ids()):
            loc = self.location_pool.locations[loc_id]
            confined = " [CONFINED]" if loc.is_confined_space else ""
            print(f"  - {loc_id}: {loc.description}{confined}")
        print()
        consumable_ids = self.consumable_pool.get_all_item_ids()
        print(f"Consumables: {len(consumable_ids)} items")
        for item_id in sorted(consumable_ids):
            total = self.consumable_pool.items[item_id]
            desc  = self.consumable_pool.description[item_id]
            restocks = self.consumable_pool.restocks.get(item_id, [])
            restock_note = f" + {len(restocks)} restock(s)" if restocks else ""
            print(f"  - {item_id}: {total:.0f} units ({desc}){restock_note}")
        print()
        sys_ids = self.system_state_pool.get_all_system_ids()
        print(f"Plant Systems: {len(sys_ids)} systems")
        for sid in sorted(sys_ids):
            info  = self.system_state_pool.systems[sid]
            valid = info.get('valid_states', [])
            states_str = f" states={valid}" if valid else ""
            print(f"  - {sid}: {info['description']}{states_str}")
        print("=" * 70)

    def __repr__(self):
        return (f"OutageData('{self.outage_id}', "
                f"{len(self.tasks)} tasks, "
                f"{len(self.crew_pool.get_all_skills())} skills, "
                f"{len(self.equipment_pool.get_all_equipment_ids())} equipment, "
                f"{len(self.location_pool.get_all_location_ids())} locations, "
                f"{len(self.consumable_pool.get_all_item_ids())} consumables, "
                f"{len(self.system_state_pool.get_all_system_ids())} plant_systems)")


def load_outage_data(filepath: str) -> OutageData:
    """
    Convenience function to load outage data from JSON file.

    This is the main entry point for loading outage planning data.
    It reads a JSON file and creates all necessary data structures
    including resource, equipment, and location pools.

    Parameters
    ----------
    filepath : str
        Path to JSON file containing outage data.

    Returns
    -------
    OutageData
        Complete outage data object with all pools initialized.

    Raises
    ------
    FileNotFoundError
        If file doesn't exist.
    json.JSONDecodeError
        If file is not valid JSON.
    KeyError
        If required fields are missing.
    ValueError
        If data validation fails (overlapping periods, etc.).

    Examples
    --------
    >>> # Simple usage
    >>> outage = load_outage_data('example_30.json')
    >>>
    >>> # Access different components
    >>> print(f"Outage ID: {outage.outage_id}")
    >>> print(f"Number of tasks: {len(outage.tasks)}")
    >>>
    >>> # Query resource availability
    >>> from datetime import datetime
    >>> time = datetime(2025, 3, 22, 10, 0, 0)
    >>> mechanics = outage.crew_pool.get_availability('MECHANIC', time)
    >>> print(f"Mechanics available: {mechanics}")
    >>>
    >>> # Check location capacity
    >>> capacity = outage.location_pool.get_capacity('LOC_REACTOR_CAVITY', time)
    >>> print(f"Reactor cavity capacity: {capacity}")
    >>>
    >>> # Validate data consistency
    >>> is_valid, errors = outage.validate_data_consistency()
    >>> if not is_valid:
    ...     print("Errors found:")
    ...     for error in errors:
    ...         print(f"  - {error}")
    """
    return OutageData.from_json_file(filepath)


GAP_TOLERANCE = timedelta(seconds=60)
"""Gaps between availability periods up to this long count as continuous.

Periods conventionally end at ``23:59:59`` and the next starts at
``00:00:00``; that one-second join is not a real gap in availability.
"""


NO_LIMIT_IN_GAP = 10 ** 9
"""Capacity of a snapshot cell of running work that no period covers.

Work already running may continue through a gap between two periods, and on
past the last period, and nothing can start in either, so such a cell does
not limit the work running through it.  A large count rather than infinity
keeps the snapshot values integers.
"""


def _inside_gap(periods, start: datetime, end: datetime) -> bool:
    """True when ``[start, end)`` overlaps no period and lies after one.

    That is a cell inside a gap between two periods or after the last one:
    work already running there is not limited (:data:`NO_LIMIT_IN_GAP`).
    """
    before = False
    for period in periods:
        if period['start_date'] < end and start < period['end_date']:
            return False
        if period['end_date'] <= start:
            before = True
    return before


def _seed_cells(periods, cells: List, grid: List[datetime], closed=0) -> List:
    """Snapshot values for the cells of ``grid`` from their range minimums.

    Args:
        periods: The pool's availability periods.
        cells: Range minimum of each cell ``[grid[i], grid[i + 1])``, ``None``
            where no period overlaps it (:func:`_cell_minimums`).
        grid: The snapshot grid.
        closed: The value of a closed cell.

    Returns:
        list: One value per cell.  The first cell is where work starts:
        ``closed`` when it starts in a gap or after the last period
        (:func:`_start_covered`), or overlaps no period.  Later cells are
        work already running: the range minimum, :data:`NO_LIMIT_IN_GAP` when
        the cell lies wholly inside a gap between two periods or after the
        last period, and ``closed`` before the first period.
    """
    out = []
    for i, value in enumerate(cells):
        if i == 0:
            out.append(value if (value is not None and _start_covered(periods, grid[0]))
                       else closed)
        elif value is None:
            out.append(NO_LIMIT_IN_GAP if _inside_gap(periods, grid[i], grid[i + 1])
                       else closed)
        else:
            out.append(value)
    return out


def _start_covered(periods, start: datetime) -> bool:
    """True when work can start at ``start``: inside a period, or at most
    :data:`GAP_TOLERANCE` before the next one.  ``periods`` sorted by start."""
    for period in periods:
        if period['start_date'] <= start < period['end_date']:
            return True
        if start < period['start_date']:
            return period['start_date'] - start <= GAP_TOLERANCE
    return False


def _cell_minimums(periods, key: str, grid: List[datetime], skip_none: bool = False) -> List:
    """Minimum of ``period[key]`` over the periods overlapping each grid cell.

    Cell ``i`` is the half-open interval ``[grid[i], grid[i + 1])`` (``grid``
    sorted and strictly increasing), so there are ``len(grid) - 1`` cells.
    Same rule as the ``*_in_range`` methods: a period overlaps a cell when
    ``start < cell_end and cell_start < end``.  A cell no period overlaps is
    ``None``; with ``skip_none`` periods whose value is ``None`` are ignored.
    One pass over the periods with binary search, instead of one call per cell.
    """
    n_cells = max(len(grid) - 1, 0)
    out: List = [None] * n_cells
    for period in periods:
        value = period.get(key) if skip_none else period[key]
        if value is None:
            continue
        lo = max(bisect_right(grid, period['start_date']) - 1, 0)   # grid[i+1] > start
        hi = min(bisect_left(grid, period['end_date']), n_cells)    # grid[i] < end
        for i in range(lo, hi):
            current = out[i]
            if current is None or value < current:
                out[i] = value
    return out


class DoseBudgetTracker:
    """
    Pool-level consumable dose budget tracker for a single skill group.

    In nuclear outages, radiation dose is a consumable resource governed by
    10 CFR 20 and plant ALARA goals: workers accumulate dose across the outage
    and may not exceed their limit regardless of available calendar time.

    This class implements pool-level tracking — the entire skill pool shares a
    single aggregate dose budget:

        total_budget_mrem = dose_budget_per_worker_mrem × peak_pool_size

    A task draws from the budget when it starts; the budget is permanent (dose
    cannot be "returned").  Per-worker identity is not tracked; that requires a
    full worker-roster model and is deferred to a future iteration.

    Parameters
    ----------
    skill_type : str
        The skill type this tracker covers.
    total_budget_mrem : float
        Total mRem budget for the entire pool over the outage
        (= dose_budget_per_worker_mrem × max_workers).
    """

    def __init__(self, skill_type: str, total_budget_mrem: float):
        self.skill_type = skill_type
        self.total_budget_mrem = total_budget_mrem
        self.consumed_mrem: float = 0.0

    @property
    def remaining_mrem(self) -> float:
        """Remaining dose budget in mRem."""
        return max(0.0, self.total_budget_mrem - self.consumed_mrem)

    def fits(self, dose_rate_mrem_per_hour: float,
             crew_count: int, duration_hours: float) -> bool:
        """
        Return True if this task fits within the remaining dose budget.

        A zero or negative dose rate is treated as no dose exposure (always fits).

        Parameters
        ----------
        dose_rate_mrem_per_hour : float
            Dose accumulated per worker per hour on the task, in mRem/hour.
        crew_count : int
            Number of workers assigned to the task.
        duration_hours : float
            Task duration, in hours.

        Returns
        -------
        bool
            True if the drawn dose fits within the remaining budget.
        """
        if dose_rate_mrem_per_hour <= 0.0:
            return True
        required = dose_rate_mrem_per_hour * crew_count * duration_hours
        return self.consumed_mrem + required <= self.total_budget_mrem

    def consume(self, dose_rate_mrem_per_hour: float,
                crew_count: int, duration_hours: float) -> None:
        """
        Permanently record dose drawn by a starting task.

        Parameters
        ----------
        dose_rate_mrem_per_hour : float
            Dose accumulated per worker per hour on the task, in mRem/hour.
        crew_count : int
            Number of workers assigned to the task.
        duration_hours : float
            Task duration, in hours.
        """
        if dose_rate_mrem_per_hour > 0.0:
            self.consumed_mrem += dose_rate_mrem_per_hour * crew_count * duration_hours

    def reset(self) -> None:
        """Reset consumed dose to zero (called at the start of each scheduling run)."""
        self.consumed_mrem = 0.0

    def __repr__(self):
        return (
            f"DoseBudgetTracker('{self.skill_type}', "
            f"consumed={self.consumed_mrem:.1f}/{self.total_budget_mrem:.1f} mRem, "
            f"remaining={self.remaining_mrem:.1f} mRem)"
        )


class ResourceAvailability:
    """
    Represents availability periods for a single resource/skill type.

    Manages time-varying availability of a specific skill type throughout
    the outage, supporting queries for availability at any given time.

    Parameters
    ----------
    skill_type : str
        The skill/resource type (e.g., 'MECHANIC', 'I&C_TECH').
    periods : list
        List of dicts with keys:

        - 'start_date' (datetime): Period start
        - 'end_date' (datetime): Period end
        - 'available_count' (int): Number of workers available
        - 'reason' (str, optional): Explanation for this period
    resource_type : str, optional
        'renewable' (default) or 'consumable'.  Consumable resources
        (e.g. radiation dose) are tracked with a pool-level
        DoseBudgetTracker; renewable resources are not.
    dose_budget_per_worker_mrem : float, optional
        Per-worker dose budget for the outage in mRem.  Only meaningful
        when resource_type='consumable'.  The total pool budget is this
        value × peak available_count.
    """

    def __init__(self, skill_type: str, periods: List[Dict],
                 resource_type: str = 'renewable',
                 dose_budget_per_worker_mrem: float = 0.0):
        self.skill_type = skill_type
        self.resource_type = resource_type
        self.dose_budget_per_worker_mrem = dose_budget_per_worker_mrem
        # Store periods sorted by start time for efficient querying
        self.periods = sorted(periods, key=lambda p: p['start_date'])
        self._validate_periods()

    def _validate_periods(self):
        """
        Validate that periods don't have gaps or overlaps.

        Raises
        ------
        ValueError
            If periods have gaps or overlaps.
        """

        for i in range(len(self.periods) - 1):
            current_end = self.periods[i]['end_date']
            next_start  = self.periods[i + 1]['start_date']

            # Check for gaps (optional - you may allow gaps)
            # Uncomment if you want to enforce continuous coverage
            # if current_end < next_start:
            #     raise ValueError(
            #         f"Gap detected in {self.skill_type} availability "
            #         f"between {current_end} and {next_start}"
            #     )

            # Check for overlaps
            if current_end > next_start:  # strict '>'
                raise ValueError(
                    f"Overlap detected in {self.skill_type} availability "
                    f"between {current_end} and {next_start}"
                )


    def get_availability_at(self, timestamp: datetime) -> int:
        """
        Get available count at a specific timestamp.

        Parameters
        ----------
        timestamp : datetime
            The time to query.

        Returns
        -------
        int
            Number of workers available at that time (0 if unavailable).
        """
        for period in self.periods:
            if period['start_date'] <= timestamp < period['end_date']:
                return period['available_count']
        return 0  # Not available at this time

    def get_availability_in_range(self, start: datetime, end: datetime) -> int:
        """
        Get minimum availability within a time range.

        This is useful for checking if a task can be scheduled - it needs
        the minimum availability throughout its duration.

        Parameters
        ----------
        start : datetime
            Range start.
        end : datetime
            Range end.

        Returns
        -------
        int
            Minimum availability during the range.
        """
        min_availability = float('inf')

        for period in self.periods:
            # overlap if [ps, pe) intersects [start, end)
            ps, pe = period['start_date'], period['end_date']
            if ps < end and start < pe:
                min_availability = min(min_availability, period['available_count'])
        return min_availability if min_availability != float('inf') else 0

    def get_availability_in_cell(self, start: datetime, end: datetime,
                                 starts_here: bool = True) -> int:
        """The scheduler's availability for a snapshot cell ``[start, end)``.

        Parameters
        ----------
        start, end : datetime
            The cell.
        starts_here : bool, optional
            ``True`` (default) for the cell where work starts: 0 when
            ``start`` falls in a gap between periods (work cannot start
            before the crew is there), otherwise
            :meth:`get_availability_in_range`.  ``False`` for a later cell of
            work already running, which may continue into a gap and on past
            the last period: :meth:`get_availability_in_range`, or
            :data:`NO_LIMIT_IN_GAP` when the cell lies wholly inside a gap
            between two periods or after the last period.
            Gaps of at most :data:`GAP_TOLERANCE` count as continuous.

        Returns
        -------
        int
        """
        if not starts_here:
            if _inside_gap(self.periods, start, end):
                return NO_LIMIT_IN_GAP
            return self.get_availability_in_range(start, end)
        if not _start_covered(self.periods, start):
            return 0
        return self.get_availability_in_range(start, end)

    def availability_upper_bound(self, start: datetime) -> int:
        """Largest value ``get_availability_in_cell(start, end)`` can take for any ``end > start``.

        Parameters
        ----------
        start : datetime
            Where work would start.

        Returns
        -------
        int
            The count of the period containing ``start`` or, inside a join of
            at most :data:`GAP_TOLERANCE`, of the next period; 0 in a real gap
            and after the last period.
        """
        if not _start_covered(self.periods, start):
            return 0
        for period in self.periods:
            if period['start_date'] <= start < period['end_date'] or start < period['start_date']:
                return period['available_count']
        return 0

    def availability_on_grid(self, grid: List[datetime]) -> List[int]:
        """Availability for each point of a sorted, strictly increasing grid.

        Parameters
        ----------
        grid : list of datetime
            Grid points; cell ``i`` is ``[grid[i], grid[i + 1])`` and work
            starts in cell 0.

        Returns
        -------
        list of int
            One value per point.  The first point, where work starts, gets
            ``get_availability_in_cell(grid[0], grid[1])``; the other points
            but the last get ``get_availability_in_cell(grid[i], grid[i + 1],
            starts_here=False)``, since work already running may continue into
            a gap; the last point gets ``get_availability_at(grid[-1])``.
            Equal to calling those per point, in one pass.
        """
        cells = _cell_minimums(self.periods, 'available_count', grid)
        return (_seed_cells(self.periods, cells, grid)
                + [self.get_availability_at(grid[-1])])

    def get_max_availability(self) -> int:
        """
        Get maximum availability across all periods.

        Returns
        -------
        int
            Maximum number of workers available at any time.
        """
        return max((p['available_count'] for p in self.periods), default=0)

    def get_periods_in_range(self, start: datetime, end: datetime) -> List[Dict]:
        """
        Get all periods that overlap with given time range.

        Parameters
        ----------
        start : datetime
            Range start.
        end : datetime
            Range end.

        Returns
        -------
        list
            List of period dictionaries that overlap the range.
        """
        return [p for p in self.periods
                if p['start_date'] < end and start < p['end_date']]


    def get_all_periods(self) -> List[Dict]:
        """
        Get all availability periods.

        Returns
        -------
        list
            List of all period dictionaries.
        """
        return self.periods.copy()

    def update_from_hour(self, outage_start: datetime,
                         from_hour: float,
                         new_count: int,
                         until_hour: float = None) -> None:
        """
        Replace availability in [from_hour, until_hour) with new_count.

        Performs a chop-and-replace on self.periods:
        - Periods entirely outside [from_dt, until_dt) are kept unchanged.
        - Periods that straddle from_dt or until_dt are split at the boundary.
        - Periods entirely within [from_dt, until_dt) are removed.
        - A new period covering [from_dt, until_dt) with new_count is inserted.

        Parameters
        ----------
        outage_start : datetime
            Outage start datetime (converts hours → datetimes).
        from_hour : float
            Hours from outage start where the new count takes effect.
        new_count : int
            New available_count (≥ 0).
        until_hour : float, optional
            Hours from outage start where the update ends.
            None = far future (year 9999 sentinel).
        """
        from_dt  = outage_start + timedelta(hours=from_hour)
        until_dt = (outage_start + timedelta(hours=until_hour)
                    if until_hour is not None else datetime(9999, 12, 31))

        kept = []
        for p in self.periods:
            ps, pe = p['start_date'], p['end_date']
            if pe <= from_dt or ps >= until_dt:
                kept.append(p)          # entirely outside — untouched
            else:
                if ps < from_dt:        # straddles from_dt — keep left portion
                    kept.append({**p, 'end_date': from_dt})
                if pe > until_dt:       # straddles until_dt — keep right portion
                    kept.append({**p, 'start_date': until_dt})
                # middle portion (inside the replacement window) is discarded

        kept.append({
            'start_date':     from_dt,
            'end_date':       until_dt,
            'available_count': new_count,
            'reason':         'runtime_update',
        })
        self.periods = sorted(kept, key=lambda p: p['start_date'])

    def snapshot(self) -> list:
        """Return a deep copy of the current periods list for rollback."""
        return copy.deepcopy(self.periods)

    def restore(self, saved: list) -> None:
        """Restore periods from a previously saved snapshot."""
        self.periods = copy.deepcopy(saved)

    def __repr__(self):
        return f"ResourceAvailability('{self.skill_type}', {len(self.periods)} periods)"


class EquipmentAvailability:
    """
    Represents availability periods for a single equipment type.

    Similar to ResourceAvailability but for equipment/tools.

    Parameters
    ----------
    equipment_id : str
        Unique equipment identifier.
    description : str
        Human-readable description.
    periods : list
        List of dicts with keys:

        - 'start_date' (datetime): Period start
        - 'end_date' (datetime): Period end
        - 'quantity_available' (int): Number of units available
        - 'reason' (str, optional): Explanation for this period
    zone_id : str, optional
        Location zone this equipment is permanently assigned to.  When set,
        only activities whose zone list includes this zone_id may use the
        equipment.  None means unconstrained (any activity may use it
        regardless of zone).
    """

    def __init__(self, equipment_id: str, description: str, periods: List[Dict],
                 zone_id: Optional[str] = None):
        self.equipment_id = equipment_id
        self.description = description
        self.zone_id: Optional[str] = zone_id
        # Store periods sorted by start time
        self.periods = sorted(periods, key=lambda p: p['start_date'])
        self._validate_periods()

    def _validate_periods(self):
        """
        Validate that periods don't overlap.

        Raises
        ------
        ValueError
            If periods overlap.
        """
        for i in range(len(self.periods) - 1):
            current_end = self.periods[i]['end_date']
            next_start  = self.periods[i + 1]['start_date']
            if current_end > next_start:  # allow adjacency
                raise ValueError(
                    f"Overlap detected in {self.equipment_id} availability "
                    f"between {current_end} and {next_start}"
                )


    def get_availability_at(self, timestamp: datetime) -> int:
        """
        Get available quantity at a specific timestamp.

        Parameters
        ----------
        timestamp : datetime
            The time to query.

        Returns
        -------
        int
            Number of units available at that time (0 if unavailable).
        """
        for period in self.periods:
            if period['start_date'] <= timestamp < period['end_date']:  # half-open
                return period['quantity_available']
        return 0


    def get_availability_in_range(self, start: datetime, end: datetime) -> int:
        """
        Get minimum availability within a time range.

        Parameters
        ----------
        start : datetime
            Range start.
        end : datetime
            Range end.

        Returns
        -------
        int
            Minimum quantity available during the range.
        """

        min_availability = float('inf')
        for period in self.periods:
            ps, pe = period['start_date'], period['end_date']
            if ps < end and start < pe:  # half-open overlap
                min_availability = min(min_availability, period['quantity_available'])
        return min_availability if min_availability != float('inf') else 0

    def get_availability_in_cell(self, start: datetime, end: datetime,
                                 starts_here: bool = True) -> int:
        """The scheduler's availability of the equipment in a snapshot cell.

        Parameters
        ----------
        start, end : datetime
            The cell, ``[start, end)``.
        starts_here : bool, optional
            ``True`` (default) for the cell where work starts, ``False`` for
            a later cell of work already running.

        Returns
        -------
        int
            Units available, by the rule of
            ``ResourceAvailability.get_availability_in_cell``.
        """
        if not starts_here:
            if _inside_gap(self.periods, start, end):
                return NO_LIMIT_IN_GAP
            return self.get_availability_in_range(start, end)
        if not _start_covered(self.periods, start):
            return 0
        return self.get_availability_in_range(start, end)

    def availability_on_grid(self, grid: List[datetime]) -> List[int]:
        """Availability of the equipment for each grid point.

        Parameters
        ----------
        grid : list of datetime
            Sorted, strictly increasing grid points; work starts in cell 0.

        Returns
        -------
        list of int
            One value per point, by the rule of
            ``ResourceAvailability.availability_on_grid``.
        """
        cells = _cell_minimums(self.periods, 'quantity_available', grid)
        return (_seed_cells(self.periods, cells, grid)
                + [self.get_availability_at(grid[-1])])


    def get_max_availability(self) -> int:
        """Get maximum availability across all periods."""
        return max((p['quantity_available'] for p in self.periods), default=0)

    def get_periods_in_range(self, start: datetime, end: datetime) -> List[Dict]:
        """Get all periods that overlap with given time range."""
        return [p for p in self.periods
                if p['start_date'] < end and start < p['end_date']]

    def get_all_periods(self) -> List[Dict]:
        """Get all availability periods."""
        return self.periods.copy()

    def update_from_hour(self, outage_start: datetime,
                         from_hour: float,
                         new_quantity: int,
                         until_hour: float = None) -> None:
        """
        Replace quantity_available in [from_hour, until_hour) with new_quantity.

        Same chop-and-replace semantics as ResourceAvailability.update_from_hour.

        Parameters
        ----------
        outage_start : datetime
            Outage start datetime.
        from_hour : float
            Hours from outage start where the new quantity takes effect.
        new_quantity : int
            New quantity_available (≥ 0).
        until_hour : float, optional
            Hours from outage start where the update ends.
            None = far future (year 9999 sentinel).
        """
        from_dt  = outage_start + timedelta(hours=from_hour)
        until_dt = (outage_start + timedelta(hours=until_hour)
                    if until_hour is not None else datetime(9999, 12, 31))

        kept = []
        for p in self.periods:
            ps, pe = p['start_date'], p['end_date']
            if pe <= from_dt or ps >= until_dt:
                kept.append(p)
            else:
                if ps < from_dt:
                    kept.append({**p, 'end_date': from_dt})
                if pe > until_dt:
                    kept.append({**p, 'start_date': until_dt})

        kept.append({
            'start_date':      from_dt,
            'end_date':        until_dt,
            'quantity_available': new_quantity,
            'reason':          'runtime_update',
        })
        self.periods = sorted(kept, key=lambda p: p['start_date'])

    def snapshot(self) -> list:
        """Return a deep copy of the current periods list for rollback."""
        return copy.deepcopy(self.periods)

    def restore(self, saved: list) -> None:
        """Restore periods from a previously saved snapshot."""
        self.periods = copy.deepcopy(saved)

    def __repr__(self):
        return f"EquipmentAvailability('{self.equipment_id}', {len(self.periods)} periods)"


class LocationAvailability:
    """
    Represents availability periods for a physical location.

    Manages time-varying capacity constraints for a specific location.

    Parameters
    ----------
    location_id : str
        Unique location identifier.
    description : str
        Human-readable description.
    periods : list
        List of dicts with keys:

        - 'start_date' (datetime): Period start
        - 'end_date' (datetime): Period end
        - 'max_concurrent_tasks' (int): Max simultaneous tasks
        - 'max_concurrent_workers' (int, optional): Max simultaneous workers
        - 'reason' (str, optional): Explanation for this period
    is_confined : bool, optional
        Whether this is a confined space.
    zone_type : str, optional
        Zone classification — 'physical' (default) or 'permit'.  Permit zones
        enforce task/worker density limits like physical zones but also
        represent regulatory work permits that must be acquired before any
        activity in that zone can start.
    """

    def __init__(self, location_id: str, description: str,
                 periods: List[Dict], is_confined: bool = False,
                 zone_type: str = 'physical'):
        self.location_id = location_id
        self.description = description
        self.is_confined_space = is_confined
        self.zone_type = zone_type
        # Store periods sorted by start time
        self.periods = sorted(periods, key=lambda p: p['start_date'])
        self._validate_periods()

    def _validate_periods(self):
        """
        Validate that periods don't overlap.

        Raises
        ------
        ValueError
            If periods overlap.
        """
        for i in range(len(self.periods) - 1):
            current_end = self.periods[i]['end_date']
            next_start  = self.periods[i + 1]['start_date']
            if current_end > next_start:  # allow adjacency
                raise ValueError(
                    f"Overlap detected in {self.location_id} availability "
                    f"between {current_end} and {next_start}"
                )


    def get_capacity_at(self, timestamp: datetime) -> Dict:
        """
        Get capacity constraints at a specific timestamp.

        Parameters
        ----------
        timestamp : datetime
            The time to query.

        Returns
        -------
        dict
            Dictionary with keys:

            - 'max_tasks' (int): Maximum concurrent tasks
            - 'max_workers' (int or None): Maximum concurrent workers
        """

        for period in self.periods:
            if period['start_date'] <= timestamp < period['end_date']:
                return {
                    'max_tasks': period['max_concurrent_tasks'],
                    'max_workers': period.get('max_concurrent_workers')
                }
        return {'max_tasks': 0, 'max_workers': 0}


    def get_capacity_in_range(self, start: datetime, end: datetime) -> Dict:
        """
        Get minimum capacity within a time range.

        Parameters
        ----------
        start : datetime
            Range start.
        end : datetime
            Range end.

        Returns
        -------
        dict
            Dictionary with minimum 'max_tasks' and 'max_workers' during range.
        """

        min_tasks   = float('inf')
        min_workers = float('inf')
        seen_workers_limit = False

        for period in self.periods:
            ps, pe = period['start_date'], period['end_date']
            if ps < end and start < pe:  # half-open overlap
                min_tasks = min(min_tasks, period['max_concurrent_tasks'])
                worker_limit = period.get('max_concurrent_workers')
                if worker_limit is not None:
                    seen_workers_limit = True
                    min_workers = min(min_workers, worker_limit)

        return {
            'max_tasks': min_tasks if min_tasks != float('inf') else 0,
            'max_workers': (min_workers if (min_workers != float('inf') and seen_workers_limit) else None)
        }

    def get_capacity_in_cell(self, start: datetime, end: datetime,
                             starts_here: bool = True) -> Dict:
        """The scheduler's capacity of the location in a snapshot cell.

        Parameters
        ----------
        start, end : datetime
            The cell, ``[start, end)``.
        starts_here : bool, optional
            ``True`` (default) for the cell where work starts, ``False`` for
            a later cell of work already running.

        Returns
        -------
        dict
            ``{'max_tasks': int, 'max_workers': int or None}``.  Where work
            starts: closed (0 tasks, 0 workers) in a gap, else
            :meth:`get_capacity_in_range`.  With ``starts_here=False``:
            :meth:`get_capacity_in_range`, or no limit
            (:data:`NO_LIMIT_IN_GAP` tasks, unlimited workers) when the cell
            lies wholly inside a gap between two periods or after the last
            period.  See ``ResourceAvailability.get_availability_in_cell``.
        """
        if not starts_here:
            if _inside_gap(self.periods, start, end):
                return {'max_tasks': NO_LIMIT_IN_GAP, 'max_workers': None}
            return self.get_capacity_in_range(start, end)
        if not _start_covered(self.periods, start):
            return {'max_tasks': 0, 'max_workers': 0}
        return self.get_capacity_in_range(start, end)

    def capacity_on_grid(self, grid: List[datetime]) -> Tuple[List[int], List[Optional[int]]]:
        """Capacity of the location for each grid point.

        Parameters
        ----------
        grid : list of datetime
            Sorted, strictly increasing grid points; work starts in cell 0.

        Returns
        -------
        tuple of (list of int, list of int or None)
            ``(max_tasks, max_workers)``, one value per point:
            ``get_capacity_in_cell`` for the first cell and with
            ``starts_here=False`` for the later ones, and ``get_capacity_at``
            for the last point, as in
            ``ResourceAvailability.availability_on_grid``.  ``max_workers`` is
            ``None`` where no limit applies.
        """
        tasks = _cell_minimums(self.periods, 'max_concurrent_tasks', grid)
        workers = _cell_minimums(self.periods, 'max_concurrent_workers', grid, skip_none=True)
        last = self.get_capacity_at(grid[-1])
        if workers and not _start_covered(self.periods, grid[0]):
            workers[0] = 0                     # closed where work would start
        return (_seed_cells(self.periods, tasks, grid) + [last['max_tasks']],
                workers + [last['max_workers']])


    def is_accessible_at(self, timestamp: datetime) -> bool:
        """
        Check if location is accessible at a given time.

        Parameters
        ----------
        timestamp : datetime
            The time to query.

        Returns
        -------
        bool
            True if location allows at least one task at this time.
        """
        capacity = self.get_capacity_at(timestamp)
        return capacity['max_tasks'] > 0

    def get_periods_in_range(self, start: datetime, end: datetime) -> List[Dict]:
        """Get all periods that overlap with given time range."""
        return [p for p in self.periods if p['start_date'] < end and start < p['end_date']]

    def get_all_periods(self) -> List[Dict]:
        """Get all availability periods."""
        return self.periods.copy()

    def __repr__(self):
        return f"LocationAvailability('{self.location_id}', zone_type='{self.zone_type}', {len(self.periods)} periods)"


class ResourcePool:
    """
    Manages all resource availability throughout the outage.

    Central repository for querying workforce availability by skill type and time.

    Attributes
    ----------
    resources : dict
        Mapping of skill type to :class:`ResourceAvailability`.
    """

    def __init__(self):
        # {skill_type: ResourceAvailability}
        self.resources: Dict[str, ResourceAvailability] = {}

    @classmethod
    def from_json(cls, resources_list: List[Dict]):
        """
        Create ResourcePool from JSON data.

        Parameters
        ----------
        resources_list : list
            List of resource dictionaries from JSON.

        Returns
        -------
        ResourcePool
            Initialized resource pool.

        Examples
        --------
        >>> data = {
        ...     "resources": [
        ...         {
        ...             "skill_type": "MECHANIC",
        ...             "availability_periods": [
        ...                 {
        ...                     "start_date": "2025-03-15T00:00:00",
        ...                     "end_date": "2025-04-25T23:59:59",
        ...                     "available_count": 20
        ...                 }
        ...             ]
        ...         }
        ...     ]
        ... }
        >>> pool = ResourcePool.from_json(data["resources"])
        """
        pool = cls()
        for res_data in resources_list:
            skill = res_data['skill_type']
            resource_type = res_data.get('resource_type', 'renewable')
            dose_budget_per_worker = float(
                res_data.get('dose_budget_per_worker_mrem', 0.0)
            )
            periods = []
            for period in res_data['availability_periods']:
                periods.append({
                    'start_date': datetime.fromisoformat(period['start_date']),
                    'end_date': datetime.fromisoformat(period['end_date']),
                    'available_count': int(period['available_count']),
                    'reason': period.get('reason', '')
                })
            pool.resources[skill] = ResourceAvailability(
                skill, periods,
                resource_type=resource_type,
                dose_budget_per_worker_mrem=dose_budget_per_worker,
            )
        return pool

    def get_availability(self, skill_type: str, timestamp: datetime) -> int:
        """
        Get availability for a skill at a specific time.

        Parameters
        ----------
        skill_type : str
            The skill type to query.
        timestamp : datetime
            The time to query.

        Returns
        -------
        int
            Number of workers available (0 if skill not found or unavailable).
        """
        if skill_type not in self.resources:
            return 0
        return self.resources[skill_type].get_availability_at(timestamp)

    def get_availability_in_range(self, skill_type: str,
                                   start: datetime, end: datetime) -> int:
        """
        Get minimum availability for a skill within a time range.

        Parameters
        ----------
        skill_type : str
            The skill type to query.
        start : datetime
            Range start.
        end : datetime
            Range end.

        Returns
        -------
        int
            Minimum availability during the range.
        """
        if skill_type not in self.resources:
            return 0
        return self.resources[skill_type].get_availability_in_range(start, end)

    def get_availability_in_cell(self, skill_type: str, start: datetime, end: datetime,
                                 starts_here: bool = True) -> int:
        """
        The scheduler's availability of one crew in one snapshot cell.

        Parameters
        ----------
        skill_type : str
            The crew to query.
        start, end : datetime
            The cell, ``[start, end)``.
        starts_here : bool
            True for the cell where work would start (closed in a gap), False
            for a later cell (inside a gap it does not limit running work).

        Returns
        -------
        int
            Units available (see :meth:`ResourceAvailability.get_availability_in_cell`);
            0 for an unknown crew.
        """
        if skill_type not in self.resources:
            return 0
        return self.resources[skill_type].get_availability_in_cell(start, end, starts_here)

    def availability_upper_bound(self, skill_type: str, start: datetime) -> int:
        """
        Most crew any cell starting at ``start`` can have.

        Parameters
        ----------
        skill_type : str
            The crew to query.
        start : datetime
            Where the cell starts.

        Returns
        -------
        int
            Upper bound of :meth:`get_availability_in_cell` from ``start``
            (see :meth:`ResourceAvailability.availability_upper_bound`); 0 for
            an unknown crew.
        """
        if skill_type not in self.resources:
            return 0
        return self.resources[skill_type].availability_upper_bound(start)

    def availability_on_grid(self, skill_type: str, grid: List[datetime]) -> List[int]:
        """
        The scheduler's availability of one crew on a grid.

        Parameters
        ----------
        skill_type : str
            The crew to query.
        grid : list of datetime
            Sorted grid points; cell ``i`` is ``[grid[i], grid[i+1])`` and
            work starts in cell 0.

        Returns
        -------
        list of int
            One value per point (see :meth:`ResourceAvailability.availability_on_grid`);
            all 0 for an unknown crew.
        """
        if skill_type not in self.resources:
            return [0] * len(grid)
        return self.resources[skill_type].availability_on_grid(grid)

    def get_all_skills(self) -> List[str]:
        """Return a list of all skill types in the pool."""
        return list(self.resources.keys())

    def has_skill(self, skill_type: str) -> bool:
        """Return True if a skill type exists in the pool."""
        return skill_type in self.resources

    def update_skill_from_hour(self, skill_type: str, outage_start: datetime,
                               from_hour: float, new_count: int,
                               until_hour: float = None) -> None:
        """
        Update availability for one skill from from_hour forward.

        Delegates to ResourceAvailability.update_from_hour.  No-op (with
        warning) if skill_type is not registered in the pool.

        Parameters
        ----------
        skill_type : str
            Skill to update.
        outage_start : datetime
            Outage start datetime.
        from_hour : float
            Hours from outage start where the change takes effect.
        new_count : int
            New absolute count (≥ 0).
        until_hour : float, optional
            End of the update window. None = permanent.
        """
        import logging as _logging
        if skill_type not in self.resources:
            _logging.getLogger(__name__).warning(
                "update_skill_from_hour: skill '%s' not found in pool", skill_type
            )
            return
        self.resources[skill_type].update_from_hour(outage_start, from_hour,
                                                     new_count, until_hour)

    def snapshot(self) -> dict:
        """Return {skill_type: periods_snapshot} for rollback."""
        return {s: ra.snapshot() for s, ra in self.resources.items()}

    def restore(self, saved: dict) -> None:
        """Restore all skills from a previously taken snapshot."""
        for s, periods in saved.items():
            if s in self.resources:
                self.resources[s].restore(periods)

    def get_consumable_skills(self) -> List[str]:
        """
        Return skill types whose resource_type is 'consumable'.

        Returns
        -------
        list
            Skill type strings for consumable resources.
        """
        return [
            skill for skill, ra in self.resources.items()
            if ra.resource_type == 'consumable'
        ]

    def build_dose_trackers(self) -> Dict[str, 'DoseBudgetTracker']:
        """
        Build a DoseBudgetTracker for each consumable resource.

        The total pool budget is:
            dose_budget_per_worker_mrem × peak available_count

        Returns
        -------
        dict
            {skill_type: DoseBudgetTracker} — empty if no consumable resources.
        """
        trackers = {}
        for skill in self.get_consumable_skills():
            ra = self.resources[skill]
            peak = ra.get_max_availability()
            total_budget = ra.dose_budget_per_worker_mrem * peak
            trackers[skill] = DoseBudgetTracker(skill, total_budget)
        return trackers

    def __repr__(self):
        return f"ResourcePool({len(self.resources)} skill types)"


class EquipmentPool:
    """
    Manages all equipment availability throughout the outage.

    Central repository for querying equipment availability by ID and time.

    Attributes
    ----------
    equipment : dict
        Mapping of equipment ID to :class:`EquipmentAvailability`.
    """

    def __init__(self):
        # {equipment_id: EquipmentAvailability}
        self.equipment: Dict[str, EquipmentAvailability] = {}

    @classmethod
    def from_json(cls, equipment_list: List[Dict]):
        """
        Create EquipmentPool from JSON data.

        Parameters
        ----------
        equipment_list : list
            List of equipment dictionaries from JSON.

        Returns
        -------
        EquipmentPool
            Initialized equipment pool.
        """
        pool = cls()
        for eq_data in equipment_list:
            eq_id = eq_data['equipment_id']
            description = eq_data['description']
            periods = []
            for period in eq_data['availability_periods']:
                periods.append({
                    'start_date': datetime.fromisoformat(period['start_date']),
                    'end_date': datetime.fromisoformat(period['end_date']),
                    'quantity_available': int(period['quantity_available']),
                    'reason': period.get('reason', '')
                })
            zone_id = eq_data.get('zone_id')  # None when absent — unconstrained
            pool.equipment[eq_id] = EquipmentAvailability(eq_id, description, periods,
                                                          zone_id=zone_id)
        return pool

    def get_availability(self, equipment_id: str, timestamp: datetime) -> int:
        """
        Get availability for equipment at a specific time.

        Parameters
        ----------
        equipment_id : str
            The equipment ID to query.
        timestamp : datetime
            The time to query.

        Returns
        -------
        int
            Number of units available (0 if not found or unavailable).
        """
        if equipment_id not in self.equipment:
            return 0
        return self.equipment[equipment_id].get_availability_at(timestamp)

    def get_availability_in_range(self, equipment_id: str,
                                   start: datetime, end: datetime) -> int:
        """
        Get minimum availability for equipment within a time range.

        Parameters
        ----------
        equipment_id : str
            The equipment ID to query.
        start : datetime
            Range start.
        end : datetime
            Range end.

        Returns
        -------
        int
            Minimum availability during the range.
        """
        if equipment_id not in self.equipment:
            return 0
        return self.equipment[equipment_id].get_availability_in_range(start, end)

    def get_availability_in_cell(self, equipment_id: str, start: datetime, end: datetime,
                                 starts_here: bool = True) -> int:
        """
        The scheduler's availability of one piece of equipment in one snapshot cell.

        Parameters
        ----------
        equipment_id : str
            The piece of equipment to query.
        start, end : datetime
            The cell, ``[start, end)``.
        starts_here : bool
            True for the cell where work would start (closed in a gap), False
            for a later cell (inside a gap it does not limit running work).

        Returns
        -------
        int
            Units available (see :meth:`EquipmentAvailability.get_availability_in_cell`);
            0 for an unknown piece of equipment.
        """
        if equipment_id not in self.equipment:
            return 0
        return self.equipment[equipment_id].get_availability_in_cell(start, end, starts_here)

    def availability_on_grid(self, equipment_id: str, grid: List[datetime]) -> List[int]:
        """
        The scheduler's availability of one piece of equipment on a grid.

        Parameters
        ----------
        equipment_id : str
            The piece of equipment to query.
        grid : list of datetime
            Sorted grid points; cell ``i`` is ``[grid[i], grid[i+1])`` and
            work starts in cell 0.

        Returns
        -------
        list of int
            One value per point (see :meth:`EquipmentAvailability.availability_on_grid`);
            all 0 for an unknown piece of equipment.
        """
        if equipment_id not in self.equipment:
            return [0] * len(grid)
        return self.equipment[equipment_id].availability_on_grid(grid)

    def get_all_equipment_ids(self) -> List[str]:
        """Return a list of all equipment IDs in the pool."""
        return list(self.equipment.keys())

    def has_equipment(self, equipment_id: str) -> bool:
        """Return True if equipment exists in the pool."""
        return equipment_id in self.equipment

    def update_equipment_from_hour(self, equipment_id: str, outage_start: datetime,
                                   from_hour: float, new_quantity: int,
                                   until_hour: float = None) -> None:
        """
        Update quantity for one equipment item from from_hour forward.

        Delegates to EquipmentAvailability.update_from_hour.  No-op (with
        warning) if equipment_id is not registered in the pool.

        Parameters
        ----------
        equipment_id : str
            Equipment to update.
        outage_start : datetime
            Outage start datetime.
        from_hour : float
            Hours from outage start where the change takes effect.
        new_quantity : int
            New absolute quantity (≥ 0).
        until_hour : float, optional
            End of the update window. None = permanent.
        """
        import logging as _logging
        if equipment_id not in self.equipment:
            _logging.getLogger(__name__).warning(
                "update_equipment_from_hour: equipment '%s' not found in pool", equipment_id
            )
            return
        self.equipment[equipment_id].update_from_hour(outage_start, from_hour,
                                                       new_quantity, until_hour)

    def snapshot(self) -> dict:
        """Return {equipment_id: periods_snapshot} for rollback."""
        return {eq_id: ea.snapshot() for eq_id, ea in self.equipment.items()}

    def restore(self, saved: dict) -> None:
        """Restore all equipment from a previously taken snapshot."""
        for eq_id, periods in saved.items():
            if eq_id in self.equipment:
                self.equipment[eq_id].restore(periods)

    def get_description(self, equipment_id: str) -> Optional[str]:
        """
        Get description for equipment.

        Parameters
        ----------
        equipment_id : str
            The equipment ID.

        Returns
        -------
        str or None
            Equipment description, or None if not found.
        """
        if equipment_id not in self.equipment:
            return None
        return self.equipment[equipment_id].description

    def get_zone_id(self, equipment_id: str) -> Optional[str]:
        """
        Return the zone this equipment is assigned to, or None if unconstrained.

        Parameters
        ----------
        equipment_id : str
            The equipment ID.

        Returns
        -------
        str or None
            zone_id if the equipment is zone-locked, else None.
        """
        if equipment_id not in self.equipment:
            return None
        return self.equipment[equipment_id].zone_id

    def __repr__(self):
        return f"EquipmentPool({len(self.equipment)} equipment types)"


class LocationPool:
    """
    Manages all location availability throughout the outage.

    Central repository for querying location capacity by ID and time.

    Attributes
    ----------
    locations : dict
        Mapping of location ID to :class:`LocationAvailability`.
    """

    def __init__(self):
        # {location_id: LocationAvailability}
        self.locations: Dict[str, LocationAvailability] = {}

    @classmethod
    def from_json(cls, locations_list: List[Dict]):
        """
        Create LocationPool from JSON data.

        Parameters
        ----------
        locations_list : list
            List of location dictionaries from JSON.

        Returns
        -------
        LocationPool
            Initialized location pool.
        """
        pool = cls()
        for loc_data in locations_list:
            loc_id = loc_data['location_id']
            description = loc_data['description']
            is_confined = loc_data.get('is_confined_space', False)
            zone_type = loc_data.get('zone_type', 'physical')
            periods = []
            for period in loc_data['availability_periods']:
                raw_workers = period.get('max_concurrent_workers')
                periods.append({
                    'start_date': datetime.fromisoformat(period['start_date']),
                    'end_date': datetime.fromisoformat(period['end_date']),
                    'max_concurrent_tasks': int(period['max_concurrent_tasks']),
                    'max_concurrent_workers': (int(raw_workers)
                                               if raw_workers is not None else None),
                    'reason': period.get('reason', '')
                })
            pool.locations[loc_id] = LocationAvailability(
                loc_id, description, periods, is_confined, zone_type
            )
        return pool

    def get_capacity(self, location_id: str, timestamp: datetime) -> Dict:
        """
        Get capacity constraints for a location at a specific time.

        Parameters
        ----------
        location_id : str
            The location ID to query.
        timestamp : datetime
            The time to query.

        Returns
        -------
        dict
            Dictionary with 'max_tasks' and 'max_workers' keys.  Returns
            {max_tasks: 0, max_workers: 0} if not found.
        """
        if location_id not in self.locations:
            return {'max_tasks': 0, 'max_workers': 0}
        return self.locations[location_id].get_capacity_at(timestamp)

    def get_capacity_in_range(self, location_id: str,
                              start: datetime, end: datetime) -> Dict:
        """
        Get minimum capacity for a location within a time range.

        Parameters
        ----------
        location_id : str
            The location ID to query.
        start : datetime
            Range start.
        end : datetime
            Range end.

        Returns
        -------
        dict
            Dictionary with minimum 'max_tasks' and 'max_workers'.
        """
        if location_id not in self.locations:
            return {'max_tasks': 0, 'max_workers': None}
        return self.locations[location_id].get_capacity_in_range(start, end)

    def get_capacity_in_cell(self, location_id: str, start: datetime, end: datetime,
                             starts_here: bool = True) -> Dict:
        """
        The scheduler's capacity of one location in one snapshot cell.

        Parameters
        ----------
        location_id : str
            The location to query.
        start, end : datetime
            The cell, ``[start, end)``.
        starts_here : bool
            True for the cell where work would start, False for a later cell.

        Returns
        -------
        dict
            ``{'max_tasks': int, 'max_workers': int or None}`` (see
            :meth:`LocationAvailability.get_capacity_in_cell`); for an unknown
            location ``max_tasks`` is 0 (closed) and ``max_workers`` None.
        """
        if location_id not in self.locations:
            return {'max_tasks': 0, 'max_workers': None}
        return self.locations[location_id].get_capacity_in_cell(start, end, starts_here)

    def capacity_on_grid(self, location_id: str, grid: List[datetime]):
        """
        The scheduler's capacity of one location on a grid.

        Parameters
        ----------
        location_id : str
            The location to query.
        grid : list of datetime
            Sorted grid points; cell ``i`` is ``[grid[i], grid[i+1])``.

        Returns
        -------
        tuple of (list of int, list of int or None)
            ``(max_tasks, max_workers)``, one value per point (see
            :meth:`LocationAvailability.capacity_on_grid`).  For an unknown
            location each cell is as :meth:`get_capacity_in_cell` gives it
            (closed, no worker limit) and the last point as
            :meth:`get_capacity` (0, 0).
        """
        if location_id not in self.locations:
            return [0] * len(grid), [None] * (len(grid) - 1) + [0]
        return self.locations[location_id].capacity_on_grid(grid)

    def is_accessible_at(self, location_id: str, timestamp: datetime) -> bool:
        """
        Check if location is accessible at a given time.

        Parameters
        ----------
        location_id : str
            The location ID to query.
        timestamp : datetime
            The time to query.

        Returns
        -------
        bool
            True if location allows at least one task at this time.
        """
        if location_id not in self.locations:
            return False
        return self.locations[location_id].is_accessible_at(timestamp)

    def get_all_location_ids(self) -> List[str]:
        """Return a list of all location IDs in the pool."""
        return list(self.locations.keys())

    def has_location(self, location_id: str) -> bool:
        """Return True if a location exists in the pool."""
        return location_id in self.locations

    def is_confined_space(self, location_id: str) -> bool:
        """Return True if a location is a confined space, False otherwise."""
        if location_id not in self.locations:
            return False
        return self.locations[location_id].is_confined_space

    def get_zone_type(self, location_id: str) -> str:
        """
        Return the zone_type for a location ('physical' or 'permit').

        Parameters
        ----------
        location_id : str
            The location ID to query.

        Returns
        -------
        str
            zone_type string, or 'physical' if not found.
        """
        if location_id not in self.locations:
            return 'physical'
        return self.locations[location_id].zone_type

    def __repr__(self):
        return f"LocationPool({len(self.locations)} locations)"


class ConsumablePool:
    """
    Tracks named consumable items whose inventory is permanently depleted
    when an activity starts (deduct-on-start contract).

    Unlike ResourcePool / EquipmentPool, there is no time-varying capacity
    grid: a scalar ``remaining[item_id]`` is maintained.  Optional mid-outage
    restock deliveries are expressed as a sorted list of
    ``(delivery_hour, quantity)`` pairs per item and applied lazily when the
    scheduler advances past a delivery hour.

    This generalises the ``DoseBudgetTracker`` pattern to arbitrary named
    items (nitrogen cylinders, anti-contamination suits, specialty seals, etc.).
    Dose tracking remains as a dedicated ``DoseBudgetTracker`` — ConsumablePool
    covers non-radiological consumables.

    Attributes
    ----------
    items : dict
        Mapping of item_id to total quantity.
    remaining : dict
        Mapping of item_id to current remaining quantity.
    description : dict
        Mapping of item_id to human-readable description.
    restocks : dict
        Mapping of item_id to a sorted list of ``(delivery_hour, quantity)`` pairs.
    """

    def __init__(self):
        self.items: Dict[str, float] = {}               # item_id -> total_quantity
        self.remaining: Dict[str, float] = {}           # item_id -> current_remaining
        self.description: Dict[str, str] = {}           # item_id -> human description
        # restocks[item_id] = sorted list of (delivery_hour, qty)
        self.restocks: Dict[str, List[Tuple[float, float]]] = {}
        # cursor: highest delivery_hour already applied, per item
        self._restock_cursor: Dict[str, float] = {}

    @classmethod
    def from_json(cls, consumables_list: List[Dict]) -> 'ConsumablePool':
        """
        Create ConsumablePool from the ``"consumables"`` JSON array.

        Parameters
        ----------
        consumables_list : list
            List of dicts with keys:

            - ``item_id`` (str)
            - ``description`` (str)
            - ``total_quantity`` (float)
            - ``restocks`` (list, optional): [{delivery_hour, quantity}, ...]

        Returns
        -------
        ConsumablePool
            Pool with all items loaded.
        """
        pool = cls()
        for entry in consumables_list:
            item_id = entry['item_id']
            qty = float(entry['total_quantity'])
            pool.items[item_id] = qty
            pool.remaining[item_id] = qty
            pool.description[item_id] = entry.get('description', item_id)
            pool._restock_cursor[item_id] = -1.0  # nothing applied yet
            raw_restocks = entry.get('restocks', [])
            pool.restocks[item_id] = sorted(
                [(float(r['delivery_hour']), float(r['quantity'])) for r in raw_restocks],
                key=lambda x: x[0],
            )
        return pool

    # ------------------------------------------------------------------
    # Query / consume
    # ------------------------------------------------------------------

    def has_item(self, item_id: str) -> bool:
        """Return True if item_id is registered in this pool."""
        return item_id in self.items

    def get_all_item_ids(self) -> List[str]:
        """Return all registered item IDs."""
        return list(self.items.keys())

    def get_remaining(self, item_id: str) -> float:
        """Return current remaining quantity for item_id (0.0 if unknown)."""
        return self.remaining.get(item_id, 0.0)

    def fits(self, item_id: str, qty: float, at_hour: float = None) -> bool:
        """
        Return True if ``qty`` units of ``item_id`` are available.

        Parameters
        ----------
        item_id : str
            Consumable identifier.
        qty : float
            Quantity needed.
        at_hour : float, optional
            Outage-offset hour at which the check is made.  If supplied,
            pending restock deliveries up to this hour are applied before
            the comparison.

        Returns
        -------
        bool
            True when the pool has sufficient remaining inventory, or when
            ``item_id`` is not registered (permissive default — unknown items
            are not constrained).
        """
        if item_id not in self.items:
            return True     # unknown item: not constrained
        if at_hour is not None:
            self.apply_restocks_up_to(at_hour)
        return self.remaining[item_id] >= qty

    def consume(self, item_id: str, qty: float) -> None:
        """
        Permanently deduct ``qty`` units of ``item_id``.

        Silently ignores unknown item IDs so that callers need not pre-check.
        Remaining is floored at 0 — it will never go negative.

        Parameters
        ----------
        item_id : str
            Consumable identifier.
        qty : float
            Quantity to deduct.
        """
        if item_id in self.remaining:
            self.remaining[item_id] = max(0.0, self.remaining[item_id] - qty)

    # ------------------------------------------------------------------
    # Restock management
    # ------------------------------------------------------------------

    def apply_restocks_up_to(self, hour: float) -> None:
        """
        Apply all pending restock deliveries with ``delivery_hour <= hour``.

        Idempotent: calling twice with the same hour applies each delivery
        at most once (tracked via ``_restock_cursor``).

        Parameters
        ----------
        hour : float
            Outage-offset hour up to which deliveries are applied.
        """
        for item_id, deliveries in self.restocks.items():
            cursor = self._restock_cursor.get(item_id, -1.0)
            for delivery_hour, qty in deliveries:
                if delivery_hour <= hour and delivery_hour > cursor:
                    self.remaining[item_id] = self.remaining.get(item_id, 0.0) + qty
                    cursor = delivery_hour
            self._restock_cursor[item_id] = max(cursor,
                                                self._restock_cursor.get(item_id, -1.0))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """
        Restore all remaining quantities to their initial totals and reset
        the restock cursor.  Called at the start of each scheduling run and
        at the top of ``_partial_reset`` before replaying frozen activities.
        """
        for item_id, total in self.items.items():
            self.remaining[item_id] = total
            self._restock_cursor[item_id] = -1.0

    def __repr__(self):
        parts = [f"{k}: {self.remaining[k]:.1f}/{self.items[k]:.1f}"
                 for k in self.items]
        return f"ConsumablePool({{{', '.join(parts)}}})"


class SystemStatePool:
    """
    Tracks mutual-exclusion-by-state constraints for shared plant systems.

    A shared plant system (valve, pump, circuit breaker, temporary power drop,
    compressed air manifold, etc.) can be held by multiple concurrent activities
    **only if they all require the same state**.  Any activity requiring a
    different state is blocked until all holders of the current state complete.

    This is a shared-state lock (analogous to a read-write lock where all
    "readers" must be in the same mode):

    * ``fits('VALVE_V1', 'CLOSED')`` — True when V1 is free *or* already held
      in state ``'CLOSED'``; False when V1 is held in any other state.
    * Multiple concurrent activities requiring the same state all succeed
      (reference count > 1 for that state).
    * ``release`` decrements the count; the system becomes free when it
      reaches zero.

    Scheduling contract
    -------------------
    * ``_fits_with_tentative`` — check feasibility (read-only)
    * ``_apply_tentative``    — ``acquire()`` when a candidate is committed
      during the greedy selection loop; this ensures later candidates in the
      same time-step see the lock.
    * ``_update_ongoing_list`` — ``release()`` when an activity completes.
    * ``reset()``              — called at the start of each scheduling run
      and at the top of ``_partial_reset`` before re-acquiring for
      in-progress activities.

    Relationship to EquipmentPool / UtilityConnections
    ---------------------------------------------------
    For utility connections (power drops, compressed air manifolds), two
    orthogonal constraints apply:

    * **Count** — how many ports / units are physically available
      → modelled by ``EquipmentPool``
    * **Isolation state** — whether the connection must be ENERGIZED,
      DE-ENERGIZED, PRESSURIZED, DRAINED, etc.
      → modelled by ``SystemStatePool``

    A task that uses a power drop needs both a port (EquipmentPool) and
    the correct isolation state (SystemStatePool).

    Attributes
    ----------
    systems : dict
        Mapping of system_id to ``{'description': str, 'valid_states': [str]}``.
    """

    def __init__(self):
        # {system_id: {'description': str, 'valid_states': [str]}}
        self.systems: Dict[str, Dict] = {}
        # Reference counts: {system_id: {state: int}}
        # Absent key means the system is free (no holders).
        self._held: Dict[str, Dict[str, int]] = {}

    @classmethod
    def from_json(cls, plant_systems_list: List[Dict]) -> 'SystemStatePool':
        """
        Create SystemStatePool from the ``"plant_systems"`` JSON array.

        Parameters
        ----------
        plant_systems_list : list
            List of dicts with keys:

            - ``system_id``   (str)
            - ``description`` (str)
            - ``valid_states`` (list of str, optional but recommended)

        Returns
        -------
        SystemStatePool
            Pool with all systems registered.
        """
        pool = cls()
        for entry in plant_systems_list:
            sid = entry['system_id']
            pool.systems[sid] = {
                'description':  entry.get('description', sid),
                'valid_states': list(entry.get('valid_states', [])),
            }
        return pool

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def has_system(self, system_id: str) -> bool:
        """Return True if system_id is registered in this pool."""
        return system_id in self.systems

    def get_all_system_ids(self) -> List[str]:
        """Return all registered system IDs."""
        return list(self.systems.keys())

    def get_held_state(self, system_id: str) -> Optional[str]:
        """
        Return the state currently held for system_id, or None if free.

        If multiple activities hold the same state the value is still that
        single state (all holders agree by invariant).

        Parameters
        ----------
        system_id : str
            Plant system identifier.

        Returns
        -------
        str or None
            The held state, or None when the system is free.
        """
        states = self._held.get(system_id, {})
        if not states:
            return None
        # By invariant only one state can be non-zero at a time.
        return next(iter(states))

    def fits(self, system_id: str, required_state: str) -> bool:
        """
        Return True if the candidate activity can start at the current time.

        Parameters
        ----------
        system_id : str
            Plant system identifier.
        required_state : str
            State the activity needs.

        Returns
        -------
        bool
            True when the system is free **or** already held in
            ``required_state`` (compatible shared lock).
            False when a different state is currently held.
            True (permissive) when ``system_id`` is not registered — unknown
            systems impose no constraint.
        """
        if system_id not in self.systems:
            return True     # unknown system: not constrained
        states = self._held.get(system_id, {})
        if not states:
            return True     # free — any state is allowed
        return required_state in states   # same state → compatible

    # ------------------------------------------------------------------
    # Acquire / release
    # ------------------------------------------------------------------

    def acquire(self, system_id: str, required_state: str) -> None:
        """
        Increment the reference count for ``(system_id, required_state)``.

        Called in ``_apply_tentative`` when a candidate activity is
        committed during the greedy selection loop.

        Parameters
        ----------
        system_id : str
            Plant system identifier.
        required_state : str
            State being held by the starting activity.
        """
        if system_id not in self._held:
            self._held[system_id] = {}
        self._held[system_id][required_state] = (
            self._held[system_id].get(required_state, 0) + 1
        )

    def release(self, system_id: str, required_state: str) -> None:
        """
        Decrement the reference count for ``(system_id, required_state)``.

        Removes the entry when the count reaches zero so the system
        becomes free again.

        Called in ``_update_ongoing_list`` when an activity completes.

        Parameters
        ----------
        system_id : str
            Plant system identifier.
        required_state : str
            State being released by the finishing activity.
        """
        if system_id not in self._held:
            return
        if required_state not in self._held[system_id]:
            return
        self._held[system_id][required_state] -= 1
        if self._held[system_id][required_state] <= 0:
            del self._held[system_id][required_state]
        if not self._held[system_id]:
            del self._held[system_id]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """
        Clear all held-state reference counts.

        Called at the start of each scheduling run and at the top of
        ``_partial_reset`` before re-acquiring for in-progress activities.
        """
        self._held.clear()

    def __repr__(self):
        held_str = ', '.join(
            f"{sid}={list(states.keys())}"
            for sid, states in self._held.items()
        ) or 'all free'
        return f"SystemStatePool({len(self.systems)} systems | {held_str})"


"""
#!/usr/bin/env python3
from availability_classes import load_outage_data
from datetime import datetime, timedelta

# Load data
print("Loading outage data...")
outage = load_outage_data('example_30.json')

# Print summary
outage.print_summary()

# Validate
is_valid, errors = outage.validate_data_consistency()
if not is_valid:
    print("\n⚠ Data validation errors:")
    for error in errors:
        print(f"  - {error}")
    exit(1)

print("\n✓ Data validation passed\n")

# Example: Check if we can schedule task T003 on March 18
task = outage.get_task_by_id('T003')
start_time = datetime(2025, 3, 18, 8, 0, 0)
end_time = start_time + timedelta(hours=task['duration'])

print(f"Checking if task {task['task_id']} can be scheduled at {start_time}:")
print(f"  Description: {task['description']}")
print(f"  Duration: {task['duration']} hours")

# Check resources
print("\n  Resource availability:")
for res_req in task['required_resources']:
    skill = res_req['skill_type']
    needed = res_req['crew_count']
    available = outage.crew_pool.get_availability_in_range(
        skill, start_time, end_time
    )
    status = "✓" if available >= needed else "✗"
    print(f"    {status} {skill}: need {needed}, have {available}")

# Check equipment
print("\n  Equipment availability:")
for eq_req in task['required_equipment']:
    eq_id = eq_req['equipment_id']
    needed = eq_req['quantity_needed']
    available = outage.equipment_pool.get_availability_in_range(
        eq_id, start_time, end_time
    )
    status = "✓" if available >= needed else "✗"
    desc = outage.equipment_pool.get_description(eq_id)
    print(f"    {status} {eq_id}: need {needed}, have {available} ({desc})")

# Check location
if task['location_id']:
    print("\n  Location availability:")
    loc_id = task['location_id']
    capacity = outage.location_pool.get_capacity_in_range(
        loc_id, start_time, end_time
    )
    accessible = capacity['max_tasks'] > 0
    status = "✓" if accessible else "✗"
    print(f"    {status} {loc_id}: max {capacity['max_tasks']} tasks, "
          f"{capacity['max_workers']} workers")
"""