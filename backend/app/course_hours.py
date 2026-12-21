"""Shared rules for the group plan and each teacher's workload."""


def group_plan_hours(plan) -> int:
    return max(0, plan.total_hours or 0)


def unassigned_plan_hours(plan) -> int:
    # The Excel importer stores unresolved hours in the empty second position.
    if plan.teacher2_id is not None:
        return 0
    return max(0, plan.teacher2_hours or 0)


def teacher_plan_allocations(plan) -> dict[int, int]:
    total = group_plan_hours(plan)
    primary, secondary = plan.teacher_id, plan.teacher2_id
    if primary is not None and secondary in (None, primary):
        hours = plan.teacher_hours if unassigned_plan_hours(plan) else None
        return {primary: total if hours is None else max(0, hours)}
    if primary is None and secondary is not None:
        return {secondary: total}
    return {
        teacher_id: total if hours is None else max(0, hours)
        for teacher_id, hours in ((primary, plan.teacher_hours), (secondary, plan.teacher2_hours))
        if teacher_id is not None
    }


def equal_group_and_teacher_hours(total: int, allocations) -> bool:
    return all(hours == total for hours in allocations)


def supports_automatic_hours(plan) -> bool:
    """The solver assigns the same teachers to every hour of a course plan."""
    return not unassigned_plan_hours(plan) and equal_group_and_teacher_hours(
        group_plan_hours(plan), teacher_plan_allocations(plan).values(),
    )


def lesson_teacher_ids(entry) -> set[int]:
    """One hour per distinct teacher on a lesson, including substitutions."""
    return {entry.teacher_id, entry.teacher2_id} - {None}
