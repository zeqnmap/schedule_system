"""Predictable CP-SAT schedule generator.

The generator never invents academic hours. Every planned row consumes one
hour from a course plan; a pair is two consecutive rows. Curator hours,
teacher collisions, group collisions and room collisions are hard rules.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from os import getenv
from threading import Event, Lock
from typing import Callable, List
from datetime import date, timedelta

from ortools.sat.python import cp_model
from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import Session

from . import models, schemas
from .course_hours import group_plan_hours, supports_automatic_hours, teacher_plan_allocations, unassigned_plan_hours
from .data_access import PlanAssignments, in_academic_year, in_academic_years, plan_scope, schedule_entries_for_plans


CANCELLED_GENERATION = "Генерация отменена. Расписание и настройки групп не изменены."


class GenerationControl:
    def __init__(self):
        self.cancelled = Event()
        self._lock = Lock()
        self._finished = False

    def request_cancel(self) -> bool:
        with self._lock:
            if self._finished:
                return False
            self.cancelled.set()
            return True

    def commit(self, db: Session) -> bool:
        with self._lock:
            if self.cancelled.is_set():
                return False
            db.commit()
            self._finished = True
            return True

    def finish(self) -> bool:
        with self._lock:
            self._finished = True
            return self.cancelled.is_set()


def daily_policy_value(name, default, minimum, maximum):
    value = int(getenv(name, "") or default)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


DAY_COUNT = 6
SLOTS_PER_DAY = 12
MAX_LESSONS_PER_DAY = daily_policy_value("ELUNAVI_MAX_DAILY_LESSONS", 9, 1, SLOTS_PER_DAY)
MIN_LESSONS_ON_STARTED_DAY = daily_policy_value(
    "ELUNAVI_MIN_DAILY_LESSONS", min(4, MAX_LESSONS_PER_DAY), 1, MAX_LESSONS_PER_DAY,
)
PREFERRED_DAILY_MAX = daily_policy_value(
    "ELUNAVI_PREFERRED_DAILY_LESSONS", min(max(6, MIN_LESSONS_ON_STARTED_DAY), MAX_LESSONS_PER_DAY),
    MIN_LESSONS_ON_STARTED_DAY, MAX_LESSONS_PER_DAY,
)
MAX_PAIRS_PER_DAY = MAX_LESSONS_PER_DAY // 2
GENERATED_SLOTS_PER_DAY = max(1, MAX_LESSONS_PER_DAY - MAX_LESSONS_PER_DAY % 2)
TEACHING_DAY_WEIGHT = 1_000_000_000
WEEKLY_HOUR_WEIGHT = 100_000_000
PAIR_OVERTIME_LIMIT = 2
OVERTIME_HOUR_COST = 60_000_000
SECOND_OVERTIME_HOUR_COST = 100_000_000
DAILY_DEVIATION_WEIGHT = 5_000_000
# This is deliberately below the value of one scheduled lesson, but far above
# the secondary subject preferences.  It makes the first available lesson the
# deterministic choice whenever moving it earlier does not create a conflict.
EARLY_SLOT_WEIGHT = 10_000
LESSON_MODES = {"auto", "lessons", "pairs", "pair_and_lesson"}
DEFAULT_LESSON_MODE = getenv("ELUNAVI_DEFAULT_LESSON_MODE", "") or "auto"
if DEFAULT_LESSON_MODE not in LESSON_MODES:
    raise ValueError("Invalid ELUNAVI_DEFAULT_LESSON_MODE")



def get_teacher_working_days(teacher) -> set[int]:
    raw_days = getattr(teacher, "working_days", None) or "1,2,3,4,5"
    result = set()
    for value in str(raw_days).split(","):
        try:
            day = int(value.strip())
        except (TypeError, ValueError):
            continue
        if 1 <= day <= DAY_COUNT:
            result.add(day)
    return result


def get_teacher_vacation_weeks(teacher) -> set[int]:
    result = set()
    for value in str(getattr(teacher, "vacation_weeks", "") or "").split(","):
        try:
            week = int(value.strip())
        except (TypeError, ValueError):
            continue
        if week > 0:
            result.add(week)
    return result


def calendar_date_for_slot(year, week: int, day: int) -> date:
    """Return the real calendar date for a Monday-first timetable column."""
    monday = year.start_date - timedelta(days=year.start_date.isoweekday() - 1)
    return monday + timedelta(days=(week - 1) * 7 + day)


def term_calendar_weeks(year, term, date_range=None):
    monday = calendar_date_for_slot(year, 1, 0)
    start, end = term.start_date, term.end_date
    if date_range:
        start, end = max(start, date_range[0]), min(end, date_range[1])
    return range((start - monday).days // 7 + 1, (end - monday).days // 7 + 2)


class SubjectDemand:
    def __init__(self, plan, weekly_limit: int | None, mode: str, remaining: int, *, required: bool = False):
        self.plan = plan
        self.id = plan.id
        self.group_id = plan.group_id
        self.weekly_limit = weekly_limit
        self.mode = mode if mode in LESSON_MODES else "auto"
        self.remaining = max(0, int(remaining))
        self.required = required

    @property
    def scheduled_total(self) -> int:
        return group_plan_hours(self.plan)

    @property
    def teacher_ids(self) -> List[int]:
        return list({item for item in (self.plan.teacher_id, self.plan.teacher2_id) if item})


def find_rule_for_plan(plan, group, rules, term_number=None):
    matches = [
        rule for rule in rules
        if rule.is_active and rule.is_required
        and rule.subject_name.strip().casefold() == plan.subject_name.strip().casefold()
        and (rule.term_number is None or rule.term_number == term_number)
        and ((rule.group_id is not None and rule.group_id == group.id)
             or (rule.group_id is None and rule.course == group.course))
    ]
    return max(matches, key=lambda rule: (rule.group_id is not None, rule.term_number is not None), default=None)


def plan_weekly_limit(plan) -> int | None:
    limit = plan.max_weekly_hours
    return limit if limit and limit > 0 else None


def consumed_hours_by_plan(db: Session, term_ids):
    # Include manual-only plans when resolving old lessons in these terms.
    plans = db.query(models.CoursePlan).filter(models.CoursePlan.term_id.in_(term_ids)).all()
    assignments = PlanAssignments(plans)
    rows = schedule_entries_for_plans(db, plans)
    plan_id = models.ScheduleEntry.plan_id
    explicit = rows.with_entities(plan_id, func.count()).filter(plan_id.is_not(None)).group_by(plan_id)
    consumed = Counter(dict(explicit.all()))
    for entry in rows.filter(plan_id.is_(None)).yield_per(500):
        plan = assignments.for_entry(entry)
        if plan is not None:
            consumed[plan.id] += 1
    return consumed


def build_subject_demands(db, groups, course_plans, rules, week, terms_by_group, archived=None):
    if archived is None:
        archived = {
            item.group_id for item in db.query(models.ArchivedWeek).filter_by(
                week_number=week, is_archived=True
            ).all()
        }
    consumed = consumed_hours_by_plan(db, {term.id for term in terms_by_group.values()})
    groups_by_id = {group.id: group for group in groups if group.id not in archived}
    demands = []
    for plan in course_plans:
        if not plan.auto_schedule or not supports_automatic_hours(plan):
            continue
        group = groups_by_id.get(plan.group_id)
        term = terms_by_group.get(plan.group_id)
        if not group or not term or plan.term_id != term.id:
            continue
        rule = find_rule_for_plan(plan, group, rules, term.term_number)
        limit = plan_weekly_limit(plan)
        if rule:
            limit = min(limit, rule.weekly_hours) if limit is not None else rule.weekly_hours
        used = consumed[plan.id]
        remaining = max(0, group_plan_hours(plan) - used)
        if remaining:
            demands.append(SubjectDemand(
                plan, limit, rule.lesson_mode if rule else DEFAULT_LESSON_MODE, remaining, required=rule is not None,
            ))
    return demands


def mode_limits(demand, remaining):
    if demand.mode == "lessons":
        return 0, remaining
    if demand.mode == "pair_and_lesson":
        return min(1, remaining // 2), min(1, remaining)
    return remaining // 2, 0


def validate_rules(groups, terms, course_plans, rules):
    errors = []
    for rule in rules:
        if not rule.is_active or not rule.is_required:
            continue
        if rule.lesson_mode not in LESSON_MODES:
            errors.append(f"Правило '{rule.subject_name}': неизвестный режим занятий.")
            continue
        selected = [
            group for group in groups
            if (rule.group_id is not None and rule.group_id == group.id)
            or (rule.group_id is None and rule.course == group.course)
        ]
        if not selected:
            errors.append(f"Правило '{rule.subject_name}' не применимо: группы не найдены.")
        if rule.weekly_hours < 1:
            errors.append(f"Правило '{rule.subject_name}': недельная нагрузка должна быть положительной.")
        for group in selected:
            group_terms = [term for term in terms if term.group_id == group.id and (rule.term_number is None or term.term_number == rule.term_number)]
            for term in group_terms:
                plans = [
                    plan for plan in course_plans
                    if plan.group_id == group.id and plan.term_id == term.id
                    and plan.subject_name.strip().casefold() == rule.subject_name.strip().casefold()
                ]
                if plans and len(plans) != 1:
                    errors.append(f"Гр. {group.number}, {term.name}: для правила '{rule.subject_name}' нужен ровно один учебный план.")
    return errors


def make_model(db, week, groups, teachers, rooms, demands, course_plans, strict_load, terms_by_group, supplement=False, date_range=None):
    group_demands = {group.id: [item for item in demands if item.group_id == group.id] for group in groups}
    days_by_group = {}
    for group in groups:
        # Saturday is an explicit group setting. Never add it automatically
        # because the requested weekly load is large.
        days_by_group[group.id] = 6 if bool(group.has_saturday) else 5
    room_by_teacher = {
        teacher.id: next((room.name for room in rooms if room.id == teacher.room_id), None)
        for teacher in teachers
    }
    year_ids = {terms_by_group[group.id].academic_year_id for group in groups}
    years = {
        year.id: year for year in db.query(models.AcademicYear).filter(models.AcademicYear.id.in_(year_ids))
    }
    year_by_group = {group.id: years[terms_by_group[group.id].academic_year_id] for group in groups}
    curator_hours = db.query(models.CuratorHour).filter_by(is_active=True).all()
    # Reserve recurring hours even for groups excluded from this solve because
    # their week is archived or there are no remaining hours in their plans.
    curator_terms = (
        db.query(models.Group, models.GroupTerm)
        .join(models.GroupTerm, models.GroupTerm.group_id == models.Group.id)
        .filter(
            models.GroupTerm.academic_year_id.in_(year_ids),
            models.GroupTerm.is_active.is_(True),

        ).all()
        if curator_hours else []
    )
    overrides = {
        (item.group_id, item.curator_hour_id, item.schedule_date): item
        for item in db.query(models.GroupCuratorHourOverride).filter(
            models.GroupCuratorHourOverride.group_id.in_({group.id for group, _ in curator_terms})
        ).all()
    }
    days_off = {(item.academic_year_id, item.day_date) for item in db.query(models.AcademicDayOff).all()}
    group_breaks = {(item.group_id, item.academic_year_id, item.day_date) for item in db.query(models.GroupBreakDay).all()}
    blocked, curator_teacher_slots = set(), set()
    curator_room_slot_counts = {}
    # Common settings stay unchanged; a manual group override only changes this
    # group's card and the resources reserved by that particular card.
    for group, term in curator_terms:
        year = years[term.academic_year_id]
        for item in curator_hours:
            occurrence_date = calendar_date_for_slot(year, week, item.day_of_week - 1)
            if (
                (item.group_id and item.group_id != group.id)
                or (item.day_of_week == 6 and not group.has_saturday)
                or not term.start_date
                or not term.end_date
                or occurrence_date < term.start_date
                or occurrence_date > term.end_date
                or (year.id, occurrence_date) in days_off
                or (group.id, year.id, occurrence_date) in group_breaks
            ):
                continue
            override = overrides.get((group.id, item.id, occurrence_date))
            if override and override.is_hidden:
                continue
            teacher_id = override.teacher_id if override and override.teacher_id is not None else (item.teacher_id or getattr(group, "curator_teacher_id", None))
            room_name = override.room_name if override and override.room_name is not None else (item.room_name or getattr(group, "curator_room_name", None))
            for offset in range(item.duration):
                slot = item.time_slot - 1 + offset
                blocked.add((group.id, item.day_of_week - 1, slot))
                if teacher_id:
                    curator_teacher_slots.add((teacher_id, item.day_of_week - 1, slot))
                if room_name and room_name.strip() != "Без кабинета":
                    resource_slot = (room_name.strip(), item.day_of_week - 1, slot)
                    curator_room_slot_counts[resource_slot] = curator_room_slot_counts.get(resource_slot, 0) + 1

    model = cp_model.CpModel()
    lesson, pair, single, pair_starts = {}, {}, {}, {}
    objective = []
    required_hours = []
    vacations = db.query(models.TeacherVacation).all()
    fixed_entries = db.query(models.ScheduleEntry).filter(
        models.ScheduleEntry.week_number == week,
        in_academic_years(models.ScheduleEntry, year_ids),
    ).all()
    fixed_group_slots = {
        (entry.group_id, entry.day_of_week - 1, entry.time_slot - 1)
        for entry in fixed_entries
    }
    fixed_teacher_slots = {
        (teacher_id, entry.day_of_week - 1, entry.time_slot - 1)
        for entry in fixed_entries
        for teacher_id in (entry.teacher_id, entry.teacher2_id)
        if teacher_id
    }
    fixed_room_slot_counts = {}
    for entry in fixed_entries:
        for room_name in {name.strip() for name in (entry.room_name, entry.room2_name) if name and name.strip() != "Без кабинета"}:
            resource_slot = (room_name, entry.day_of_week - 1, entry.time_slot - 1)
            fixed_room_slot_counts[resource_slot] = fixed_room_slot_counts.get(resource_slot, 0) + 1
    fixed_teacher_hours = Counter(teacher_id for teacher_id, _, _ in fixed_teacher_slots)
    fixed_subject_hours = Counter(
        (entry.group_id, entry.term_id, entry.subject_name) for entry in fixed_entries
    )
    generated_by_subject = Counter(
        (entry.group_id, entry.term_id, entry.subject_name)
        for entry in fixed_entries if (supplement or date_range) and entry.is_generated
    )
    generated_subject_days = {
        (entry.group_id, entry.term_id, entry.subject_name, entry.day_of_week)
        for entry in fixed_entries if (supplement or date_range) and entry.is_generated
    }
    vacation_dates = {
        (vacation.teacher_id, vacation.academic_year_id, day)
        for vacation in vacations
        for day in (vacation.start_date + timedelta(days=offset) for offset in range((vacation.end_date - vacation.start_date).days + 1))
    }

    @lru_cache(maxsize=None)
    def date_available(group, day_index, target_week=week):
        term, year = terms_by_group[group.id], year_by_group[group.id]
        target = calendar_date_for_slot(year, target_week, day_index)
        return (
            term.start_date <= target <= term.end_date
            and (year.id, target) not in days_off
            and (group.id, year.id, target) not in group_breaks
        )

    room_capacities = {
        room.name.strip(): max(1, int(getattr(room, "max_simultaneous_groups", 1) or 1))
        for room in rooms if room.name and room.name.strip()
    }
    plan_rooms = {
        demand.id: {
            name.strip() for name in (
                demand.plan.room_name or room_by_teacher.get(demand.plan.teacher_id),
                demand.plan.room2_name or room_by_teacher.get(demand.plan.teacher2_id),
            ) if name and name.strip() and name.strip() != "Без кабинета"
        } if bool(getattr(demand.plan, "requires_room", True)) else set()
        for demand in demands
    }
    room_usage = Counter(fixed_room_slot_counts)
    room_usage.update(curator_room_slot_counts)
    working_days = {
        teacher.id: get_teacher_working_days(teacher)
        if not (teacher.on_vacation or teacher.is_sick or week in get_teacher_vacation_weeks(teacher))
        else set()
        for teacher in teachers
    }
    reserved = fixed_group_slots | blocked
    fixed_by_day = Counter((group_id, day) for group_id, day, _ in fixed_group_slots)
    reserved_by_day = Counter((group_id, day) for group_id, day, _ in reserved)
    slot_limit = GENERATED_SLOTS_PER_DAY if strict_load else MAX_LESSONS_PER_DAY

    plan_caps = {}
    for plan in course_plans:
        if plan.auto_schedule and group_plan_hours(plan) > 0:
            key = (plan.group_id, plan.term_id, plan.subject_name)
            cap = plan_weekly_limit(plan)
            if cap is not None:
                plan_caps[key] = min(plan_caps.get(key) or cap, cap)
            else:
                plan_caps.setdefault(key, None)

    subject_limits = {key: cap for key, cap in plan_caps.items() if cap is not None}
    for demand in demands:
        if demand.weekly_limit is not None:
            key = (demand.group_id, demand.plan.term_id, demand.plan.subject_name)
            subject_limits[key] = min(subject_limits.get(key, demand.weekly_limit), demand.weekly_limit)
    subject_headroom = {key: max(0, limit - fixed_subject_hours[key]) for key, limit in subject_limits.items()}

    weekly_subject_hours, formats_by_demand = {}, {}
    capacity_by_subject = defaultdict(Counter)
    for demand in demands:
        subject_key = (demand.group_id, demand.plan.term_id, demand.plan.subject_name)
        available = min(demand.remaining, subject_headroom.get(subject_key, demand.remaining))
        max_pairs, max_singles = mode_limits(demand, available)
        if (supplement or date_range) and demand.mode == "pair_and_lesson":
            already = generated_by_subject[subject_key]
            # This format allows at most one pair and one single per week.
            max_pairs = min(max_pairs, int(already < 2))
            max_singles = min(max_singles, int(already in (0, 2)))
        weekly_subject_hours[demand.id] = min(available, 2 * max_pairs + max_singles)
        capacity_by_subject[demand.group_id][subject_key] += weekly_subject_hours[demand.id]
        formats_by_demand[demand.id] = (max_pairs, max_singles)

    targets, max_targets, weekly_headroom = {}, {}, {}
    group_open_days, daily_caps, daily_preferences = {}, {}, {}
    weekly_plan_capacity = Counter()
    for key, cap in plan_caps.items():
        weekly_plan_capacity[key[1]] += cap or MIN_LESSONS_ON_STARTED_DAY
    daily_minima = {}
    for group in groups:
        demands_for_group = group_demands[group.id]
        available = sum(
            min(hours, subject_headroom.get(key, hours)) for key, hours in capacity_by_subject[group.id].items()
        )
        can_place_pairs = any(formats_by_demand[item.id][0] for item in demands_for_group)
        reserved_slots = {
            (day, slot)
            for group_id, day, slot in reserved
            if group_id == group.id and day < days_by_group[group.id]
        }
        open_days = [day for day in range(days_by_group[group.id])
            if date_available(group, day)
            and (date_range is None or date_range[0] <= calendar_date_for_slot(year_by_group[group.id], week, day) <= date_range[1])]
        term = terms_by_group[group.id]
        # A week limited by the plans to fewer hours than the usual daily minimum
        # can still be scheduled. A temporary lack of resources does not lower it.
        daily_minima[group.id] = (
            1 if 0 < weekly_plan_capacity[term.id] < MIN_LESSONS_ON_STARTED_DAY else MIN_LESSONS_ON_STARTED_DAY
        )
        term_limit = getattr(term, "weekly_hours_limit", None)
        fixed_classes = sum(fixed_by_day[group.id, day]
                            for day in range(days_by_group[group.id]) if date_available(group, day))
        fixed_in_open_days = sum(fixed_by_day[group.id, day] for day in open_days) if date_range else fixed_classes
        headroom = int(group.weekly_hours or 0) - len(reserved_slots) if term_limit is None else term_limit - fixed_classes
        requested = max(0, headroom)
        # A group norm may be rounded up for a whole pair. An explicit term
        # limit remains a hard cap, as it is in manual scheduling.
        pair_overtime = PAIR_OVERTIME_LIMIT if term_limit is None and can_place_pairs else 0
        upper = max(0, headroom + pair_overtime)
        # Keep days at six hours where possible. A six-hour cap would prevent
        # a five-day group with a 33-hour norm from ever reaching that norm.
        load = min(requested, available) + fixed_in_open_days
        day_count = max(1, len(open_days))
        daily_share = (load + day_count - 1) // day_count
        pair_friendly_share = daily_share + daily_share % 2 if can_place_pairs else daily_share
        daily_cap = min(MAX_LESSONS_PER_DAY, max(PREFERRED_DAILY_MAX, pair_friendly_share))
        free_slots = 0
        for day in open_days:
            reserved_count = reserved_by_day[group.id, day]
            fixed_count = fixed_by_day[group.id, day]
            slots_in_window = sum((day, slot) not in reserved_slots for slot in range(MAX_LESSONS_PER_DAY))
            free_slots += max(0, min(daily_cap - fixed_count, MAX_LESSONS_PER_DAY - reserved_count, slots_in_window))
        # Fill as many lessons as this week's group norm and free capacity
        # allow. The previous horizon pacing deliberately left available
        # hours for later weeks, which made subjects such as PE stay at zero
        # even when their teachers and sports rooms were free.
        targets[group.id] = min(available, requested, free_slots)
        max_targets[group.id] = min(available, upper, free_slots)
        weekly_headroom[group.id] = headroom
        group_open_days[group.id] = open_days
        daily_caps[group.id] = daily_cap
        # With light weeks, there may not be enough hours to open every day.
        # Calculate the average over the number of days the load can support.
        days_with_load = max(1, min(day_count, load // MIN_LESSONS_ON_STARTED_DAY))
        daily_preferences[group.id] = min(daily_cap, max(MIN_LESSONS_ON_STARTED_DAY, load // days_with_load))

    subject_totals = defaultdict(list)
    for group in groups:
        days = days_by_group[group.id]
        year = year_by_group[group.id]
        for demand in group_demands[group.id]:
            teacher_ids = demand.teacher_ids
            subject_key = (group.id, demand.plan.term_id, demand.plan.subject_name)
            max_pairs, max_singles = formats_by_demand[demand.id]
            for day in range(days):
                target_date = calendar_date_for_slot(year, week, day)
                already_taught = demand.mode == "lessons" and (*subject_key, day + 1) in generated_subject_days
                day_available = weekly_subject_hours[demand.id] and max_targets[group.id] and day in group_open_days[group.id] and not already_taught and all(
                    day + 1 in working_days.get(teacher_id, ())
                    and (teacher_id, year.id, target_date) not in vacation_dates
                    for teacher_id in teacher_ids
                )
                available_slots = {
                    slot for slot in range(slot_limit)
                    if day_available
                    and (group.id, day, slot) not in reserved
                    and all(
                        (teacher_id, day, slot) not in fixed_teacher_slots
                        and (teacher_id, day, slot) not in curator_teacher_slots
                        for teacher_id in teacher_ids
                    )
                    and all(room_usage[name, day, slot] < room_capacities.get(name, 1)
                            for name in plan_rooms[demand.id])
                }
                for slot in range(SLOTS_PER_DAY):
                    key = (group.id, day, slot, demand.id)
                    lesson[key] = model.NewBoolVar(f"lesson_g{group.id}_d{day}_s{slot}_p{demand.id}") if slot in available_slots else 0
                    single[key] = model.NewBoolVar(f"single_g{group.id}_d{day}_s{slot}_p{demand.id}") if slot in available_slots and max_singles else 0
                # Keep the conventional starts in the main pass. When filling
                # leftovers, any two consecutive available slots can form a pair.
                starts = [
                    slot for slot in range(slot_limit - 1)
                    if max_pairs and slot in available_slots and slot + 1 in available_slots
                    and (supplement or slot % 2 == 0 or (group.id, day, slot - 1) in reserved)
                ]
                pair_starts[group.id, day, demand.id] = starts
                for start in starts:
                    pair[group.id, day, start, demand.id] = model.NewBoolVar(
                        f"pair_g{group.id}_d{day}_s{start}_p{demand.id}"
                    )
            pairs = [pair[group.id, day, start, demand.id] for day in range(days) for start in pair_starts[group.id, day, demand.id]]
            singles = [single[group.id, day, slot, demand.id] for day in range(days) for slot in range(SLOTS_PER_DAY)]
            model.Add(sum(pairs) <= max_pairs)
            model.Add(sum(singles) <= max_singles)

            # Prefer conventional pairs 1-2, 3-4 and 5-6. If a curator hour
            # blocks one of these starts, the shifted pair remains available.
            aligned_pairs = [
                pair[group.id, day, start, demand.id]
                for day in range(days)
                for start in pair_starts[group.id, day, demand.id]
                if start % 2 == 0
            ]
            objective.append(50000 * sum(pairs) + 50000 * sum(aligned_pairs))

            # "Only lessons" means separate lessons, not several consecutive
            # lessons of the same subject on one day.  Spread the weekly load
            # across available days (e.g. 3 h/week → three different days).
            if demand.mode == "lessons":
                for day in range(days):
                    model.Add(sum(single[group.id, day, slot, demand.id] for slot in range(SLOTS_PER_DAY)) <= 1)

            total = sum(lesson[group.id, day, slot, demand.id] for day in range(days) for slot in range(SLOTS_PER_DAY))
            upper = weekly_subject_hours[demand.id]
            model.Add(total <= upper)
            if subject_key in subject_limits:
                subject_totals[subject_key].append(total)
            if demand.required:
                if strict_load:
                    model.Add(total == upper)
                elif upper:
                    required_hours.append(total)
            else:
                term = terms_by_group[group.id]
                weeks_left = max(1, term_calendar_weeks(year, term).stop - week)
                desired = min(upper, (demand.remaining + weeks_left - 1) // weeks_left)
                shortfall = model.NewIntVar(0, desired, f"shortfall_g{group.id}_p{demand.id}")
                model.AddMaxEquality(shortfall, [desired - total, 0])
                planned = max(1, demand.scheduled_total)
                pace_pressure = max(1, (demand.remaining * term.weeks + planned * weeks_left - 1) // (planned * weeks_left))
                horizon_pressure = 1 + 24 // weeks_left
                objective.append(-100000 * pace_pressure * horizon_pressure * shortfall)

                urgency = (1000 * demand.remaining + planned - 1) // planned
                objective.append(100 * urgency * total)

            for day in range(days):
                for slot in range(SLOTS_PER_DAY):
                    covering_pairs = [
                        pair[group.id, day, start, demand.id]
                        for start in pair_starts[group.id, day, demand.id]
                        if start == slot or start + 1 == slot
                    ]
                    key = (group.id, day, slot, demand.id)
                    if isinstance(lesson[key], int):
                        continue
                    model.Add(lesson[key] == sum(covering_pairs) + single[key])
                    # After the required load and resource safety, compress
                    # the day towards lesson 1.  The old 3-point difference
                    # was too small, so equivalent solutions could begin at
                    # lesson 2 or later while lesson 1 was actually free.
                    objective.append(
                        (SLOTS_PER_DAY - slot) * EARLY_SLOT_WEIGHT
                        * lesson[group.id, day, slot, demand.id]
                    )

    for subject_key, totals in subject_totals.items():
        if len(totals) > 1 and subject_key in subject_headroom:
            model.Add(sum(totals) <= subject_headroom[subject_key])

    days_to_open = {group.id: [] for group in groups}
    for group in groups:
        days = days_by_group[group.id]
        for day in range(days):
            occupied = []
            fixed_slots = []
            for slot in range(SLOTS_PER_DAY):
                current = [lesson[group.id, day, slot, demand.id] for demand in group_demands[group.id]]
                fixed = int((group.id, day, slot) in reserved)
                if fixed:
                    fixed_slots.append(slot)
                model.Add(sum(current) + fixed <= 1)
                occupied.append(sum(current) + fixed)

            # Start a new block only if it can reach an existing block, or
            # when the entire day is empty. Existing manual gaps may remain
            # when they cannot be filled, but generation cannot create new ones.
            starts = []
            for slot in range(SLOTS_PER_DAY):
                current = occupied[slot]
                start = model.NewBoolVar(f"start_g{group.id}_d{day}_s{slot}")
                if slot == 0:
                    model.Add(start == current)
                else:
                    previous = occupied[slot - 1]
                    model.Add(start >= current - previous)
                starts.append(start)
            if not fixed_slots:
                model.Add(sum(starts) <= 1)
            else:
                model.Add(sum(starts[:fixed_slots[0] + 1]) <= 1)
                for left, right in zip(fixed_slots, fixed_slots[1:]):
                    model.Add(sum(starts[left + 1:right + 1]) <= 1)
                model.Add(sum(starts[fixed_slots[-1] + 1:]) == 0)

            day_pairs = [
                pair[group.id, day, start, demand.id]
                for demand in group_demands[group.id]
                for start in pair_starts[group.id, day, demand.id]
            ]
            model.Add(sum(day_pairs) <= MAX_PAIRS_PER_DAY)

            fixed_lessons = fixed_by_day[group.id, day]
            generated_daily = sum(occupied) - len(fixed_slots)
            cap = daily_caps[group.id]
            model.Add(generated_daily <= max(0, min(
                cap - fixed_lessons, MAX_LESSONS_PER_DAY - reserved_by_day[group.id, day],
            )))
            if day not in group_open_days[group.id] or not max_targets[group.id]:
                continue

            # Prefer an additional teaching day to extra lessons on a day
            # that already has classes. The same minimum applies in every pass.
            min_added = daily_minima[group.id] - fixed_lessons
            if min_added > 0:
                day_active = model.NewBoolVar(f"active_g{group.id}_d{day}")
                model.Add(generated_daily >= min_added * day_active)
                model.Add(generated_daily <= slot_limit * day_active)
                days_to_open[group.id].append((day_active, min_added))
                objective.append(TEACHING_DAY_WEIGHT * day_active)

            # Balance total classes, including fixed entries, then apply
            # the subject and time-slot preferences.
            preferred = daily_preferences[group.id]
            max_deviation = max(SLOTS_PER_DAY, fixed_lessons)
            deviation = model.NewIntVar(0, max_deviation, f"day_deviation_g{group.id}_d{day}")
            if min_added > 0:
                model.AddAbsEquality(deviation, generated_daily - (preferred - fixed_lessons) * day_active)
            else:
                model.AddAbsEquality(deviation, generated_daily + fixed_lessons - preferred)
            larger_deviation = model.NewIntVar(0, max_deviation - 1, f"day_excess_deviation_g{group.id}_d{day}")
            model.AddMaxEquality(larger_deviation, [deviation - 1, 0])
            objective.append(-DAILY_DEVIATION_WEIGHT * (deviation + larger_deviation))

    # Build resource lists once. The old version repeatedly scanned every
    # group and plan for every teacher, room, day and slot.
    teacher_demands = {
        teacher.id: [
            (group, demand)
            for group in groups
            for demand in group_demands[group.id]
            if teacher.id in demand.teacher_ids
        ]
        for teacher in teachers
    }
    for resource_names in plan_rooms.values():
        for room_name in resource_names:
            room_capacities.setdefault(room_name, 1)
    room_demands = {
        room_name: [
            (group, demand)
            for group in groups
            for demand in group_demands[group.id]
            if room_name in plan_rooms[demand.id]
        ]
        for room_name in room_capacities
    }

    for day in range(DAY_COUNT):
        for slot in range(SLOTS_PER_DAY):
            for teacher in teachers:
                variables = [
                    lesson[group.id, day, slot, demand.id]
                    for group, demand in teacher_demands[teacher.id]
                    if day < days_by_group[group.id]
                ]
                if variables:
                    model.Add(sum(variables) <= 1)

            for room_name, capacity in room_capacities.items():
                variables = [
                    lesson[group.id, day, slot, demand.id]
                    for group, demand in room_demands[room_name]
                    if day < days_by_group[group.id]
                ]
                if variables:
                    model.Add(sum(variables) <= max(0, capacity - room_usage[room_name, day, slot]))

    # Existing manual classes count towards each teacher's weekly limit.
    for teacher in teachers:
        teacher_load = [
            lesson[group.id, day, slot, demand.id]
            for group, demand in teacher_demands[teacher.id]
            for day in range(days_by_group[group.id])
            for slot in range(SLOTS_PER_DAY)
        ]
        if teacher_load:
            available_hours = int(teacher.max_hours_per_week or 30) - fixed_teacher_hours[teacher.id]
            model.Add(sum(teacher_load) <= max(0, available_hours))

    for group in groups:
        target = targets[group.id]
        upper = max_targets[group.id]
        total = sum(
            lesson[group.id, day, slot, demand.id]
            for day in range(days_by_group[group.id])
            for slot in range(SLOTS_PER_DAY)
            for demand in group_demands[group.id]
        )
        model.Add(total <= upper)
        if strict_load:
            model.Add(total >= target)
        headroom = weekly_headroom[group.id]
        if upper > max(0, headroom):
            group_pairs = [
                pair[group.id, day, start, demand.id]
                for demand in group_demands[group.id]
                for day in range(days_by_group[group.id])
                for start in pair_starts[group.id, day, demand.id]
            ]
            model.Add(total - 2 * sum(group_pairs) <= max(0, headroom))
            extra = model.NewIntVar(0, PAIR_OVERTIME_LIMIT, f"overtime_g{group.id}")
            model.AddMaxEquality(extra, [total - headroom, 0])
            second_extra = model.NewBoolVar(f"second_overtime_g{group.id}")
            model.Add(extra <= 1 + second_extra)
            objective.append(-OVERTIME_HOUR_COST * extra - SECOND_OVERTIME_HOUR_COST * second_extra)
        unopened = days_to_open[group.id]
        if strict_load and upper >= sum(min_added for _, min_added in unopened):
            for day_active, _ in unopened:
                model.Add(day_active == 1)
        objective.append(WEEKLY_HOUR_WEIGHT * total)

    secondary_objective = sum(objective)
    model.Maximize(secondary_objective)
    required_total = sum(required_hours)
    if required_hours:
        # Even the largest possible secondary improvement must never trade
        # away a required hour. Bound that improvement by variable domains.
        proto = model.Proto()
        priority = 1 + sum(
            abs(weight) * (proto.variables[index].domain[-1] - proto.variables[index].domain[0])
            for index, weight in zip(proto.objective.vars, proto.objective.coeffs)
        )
        model.Maximize(priority * required_total + secondary_objective)
    return model, lesson, group_demands, room_by_teacher, required_total, secondary_objective


def solve_global_week(db: Session, week: int, groups, teachers, rooms, course_plans, rules=None, strict_load=True, terms_by_group=None, archived=None, supplement=False, date_range=None):
    rules = rules or []
    terms_by_group = terms_by_group or {}
    teacher_ids = {teacher.id for teacher in teachers if teacher.is_active}
    course_plans = [plan for plan in course_plans if plan_has_teachers(plan, teacher_ids)]
    demands = build_subject_demands(db, groups, course_plans, rules, week, terms_by_group, archived)
    active_ids = {item.group_id for item in demands}
    active_groups = [
        group for group in groups
        if group.id in active_ids and group.id not in (archived or set())
    ]
    if not active_groups:
        return True, f"Неделя {week}: все группы заархивированы или часы закончились."

    model, lesson, group_demands, room_by_teacher, required_total, secondary_objective = make_model(
        db, week, active_groups, teachers, rooms,
        [item for item in demands if item.group_id in {group.id for group in active_groups}],
        course_plans,
        strict_load, terms_by_group, supplement=supplement, date_range=date_range,
    )
    cp_solver = cp_model.CpSolver()
    # Give CP-SAT time to improve the weekly layout before accepting a
    # feasible solution or trying the relaxed fallback.
    cp_solver.parameters.max_time_in_seconds = 3.0 if supplement else 10.0
    cp_solver.parameters.num_search_workers = 8
    status = cp_solver.Solve(model)
    if status == cp_model.UNKNOWN and not strict_load and not supplement:
        # Presolve can spend the entire search budget on a crowded week.
        # Retry the same constraints with a direct search before moving on.
        cp_solver.parameters.cp_model_presolve = False
        cp_solver.parameters.max_time_in_seconds = 5.0
        status = cp_solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        if not strict_load and status == cp_model.UNKNOWN and (supplement or date_range is None):
            return True, f"Неделя {week}: дополнительные часы не найдены за отведённое время."
        if strict_load:
            return solve_global_week(db, week, groups, teachers, rooms, course_plans, rules, strict_load=False, terms_by_group=terms_by_group, archived=archived, date_range=date_range)
        reason = "решатель не успел найти вариант" if status == cp_model.UNKNOWN else "ограничения несовместимы"
        return False, f"Неделя {week}: {reason}; расписание не изменено. Проверьте нагрузку, доступность преподавателей и субботы групп."

    if status == cp_model.FEASIBLE and not supplement and not isinstance(required_total, int):
        # Keep the required hours found in the priority search and give
        # the ordinary timetable its own search budget on crowded weeks.
        required_found = cp_solver.Value(required_total)
        model.Add(required_total >= required_found)
        model.Maximize(secondary_objective)
        for index in range(len(model.Proto().variables)):
            variable = model.GetIntVarFromProtoIndex(index)
            model.AddHint(variable, cp_solver.Value(variable))
        refined_solver = cp_model.CpSolver()
        refined_solver.parameters.num_search_workers = cp_solver.parameters.num_search_workers
        refined_solver.parameters.max_time_in_seconds = 5.0
        refined_status = refined_solver.Solve(model)
        if refined_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            before = (required_found, cp_solver.Value(secondary_objective))
            after = (refined_solver.Value(required_total), refined_solver.Value(secondary_objective))
            if after > before:
                cp_solver = refined_solver

    for group in active_groups:
        year = db.query(models.AcademicYear).filter_by(id=terms_by_group[group.id].academic_year_id).first()
        day_count = 6 if bool(group.has_saturday) else 5
        for day in range(day_count):
            for slot in range(SLOTS_PER_DAY):
                for demand in group_demands[group.id]:
                    if cp_solver.Value(lesson[group.id, day, slot, demand.id]):
                        second_teacher = demand.plan.teacher2_id
                        if second_teacher == demand.plan.teacher_id:
                            second_teacher = None
                        db.add(models.ScheduleEntry(
                            week_number=week,
                            day_of_week=day + 1,
                            time_slot=slot + 1,
                            room_name=(
                                demand.plan.room_name or room_by_teacher.get(demand.plan.teacher_id) or "Без кабинета"
                                if bool(getattr(demand.plan, "requires_room", True)) else "Без кабинета"
                            ),
                            room2_name=(
                                demand.plan.room2_name or room_by_teacher.get(second_teacher)
                                if bool(getattr(demand.plan, "requires_room", True)) else None
                            ),
                            teacher_id=demand.plan.teacher_id,
                            teacher2_id=second_teacher,
                            group_id=group.id,
                            subject_name=demand.plan.subject_name,
                            plan_id=demand.plan.id,
                            is_generated=True,
                            term_id=terms_by_group[group.id].id,
                            academic_year_id=terms_by_group[group.id].academic_year_id,
                            schedule_date=calendar_date_for_slot(year, week, day),
                        ))
    db.flush()
    return True, f"Неделя {week}: создано безопасное расписание."


def generation_year(db, academic_year_id=None):
    if academic_year_id is not None:
        return db.get(models.AcademicYear, academic_year_id)
    return db.query(models.AcademicYear).order_by(
        models.AcademicYear.is_active.desc(), models.AcademicYear.start_date.desc(), models.AcademicYear.id.desc(),
    ).first()


def generation_date_range(year, start_date, end_date):
    if start_date is None and end_date is None:
        return None
    if start_date is None or end_date is None or start_date > end_date:
        raise ValueError("Укажите даты «С» и «По». Конец периода должен быть не раньше начала.")
    if year and not year.start_date <= start_date <= end_date <= year.end_date:
        raise ValueError("Диапазон должен находиться в пределах выбранного учебного года.")
    return start_date, end_date


def generation_terms(db, year, term_number=None, date_range=None, group_ids=None):
    if year is None:
        return []
    query = db.query(models.GroupTerm).filter_by(
        academic_year_id=year.id, is_active=True, is_locked=False,
    )
    if term_number is not None:
        query = query.filter_by(term_number=term_number)
    if group_ids is not None:
        query = query.filter(models.GroupTerm.group_id.in_(group_ids))
    if date_range:
        start, end = date_range
        query = query.filter(models.GroupTerm.start_date <= end, models.GroupTerm.end_date >= start)
    return query.order_by(models.GroupTerm.start_date, models.GroupTerm.id).all()


def archived_generation_weeks(db, year):
    return {
        (item.group_id, item.week_number)
        for item in db.query(models.ArchivedWeek).filter_by(academic_year_id=year.id, is_archived=True)
    }


def terms_with_auto_plans(terms, plans):
    planned_ids = {plan.term_id for plan in plans if plan.auto_schedule and group_plan_hours(plan) > 0}
    return [term for term in terms if term.id in planned_ids]


def plan_has_teachers(plan, active_teacher_ids) -> bool:
    if plan.teacher_id not in active_teacher_ids:
        return False
    if plan.teacher2_id is not None:
        return plan.teacher2_id in active_teacher_ids
    return not unassigned_plan_hours(plan)


def range_has_open_days(db, year, terms, groups, date_range, archived):
    days_off = {row.day_date for row in db.query(models.AcademicDayOff).filter_by(academic_year_id=year.id)}
    breaks = {(row.group_id, row.day_date) for row in db.query(models.GroupBreakDay).filter_by(academic_year_id=year.id)}
    saturday_groups = {group.id for group in groups if group.has_saturday}
    for term in terms:
        days = 6 if term.group_id in saturday_groups else 5
        for week in term_calendar_weeks(year, term, date_range):
            if (term.group_id, week) in archived:
                continue
            for day in range(days):
                target = calendar_date_for_slot(year, week, day)
                if (max(term.start_date, date_range[0]) <= target <= min(term.end_date, date_range[1])
                        and target not in days_off and (term.group_id, target) not in breaks):
                    return True
    return False


def generation_range_entries(db, year, terms, date_range, archived):
    start, end = date_range
    monday = calendar_date_for_slot(year, 1, 0)
    first_week = (start - monday).days // 7 + 1
    last_week = (end - monday).days // 7 + 1
    entry = models.ScheduleEntry
    terms_by_group = {}
    for term in terms:
        terms_by_group.setdefault(term.group_id, []).append(term)
    candidates = db.query(entry).filter(
        in_academic_year(entry, year.id),
        or_(
            entry.term_id.in_([term.id for term in terms]),
            and_(entry.term_id.is_(None), entry.academic_year_id == year.id,
                 entry.group_id.in_(terms_by_group)),
        ),
        or_(entry.schedule_date.between(start, end),
            and_(entry.schedule_date.is_(None), entry.week_number.between(first_week, last_week))),
    )
    for row in candidates:
        if (row.group_id, row.week_number) in archived:
            continue
        if not row.schedule_date and not (row.week_number and row.day_of_week):
            continue
        day = row.schedule_date or calendar_date_for_slot(year, row.week_number, row.day_of_week - 1)
        if not start <= day <= end:
            continue
        if row.term_id is not None or any(
            term.start_date <= day <= term.end_date for term in terms_by_group.get(row.group_id, ())
        ):
            yield row, day


def manual_generation_conflict(entries, groups):
    manual = [(day, row.group_id or 0) for row, day in entries if not row.is_generated]
    if not manual:
        return None
    numbers = {group.id: group.number for group in groups}
    examples = ", ".join(f"{day:%d.%m.%Y} (гр. {numbers.get(group_id, group_id)})"
                         for day, group_id in sorted(set(manual))[:5])
    return (f"Ручных занятий в диапазоне: {len(manual)}. Например: {examples}. "
            "Удалите или перенесите их вручную либо выберите другие даты.")


@dataclass
class GenerationPreparation:
    year: models.AcademicYear | None
    date_range: tuple[date, date] | None
    groups: list[models.Group]
    teachers: list[models.Teacher]
    terms: list[models.GroupTerm]
    plans: list[models.CoursePlan]
    rules: list[models.AlgorithmRule]
    archived: set[tuple[int, int]]
    skipped_subjects: set[tuple[int, str]]
    assignments: PlanAssignments
    checks: list[dict]

    @property
    def ready(self) -> bool:
        return all(check["ok"] for check in self.checks)

    @property
    def can_force(self) -> bool:
        return not self.ready and all(check["ok"] or check["skippable"] for check in self.checks)

    def blocking_message(self, force: bool) -> str:
        return "\n".join(check["detail"] for check in self.checks
                         if not check["ok"] and (not force or not check["skippable"]))

    def skips_entry(self, entry, day=None) -> bool:
        plan = self.assignments.for_entry(entry)
        if plan is not None and (not plan.auto_schedule or group_plan_hours(plan) == 0):
            return True
        if entry.term_id is not None:
            return (entry.term_id, entry.subject_name) in self.skipped_subjects
        return day is not None and any(
            term.group_id == entry.group_id and term.start_date <= day <= term.end_date
            and (term.id, entry.subject_name) in self.skipped_subjects for term in self.terms
        )


def prepare_generation(db, term_number, academic_year_id, start_date, end_date, group_ids):
    year = generation_year(db, academic_year_id)
    date_range = generation_date_range(year, start_date, end_date)
    groups = db.query(models.Group).all()
    teachers = db.query(models.Teacher).filter_by(is_active=True).all()
    teacher_ids = {teacher.id for teacher in teachers}
    group_numbers = {group.id: group.number or group.id for group in groups}
    terms = generation_terms(db, year, term_number, date_range, group_ids)
    terms_by_id = {term.id: term for term in terms}
    all_plans = db.query(models.CoursePlan).filter(
        models.CoursePlan.term_id.in_(terms_by_id),
    ).order_by(models.CoursePlan.id).all() if terms else []
    plans = [plan for plan in all_plans if plan.auto_schedule and group_plan_hours(plan) > 0]
    terms_with_plans = {plan.term_id for plan in plans}
    checks = []

    def check(key, label, ok, detail, *, skippable=False):
        checks.append(dict(key=key, label=label, ok=ok, detail=detail, skippable=skippable))

    def label(term):
        return f"Гр. {group_numbers.get(term.group_id, term.group_id)}, «{term.name}»"

    group_error = None
    if not groups or group_ids == []:
        group_error = "Выберите хотя бы одну группу."
    elif group_ids is not None and set(group_ids) - group_numbers.keys():
        group_error = "В списке есть неизвестные группы. Обновите страницу и повторите выбор."
    check("year", "Учебный год", year is not None, year.name if year else "Учебный год не выбран. Выберите или создайте его.")
    check("groups", "Учебные группы", group_error is None,
          group_error or f"Групп в выбранных периодах: {len({term.group_id for term in terms})}.")
    check("terms", "Открытые семестры", bool(terms),
          f"Найдено семестров: {len(terms)}." if terms else "Нет подходящих открытых семестров.")

    invalid_terms = [term for term in terms if not (term.start_date and term.end_date
                     and year.start_date <= term.start_date <= term.end_date <= year.end_date)]
    valid_term_ids = terms_by_id.keys() - {term.id for term in invalid_terms}
    dates_errors = [
        f"{label(term)}: {term.start_date.strftime('%d.%m.%Y') if term.start_date else 'без начала'} — "
        f"{term.end_date.strftime('%d.%m.%Y') if term.end_date else 'без окончания'}. "
        f"Границы года: {year.start_date:%d.%m.%Y} — {year.end_date:%d.%m.%Y}."
        for term in invalid_terms
    ]
    check("term_dates", "Границы семестров", not dates_errors,
          "\n".join(dates_errors) or "Даты семестров в пределах учебного года.", skippable=True)

    missing_plans = [f"{label(term)}: нет учебных планов для автогенерации." for term in terms if term.id not in terms_with_plans]
    if group_ids and not group_error:
        missing_periods = set(group_ids) - {term.group_id for term in terms}
        missing_plans.extend(f"Гр. {group_numbers[group_id]}: нет открытого семестра в выбранном периоде."
                             for group_id in sorted(missing_periods))
    check("plans", "Учебные планы", not missing_plans,
          "\n".join(missing_plans) or f"Планов для автогенерации: {len(plans)}.", skippable=True)

    vacancies = [plan for plan in plans if not plan_has_teachers(plan, teacher_ids)]
    skipped_subjects = {(plan.term_id, plan.subject_name) for plan in vacancies}
    teacher_errors = [f"{label(terms_by_id[plan.term_id])}, {plan.subject_name}: отсутствует назначение действующего преподавателя."
                      for plan in vacancies]
    check("teachers", "Преподаватели", not teacher_errors,
          "\n".join(teacher_errors) or "В планах назначены действующие преподаватели.", skippable=True)

    unsupported_hours = [plan for plan in plans if plan not in vacancies and not supports_automatic_hours(plan)]
    skipped_subjects.update((plan.term_id, plan.subject_name) for plan in unsupported_hours)
    if unsupported_hours:
        details = [
            f"{label(terms_by_id[plan.term_id])}, {plan.subject_name}: нагрузка преподавателей "
            f"{' / '.join(str(hours) for hours in teacher_plan_allocations(plan).values())} ч. при {group_plan_hours(plan)} ч. группы. "
            "Автогенерация возможна, только если каждый назначенный преподаватель ведёт все часы группы. "
            "Отключите автогенерацию для этого плана и расставьте занятия вручную."
            for plan in unsupported_hours
        ]
        check("teacher_hours", "Распределение часов", False, "\n".join(details), skippable=True)

    assignments = PlanAssignments(all_plans)
    competing_plans = [plan for plan in plans if len(assignments.by_scope[plan_scope(plan)]) > 1]
    competing_scopes = {plan_scope(plan) for plan in competing_plans}
    ambiguous = Counter(
        (entry.term_id, entry.subject_name)
        for entry in schedule_entries_for_plans(db, competing_plans).filter(models.ScheduleEntry.plan_id.is_(None)).yield_per(500)
        if plan_scope(entry) in competing_scopes and assignments.for_entry(entry) is None
    ) if competing_plans else Counter()
    if ambiguous:
        skipped_subjects.update(ambiguous)
        details = [
            f"{label(terms_by_id[term_id])}, {subject}: выберите учебный план для занятий ({count} ч.)."
            for (term_id, subject), count in sorted(ambiguous.items())
        ]
        check("plan_assignments", "Привязка занятий к планам", False, "\n".join(details), skippable=True)

    eligible_plans = [plan for plan in plans if plan.term_id in valid_term_ids
                      and (plan.term_id, plan.subject_name) not in skipped_subjects]
    eligible_terms = terms_with_auto_plans(terms, eligible_plans)
    check("eligible", "Пригодные данные", bool(eligible_terms),
          f"Семестров для расчёта: {len(eligible_terms)}." if eligible_terms else "Нет пригодных семестров и планов для расчёта.")
    rules = db.query(models.AlgorithmRule).filter_by(is_active=True).all()
    errors = validate_rules(groups, eligible_terms, eligible_plans, rules) if eligible_terms else []
    check("rules", "Правила алгоритма", not errors, "\n".join(errors) or "Ошибок не найдено.")

    archived = archived_generation_weeks(db, year) if year else set()
    if date_range and eligible_terms:
        open_days = range_has_open_days(db, year, eligible_terms, groups, date_range, archived)
        entries = generation_range_entries(db, year, eligible_terms, date_range, archived)
        conflict = manual_generation_conflict(entries, groups)
        check("open_days", "Учебные дни", open_days, "Есть открытые учебные дни для расчёта." if open_days
              else "В диапазоне нет открытых учебных дней с планами для автогенерации.")
        check("manual_entries", "Ручные занятия", conflict is None, conflict or "Выбранные открытые даты свободны от ручных занятий.")

    return GenerationPreparation(year, date_range, groups, teachers, eligible_terms, eligible_plans,
                                 rules, archived, skipped_subjects, assignments, checks)


@dataclass
class GenerationDiagnostics:
    reason: str = "unspecified"
    week: int | None = None
    checks: tuple[str, ...] = ()
    unplaced_hours: int = 0


def trigger_global_generation(
    db: Session,
    approve_adjustments: bool = False,
    term_number: int | None = None,
    progress: Callable[[int, int], None] | None = None,
    academic_year_id: int | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    group_ids: list[int] | None = None,
    force: bool = False,
    control: GenerationControl | None = None,
    group_settings: list[schemas.GroupScheduleSetting] | None = None,
    diagnostics: GenerationDiagnostics | None = None,
):
    """Stage schedule changes. The caller commits on success or rolls back."""
    diagnostics = diagnostics if diagnostics is not None else GenerationDiagnostics()
    if control and control.cancelled.is_set():
        return False, CANCELLED_GENERATION
    if db.get_bind().dialect.name == "sqlite":
        # Read the calendar and replace generated rows in one write transaction.
        db.connection().execute(text("BEGIN IMMEDIATE"))
    try:
        prepared = prepare_generation(db, term_number, academic_year_id, start_date, end_date, group_ids)
    except ValueError as error:
        diagnostics.reason = "invalid_scope"
        return False, str(error)
    blocked = prepared.blocking_message(force)
    if blocked:
        diagnostics.reason = "preflight_blocked"
        diagnostics.checks = tuple(check["key"] for check in prepared.checks
                                   if not check["ok"] and (not force or not check["skippable"]))
        return False, blocked

    year, date_range = prepared.year, prepared.date_range
    groups, teachers, rooms = prepared.groups, prepared.teachers, db.query(models.Room).all()
    unlocked_terms, course_plans, rules, archived = prepared.terms, prepared.plans, prepared.rules, prepared.archived
    settings = {setting.group_id: setting for setting in (group_settings or [])}
    eligible_groups = {term.group_id for term in unlocked_terms}
    for group in groups:
        if group.id in eligible_groups and group.id in settings:
            group.weekly_hours = settings[group.id].weekly_hours
            group.has_saturday = settings[group.id].has_saturday

    def replaceable_entries():
        if date_range:
            for entry, day in generation_range_entries(db, year, unlocked_terms, date_range, archived):
                if entry.is_generated and not prepared.skips_entry(entry, day):
                    yield entry
        else:
            generated_entries = db.query(models.ScheduleEntry).filter(
                in_academic_year(models.ScheduleEntry, year.id),
                models.ScheduleEntry.term_id.in_([term.id for term in unlocked_terms]),
                models.ScheduleEntry.is_generated.is_(True),
            )
            for entry in generated_entries.yield_per(500):
                if (entry.group_id, entry.week_number) not in archived and not prepared.skips_entry(entry):
                    yield entry

    for entry in replaceable_entries():
        db.delete(entry)
    db.flush()

    # Distinct periods for one group can share a calendar week without
    # sharing dates. Solve those periods in separate batches so neither
    # disappears and the second sees reservations made by the first.
    week_buckets = {}
    for term in unlocked_terms:
        for week in term_calendar_weeks(year, term, date_range):
            week_buckets.setdefault(week, {}).setdefault(term.group_id, []).append(term)
    archived_by_week = {}
    for group_id, week in archived:
        archived_by_week.setdefault(week, set()).add(group_id)
    weekly_scope = []
    for week, buckets in sorted(week_buckets.items()):
        for layer in range(max(map(len, buckets.values()))):
            terms_by_group = {group_id: terms[layer] for group_id, terms in buckets.items() if layer < len(terms)}
            active_groups = [group for group in groups if group.id in terms_by_group]
            weekly_scope.append((week, active_groups, terms_by_group, archived_by_week.get(week, set())))

    # Revisit weeks after the main pass without moving its scheduled entries.
    total_steps = len(weekly_scope) * 2
    if progress:
        progress(0, total_steps)

    for completed, (week, active_groups, terms_by_group, archived_groups) in enumerate(weekly_scope, 1):
        if control and control.cancelled.is_set():
            return False, CANCELLED_GENERATION
        success, message = solve_global_week(
            db, week, active_groups, teachers, rooms, course_plans, rules,
            terms_by_group=terms_by_group, archived=archived_groups, date_range=date_range,
        )
        if not success:
            diagnostics.reason, diagnostics.week = "weekly_solve_failed", week
            return False, message
        if progress:
            progress(completed, total_steps)

    for completed, (week, active_groups, terms_by_group, archived_groups) in enumerate(reversed(weekly_scope), len(weekly_scope) + 1):
        if control and control.cancelled.is_set():
            return False, CANCELLED_GENERATION
        success, message = solve_global_week(
            db, week, active_groups, teachers, rooms, course_plans, rules,
            strict_load=False, terms_by_group=terms_by_group, archived=archived_groups, supplement=True, date_range=date_range,
        )
        if not success:
            diagnostics.reason, diagnostics.week = "weekly_supplement_failed", week
            return False, message
        if progress:
            progress(completed, total_steps)

    count = sum(1 for _ in replaceable_entries())
    if not count:
        diagnostics.reason = "no_lessons_placed"
        scope = "На выбранные даты" if date_range else "В выбранных семестрах"
        return False, f"{scope} не удалось поставить ни одного занятия. Проверьте остаток часов, правила и доступность преподавателей. Расписание не изменено."
    if date_range:
        start, end = date_range
        result = f"С {start:%d.%m.%Y} по {end:%d.%m.%Y} размещено занятий: {count}. Архивные недели пропущены."
    else:
        selected = f"{term_number}-го семестра" if term_number else "всех открытых семестров"
        result = f"Расписание создано для {selected} учебного года «{year.name}» до {max(week_buckets)}-й календарной недели."

    shortages = []
    consumed = consumed_hours_by_plan(db, {term.id for term in unlocked_terms})
    for plan in course_plans:
        if not bool(getattr(plan, "auto_schedule", True)):
            continue
        missing = max(0, group_plan_hours(plan) - consumed[plan.id])
        if missing:
            diagnostics.unplaced_hours += missing
            group = next((item for item in groups if item.id == plan.group_id), None)
            shortages.append(f"Гр. {group.number if group else plan.group_id}, {plan.subject_name}: не доставлено {missing} ч.")

    if group_ids is not None:
        numbers = ", ".join(map(str, sorted(group.number or group.id for group in groups if group.id in group_ids)))
        result += f" Группы: {numbers}."
    if force and not prepared.ready:
        diagnostics.checks = tuple(check["key"] for check in prepared.checks if not check["ok"])
        skipped = [check["detail"] for check in prepared.checks if not check["ok"]]
        result += "\n\nПропущены семестры или предметы с проблемами. Их расписание сохранено.\n" + "\n".join(skipped)
    if shortages:
        result += "\n\nНЕДОСТАВЛЕННЫЕ ЧАСЫ — измените планы вручную:\n" + "\n".join(shortages)
    return True, result
