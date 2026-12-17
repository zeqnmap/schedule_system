"""Initialize an isolated database with fictional groups and lessons."""

from datetime import date, timedelta
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import URL, create_engine, event
from sqlalchemy.orm import Session

from . import database, migrations, models, solver


def create_demo_database(target: Path) -> None:
    # Build on the same filesystem and publish only a completed database.
    with TemporaryDirectory(prefix='.elunavi-demo-', dir=target.parent) as temp:
        staged = Path(temp) / target.name
        staged.touch(mode=0o600)
        engine = create_engine(URL.create('sqlite', database=str(staged)))
        event.listen(engine, 'connect', database.enable_sqlite_foreign_keys)
        try:
            migrations.upgrade(engine)
            with Session(engine, autoflush=False) as db:
                seed_demo(db)
        finally:
            engine.dispose()

        try:
            os.link(staged, target)
        except FileExistsError:
            # Another startup has already published a database.
            return


def seed_demo(db: Session) -> None:
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    end = monday + timedelta(weeks=6, days=-1)
    year = models.AcademicYear(name='Демо', start_date=monday, end_date=end, is_active=True)
    db.add(year)
    db.flush()

    resources = []
    for index, name in enumerate(('Демо-математика', 'Демо-информатика'), start=1):
        room = models.Room(name=f'Демо-{index}')
        teacher = models.Teacher(name=f'Демо-преподаватель {index}', room=room)
        db.add_all([teacher, models.Subject(name=name)])
        resources.append((name, teacher, room))

    for number in (901, 902):
        group = models.Group(number=number, course=1, weekly_hours=20, semester_weeks=6)
        term = models.GroupTerm(
            group=group, academic_year_id=year.id, term_number=1, name='Демо-семестр',
            start_week=1, weeks=6, start_date=monday, end_date=end,
        )
        db.add(term)
        for name, teacher, room in resources:
            db.add(models.CoursePlan(
                group=group, term=term, academic_year_id=year.id, teacher=teacher,
                room_name=room.name, subject_name=name, total_hours=40, max_weekly_hours=8,
            ))
    db.commit()

    ok, message = solver.trigger_global_generation(
        db, academic_year_id=year.id, start_date=monday, end_date=monday + timedelta(days=1),
    )
    if not ok:
        raise SystemExit(f'elunavi: не удалось создать деморасписание. {message}')
    db.commit()
