from __future__ import annotations

import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("ADMIN_LOGIN", "test-owner")
os.environ.setdefault("ADMIN_PASSWORD", "test-password-123")
os.environ.setdefault("SESSION_SECRET", "schedule-test-session-secret")
os.environ.setdefault("SCHEDULE_DATABASE_URL", f"sqlite:///{Path(tempfile.gettempdir()) / 'schedule-system-test-import.db'}")

from fastapi import HTTPException
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from reportlab.pdfgen import canvas
from pypdf import PdfReader

from backend.app import database, models, schemas, solver, migrations
migrations.upgrade(database.engine)
from backend.app import main


class CsrfTestClient(TestClient):
    def request(self, method, url, **kwargs):
        if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            token = super().request("GET", "/auth/csrf").json()["token"]
            headers = dict(kwargs.pop("headers", {}) or {})
            headers.setdefault("X-CSRF-Token", token)
            kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


class ScheduleSystemTests(unittest.TestCase):
    def test_production_configuration_error_identifies_invalid_setting_without_secret(self):
        with patch.dict(os.environ, {'APP_ENV': 'production', 'ADMIN_PASSWORD': 'valid-test',
                                     'SESSION_SECRET': 'short-secret', 'BOT_SHARED_SECRET': 'test-secret'}):
            with self.assertRaises(RuntimeError) as error:
                main.validate_security_configuration()
        self.assertIn('SESSION_SECRET', str(error.exception))
        self.assertNotIn('short-secret', str(error.exception))

    def test_health_checks_database_without_authentication(self):
        self.client.cookies.clear()
        healthy = self.client.get('/health')
        self.assertEqual(healthy.status_code, 200)
        self.assertEqual(healthy.json(), {'status': 'ok'})

        class BrokenDatabase:
            def execute(self, *_args):
                from sqlalchemy.exc import OperationalError
                raise OperationalError('query', {}, Exception('unavailable'))

        previous_override = main.app.dependency_overrides[database.get_db]
        main.app.dependency_overrides[database.get_db] = lambda: BrokenDatabase()
        try:
            failed = self.client.get('/health')
            self.assertEqual(failed.status_code, 503)
        finally:
            main.app.dependency_overrides[database.get_db] = previous_override

    def test_login_throttle_persists_and_ignores_spoofed_forwarded_for(self):
        from backend.app.security import LOGIN_PAIR_LIMIT
        data = {"login": "unknown-user", "password": "wrong"}
        for i in range(LOGIN_PAIR_LIMIT):
            response = self.client.post("/auth/login", json=data, headers={"X-Forwarded-For": f"198.51.100.{i}"})
            self.assertEqual(response.status_code, 401)
        with CsrfTestClient(main.app) as another_worker:
            response = another_worker.post("/auth/login", json=data, headers={"X-Forwarded-For": "203.0.113.1"})
            self.assertEqual(response.status_code, 429)
            self.assertGreater(int(response.headers["retry-after"]), 0)
        failures = self.db.query(models.AuditLog).filter_by(action="login_failed").all()
        self.assertEqual(len(failures), LOGIN_PAIR_LIMIT)
        self.assertTrue(all("wrong" not in (row.details or "") for row in failures))
        self.assertEqual(self.db.query(models.AuditLog).filter_by(action="login_throttled").count(), 1)
        # A different peer is not locked out just because it entered the same login.
        with CsrfTestClient(main.app, client=("different-peer", 1234)) as other:
            self.assertEqual(other.post("/auth/login", json=data).status_code, 401)

    def test_login_throttle_is_atomic_across_concurrent_database_sessions(self):
        from concurrent.futures import ThreadPoolExecutor
        from backend.app.security import LOGIN_PAIR_LIMIT, consume_login_attempt

        def attempt(_):
            with self.Session() as session:
                return consume_login_attempt(session, "concurrent-peer", "target")[0]

        with ThreadPoolExecutor(max_workers=8) as executor:
            outcomes = list(executor.map(attempt, range(16)))
        self.assertEqual(sum(outcomes), LOGIN_PAIR_LIMIT)

    def test_totp_enrollment_login_replay_and_disable(self):
        import time
        import pyotp
        admin = self.db.get(models.User, 1)
        admin.password_hash = main.hash_password("admin-password")
        self.db.commit()
        self.assertFalse(self.client.get("/auth/mfa/status").json()["enabled"])
        self.assertEqual(TestClient.request(self.client, "POST", "/auth/mfa/setup", json={"password": "admin-password"}).status_code, 403)
        self.assertEqual(self.client.post("/auth/mfa/setup", json={"password": "wrong"}).status_code, 401)
        setup = self.client.post("/auth/mfa/setup", json={"password": "admin-password"})
        self.assertEqual(setup.status_code, 200, setup.text)
        self.assertEqual(setup.headers["cache-control"], "no-store")
        secret = setup.json()["secret"]
        record = self.db.get(models.UserMFA, admin.id)
        self.assertNotIn(secret, record.pending_encrypted)
        now = int(time.time())
        invalid = next(code for code in ("000000", "111111", "222222", "333333")
                       if code not in {pyotp.TOTP(secret).at(now + offset) for offset in (-30, 0, 30)})
        self.assertEqual(self.client.post("/auth/mfa/confirm", json={"code": invalid}).status_code, 401)
        self.assertEqual(self.client.post("/auth/mfa/confirm", json={"code": pyotp.TOTP(secret).at(now)}).status_code, 200)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.clear()
        login = {"login": "test-admin", "password": "admin-password"}
        self.assertEqual(self.client.post("/auth/login", json=login).status_code, 401)
        login["code"] = pyotp.TOTP(secret).at(now + 30)
        with patch("backend.app.security.time.time", return_value=now + 30):
            self.assertEqual(self.client.post("/auth/login", json=login).status_code, 200)
            self.assertEqual(self.client.post("/auth/login", json=login).status_code, 401)
        with patch("backend.app.security.time.time", return_value=now + 60):
            response = self.client.post("/auth/mfa/disable", json={"password": "admin-password", "code": pyotp.TOTP(secret).at(now + 60)})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)

    def session_token(self, user_id):
        token = main.make_session(user_id, self.db)
        self.db.commit()
        return token

    def test_application_pages_send_strict_script_policy(self):
        for path in ("/html/login.html", "/html/index.html", "/groups/", "/missing-path"):
            with self.subTest(path=path):
                response = self.client.get(path)
                policy = response.headers["content-security-policy"]
                self.assertIn("script-src 'self';", policy)
                self.assertNotIn("'unsafe-eval'", policy)
                self.assertIn("object-src 'none'", policy)
                self.assertIn("frame-ancestors 'none'", policy)
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertEqual(response.headers["x-frame-options"], "DENY")

    def test_csrf_rejects_missing_forged_and_cross_origin_requests(self):
        self.fixture()
        token_response = TestClient.request(self.client, "GET", "/auth/csrf")
        self.assertEqual(token_response.headers["cache-control"], "no-store")
        token = token_response.json()["token"]
        payload = {"name": "CSRF room"}
        for headers in (
            {},
            {"X-CSRF-Token": "0" * 64},
            {"X-CSRF-Token": token, "Origin": "https://attacker.example"},
            {"X-CSRF-Token": token, "Origin": "http://testserver.attacker.example"},
            {"X-CSRF-Token": token, "Origin": "https://testserver"},
            {"X-CSRF-Token": token, "Sec-Fetch-Site": "cross-site"},
        ):
            with self.subTest(headers=headers):
                response = TestClient.request(self.client, "POST", "/rooms/", json=payload, headers=headers)
                self.assertEqual(response.status_code, 403, response.text)
        self.assertFalse(self.db.query(models.Room).filter_by(name="CSRF room").first())
        response = TestClient.request(self.client, "POST", "/rooms/", json=payload,
                                      headers={"X-CSRF-Token": token, "Origin": "http://testserver"})
        self.assertEqual(response.status_code, 200, response.text)

    def test_csrf_token_is_bound_to_session_and_covers_login_and_logout(self):
        token = TestClient.request(self.client, "GET", "/auth/csrf").json()["token"]
        for path in ("/auth/login", "/auth/logout"):
            response = TestClient.request(self.client, "POST", path, json={})
            self.assertEqual(response.status_code, 403)
        other = models.User(login="another-session", password_hash="unused", role="user", is_active=True)
        self.db.add(other)
        self.db.commit()
        self.client.cookies.set("schedule_session", self.session_token(other.id))
        response = TestClient.request(self.client, "POST", "/auth/logout", headers={"X-CSRF-Token": token})
        self.assertEqual(response.status_code, 403)
        fresh = TestClient.request(self.client, "GET", "/auth/csrf").json()["token"]
        self.assertNotEqual(token, fresh)
        response = TestClient.request(self.client, "POST", "/auth/logout", headers={"X-CSRF-Token": fresh})
        self.assertEqual(response.status_code, 200)

    def test_cross_origin_requests_never_receive_cors_permission(self):
        for origin in ("https://attacker.example", "null", "http://testserver.attacker.example"):
            with self.subTest(origin=origin):
                for path in ("/groups/", "/auth/login"):
                    response = self.client.options(path, headers={
                        "Origin": origin,
                        "Access-Control-Request-Method": "POST",
                        "Access-Control-Request-Headers": "content-type,authorization",
                    })
                    self.assertNotIn("access-control-allow-origin", response.headers)
                    self.assertNotIn("access-control-allow-credentials", response.headers)
                response = self.client.get("/groups/", headers={"Origin": origin})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("access-control-allow-origin", response.headers)
                self.assertNotIn("access-control-allow-credentials", response.headers)

    def test_same_origin_and_non_browser_requests_still_work(self):
        for headers in ({}, {"Origin": "http://testserver"}):
            with self.subTest(headers=headers):
                response = self.client.get("/groups/", headers=headers)
                self.assertEqual(response.status_code, 200)

    def test_weekly_teacher_workload_counts_scheduled_lessons_and_curator_hours(self):
        item = self.fixture()
        second = models.Teacher(name="Second", max_hours_per_week=20)
        item.group.curator_teacher_id = item.teacher.id
        self.db.add(second); self.db.flush()
        for day, lesson_date in ((2, date(2026, 9, 1)), (3, date(2026, 9, 2)), (2, date(2026, 9, 8))):
            self.db.add(models.ScheduleEntry(group_id=item.group.id, term_id=item.term.id,
                academic_year_id=item.year.id, week_number=1 if day == 3 or lesson_date.day == 1 else 2,
                day_of_week=day, time_slot=1, schedule_date=lesson_date, room_name="101",
                subject_name="Математика", teacher_id=item.teacher.id, teacher2_id=second.id))
        hour = models.CuratorHour(day_of_week=4, time_slot=1, duration=1, is_active=True)
        self.db.add(hour)
        self.db.commit()
        response = self.client.get('/teachers-workload/week', params={'week_start': '2026-08-31'})
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row['id']: row for row in response.json()}
        self.assertEqual((rows[item.teacher.id]['lesson_hours'], rows[item.teacher.id]['curator_hours'], rows[item.teacher.id]['week_hours']), (2, 1, 3))
        self.assertEqual((rows[second.id]['lesson_hours'], rows[second.id]['week_hours']), (2, 2))
        self.assertEqual(rows[item.teacher.id]['subjects'], [{'name': 'Математика', 'hours': 2}])
        self.db.add(models.GroupCuratorHourOverride(group_id=item.group.id, curator_hour_id=hour.id,
            schedule_date=date(2026, 9, 3), is_hidden=True))
        self.db.commit()
        hidden = self.client.get('/teachers-workload/week', params={'week_start': '2026-08-31'}).json()
        self.assertEqual(next(row for row in hidden if row['id'] == item.teacher.id)['week_hours'], 2)
        self.assertEqual(self.client.get('/teachers-workload/week', params={'week_start': '2026-09-01'}).status_code, 400)

    def test_progress_separates_past_future_and_legacy_dates(self):
        item = self.fixture()
        for day, slot, lesson_date in ((1, 1, date(2026, 8, 31)), (2, 1, date(2026, 9, 1)), (3, 1, None)):
            self.db.add(models.ScheduleEntry(group_id=item.group.id, term_id=item.term.id,
                academic_year_id=item.year.id, week_number=1, day_of_week=day, time_slot=slot,
                schedule_date=lesson_date, room_name="101", subject_name=item.plan.subject_name))
        self.db.commit()
        response = self.client.get("/plans-progress/", params={"term_id": item.term.id, "as_of": "2026-09-01"})
        self.assertEqual(response.status_code, 200)
        progress = response.json()[0]
        self.assertEqual((progress["completed_hours"], progress["future_hours"], progress["undated_hours"]), (2, 1, 0))
        self.assertEqual(progress["scheduled_hours"], 3)

    def test_failed_generation_preserves_existing_schedule_for_both_endpoints(self):
        item = self.fixture()
        entry = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            week_number=1, day_of_week=2, time_slot=1, room_name="101",
            subject_name="Математика", is_generated=True,
        )
        self.db.add(entry)
        self.db.commit()
        entry_id = entry.id

        def fail_after_progress(db, **kwargs):
            db.query(models.ScheduleEntry).filter_by(id=entry_id).delete()
            db.flush()
            if kwargs.get("progress"):
                kwargs["progress"](0, 2)
                kwargs["progress"](1, 2)
            return False, "Ошибка расчёта"

        with patch.object(solver, "trigger_global_generation", side_effect=fail_after_progress):
            for endpoint in ("/generate_schedule/", "/generate_schedule/stream"):
                response = self.client.post(endpoint)
                self.assertEqual(response.status_code, 400 if endpoint.endswith("/") else 200)
                if endpoint.endswith("stream"):
                    self.assertIn('"ok": false', response.text)
                self.db.expire_all()
                self.assertIsNotNone(self.db.get(models.ScheduleEntry, entry_id))
                self.assertEqual(self.db.query(models.GenerationJob).order_by(models.GenerationJob.id.desc()).first().status, "failed")

    def test_generation_lock_released_when_job_creation_fails(self):
        for endpoint in ("/generate_schedule/", "/generate_schedule/stream"):
            with self.subTest(endpoint=endpoint):
                with patch.object(main, "create_generation_job", side_effect=RuntimeError("database failure")):
                    with self.assertRaisesRegex(RuntimeError, "database failure"):
                        self.client.post(endpoint)
                self.assertTrue(main.generation_lock.acquire(blocking=False))
                main.generation_lock.release()
                with patch.object(solver, "trigger_global_generation", return_value=(True, "ok")):
                    retry = self.client.post(endpoint)
                self.assertEqual(retry.status_code, 200)
                if endpoint.endswith('/stream'):
                    self.assertIn('"ok": true', retry.text)
                else:
                    self.assertEqual(retry.json()['status'], 'success')

    def test_stream_generation_lock_released_when_thread_cannot_start(self):
        with patch.object(main.threading.Thread, "start", side_effect=RuntimeError("thread failure")):
            with self.assertRaisesRegex(RuntimeError, "thread failure"):
                self.client.post("/generate_schedule/stream")
        self.assertTrue(main.generation_lock.acquire(blocking=False))
        main.generation_lock.release()

    def test_stream_generation_reports_failure_if_worker_session_fails(self):
        import threading
        original_factory = database.SessionLocal

        def fail_only_in_worker():
            if threading.current_thread().name == 'elunavi-generation':
                raise RuntimeError('session failure')
            return original_factory()

        with patch.object(database, "SessionLocal", side_effect=fail_only_in_worker):
            response = self.client.post('/generate_schedule/stream')
        self.assertEqual(response.status_code, 200)
        self.assertIn('"ok": false', response.text)
        self.assertTrue(main.generation_lock.acquire(blocking=False))
        main.generation_lock.release()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_engine(
            f"sqlite:///{Path(self.temp.name) / 'test.db'}",
            connect_args={"check_same_thread": False},
        )
        models.Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self.db = self.Session()
        self.original_session_factory = database.SessionLocal
        database.SessionLocal = self.Session
        self.original_solver_solve = solver.cp_model.CpSolver.Solve

        def solve_feasibility_only(instance, model, *args, **kwargs):
            instance.parameters.max_time_in_seconds = 2
            instance.parameters.num_search_workers = 2
            return self.original_solver_solve(instance, model, *args, **kwargs)

        solver.cp_model.CpSolver.Solve = solve_feasibility_only

        def override_db():
            session = self.Session()
            try:
                yield session
            finally:
                session.close()

        self.original_main_overrides = dict(main.app.dependency_overrides)
        main.app.dependency_overrides[database.get_db] = override_db
        self.client = CsrfTestClient(main.app)
        admin = models.User(
            login="test-admin", password_hash="unused", role="admin",
            is_admin=False, is_active=True,
        )
        self.db.add(admin)
        self.db.commit()
        self.client.cookies.set("schedule_session", self.session_token(admin.id))

    def tearDown(self):
        self.client.close()
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(self.original_main_overrides)
        database.SessionLocal = self.original_session_factory
        solver.cp_model.CpSolver.Solve = self.original_solver_solve
        self.db.close()
        self.engine.dispose()
        self.temp.cleanup()

    def fixture(self, with_plan=True):
        room = models.Room(name="101")
        teacher = models.Teacher(name="Преподаватель", max_hours_per_week=20)
        group = models.Group(number=345, course=1, weekly_hours=4, semester_weeks=1)
        year = models.AcademicYear(
            name="2026-2027", start_date=date(2026, 9, 1),
            end_date=date(2027, 8, 31), is_active=True,
        )
        self.db.add_all([room, teacher, group, year])
        self.db.flush()
        term = models.GroupTerm(
            academic_year_id=year.id, group_id=group.id, term_number=1,
            name="1 семестр", start_week=1, weeks=1,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 7),
            is_active=True, is_locked=False,
        )
        self.db.add(term)
        self.db.flush()
        plan = None
        if with_plan:
            plan = models.CoursePlan(
                subject_name="Математика", total_hours=2, max_weekly_hours=2,
                group_id=group.id, teacher_id=teacher.id, room_name=room.name,
                term_id=term.id, academic_year_id=year.id,
            )
            self.db.add(plan)
        self.db.commit()
        return SimpleNamespace(room=room, teacher=teacher, group=group, year=year, term=term, plan=plan)

    def test_schema_migration_is_recorded_and_idempotent(self):
        engine = create_engine(
            f"sqlite:///{Path(self.temp.name) / 'migration.db'}",
            connect_args={"check_same_thread": False},
        )
        try:
            self.assertTrue(migrations.upgrade(engine))
            self.assertEqual(migrations.current_revision(engine), migrations.CURRENT_REVISION)
            self.assertFalse(migrations.upgrade(engine))
            self.assertEqual(migrations.current_revision(engine), migrations.CURRENT_REVISION)
        finally:
            engine.dispose()

    def test_session_migration_preserves_existing_users(self):
        from sqlalchemy import text
        engine = create_engine(f"sqlite:///{Path(self.temp.name) / 'old-schema.db'}")
        try:
            models.Base.metadata.create_all(engine)
            with engine.begin() as connection:
                connection.execute(text("DROP TABLE user_sessions"))
                connection.execute(text("CREATE TABLE schema_migrations (version VARCHAR PRIMARY KEY, applied_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL)"))
                connection.execute(text("INSERT INTO schema_migrations(version) VALUES ('0005_term_weekly_hours_limit')"))
                connection.execute(text("INSERT INTO users (id, login, password_hash, role, is_admin, is_active) VALUES (10, 'existing', 'hash', 'user', 0, 1)"))
            self.assertTrue(migrations.upgrade(engine))
            self.assertFalse(migrations.upgrade(engine))
            with engine.connect() as connection:
                self.assertEqual(connection.execute(text("SELECT login, password_hash FROM users WHERE id=10")).one(), ("existing", "hash"))
                self.assertEqual(connection.execute(text("SELECT COUNT(*) FROM user_sessions")).scalar_one(), 0)
        finally:
            engine.dispose()

    def test_legacy_admin_keeps_owner_access_when_role_column_is_added(self):
        from sqlalchemy import text
        engine = create_engine(f"sqlite:///{Path(self.temp.name) / 'legacy-admin.db'}")
        try:
            models.Base.metadata.create_all(engine)
            with engine.begin() as connection:
                connection.execute(text("DROP TABLE users"))
                connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, login VARCHAR NOT NULL, password_hash VARCHAR NOT NULL, is_admin BOOLEAN NOT NULL, is_active BOOLEAN NOT NULL)"))
                connection.execute(text("INSERT INTO users VALUES (1, 'old-admin', 'hash', 1, 1), (2, 'old-user', 'hash', 0, 1)"))
            migrations.upgrade(engine)
            with engine.connect() as connection:
                rows = connection.execute(text("SELECT id, role, is_admin FROM users ORDER BY id")).all()
            self.assertEqual(rows, [(1, 'owner', 1), (2, 'user', 0)])
        finally:
            engine.dispose()

    def test_require_current_rejects_unmigrated_engine(self):
        from sqlalchemy import create_engine
        engine = create_engine("sqlite:///:memory:")
        try:
            with self.assertRaisesRegex(RuntimeError, "Run `python -m backend.app.migrate`"):
                migrations.require_current(engine)
        finally:
            engine.dispose()

    def test_password_hash_verifies_only_original_password(self):
        encoded = main.hash_password("a-long-test-password")
        self.assertTrue(main.verify_password("a-long-test-password", encoded))
        self.assertFalse(main.verify_password("incorrect", encoded))
        self.assertFalse(main.verify_password("broken", "not-a-hash"))

    def test_session_is_accepted_and_tampering_rejected(self):
        user = models.User(id=41, login="session-user", password_hash="unused", is_active=True)
        self.db.add(user)
        self.db.commit()
        token = self.session_token(41)
        request = SimpleNamespace(cookies={"schedule_session": token})
        self.assertEqual(main.current_user(request, self.db).id, 41)
        request.cookies["schedule_session"] = token[:-1] + ("0" if token[-1] != "0" else "1")
        with self.assertRaises(HTTPException) as raised:
            main.current_user(request, self.db)
        self.assertEqual(raised.exception.status_code, 401)

    def test_login_sets_http_only_session_and_wrong_password_is_rejected(self):
        self.db.add(models.User(
            login="dispatch", password_hash=main.hash_password("secure-pass"),
            role="admin", is_active=True,
        ))
        self.db.commit()
        response = self.client.post("/auth/login", json={"login": "dispatch", "password": "secure-pass"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertEqual(response.json()["role"], "admin")
        wrong = self.client.post("/auth/login", json={"login": "dispatch", "password": "wrong-pass"})
        self.assertEqual(wrong.status_code, 401)

    def test_logout_revokes_copied_cookie_but_not_other_sessions(self):
        token = self.client.cookies.get("schedule_session")
        second = self.session_token(1)
        self.assertNotEqual(token, second)
        self.assertEqual(self.client.post("/auth/logout").status_code, 200)
        self.client.cookies.set("schedule_session", token)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("schedule_session", second)
        self.assertEqual(self.client.get("/auth/me").status_code, 200)

    def test_real_logins_create_independent_sessions(self):
        self.db.add(models.User(login="multi-login", password_hash=main.hash_password("long-password"), role="user", is_active=True))
        self.db.commit()
        self.client.cookies.clear()
        data = {"login": "multi-login", "password": "long-password"}
        self.assertEqual(self.client.post("/auth/login", json=data).status_code, 200)
        first = self.client.cookies.get("schedule_session")
        self.assertEqual(self.client.post("/auth/login", json=data).status_code, 200)
        second = self.client.cookies.get("schedule_session")
        self.assertNotEqual(first, second)
        self.assertEqual(self.client.post("/auth/logout").status_code, 200)
        self.client.cookies.set("schedule_session", second, domain="testserver.local")
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("schedule_session", first, domain="testserver.local")
        self.assertEqual(self.client.get("/auth/me").status_code, 200)

    def test_password_change_and_block_revoke_all_sessions(self):
        owner = models.User(login="owner-revocation", password_hash="unused", role="owner", is_active=True)
        target = models.User(login="target-revocation", password_hash=main.hash_password("old-password"), role="user", is_active=True)
        self.db.add_all([owner, target])
        self.db.commit()
        tokens = [self.session_token(target.id), self.session_token(target.id)]
        self.client.cookies.set("schedule_session", self.session_token(owner.id))
        response = self.client.put(f"/users/{target.id}", json={"password": "new-password"})
        self.assertEqual(response.status_code, 200, response.text)
        owner_token = self.client.cookies.get("schedule_session")
        for token in tokens:
            self.client.cookies.set("schedule_session", token)
            self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("schedule_session", owner_token)
        fresh = self.session_token(target.id)
        self.assertEqual(self.client.put(f"/users/{target.id}", json={"is_active": False}).status_code, 200)
        self.assertEqual(self.client.put(f"/users/{target.id}", json={"is_active": True}).status_code, 200)
        self.client.cookies.set("schedule_session", fresh)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)

    def test_expired_and_legacy_sessions_are_rejected_and_tokens_are_hashed(self):
        import hashlib
        import time
        token = self.client.cookies.get("schedule_session")
        stored = self.db.get(models.UserSession, hashlib.sha256(token.encode()).hexdigest())
        self.assertIsNotNone(stored)
        self.assertNotEqual(stored.token_hash, token)
        stored.expires_at = int(time.time()) - 1
        self.db.commit()
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("schedule_session", "1:123456:" + "a" * 64)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)

    def test_same_origin_schedule_write_reaches_validation_instead_of_middleware(self):
        response = self.client.post(
            "/schedule/",
            headers={"Origin": "http://testserver"},
            json={},
        )
        self.assertEqual(response.status_code, 422)

    def test_editor_cannot_modify_reference_data(self):
        editor = models.User(login="read-only", password_hash="unused", role="user", is_active=True)
        self.db.add(editor)
        self.db.commit()
        self.client.cookies.set("schedule_session", self.session_token(editor.id))
        denied = self.client.post("/rooms/", json={"name": "101"})
        self.assertEqual(denied.status_code, 403)
        denied = self.client.post("/subjects/", json={"name": "Математика"})
        self.assertEqual(denied.status_code, 403)

    def test_reference_and_course_plan_crud(self):
        item = self.fixture(with_plan=False)
        room = self.client.post("/rooms/", json={"name": "102"})
        self.assertEqual(room.status_code, 200, room.text)
        teacher = self.client.post("/teachers/", json={"name": "Новый преподаватель", "room_id": room.json()["id"]})
        self.assertEqual(teacher.status_code, 200, teacher.text)
        subject = self.client.post("/subjects/", json={"name": "Новый предмет"})
        self.assertEqual(subject.status_code, 200, subject.text)
        plan_payload = {
            "subject_name": "Новый предмет", "total_hours": 12, "max_weekly_hours": 3,
            "teacher_id": teacher.json()["id"], "group_id": item.group.id,
            "room_name": "102", "term_id": item.term.id,
        }
        plan = self.client.post("/course_plans/", json=plan_payload)
        self.assertEqual(plan.status_code, 200, plan.text)
        self.assertEqual(plan.json()["academic_year_id"], item.year.id)
        plan_payload["total_hours"] = 16
        updated = self.client.put(f"/course_plans/{plan.json()['id']}", json=plan_payload)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["total_hours"], 16)
        self.assertEqual(self.client.delete(f"/course_plans/{plan.json()['id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/subjects/{subject.json()['id']}").status_code, 200)

    def test_teacher_workload_uses_allocated_hours_and_overlapping_calendar_weeks(self):
        item = self.fixture()
        item.term.end_date = date(2026, 9, 4)
        other_teacher = models.Teacher(name="Второй преподаватель")
        other_group = models.Group(number=346, course=1)
        self.db.add_all([other_teacher, other_group])
        self.db.flush()
        item.plan.total_hours = 30
        item.plan.teacher_hours = 12
        item.plan.teacher2_id = other_teacher.id
        item.plan.teacher2_hours = 8

        later = models.GroupTerm(
            academic_year_id=item.year.id, group_id=item.group.id, term_number=2,
            name="2 семестр", start_week=3, weeks=1,
            start_date=date(2026, 9, 14), end_date=date(2026, 9, 18),
        )
        overlap = models.GroupTerm(
            academic_year_id=item.year.id, group_id=other_group.id, term_number=2,
            name="2 семестр", start_week=1, weeks=1,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 4),
        )
        self.db.add_all([later, overlap])
        self.db.flush()
        self.db.add_all([
            models.CoursePlan(subject_name="Физика", total_hours=10, group_id=item.group.id,
                              teacher_id=item.teacher.id, term_id=later.id),
            models.CoursePlan(subject_name="Химия", total_hours=5, group_id=other_group.id,
                              teacher_id=item.teacher.id, term_id=overlap.id),
        ])
        self.db.commit()

        def workload(teacher_id, **params):
            response = self.client.get("/teachers-workload/", params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return next(row for row in response.json() if row["id"] == teacher_id)

        first = workload(item.teacher.id, term_number=1)
        second = workload(item.teacher.id, term_number=2, academic_year_id=item.year.id)
        year = workload(item.teacher.id)
        self.assertEqual((first["total_semester_hours"], first["assigned_weekly_hours"]), (12, 12))
        self.assertEqual((second["total_semester_hours"], second["assigned_weekly_hours"]), (15, 10))
        self.assertEqual(second["peak_week_start"], "2026-09-14")
        self.assertEqual((year["total_semester_hours"], year["assigned_weekly_hours"]), (27, 17))
        self.assertEqual(year["peak_week_start"], "2026-08-31")
        self.assertEqual(workload(other_teacher.id, term_number=1)["total_semester_hours"], 8)
        self.assertEqual(workload(other_teacher.id, term_number=2)["subject_loads"], [])
        self.assertEqual(self.client.get("/teachers-workload/?term_number=3").status_code, 422)

    def test_academic_year_create_update_and_activate(self):
        self.fixture(with_plan=False)
        created = self.client.post("/academic-years/", json={
            "name": "2027-2028", "start_date": "2027-09-01", "end_date": "2028-08-31", "is_active": False,
        })
        self.assertEqual(created.status_code, 200, created.text)
        updated = self.client.put(f"/academic-years/{created.json()['id']}", json={
            "name": "2027-2028 обновлён", "start_date": "2027-09-02", "end_date": "2028-08-31", "is_active": False,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        activated = self.client.post(f"/academic-years/{created.json()['id']}/activate")
        self.assertEqual(activated.status_code, 200, activated.text)
        self.assertTrue(activated.json()["is_active"])
        self.assertEqual(self.db.query(models.AcademicYear).filter_by(is_active=True).count(), 1)

    def test_group_create_update_schedule_settings_and_saturday_toggle(self):
        self.fixture(with_plan=False)
        created = self.client.post("/groups/", json={
            "number": 499, "course": 4, "weekly_hours": 24, "semester_weeks": 18, "has_saturday": False,
        })
        self.assertEqual(created.status_code, 200, created.text)
        group_id = created.json()["id"]
        updated = self.client.put(f"/groups/{group_id}", json={
            "number": 499, "course": 4, "weekly_hours": 28, "semester_weeks": 18, "has_saturday": False,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        settings = self.client.post("/groups/schedule-settings/", json=[{
            "group_id": group_id, "weekly_hours": 30, "has_saturday": True,
        }])
        self.assertEqual(settings.status_code, 200, settings.text)
        self.assertTrue(settings.json()[0]["has_saturday"])
        toggled = self.client.post(f"/groups/{group_id}/toggle-saturday")
        self.assertEqual(toggled.status_code, 200, toggled.text)
        self.assertFalse(toggled.json()["has_saturday"])

    def test_teacher_vacation_create_delete_and_teacher_update(self):
        item = self.fixture(with_plan=False)
        updated = self.client.put(f"/teachers/{item.teacher.id}", json={
            "name": "Преподаватель 2", "room_id": item.room.id, "working_days": "1,3,5",
            "max_hours_per_week": 18, "is_active": True, "on_vacation": False, "is_sick": False,
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["working_days"], "1,3,5")
        vacation = self.client.post("/teacher-vacations/", json={
            "teacher_id": item.teacher.id, "academic_year_id": item.year.id,
            "start_date": "2026-09-01", "end_date": "2026-09-02",
        })
        self.assertEqual(vacation.status_code, 200, vacation.text)
        listed = self.client.get("/teacher-vacations/", params={"academic_year_id": item.year.id})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(len(listed.json()), 1)
        self.assertEqual(self.client.delete(f"/teacher-vacations/{vacation.json()['id']}").status_code, 200)

    def test_archive_week_toggle_for_group_and_all_groups(self):
        item = self.fixture(with_plan=False)
        first = self.client.post("/archived-weeks/toggle", json={
            "group_id": item.group.id, "week_number": 1, "academic_year_id": item.year.id,
        })
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(first.json()["is_archived"])
        all_groups = self.client.post("/archived-weeks/toggle-all", json={
            "week_number": 1, "academic_year_id": item.year.id,
        })
        self.assertEqual(all_groups.status_code, 200, all_groups.text)
        status = self.client.get("/archived-weeks/status", params={
            "group_id": item.group.id, "week_number": 1, "academic_year_id": item.year.id,
        })
        self.assertEqual(status.status_code, 200, status.text)
        self.assertIn("is_archived", status.json())

    def test_owner_can_manage_users_but_not_delete_self(self):
        owner = models.User(login="owner", password_hash="unused", role="owner", is_active=True)
        self.db.add(owner)
        self.db.commit()
        self.client.cookies.set("schedule_session", self.session_token(owner.id))
        created = self.client.post("/users/", json={"login": "operator", "password": "operator-pass", "role": "user"})
        self.assertEqual(created.status_code, 200, created.text)
        changed = self.client.put(f"/users/{created.json()['id']}", json={"role": "admin", "is_active": True})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["role"], "admin")
        self.assertEqual(self.client.delete(f"/users/{created.json()['id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/users/{owner.id}").status_code, 400)

    def test_schedule_entry_create_update_delete_roundtrip(self):
        item = self.fixture()
        payload = {
            "week_number": 1, "day_of_week": 2, "time_slot": 1, "room_name": "101",
            "teacher_id": item.teacher.id, "teacher2_id": None, "room2_name": None,
            "group_id": item.group.id, "subject_name": "Математика", "term_id": item.term.id,
            "academic_year_id": item.year.id,
        }
        created = self.client.post("/schedule/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["schedule_date"], "2026-09-01")
        payload["time_slot"] = 2
        updated = self.client.put(f"/schedule/{created.json()['id']}", json=payload)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["time_slot"], 2)
        self.assertEqual(self.client.delete(f"/schedule/{created.json()['id']}").status_code, 200)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_schedule_rejects_date_conflicting_with_week_or_day(self):
        item = self.fixture()
        payload = {
            "week_number": 1, "day_of_week": 2, "time_slot": 1, "room_name": "101",
            "teacher_id": item.teacher.id, "group_id": item.group.id, "subject_name": "Математика",
            "term_id": item.term.id, "academic_year_id": item.year.id,
            "schedule_date": "2026-09-01",
        }
        created = self.client.post('/schedule/', json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        entry_id = created.json()['id']
        for bad_date in ('2026-09-02', '2026-09-08'):
            with self.subTest(date=bad_date):
                bad = dict(payload, schedule_date=bad_date, time_slot=2)
                self.assertEqual(self.client.post('/schedule/', json=bad).status_code, 400)
                self.assertEqual(self.client.put(f'/schedule/{entry_id}', json=bad).status_code, 400)
        self.db.expire_all()
        saved = self.db.get(models.ScheduleEntry, entry_id)
        self.assertEqual(saved.schedule_date, date(2026, 9, 1))
        self.assertEqual(saved.time_slot, 1)

    def test_schedule_rejects_group_teacher_and_room_conflicts(self):
        item = self.fixture()
        payload = {
            "week_number": 1, "day_of_week": 2, "time_slot": 1, "room_name": "101",
            "teacher_id": item.teacher.id, "group_id": item.group.id, "subject_name": "Математика",
            "term_id": item.term.id, "academic_year_id": item.year.id,
        }
        self.assertEqual(self.client.post("/schedule/", json=payload).status_code, 200)
        self.assertEqual(self.client.post("/schedule/", json=payload).status_code, 409)
        other_group = models.Group(number=346, course=1)
        self.db.add(other_group)
        self.db.flush()
        other_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=other_group.id, term_number=1,
            name="1 семестр", start_week=1, weeks=1,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 7), is_active=True,
        )
        self.db.add(other_term)
        self.db.commit()
        payload.update(group_id=other_group.id, term_id=other_term.id)
        self.assertEqual(self.client.post("/schedule/", json=payload).status_code, 409)

    def test_group_term_lock_blocks_edit_and_delete(self):
        item = self.fixture(with_plan=False)
        locked = self.client.post(f"/group-terms/{item.term.id}/lock")
        self.assertEqual(locked.status_code, 200, locked.text)
        payload = {
            "group_id": item.group.id, "academic_year_id": item.year.id, "term_number": 1,
            "name": "1 семестр", "start_date": "2026-09-01", "end_date": "2026-09-07",
        }
        self.assertEqual(self.client.put(f"/group-terms/{item.term.id}", json=payload).status_code, 409)
        self.assertEqual(self.client.delete(f"/group-terms/{item.term.id}").status_code, 409)

    def test_group_break_day_create_delete_and_common_day_exclusion(self):
        item = self.fixture()
        common = self.client.post("/academic-days-off/", json={
            "academic_year_id": item.year.id, "day_date": "2026-09-02", "title": "Общий выходной",
        })
        self.assertEqual(common.status_code, 200, common.text)
        single = self.client.post("/group-break-days/", json={
            "academic_year_id": item.year.id, "group_id": item.group.id,
            "day_date": "2026-09-03", "title": "Практика",
        })
        self.assertEqual(single.status_code, 200, single.text)
        self.assertEqual(self.client.delete(f"/group-break-days/{single.json()['id']}").status_code, 200)
        ranged = self.client.post("/group-break-days/range/", json={
            "academic_year_id": item.year.id, "group_id": item.group.id,
            "start_date": "2026-09-01", "end_date": "2026-09-03", "title": "Практика",
        })
        self.assertEqual(ranged.status_code, 200, ranged.text)
        self.assertEqual({entry["day_date"] for entry in ranged.json()}, {"2026-09-01", "2026-09-03"})

    def test_algorithm_rule_and_curator_hour_crud(self):
        item = self.fixture()
        rule = self.client.post("/algorithm-rules/", json={
            "subject_name": "Математика", "group_id": item.group.id, "course": None,
            "term_number": 1, "weekly_hours": 2, "lesson_mode": "lessons",
        })
        self.assertEqual(rule.status_code, 200, rule.text)
        self.assertEqual(self.client.delete(f"/algorithm-rules/{rule.json()['id']}").status_code, 200)
        hour = self.client.post("/curator-hours/", json={
            "group_id": item.group.id, "day_of_week": 4, "time_slot": 6,
            "duration": 1, "teacher_id": item.teacher.id, "room_name": "101",
        })
        self.assertEqual(hour.status_code, 200, hour.text)
        updated = self.client.put(f"/curator-hours/{hour.json()['id']}", json={
            "group_id": item.group.id, "day_of_week": 4, "time_slot": 7,
            "duration": 1, "teacher_id": item.teacher.id, "room_name": "101",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(self.client.delete(f"/curator-hours/{hour.json()['id']}").status_code, 200)

    def test_algorithm_calendar_has_one_scope_switchable_table(self):
        project = Path(__file__).resolve().parents[1]
        markup = (project / "frontend/html/algorithm_settings.html").read_text(encoding="utf-8")
        script = (project / "frontend/js/algorithm-settings.js").read_text(encoding="utf-8")
        self.assertEqual(markup.count("calendar-management-card"), 1)
        self.assertIn('<option value="all">Все группы</option>', markup)
        self.assertNotIn("breakCalendarDays", markup)
        self.assertIn("selectCalendarScope", script)
        self.assertIn("toggleCalendarDay", script)
        self.assertNotIn("breakCalendarMonth", script)

    def test_empty_group_can_be_deleted_with_its_automatic_term(self):
        year = models.AcademicYear(
            name="2026-2027", start_date=date(2026, 9, 1),
            end_date=date(2027, 8, 31), is_active=True,
        )
        group = models.Group(number=691, course=1, semester_weeks=20)
        self.db.add_all([year, group])
        self.db.flush()
        self.db.add(models.GroupTerm(
            academic_year_id=year.id, group_id=group.id, term_number=1,
            name="1 семестр", start_week=1, weeks=20,
            start_date=date(2026, 9, 1), end_date=date(2027, 1, 17),
            is_active=True, is_locked=False,
        ))
        self.db.commit()
        group_id = group.id
        response = self.client.delete(f"/groups/{group_id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        self.assertIsNone(self.db.get(models.Group, group_id))
        self.assertEqual(self.db.query(models.GroupTerm).filter_by(group_id=group_id).count(), 0)

    def test_pydantic_rejects_out_of_range_schedule_coordinates(self):
        base = dict(week_number=1, day_of_week=1, time_slot=1, room_name="101", group_id=1, subject_name="Math")
        for field, value in (("week_number", 0), ("week_number", 54), ("day_of_week", 0), ("day_of_week", 7), ("time_slot", 0), ("time_slot", 13)):
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                schemas.ScheduleEntryCreate(**(base | {field: value}))

    def test_calendar_week_is_monday_based_and_year_boundary_safe(self):
        self.assertEqual(main.calendar_week_for_date(date(2026, 9, 1), date(2026, 9, 1)), 1)
        self.assertEqual(main.calendar_week_for_date(date(2026, 9, 1), date(2026, 9, 7)), 2)
        self.assertEqual(main.calendar_week_for_date(date(2026, 9, 1), date(2026, 9, 8)), 2)

    def test_calendar_date_for_slot_maps_monday_first_and_week_number(self):
        year = SimpleNamespace(start_date=date(2026, 9, 1))
        self.assertEqual(solver.calendar_date_for_slot(year, 1, 0), date(2026, 8, 31))
        self.assertEqual(solver.calendar_date_for_slot(year, 1, 5), date(2026, 9, 5))
        self.assertEqual(solver.calendar_date_for_slot(year, 2, 0), date(2026, 9, 7))

    def test_teacher_day_and_vacation_parsing_ignores_invalid_values(self):
        teacher = SimpleNamespace(working_days="1, 3, 9, bad", vacation_weeks="2, 0, -1, nope")
        self.assertEqual(solver.get_teacher_working_days(teacher), {1, 3})
        self.assertEqual(solver.get_teacher_vacation_weeks(teacher), {2})
        self.assertEqual(solver.get_teacher_working_days(SimpleNamespace(working_days="")), {1, 2, 3, 4, 5})

    def test_parallel_teacher_hours_count_as_maximum_not_sum(self):
        plan = SimpleNamespace(teacher_hours=10, teacher2_hours=8, total_hours=18)
        self.assertEqual(solver.planned_lessons(plan), 10)
        self.assertEqual(solver.SubjectDemand(SimpleNamespace(id=1, group_id=1, teacher_hours=10, teacher2_hours=8, total_hours=18), 3, "auto", 10).scheduled_total, 10)

    def test_course_rule_prefers_group_override_and_term_match(self):
        group = SimpleNamespace(id=3, course=1)
        plan = SimpleNamespace(subject_name="Math")
        rules = [
            SimpleNamespace(subject_name="math", is_active=True, is_required=True, term_number=None, group_id=None, course=1, weekly_hours=2),
            SimpleNamespace(subject_name=" MATH ", is_active=True, is_required=True, term_number=1, group_id=3, course=None, weekly_hours=4),
            SimpleNamespace(subject_name="Math", is_active=True, is_required=True, term_number=2, group_id=3, course=None, weekly_hours=5),
        ]
        self.assertEqual(solver.find_rule_for_plan(plan, group, rules, 1), rules[1])
        self.assertEqual(solver.find_rule_for_plan(plan, group, rules, 2), rules[2])

    def test_explicit_generation_policy_and_mode_limits(self):
        plan = SimpleNamespace(auto_schedule=False, requires_room=False)
        self.assertFalse(plan.auto_schedule)
        self.assertFalse(plan.requires_room)
        self.assertEqual(solver.mode_limits(SimpleNamespace(mode="pairs"), 5), (2, 1))
        self.assertEqual(solver.mode_limits(SimpleNamespace(mode="lessons"), 3), (0, 3))

    def test_validate_rules_reports_missing_scope_and_duplicate_plan(self):
        self.fixture()
        duplicate = models.CoursePlan(
            subject_name="Математика", total_hours=1, group_id=1,
            term_id=1, academic_year_id=1,
        )
        self.db.add(duplicate)
        self.db.commit()
        invalid_mode = SimpleNamespace(
            is_active=True, is_required=True, lesson_mode="bad", subject_name="Математика",
            group_id=1, course=None, weekly_hours=0, term_number=None,
        )
        errors = solver.validate_rules(self.db.query(models.Group).all(), self.db.query(models.GroupTerm).all(), self.db.query(models.CoursePlan).all(), [invalid_mode])
        self.assertTrue(any("неизвестный режим" in item for item in errors))
        invalid_mode.lesson_mode = "auto"
        errors = solver.validate_rules(self.db.query(models.Group).all(), self.db.query(models.GroupTerm).all(), self.db.query(models.CoursePlan).all(), [invalid_mode])
        self.assertTrue(any("положительной" in item for item in errors))
        self.assertTrue(any("ровно один" in item for item in errors))

    def test_cp_sat_places_hours_without_group_teacher_or_room_collisions(self):
        item = self.fixture()
        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room],
            [item.plan], rules=[], terms_by_group={item.group.id: item.term},
        )
        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(entry.is_generated for entry in entries))
        self.assertTrue(all(entry.schedule_date is not None for entry in entries))
        self.assertEqual(len({(e.group_id, e.day_of_week, e.time_slot) for e in entries}), len(entries))
        self.assertEqual(len({(e.teacher_id, e.day_of_week, e.time_slot) for e in entries}), len(entries))
        self.assertEqual(len({(e.room_name, e.day_of_week, e.time_slot) for e in entries}), len(entries))

    def test_cp_sat_uses_configured_room_capacity_for_any_subject_names(self):
        item = self.fixture(with_plan=False)
        item.room.max_simultaneous_groups = 2
        item.group.weekly_hours = 4
        item.term.start_date = item.term.end_date = date(2026, 9, 1)
        second_teacher = models.Teacher(name="Second instructor", max_hours_per_week=20)
        second_group = models.Group(number=346, course=1, weekly_hours=4, semester_weeks=1)
        self.db.add_all([second_teacher, second_group]); self.db.flush()
        second_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=second_group.id, term_number=1,
            name="1 семестр", start_week=1, weeks=1,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 1), is_active=True,
        )
        self.db.add(second_term); self.db.flush()
        first_plan = models.CoursePlan(
            subject_name="Advanced systems", total_hours=4, max_weekly_hours=4,
            group_id=item.group.id, teacher_id=item.teacher.id, room_name=item.room.name,
            term_id=item.term.id, academic_year_id=item.year.id,
        )
        second_plan = models.CoursePlan(
            subject_name="Applied analysis", total_hours=4, max_weekly_hours=4,
            group_id=second_group.id, teacher_id=second_teacher.id, room_name=item.room.name,
            term_id=second_term.id, academic_year_id=item.year.id,
        )
        self.db.add_all([first_plan, second_plan]); self.db.commit()
        success, message = solver.solve_global_week(
            self.db, 1, [item.group, second_group], [item.teacher, second_teacher], [item.room],
            [first_plan, second_plan], terms_by_group={item.group.id: item.term, second_group.id: second_term},
        )
        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(entries), 8)
        occupancy = {}
        for entry in entries:
            key = (entry.room_name, entry.day_of_week, entry.time_slot)
            occupancy[key] = occupancy.get(key, 0) + 1
        self.assertEqual(max(occupancy.values()), 2)

    def test_cp_sat_respects_explicit_generation_and_room_policy(self):
        item = self.fixture(with_plan=False)
        disabled = models.CoursePlan(
            subject_name="Arbitrary external activity", total_hours=4,
            group_id=item.group.id, teacher_id=item.teacher.id, room_name=item.room.name,
            term_id=item.term.id, academic_year_id=item.year.id, auto_schedule=False,
        )
        no_room = models.CoursePlan(
            subject_name="Any named remote session", total_hours=4,
            group_id=item.group.id, teacher_id=item.teacher.id,
            term_id=item.term.id, academic_year_id=item.year.id, requires_room=False,
        )
        self.db.add_all([disabled, no_room])
        self.db.commit()
        demands = solver.build_subject_demands(
            self.db, [item.group], [disabled, no_room], [], 1,
            {item.group.id: item.term},
        )
        self.assertEqual([demand.plan.id for demand in demands], [no_room.id])
        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room], [disabled, no_room],
            terms_by_group={item.group.id: item.term},
        )
        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(entries), 4)
        self.assertTrue(all(entry.subject_name == no_room.subject_name for entry in entries))
        self.assertTrue(all(entry.room_name == "Без кабинета" and entry.room2_name is None for entry in entries))

    def test_room_capacity_is_generic_for_manual_schedule(self):
        item = self.fixture(with_plan=False)
        changed = self.client.put(f"/rooms/{item.room.id}", json={
            "name": "Shared resource", "max_simultaneous_groups": 2,
        })
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["max_simultaneous_groups"], 2)
        item.room.name = "Shared resource"
        second_teacher = models.Teacher(name="Second teacher", max_hours_per_week=20)
        second_group = models.Group(number=346, course=1, weekly_hours=4, semester_weeks=1)
        self.db.add_all([second_teacher, second_group]); self.db.flush()
        second_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=second_group.id, term_number=1,
            name="1 семестр", start_week=1, weeks=1,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 7), is_active=True,
        )
        third_teacher = models.Teacher(name="Third teacher", max_hours_per_week=20)
        third_group = models.Group(number=347, course=1, weekly_hours=4, semester_weeks=1)
        self.db.add_all([second_term, third_teacher, third_group]); self.db.flush()
        third_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=third_group.id, term_number=1,
            name="1 семестр", start_week=1, weeks=1,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 7), is_active=True,
        )
        self.db.add(third_term); self.db.commit()
        base = {"week_number": 1, "day_of_week": 2, "time_slot": 1,
                "room_name": "Shared resource", "academic_year_id": item.year.id}
        first = base | {"teacher_id": item.teacher.id, "group_id": item.group.id,
                        "subject_name": "Any subject A", "term_id": item.term.id}
        second = base | {"teacher_id": second_teacher.id, "group_id": second_group.id,
                         "subject_name": "Any subject B", "term_id": second_term.id}
        third = base | {"teacher_id": third_teacher.id, "group_id": third_group.id,
                        "subject_name": "Any subject C", "term_id": third_term.id}
        self.assertEqual(self.client.post("/schedule/", json=first).status_code, 200)
        self.assertEqual(self.client.post("/schedule/", json=second).status_code, 200)
        self.assertEqual(self.client.post("/schedule/", json=third).status_code, 409)

    def test_course_plan_policy_roundtrip_clears_room_for_no_room_plan(self):
        item = self.fixture(with_plan=False)
        payload = {
            "subject_name": "Independent work", "total_hours": 6, "max_weekly_hours": 2,
            "teacher_id": item.teacher.id, "group_id": item.group.id, "term_id": item.term.id,
            "room_name": item.room.name, "auto_schedule": False, "requires_room": False,
        }
        created = self.client.post("/course_plans/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertFalse(created.json()["auto_schedule"])
        self.assertFalse(created.json()["requires_room"])
        self.assertIsNone(created.json()["room_name"])

    def test_term_limit_counts_classes_and_excludes_curator_hours(self):
        item = self.fixture()
        item.term.term_number = 2
        item.term.weekly_hours_limit = 4
        item.group.weekly_hours = 3
        item.plan.total_hours = 8
        self.db.add(models.CuratorHour(day_of_week=2, time_slot=5, duration=1, hour_type="information"))
        self.db.commit()

        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room], [item.plan],
            terms_by_group={item.group.id: item.term},
        )
        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(entries), 4)
        self.assertNotIn((2, 5), {(entry.day_of_week, entry.time_slot) for entry in entries})
        self.db.commit()
        response = self.client.post("/schedule/", json={
            "term_id": item.term.id, "group_id": item.group.id, "week_number": 1,
            "day_of_week": 3, "time_slot": 8, "room_name": "Без кабинета", "subject_name": "Математика",
        })
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("4 учебных часов", response.json()["detail"])

    def test_cp_sat_respects_teacher_working_days(self):
        item = self.fixture()
        item.teacher.working_days = "3"
        self.db.commit()
        success, message = solver.solve_global_week(self.db, 1, [item.group], [item.teacher], [item.room], [item.plan], terms_by_group={item.group.id: item.term})
        self.assertTrue(success, message)
        self.assertEqual({entry.day_of_week for entry in self.db.query(models.ScheduleEntry)}, {3})

    def test_cp_sat_respects_weekend_and_academic_day_off(self):
        item = self.fixture()
        item.year.start_date = date(2026, 9, 1)
        self.db.add(models.AcademicDayOff(academic_year_id=item.year.id, day_date=date(2026, 9, 2), title="Holiday"))
        self.db.commit()
        success, message = solver.solve_global_week(self.db, 1, [item.group], [item.teacher], [item.room], [item.plan], terms_by_group={item.group.id: item.term})
        self.assertTrue(success, message)
        self.assertNotIn(date(2026, 9, 2), {entry.schedule_date for entry in self.db.query(models.ScheduleEntry)})
        self.assertNotIn(6, {entry.day_of_week for entry in self.db.query(models.ScheduleEntry)})

    def test_cp_sat_respects_teacher_week_vacation_and_room_assignment(self):
        item = self.fixture()
        item.teacher.vacation_weeks = "1"
        self.db.commit()
        success, message = solver.solve_global_week(self.db, 1, [item.group], [item.teacher], [item.room], [item.plan], terms_by_group={item.group.id: item.term})
        self.assertTrue(success, message)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_build_demands_excludes_archived_groups_and_wrong_terms(self):
        item = self.fixture()
        demands = solver.build_subject_demands(self.db, [item.group], [item.plan], [], 1, {item.group.id: item.term})
        self.assertEqual(len(demands), 1)
        self.assertEqual(solver.build_subject_demands(self.db, [item.group], [item.plan], [], 1, {item.group.id: item.term}, archived={item.group.id}), [])
        other_term = SimpleNamespace(id=item.term.id + 1, term_number=2)
        self.assertEqual(solver.build_subject_demands(self.db, [item.group], [item.plan], [], 1, {item.group.id: other_term}), [])

    def test_generate_endpoint_rejects_invalid_term_and_generates_schedule(self):
        item = self.fixture()
        invalid = self.client.post("/generate_schedule/?term_number=3")
        self.assertEqual(invalid.status_code, 400)
        response = self.client.post("/generate_schedule/?term_number=1")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(term_id=item.term.id).count(), 2)

    def test_generated_schedule_delete_requires_password_and_only_removes_generated_rows(self):
        item = self.fixture(with_plan=False)
        other_group = models.Group(number=346, course=1)
        self.db.add(other_group)
        self.db.flush()
        self.db.add_all([
            models.ScheduleEntry(week_number=1, day_of_week=1, time_slot=1, room_name="101", group_id=item.group.id, subject_name="Auto 1", term_id=item.term.id, academic_year_id=item.year.id, is_generated=True),
            models.ScheduleEntry(week_number=2, day_of_week=1, time_slot=1, room_name="101", group_id=item.group.id, subject_name="Auto 2", term_id=item.term.id, academic_year_id=item.year.id, is_generated=True),
            models.ScheduleEntry(week_number=1, day_of_week=2, time_slot=1, room_name="101", group_id=item.group.id, subject_name="Manual", term_id=item.term.id, academic_year_id=item.year.id, is_generated=False),
            models.ScheduleEntry(week_number=1, day_of_week=3, time_slot=1, room_name="101", group_id=other_group.id, subject_name="Other group", academic_year_id=item.year.id, is_generated=True),
        ])
        admin = self.db.get(models.User, 1)
        admin.password_hash = main.hash_password("delete-pass")
        self.db.commit()

        denied = self.client.post("/schedule/generated-delete", json={"password": "wrong", "academic_year_id": item.year.id})
        self.assertEqual(denied.status_code, 401)
        response = self.client.post("/schedule/generated-delete", json={"password": "delete-pass", "academic_year_id": item.year.id})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["deleted"], 3)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(subject_name="Auto 1").count(), 0)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(subject_name="Auto 2").count(), 0)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(subject_name="Manual").count(), 1)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(subject_name="Other group").count(), 0)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(is_generated=True).count(), 0)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(subject_name="Manual").count(), 1)
        manual_response = self.client.post("/schedule/generated-delete", json={"password": "delete-pass", "mode": "manual", "academic_year_id": item.year.id})
        self.assertEqual(manual_response.status_code, 200, manual_response.text)
        self.assertEqual(manual_response.json()["deleted"], 1)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_academic_day_off_is_idempotent_and_removes_only_date_entries(self):
        item = self.fixture()
        on_date = models.ScheduleEntry(week_number=1, day_of_week=2, time_slot=1, room_name="101", group_id=item.group.id, subject_name="Math", academic_year_id=item.year.id, term_id=item.term.id, schedule_date=date(2026, 9, 2))
        elsewhere = models.ScheduleEntry(week_number=1, day_of_week=3, time_slot=1, room_name="101", group_id=item.group.id, subject_name="Math", academic_year_id=item.year.id, term_id=item.term.id, schedule_date=date(2026, 9, 3))
        self.db.add_all([on_date, elsewhere]); self.db.commit()
        payload = {"academic_year_id": item.year.id, "day_date": "2026-09-02", "title": "Выходной"}
        created = self.client.post("/academic-days-off/", json=payload)
        self.assertEqual(created.status_code, 409, created.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 2)
        self.db.delete(on_date); self.db.commit()
        created = self.client.post("/academic-days-off/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        repeated = self.client.post("/academic-days-off/", json=payload)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(self.db.query(models.AcademicDayOff).count(), 1)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 1)

    def test_calendar_changes_and_bulk_delete_preserve_archived_entries(self):
        item = self.fixture()
        admin = self.db.get(models.User, 1)
        admin.password_hash = main.hash_password("delete-pass")
        self.db.add(models.ArchivedWeek(group_id=item.group.id, academic_year_id=item.year.id, week_number=1, is_archived=True))
        self.db.add(models.ScheduleEntry(group_id=item.group.id, academic_year_id=item.year.id, term_id=item.term.id,
            week_number=1, day_of_week=2, time_slot=1, room_name="101", teacher_id=item.teacher.id,
            subject_name="Math", schedule_date=date(2026, 9, 1), is_generated=True))
        self.db.commit()
        year = item.year.id
        for endpoint, payload in (
            ("/academic-days-off/", {"academic_year_id": year, "day_date": "2026-09-01"}),
            ("/group-break-days/", {"academic_year_id": year, "group_id": item.group.id, "day_date": "2026-09-01"}),
            ("/group-break-days/range/", {"academic_year_id": year, "group_id": item.group.id, "start_date": "2026-09-01", "end_date": "2026-09-02"}),
            ("/teacher-vacations/", {"academic_year_id": year, "teacher_id": item.teacher.id, "start_date": "2026-09-01", "end_date": "2026-09-01"}),
        ):
            self.assertIn(self.client.post(endpoint, json=payload).status_code, (409, 423))
        response = self.client.post("/schedule/generated-delete", json={"password": "delete-pass", "academic_year_id": year})
        self.assertEqual(response.json()["skipped_archived"], 1)
        self.assertEqual(response.json()["deleted"], 0)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 1)
        self.assertEqual(self.db.query(models.GroupBreakDay).count(), 0)

    def test_bulk_delete_is_limited_to_selected_year(self):
        item = self.fixture()
        other_year = models.AcademicYear(name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31))
        self.db.add(other_year); self.db.flush()
        for year in (item.year, other_year):
            self.db.add(models.ScheduleEntry(group_id=item.group.id, academic_year_id=year.id, week_number=2,
                day_of_week=1, time_slot=1, room_name="101", subject_name="Math", is_generated=True))
        self.db.get(models.User, 1).password_hash = main.hash_password("delete-pass")
        self.db.commit()
        response = self.client.post("/schedule/generated-delete", json={"password": "delete-pass", "academic_year_id": item.year.id})
        self.assertEqual(response.json()["deleted"], 1)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(academic_year_id=other_year.id).count(), 1)

    def test_group_break_range_skips_sunday_and_non_saturday_group(self):
        item = self.fixture()
        response = self.client.post("/group-break-days/range/", json={
            "academic_year_id": item.year.id, "group_id": item.group.id,
            "start_date": "2026-09-04", "end_date": "2026-09-06", "title": "Практика",
        })
        self.assertEqual(response.status_code, 200, response.text)
        dates = {row[0].isoformat() for row in self.db.query(models.GroupBreakDay.day_date).all()}
        self.assertEqual(dates, {"2026-09-04"})
        self.assertEqual(response.headers["x-added-group-break-days"], "1")

    def test_available_options_excludes_occupied_teacher_and_room(self):
        item = self.fixture()
        other_group = models.Group(number=346, course=1)
        self.db.add(other_group); self.db.flush()
        self.db.add(models.ScheduleEntry(
            week_number=1, day_of_week=2, time_slot=1, room_name="101",
            teacher_id=item.teacher.id, group_id=other_group.id, subject_name="Other",
            academic_year_id=item.year.id, term_id=item.term.id,
            schedule_date=date(2026, 9, 1),
        )); self.db.commit()
        response = self.client.get("/schedule/available-options", params={
            "group_id": item.group.id, "term_id": item.term.id,
            "week_number": 1, "day_of_week": 2, "time_slot": 1,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["plans"], [])
        self.assertNotIn(item.teacher.id, response.json()["teachers"])
        self.assertNotIn("101", response.json()["rooms"])

    def test_pdf_shows_legacy_canceled_entries_after_data_migration(self):
        item = self.fixture()
        scheduled = models.ScheduleEntry(
            week_number=1, day_of_week=2, time_slot=1, room_name="101",
            teacher_id=item.teacher.id, group_id=item.group.id, subject_name="Математика",
            academic_year_id=item.year.id, term_id=item.term.id, schedule_date=date(2026, 9, 1),
        )
        legacy_canceled = models.ScheduleEntry(
            week_number=1, day_of_week=2, time_slot=2, room_name="101",
            teacher_id=item.teacher.id, group_id=item.group.id, subject_name="Старое отменённое занятие",
            academic_year_id=item.year.id, term_id=item.term.id, schedule_date=date(2026, 9, 1),
        )
        self.db.add_all([scheduled, legacy_canceled]); self.db.commit()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE schedule_entries ADD COLUMN status VARCHAR DEFAULT 'planned'")
            connection.exec_driver_sql("UPDATE schedule_entries SET status='canceled' WHERE id=?", (legacy_canceled.id,))
        migrations.upgrade(self.engine)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT status FROM schedule_entries WHERE id=?", (legacy_canceled.id,)).scalar_one(), "planned")
        pdf = main.build_schedule_pdf(self.db, 1, group_number=345, academic_year_id=item.year.id)
        pages = PdfReader(io.BytesIO(pdf.getvalue())).pages
        extracted = "\n".join(page.extract_text() or "" for page in pages)
        self.assertIn("Математика", extracted)
        self.assertIn("Старое отменённое занятие", extracted)

    def test_schedule_api_has_no_cancel_or_restore_routes(self):
        routes = {route.path for route in main.app.routes if hasattr(route, "path")}
        self.assertNotIn("/schedule/{entry_id}/cancel", routes)
        self.assertNotIn("/schedule/{entry_id}/restore", routes)

    def test_pdf_endpoint_requires_session_and_returns_pdf(self):
        item = self.fixture()
        self.client.cookies.clear()
        denied = self.client.get("/export/schedule.pdf", params={"week_number": 1, "academic_year_id": item.year.id})
        self.assertEqual(denied.status_code, 401)
        self.client.cookies.set("schedule_session", self.session_token(1))
        allowed = self.client.get("/export/schedule.pdf", params={"week_number": 1, "academic_year_id": item.year.id})
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.headers["content-type"], "application/pdf")


if __name__ == "__main__":
    unittest.main()
