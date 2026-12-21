from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import List, Literal, Optional
from datetime import date

from .course_hours import teacher_plan_allocations, unassigned_plan_hours
from .schedule_slots import MAX_GRID_SLOTS


class ScheduleGridSettingsBody(BaseModel):
    default_slots: int = Field(strict=True, ge=1, le=MAX_GRID_SLOTS)


class RoomBase(BaseModel):
    name: str
    max_simultaneous_groups: int = Field(default=1, ge=1, le=100)


class RoomCreate(RoomBase): pass


class RoomUpdate(RoomBase): pass


class RoomOut(RoomBase):
    id: int
    model_config = ConfigDict(from_attributes=True)


class GroupBase(BaseModel):
    number: int
    course: int = Field(default=1, ge=1)
    has_saturday: bool = False
    weekly_hours: int = 30
    semester_weeks: int = 20
    curator_teacher_id: Optional[int] = None
    curator_room_name: Optional[str] = None


class GroupCreate(GroupBase): pass


class GroupOut(GroupBase):
    id: int
    model_config = ConfigDict(from_attributes=True)


class GroupScheduleSetting(BaseModel):
    group_id: int
    weekly_hours: int = Field(ge=1, le=72)
    has_saturday: bool


class TeacherBase(BaseModel):
    name: str
    room_id: Optional[int] = None
    max_hours_per_week: int = 30
    is_active: bool = True
    on_vacation: bool = False
    is_sick: bool = False
    working_days: str = "1,2,3,4,5"
    vacation_weeks: str = ""


class TeacherCreate(TeacherBase): pass


class TeacherOut(TeacherBase):
    id: int
    room_name: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)


class TeacherVacationWeeks(BaseModel):
    weeks: List[int]


class CoursePlanBase(BaseModel):
    subject_name: str
    total_hours: int
    max_weekly_hours: int = 4
    teacher_id: Optional[int] = None
    group_id: int
    teacher2_id: Optional[int] = None
    teacher_hours: Optional[int] = None
    teacher2_hours: Optional[int] = None
    room_name: Optional[str] = None
    room2_name: Optional[str] = None
    term_id: Optional[int] = None
    academic_year_id: Optional[int] = None
    auto_schedule: bool = True
    requires_room: bool = True


class CoursePlanCreate(CoursePlanBase): pass


class CoursePlanOut(CoursePlanBase):
    id: int
    model_config = ConfigDict(from_attributes=True)

    @field_validator("total_hours", mode="before")
    @classmethod
    def default_legacy_total(cls, hours):
        return 0 if hours is None else hours

    @model_validator(mode="after")
    def normalize_legacy_allocation(self):
        if self.teacher2_id is not None and self.teacher_id == self.teacher2_id:
            self.teacher2_id = None
            self.teacher2_hours = None
        if self.teacher2_id is None and not unassigned_plan_hours(self):
            self.teacher_hours = teacher_plan_allocations(self).get(self.teacher_id)
            self.teacher2_hours = None
        return self


class ScheduleEntryBase(BaseModel):
    week_number: int = Field(ge=1, le=53)
    day_of_week: int = Field(ge=1, le=6)
    time_slot: int = Field(ge=1, le=MAX_GRID_SLOTS)
    room_name: str
    teacher_id: Optional[int] = None
    teacher2_id: Optional[int] = None
    room2_name: Optional[str] = None
    group_id: int
    subject_name: str
    term_id: Optional[int] = None
    academic_year_id: Optional[int] = None
    schedule_date: Optional[date] = None
    plan_id: Optional[int] = Field(default=None, gt=0)


class ScheduleEntryCreate(ScheduleEntryBase):
    overlap_plan_id: Optional[int] = Field(default=None, gt=0, exclude=True)


class ScheduleEntryOut(ScheduleEntryBase):
    id: int
    model_config = ConfigDict(from_attributes=True)


class ScheduleEntryUpdate(ScheduleEntryCreate): pass


class ScheduleDeleteScope(BaseModel):
    mode: Literal["generated", "manual", "all"] = "generated"
    academic_year_id: int
    group_ids: list[int] | None = Field(default=None, min_length=1)
    term_number: int | None = Field(default=None, ge=1)
    start_date: date | None = None
    end_date: date | None = None


class ScheduleDeletePreviewRequest(ScheduleDeleteScope):
    entry_offset: int | None = Field(default=None, ge=0)


class GeneratedScheduleDeleteRequest(ScheduleDeleteScope):
    password: str = Field(min_length=1)
    entry_ids: list[int] | None = Field(default=None, min_length=1)
    preview_token: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ArchivedWeekToggle(BaseModel):
    group_id: int
    week_number: int
    academic_year_id: int


class ArchivedWeekAllToggle(BaseModel):
    week_number: int
    academic_year_id: int


class ArchivedWeekOut(BaseModel):
    group_id: int
    week_number: int
    is_archived: bool

    model_config = ConfigDict(from_attributes=True)


class GroupTermBase(BaseModel):
    group_id: int
    academic_year_id: Optional[int] = None
    term_number: int
    name: str
    start_date: date
    end_date: date
    weeks: Optional[int] = None
    is_active: bool = True


class GroupTermCreate(GroupTermBase):
    weekly_hours_limit: Optional[int] = Field(default=None, ge=1, le=72)


class GroupTermOut(GroupTermBase):
    id: int
    academic_year_id: int
    start_week: int
    weeks: int
    is_locked: bool
    weekly_hours_limit: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class AcademicYearBase(BaseModel):
    name: str
    start_date: date
    end_date: date
    is_active: bool = True


class AcademicYearCreate(AcademicYearBase): pass


class AcademicYearOut(AcademicYearBase):
    id: int
    model_config = ConfigDict(from_attributes=True)


class AcademicYearListItem(AcademicYearOut):
    can_delete: bool


class AcademicDayOffCreate(BaseModel):
    academic_year_id: int
    day_date: date
    title: Optional[str] = None


class AcademicDayOffOut(AcademicDayOffCreate):
    id: int
    model_config = ConfigDict(from_attributes=True)


class GroupBreakDayCreate(BaseModel):
    academic_year_id: int
    group_id: int
    day_date: date
    title: Optional[str] = None


class GroupBreakDayOut(GroupBreakDayCreate):
    id: int
    model_config = ConfigDict(from_attributes=True)


class GroupBreakRangeCreate(BaseModel):
    academic_year_id: int
    group_id: int
    start_date: date
    end_date: date
    title: Optional[str] = None


class TeacherVacationCreate(BaseModel):
    teacher_id: int
    academic_year_id: int
    start_date: date
    end_date: date


class TeacherVacationOut(TeacherVacationCreate):
    id: int
    model_config = ConfigDict(from_attributes=True)


class SubjectBase(BaseModel): name: str


class SubjectCreate(SubjectBase): pass


class SubjectOut(SubjectBase):
    id: int
    model_config = ConfigDict(from_attributes=True)


class GenerateResponse(BaseModel):
    status: str
    message: str


class AlgorithmRuleBase(BaseModel):
    subject_name: str
    course: Optional[int] = None
    group_id: Optional[int] = None
    term_number: Optional[int] = None
    weekly_hours: int
    lesson_mode: str = "auto"
    is_required: bool = True
    is_active: bool = True


class AlgorithmRuleCreate(AlgorithmRuleBase): pass


class AlgorithmRuleOut(AlgorithmRuleBase):
    id: int
    model_config = ConfigDict(from_attributes=True)


class CuratorHourCreate(BaseModel):
    day_of_week: int
    time_slot: int
    duration: int = 1
    group_id: Optional[int] = None
    room_name: Optional[str] = None
    teacher_id: Optional[int] = None
    hour_type: str = "curator"


class CuratorHourOut(CuratorHourCreate):
    id: int
    group_id: Optional[int] = None
    is_active: bool = True

    model_config = ConfigDict(from_attributes=True)


class GroupCuratorHourOverrideCreate(BaseModel):
    schedule_date: date
    teacher_id: Optional[int] = None
    room_name: Optional[str] = None
    is_hidden: bool = False


class GroupCuratorHourOverrideOut(GroupCuratorHourOverrideCreate):
    id: int
    group_id: int
    curator_hour_id: int

    model_config = ConfigDict(from_attributes=True)


class LoginRequest(BaseModel):
    login: str = Field(max_length=256)
    password: str = Field(max_length=1024)
    code: Optional[str] = Field(default=None, max_length=6)


class MFASetupRequest(BaseModel):
    password: str = Field(max_length=1024)


class MFACodeRequest(BaseModel):
    code: str = Field(max_length=6)


class MFADisableRequest(BaseModel):
    password: str = Field(max_length=1024)
    code: str = Field(max_length=6)


class UserCreate(BaseModel):
    login: str
    password: str
    role: Literal["admin", "user"] = "user"


class UserUpdate(BaseModel):
    password: Optional[str] = None
    role: Optional[Literal["admin", "user"]] = None
    is_active: Optional[bool] = None


class UserOut(BaseModel):
    id: int
    login: str
    role: str
    is_active: bool

    model_config = ConfigDict(from_attributes=True)
