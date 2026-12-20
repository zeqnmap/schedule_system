from sqlalchemy import JSON, CheckConstraint, Column, Integer, String, Boolean, Date, ForeignKey, DateTime, Table, Text
from sqlalchemy.orm import relationship
from .database import Base
from .schedule_slots import MAX_GRID_SLOTS


class ScheduleGridSettings(Base):
    __tablename__ = "schedule_grid_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="schedule_grid_settings_single_row"),
        CheckConstraint(f"default_slots BETWEEN 1 AND {MAX_GRID_SLOTS}", name="schedule_grid_settings_slot_range"),
    )
    id = Column(Integer, primary_key=True)
    default_slots = Column(Integer, nullable=False)

class Room(Base):
    __tablename__ = "rooms"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True)
    # Number of independent groups that can use this resource in one slot.
    # It is intentionally a resource property, not a naming convention.
    max_simultaneous_groups = Column(Integer, default=1, nullable=False)

class Teacher(Base):
    __tablename__ = "teachers"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    room_id = Column(Integer, ForeignKey("rooms.id"), nullable=True)
    max_hours_per_week = Column(Integer, default=30)
    is_active = Column(Boolean, default=True)
    on_vacation = Column(Boolean, default=False)
    is_sick = Column(Boolean, default=False)
    working_days = Column(String, default="1,2,3,4,5", nullable=False)
    vacation_weeks = Column(String, default="", nullable=False)

    room = relationship("Room")
    course_plans_primary = relationship("CoursePlan", foreign_keys="[CoursePlan.teacher_id]", back_populates="teacher")
    course_plans_secondary = relationship("CoursePlan", foreign_keys="[CoursePlan.teacher2_id]", back_populates="teacher2")

class Group(Base):
    __tablename__ = "groups"
    id = Column(Integer, primary_key=True, index=True)
    number = Column(Integer, unique=True, index=True)
    course = Column(Integer, default=1)
    has_saturday = Column(Boolean, default=False)
    weekly_hours = Column(Integer, default=30)
    semester_weeks = Column(Integer, default=20)
    curator_teacher_id = Column(Integer, ForeignKey("teachers.id"), nullable=True)
    curator_room_name = Column(String, nullable=True)

    course_plans = relationship("CoursePlan", back_populates="group")
    schedule_entries = relationship("ScheduleEntry", back_populates="group")
    curator_teacher = relationship("Teacher", foreign_keys=[curator_teacher_id])
    terms = relationship("GroupTerm", back_populates="group", cascade="all, delete-orphan")

class CoursePlan(Base):
    __tablename__ = "course_plans"
    id = Column(Integer, primary_key=True, index=True)
    subject_name = Column(String)
    total_hours = Column(Integer)
    max_weekly_hours = Column(Integer, default=4)
    group_id = Column(Integer, ForeignKey("groups.id"))
    teacher_id = Column(Integer, ForeignKey("teachers.id"), nullable=True)
    teacher2_id = Column(Integer, ForeignKey("teachers.id"), nullable=True)
    teacher_hours = Column(Integer, nullable=True)
    teacher2_hours = Column(Integer, nullable=True)
    room_name = Column(String, nullable=True)
    room2_name = Column(String, nullable=True)
    term_id = Column(Integer, ForeignKey("group_terms.id"), nullable=True, index=True)
    academic_year_id = Column(Integer, ForeignKey("academic_years.id"), nullable=True, index=True)
    # These flags make generation policy explicit for every plan.  They avoid
    # inferring operational rules from a subject or room name.
    auto_schedule = Column(Boolean, default=True, nullable=False)
    requires_room = Column(Boolean, default=True, nullable=False)

    group = relationship("Group", back_populates="course_plans")
    teacher = relationship("Teacher", foreign_keys=[teacher_id])
    teacher2 = relationship("Teacher", foreign_keys=[teacher2_id])
    term = relationship("GroupTerm", back_populates="course_plans")

class ScheduleEntry(Base):
    __tablename__ = "schedule_entries"
    id = Column(Integer, primary_key=True, index=True)
    week_number = Column(Integer)
    day_of_week = Column(Integer)
    time_slot = Column(Integer)
    room_name = Column(String)
    teacher_id = Column(Integer, ForeignKey("teachers.id"), nullable=True)
    teacher2_id = Column(Integer, ForeignKey("teachers.id"), nullable=True)
    room2_name = Column(String, nullable=True)
    group_id = Column(Integer, ForeignKey("groups.id"))
    subject_name = Column(String)
    is_generated = Column(Boolean, default=False, nullable=False)
    term_id = Column(Integer, ForeignKey("group_terms.id"), nullable=True, index=True)
    academic_year_id = Column(Integer, ForeignKey("academic_years.id"), nullable=True, index=True)
    schedule_date = Column(Date, nullable=True, index=True)
    plan_id = Column(Integer, ForeignKey("course_plans.id"), nullable=True, index=True)

    group = relationship("Group", back_populates="schedule_entries")
    term = relationship("GroupTerm", back_populates="schedule_entries")


class AcademicYear(Base):
    __tablename__ = "academic_years"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    terms = relationship("GroupTerm", back_populates="academic_year")


class AcademicDayOff(Base):
    __tablename__ = "academic_days_off"
    id = Column(Integer, primary_key=True, index=True)
    academic_year_id = Column(Integer, ForeignKey("academic_years.id"), nullable=False, index=True)
    day_date = Column(Date, nullable=False, index=True)
    title = Column(String, nullable=True)


class GroupBreakDay(Base):
    """A calendar break for one group (practice, field activity, etc.)."""
    __tablename__ = "group_break_days"
    id = Column(Integer, primary_key=True, index=True)
    academic_year_id = Column(Integer, ForeignKey("academic_years.id"), nullable=False, index=True)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=False, index=True)
    day_date = Column(Date, nullable=False, index=True)
    title = Column(String, nullable=True)


class TeacherVacation(Base):
    __tablename__ = "teacher_vacations"
    id = Column(Integer, primary_key=True, index=True)
    teacher_id = Column(Integer, ForeignKey("teachers.id"), nullable=False, index=True)
    academic_year_id = Column(Integer, ForeignKey("academic_years.id"), nullable=False, index=True)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)


class GroupTerm(Base):
    __tablename__ = "group_terms"
    id = Column(Integer, primary_key=True, index=True)
    academic_year_id = Column(Integer, ForeignKey("academic_years.id"), nullable=False, index=True)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=False, index=True)
    term_number = Column(Integer, nullable=False)
    name = Column(String, nullable=False)
    weekly_hours_limit = Column(Integer, nullable=True)
    start_week = Column(Integer, nullable=False)
    weeks = Column(Integer, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    is_locked = Column(Boolean, default=False, nullable=False)
    start_date = Column(Date, nullable=True)
    end_date = Column(Date, nullable=True)
    academic_year = relationship("AcademicYear", back_populates="terms")
    group = relationship("Group", back_populates="terms")
    course_plans = relationship("CoursePlan", back_populates="term")
    schedule_entries = relationship("ScheduleEntry", back_populates="term")

class ArchivedWeek(Base):
    __tablename__ = "archived_weeks"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id"))
    week_number = Column(Integer)
    is_archived = Column(Boolean, default=False)
    academic_year_id = Column(Integer, ForeignKey("academic_years.id"), nullable=True, index=True)

class Subject(Base):
    __tablename__ = "subjects"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True)


def year_catalog_table(resource: str) -> Table:
    return Table(
        f"academic_year_{resource}", Base.metadata,
        Column("academic_year_id", ForeignKey("academic_years.id"), primary_key=True),
        Column("resource_id", ForeignKey(f"{resource}.id"), primary_key=True, index=True),
    )


YEAR_CATALOG_TABLES = {
    resource: year_catalog_table(resource)
    for resource in ("groups", "teachers", "rooms", "subjects")
}


class AlgorithmRule(Base):
    __tablename__ = "algorithm_rules"
    id = Column(Integer, primary_key=True, index=True)
    subject_name = Column(String, nullable=False, index=True)
    course = Column(Integer, nullable=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=True, index=True)
    term_number = Column(Integer, nullable=True, index=True)
    weekly_hours = Column(Integer, nullable=False)
    lesson_mode = Column(String, default="auto", nullable=False)
    is_required = Column(Boolean, default=True, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)

    group = relationship("Group")


class CuratorHour(Base):
    __tablename__ = "curator_hours"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=True, index=True)
    day_of_week = Column(Integer, nullable=False)
    time_slot = Column(Integer, nullable=False)
    duration = Column(Integer, default=1, nullable=False)
    room_name = Column(String, nullable=True)
    teacher_id = Column(Integer, ForeignKey("teachers.id"), nullable=True)
    hour_type = Column(String, default="curator", nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    group = relationship("Group")
    teacher = relationship("Teacher")


class GroupCuratorHourOverride(Base):
    """A group-specific override for one occurrence of a common curator hour."""
    __tablename__ = "group_curator_hour_overrides"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=False, index=True)
    curator_hour_id = Column(Integer, ForeignKey("curator_hours.id"), nullable=False, index=True)
    schedule_date = Column(Date, nullable=False, index=True)
    teacher_id = Column(Integer, ForeignKey("teachers.id"), nullable=True)
    room_name = Column(String, nullable=True)
    is_hidden = Column(Boolean, default=False, nullable=False)

    group = relationship("Group")
    curator_hour = relationship("CuratorHour")
    teacher = relationship("Teacher")


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    login = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, default="user", nullable=False)
    is_admin = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)


class UserSession(Base):
    __tablename__ = "user_sessions"
    token_hash = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at = Column(Integer, nullable=False, index=True)


class LoginRateLimit(Base):
    __tablename__ = "login_rate_limits"
    bucket_key = Column(String(64), primary_key=True)
    window_start = Column(Integer, nullable=False, index=True)
    attempts = Column(Integer, nullable=False)


class UserMFA(Base):
    __tablename__ = "user_mfa"
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    secret_encrypted = Column(String, nullable=True)
    pending_encrypted = Column(String, nullable=True)
    pending_expires = Column(Integer, nullable=True)
    last_counter = Column(Integer, nullable=True)


class GenerationJob(Base):
    __tablename__ = "generation_jobs"
    id = Column(Integer, primary_key=True, index=True)
    term_number = Column(Integer, nullable=True)
    status = Column(String, nullable=False, default="queued")
    completed = Column(Integer, nullable=False, default=0)
    total = Column(Integer, nullable=False, default=0)
    message = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)


class TelegramPublicationRequest(Base):
    __tablename__ = "telegram_publication_requests"
    user_id = Column(Integer, primary_key=True)
    request_key = Column(String(32), primary_key=True)
    scope = Column(Text, nullable=False)
    result = Column(JSON, nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    action = Column(String, nullable=False, index=True)
    method = Column(String, nullable=False)
    path = Column(String, nullable=False)
    status_code = Column(Integer, nullable=True)
    entity_type = Column(String, nullable=True)
    entity_id = Column(String, nullable=True)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False)
