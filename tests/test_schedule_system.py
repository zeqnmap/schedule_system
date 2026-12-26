from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager
from datetime import date, timedelta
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

from backend.app import database, migrations, models, schemas, security, solver, startup
from backend.app.api import generation
from backend.app.services import academic_calendar, generation_jobs, hours_pdf, schedule_pdf
from backend.app.services.audit import utc_now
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
    def test_catalog_import_validates_full_batch_then_creates_reusable_year_data(self):
        year = models.AcademicYear(name="Тестовый год", start_date=date(2026, 9, 1),
                                   end_date=date(2027, 8, 31), is_active=True)
        reader = models.User(login="import-reader", password_hash="unused", role="user", is_active=True)
        self.db.add_all([year, reader])
        self.db.commit()
        year_id = year.id
        files = {
            "rooms": "\ufeffname;max_simultaneous_groups\nКабинет А;2\n",
            "teachers": "name,room,max_hours_per_week\nУчитель А,Кабинет А,24\nУчитель Б,,20\n",
            "groups": "number;course;weekly_hours\n901;1;30\n901;1;30\n",
            "terms": "group;term;start_date;end_date\n901;1;2026-09-01;2026-12-30\n901;2;2027-01-11;2027-06-30\n",
            "plans": ("group;term;subject;total_hours;teacher;teacher2;teacher_hours;teacher2_hours;auto_schedule\n"
                      "901;1;Информатика;32;Учитель А;Учитель Б;20;12;false\n"
                      "901;2;Информатика;24;Учитель А;;;;true\n"),
        }
        batch = {"year_id": year_id, "files": files}
        template = self.client.get("/catalog-import/templates/rooms")
        self.assertEqual(template.status_code, 200)
        self.assertEqual(template.content.decode("utf-8-sig"), "name;max_simultaneous_groups\r\n")
        self.assertEqual(self.client.post("/catalog-import/apply", json=batch).status_code, 422)

        invalid = {**batch, "files": {**files, "plans": files["plans"].replace("Учитель Б", "Нет такого")}}
        inspected = self.client.post("/catalog-import/preview", json=invalid).json()
        errors = [row for row in inspected["rows"] if row["status"] == "error"]
        self.assertEqual([(row["file"], row["line"], row["column"]) for row in errors], [("plans", 2, "teacher2")])
        self.assertEqual(self.client.post("/catalog-import/apply", json={**invalid, "revision": inspected["revision"]}).status_code, 409)
        self.assertEqual(self.db.query(models.Group).count(), 0)
        self.assertEqual(self.db.query(models.Teacher).count(), 0)

        preview = self.client.post("/catalog-import/preview", json=batch).json()
        self.assertEqual(preview["summary"], {"create": 8, "link": 0, "duplicate": 1, "error": 0})
        self.assertEqual(self.db.query(models.Group).count(), 0)
        stale = {**batch, "files": {**files, "rooms": files["rooms"].replace(";2", ";3")}}
        self.assertEqual(self.client.post("/catalog-import/apply", json={**stale, "revision": preview["revision"]}).status_code, 409)
        request = {**batch, "revision": preview["revision"]}
        apply = self.client.post("/catalog-import/apply", json=request)
        self.assertEqual(apply.status_code, 200, apply.text)
        self.assertEqual(self.client.post("/catalog-import/apply", json=request).status_code, 409)
        again = self.client.post("/catalog-import/preview", json=batch).json()
        self.assertEqual(again["summary"], {"create": 0, "link": 0, "duplicate": 9, "error": 0})

        groups = self.client.get(f"/groups/?academic_year_id={year_id}").json()
        plans = self.client.get(f"/course_plans/?academic_year_id={year_id}").json()
        self.assertEqual(len(groups), 1)
        self.assertEqual({(item["total_hours"], item["teacher_hours"], item["teacher2_hours"]) for item in plans},
                         {(32, 20, 12), (24, 24, None)})
        self.assertEqual(self.client.get("/export/schedule.pdf").content[:5], b"%PDF-")
        with CsrfTestClient(main.app) as client:
            client.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertEqual(client.get("/catalog-import/templates/rooms").status_code, 403)
            self.assertEqual(client.get("/html/catalog_import.html", follow_redirects=False).status_code, 307)
            self.assertEqual(client.post("/catalog-import/preview", json=batch).status_code, 403)
            self.assertEqual(client.post("/catalog-import/apply", json=request).status_code, 403)
            self.assertEqual(client.get(f"/groups/?academic_year_id={year_id}").json(), groups)

    def test_catalog_import_checks_active_year_and_blocks_unlicensed_changes(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from backend.app.licensing import LicenseStore, encode

        fixture = self.fixture()
        batch = {"year_id": fixture.year.id, "files": {"rooms": "name;max_simultaneous_groups\n101;1\n"}}
        store = LicenseStore(Path(self.temp.name) / "license.db",
                             encode(Ed25519PrivateKey.generate().public_key().public_bytes_raw()))
        with patch.object(main.app.state, "license_store", store):
            preview = self.client.post("/catalog-import/preview", json=batch).json()
            self.assertEqual(preview["summary"]["link"], 1)
            self.assertEqual(self.client.post("/catalog-import/apply", json={**batch, "revision": preview["revision"]}).status_code, 402)
        fixture.year.is_active = False
        self.db.commit()
        self.assertEqual(self.client.post("/catalog-import/apply", json={**batch, "revision": preview["revision"]}).status_code, 409)

    def test_product_license_is_owner_only_and_enforced_on_api_writes(self):
        from datetime import datetime, timezone

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from backend.app import licensing
        from scripts.license_cabinet import issue

        fixture = self.fixture()
        key = Ed25519PrivateKey.generate()
        path = Path(self.temp.name) / "activation.db"
        store = licensing.LicenseStore(path, licensing.encode(key.public_key().public_bytes_raw()))
        owner = models.User(login="license-owner", password_hash="unused", role="owner", is_admin=True, is_active=True)
        reader = models.User(login="license-reader", password_hash="unused", role="user", is_active=True)
        self.db.add_all([owner, reader])
        self.db.commit()
        owner_session = self.session_token(owner.id)
        new_user = {"login": "licensed-user", "password": "valid-password-123", "role": "user"}
        writes = {
            "/schedule/": {"group_id": fixture.group.id, "term_id": fixture.term.id,
                           "day_of_week": 2, "time_slot": 1, "week_number": 1, "plan_id": fixture.plan.id,
                           "teacher_id": fixture.teacher.id, "subject_name": "Математика", "room_name": "101"},
            "/groups/": {"number": 456, "course": 1},
            "/course_plans/": {"group_id": fixture.group.id, "term_id": fixture.term.id,
                               "subject_name": "Тест", "total_hours": 5, "teacher_id": fixture.teacher.id},
            "/academic-days-off/": {"academic_year_id": fixture.year.id, "day_date": "2026-09-02", "title": "Тест"},
            "/generate_schedule/": None,
            "/generate_schedule/stream": None,
        }

        def verify_read_only():
            for url, body in writes.items():
                with self.subTest(path=url):
                    self.assertEqual(self.client.post(url, json=body).status_code, 402)
            self.assertEqual(self.client.get("/schedule/").status_code, 200)
            for pdf in ("/export/schedule.pdf", "/export/teachers.pdf"):
                export = self.client.get(pdf)
                self.assertEqual(export.status_code, 200)
                self.assertTrue(export.content.startswith(b"%PDF-"))
            semester_export = self.client.post("/export/semester-schedule.csv", json={
                "academic_year_id": fixture.year.id, "groups": [fixture.group.number],
                "start_date": fixture.term.start_date.isoformat(), "end_date": fixture.term.end_date.isoformat(),
            })
            self.assertEqual(semester_export.status_code, 200)

        with patch.object(main.app.state, "license_store", store):
            self.assertEqual(self.client.get("/license/").status_code, 403)
            self.assertEqual(self.client.post("/license/", json={"token": "invalid"}).status_code, 403)
            admin_page = self.client.get("/html/users.html", follow_redirects=False)
            self.assertEqual(admin_page.status_code, 307)
            self.assertEqual(admin_page.headers["cache-control"], "no-store")
            for session, code in ((self.session_token(reader.id), 403), (None, 401)):
                with CsrfTestClient(main.app) as client:
                    if session:
                        client.cookies.set("elunavi_session", session)
                        self.assertEqual(client.get("/schedule/").status_code, 200)
                        self.assertEqual(client.post("/groups/", json=writes["/groups/"]).status_code, 403)
                    self.assertEqual(client.get("/license/").status_code, code)
                    self.assertEqual(client.post("/license/", json={"token": "invalid"}).status_code, code)
                    self.assertEqual(client.get("/html/users.html", follow_redirects=False).status_code, 307)
            self.client.cookies.set("elunavi_session", owner_session)
            owner_page = self.client.get("/html/users.html")
            self.assertEqual(owner_page.status_code, 200)
            self.assertEqual(owner_page.headers["cache-control"], "no-store")
            status = self.client.get("/license/").json()
            self.assertEqual(status["status"], "missing")
            self.assertEqual(self.client.post("/users/", json=new_user).status_code, 402)
            self.assertEqual(self.client.get("/users/").status_code, 200)
            verify_read_only()
            now = datetime.now(timezone.utc)
            token, expiry = issue(key, status["installation"], now.date(), now)
            self.assertEqual(self.client.post("/license/", json={"token": "invalid"}).status_code, 400)
            for invalid in ("", "x" * (licensing.MAX_TOKEN_LENGTH + 1)):
                self.assertEqual(self.client.post("/license/", json={"token": invalid}).status_code, 422)
            active = self.client.post("/license/", json={"token": token})
            self.assertEqual(active.json()["status"], "active")
            self.assertEqual(active.headers["cache-control"], "no-store")
            self.assertEqual(self.client.post("/users/", json=new_user).status_code, 200)
            clock = SimpleNamespace(time=lambda: expiry,
                                    monotonic=lambda: store.start_monotonic + expiry - store.start_wall)
            with patch.object(licensing, "time", clock):
                self.assertEqual(self.client.get("/license/").json()["status"], "expired")
                verify_read_only()
                with CsrfTestClient(main.app) as client:
                    self.assertEqual(client.post("/auth/login", json=new_user).status_code, 200)
                    self.assertEqual(client.get("/schedule/").status_code, 200)
                    self.assertEqual(client.post("/auth/logout").status_code, 200)
                control = solver.GenerationControl()
                with patch.dict(generation.generation_controls, {17: (owner.id, control)}):
                    self.assertEqual(self.client.post("/generation-jobs/17/cancel").status_code, 200)
                self.assertTrue(control.cancelled.is_set())
                tomorrow = datetime.fromtimestamp(expiry, timezone.utc)
                renewal, _ = issue(key, status["installation"], tomorrow.date() + timedelta(days=1), tomorrow)
                self.assertEqual(self.client.post("/license/", json={"token": renewal}).json()["status"], "active")

    @patch.dict(os.environ, {"MFA_ENROLLMENT_ENABLED": "1"})
    def test_self_service_mfa_and_admin_audit_read_work_without_license(self):
        import pyotp
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from backend.app.licensing import LicenseStore, encode

        password = "test-mfa-password"
        reader = models.User(login="mfa-reader", password_hash=security.hash_password(password),
                             role="user", is_active=True)
        admin = self.db.get(models.User, 1)
        admin.password_hash = reader.password_hash
        self.db.add(reader)
        self.db.commit()
        key = Ed25519PrivateKey.generate()
        store = LicenseStore(Path(self.temp.name) / "license.db", encode(key.public_key().public_bytes_raw()))
        with patch.object(main.app.state, "license_store", store):
            unlocked = self.client.post("/audit-logs/unlock", json={"password": password})
            self.assertEqual(unlocked.status_code, 200)
            self.assertEqual(self.client.get("/audit-logs", headers={"X-Audit-Access": unlocked.json()["token"]}).status_code, 200)
            self.client.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertEqual(self.client.post("/audit-logs/unlock", json={"password": password}).status_code, 403)
            setup = self.client.post("/auth/mfa/setup", json={"password": password})
            self.assertEqual(setup.status_code, 200)
            totp = pyotp.TOTP(setup.json()["secret"])
            self.assertEqual(self.client.post("/auth/mfa/confirm", json={"code": totp.now()}).status_code, 200)
            self.client.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertEqual(self.client.get("/auth/mfa/status").json(), {"enabled": True})

    def test_corrupt_license_state_blocks_writes_but_preserves_reads(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from backend.app.licensing import LicenseStore, encode

        owner = models.User(login="owner", password_hash="unused", role="owner", is_admin=True, is_active=True)
        self.db.add(owner)
        self.db.commit()
        self.client.cookies.set("elunavi_session", self.session_token(owner.id))
        invalid_state = b"invalid SQLite file"
        path = Path(self.temp.name) / "license.db"
        path.write_bytes(invalid_state)
        key = Ed25519PrivateKey.generate()
        store = LicenseStore(path, encode(key.public_key().public_bytes_raw()))
        with patch.object(main.app.state, "license_store", store):
            for response in (self.client.get("/license/"), self.client.post("/license/", json={"token": "code"}),
                             self.client.post("/groups/", json={"number": 456, "course": 1})):
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertIn("Хранилище лицензии недоступно", response.json()["detail"])
            self.assertEqual(self.client.get("/schedule/").status_code, 200)
            self.assertEqual(path.read_bytes(), invalid_state)

    def test_bootstrap_rejects_placeholder_password_without_creating_owner(self):
        self.db.query(models.UserSession).delete()
        self.db.query(models.User).delete()
        self.db.commit()
        with patch.dict(os.environ, {'ADMIN_PASSWORD': 'CHANGE_ME'}):
            with self.assertRaisesRegex(RuntimeError, 'ADMIN_PASSWORD'):
                startup.bootstrap_admin()
        self.assertEqual(self.db.query(models.User).count(), 0)

    def test_production_configuration_error_identifies_invalid_setting_without_secret(self):
        with patch.dict(os.environ, {'APP_ENV': 'production', 'ADMIN_PASSWORD': 'valid-test',
                                     'SESSION_SECRET': 'short-secret', 'BOT_SHARED_SECRET': 'test-secret'}):
            with self.assertRaises(RuntimeError) as error:
                startup.validate_security_configuration()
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

    def test_audit_history_requires_the_current_password_and_lists_all_users(self):
        admin = self.db.get(models.User, 1)
        admin.password_hash = security.hash_password("audit-test-password")
        reader = models.User(login="audit-reader", password_hash="unused", role="user", is_active=True)
        self.db.add(reader)
        self.db.flush()
        self.db.add_all([
            models.AuditLog(user_id=user_id, action="fixture", method="GET", path=f"/event/{index}",
                            status_code=200, created_at=utc_now())
            for index, user_id in enumerate((admin.id, reader.id, None))
        ])
        self.db.commit()
        self.assertEqual(self.client.get("/audit-logs").status_code, 401)
        self.assertEqual(self.client.post("/audit-logs/unlock", json={"password": "wrong"}).status_code, 401)

        unlocked = self.client.post("/audit-logs/unlock", json={"password": "audit-test-password"})
        self.assertEqual(unlocked.status_code, 200, unlocked.text)
        self.assertEqual(unlocked.headers["Cache-Control"], "no-store")
        headers = {"X-Audit-Access": unlocked.json()["token"]}
        paths, users = [], []
        before_id = None
        while True:
            params = {"limit": 2}
            if before_id is not None:
                params["before_id"] = before_id
            response = self.client.get("/audit-logs", params=params, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            page = response.json()
            paths.extend(row["path"] for row in page["items"] if row["action"] == "fixture")
            users.extend(row["user"] for row in page["items"] if row["action"] == "fixture")
            before_id = page["next_before_id"]
            if before_id is None:
                break
        self.assertEqual(paths, ["/event/2", "/event/1", "/event/0"])
        self.assertEqual(users, ["система", "audit-reader", "test-admin"])
        self.assertEqual(self.client.get("/audit-logs", headers={"X-Audit-Access": headers["X-Audit-Access"] + "0"}).status_code, 401)

        with CsrfTestClient(main.app) as other_session:
            other_session.cookies.set("elunavi_session", self.session_token(admin.id))
            self.assertEqual(other_session.get("/audit-logs", headers=headers).status_code, 401)
        with CsrfTestClient(main.app) as reader_client:
            reader_client.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertEqual(reader_client.post("/audit-logs/unlock", json={"password": "audit-test-password"}).status_code, 403)
            self.assertEqual(reader_client.get("/audit-logs", headers=headers).status_code, 403)
        expires_at = int(headers["X-Audit-Access"].split(".", 1)[0])
        with patch("backend.app.api.system.time", return_value=expires_at):
            self.assertEqual(self.client.get("/audit-logs", headers=headers).status_code, 401)

    @patch("backend.app.security.time", SimpleNamespace(time=lambda: 1_800_000_123))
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

    @patch("backend.app.security.time", SimpleNamespace(time=lambda: 1_800_000_123))
    def test_login_throttle_is_atomic_across_concurrent_database_sessions(self):
        from concurrent.futures import ThreadPoolExecutor
        from backend.app.security import LOGIN_PAIR_LIMIT, consume_login_attempt

        def attempt(_):
            with self.Session() as session:
                return consume_login_attempt(session, "concurrent-peer", "target")[0]

        with ThreadPoolExecutor(max_workers=8) as executor:
            outcomes = list(executor.map(attempt, range(16)))
        self.assertEqual(sum(outcomes), LOGIN_PAIR_LIMIT)

    @patch.dict(os.environ, {"MFA_ENROLLMENT_ENABLED": "0"})
    def test_mfa_enrollment_is_unavailable_when_disabled(self):
        self.assertEqual(self.client.post("/auth/mfa/setup", json={"password": "test-password"}).status_code, 403)
        self.assertEqual(self.client.post("/auth/mfa/confirm", json={"code": "123456"}).status_code, 403)

    @patch.dict(os.environ, {"MFA_ENROLLMENT_ENABLED": "1"})
    def test_totp_enrollment_login_replay_and_disable(self):
        import time
        import pyotp
        admin = self.db.get(models.User, 1)
        admin.password_hash = security.hash_password("admin-password")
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
        with CsrfTestClient(main.app, client=("other-login-peer", 1234)) as other:
            wrong_password = other.post("/auth/login", json={**login, "password": "wrong"})
        self.assertEqual(wrong_password.status_code, 401)
        self.assertNotIn("X-Login-Step", wrong_password.headers)
        with patch.dict(os.environ, {"MFA_ENROLLMENT_ENABLED": "0"}):
            challenge = self.client.post("/auth/login", json=login)
        self.assertEqual(challenge.status_code, 401)
        self.assertEqual(challenge.headers["X-Login-Step"], "verification")
        self.assertNotIn("elunavi_session", challenge.cookies)
        login["code"] = pyotp.TOTP(secret).at(now + 30)
        with patch("backend.app.security.time.time", return_value=now + 30):
            self.assertEqual(self.client.post("/auth/login", json=login).status_code, 200)
            self.assertEqual(self.client.post("/auth/login", json=login).status_code, 401)
        with patch("backend.app.security.time.time", return_value=now + 60):
            response = self.client.post("/auth/mfa/disable", json={"password": "admin-password", "code": pyotp.TOTP(secret).at(now + 60)})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)

    def session_token(self, user_id):
        token = security.make_session(user_id, self.db)
        self.db.commit()
        return token

    def test_telegram_publication_survives_audit_failure_without_sending_twice(self):
        self.fixture()
        requests = []
        with self.fake_telegram_bot(requests) as bot_url, patch.dict(os.environ, {
            "BOT_BROADCAST_URL": bot_url, "BOT_SHARED_SECRET": "test-bot-secret",
        }):
            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE TRIGGER reject_publication_audit BEFORE INSERT ON audit_logs "
                    "WHEN NEW.action = 'publish_schedule' BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
                )
            with CsrfTestClient(main.app, cookies=self.client.cookies, raise_server_exceptions=False) as client:
                for audience in ("student", "teacher"):
                    with self.subTest(audience=audience):
                        headers = {"Idempotency-Key": ("a" if audience == "student" else "b") * 32}
                        params = {"audience": audience}
                        first = client.post("/telegram/broadcast-schedule", params=params, headers=headers)
                        self.assertEqual(first.status_code, 200, first.text)
                        retry = client.post("/telegram/broadcast-schedule", params=params, headers=headers)
                        self.assertEqual(retry.status_code, 200, retry.text)
                        self.assertEqual(retry.json(), first.json())
                        self.assertEqual(first.json()["queued"], 3)
            self.assertEqual(requests, ["/internal/publish-student-package", "/internal/publish-pdf"])

    def test_telegram_student_package_contains_only_groups_in_requested_year(self):
        from zipfile import ZipFile

        item = self.fixture()
        other_year = models.AcademicYear(
            name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31), is_active=False,
        )
        other_group, catalog_only = models.Group(number=712), models.Group(number=999)
        self.db.add_all([other_year, other_group, catalog_only])
        self.db.flush()
        self.db.execute(models.YEAR_CATALOG_TABLES["groups"].insert().values(
            academic_year_id=other_year.id, resource_id=other_group.id,
        ))
        self.db.add(models.ArchivedWeek(
            group_id=catalog_only.id, academic_year_id=item.year.id, week_number=2, is_archived=True,
        ))
        self.db.commit()

        requests, bodies = [], []
        with self.fake_telegram_bot(requests, bodies=bodies) as bot_url, patch.dict(os.environ, {
            "BOT_BROADCAST_URL": bot_url, "BOT_SHARED_SECRET": "test-bot-secret",
        }):
            for key, params, year_id, number in (
                ("a", {}, item.year.id, item.group.number),
                ("b", {"academic_year_id": other_year.id}, other_year.id, other_group.number),
            ):
                with self.subTest(year_id=year_id):
                    response = self.client.post("/telegram/broadcast-schedule", params=params,
                                                headers={"Idempotency-Key": key * 32})
                    self.assertEqual(response.status_code, 200, response.text)
                    with ZipFile(io.BytesIO(bodies[-1])) as package:
                        manifest = json.loads(package.read("manifest.json"))
                        self.assertEqual(manifest["academic_year_id"], year_id)
                        self.assertEqual(manifest["groups"], [number])
                        self.assertEqual(set(package.namelist()), {"manifest.json", "student.pdf", f"groups/{number}.pdf"})
                        self.assertTrue(package.read(f"groups/{number}.pdf").startswith(b"%PDF-"))
        self.assertEqual(requests, ["/internal/publish-student-package"] * 2)

    def test_telegram_retry_does_not_send_again_when_bot_response_is_lost(self):
        self.fixture()
        requests = []
        headers = {"Idempotency-Key": "c" * 32}
        with self.fake_telegram_bot(requests, drop_response=True) as bot_url, patch.dict(os.environ, {
            "BOT_BROADCAST_URL": bot_url, "BOT_SHARED_SECRET": "test-bot-secret",
        }):
            first = self.client.post("/telegram/broadcast-schedule", headers=headers)
            self.assertEqual(first.status_code, 503)
            retry = self.client.post("/telegram/broadcast-schedule", headers=headers)
            self.assertEqual(retry.status_code, 409)
            self.assertEqual(retry.json(), first.json())
            conflict = self.client.post("/telegram/broadcast-schedule", params={"audience": "teacher"}, headers=headers)
            self.assertEqual(conflict.status_code, 409)
            self.assertIn("другой публикации", conflict.json()["detail"])
        self.assertEqual(requests, ["/internal/publish-student-package"])

    def test_telegram_receipt_write_failure_keeps_acceptance_and_blocks_retry(self):
        self.fixture()
        requests = []
        headers = {"Idempotency-Key": "d" * 32}
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_receipt BEFORE UPDATE ON telegram_publication_requests "
                "BEGIN SELECT RAISE(ABORT, 'receipt unavailable'); END"
            )
        with self.fake_telegram_bot(requests) as bot_url, patch.dict(os.environ, {
            "BOT_BROADCAST_URL": bot_url, "BOT_SHARED_SECRET": "test-bot-secret",
        }):
            accepted = self.client.post("/telegram/broadcast-schedule", headers=headers)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()["publication_id"], "student-publication")
            retry = self.client.post("/telegram/broadcast-schedule", headers=headers)
            self.assertEqual(retry.status_code, 409)
        self.assertEqual(requests, ["/internal/publish-student-package"])

    def test_telegram_retry_can_send_when_first_attempt_never_contacted_a_bot(self):
        self.fixture()
        requests = []
        headers = {"Idempotency-Key": "e" * 32}
        with patch.dict(os.environ, {"BOT_BROADCAST_URL": ""}):
            unavailable = self.client.post("/telegram/broadcast-schedule", headers=headers)
            self.assertEqual(unavailable.status_code, 503)
            self.assertIn("ещё не настроен", unavailable.json()["detail"])
        with self.fake_telegram_bot(requests) as bot_url, patch.dict(os.environ, {
            "BOT_BROADCAST_URL": bot_url, "BOT_SHARED_SECRET": "test-bot-secret",
        }):
            accepted = self.client.post("/telegram/broadcast-schedule", headers=headers)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(self.client.post("/telegram/broadcast-schedule", headers=headers).json(), accepted.json())
        self.assertEqual(requests, ["/internal/publish-student-package"])

    def test_telegram_concurrent_retries_only_start_one_publication(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        self.fixture()
        reached_bot, allow_reply = Event(), Event()
        requests = []
        headers = {"Idempotency-Key": "f" * 32}

        def wait_to_reply():
            reached_bot.set()
            allow_reply.wait(timeout=5)

        with self.fake_telegram_bot(requests, before_response=wait_to_reply) as bot_url, patch.dict(os.environ, {
            "BOT_BROADCAST_URL": bot_url, "BOT_SHARED_SECRET": "test-bot-secret",
        }), CsrfTestClient(main.app, cookies=self.client.cookies) as duplicate, ThreadPoolExecutor() as pool:
            original = pool.submit(self.client.post, "/telegram/broadcast-schedule", headers=headers)
            try:
                self.assertTrue(reached_bot.wait(timeout=5))
                retry = duplicate.post("/telegram/broadcast-schedule", headers=headers)
                self.assertEqual(retry.status_code, 409, retry.text)
            finally:
                allow_reply.set()
            accepted = original.result(timeout=5)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(duplicate.post("/telegram/broadcast-schedule", headers=headers).json(), accepted.json())
        self.assertEqual(requests, ["/internal/publish-student-package"])

    @staticmethod
    @contextmanager
    def fake_telegram_bot(requests, *, drop_response=False, before_response=None, bodies=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from urllib.parse import urlsplit

        class FakeBot(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.headers.get("X-Bot-Secret") != "test-bot-secret":
                    self.send_error(403)
                    return
                payload_bytes = self.rfile.read(int(self.headers["Content-Length"]))
                if bodies is not None:
                    bodies.append(payload_bytes)
                path = urlsplit(self.path).path
                requests.append(path)
                if before_response is not None:
                    before_response()
                if drop_response:
                    self.close_connection = True
                    return
                payload = {"job_id": len(requests), "queued": 3}
                if path == "/internal/publish-student-package":
                    payload["publication_id"] = "student-publication"
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeBot) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}"
            finally:
                server.shutdown()
                worker.join()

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
        self.client.cookies.set("elunavi_session", self.session_token(other.id))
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

    def test_year_scoped_views_keep_previous_plans_and_hours_out_of_an_empty_year(self):
        item = self.fixture()
        item.plan.academic_year_id = None  # Older records may only carry the term.
        empty = models.AcademicYear(
            name="Пустой год", start_date=item.year.start_date, end_date=item.year.end_date, is_active=False,
        )
        self.db.add(empty)
        self.db.add(models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, plan_id=item.plan.id, teacher_id=item.teacher.id,
            schedule_date=date(2026, 9, 1), week_number=1, day_of_week=2, time_slot=1,
            subject_name=item.plan.subject_name, room_name=item.room.name,
        ))
        self.db.commit()

        for year_id, expected in ((empty.id, 0), (item.year.id, 1)):
            with self.subTest(year_id=year_id):
                self.assertEqual(self.client.post(f"/academic-years/{year_id}/activate").status_code, 200)
                query = {"academic_year_id": year_id}
                plans = self.client.get("/course_plans/", params=query).json()
                progress = self.client.get("/plans-progress/", params=query).json()
                self.assertEqual([row["id"] for row in plans], [item.plan.id] if expected else [])
                self.assertEqual(sum(row["scheduled_hours"] for row in progress), expected)
                self.assertEqual(len(self.client.get("/schedule/", params=query).json()), expected)
                workload = self.client.get("/teachers-workload/week", params={**query, "week_start": "2026-08-31"}).json()
                self.assertEqual(next(row for row in workload if row["id"] == item.teacher.id)["lesson_hours"], expected)

                period = {"start_date": "2026-09-01", "end_date": "2026-09-01", **query}
                for endpoint, resource, label in (
                    ("/export/hours-statement.pdf", {"group_id": item.group.id}, item.plan.subject_name),
                    ("/export/teacher-hours-statement.pdf", {"teacher_id": item.teacher.id}, str(item.group.number)),
                ):
                    response = self.client.get(endpoint, params={**period, **resource})
                    self.assertEqual(response.status_code, 200)
                    pdf_text = PdfReader(io.BytesIO(response.content)).pages[0].extract_text()
                    self.assertEqual(label in pdf_text, bool(expected))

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

    def test_one_lesson_counts_for_only_one_of_two_plans(self):
        item = self.fixture()
        other_teacher = models.Teacher(name="Другой преподаватель")
        self.db.add(other_teacher)
        self.db.flush()
        other_plan = models.CoursePlan(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, teacher_id=other_teacher.id, total_hours=2,
        )
        self.db.add_all([other_plan, models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, teacher_id=item.teacher.id, week_number=1,
            day_of_week=2, time_slot=1, schedule_date=date(2026, 9, 1),
        )])
        self.db.commit()

        response = self.client.get("/plans-progress/", params={"term_id": item.term.id})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            {row["plan_id"]: row["scheduled_hours"] for row in response.json()},
            {item.plan.id: 1, other_plan.id: 0},
        )

    def test_explicit_lesson_plan_survives_teacher_substitution_and_can_be_reassigned(self):
        item = self.fixture()
        other_plan = models.CoursePlan(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, teacher_id=item.teacher.id, total_hours=5,
        )
        self.db.add(other_plan)
        self.db.commit()
        payload = {
            "group_id": item.group.id, "term_id": item.term.id,
            "subject_name": item.plan.subject_name, "teacher_id": item.teacher.id,
            "week_number": 1, "day_of_week": 2, "time_slot": 1, "room_name": "101",
        }
        self.assertEqual(self.client.post("/schedule/", json=payload).status_code, 400)
        self.assertEqual(self.client.post("/schedule/", json={**payload, "plan_id": 999}).status_code, 400)
        substitute = models.Teacher(name="Замена")
        self.db.add(substitute)
        self.db.commit()
        created = self.client.post("/schedule/", json={**payload, "plan_id": other_plan.id, "teacher_id": substitute.id})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["plan_id"], other_plan.id)
        lesson_url = f"/schedule/{created.json()['id']}"
        old_client_edit = self.client.put(lesson_url, json={**payload, "teacher_id": substitute.id, "time_slot": 2})
        self.assertEqual(old_client_edit.status_code, 200, old_client_edit.text)
        self.assertEqual(old_client_edit.json()["plan_id"], other_plan.id)

        with patch.object(hours_pdf, "Table", wraps=hours_pdf.Table) as table:
            response = self.client.get("/export/hours-statement.pdf", params={
                "group_id": item.group.id, "start_date": "2026-09-01", "end_date": "2026-09-01",
            })
        self.assertEqual(response.status_code, 200, response.text if not response.is_success else "")
        self.assertEqual(len(PdfReader(io.BytesIO(response.content)).pages), 1)
        rows = table.call_args.args[0]
        self.assertEqual([row[-3:] for row in rows[1:]], [["", "", "2"], ["1", "1", "5"]])

        plan_url = f"/course_plans/{other_plan.id}"
        plan_update = {"group_id": item.group.id, "term_id": item.term.id, "total_hours": 6}
        self.assertEqual(self.client.put(plan_url, json={**plan_update, "subject_name": "Другой предмет"}).status_code, 409)
        self.assertEqual(self.client.put(plan_url, json={**plan_update, "subject_name": item.plan.subject_name}).status_code, 200)
        self.assertEqual(self.client.delete(plan_url).status_code, 409)
        reassigned = self.client.put(lesson_url, json={**payload, "plan_id": item.plan.id})
        self.assertEqual(reassigned.status_code, 200, reassigned.text)
        self.assertEqual(reassigned.json()["plan_id"], item.plan.id)
        self.assertEqual(self.client.delete(plan_url).status_code, 200)
        rows = self.client.get("/plans-progress/", params={"term_id": item.term.id}).json()
        self.assertEqual([(row["plan_id"], row["scheduled_hours"]) for row in rows], [(item.plan.id, 1)])

    def test_legacy_ambiguous_lesson_requires_a_plan_before_generation(self):
        item = self.fixture()
        other_plan = models.CoursePlan(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, teacher_id=item.teacher.id, total_hours=2,
            auto_schedule=False,
        )
        lesson = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, teacher_id=item.teacher.id, week_number=1,
            day_of_week=2, time_slot=1, schedule_date=date(2026, 9, 1), room_name="101",
        )
        self.db.add_all([other_plan, lesson])
        self.db.commit()

        rows = self.client.get("/plans-progress/", params={"term_id": item.term.id}).json()
        self.assertEqual([(row["scheduled_hours"], row["ambiguous_hours"]) for row in rows], [(0, 1), (0, 1)])
        self.assertIsNone(self.client.get("/schedule/", params={"term_id": item.term.id}).json()[0]["plan_id"])
        preflight = self.client.get("/generate_schedule/preflight").json()
        self.assertFalse(preflight["ready"])
        self.assertFalse(preflight["can_force"])
        self.assertIn("выберите учебный план", next(
            row["detail"] for row in preflight["checks"] if row["key"] == "plan_assignments"
        ))
        self.assertEqual(self.client.post("/generate_schedule/", params={"force": True}).status_code, 400)
        self.assertEqual(self.db.query(models.ScheduleEntry).one().id, lesson.id)

        independent_plan = models.CoursePlan(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name="Физика", teacher_id=item.teacher.id, total_hours=4, room_name="101",
        )
        self.db.add(independent_plan)
        self.db.commit()
        self.assertTrue(self.client.get("/generate_schedule/preflight").json()["can_force"])
        forced = self.client.post("/generate_schedule/", params={"force": True})
        self.assertEqual(forced.status_code, 200, forced.text)
        self.assertIsNone(self.db.get(models.ScheduleEntry, lesson.id).plan_id)
        self.assertEqual(
            {entry.plan_id for entry in self.db.query(models.ScheduleEntry).filter_by(is_generated=True)},
            {independent_plan.id},
        )

        resolved = self.client.put(f"/schedule/{lesson.id}", json={
            "group_id": item.group.id, "term_id": item.term.id, "plan_id": other_plan.id,
            "subject_name": item.plan.subject_name, "teacher_id": item.teacher.id,
            "week_number": 1, "day_of_week": 2, "time_slot": 1, "room_name": "101",
        })
        self.assertEqual(resolved.status_code, 200, resolved.text)
        rows = self.client.get("/plans-progress/", params={"term_id": item.term.id}).json()
        self.assertEqual(
            {row["plan_id"]: (row["scheduled_hours"], row["ambiguous_hours"]) for row in rows
             if row["plan_id"] in (item.plan.id, other_plan.id)},
            {item.plan.id: (0, 0), other_plan.id: (1, 0)},
        )
        self.assertTrue(self.client.get("/generate_schedule/preflight").json()["ready"])

    def test_progress_keeps_termless_plans_in_their_own_academic_years(self):
        item = self.fixture(with_plan=False)
        next_year = models.AcademicYear(name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31))
        self.db.add(next_year)
        self.db.flush()
        plans = [
            models.CoursePlan(
                group_id=item.group.id, academic_year_id=year_id, subject_name="Математика", total_hours=2,
            )
            for year_id in (item.year.id, next_year.id)
        ]
        self.db.add_all([*plans, models.ScheduleEntry(
            group_id=item.group.id, academic_year_id=item.year.id, subject_name="Математика",
            week_number=1, day_of_week=2, time_slot=1,
        )])
        self.db.commit()
        rows = self.client.get("/plans-progress/").json()
        self.assertEqual({row["plan_id"]: row["scheduled_hours"] for row in rows}, {plans[0].id: 1, plans[1].id: 0})

    def test_generation_counts_legacy_lesson_only_against_its_own_plan(self):
        item = self.fixture()
        item.plan.total_hours = 1
        item.plan.max_weekly_hours = 0
        item.group.weekly_hours = 5
        other_teacher = models.Teacher(name="Другой преподаватель")
        third_teacher = models.Teacher(name="Третий преподаватель")
        self.db.add_all([other_teacher, third_teacher])
        self.db.flush()
        other_plan, third_plan = [models.CoursePlan(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, teacher_id=teacher.id, total_hours=2,
            room_name=item.room.name, max_weekly_hours=0,
        ) for teacher in (other_teacher, third_teacher)]
        self.db.add_all([other_plan, third_plan, models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, teacher_id=item.teacher.id, week_number=1,
            day_of_week=2, time_slot=1, schedule_date=date(2026, 9, 1), room_name="101",
        )])
        self.db.commit()
        generated = self.client.post("/generate_schedule/", params={"term_number": 1})
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assertNotIn("НЕДОСТАВЛЕННЫЕ ЧАСЫ", generated.json()["message"])
        automatic = self.db.query(models.ScheduleEntry).filter_by(is_generated=True).all()
        self.assertCountEqual(
            [(entry.plan_id, entry.teacher_id) for entry in automatic],
            [(other_plan.id, other_teacher.id)] * 2 + [(third_plan.id, third_teacher.id)] * 2,
        )
        progress = self.client.get("/plans-progress/", params={"term_id": item.term.id}).json()
        self.assertEqual(
            {row["plan_id"]: row["scheduled_hours"] for row in progress},
            {item.plan.id: 1, other_plan.id: 2, third_plan.id: 2},
        )

    def test_plan_migration_preserves_existing_lessons_and_adds_nullable_foreign_key(self):
        item = self.fixture()
        lesson = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name=item.plan.subject_name, week_number=1, day_of_week=2, time_slot=1,
            schedule_date=date(2026, 9, 1), is_generated=True,
        )
        self.db.add(lesson)
        self.db.commit()
        lesson_id = lesson.id
        with self.engine.begin() as connection:
            columns = ", ".join(column.name for column in models.ScheduleEntry.__table__.columns if column.name != "plan_id")
            connection.exec_driver_sql(f"CREATE TABLE old_entries AS SELECT {columns} FROM schedule_entries")
            connection.exec_driver_sql("DROP TABLE schedule_entries")
            connection.exec_driver_sql("ALTER TABLE old_entries RENAME TO schedule_entries")
            connection.exec_driver_sql("CREATE TABLE schema_migrations (version VARCHAR PRIMARY KEY)")
            connection.exec_driver_sql("INSERT INTO schema_migrations VALUES ('0007_login_rate_limits')")
        self.assertTrue(migrations.upgrade(self.engine))
        self.assertFalse(migrations.upgrade(self.engine))
        with self.engine.connect() as connection:
            row = connection.exec_driver_sql(
                "SELECT id, schedule_date, is_generated, plan_id FROM schedule_entries"
            ).one()
            self.assertEqual(row, (lesson_id, "2026-09-01", 1, None))
            self.assertIn(
                ("course_plans", "plan_id", "id"),
                [(key[2], key[3], key[4]) for key in connection.exec_driver_sql("PRAGMA foreign_key_list(schedule_entries)")],
            )
        rows = self.client.get("/plans-progress/", params={"term_id": item.term.id}).json()
        self.assertEqual(rows[0]["scheduled_hours"], 1)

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

    def test_zero_semester_generation_preserves_all_entries_for_both_endpoints(self):
        item = self.fixture()
        item.teacher.vacation_weeks = "1,2"
        item.term.end_date = date(2026, 9, 11)
        item.term.weeks = 2
        self.db.add(models.ArchivedWeek(
            academic_year_id=item.year.id, group_id=item.group.id,
            week_number=2, is_archived=True,
        ))
        for week, subject, generated, when in (
            (1, "Старая генерация", True, None),
            (1, "Ручное занятие", False, date(2026, 9, 1)),
            (2, "Архивное занятие", True, date(2026, 9, 8)),
        ):
            self.db.add(models.ScheduleEntry(
                group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
                week_number=week, day_of_week=2, time_slot=1 if generated else 2,
                room_name=item.room.name, teacher_id=item.teacher.id,
                subject_name=subject, is_generated=generated, schedule_date=when,
            ))
        self.db.commit()
        schedule = models.ScheduleEntry.__table__
        previous_rows = self.db.execute(schedule.select().order_by(schedule.c.id)).all()

        for endpoint in ("/generate_schedule/", "/generate_schedule/stream"):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(endpoint, params={"term_number": 1})
                if endpoint.endswith("stream"):
                    self.assertEqual(response.status_code, 200)
                    result = json.loads(response.text.splitlines()[-1])
                    self.assertEqual(result["type"], "result")
                    self.assertFalse(result["ok"])
                    message = result["message"]
                else:
                    self.assertEqual(response.status_code, 400)
                    message = response.json()["detail"]
                self.assertIn("Расписание не изменено", message)
                self.assertEqual(self.db.execute(schedule.select().order_by(schedule.c.id)).all(), previous_rows)
                job = self.db.query(models.GenerationJob).order_by(models.GenerationJob.id.desc()).first()
                self.assertEqual(job.status, "failed")
                self.assertEqual(job.message, message)

    def test_stream_generation_completes_when_request_audit_cannot_be_saved(self):
        item = self.fixture()
        item.plan.max_weekly_hours = 2
        self.db.commit()
        path = "/generate_schedule/stream"
        settings = [{"group_id": item.group.id, "weekly_hours": 6, "has_saturday": True}]

        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_stream_audit BEFORE INSERT ON audit_logs "
                "WHEN NEW.path = '/generate_schedule/stream' "
                "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
            )

        with self.assertLogs(level="ERROR") as logs:
            response = self.client.post(path, json=settings)

        self.assertEqual(response.status_code, 200, response.text)
        events = [json.loads(line) for line in response.text.splitlines()]
        result = events[-1]
        self.assertEqual(result["type"], "result")
        self.assertTrue(result["ok"], result["message"])
        self.assertFalse(result["cancelled"])
        self.assertTrue(any(event["type"] == "progress" and event["completed"] > 0 for event in events))
        job = self.db.get(models.GenerationJob, events[0]["job_id"])
        self.assertEqual(response.headers["X-Generation-Job-Id"], str(job.id))
        self.assertEqual((job.status, job.message), ("completed", result["message"]))
        status = self.client.get(f"/generation-jobs/{job.id}")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertEqual(status.headers["Cache-Control"], "no-store")
        self.assertEqual(status.json(), self.client.get("/generation-jobs?limit=1").json()[0])
        self.assertIsNotNone(job.started_at)
        self.assertIsNotNone(job.finished_at)
        lessons = self.db.query(models.ScheduleEntry).all()
        self.assertEqual([(row.plan_id, row.is_generated) for row in lessons], [(item.plan.id, True)] * 2)
        self.db.refresh(item.group)
        self.assertEqual((item.group.weekly_hours, item.group.has_saturday), (6, True))
        self.assertIn(f"Failed to write request audit for POST {path}", logs.output[0])

        audits = self.db.query(models.AuditLog).filter_by(action="request", path=path)
        self.assertEqual(audits.count(), 0)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DROP TRIGGER reject_stream_audit")
        repeat = self.client.post(path, json=settings)
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertTrue(json.loads(repeat.text.splitlines()[-1])["ok"])
        self.assertEqual(audits.one().status_code, 200)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 2)

    def test_stream_generation_stops_when_running_status_cannot_be_saved(self):
        self.fixture()
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_generation_start BEFORE UPDATE ON generation_jobs "
                "WHEN NEW.status = 'running' BEGIN SELECT RAISE(ABORT, 'start unavailable'); END"
            )
        with patch.object(solver, "trigger_global_generation") as generate:
            response = self.client.post("/generate_schedule/stream")

        self.assertEqual(response.status_code, 200, response.text)
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual([event["type"] for event in events], ["job", "result"])
        self.assertFalse(events[-1]["ok"])
        generate.assert_not_called()
        job = self.db.get(models.GenerationJob, events[0]["job_id"])
        self.assertEqual((job.status, job.message), ("failed", events[-1]["message"]))
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_generation_job_status_requires_admin_and_reports_missing_job(self):
        self.db.add(models.GenerationJob(id=17, status="interrupted", created_at=utc_now()))
        reader = models.User(login="schedule-reader", password_hash="unused", role="user", is_active=True)
        self.db.add(reader)
        self.db.commit()
        with TestClient(main.app) as client:
            self.assertEqual(client.get("/generation-jobs/17").status_code, 401)
            client.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertEqual(client.get("/generation-jobs/17").status_code, 403)
        self.assertEqual(self.client.get("/generation-jobs/18").status_code, 404)
        self.assertEqual(self.client.get("/generation-jobs/17").json()["status"], "interrupted")

    def test_generation_rolls_back_schedule_if_completed_status_cannot_be_saved(self):
        item = self.fixture()
        item.plan.max_weekly_hours = 2
        self.db.add(models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            week_number=1, day_of_week=2, time_slot=1,
            subject_name="Старое расписание", is_generated=True,
        ))
        self.db.commit()
        schedule = models.ScheduleEntry.__table__
        previous_rows = self.db.execute(schedule.select().order_by(schedule.c.id)).all()
        settings = [{"group_id": item.group.id, "weekly_hours": 6, "has_saturday": True}]

        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_generation_completion BEFORE UPDATE ON generation_jobs "
                "WHEN NEW.status = 'completed' BEGIN SELECT RAISE(ABORT, 'completion unavailable'); END"
            )

        with CsrfTestClient(main.app, cookies=self.client.cookies, raise_server_exceptions=False) as client:
            for endpoint in ("/generate_schedule/", "/generate_schedule/stream"):
                with self.subTest(endpoint=endpoint):
                    streaming = endpoint.endswith("/stream")
                    response = client.post(endpoint, **({"json": settings} if streaming else {}))
                    if streaming:
                        self.assertEqual(response.status_code, 200, response.text)
                        events = [json.loads(line) for line in response.text.splitlines()]
                        self.assertTrue(any(event["type"] == "progress" and event["completed"] > 0 for event in events))
                        self.assertFalse(events[-1]["ok"])
                    else:
                        self.assertEqual(response.status_code, 500, response.text)
                    self.assertEqual(self.db.execute(schedule.select().order_by(schedule.c.id)).all(), previous_rows)
                    self.db.refresh(item.group)
                    self.assertEqual((item.group.weekly_hours, item.group.has_saturday), (4, False))
                    job = self.db.query(models.GenerationJob).order_by(models.GenerationJob.id.desc()).first()
                    self.assertEqual(job.status, "failed")

            with self.engine.begin() as connection:
                connection.exec_driver_sql("DROP TRIGGER reject_generation_completion")
            retry = client.post("/generate_schedule/stream", json=settings)
            self.assertEqual(retry.status_code, 200, retry.text)
            events = [json.loads(line) for line in retry.text.splitlines()]
            result = events[-1]
            self.assertTrue(result["ok"], result["message"])
            progress = [event for event in events if event["type"] == "progress"][-1]
            job = self.db.query(models.GenerationJob).order_by(models.GenerationJob.id.desc()).first()
            self.assertEqual((job.status, job.message), ("completed", result["message"]))
            self.assertEqual((job.completed, job.total), (progress["completed"], progress["total"]))
            self.assertEqual([row.subject_name for row in self.db.query(models.ScheduleEntry)], [item.plan.subject_name] * 2)
            self.db.refresh(item.group)
            self.assertEqual((item.group.weekly_hours, item.group.has_saturday), (6, True))

    def test_stream_cancellation_at_commit_discards_schedule_settings_and_completed_status(self):
        item = self.fixture()
        item.plan.max_weekly_hours = 2
        self.db.commit()
        commit = solver.GenerationControl.commit

        def cancel_before_commit(control, db):
            self.assertEqual(db.query(models.ScheduleEntry).count(), 2)
            self.assertEqual(db.query(models.GenerationJob).one().status, "completed")
            self.assertTrue(control.request_cancel())
            return commit(control, db)

        with patch.object(solver.GenerationControl, "commit", autospec=True, side_effect=cancel_before_commit):
            response = self.client.post("/generate_schedule/stream", json=[
                {"group_id": item.group.id, "weekly_hours": 6, "has_saturday": True},
            ])

        self.assertEqual(response.status_code, 200, response.text)
        result = json.loads(response.text.splitlines()[-1])
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["ok"])
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)
        self.db.refresh(item.group)
        self.assertEqual((item.group.weekly_hours, item.group.has_saturday), (4, False))
        job = self.db.query(models.GenerationJob).one()
        self.assertEqual((job.status, job.message), ("cancelled", result["message"]))

    def test_partial_semester_generation_still_saves_new_lessons(self):
        item = self.fixture()
        item.teacher.working_days = "2"
        item.term.end_date = date(2026, 9, 4)
        item.term.weekly_hours_limit = 4
        item.plan.total_hours = 8
        self.db.add(models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            week_number=1, day_of_week=2, time_slot=1,
            subject_name="Старая генерация", is_generated=True,
        ))
        self.db.commit()

        response = self.client.post("/generate_schedule/", params={"term_number": 1})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("не доставлено 4 ч.", response.json()["message"])
        entries = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(entries), 4)
        self.assertTrue(all(entry.subject_name == item.plan.subject_name for entry in entries))

    def test_generation_lock_released_when_job_creation_fails(self):
        for endpoint in ("/generate_schedule/", "/generate_schedule/stream"):
            with self.subTest(endpoint=endpoint):
                with patch.object(generation, "create_generation_job", side_effect=RuntimeError("database failure")):
                    with self.assertRaisesRegex(RuntimeError, "database failure"):
                        self.client.post(endpoint)
                self.assertTrue(generation_jobs.generation_lock.acquire(blocking=False))
                generation_jobs.generation_lock.release()
                with patch.object(solver, "trigger_global_generation", return_value=(True, "ok")):
                    retry = self.client.post(endpoint)
                self.assertEqual(retry.status_code, 200)
                if endpoint.endswith('/stream'):
                    self.assertIn('"ok": true', retry.text)
                else:
                    self.assertEqual(retry.json()['status'], 'success')

    def test_startup_marks_unfinished_generation_jobs_as_interrupted(self):
        item = self.fixture()
        self.db.add(models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name="Сохранённое расписание", week_number=1, day_of_week=2, time_slot=1,
        ))
        begun = utc_now()
        for status in ("queued", "running", "completed", "failed", "cancelled"):
            self.db.add(models.GenerationJob(
                status=status, created_at=begun, started_at=begun if status == "running" else None,
                finished_at=begun if status in {"completed", "failed", "cancelled"} else None,
                completed=1, total=3, message=status,
            ))
        self.db.commit()
        schedule = models.ScheduleEntry.__table__
        previous_rows = self.db.execute(schedule.select()).all()

        with patch.dict(os.environ, {"APP_ENV": ""}):
            with TestClient(main.app):
                pass
        self.db.expire_all()
        jobs = self.db.query(models.GenerationJob).order_by(models.GenerationJob.id).all()
        self.assertEqual([job.status for job in jobs], ["interrupted", "interrupted", "completed", "failed", "cancelled"])
        self.assertTrue(all(job.finished_at >= begun for job in jobs[:2]))
        self.assertEqual((jobs[1].started_at, jobs[1].completed, jobs[1].total), (begun, 1, 3))
        self.assertEqual([(job.message, job.finished_at) for job in jobs[2:]], [(job.status, begun) for job in jobs[2:]])
        previous_finish = jobs[0].finished_at
        with patch.dict(os.environ, {"APP_ENV": ""}):
            with TestClient(main.app):
                pass
        self.db.refresh(jobs[0])
        self.assertEqual(jobs[0].finished_at, previous_finish)
        self.assertEqual(self.db.execute(schedule.select()).all(), previous_rows)

    def test_startup_preserves_jobs_while_another_worker_holds_the_generation_lock(self):
        import fcntl

        self.db.add(models.GenerationJob(status="running", created_at=utc_now()))
        self.db.commit()
        database_path = Path(self.engine.url.database)
        with database_path.with_name(f".{database_path.name}.generation.lock").open("ab") as other_worker:
            fcntl.flock(other_worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.dict(os.environ, {"APP_ENV": ""}):
                with TestClient(main.app):
                    pass
            self.assertEqual(self.client.post("/generate_schedule/").status_code, 409)
            self.assertEqual(self.client.post("/generate_schedule/stream").status_code, 409)
            self.assertEqual(self.db.query(models.GenerationJob).one().status, "running")

        item = self.fixture()
        item.plan.max_weekly_hours = 2
        self.db.commit()
        response = self.client.post("/generate_schedule/")
        self.assertEqual(response.status_code, 200, response.text)
        jobs = self.db.query(models.GenerationJob).order_by(models.GenerationJob.id).all()
        self.assertEqual([job.status for job in jobs], ["interrupted", "completed"])

    def test_stream_generation_lock_released_when_thread_cannot_start(self):
        with patch.object(generation.threading.Thread, "start", side_effect=RuntimeError("thread failure")):
            with self.assertRaisesRegex(RuntimeError, "thread failure"):
                self.client.post("/generate_schedule/stream")
        self.assertTrue(generation_jobs.generation_lock.acquire(blocking=False))
        generation_jobs.generation_lock.release()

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
        self.assertTrue(generation_jobs.generation_lock.acquire(blocking=False))
        generation_jobs.generation_lock.release()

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
        self.client.cookies.set("elunavi_session", self.session_token(admin.id))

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
                subject_name="Математика", total_hours=2, max_weekly_hours=4,
                group_id=group.id, teacher_id=teacher.id, room_name=room.name,
                term_id=term.id, academic_year_id=year.id,
            )
            self.db.add(plan)
        self.db.commit()
        return SimpleNamespace(room=room, teacher=teacher, group=group, year=year, term=term, plan=plan)

    def test_grid_size_is_shared_and_only_admins_can_change_it(self):
        path = "/schedule/grid-settings"
        self.assertEqual(self.client.get(path).json(), {"default_slots": 12})
        for value in (0, 31, 8.5, True):
            self.assertEqual(self.client.put(path, json={"default_slots": value}).status_code, 422)
        for value in (15, 20, 8, 30):
            saved = self.client.put(path, json={"default_slots": value})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json(), {"default_slots": value})
        reader = models.User(login="grid-reader", password_hash="unused", role="user", is_active=True)
        self.db.add(reader)
        self.db.commit()
        with CsrfTestClient(main.app) as client:
            client.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertEqual(client.get(path).json(), {"default_slots": 30})
            self.assertEqual(client.put(path, json={"default_slots": 15}).status_code, 403)
        self.assertEqual(self.db.query(models.ScheduleGridSettings).one().default_slots, 30)

    def test_lesson_slots_through_thirty_support_lookup_creation_edit_and_export(self):
        item = self.fixture()
        slot = {"group_id": item.group.id, "term_id": item.term.id,
                "week_number": 1, "day_of_week": 2, "time_slot": 13}
        options = self.client.get("/schedule/available-options", params=slot)
        self.assertEqual(options.status_code, 200, options.text)
        self.assertIn(item.plan.id, options.json()["plans"])
        self.assertEqual(self.client.get("/schedule/available-options", params={**slot, "time_slot": 31}).status_code, 400)
        data = {
            **slot, "academic_year_id": item.year.id, "plan_id": item.plan.id,
            "subject_name": item.plan.subject_name, "teacher_id": item.teacher.id, "room_name": item.room.name,
        }
        added = self.client.post("/schedule/", json=data)
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(self.client.post("/schedule/", json=data).status_code, 409)
        self.assertEqual(self.client.post("/schedule/", json={**data, "time_slot": 31}).status_code, 422)
        lesson_path = f"/schedule/{added.json()['id']}"
        edited = self.client.put(lesson_path, json={**data, "time_slot": 30})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["time_slot"], 30)
        self.assertEqual(self.client.put(lesson_path, json={**data, "time_slot": 31}).status_code, 422)
        self.assertEqual(self.client.put("/schedule/grid-settings", json={"default_slots": 8}).status_code, 200)
        entries = self.client.get("/schedule/", params={"term_id": item.term.id}).json()
        self.assertEqual([entry["time_slot"] for entry in entries], [30])
        for path in ("/export/schedule.pdf", "/export/teachers.pdf"):
            with self.subTest(path=path):
                pdf = self.client.get(path, params={"academic_year_id": item.year.id, "day": 2})
                self.assertEqual(pdf.status_code, 200)
                text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.content)).pages)
                self.assertIn("30", text)
                self.assertIn(item.plan.subject_name, text)

    def test_generation_counts_manual_slots_above_twelve_against_term_limit(self):
        item = self.fixture()
        item.term.weekly_hours_limit = 4
        item.plan.total_hours = 4
        self.db.add_all([models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            week_number=1, day_of_week=2, time_slot=slot, schedule_date=date(2026, 9, 1),
            subject_name="Ручное занятие", is_generated=False,
        ) for slot in (29, 30)])
        self.db.commit()

        response = self.client.post("/generate_schedule/")
        self.assertEqual(response.status_code, 200, response.text)
        lessons = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(lessons), 4)
        self.assertEqual(sorted(row.time_slot for row in lessons if not row.is_generated), [29, 30])
        self.assertTrue(all(row.time_slot <= solver.SLOTS_PER_DAY for row in lessons if row.is_generated))

    def test_grid_settings_migration_keeps_0009_schedule_entries(self):
        item = self.fixture()
        self.db.add(models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            week_number=1, day_of_week=2, time_slot=12, schedule_date=date(2026, 9, 1),
            subject_name="Старое занятие",
        ))
        self.db.commit()
        entries = models.ScheduleEntry.__table__
        before = self.db.execute(entries.select()).all()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE schedule_grid_settings")
            connection.exec_driver_sql("CREATE TABLE schema_migrations (version VARCHAR PRIMARY KEY, applied_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
            connection.exec_driver_sql("INSERT INTO schema_migrations (version) VALUES ('0009_telegram_publication_requests')")

        self.assertTrue(migrations.upgrade(self.engine))
        self.assertFalse(migrations.upgrade(self.engine))
        self.assertEqual(self.db.execute(entries.select()).all(), before)
        self.assertEqual(self.client.get("/schedule/grid-settings").json(), {"default_slots": 12})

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
        encoded = security.hash_password("a-long-test-password")
        self.assertTrue(security.verify_password("a-long-test-password", encoded))
        self.assertFalse(security.verify_password("incorrect", encoded))
        self.assertFalse(security.verify_password("broken", "not-a-hash"))

    def test_session_is_accepted_and_tampering_rejected(self):
        user = models.User(id=41, login="session-user", password_hash="unused", is_active=True)
        self.db.add(user)
        self.db.commit()
        token = self.session_token(41)
        request = SimpleNamespace(cookies={"elunavi_session": token})
        self.assertEqual(security.current_user(request, self.db).id, 41)
        request.cookies["elunavi_session"] = token[:-1] + ("0" if token[-1] != "0" else "1")
        with self.assertRaises(HTTPException) as raised:
            security.current_user(request, self.db)
        self.assertEqual(raised.exception.status_code, 401)

    def test_login_sets_http_only_session_and_wrong_password_is_rejected(self):
        self.db.add(models.User(
            login="dispatch", password_hash=security.hash_password("secure-pass"),
            role="admin", is_active=True,
        ))
        self.db.commit()
        response = self.client.post("/auth/login", json={"login": "dispatch", "password": "secure-pass"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("Max-Age=86400", response.headers["set-cookie"])
        self.assertEqual(response.json()["role"], "admin")
        self.client.cookies.set("schedule_session", "edusync-session")
        self.assertEqual(self.client.get("/auth/me").json()["login"], "dispatch")
        wrong = self.client.post("/auth/login", json={"login": "dispatch", "password": "wrong-pass"})
        self.assertEqual(wrong.status_code, 401)

    def test_logout_revokes_copied_cookie_but_not_other_sessions(self):
        token = self.client.cookies.get("elunavi_session")
        second = self.session_token(1)
        self.assertNotEqual(token, second)
        self.assertEqual(self.client.post("/auth/logout").status_code, 200)
        self.client.cookies.set("elunavi_session", token)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("elunavi_session", second)
        self.assertEqual(self.client.get("/auth/me").status_code, 200)

    def test_real_logins_create_independent_sessions(self):
        self.db.add(models.User(login="multi-login", password_hash=security.hash_password("long-password"), role="user", is_active=True))
        self.db.commit()
        self.client.cookies.clear()
        data = {"login": "multi-login", "password": "long-password"}
        self.assertEqual(self.client.post("/auth/login", json=data).status_code, 200)
        first = self.client.cookies.get("elunavi_session")
        self.assertEqual(self.client.post("/auth/login", json=data).status_code, 200)
        second = self.client.cookies.get("elunavi_session")
        self.assertNotEqual(first, second)
        self.assertEqual(self.client.post("/auth/logout").status_code, 200)
        self.client.cookies.set("elunavi_session", second, domain="testserver.local")
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("elunavi_session", first, domain="testserver.local")
        self.assertEqual(self.client.get("/auth/me").status_code, 200)

    def test_password_change_and_block_revoke_all_sessions(self):
        owner = models.User(login="owner-revocation", password_hash="unused", role="owner", is_active=True)
        target = models.User(login="target-revocation", password_hash=security.hash_password("old-password"), role="user", is_active=True)
        self.db.add_all([owner, target])
        self.db.commit()
        tokens = [self.session_token(target.id), self.session_token(target.id)]
        self.client.cookies.set("elunavi_session", self.session_token(owner.id))
        response = self.client.put(f"/users/{target.id}", json={"password": "new-password"})
        self.assertEqual(response.status_code, 200, response.text)
        owner_token = self.client.cookies.get("elunavi_session")
        for token in tokens:
            self.client.cookies.set("elunavi_session", token)
            self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("elunavi_session", owner_token)
        fresh = self.session_token(target.id)
        self.assertEqual(self.client.put(f"/users/{target.id}", json={"is_active": False}).status_code, 200)
        self.assertEqual(self.client.put(f"/users/{target.id}", json={"is_active": True}).status_code, 200)
        self.client.cookies.set("elunavi_session", fresh)
        self.assertEqual(self.client.get("/auth/me").status_code, 401)

    def test_expired_and_legacy_sessions_are_rejected_and_tokens_are_hashed(self):
        import hashlib
        import time
        token = self.client.cookies.get("elunavi_session")
        stored = self.db.get(models.UserSession, hashlib.sha256(token.encode()).hexdigest())
        self.assertIsNotNone(stored)
        self.assertNotEqual(stored.token_hash, token)
        stored.expires_at = int(time.time()) - 1
        self.db.commit()
        self.assertEqual(self.client.get("/auth/me").status_code, 401)
        self.client.cookies.set("elunavi_session", "1:123456:" + "a" * 64)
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
        self.client.cookies.set("elunavi_session", self.session_token(editor.id))
        denied = self.client.post("/rooms/", json={"name": "101"})
        self.assertEqual(denied.status_code, 403)
        denied = self.client.post("/subjects/", json={"name": "Математика"})
        self.assertEqual(denied.status_code, 403)

    def test_page_access_matches_owner_admin_and_reader_roles(self):
        accounts = {
            role: models.User(login=f"page-access-{role}", password_hash="unused", role=role, is_active=True)
            for role in ("owner", "admin", "user")
        }
        self.db.add_all(accounts.values())
        self.db.commit()
        admin_pages = (
            "groups_subjects", "academic_years", "teachers", "admin", "progress",
            "algorithm_settings", "college_catalog", "vedomost", "audit",
        )
        with TestClient(main.app, follow_redirects=False) as client:
            for role, account in accounts.items():
                client.cookies.set("elunavi_session", self.session_token(account.id))
                with self.subTest(role=role):
                    self.assertEqual(client.get("/html/index.html").status_code, 200)
                    self.assertEqual(client.get("/academic-years/").status_code, 200)
                    legacy = client.get("/index.html")
                    self.assertEqual(legacy.status_code, 307)
                    self.assertEqual(legacy.headers["location"], "/html/index.html")
                    self.assertEqual(
                        client.get("/html/users.html").status_code, 200 if role == "owner" else 307,
                    )
                    for page in admin_pages:
                        response = client.get(f"/html/{page}.html")
                        self.assertEqual(response.status_code, 307 if role == "user" else 200, page)
                        if role == "user":
                            self.assertEqual(response.headers["location"], "/", page)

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
        self.assertEqual(self.client.get("/teachers-workload/?term_number=0").status_code, 422)

    def test_academic_year_create_update_and_activate(self):
        item = self.fixture(with_plan=False)
        created = self.client.post("/academic-years/", json={
            "name": "2027-2028", "start_date": "2027-09-01", "end_date": "2028-08-31", "is_active": False,
        })
        self.assertEqual(created.status_code, 200, created.text)
        updated = self.client.put(f"/academic-years/{created.json()['id']}", json={
            "name": "2027-2028 обновлён", "start_date": "2027-09-02", "end_date": "2028-08-31",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertFalse(updated.json()["is_active"])
        self.assertEqual(self.db.query(models.AcademicYear.id).filter_by(is_active=True).scalar(), item.year.id)

        target = created.json()["id"]
        for _ in range(2):
            activated = self.client.post(f"/academic-years/{target}/activate")
            self.assertEqual(activated.status_code, 200, activated.text)
            self.assertTrue(activated.json()["is_active"])
            self.assertEqual(self.db.query(models.AcademicYear.id).filter_by(is_active=True).scalar(), target)

    def test_catalog_resources_are_shared_and_attached_independently_per_year(self):
        old = self.fixture()
        subject = models.Subject(name=old.plan.subject_name)
        self.db.add(subject)
        self.db.commit()
        new_year = self.client.post("/academic-years/", json={
            "name": "2027-2028", "start_date": "2027-09-01", "end_date": "2028-08-31", "is_active": False,
        }).json()["id"]
        prefix = f"/academic-years/{new_year}/catalog"
        sample = {"groups": old.group, "teachers": old.teacher, "rooms": old.room, "subjects": subject}

        def ids(kind, year=None):
            response = self.client.get(f"/{kind}/", params={"academic_year_id": year} if year else {})
            self.assertEqual(response.status_code, 200, response.text)
            return [row["id"] for row in response.json()]

        new_group = self.client.post("/groups/?create_term=false", json={"number": 711})
        self.assertEqual(new_group.status_code, 200, new_group.text)
        new_group_id = new_group.json()["id"]
        self.assertIn(new_group_id, ids("groups"))
        self.assertNotIn(new_group_id, ids("groups", old.year.id))
        self.assertEqual(self.client.post(f"{prefix}/groups", json={"ids": [new_group_id, 99999]}).status_code, 404)
        self.assertEqual(ids("groups", new_year), [])

        for kind, resource in sample.items():
            with self.subTest(kind=kind):
                self.assertIn(resource.id, ids(kind))
                self.assertEqual(ids(kind, old.year.id), [resource.id])
                self.assertEqual(ids(kind, new_year), [])
                self.assertEqual(self.client.delete(
                    f"/academic-years/{old.year.id}/catalog/{kind}/{resource.id}",
                ).status_code, 409)
                for _ in range(2):
                    added = self.client.post(f"{prefix}/{kind}", json={"ids": [resource.id, resource.id]})
                    self.assertEqual(added.status_code, 204, added.text)
                self.assertEqual(ids(kind, new_year), [resource.id])
                self.assertEqual(self.client.delete(f"/{kind}/{resource.id}").status_code, 409)

        self.assertEqual(self.client.delete(f"/academic-years/{new_year}").status_code, 409)
        self.assertEqual(self.client.get("/course_plans/", params={"academic_year_id": new_year}).json(), [])
        self.assertEqual(self.client.get("/course_plans/", params={"academic_year_id": old.year.id}).json()[0]["id"], old.plan.id)

        for kind, resource in sample.items():
            removed = self.client.delete(f"{prefix}/{kind}/{resource.id}")
            self.assertEqual(removed.status_code, 204, removed.text)
            self.assertEqual(ids(kind, new_year), [])
            self.assertIn(resource.id, ids(kind))
            self.assertEqual(ids(kind, old.year.id), [resource.id])
        added = self.client.post(f"{prefix}/groups", json={"ids": [new_group_id]})
        self.assertEqual(added.status_code, 204, added.text)
        self.assertEqual(ids("groups", new_year), [new_group_id])
        self.assertEqual(ids("groups", old.year.id), [old.group.id])

        reader = models.User(login="catalog-reader", password_hash="unused", role="user", is_active=True)
        self.db.add(reader)
        self.db.commit()
        with CsrfTestClient(main.app, follow_redirects=False) as viewer:
            viewer.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertEqual(viewer.get("/html/college_catalog.html").status_code, 307)
            self.assertEqual(viewer.post(f"{prefix}/groups", json={"ids": [old.group.id]}).status_code, 403)

        self.assertEqual(self.client.delete(f"{prefix}/groups/{new_group_id}").status_code, 204)
        self.assertEqual(self.client.delete(f"/academic-years/{new_year}").status_code, 204)

    def test_catalog_batch_validates_every_id_before_attaching_any_resource(self):
        item = self.fixture()
        subject = models.Subject(name=item.plan.subject_name)
        later = models.AcademicYear(
            name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31), is_active=False,
        )
        self.db.add_all([subject, later])
        self.db.commit()
        for kind, resource in (
            ("groups", item.group), ("teachers", item.teacher), ("rooms", item.room), ("subjects", subject),
        ):
            catalog = f"/academic-years/{later.id}/catalog/{kind}"
            for ids, status in (([], 422), ([resource.id, 0], 422), ([resource.id, 99999], 404)):
                with self.subTest(kind=kind, ids=ids):
                    response = self.client.post(catalog, json={"ids": ids})
                    self.assertEqual(response.status_code, status, response.text)
                    self.assertEqual(self.client.get(f"/{kind}/", params={"academic_year_id": later.id}).json(), [])

    def test_catalog_teacher_keeps_id_in_year_and_plan_until_last_assignment_is_removed(self):
        item = self.fixture(with_plan=False)
        new_teacher = self.client.post("/teachers/", json={"name": "Проверка привязки преподавателя"})
        self.assertEqual(new_teacher.status_code, 200, new_teacher.text)
        teacher_id = new_teacher.json()["id"]
        year_params = {"academic_year_id": item.year.id}
        catalog_path = f"/academic-years/{item.year.id}/catalog/teachers"

        def teacher_ids(params=None):
            response = self.client.get("/teachers/", params=params)
            self.assertEqual(response.status_code, 200, response.text)
            return [row["id"] for row in response.json()]

        self.assertIn(teacher_id, teacher_ids())
        self.assertNotIn(teacher_id, teacher_ids(year_params))
        attached = self.client.post(catalog_path, params={"active_only": "true"}, json={"ids": [teacher_id]})
        self.assertEqual(attached.status_code, 204, attached.text)
        self.assertIn(teacher_id, teacher_ids(year_params))

        plan = self.client.post("/course_plans/", json={
            "subject_name": "Проверка привязки", "total_hours": 6, "max_weekly_hours": 4,
            "teacher_id": teacher_id, "group_id": item.group.id, "term_id": item.term.id,
        })
        self.assertEqual(plan.status_code, 200, plan.text)
        plan_id = plan.json()["id"]
        self.assertEqual(plan.json()["teacher_id"], teacher_id)
        self.assertEqual(self.client.delete(f"{catalog_path}/{teacher_id}").status_code, 409)
        self.assertEqual(self.client.get("/course_plans/", params=year_params).json()[0]["teacher_id"], teacher_id)

        self.assertEqual(self.client.delete(f"/course_plans/{plan_id}").status_code, 200)
        detached = self.client.delete(f"{catalog_path}/{teacher_id}")
        self.assertEqual(detached.status_code, 204, detached.text)
        self.assertNotIn(teacher_id, teacher_ids(year_params))
        self.assertIn(teacher_id, teacher_ids())

    def test_viewing_another_year_leaves_the_active_year_unchanged(self):
        item = self.fixture(with_plan=False)
        other = models.AcademicYear(
            name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31), is_active=False,
        )
        self.db.add(other)
        self.db.commit()
        reader = models.User(login="schedule-reader", password_hash="unused", role="user", is_active=True)
        self.db.add(reader)
        self.db.commit()
        self.client.cookies.set("elunavi_session", self.session_token(reader.id))

        for endpoint in ("/group-terms/", "/schedule/"):
            response = self.client.get(endpoint, params={"academic_year_id": other.id})
            self.assertEqual(response.status_code, 200, response.text)
        response = self.client.post(f"/academic-years/{other.id}/activate")
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.db.query(models.AcademicYear.id).filter_by(is_active=True).scalar(), item.year.id)

    def test_only_admin_can_delete_an_empty_inactive_academic_year(self):
        year_data = {"name": "Проверка удаления", "start_date": "2027-09-01", "end_date": "2028-08-31"}
        active = self.client.post("/academic-years/", json={**year_data, "name": "Действующий год"}).json()
        empty = self.client.post("/academic-years/", json={**year_data, "is_active": False}).json()
        active_path = f"/academic-years/{active['id']}"
        empty_path = f"/academic-years/{empty['id']}"
        flags = {row["id"]: row["can_delete"] for row in self.client.get("/academic-years/").json()}
        self.assertEqual(flags, {active["id"]: False, empty["id"]: True})
        self.assertEqual(self.client.delete(active_path).status_code, 409)
        self.assertEqual(TestClient.request(self.client, "DELETE", empty_path).status_code, 403)

        reader = models.User(login="year-reader", password_hash="unused", role="user", is_active=True)
        self.db.add(reader)
        self.db.commit()
        with CsrfTestClient(main.app) as viewer:
            viewer.cookies.set("elunavi_session", self.session_token(reader.id))
            self.assertTrue(all(not row["can_delete"] for row in viewer.get("/academic-years/").json()))
            self.assertEqual(viewer.delete(empty_path).status_code, 403)

        self.assertEqual(self.client.delete(empty_path).status_code, 204)
        self.assertEqual(self.client.delete(empty_path).status_code, 404)
        self.assertEqual([row["id"] for row in self.client.get("/academic-years/").json()], [active["id"]])

    def test_academic_year_deletion_rechecks_every_kind_of_linked_data(self):
        item = self.fixture(with_plan=False)
        day = date(2027, 9, 1)
        dependencies = [
            models.GroupTerm(group_id=item.group.id, term_number=1, name="Семестр", start_week=1, weeks=1),
            models.CoursePlan(group_id=item.group.id, subject_name="Математика"),
            models.ScheduleEntry(group_id=item.group.id, subject_name="Математика"),
            models.ArchivedWeek(group_id=item.group.id, week_number=1, is_archived=True),
            models.AcademicDayOff(day_date=day),
            models.GroupBreakDay(group_id=item.group.id, day_date=day),
            models.TeacherVacation(teacher_id=item.teacher.id, start_date=day, end_date=day),
        ]
        for dependency in dependencies:
            with self.subTest(table=dependency.__tablename__):
                created = self.client.post("/academic-years/", json={
                    "name": dependency.__tablename__, "start_date": "2027-09-01",
                    "end_date": "2028-08-31", "is_active": False,
                })
                self.assertEqual(created.status_code, 200)
                year_id = created.json()["id"]

                def can_delete():
                    years = self.client.get("/academic-years/").json()
                    return next(year["can_delete"] for year in years if year["id"] == year_id)

                self.assertTrue(can_delete())
                dependency.academic_year_id = year_id
                self.db.add(dependency)
                self.db.commit()
                self.assertEqual(self.client.delete(f"/academic-years/{year_id}").status_code, 409)
                self.assertFalse(can_delete())
                self.assertEqual(self.db.get(type(dependency), dependency.id).academic_year_id, year_id)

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

    def test_archive_all_uses_only_year_groups_and_ignores_released_locks(self):
        item = self.fixture(with_plan=False)
        catalog_only = models.Group(number=999)
        linked = models.Group(number=550)
        self.db.add_all([catalog_only, linked])
        self.db.flush()
        self.db.execute(models.YEAR_CATALOG_TABLES["groups"].insert().values(
            academic_year_id=item.year.id, resource_id=linked.id,
        ))
        self.db.add(models.ArchivedWeek(
            group_id=catalog_only.id, academic_year_id=item.year.id, week_number=2, is_archived=False,
        ))
        self.db.commit()
        scope = {"academic_year_id": item.year.id, "week_number": 1}
        groups = lambda: {row["id"] for row in self.client.get("/groups/", params={
            "academic_year_id": item.year.id,
        }).json()}
        self.assertEqual(groups(), {item.group.id, linked.id})
        self.assertEqual(self.client.get("/archived-weeks/status-all", params=scope).json()["total_groups"], 2)

        for archived in (True, False):
            with self.subTest(archived=archived):
                expected = {"is_archived": archived, "archived_count": 2 if archived else 0, "total_groups": 2}
                response = self.client.post("/archived-weeks/toggle-all", json=scope)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), expected)
                self.assertEqual(self.client.get("/archived-weeks/status-all", params=scope).json(), expected)
                self.assertEqual(groups(), {item.group.id, linked.id})
        self.assertEqual(self.db.query(models.ArchivedWeek).filter_by(group_id=catalog_only.id, week_number=1).count(), 0)
        self.assertEqual(self.client.post("/archived-weeks/toggle", json={
            **scope, "group_id": catalog_only.id,
        }).status_code, 404)
        self.assertEqual(self.client.delete(f"/academic-years/{item.year.id}/catalog/groups/{linked.id}").status_code, 204)
        self.assertEqual(groups(), {item.group.id})

    def test_archive_all_does_not_propagate_locks_and_released_rows_allow_deletion(self):
        item = self.fixture(with_plan=False)
        stray = models.Group(number=999)
        empty = models.AcademicYear(
            name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31), is_active=False,
        )
        self.db.add_all([stray, empty])
        self.db.flush()
        self.db.add_all([
            models.ArchivedWeek(group_id=stray.id, academic_year_id=item.year.id, week_number=2, is_archived=True),
            models.ArchivedWeek(group_id=item.group.id, academic_year_id=empty.id, week_number=3, is_archived=False),
            models.ArchivedWeek(group_id=stray.id, academic_year_id=item.year.id, week_number=3, is_archived=False),
        ])
        self.db.commit()

        scope = {"academic_year_id": item.year.id, "week_number": 1}
        self.assertEqual(self.client.post("/archived-weeks/toggle-all", json=scope).json()["archived_count"], 1)
        self.assertEqual(self.db.query(models.ArchivedWeek).filter_by(group_id=stray.id, week_number=1).count(), 0)
        self.assertFalse(self.client.post("/archived-weeks/toggle-all", json=scope).json()["is_archived"])
        self.assertEqual(self.db.query(models.ArchivedWeek).filter_by(academic_year_id=item.year.id, week_number=1).count(), 0)

        self.assertEqual(self.client.delete(f"/groups/{stray.id}").status_code, 409)
        released = self.client.post("/archived-weeks/toggle", json={**scope, "group_id": stray.id, "week_number": 2})
        self.assertEqual(released.json(), {"is_archived": False})
        self.assertEqual(self.db.query(models.ArchivedWeek).filter_by(group_id=stray.id, week_number=2).count(), 0)
        self.assertEqual(self.client.delete(f"/groups/{stray.id}").status_code, 200)
        listed = self.client.get("/academic-years/").json()
        self.assertTrue(next(year["can_delete"] for year in listed if year["id"] == empty.id))
        self.assertEqual(self.client.delete(f"/academic-years/{empty.id}").status_code, 204)
        self.assertEqual(self.db.query(models.ArchivedWeek).count(), 0)

    def test_owner_can_manage_users_but_not_delete_self(self):
        owner = models.User(login="owner", password_hash="unused", role="owner", is_active=True)
        self.db.add(owner)
        self.db.commit()
        self.client.cookies.set("elunavi_session", self.session_token(owner.id))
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
        }
        created = self.client.post("/schedule/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["academic_year_id"], item.year.id)
        self.assertEqual(created.json()["schedule_date"], "2026-09-01")
        payload["time_slot"] = 2
        updated = self.client.put(f"/schedule/{created.json()['id']}", json=payload)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["time_slot"], 2)
        self.assertEqual(self.client.delete(f"/schedule/{created.json()['id']}").status_code, 200)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_manual_lessons_can_exceed_plan_and_teacher_limits(self):
        item = self.fixture()
        item.plan.max_weekly_hours = 2
        item.teacher.max_hours_per_week = 1
        self.db.commit()
        payload = {
            "week_number": 1, "day_of_week": 2, "room_name": item.room.name,
            "teacher_id": item.teacher.id, "group_id": item.group.id,
            "subject_name": item.plan.subject_name, "term_id": item.term.id,
        }
        for slot in (1, 2, 3):
            response = self.client.post("/schedule/", json=dict(payload, time_slot=slot))
            self.assertEqual(response.status_code, 200, response.text)
        options = self.client.get("/schedule/available-options", params=dict(payload, time_slot=4))
        self.assertIn(item.plan.id, options.json()["plans"])
        self.assertIn(item.teacher.id, options.json()["teachers"])
        updated = self.client.put(f"/schedule/{response.json()['id']}", json=dict(payload, time_slot=4))
        self.assertEqual(updated.status_code, 200, updated.text)
        rows = self.db.query(models.ScheduleEntry).order_by(models.ScheduleEntry.time_slot).all()
        self.assertEqual([row.time_slot for row in rows], [1, 2, 4])
        self.assertTrue(all(not row.is_generated for row in rows))

    def test_schedule_rejects_mismatched_term_group_or_year_without_changing_rows(self):
        item = self.fixture()
        other_group = models.Group(number=346, course=1)
        other_year = models.AcademicYear(
            name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31), is_active=False,
        )
        self.db.add_all([other_group, other_year])
        self.db.commit()
        payload = {
            "week_number": 1, "day_of_week": 2, "time_slot": 1, "room_name": "101",
            "teacher_id": item.teacher.id, "group_id": item.group.id, "subject_name": "Математика",
            "term_id": item.term.id, "academic_year_id": item.year.id,
        }
        created = self.client.post("/schedule/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        entry_id = created.json()["id"]
        schedule = models.ScheduleEntry.__table__
        before = self.db.execute(schedule.select()).all()

        for field, value, message in (
            ("group_id", other_group.id, "Выбранный семестр не принадлежит этой группе"),
            ("academic_year_id", other_year.id, "Выбранный семестр относится к другому учебному году"),
            ("term_id", item.term.id + 100, "Выбранный семестр не принадлежит этой группе"),
        ):
            with self.subTest(field=field):
                invalid = dict(payload, time_slot=2, **{field: value})
                for response in (
                    self.client.post("/schedule/", json=invalid),
                    self.client.put(f"/schedule/{entry_id}", json=invalid),
                ):
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(response.json()["detail"], message)
                self.assertEqual(self.db.execute(schedule.select()).all(), before)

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

    def test_term_dates_must_keep_dated_and_legacy_lessons_inside(self):
        item = self.fixture()
        for day, when in ((2, date(2026, 9, 1)), (3, None)):
            self.db.add(models.ScheduleEntry(
                group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
                week_number=1, day_of_week=day, schedule_date=when, time_slot=1,
                subject_name=item.plan.subject_name, room_name=item.room.name,
            ))
        self.db.commit()
        schedule = models.ScheduleEntry.__table__
        previous = self.db.execute(schedule.select().order_by(schedule.c.id)).all()
        endpoint = f"/group-terms/{item.term.id}"
        payload = dict(group_id=item.group.id, academic_year_id=item.year.id, term_number=1, name=item.term.name)
        for start, end, lesson_date in (
            ("2026-09-02", "2026-09-07", "01.09.2026"),
            ("2026-09-01", "2026-09-01", "02.09.2026"),
        ):
            with self.subTest(start=start, end=end):
                response = self.client.put(endpoint, json=dict(payload, start_date=start, end_date=end))
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn(lesson_date, response.json()["detail"])
                self.db.refresh(item.term)
                self.assertEqual((item.term.start_date, item.term.end_date), (date(2026, 9, 1), date(2026, 9, 7)))
        response = self.client.put(endpoint, json=dict(payload, start_date="2026-09-01", end_date="2026-09-04"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["weeks"], 1)
        self.assertEqual(self.db.execute(schedule.select().order_by(schedule.c.id)).all(), previous)

    def test_year_dates_cannot_exclude_lessons_or_terms_or_shift_saved_weeks(self):
        item = self.fixture()
        lesson = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, week_number=1, day_of_week=2,
            time_slot=1, subject_name=item.plan.subject_name, room_name=item.room.name,
            schedule_date=date(2026, 9, 1),
        )
        self.db.add(lesson)
        self.db.commit()
        year_endpoint = f"/academic-years/{item.year.id}"
        schedule = models.ScheduleEntry.__table__
        previous = self.db.execute(schedule.select()).all()
        for start, end, conflict in (
            ("2026-08-24", "2027-08-31", "нумерацию недель"),
            ("2026-09-02", "2027-08-31", "01.09.2026"),
            ("2026-09-01", "2026-09-05", "семестр"),
        ):
            with self.subTest(start=start, end=end):
                response = self.client.put(year_endpoint, json=dict(name=item.year.name, start_date=start, end_date=end))
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn(conflict, response.json()["detail"].casefold())
                self.db.refresh(item.year)
                self.assertEqual((item.year.start_date, item.year.end_date), (date(2026, 9, 1), date(2027, 8, 31)))

        response = self.client.put(year_endpoint, json=dict(
            name=item.year.name, start_date="2026-08-31", end_date="2027-08-31",
        ))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["start_date"], "2026-08-31")
        self.assertEqual(self.db.execute(schedule.select()).all(), previous)

    def test_year_recalculates_empty_period_weeks_but_protects_archived_weeks(self):
        item = self.fixture(with_plan=False)
        archived = models.ArchivedWeek(
            academic_year_id=item.year.id, group_id=item.group.id, week_number=1, is_archived=True,
        )
        self.db.add(archived)
        self.db.commit()
        endpoint = f"/academic-years/{item.year.id}"
        payload = dict(name=item.year.name, start_date="2026-08-24", end_date="2027-08-31")
        response = self.client.put(endpoint, json=payload)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("архив", response.json()["detail"])
        self.db.refresh(item.term)
        self.assertEqual(item.term.start_week, 1)

        archived.week_number = 3
        self.db.commit()
        shortened = self.client.put(endpoint, json=dict(payload, start_date="2026-09-01", end_date="2026-09-07"))
        self.assertEqual(shortened.status_code, 409, shortened.text)
        self.assertIn("Архивная неделя №3", shortened.json()["detail"])

        archived.is_archived = False
        self.db.commit()
        response = self.client.put(endpoint, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.db.refresh(item.term)
        self.assertEqual((item.term.start_week, item.term.weeks), (2, 2))
        self.assertEqual((item.term.start_date, item.term.end_date), (date(2026, 9, 1), date(2026, 9, 7)))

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

    def test_catalog_group_deletion_preserves_terms_and_practice_days(self):
        item = self.fixture(with_plan=False)
        group_id = item.group.id
        year_id = item.year.id
        path = f"/groups/{group_id}"
        day = models.GroupBreakDay(
            group_id=group_id, academic_year_id=year_id, day_date=date(2026, 9, 2), title="Практика",
        )
        self.db.add(day)
        self.db.commit()
        self.assertEqual(self.client.delete(f"/academic-years/{year_id}/catalog/groups/{group_id}").status_code, 409)
        self.assertEqual(self.client.delete(path).status_code, 409)
        self.assertEqual(self.db.query(models.GroupTerm).filter_by(group_id=group_id).count(), 1)
        self.assertEqual(self.db.query(models.GroupBreakDay).filter_by(group_id=group_id).count(), 1)

        self.assertEqual(self.client.delete(f"/group-terms/{item.term.id}").status_code, 200)
        self.assertEqual(self.client.delete(path).status_code, 409)
        self.assertEqual(self.client.delete(f"/group-break-days/{day.id}").status_code, 200)
        self.assertEqual(self.client.delete(path).status_code, 200)
        self.db.expire_all()
        self.assertIsNone(self.db.get(models.Group, group_id))

    def test_catalog_group_deletion_preserves_standalone_calendar_records(self):
        year = models.AcademicYear(
            name="2026-2027", start_date=date(2026, 9, 1), end_date=date(2027, 8, 31), is_active=True,
        )
        common_hour = models.CuratorHour(day_of_week=2, time_slot=4)
        groups = [models.Group(number=number, course=1) for number in (691, 692, 693)]
        self.db.add_all([year, common_hour, *groups])
        self.db.flush()
        records = [
            models.ArchivedWeek(
                group_id=groups[0].id, academic_year_id=year.id, week_number=1, is_archived=True,
            ),
            models.CuratorHour(group_id=groups[1].id, day_of_week=2, time_slot=4),
            models.GroupCuratorHourOverride(
                group_id=groups[2].id, curator_hour_id=common_hour.id,
                schedule_date=date(2026, 9, 1), is_hidden=True,
            ),
        ]
        self.db.add_all(records)
        self.db.commit()

        for group, record in zip(groups, records, strict=True):
            model, row_id, group_id = type(record), record.id, group.id
            with self.subTest(calendar_record=model.__name__):
                response = self.client.delete(f"/groups/{group_id}")
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("Группа используется в календаре", response.json()["detail"])
                self.db.expire_all()
                self.assertIsNotNone(self.db.get(models.Group, group_id))
                self.assertEqual(self.db.get(model, row_id).group_id, group_id)

    def test_catalog_group_deletion_reports_linked_generation_rule(self):
        group = models.Group(number=691, course=1, semester_weeks=20)
        self.db.add(group)
        self.db.flush()
        self.db.add(models.AlgorithmRule(group_id=group.id, subject_name="Математика", weekly_hours=2))
        self.db.commit()
        response = self.client.delete(f"/groups/{group.id}")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "Сначала уберите правило для этой группы")
        self.assertEqual(self.db.query(models.AlgorithmRule).filter_by(group_id=group.id).count(), 1)

    def test_catalog_active_only_protects_add_and_remove_after_switch(self):
        item = self.fixture()
        later = models.AcademicYear(
            name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31), is_active=False,
        )
        self.db.add(later)
        self.db.commit()
        old_path = f"/academic-years/{item.year.id}/catalog"
        for kind, resource in (("groups", item.group), ("rooms", item.room), ("subjects", models.Subject(name="Другой предмет"))):
            if kind == "subjects":
                self.db.add(resource)
                self.db.commit()
            self.assertEqual(self.client.post(f"{old_path}/{kind}", json={"ids": [resource.id]}).status_code, 204)
        subject = self.db.query(models.Subject).filter_by(name="Другой предмет").one()
        unattached = models.Subject(name="Без привязки")
        self.db.add(unattached)
        self.db.commit()
        self.assertEqual(self.client.post(f"/academic-years/{later.id}/activate").status_code, 200)
        for kind, resource in (("groups", item.group), ("rooms", item.room), ("subjects", subject)):
            with self.subTest(kind=kind):
                result = self.client.delete(f"{old_path}/{kind}/{resource.id}?active_only=true")
                self.assertEqual(result.status_code, 409)
                self.assertIn("Активный учебный год изменился", result.json()["detail"])
        self.assertEqual(self.client.post(f"{old_path}/subjects?active_only=true", json={"ids": [unattached.id]}).status_code, 409)
        subjects = self.client.get("/subjects/", params={"academic_year_id": item.year.id}).json()
        self.assertEqual([row["id"] for row in subjects], [subject.id])
        self.assertEqual(self.client.delete(f"{old_path}/subjects/{subject.id}").status_code, 204)

    def test_teacher_writes_can_require_the_year_to_still_be_active(self):
        item = self.fixture()
        later = models.AcademicYear(name="2027-2028", start_date=date(2027, 9, 1),
                                    end_date=date(2028, 8, 31), is_active=False)
        self.db.add(later)
        self.db.commit()
        old_id = item.year.id
        self.assertEqual(self.client.post(f"/academic-years/{later.id}/activate").status_code, 200)
        stale = f"academic_year_id={old_id}&active_only=true"
        payload = {"name": "Имя для проверки"}
        self.assertEqual(self.client.post(f"/teachers/?{stale}", json=payload).status_code, 409)
        self.assertEqual(self.client.put(f"/teachers/{item.teacher.id}?{stale}", json=payload).status_code, 409)
        self.assertEqual(self.client.post(
            f"/academic-years/{old_id}/catalog/teachers?active_only=true", json={"ids": [item.teacher.id]},
        ).status_code, 409)
        self.db.expire_all()
        self.assertEqual(self.db.query(models.Teacher).count(), 1)
        self.assertEqual(item.teacher.name, "Преподаватель")

        created = self.client.post(f"/teachers/?academic_year_id={later.id}&active_only=true", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual([row["id"] for row in self.client.get(f"/teachers/?academic_year_id={later.id}").json()],
                         [created.json()["id"]])

    def test_teacher_vacation_writes_reject_a_stale_year(self):
        item = self.fixture()
        later = models.AcademicYear(
            name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31), is_active=False,
        )
        self.db.add(later)
        self.db.commit()
        path = "/teacher-vacations/"
        payload = {"teacher_id": item.teacher.id, "academic_year_id": item.year.id,
                   "start_date": "2026-09-02", "end_date": "2026-09-03"}
        saved = self.client.post(path + "?active_only=true", json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        original = saved.json()
        self.assertEqual(self.client.post(f"/academic-years/{later.id}/activate").status_code, 200)
        self.assertEqual(self.client.post(path + "?active_only=true", json=payload).status_code, 409)
        self.assertEqual(self.client.delete(f"{path}{original['id']}?active_only=true").status_code, 409)
        self.assertEqual(self.client.get(path).json(), [original])
        self.assertEqual(self.client.post(path + "?active_only=true", json={
            **payload, "academic_year_id": later.id,
        }).status_code, 400)

    def test_pydantic_rejects_out_of_range_schedule_coordinates(self):
        base = dict(week_number=1, day_of_week=1, time_slot=1, room_name="101", group_id=1, subject_name="Math")
        for field, value in (("week_number", 0), ("week_number", 54), ("day_of_week", 0), ("day_of_week", 7), ("time_slot", 0), ("time_slot", 31)):
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                schemas.ScheduleEntryCreate(**(base | {field: value}))

    def test_calendar_week_is_monday_based_and_year_boundary_safe(self):
        self.assertEqual(academic_calendar.calendar_week_for_date(date(2026, 9, 1), date(2026, 9, 1)), 1)
        self.assertEqual(academic_calendar.calendar_week_for_date(date(2026, 9, 1), date(2026, 9, 7)), 2)
        self.assertEqual(academic_calendar.calendar_week_for_date(date(2026, 9, 1), date(2026, 9, 8)), 2)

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

    def test_group_hours_are_independent_of_parallel_teacher_allocations(self):
        plan = SimpleNamespace(id=1, group_id=1, teacher_hours=10, teacher2_hours=8, total_hours=12)
        self.assertEqual(solver.SubjectDemand(plan, 3, "auto", 12).scheduled_total, 12)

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
        self.assertEqual(solver.mode_limits(SimpleNamespace(mode="pairs"), 5), (2, 0))
        self.assertEqual(solver.mode_limits(SimpleNamespace(mode="auto"), 5), (2, 0))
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
        item.plan.total_hours = 4
        self.db.commit()
        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room],
            [item.plan], rules=[], terms_by_group={item.group.id: item.term},
        )
        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(entries), 4)
        self.assertTrue(all(entry.is_generated for entry in entries))
        self.assertTrue(all(entry.schedule_date is not None for entry in entries))
        self.assertEqual(len({(e.group_id, e.day_of_week, e.time_slot) for e in entries}), len(entries))
        self.assertEqual(len({(e.teacher_id, e.day_of_week, e.time_slot) for e in entries}), len(entries))
        self.assertEqual(len({(e.room_name, e.day_of_week, e.time_slot) for e in entries}), len(entries))

    def test_cp_sat_never_opens_a_day_with_one_pair_in_any_pass(self):
        item = self.fixture()
        item.group.weekly_hours = 4
        item.term.end_date = item.term.start_date
        self.db.add(models.CuratorHour(day_of_week=2, time_slot=1, duration=2))
        self.db.commit()

        for hours in (1, 2, 3):
            item.plan.total_hours = hours
            for strict_load, supplement in ((True, False), (False, False), (False, True)):
                with self.subTest(hours=hours, strict_load=strict_load, supplement=supplement):
                    success, message = solver.solve_global_week(
                        self.db, 1, [item.group], [item.teacher], [item.room], [item.plan],
                        strict_load=strict_load, terms_by_group={item.group.id: item.term},
                        supplement=supplement,
                    )
                    self.assertTrue(success, message)
                    self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_cp_sat_spreads_hours_evenly_across_as_many_days_as_possible(self):
        item = self.fixture()
        item.year.start_date = item.term.start_date = date(2026, 8, 31)
        item.term.end_date = date(2026, 9, 4)
        item.teacher.max_hours_per_week = 40
        self.db.commit()

        cases = (
            (14, 14, None, [4, 4, 6]),
            (18, 30, None, [4] * 5),
            (25, 25, None, [4, 4, 4, 6, 6]),
            (30, 50, None, [6] * 5),
            (33, 50, None, [6, 6, 6, 8, 8]),
            (33, 50, 33, [6, 6, 6, 6, 8]),
        )
        for norm, plan_hours, term_limit, expected in cases:
            for strict_load in (True, False):
                with self.subTest(norm=norm, term_limit=term_limit, strict_load=strict_load):
                    self.db.query(models.ScheduleEntry).delete()
                    item.group.weekly_hours = norm
                    item.plan.total_hours = plan_hours
                    item.plan.max_weekly_hours = plan_hours
                    item.term.weekly_hours_limit = term_limit
                    self.db.flush()
                    success, message = solver.solve_global_week(
                        self.db, 1, [item.group], [item.teacher], [item.room], [item.plan],
                        strict_load=strict_load, terms_by_group={item.group.id: item.term},
                    )
                    self.assertTrue(success, message)
                    slots_by_day = {}
                    for entry in self.db.query(models.ScheduleEntry):
                        slots_by_day.setdefault(entry.day_of_week, []).append(entry.time_slot)
                    self.assertEqual(sorted(map(len, slots_by_day.values())), expected)
                    for slots in slots_by_day.values():
                        self.assertEqual(max(slots) - min(slots) + 1, len(slots))

    def test_cp_sat_can_fill_a_ninth_slot_if_a_rule_allows_one_lesson(self):
        item = self.fixture()
        item.group.weekly_hours = 9
        item.plan.total_hours = 9
        item.plan.max_weekly_hours = 8
        item.term.end_date = item.term.start_date
        single = models.CoursePlan(
            subject_name="Отдельный урок", total_hours=1, group_id=item.group.id,
            term_id=item.term.id, academic_year_id=item.year.id,
            teacher_id=item.teacher.id, room_name=item.room.name,
        )
        rule = models.AlgorithmRule(
            group_id=item.group.id, subject_name=single.subject_name,
            weekly_hours=1, lesson_mode="lessons",
        )
        self.db.add_all([single, rule])
        self.db.commit()

        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room], [item.plan, single],
            rules=[rule], terms_by_group={item.group.id: item.term},
        )

        self.assertTrue(success, message)
        rows = self.db.query(models.ScheduleEntry).order_by(models.ScheduleEntry.time_slot).all()
        self.assertEqual([row.time_slot for row in rows], list(range(1, 10)))
        self.assertEqual([row.subject_name for row in rows], [item.plan.subject_name] * 8 + [single.subject_name])

    def test_cp_sat_keeps_manual_gaps_from_blocking_other_days(self):
        item = self.fixture()
        item.group.weekly_hours = 6
        item.plan.total_hours = 4
        item.term.end_date = date(2026, 9, 2)
        item.teacher.working_days = "3"
        self.db.add_all([
            models.ScheduleEntry(
                week_number=1, day_of_week=2, time_slot=slot,
                group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
                subject_name="Ручное занятие", room_name=item.room.name, is_generated=False,
            )
            for slot in (1, 12)
        ])
        self.db.commit()

        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room], [item.plan],
            terms_by_group={item.group.id: item.term},
        )

        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).order_by(
            models.ScheduleEntry.day_of_week, models.ScheduleEntry.time_slot,
        ).all()
        self.assertEqual(
            [(entry.day_of_week, entry.time_slot, entry.is_generated) for entry in entries],
            [(2, 1, False), (2, 12, False)] + [(3, slot, True) for slot in range(1, 5)],
        )

    def test_cp_sat_supplement_fills_leftover_hour_next_to_an_existing_pair(self):
        item = self.fixture()
        item.group.weekly_hours = 4
        item.plan.total_hours = 3
        item.term.end_date = item.term.start_date
        self.db.add(models.ScheduleEntry(
            week_number=1, day_of_week=2, time_slot=4,
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            subject_name="Ручное занятие", room_name=item.room.name, is_generated=False,
        ))
        rule = models.AlgorithmRule(
            group_id=item.group.id, subject_name=item.plan.subject_name,
            weekly_hours=3, lesson_mode="pair_and_lesson",
        )
        self.db.add(rule)
        self.db.add_all([
            models.ScheduleEntry(
                week_number=1, day_of_week=2, time_slot=slot,
                group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
                subject_name=item.plan.subject_name, teacher_id=item.teacher.id,
                room_name=item.room.name, is_generated=True,
            )
            for slot in (2, 3)
        ])
        self.db.commit()
        original_ids = {row.id for row in self.db.query(models.ScheduleEntry)}

        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room], [item.plan],
            rules=[rule], strict_load=False, terms_by_group={item.group.id: item.term},
            supplement=True,
        )

        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).order_by(models.ScheduleEntry.time_slot).all()
        self.assertEqual([entry.time_slot for entry in entries], [1, 2, 3, 4])
        self.assertEqual({entry.id for entry in entries[1:]}, original_ids)

    def test_cp_sat_gives_required_hours_capacity_before_other_subjects(self):
        item = self.fixture()
        item.term.end_date = item.term.start_date
        item.term.weekly_hours_limit = 4
        item.plan.total_hours = 12
        required = models.CoursePlan(
            subject_name="Обязательный предмет", total_hours=12, group_id=item.group.id,
            term_id=item.term.id, academic_year_id=item.year.id,
            teacher_id=item.teacher.id, room_name=item.room.name,
        )
        rule = models.AlgorithmRule(
            group_id=item.group.id, subject_name=required.subject_name,
            weekly_hours=2, lesson_mode="pairs",
        )
        self.db.add_all([required, rule])
        self.db.commit()

        for strict_load in (True, False):
            with self.subTest(strict_load=strict_load):
                self.db.query(models.ScheduleEntry).delete()
                success, message = solver.solve_global_week(
                    self.db, 1, [item.group], [item.teacher], [item.room], [item.plan, required],
                    rules=[rule], strict_load=strict_load,
                    terms_by_group={item.group.id: item.term},
                )
                self.assertTrue(success, message)
                rows = self.db.query(models.ScheduleEntry).order_by(models.ScheduleEntry.time_slot).all()
                self.assertEqual(len(rows), 4)
                self.assertEqual(sum(row.subject_name == required.subject_name for row in rows), 2)
                self.assertEqual([row.time_slot for row in rows], [1, 2, 3, 4])

    def test_cp_sat_counts_manual_and_generated_hours_toward_the_weekly_rule(self):
        item = self.fixture()
        item.group.weekly_hours = 8
        item.term.end_date = item.term.start_date
        item.plan.total_hours = 12
        rule = models.AlgorithmRule(
            group_id=item.group.id, subject_name=item.plan.subject_name,
            weekly_hours=4, lesson_mode="pairs",
        )
        self.db.add(rule)
        self.db.add_all([
            models.ScheduleEntry(
                week_number=1, day_of_week=2, time_slot=slot,
                group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
                subject_name=item.plan.subject_name, teacher_id=item.teacher.id,
                room_name=item.room.name, is_generated=slot > 2,
            )
            for slot in (1, 2, 3, 4)
        ])
        self.db.commit()

        success, message = solver.solve_global_week(
            self.db, 1, [item.group], [item.teacher], [item.room], [item.plan],
            rules=[rule], strict_load=False, terms_by_group={item.group.id: item.term},
            supplement=True,
        )

        self.assertTrue(success, message)
        rows = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum(row.is_generated for row in rows), 2)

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

    def test_renaming_a_room_protects_curator_assignments_and_keeps_capacity_editable(self):
        item = self.fixture(with_plan=False)
        hour = models.CuratorHour(day_of_week=2, time_slot=4, duration=1, room_name=" 101 ")
        self.db.add(hour)
        self.db.commit()
        path = f"/rooms/{item.room.id}"
        rename = {"name": "102", "max_simultaneous_groups": 2}

        for source in ("common hour", "group", "date override"):
            with self.subTest(source=source):
                response = self.client.put(path, json=rename)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(self.client.delete(path).status_code, 409)
                self.assertEqual(self.client.put(path, json={**rename, "name": "101"}).json()["max_simultaneous_groups"], 2)
                if source == "common hour":
                    hour.room_name = None
                    item.group.curator_room_name = "101"
                elif source == "group":
                    item.group.curator_room_name = None
                    self.db.add(models.GroupCuratorHourOverride(
                        group_id=item.group.id, curator_hour_id=hour.id,
                        schedule_date=date(2026, 9, 1), room_name="101",
                    ))
                self.db.commit()

    def test_common_hours_preserve_existing_slots_and_overrides_on_invalid_changes(self):
        item = self.fixture(with_plan=False)
        path = "/curator-hours/common"
        slot = {"day_of_week": 2, "time_slot": 4, "duration": 1}
        first = self.client.put(path, json=[slot])
        self.assertEqual(first.status_code, 200, first.text)
        original = first.json()[0]
        override = models.GroupCuratorHourOverride(
            group_id=item.group.id, curator_hour_id=original["id"],
            schedule_date=date(2026, 9, 1), is_hidden=True,
        )
        self.db.add(override)
        self.db.commit()
        override_id = override.id

        unchanged = self.client.put(path, json=[slot]).json()
        self.assertEqual(unchanged, [original])
        self.assertEqual(self.client.put(path, json=[slot, slot]).status_code, 409)
        self.assertEqual(self.client.put(path, json=[{**slot, "time_slot": 6}]).status_code, 409)
        self.assertEqual(self.client.get("/curator-hours/").json(), [original])
        self.db.expire_all()
        saved_override = self.db.get(models.GroupCuratorHourOverride, override_id)
        self.assertIsNotNone(saved_override)
        self.assertEqual(saved_override.curator_hour_id, original["id"])
        self.assertEqual(saved_override.schedule_date, date(2026, 9, 1))
        self.assertTrue(saved_override.is_hidden)

    def test_curator_hour_changes_reject_existing_lessons_without_changing_the_schedule(self):
        item = self.fixture()
        common_path = "/curator-hours/common"
        original = {"day_of_week": 2, "time_slot": 5}
        saved = self.client.put(common_path, json=[original]).json()
        lesson = self.client.post("/schedule/", json={
            "group_id": item.group.id, "term_id": item.term.id, "plan_id": item.plan.id,
            "week_number": 1, "day_of_week": 2, "time_slot": 4,
            "subject_name": item.plan.subject_name, "teacher_id": item.teacher.id, "room_name": item.room.name,
        })
        self.assertEqual(lesson.status_code, 200, lesson.text)
        legacy = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, week_number=1,
            day_of_week=4, time_slot=7, subject_name=item.plan.subject_name,
            teacher_id=item.teacher.id, room_name=item.room.name,
        )
        self.db.add(legacy)
        self.db.commit()

        rejected = self.client.put(common_path, json=[original, {"day_of_week": 2, "time_slot": 3, "duration": 2}])
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertIn("345", rejected.json()["detail"])
        self.assertIn("01.09.2026", rejected.json()["detail"])
        self.assertIn("№4", rejected.json()["detail"])
        legacy_slot = {"day_of_week": 4, "time_slot": 7}
        self.assertEqual(self.client.post("/curator-hours/", json=legacy_slot).status_code, 409)

        individual = {**legacy_slot, "time_slot": 6, "group_id": item.group.id,
                      "teacher_id": item.teacher.id, "room_name": item.room.name}
        created = self.client.post("/curator-hours/", json=individual)
        self.assertEqual(created.status_code, 200, created.text)
        hour_id = created.json()["id"]
        self.assertEqual(self.client.put(f"/curator-hours/{hour_id}", json={**individual, **legacy_slot}).status_code, 409)
        self.assertEqual(self.client.get("/curator-hours/").json(), saved)
        self.assertEqual(self.db.get(models.CuratorHour, hour_id).time_slot, 6)
        self.assertEqual({row.id for row in self.db.query(models.ScheduleEntry)}, {lesson.json()["id"], legacy.id})

    def test_individual_hours_render_in_both_pdf_exports_and_semester_with_slot_precedence(self):
        item = self.fixture()
        other = models.Group(number=346, curator_teacher_id=item.teacher.id)
        self.db.add(other)
        self.db.flush()
        self.db.add(models.GroupTerm(
            group_id=other.id, academic_year_id=item.year.id, term_number=1, name="Семестр",
            start_week=1, weeks=1, start_date=item.term.start_date, end_date=item.term.end_date,
        ))
        self.db.commit()
        info = self.client.post("/curator-hours/", json={
            "group_id": item.group.id, "day_of_week": 2, "time_slot": 5, "duration": 2,
            "teacher_id": item.teacher.id, "room_name": item.room.name, "hour_type": "information",
        })
        self.assertEqual(info.status_code, 200, info.text)
        self.assertEqual(self.client.put("/curator-hours/common", json=[
            {"day_of_week": 2, "time_slot": 4, "duration": 2},
        ]).status_code, 200)
        self.assertNotIn(info.json(), self.client.get("/curator-hours/").json())
        self.assertIn(info.json(), self.client.get("/curator-hours/?include_group_hours=true").json())

        params = {"day": 2, "week_number": 1, "academic_year_id": item.year.id}
        for path, repetitions in (("/export/schedule.pdf", 1), ("/export/teachers.pdf", 2)):
            with self.subTest(path=path):
                result = self.client.get(path, params=params)
                self.assertEqual(result.status_code, 200)
                output = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(result.content)).pages)
                self.assertEqual("".join(output.split()).count("Информационныйчас"), repetitions, output)
                self.assertIn("345", output)
                self.assertIn("101", output)

        report = self.client.post("/export/semester-schedule", json={
            "academic_year_id": item.year.id, "groups": [345, 346],
            "start_date": "2026-09-01", "end_date": "2026-09-01",
        })
        self.assertEqual(report.status_code, 200, report.text)
        for cell, expected in zip(report.json()[0]["days"][0]["cells"], (
            [(4, "Кураторский час"), (5, "Информационный час"), (6, "Информационный час")],
            [(4, "Кураторский час"), (5, "Кураторский час")],
        ), strict=True):
            self.assertEqual([(lesson["slot"], lesson["subject"]) for lesson in cell["lessons"]], expected)
        workload = self.client.get("/teachers-workload/week", params={"week_start": "2026-08-31"}).json()
        self.assertEqual(next(row for row in workload if row["id"] == item.teacher.id)["curator_hours"], 4)

        hidden = self.client.put(
            f"/group-curator-hour-overrides/{item.group.id}/{info.json()['id']}",
            params={"academic_year_id": item.year.id},
            json={"schedule_date": "2026-09-01", "is_hidden": True},
        )
        self.assertEqual(hidden.status_code, 200, hidden.text)
        lesson = self.client.post("/schedule/", json={
            "group_id": item.group.id, "term_id": item.term.id, "plan_id": item.plan.id,
            "week_number": 1, "day_of_week": 2, "time_slot": 6,
            "subject_name": item.plan.subject_name, "teacher_id": item.teacher.id, "room_name": item.room.name,
        })
        self.assertEqual(lesson.status_code, 200, lesson.text)
        restore = self.client.put(
            f"/group-curator-hour-overrides/{item.group.id}/{info.json()['id']}",
            params={"academic_year_id": item.year.id},
            json={"schedule_date": "2026-09-01", "is_hidden": False},
        )
        self.assertEqual(restore.status_code, 409, restore.text)
        self.assertTrue(self.db.get(models.GroupCuratorHourOverride, hidden.json()["id"]).is_hidden)

    def test_term_only_lessons_block_calendar_changes_and_curator_overrides(self):
        item = self.fixture()
        other = models.Group(number=711)
        self.db.add(other)
        self.db.flush()
        self.db.add(models.GroupTerm(
            academic_year_id=item.year.id, group_id=other.id, term_number=1, name="Семестр",
            start_week=1, weeks=1, start_date=item.term.start_date, end_date=item.term.end_date,
        ))
        hour = models.CuratorHour(day_of_week=2, time_slot=4, duration=1)
        lesson = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=None, schedule_date=None,
            teacher_id=item.teacher.id, room_name=item.room.name,
            week_number=1, day_of_week=2, time_slot=4, subject_name=item.plan.subject_name,
        )
        self.db.add_all([hour, lesson])
        self.db.commit()
        date_payload = {"academic_year_id": item.year.id, "day_date": "2026-09-01"}
        for path, data in (
            ("/academic-days-off/", date_payload),
            ("/group-break-days/", {**date_payload, "group_id": item.group.id}),
            ("/teacher-vacations/", {"academic_year_id": item.year.id, "teacher_id": item.teacher.id,
                                    "start_date": "2026-09-01", "end_date": "2026-09-01"}),
        ):
            with self.subTest(path=path):
                response = self.client.post(path, json=data)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("уже назначены занятия", response.json()["detail"])
        path = f"/group-curator-hour-overrides/{other.id}/{hour.id}"
        for resource in ({"teacher_id": item.teacher.id}, {"room_name": item.room.name}):
            response = self.client.put(path, params={"academic_year_id": item.year.id}, json={
                "schedule_date": "2026-09-01", **resource,
            })
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("уже занят", response.json()["detail"])
        self.assertEqual(self.db.query(models.GroupCuratorHourOverride).count(), 0)
        self.assertIsNotNone(self.db.get(models.ScheduleEntry, lesson.id))

    def test_previous_curator_override_does_not_attach_resources_to_the_new_year(self):
        item = self.fixture(with_plan=False)
        other_year = models.AcademicYear(name="2027-2028", start_date=date(2027, 9, 1),
                                        end_date=date(2028, 8, 31), is_active=False)
        self.db.add(other_year)
        self.db.flush()
        self.db.add(models.GroupTerm(
            academic_year_id=other_year.id, group_id=item.group.id, term_number=1, name="1 семестр",
            start_week=1, weeks=1, start_date=date(2027, 9, 1), end_date=date(2027, 9, 7),
        ))
        hour = models.CuratorHour(day_of_week=2, time_slot=4, duration=1)
        self.db.add(hour)
        self.db.flush()
        self.db.add(models.GroupCuratorHourOverride(
            group_id=item.group.id, curator_hour_id=hour.id, schedule_date=date(2026, 9, 1),
            teacher_id=item.teacher.id, room_name=item.room.name,
        ))
        self.db.commit()
        year = other_year.id
        self.assertEqual(self.client.get(f"/teachers/?academic_year_id={year}").json(), [])
        self.assertEqual(self.client.get(f"/rooms/?academic_year_id={year}").json(), [])
        for kind, resource in (("teachers", item.teacher), ("rooms", item.room)):
            new_catalog = f"/academic-years/{year}/catalog/{kind}"
            self.assertEqual(self.client.post(new_catalog, json={"ids": [resource.id]}).status_code, 204)
            self.assertEqual(self.client.delete(f"{new_catalog}/{resource.id}").status_code, 204)
            self.assertEqual(self.client.delete(
                f"/academic-years/{item.year.id}/catalog/{kind}/{resource.id}",
            ).status_code, 409)
        path = f"/group-curator-hour-overrides/{item.group.id}/{hour.id}?academic_year_id={year}"
        payload = {"schedule_date": "2027-09-07", "teacher_id": item.teacher.id, "room_name": item.room.name}
        self.assertEqual(self.client.put(path, json=payload).status_code, 409)
        for kind, resource in (("teachers", item.teacher), ("rooms", item.room)):
            self.assertEqual(self.client.post(
                f"/academic-years/{year}/catalog/{kind}", json={"ids": [resource.id]},
            ).status_code, 204)
        result = self.client.put(path, json=payload)
        self.assertEqual(result.status_code, 200, result.text)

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
        item.plan.total_hours = 4
        item.teacher.working_days = "3"
        self.db.commit()
        success, message = solver.solve_global_week(self.db, 1, [item.group], [item.teacher], [item.room], [item.plan], terms_by_group={item.group.id: item.term})
        self.assertTrue(success, message)
        self.assertEqual({entry.day_of_week for entry in self.db.query(models.ScheduleEntry)}, {3})

    def test_cp_sat_respects_weekend_and_academic_day_off(self):
        item = self.fixture()
        item.plan.total_hours = 4
        item.year.start_date = date(2026, 9, 1)
        self.db.add(models.AcademicDayOff(academic_year_id=item.year.id, day_date=date(2026, 9, 2), title="Holiday"))
        self.db.commit()
        success, message = solver.solve_global_week(self.db, 1, [item.group], [item.teacher], [item.room], [item.plan], terms_by_group={item.group.id: item.term})
        self.assertTrue(success, message)
        entries = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(len(entries), 4)
        self.assertNotIn(date(2026, 9, 2), {entry.schedule_date for entry in entries})
        self.assertNotIn(6, {entry.day_of_week for entry in entries})

    def test_cp_sat_respects_teacher_week_vacation_and_room_assignment(self):
        item = self.fixture()
        item.plan.total_hours = 4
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

    def test_imported_single_teacher_hours_follow_plan_edit_through_generation(self):
        import sqlite3
        from xml.etree import ElementTree as ET
        from zipfile import ZipFile

        from backend.app import import_second_semester as importer

        item = self.fixture(with_plan=False)
        item.group.weekly_hours = 12
        self.db.add(models.Subject(name="Математика"))
        self.db.commit()
        ns = importer.NS
        workbook = ET.Element(ns + "workbook")
        ET.SubElement(workbook, ns + "sheet", {"name": importer.SHEET, importer.REL_ID: "rId1"})
        relations = ET.Element("Relationships")
        ET.SubElement(relations, "Relationship", Id="rId1", Target="worksheets/sheet1.xml")
        worksheet = ET.Element(ns + "worksheet")
        sheet_data = ET.SubElement(worksheet, ns + "sheetData")
        for index, values in enumerate((importer.HEADINGS, {
            "B": str(item.group.number), "D": "профессиональный", "F": "Математика",
            "M": "8", "X": item.teacher.name,
        }, {
            "B": str(item.group.number), "D": "профессиональный", "F": "Практикум «Наладка»",
            "M": "4", "X": item.teacher.name,
        }), 1):
            row = ET.SubElement(sheet_data, ns + "row", r=str(index))
            for col, value in values.items():
                cell = ET.SubElement(row, ns + "c", r=f"{col}{index}", t="inlineStr")
                ET.SubElement(ET.SubElement(cell, ns + "is"), ns + "t").text = value
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "load.xlsx"
            with ZipFile(path, "w") as book:
                for name, node in (
                    ("xl/workbook.xml", workbook), ("xl/_rels/workbook.xml.rels", relations),
                    ("xl/worksheets/sheet1.xml", worksheet),
                ):
                    book.writestr(name, ET.tostring(node))
            loads, exclusions = importer.read_load(path)
        self.assertEqual(exclusions["практикумы"], 1)
        self.assertEqual([load.subject for load in loads[int(item.group.number)]], ["математика"])
        with sqlite3.connect(self.db.get_bind().url.database) as connection:
            connection.row_factory = sqlite3.Row
            report = importer.semester_import(connection, loads, exclusions)
            self.assertEqual(report["blocking"], [])
        plan = self.client.get("/course_plans/").json()[0]
        self.assertEqual((plan["total_hours"], plan["teacher_hours"]), (8, 8))
        saved = self.client.put(f"/course_plans/{plan['id']}", json={
            **plan, "total_hours": 12, "max_weekly_hours": 12,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        response = self.client.post("/generate_schedule/?term_number=2")
        self.assertEqual(response.status_code, 200, response.text)
        progress = self.client.get("/plans-progress/").json()[0]
        self.assertEqual(
            (saved.json()["teacher_hours"], progress["total_hours"], progress["scheduled_hours"]),
            (12, 12, 12),
        )
        self.assert_hours_statement(item, 12, 12, teacher_id=item.teacher.id)

    def test_unequal_teacher_hours_require_manual_scheduling_and_match_statements(self):
        item = self.fixture(with_plan=False)
        item.group.weekly_hours = 12
        second = models.Teacher(name="Второй преподаватель")
        self.db.add(second)
        self.db.commit()
        payload = {
            "group_id": item.group.id, "term_id": item.term.id, "subject_name": "Математика",
            "teacher_id": item.teacher.id, "teacher2_id": second.id, "total_hours": 8,
            "teacher_hours": 8, "teacher2_hours": 4, "requires_room": False, "max_weekly_hours": 8,
        }
        created = self.client.post("/course_plans/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        plan_id = created.json()["id"]
        generated = self.client.post("/generate_schedule/?term_number=1")
        self.assertEqual(generated.status_code, 400, generated.text)
        self.assertIn("нагрузк", generated.json()["detail"])
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)
        for slot in range(1, 9):
            lesson_payload = {
                "group_id": item.group.id, "term_id": item.term.id, "plan_id": plan_id,
                "week_number": 1, "day_of_week": 2, "time_slot": slot, "subject_name": "Математика",
                "teacher_id": item.teacher.id, "teacher2_id": second.id if slot <= 4 else None,
                "room_name": "Без кабинета",
            }
            lesson = self.client.post("/schedule/", json=lesson_payload)
            self.assertEqual(lesson.status_code, 200, lesson.text)
        lesson_url = f"/schedule/{lesson.json()['id']}"
        changed = self.client.put(lesson_url, json={**lesson_payload, "teacher2_id": second.id})
        self.assertEqual(changed.status_code, 200, changed.text)
        over = self.client.get("/plans-progress/").json()[0]
        self.assertEqual(over["scheduled_hours"], 8)
        self.assertFalse(over["teacher_workload_matches"])
        self.assert_hours_statement(item, 4, 5, teacher_id=second.id)
        restored = self.client.put(lesson_url, json=lesson_payload)
        self.assertEqual(restored.status_code, 200, restored.text)
        progress = self.client.get("/plans-progress/").json()[0]
        self.assertTrue(progress["teacher_workload_matches"])
        self.assertEqual((progress["scheduled_hours"], progress["percentage"]), (8, 100))
        self.assertEqual(
            {row["teacher_id"]: (row["planned_hours"], row["scheduled_hours"])
             for row in progress["teacher_workload"]},
            {item.teacher.id: (8, 8), second.id: (4, 4)},
        )
        self.assert_hours_statement(item, 8, 8)
        self.assert_hours_statement(item, 8, 8, teacher_id=item.teacher.id)
        self.assert_hours_statement(item, 4, 4, teacher_id=second.id)

    def test_course_plan_allocations_follow_teacher_changes_and_zero_is_explicit(self):
        item = self.fixture(with_plan=False)
        item.group.weekly_hours = 12
        second = models.Teacher(name="Второй преподаватель")
        replacement = models.Teacher(name="Новый преподаватель", working_days="3,4,5")
        self.db.add_all([second, replacement])
        self.db.commit()
        payload = {
            "group_id": item.group.id, "term_id": item.term.id, "subject_name": "Физика",
            "teacher_id": item.teacher.id, "teacher2_id": second.id, "total_hours": 8,
            "teacher_hours": 8, "teacher2_hours": 4, "requires_room": False, "max_weekly_hours": 8,
        }
        created = self.client.post("/course_plans/", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        plan_id = created.json()["id"]
        url = f"/course_plans/{plan_id}"
        default_second = {key: value for key, value in payload.items() if key != "teacher2_hours"}
        unchanged = self.client.put(url, json=default_second).json()
        self.assertEqual(unchanged["teacher2_hours"], 4)
        replaced = self.client.put(url, json={**default_second, "teacher2_id": replacement.id})
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertIsNone(replaced.json()["teacher2_hours"])
        progress = self.client.get("/plans-progress/").json()[0]
        self.assertEqual({row["teacher_id"]: row["planned_hours"] for row in progress["teacher_workload"]},
                         {item.teacher.id: 8, replacement.id: 8})

        zero = self.client.put(url, json={**default_second, "teacher2_id": replacement.id, "teacher2_hours": 0})
        self.assertEqual(zero.status_code, 200, zero.text)
        self.assertEqual(zero.json()["teacher2_hours"], 0)
        options = self.client.get("/schedule/available-options", params={
            "group_id": item.group.id, "term_id": item.term.id, "week_number": 1,
            "day_of_week": 2, "time_slot": 1,
        }).json()
        self.assertIn(plan_id, options["plans"])
        self.assertNotIn(replacement.id, options["teachers"])
        gen = "/generate_schedule/?term_number=1"
        self.assertEqual(self.client.post(gen).status_code, 400)
        partial = self.client.put(url, json={**payload, "teacher_hours": 4, "teacher2_hours": 4})
        self.assertEqual(partial.status_code, 200, partial.text)
        self.assertEqual(self.client.post(gen).status_code, 400)

        for changes in ({"teacher2_hours": 9}, {"teacher2_hours": -1},
                        {"teacher2_id": item.teacher.id}, {"total_hours": -1}):
            with self.subTest(changes=changes):
                self.assertEqual(self.client.put(url, json={**payload, **changes}).status_code, 400)
        for hours in (None, 8):
            with self.subTest(second_allocation=hours):
                self.assertEqual(self.client.put(url, json={**payload, "teacher2_hours": hours}).status_code, 200)
                generated = self.client.post(gen)
                self.assertEqual(generated.status_code, 200, generated.text)
                entries = self.db.query(models.ScheduleEntry).filter_by(plan_id=plan_id).all()
                self.assertEqual(len(entries), 8)
                self.assertEqual({(row.teacher_id, row.teacher2_id) for row in entries},
                                 {(item.teacher.id, second.id)})
        self.assert_hours_statement(item, 8, 8, teacher_id=second.id)

        zero_group = self.client.put(url, json={**payload, "total_hours": 0, "teacher2_id": None})
        self.assertEqual(zero_group.status_code, 200, zero_group.text)
        self.assertEqual(zero_group.json()["teacher_hours"], 0)
        self.assertIsNone(zero_group.json()["teacher2_hours"])
        self.assertEqual(self.client.post(gen).status_code, 400)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(plan_id=plan_id).count(), 8)
        solo = self.client.put(url, json={**payload, "total_hours": 12, "max_weekly_hours": 12, "teacher2_id": None})
        self.assertEqual(solo.status_code, 200, solo.text)
        self.assertEqual((solo.json()["teacher_hours"], solo.json()["teacher2_hours"]), (12, None))
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(plan_id=plan_id, teacher2_id=second.id).count(), 8)

    def test_generation_preserves_manual_only_zero_load_archived_and_other_year_lessons(self):
        item = self.fixture()
        item.group.weekly_hours = 12
        item.term.weeks = 2
        item.term.end_date = date(2026, 9, 11)
        item.plan.requires_room = False
        item.plan.total_hours = 3
        second = models.Teacher(name="Второй преподаватель")
        next_year = models.AcademicYear(name="2027-2028", start_date=date(2027, 9, 1), end_date=date(2028, 8, 31))
        self.db.add_all([second, next_year])
        self.db.flush()
        next_term = models.GroupTerm(group_id=item.group.id, academic_year_id=next_year.id,
                                    name="Первый", term_number=1, start_week=1, weeks=1,
                                    start_date=date(2027, 9, 1), end_date=date(2027, 9, 3))
        self.db.add(next_term)
        self.db.flush()
        split, manual, zero, other_year = [
            models.CoursePlan(group_id=item.group.id, term_id=term.id, subject_name=subject,
                              teacher_id=item.teacher.id, total_hours=hours, requires_room=False,
                              auto_schedule=automatic)
            for term, subject, hours, automatic in (
                (item.term, "Физика", 8, True), (item.term, "Химия", 4, False),
                (item.term, "География", 0, True), (next_term, "Физика", 6, True),
            )
        ]
        split.teacher2_id, split.teacher_hours, split.teacher2_hours = second.id, 8, 4
        self.db.add_all([split, manual, zero, other_year, models.ArchivedWeek(
            group_id=item.group.id, academic_year_id=item.year.id, week_number=2, is_archived=True,
        )])
        self.db.flush()
        for plan, week, day, slot, teacher2 in (
            (split, 1, 2, 1, second.id), (manual, 1, 2, 2, None),
            (zero, 1, 2, 3, None), (item.plan, 2, 2, 4, None),
            (other_year, 1, 3, 1, None),
        ):
            self.db.add(models.ScheduleEntry(
                group_id=item.group.id, term_id=plan.term_id, plan_id=plan.id,
                subject_name=plan.subject_name, teacher_id=item.teacher.id, teacher2_id=teacher2,
                week_number=week, day_of_week=day, time_slot=slot, is_generated=True,
            ))
        self.db.commit()

        def lesson_snapshot():
            return {row.id: (row.term_id, row.plan_id, row.week_number, row.day_of_week,
                             row.time_slot, row.teacher_id, row.teacher2_id, row.schedule_date)
                    for row in self.db.query(models.ScheduleEntry)}

        prior = lesson_snapshot()
        gen = f"/generate_schedule/?term_number=1&academic_year_id={item.year.id}"
        self.assertEqual(self.client.post(gen).status_code, 400)
        self.assertEqual(lesson_snapshot(), prior)
        forced = self.client.post(gen + "&force=true")
        self.assertEqual(forced.status_code, 200, forced.text)
        after = lesson_snapshot()
        self.assertEqual({key: after[key] for key in prior}, prior)
        self.assertEqual(len(after), len(prior) + 2)
        self.assertTrue(self.db.query(models.ArchivedWeek).one().is_archived)
        for year_id, term_id, plan_id, hours in (
            (item.year.id, item.term.id, split.id, 8), (next_year.id, next_term.id, other_year.id, 6),
        ):
            rows = self.client.get("/plans-progress/", params={"academic_year_id": year_id, "as_of": "2028-01-01"}).json()
            self.assertTrue(all(row["term_id"] == term_id for row in rows))
            plan = next(row for row in rows if row["plan_id"] == plan_id)
            self.assertEqual((plan["total_hours"], plan["completed_hours"], plan["undated_hours"]), (hours, 1, 0))

    def test_old_solo_hours_and_imported_vacancy_have_distinct_meanings(self):
        item = self.fixture()
        item.group.weekly_hours = 12
        item.plan.total_hours = 8
        item.plan.teacher_hours = 4
        item.plan.max_weekly_hours = 8
        self.db.commit()
        legacy = self.client.get("/course_plans/").json()[0]
        self.assertEqual((legacy["teacher_hours"], legacy["teacher2_hours"]), (8, None))
        self.db.refresh(item.plan)
        self.assertEqual((item.plan.teacher_hours, item.plan.teacher2_hours), (4, None))
        gen = "/generate_schedule/?term_number=1"
        generated = self.client.post(gen)
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assert_hours_statement(item, 8, 8, teacher_id=item.teacher.id)

        item.plan.auto_schedule = False
        item.plan.teacher2_hours = 4
        self.db.commit()
        imported = self.client.get("/course_plans/").json()[0]
        self.assertEqual((imported["teacher_hours"], imported["teacher2_hours"]), (4, 4))
        self.assertEqual(self.client.get("/plans-progress/").json()[0]["unassigned_plan_hours"], 4)
        self.assert_hours_statement(item, 4, 8, teacher_id=item.teacher.id)
        plan_url = f"/course_plans/{item.plan.id}"
        edit = self.client.put(plan_url, json={**imported, "total_hours": 10})
        self.assertEqual(edit.status_code, 200, edit.text)
        self.assertEqual((edit.json()["teacher_hours"], edit.json()["teacher2_hours"]), (4, 4))
        self.assertEqual(self.client.put(plan_url, json={**edit.json(), "auto_schedule": True}).status_code, 400)
        item.plan.total_hours = None
        self.db.commit()
        self.assertEqual(self.client.get("/course_plans/").json()[0]["total_hours"], 0)

    def test_editing_plan_cannot_orphan_a_legacy_lesson(self):
        item = self.fixture()
        other = models.Teacher(name="Замена")
        self.db.add(other)
        self.db.flush()
        self.db.add(models.CoursePlan(
            group_id=item.group.id, term_id=item.term.id, subject_name=item.plan.subject_name,
            teacher_id=other.id, total_hours=4,
        ))
        lesson = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, subject_name=item.plan.subject_name,
            teacher_id=item.teacher.id, week_number=1, day_of_week=2, time_slot=1,
        )
        self.db.add(lesson)
        self.db.commit()
        url = f"/course_plans/{item.plan.id}"
        edit = {"group_id": item.group.id, "term_id": item.term.id,
                "subject_name": item.plan.subject_name, "total_hours": 2, "teacher_id": other.id}
        self.assertEqual(self.client.put(url, json=edit).status_code, 409)
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.db.refresh(lesson)
        self.assertIsNone(lesson.plan_id)
        self.assertEqual(lesson.teacher_id, item.teacher.id)
        self.assertEqual(self.client.get("/plans-progress/").json()[0]["scheduled_hours"], 1)

    def assert_hours_statement(self, item, planned, scheduled, *, teacher_id=None):
        params = {
            "academic_year_id": item.year.id, "start_date": "2026-09-01", "end_date": "2026-09-30",
            **({"teacher_id": teacher_id} if teacher_id else {"group_id": item.group.id}),
        }
        with patch.object(hours_pdf, "Table", wraps=hours_pdf.Table) as table:
            response = self.client.get("/export/teacher-hours-statement.pdf" if teacher_id else "/export/hours-statement.pdf", params=params)
        self.assertEqual(response.status_code, 200, response.text if not response.is_success else "")
        self.assertGreater(len(PdfReader(io.BytesIO(response.content)).pages), 0)
        rows = table.call_args.args[0]
        if teacher_id:
            totals = {row[0]: row[-1] for row in rows}
            self.assertEqual(totals["По плану"], planned)
            self.assertEqual(totals["Всего"], scheduled)
        else:
            self.assertEqual([row[-2:] for row in rows[1:]], [[str(scheduled), str(planned)]])

    def test_generate_endpoint_rejects_invalid_term_and_generates_schedule(self):
        item = self.fixture()
        item.plan.total_hours = 4
        self.db.commit()
        invalid = self.client.post("/generate_schedule/?term_number=0")
        self.assertEqual(invalid.status_code, 400)
        response = self.client.post("/generate_schedule/?term_number=1")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(term_id=item.term.id).count(), 4)

    def test_semester_generation_spreads_ten_hours_across_five_weeks_at_two_per_week(self):
        item = self.fixture()
        item.plan.total_hours = 10
        item.plan.max_weekly_hours = 2
        item.group.weekly_hours = 12
        item.term.end_date = date(2026, 10, 2)
        item.term.weeks = 5
        self.db.commit()

        response = self.client.post("/generate_schedule/?term_number=1")

        self.assertEqual(response.status_code, 200, response.text)
        rows = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(Counter(row.week_number for row in rows), {week: 2 for week in range(1, 6)})
        for week in range(1, 6):
            pair = sorted((row.day_of_week, row.time_slot) for row in rows if row.week_number == week)
            self.assertEqual(pair[0][0], pair[1][0])
            self.assertEqual(pair[0][1] + 1, pair[1][1])

    def test_plan_weekly_cap_is_hard_even_with_a_higher_required_rule(self):
        item = self.fixture()
        item.plan.total_hours = 10
        item.plan.max_weekly_hours = 3
        item.group.weekly_hours = 12
        item.term.end_date = date(2026, 9, 4)
        self.db.add(models.AlgorithmRule(
            group_id=item.group.id, subject_name=item.plan.subject_name, weekly_hours=6, lesson_mode="pairs",
        ))
        self.db.commit()

        response = self.client.post("/generate_schedule/stream?term_number=1")

        self.assertEqual(response.status_code, 200, response.text)
        result = json.loads(response.text.splitlines()[-1])
        self.assertTrue(result["ok"], result)
        self.assertIn("не доставлено 8 ч.", result["message"])
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 2)

    def test_multiple_plans_for_one_subject_share_the_weekly_cap(self):
        item = self.fixture()
        item.plan.total_hours = 10
        item.group.weekly_hours = 12
        item.term.end_date = date(2026, 9, 4)
        self.db.add(models.CoursePlan(
            subject_name=item.plan.subject_name, total_hours=12, max_weekly_hours=6,
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            teacher_id=item.teacher.id, room_name=item.room.name,
        ))
        self.db.commit()

        response = self.client.post("/generate_schedule/?term_number=1")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 4)

    def test_short_week_allows_separate_lessons_when_rule_calls_for_them(self):
        item = self.fixture()
        item.plan.total_hours = 9
        item.plan.max_weekly_hours = 3
        item.term.end_date = date(2026, 9, 4)
        self.db.add(models.AlgorithmRule(
            group_id=item.group.id, subject_name=item.plan.subject_name, weekly_hours=3, lesson_mode="lessons",
        ))
        self.db.commit()

        response = self.client.post("/generate_schedule/?term_number=1")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(sorted(Counter(row.day_of_week for row in self.db.query(models.ScheduleEntry)).values()), [1, 1, 1])

    def test_date_range_replaces_only_generated_lessons_and_counts_fixed_weekly_hours(self):
        item = self.fixture()
        item.term.end_date = date(2026, 9, 11)
        item.term.weekly_hours_limit = 8
        item.plan.total_hours = 12
        item.plan.max_weekly_hours = 6
        self.db.add_all([
            models.AcademicDayOff(academic_year_id=item.year.id, day_date=date(2026, 9, 4)),
            models.ArchivedWeek(academic_year_id=item.year.id, group_id=item.group.id, week_number=2, is_archived=True),
        ])
        def entry(week, day, slot, subject, when, generated=True):
            return models.ScheduleEntry(
                academic_year_id=item.year.id, group_id=item.group.id, term_id=item.term.id,
                week_number=week, day_of_week=day, time_slot=slot, subject_name=subject,
                teacher_id=item.teacher.id, room_name=item.room.name, schedule_date=when, is_generated=generated,
            )
        outside = [
            entry(1, 2, slot, item.plan.subject_name, date(2026, 9, 1), generated=False)
            for slot in (1, 2)
        ]
        old = entry(1, 3, 1, "Старая генерация", None)
        archived = entry(2, 1, 1, "Архив", date(2026, 9, 7), generated=False)
        self.db.add_all([*outside, old, archived])
        self.db.commit()
        preserved_ids = [row.id for row in [*outside, archived]]
        query = "?start_date=2026-09-02&end_date=2026-09-09"
        preflight = self.client.get("/generate_schedule/preflight" + query)
        self.assertTrue(preflight.json()["ready"], preflight.text)
        response = self.client.post("/generate_schedule/" + query)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("размещено занятий: 4", response.json()["message"])
        self.db.expire_all()
        rows = self.db.query(models.ScheduleEntry).all()
        generated = [row for row in rows if row.is_generated]
        self.assertEqual(len(generated), 4)
        self.assertTrue(all(row.schedule_date in {date(2026, 9, 2), date(2026, 9, 3)}
                            and row.subject_name == item.plan.subject_name for row in generated))
        self.assertEqual(sorted(row.id for row in rows if not row.is_generated), sorted(preserved_ids))

    def test_generation_reserves_teacher_and_room_from_term_only_lessons(self):
        item = self.fixture()
        other = models.Group(number=711)
        self.db.add(other)
        self.db.flush()
        other_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=other.id, term_number=1, name="Семестр",
            start_week=1, weeks=1, start_date=item.term.start_date, end_date=item.term.end_date,
        )
        self.db.add(other_term)
        self.db.flush()
        entries = [
            models.ScheduleEntry(
                group_id=other.id, term_id=other_term.id, academic_year_id=None,
                week_number=1, day_of_week=2, time_slot=slot, subject_name="Занятость другой группы",
            )
            for slot in range(1, solver.MAX_LESSONS_PER_DAY + 1)
        ]
        self.db.add_all(entries)
        self.db.commit()
        for resource, teacher, room in (("teacher", item.teacher.id, None), ("room", None, item.room.name)):
            with self.subTest(resource=resource):
                for entry in entries:
                    entry.teacher_id, entry.room_name = teacher, room
                self.db.commit()
                response = self.client.post("/generate_schedule/", params={
                    "academic_year_id": item.year.id, "group_ids": [item.group.id],
                    "start_date": "2026-09-01", "end_date": "2026-09-01",
                })
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIn("не удалось поставить ни одного занятия", response.json()["detail"])
                self.assertEqual(self.db.query(models.ScheduleEntry).count(), len(entries))

    def test_date_range_rechecks_manual_lessons_before_replacing_any_rows(self):
        item = self.fixture()
        query = "?start_date=2026-09-01&end_date=2026-09-03"
        self.assertTrue(self.client.get("/generate_schedule/preflight" + query).json()["ready"])
        rows = [
            models.ScheduleEntry(academic_year_id=item.year.id, group_id=item.group.id,
                                 term_id=item.term.id, week_number=1, day_of_week=day,
                                 time_slot=1, subject_name=subject, is_generated=generated)
            for day, subject, generated in ((2, "Ручная запись", False), (3, "Старая генерация", True))
        ]
        self.db.add_all(rows)
        self.db.commit()
        preflight = self.client.get("/generate_schedule/preflight" + query).json()
        self.assertFalse(preflight["ready"])
        conflict = next(check for check in preflight["checks"] if check["key"] == "manual_entries")
        self.assertIn("01.09.2026 (гр. 345)", conflict["detail"])
        response = self.client.post("/generate_schedule/" + query)
        self.assertEqual(response.status_code, 400, response.text)
        forced = self.client.post("/generate_schedule/" + query + "&force=true")
        self.assertEqual(forced.status_code, 400, forced.text)
        self.assertIn("Ручных занятий", forced.json()["detail"])
        response = self.client.post("/generate_schedule/stream" + query)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"ok": false', response.text)
        self.assertIn("Удалите или перенесите", response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 2)

    def test_date_range_keeps_previous_generation_if_no_new_lessons_fit(self):
        item = self.fixture()
        item.teacher.working_days = "2"
        self.db.add(models.ScheduleEntry(
            academic_year_id=item.year.id, group_id=item.group.id, term_id=item.term.id,
            week_number=1, day_of_week=3, time_slot=1, schedule_date=date(2026, 9, 2),
            subject_name="Старая генерация", is_generated=True,
        ))
        self.db.commit()
        response = self.client.post("/generate_schedule/?start_date=2026-09-02&end_date=2026-09-02")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("Расписание не изменено", response.json()["detail"])
        self.assertEqual(self.db.query(models.ScheduleEntry).one().subject_name, "Старая генерация")

    def test_generation_scopes_one_or_multiple_groups_and_preserves_shared_resources(self):
        item = self.fixture()
        item.group.weekly_hours = 4
        item.plan.total_hours = 4
        other_groups = []
        for number in (346, 347):
            group = models.Group(number=number, course=1, weekly_hours=4)
            self.db.add(group)
            self.db.flush()
            term = models.GroupTerm(
                group_id=group.id, academic_year_id=item.year.id, term_number=1, name="1 семестр",
                start_week=1, weeks=1, start_date=item.term.start_date, end_date=item.term.end_date,
                is_active=True, is_locked=False,
            )
            self.db.add(term)
            self.db.flush()
            self.db.add_all([
                models.CoursePlan(group_id=group.id, term_id=term.id, academic_year_id=item.year.id,
                                  subject_name=item.plan.subject_name, total_hours=4, teacher_id=item.teacher.id,
                                  room_name=item.room.name),
                models.ScheduleEntry(
                    group_id=group.id, term_id=term.id, academic_year_id=item.year.id,
                    schedule_date=date(2026, 9, 1), week_number=1, day_of_week=2,
                    time_slot=1 if number == 347 else 2, subject_name=f"Прежняя запись {number}",
                    teacher_id=item.teacher.id, room_name=item.room.name, is_generated=(number == 346),
                ),
            ])
            other_groups.append(group)
        self.db.commit()
        selected = f"&group_ids={item.group.id}"
        dates = "?start_date=2026-09-01&end_date=2026-09-03"
        one = dates + selected
        self.assertTrue(self.client.get("/generate_schedule/preflight" + one).json()["ready"])
        response = self.client.post("/generate_schedule/" + one)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).filter_by(group_id=item.group.id).count(), 4)
        for group in other_groups:
            row = self.db.query(models.ScheduleEntry).filter_by(group_id=group.id).one()
            self.assertEqual(row.subject_name, f"Прежняя запись {group.number}")

        two = one + f"&group_ids={other_groups[0].id}"
        response = self.client.post("/generate_schedule/stream" + two)
        self.assertIn('"ok": true', response.text)
        rows = self.db.query(models.ScheduleEntry).all()
        self.assertEqual(sorted(row.group_id for row in rows),
                         sorted([item.group.id] * 4 + [other_groups[0].id] * 4 + [other_groups[1].id]))
        self.assertEqual(len({(row.schedule_date, row.time_slot) for row in rows}), len(rows))
        conflict = two + f"&group_ids={other_groups[1].id}"
        self.assertFalse(self.client.get("/generate_schedule/preflight" + conflict).json()["ready"])
        self.assertEqual(self.client.post("/generate_schedule/" + conflict).status_code, 400)
        self.assertEqual(self.client.post("/generate_schedule/?term_number=1" + selected + "&group_ids=99999").status_code, 400)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), len(rows))

        others = sorted((row.id, row.group_id, row.schedule_date, row.time_slot)
                        for row in rows if row.group_id != item.group.id)
        response = self.client.post("/generate_schedule/?term_number=1" + selected)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(sorted((row.id, row.group_id, row.schedule_date, row.time_slot)
                                for row in self.db.query(models.ScheduleEntry).all()
                                if row.group_id != item.group.id), others)

    def test_date_range_rejects_invalid_bounds_and_days_without_classes(self):
        self.fixture()
        for query in ("start_date=2026-09-01", "start_date=2026-09-02&end_date=2026-09-01",
                      "start_date=2026-08-31&end_date=2026-09-01"):
            response = self.client.get("/generate_schedule/preflight?" + query)
            self.assertEqual(response.status_code, 400, response.text)
            response = self.client.post("/generate_schedule/?" + query)
            self.assertEqual(response.status_code, 400, response.text)
        sunday = "?start_date=2026-09-06&end_date=2026-09-06"
        self.assertFalse(self.client.get("/generate_schedule/preflight" + sunday).json()["ready"])
        response = self.client.post("/generate_schedule/" + sunday)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_generation_requires_a_real_academic_year(self):
        response = self.client.post("/generate_schedule/")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("Учебный год", response.json()["detail"])
        self.assertEqual(self.db.query(models.AcademicYear).count(), 0)

    def test_preflight_names_problem_groups_and_force_preserves_skipped_lessons(self):
        item = self.fixture()
        item.plan.total_hours = 4
        item.group.weekly_hours = 8
        empty_group = models.Group(number=346, course=1)
        invalid_group = models.Group(number=347, course=1)
        self.db.add_all([empty_group, invalid_group])
        self.db.flush()
        terms = [models.GroupTerm(
            group_id=group.id, academic_year_id=item.year.id, term_number=2, name="Второй семестр",
            start_week=40, weeks=4, start_date=date(2027, 6, 1), end_date=last,
        ) for group, last in ((empty_group, date(2027, 6, 25)), (invalid_group, date(2027, 9, 3)))]
        self.db.add_all(terms)
        self.db.flush()
        self.db.add_all([
            models.CoursePlan(term_id=terms[1].id, group_id=invalid_group.id, academic_year_id=item.year.id,
                              subject_name="Информатика", total_hours=4, teacher_id=item.teacher.id),
            models.CoursePlan(term_id=item.term.id, group_id=item.group.id, academic_year_id=item.year.id,
                              subject_name="Вакансия", total_hours=4),
        ])
        for group, term, subject, week, when in (
            (item.group, item.term, "Вакансия", 1, date(2026, 9, 1)),
            (empty_group, terms[0], "Старый пустой период", 40, date(2027, 6, 1)),
            (invalid_group, terms[1], "Информатика", 40, date(2027, 6, 1)),
        ):
            self.db.add(models.ScheduleEntry(
                group_id=group.id, term_id=term.id, academic_year_id=item.year.id, teacher_id=item.teacher.id,
                subject_name=subject, week_number=week, day_of_week=2, time_slot=1, schedule_date=when,
                room_name=item.room.name, is_generated=True,
            ))
        self.db.commit()
        entries = models.ScheduleEntry.__table__
        old_rows = self.db.execute(entries.select().order_by(entries.c.id)).all()

        preflight = self.client.get('/generate_schedule/preflight').json()
        self.assertFalse(preflight['ready'])
        self.assertTrue(preflight['can_force'])
        self.assertEqual(preflight['eligible_group_ids'], [item.group.id])
        checks = {check['key']: check for check in preflight['checks']}
        self.assertIn('Гр. 346', checks['plans']['detail'])
        self.assertIn('Гр. 347', checks['term_dates']['detail'])
        self.assertIn('03.09.2027', checks['term_dates']['detail'])
        self.assertIn('01.09.2026 — 31.08.2027', checks['term_dates']['detail'])
        self.assertIn('Гр. 345', checks['teachers']['detail'])
        self.assertIn('Вакансия', checks['teachers']['detail'])
        self.assertFalse(self.client.get('/generate_schedule/preflight?term_number=2').json()['can_force'])
        restricted = self.client.get('/generate_schedule/preflight?term_number=1').json()
        self.assertTrue(next(check for check in restricted['checks'] if check['key'] == 'term_dates')['ok'])

        response = self.client.post('/generate_schedule/')
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.db.execute(entries.select().order_by(entries.c.id)).all(), old_rows)

        response = self.client.post('/generate_schedule/stream?force=true', json=[
            {'group_id': item.group.id, 'weekly_hours': 10, 'has_saturday': False},
            {'group_id': empty_group.id, 'weekly_hours': 20, 'has_saturday': True},
        ])
        self.assertEqual(response.status_code, 200, response.text)
        result = json.loads(response.text.splitlines()[-1])
        self.assertTrue(result['ok'], result)
        self.assertIn('Пропущены семестры или предметы', result['message'])
        saved = self.db.execute(entries.select().order_by(entries.c.id)).all()
        self.assertEqual(saved[:len(old_rows)], old_rows)
        self.assertEqual(len(saved), len(old_rows) + 4)
        self.assertTrue(all(row.teacher_id == item.teacher.id and row.subject_name == item.plan.subject_name
                            for row in saved[len(old_rows):]))
        self.db.refresh(item.group)
        self.db.refresh(empty_group)
        self.assertEqual(item.group.weekly_hours, 10)
        self.assertFalse(empty_group.has_saturday)

    def test_force_cannot_schedule_plans_with_no_active_teacher(self):
        item = self.fixture()
        item.plan.total_hours = 4
        item.teacher.is_active = False
        self.db.commit()
        preflight = self.client.get('/generate_schedule/preflight').json()
        self.assertFalse(preflight['ready'])
        self.assertFalse(preflight['can_force'])
        response = self.client.post('/generate_schedule/?force=true')
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

        item.teacher.is_active = True
        item.plan.teacher2_hours = 4
        self.db.commit()
        preflight = self.client.get('/generate_schedule/preflight').json()
        self.assertFalse(preflight['can_force'])
        self.assertFalse(next(check for check in preflight['checks'] if check['key'] == 'teachers')['ok'])
        self.assertEqual(self.client.post('/generate_schedule/?force=true').status_code, 400)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_cancel_stream_preserves_lessons_and_group_settings(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        item = self.fixture()
        item.plan.total_hours = 4
        self.db.add(models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            week_number=1, day_of_week=2, time_slot=1, subject_name="Старая генерация", is_generated=True,
        ))
        self.db.commit()
        entries = models.ScheduleEntry.__table__
        before = self.db.execute(entries.select()).all()
        processing, release = Event(), Event()
        original_solve = solver.solve_global_week

        def finish_after_cancel(db, *args, **kwargs):
            result = original_solve(db, *args, **kwargs)
            # Force dirty pages to exceed the cache while the transaction is open.
            connection = db.connection()
            connection.exec_driver_sql("PRAGMA cache_size=5")
            connection.exec_driver_sql("CREATE TABLE spill_probe (payload BLOB)")
            connection.exec_driver_sql("INSERT INTO spill_probe VALUES (zeroblob(262144))")
            processing.set()
            if not release.wait(10):
                raise TimeoutError('Тест не дождался отмены')
            return result

        with patch.object(solver, 'solve_global_week', side_effect=finish_after_cancel):
            with ThreadPoolExecutor(max_workers=1) as pool, CsrfTestClient(main.app) as controller:
                controller.cookies.update(self.client.cookies)
                inflight = pool.submit(self.client.post, '/generate_schedule/stream', json=[
                    {'group_id': item.group.id, 'weekly_hours': 16, 'has_saturday': True},
                ])
                try:
                    self.assertTrue(processing.wait(5))
                    job_id = controller.get('/generation-jobs?limit=1').json()[0]['id']
                    job = controller.get(f'/generation-jobs/{job_id}').json()
                    self.assertEqual(job['status'], 'running')
                    for path in ("/generate_schedule/", "/generate_schedule/stream"):
                        duplicate = controller.post(path)
                        self.assertEqual(duplicate.status_code, 409, duplicate.text)
                    self.assertEqual([row["id"] for row in controller.get("/generation-jobs").json()], [job_id])
                    response = controller.post(f"/generation-jobs/{job['id']}/cancel")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertTrue(response.json()['cancel_requested'])
                finally:
                    release.set()
                result = json.loads(inflight.result(timeout=10).text.splitlines()[-1])
        self.assertFalse(result['ok'], result)
        self.assertTrue(result['cancelled'])
        self.assertEqual(self.client.get(f'/generation-jobs/{job_id}').json()['status'], 'cancelled')
        self.assertEqual(self.client.post(f"/generation-jobs/{job['id']}/cancel").status_code, 409)
        self.assertEqual(self.db.execute(entries.select()).all(), before)
        self.assertIsNone(self.db.connection().exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE name = 'spill_probe'"
        ).scalar())
        self.db.refresh(item.group)
        self.assertEqual(item.group.weekly_hours, 4)
        self.assertFalse(item.group.has_saturday)

    def test_portable_generation_keeps_other_years_and_both_periods_in_one_week(self):
        existing = self.fixture()
        existing.group.number = 9005
        existing.group.course = 5
        self.db.add(models.ScheduleEntry(
            week_number=1, day_of_week=2, time_slot=1, group_id=existing.group.id,
            term_id=existing.term.id, academic_year_id=existing.year.id,
            subject_name="Сохранённое расписание", is_generated=True,
        ))
        self.db.commit()
        start = date.fromisocalendar(2032, 15, 1)
        finish = start + timedelta(days=100)
        def create(path, payload):
            result = self.client.post(path, json=payload)
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()["id"]

        year = create("/academic-years/", {
            "name": "Весенний цикл 2032", "start_date": start.isoformat(),
            "end_date": finish.isoformat(), "is_active": False,
        })
        teacher = create("/teachers/", {"name": "Учебный преподаватель Б.", "working_days": "1,2,4,5"})
        create("/rooms/", {"name": "Лаборатория композитов"})
        create("/academic-days-off/", {"academic_year_id": year, "day_date": start.isoformat(), "title": "Выходной"})
        for number, dates, subject in (
            (1, (0, 1), "Испытания композитов"),
            (3, (3, 4), "Морская навигация"),
        ):
            term = create("/group-terms/", {
                "group_id": existing.group.id, "academic_year_id": year,
                "term_number": number, "name": f"Блок {number}",
                "start_date": (start + timedelta(days=dates[0])).isoformat(),
                "end_date": (start + timedelta(days=dates[1])).isoformat(),
                "weekly_hours_limit": 4,
            })
            create("/subjects/", {"name": subject})
            create("/course_plans/", {
                "group_id": existing.group.id, "term_id": term, "total_hours": 4,
                "subject_name": subject, "teacher_id": teacher,
                "room_name": "Лаборатория композитов",
            })
            create("/algorithm-rules/", {
                "group_id": existing.group.id, "term_number": number,
                "subject_name": subject, "weekly_hours": 4, "lesson_mode": "pairs",
            })

        preflight = self.client.get(f"/generate_schedule/preflight?academic_year_id={year}&term_number=3")
        self.assertTrue(preflight.json()["ready"], preflight.text)
        response = self.client.post(f"/generate_schedule/?academic_year_id={year}")
        self.assertEqual(response.status_code, 200, response.text)
        actual = self.db.query(models.ScheduleEntry).filter_by(academic_year_id=year).all()
        self.assertEqual(len(actual), 8)
        self.assertTrue(all(row.teacher_id == teacher and row.room_name == "Лаборатория композитов" for row in actual))
        self.assertTrue(all(row.schedule_date > start and row.week_number == 1 for row in actual))
        self.assertEqual({row.subject_name for row in actual}, {"Испытания композитов", "Морская навигация"})
        old = self.db.query(models.ScheduleEntry).filter_by(academic_year_id=existing.year.id).one()
        self.assertEqual(old.subject_name, "Сохранённое расписание")
        statement = self.client.get(f"/teachers-workload/?academic_year_id={year}&term_number=3")
        self.assertEqual(statement.status_code, 200, statement.text)
        entry = next(row for row in statement.json() if row["id"] == teacher)
        self.assertEqual(entry["total_semester_hours"], 4)
        self.assertEqual(entry["subject_loads"][0]["subject_name"], "Морская навигация")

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
        admin.password_hash = security.hash_password("delete-pass")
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

    def test_schedule_deletion_previews_selected_groups_and_dates_and_accepts_specific_entries(self):
        item = self.fixture(with_plan=False)
        other = models.Group(number=346, course=1)
        self.db.add(other)
        self.db.flush()
        specs = [
            ("Manual", item.group.id, item.term.id, 1, 2, None, False),
            ("Auto", item.group.id, item.term.id, 1, 3, date(2026, 9, 2), True),
            ("Outside", item.group.id, item.term.id, 1, 4, date(2026, 9, 3), True),
            ("Other group", other.id, None, 1, 2, date(2026, 9, 1), True),
        ]
        entries = [
            models.ScheduleEntry(academic_year_id=item.year.id, group_id=group_id, term_id=term_id,
                week_number=week, day_of_week=day, time_slot=1, subject_name=subject,
                schedule_date=when, is_generated=generated)
            for subject, group_id, term_id, week, day, when, generated in specs
        ]
        self.db.add_all(entries)
        self.db.get(models.User, 1).password_hash = security.hash_password("delete-pass")
        self.db.commit()
        scope = {"mode": "all", "academic_year_id": item.year.id, "group_ids": [item.group.id],
                 "start_date": "2026-09-01", "end_date": "2026-09-02"}
        response = self.client.post("/schedule/generated-delete/preview", json={**scope, "entry_offset": 0})
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertEqual(preview["deletable"], 2)
        self.assertEqual([row["id"] for row in preview["entries"]], [entries[0].id, entries[1].id])
        self.assertEqual(preview["entries"][0]["date"], "2026-09-01")
        payload = {**scope, "password": "delete-pass", "preview_token": preview["preview_token"]}
        invalid = self.client.post("/schedule/generated-delete", json={**payload, "entry_ids": [entries[0].id, entries[3].id]})
        self.assertEqual(invalid.status_code, 409)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 4)
        result = self.client.post("/schedule/generated-delete", json={**payload, "entry_ids": [entries[0].id]})
        self.assertEqual(result.json()["deleted"], 1)
        self.assertEqual(self.client.post("/schedule/generated-delete", json=payload).status_code, 409)
        fresh = self.client.post("/schedule/generated-delete/preview", json=scope).json()
        result = self.client.post("/schedule/generated-delete", json={**payload, "preview_token": fresh["preview_token"]})
        self.assertEqual(result.json()["deleted"], 1)
        self.assertEqual({row.subject_name for row in self.db.query(models.ScheduleEntry)}, {"Outside", "Other group"})

    def test_archive_added_after_deletion_preview_prevents_deletion(self):
        item = self.fixture(with_plan=False)
        row = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=item.year.id,
            week_number=1, day_of_week=2, time_slot=1, schedule_date=date(2026, 9, 1),
            subject_name="Проверка предварительного просмотра", is_generated=True,
        )
        self.db.add(row)
        self.db.get(models.User, 1).password_hash = security.hash_password("delete-pass")
        self.db.commit()
        scope = {"academic_year_id": item.year.id, "group_ids": [item.group.id], "term_number": 1}
        preview = self.client.post("/schedule/generated-delete/preview", json=scope)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["deletable"], 1)

        self.db.add(models.ArchivedWeek(
            group_id=item.group.id, academic_year_id=item.year.id, week_number=1, is_archived=True,
        ))
        self.db.commit()
        payload = {**scope, "password": "delete-pass", "preview_token": preview.json()["preview_token"]}
        response = self.client.post("/schedule/generated-delete", json=payload)
        self.assertEqual(response.status_code, 409, response.text)
        self.db.expire_all()
        self.assertIsNotNone(self.db.get(models.ScheduleEntry, row.id))

    def test_schedule_deletion_preserves_archived_weeks_and_locked_periods(self):
        item = self.fixture(with_plan=False)
        item.term.is_locked = True
        self.db.add(models.ArchivedWeek(group_id=item.group.id, academic_year_id=item.year.id, week_number=1, is_archived=True))
        self.db.add_all([
            models.ScheduleEntry(group_id=item.group.id, academic_year_id=item.year.id, term_id=item.term.id,
                week_number=week, day_of_week=2, time_slot=1, subject_name="Math", is_generated=True)
            for week in (1, 2)
        ])
        self.db.get(models.User, 1).password_hash = security.hash_password("delete-pass")
        self.db.commit()
        scope = {"academic_year_id": item.year.id, "term_number": 1, "group_ids": [item.group.id]}
        response = self.client.post("/schedule/generated-delete/preview", json={**scope, "entry_offset": 0})
        preview = response.json()
        self.assertEqual(preview["protected"], 2)
        self.assertTrue(all(row["protected"] for row in preview["entries"]))
        payload = {**scope, "password": "delete-pass", "preview_token": preview["preview_token"]}
        self.assertEqual(self.client.post("/schedule/generated-delete", json={**payload, "entry_ids": [preview["entries"][0]["id"]]}).status_code, 409)
        result = self.client.post("/schedule/generated-delete", json=payload)
        self.assertEqual(result.json(), {"ok": True, "deleted": 0, "skipped_archived": 1, "skipped_locked": 1})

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

    def assert_calendar_write_blocks_lesson(self, path, payload, lesson):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from sqlalchemy import event

        from backend.app.api import academic_calendar as calendar_api

        checked, lesson_started, lesson_locked, release = Event(), Event(), Event(), Event()
        check_dates = calendar_api.remove_entries_for_dates

        def pause_after_check(*args, **kwargs):
            result = check_dates(*args, **kwargs)
            checked.set()
            if not release.wait(5):
                raise TimeoutError("Calendar request did not resume")
            return result

        def observe_lesson_begin(conn, cursor, statement, params, context, executemany):
            if checked.is_set() and statement == "BEGIN IMMEDIATE":
                lesson_started.set()

        def observe_lesson_lock(conn, cursor, statement, params, context, executemany):
            if checked.is_set() and statement == "BEGIN IMMEDIATE":
                lesson_locked.set()

        event.listen(self.engine, "before_cursor_execute", observe_lesson_begin)
        event.listen(self.engine, "after_cursor_execute", observe_lesson_lock)
        try:
            with (
                patch.object(calendar_api, "remove_entries_for_dates", side_effect=pause_after_check),
                CsrfTestClient(main.app, cookies=self.client.cookies) as editor,
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                calendar = pool.submit(self.client.post, path, json=payload)
                try:
                    self.assertTrue(checked.wait(3))
                    schedule = pool.submit(editor.post, "/schedule/", json=lesson)
                    self.assertTrue(lesson_started.wait(3))
                    # The lesson transaction must wait for the checked calendar write.
                    self.assertFalse(lesson_locked.wait(0.25))
                finally:
                    release.set()
                off_response = calendar.result(5)
                lesson_response = schedule.result(5)
        finally:
            event.remove(self.engine, "before_cursor_execute", observe_lesson_begin)
            event.remove(self.engine, "after_cursor_execute", observe_lesson_lock)

        self.assertEqual(off_response.status_code, 200, off_response.text)
        self.assertEqual(lesson_response.status_code, 409, lesson_response.text)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_calendar_writes_serialize_their_checks_with_concurrent_lessons(self):
        item = self.fixture()
        day_off = {"academic_year_id": item.year.id, "day_date": "2026-09-01"}
        group = {"academic_year_id": item.year.id, "group_id": item.group.id}
        lesson = {
            "group_id": item.group.id, "term_id": item.term.id, "plan_id": item.plan.id,
            "subject_name": item.plan.subject_name, "teacher_id": item.teacher.id, "room_name": item.room.name,
            "week_number": 1, "time_slot": 1,
        }
        for path, payload, weekday in (
            ("/academic-days-off/", day_off, 2),
            ("/group-break-days/", {**group, "day_date": "2026-09-02"}, 3),
            ("/group-break-days/range/", {**group, "start_date": "2026-09-03", "end_date": "2026-09-04"}, 4),
        ):
            with self.subTest(path=path):
                self.assert_calendar_write_blocks_lesson(path, payload, {**lesson, "day_of_week": weekday})

        self.assertEqual(self.db.query(models.AcademicDayOff).count(), 1)
        self.assertEqual(self.db.query(models.GroupBreakDay).count(), 3)

    def test_group_break_range_rolls_back_earlier_days_if_a_later_date_has_a_lesson(self):
        item = self.fixture()
        self.db.add(models.ScheduleEntry(
            academic_year_id=item.year.id, group_id=item.group.id, term_id=item.term.id,
            schedule_date=date(2026, 9, 3), week_number=1, day_of_week=4, time_slot=1,
            subject_name=item.plan.subject_name,
        ))
        self.db.commit()
        response = self.client.post("/group-break-days/range/", json={
            "academic_year_id": item.year.id, "group_id": item.group.id,
            "start_date": "2026-09-02", "end_date": "2026-09-03",
        })
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.db.query(models.GroupBreakDay).count(), 0)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 1)

    def test_academic_day_off_response_survives_request_audit_commit_failure(self):
        item = self.fixture()
        path = "/academic-days-off/"
        payload = {"academic_year_id": item.year.id, "day_date": "2026-09-02", "title": "Выходной"}
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_audit BEFORE INSERT ON audit_logs "
                "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
            )

        with CsrfTestClient(main.app, cookies=self.client.cookies, raise_server_exceptions=False) as client:
            with self.assertLogs("backend.app.services.audit", level="ERROR") as logs:
                created = client.post(path, json=payload)
                day_off = self.db.query(models.AcademicDayOff).one()
                self.assertEqual(created.status_code, 200, created.text)
                self.assertEqual(created.json()["id"], day_off.id)
                self.assertEqual(created.headers["X-Removed-Schedule-Entries"], "0")

                invalid = client.post(path, json={**payload, "day_date": "2026-08-31"})
                self.assertEqual(invalid.status_code, 400, invalid.text)
            self.assertEqual(len(logs.records), 2)
            self.assertEqual(self.db.query(models.AcademicDayOff).count(), 1)
            audit = self.db.query(models.AuditLog).filter_by(action="request", path=path)
            self.assertEqual(audit.count(), 0)

            with self.engine.begin() as connection:
                connection.exec_driver_sql("DROP TRIGGER reject_audit")
            repeated = client.post(path, json=payload)
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(repeated.json(), created.json())
            self.assertEqual(self.db.query(models.AcademicDayOff).count(), 1)
            self.assertEqual(audit.one().status_code, 200)

    def test_calendar_changes_and_bulk_delete_preserve_archived_entries(self):
        item = self.fixture()
        admin = self.db.get(models.User, 1)
        admin.password_hash = security.hash_password("delete-pass")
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
        self.db.get(models.User, 1).password_hash = security.hash_password("delete-pass")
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
        self.assertEqual(response.json()["overlap_plans"], {})

    def test_term_only_lesson_blocks_duplicate_and_resource_conflicts(self):
        item = self.fixture()
        second_group = models.Group(number=346, course=1)
        self.db.add(second_group)
        self.db.flush()
        other_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=second_group.id, term_number=1, name="Семестр",
            start_week=1, weeks=1, start_date=item.term.start_date, end_date=item.term.end_date,
        )
        self.db.add(other_term)
        self.db.flush()
        other_plan = models.CoursePlan(
            group_id=second_group.id, term_id=other_term.id, subject_name="Физика",
            teacher_id=item.teacher.id, total_hours=4,
        )
        occupied = models.ScheduleEntry(
            group_id=item.group.id, term_id=item.term.id, academic_year_id=None, plan_id=item.plan.id,
            week_number=1, day_of_week=2, time_slot=1, subject_name=item.plan.subject_name,
            teacher_id=item.teacher.id, room_name=item.room.name,
        )
        self.db.add_all([other_plan, occupied])
        self.db.commit()
        slot = {"week_number": 1, "day_of_week": 2, "time_slot": 1}
        first = {**slot, "group_id": item.group.id, "term_id": item.term.id}
        second = {**slot, "group_id": second_group.id, "term_id": other_term.id}
        view = self.client.get("/schedule/", params={"academic_year_id": item.year.id})
        self.assertEqual([row["id"] for row in view.json()], [occupied.id])
        options = self.client.get("/schedule/available-options", params=first).json()
        self.assertEqual(options, {"plans": [], "teachers": [], "rooms": []})
        options = self.client.get("/schedule/available-options", params=second).json()
        self.assertNotIn(item.teacher.id, options["teachers"])
        self.assertNotIn(item.room.name, options["rooms"])
        edit_options = self.client.get("/schedule/available-options", params={**first, "exclude_entry_id": occupied.id}).json()
        self.assertIn(item.teacher.id, edit_options["teachers"])
        for coordinates, plan, teacher, room, message in (
            (first, item.plan, item.teacher.id, item.room.name, "У группы"),
            (second, other_plan, item.teacher.id, "Без кабинета", "Преподаватель"),
            (second, other_plan, None, item.room.name, "Кабинет"),
        ):
            with self.subTest(message=message):
                response = self.client.post("/schedule/", json={
                    **coordinates, "plan_id": plan.id, "subject_name": plan.subject_name,
                    "teacher_id": teacher, "room_name": room,
                })
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn(message, response.json()["detail"])
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 1)
        updated = self.client.put(f"/schedule/{occupied.id}", json={
            **first, "plan_id": item.plan.id, "subject_name": item.plan.subject_name,
            "teacher_id": item.teacher.id, "room_name": item.room.name,
        })
        self.assertEqual(updated.status_code, 200, updated.text)

    def test_same_subject_teacher_overlap_requires_explicit_plan_and_free_group_and_room(self):
        item = self.fixture()
        other_group = models.Group(number=346, course=1)
        free_teacher = models.Teacher(name="Второй преподаватель")
        self.db.add_all([other_group, free_teacher, models.Room(name="102")])
        self.db.flush()
        other_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=other_group.id, term_number=1,
            name=item.term.name, start_week=1, weeks=1,
            start_date=item.term.start_date, end_date=item.term.end_date,
        )
        self.db.add(other_term)
        self.db.flush()
        existing = models.ScheduleEntry(
            week_number=2, day_of_week=1, time_slot=10, room_name="101",
            teacher_id=free_teacher.id, teacher2_id=item.teacher.id,
            group_id=other_group.id, subject_name=item.plan.subject_name,
            academic_year_id=item.year.id, term_id=other_term.id, schedule_date=date(2026, 9, 7),
        )
        self.db.add(existing)
        self.db.commit()
        slot = {"group_id": item.group.id, "term_id": item.term.id, "week_number": 2, "day_of_week": 1, "time_slot": 10}
        payload = {**slot, "room_name": "102", "teacher_id": item.teacher.id, "subject_name": item.plan.subject_name}
        options = self.client.get("/schedule/available-options", params=slot).json()
        self.assertEqual(options["plans"], [])
        self.assertEqual(options["overlap_plans"], {str(item.plan.id): [item.teacher.id]})
        self.assertEqual(self.client.post("/schedule/", json=payload).status_code, 409)
        confirmed = {**payload, "overlap_plan_id": item.plan.id}
        self.assertEqual(self.client.post("/schedule/", json={**confirmed, "room_name": "101"}).status_code, 409)
        self.assertEqual(self.client.post("/schedule/", json={**confirmed, "subject_name": "Другой предмет"}).status_code, 409)
        created = self.client.post("/schedule/", json=confirmed)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertNotIn("overlap_plan_id", created.json())
        self.assertFalse(self.db.get(models.ScheduleEntry, created.json()["id"]).is_generated)
        self.assertEqual(self.client.post("/schedule/", json=confirmed).status_code, 409)
        entry_url = f"/schedule/{created.json()['id']}"
        self.assertEqual(self.client.put(entry_url, json=payload).status_code, 409)
        self.assertEqual(self.client.put(entry_url, json=confirmed).status_code, 200)
        for group, entry_id in [(other_group, existing.id), (item.group, created.json()["id"])]:
            rows = self.client.get("/schedule/", params={"group_id": group.id, "week_number": 2}).json()
            self.assertEqual([row["id"] for row in rows], [entry_id])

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
        pdf = schedule_pdf.build_schedule_pdf(self.db, 1, group_number=345, academic_year_id=item.year.id)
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
        self.client.cookies.set("elunavi_session", self.session_token(1))
        allowed = self.client.get("/export/schedule.pdf", params={"week_number": 1, "academic_year_id": item.year.id})
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.headers["content-type"], "application/pdf")

    def test_semester_export_keeps_practice_and_dated_variants_inside_the_selected_range(self):
        item = self.fixture()
        item.group.number = 777
        item.term.term_number = 2
        item.term.start_date = date(2027, 1, 11)
        item.term.end_date = date(2027, 2, 1)
        for day, slot, subject in (
            (date(2027, 1, 11), 2, "Математика"),
            (date(2027, 1, 18), 2, "Математика"),
            (date(2027, 1, 25), 2, "Физика"),
            (date(2027, 1, 13), 1, "История"),
            (date(2027, 2, 1), 2, "За пределами выгрузки"),
        ):
            self.db.add(models.ScheduleEntry(
                schedule_date=day, group_id=item.group.id, term_id=item.term.id,
                teacher_id=item.teacher.id, room_name=item.room.name, time_slot=slot, subject_name=subject,
            ))
        self.db.commit()
        query = {"academic_year_id": item.year.id, "level": "pto", "groups": [777], "practice": {777: [2, 3]},
                 "start_date": "2027-01-11", "end_date": "2027-01-31"}
        response = self.client.post("/export/semester-schedule", json=query)
        self.assertEqual(response.status_code, 200, response.text)
        report, = response.json()
        self.assertEqual(report["periods"], {"777": ["2027-01-11", "2027-01-31"]})
        self.assertEqual(report["practice"], {"777": 2})
        self.assertEqual([day["name"] for day in report["days"] if day["cells"][0]["practice"]], ["Среда", "Четверг"])
        self.assertEqual(report["days"][0]["cells"][0]["lessons"][0]["subject"], "Математика")
        changes = {tuple(change["dates"]): change for change in report["changes"]}
        self.assertEqual(changes[("2027-01-25",)]["lessons"][0]["subject"], "Физика")
        self.assertEqual(changes[("2027-01-13",)]["status"], "ПО · уроки в базе")
        pdf = self.client.post("/export/semester-schedule.pdf", json=query)
        self.assertEqual(pdf.status_code, 200)
        pages = PdfReader(io.BytesIO(pdf.content)).pages
        self.assertIn("Математика", pages[0].extract_text())
        self.assertIn("Физика", pages[-1].extract_text())
        self.assertNotIn("За пределами выгрузки", "".join(page.extract_text() for page in pages))

    def test_semester_csv_is_independent_of_the_college_database(self):
        csv_text = (
            "date,group,slot,subject,teacher,room\n"
            "2031-02-03,4021,3,История,Новый преподаватель,Д-21\n"
            "2031-02-04,4021,4,География,Новый преподаватель,Д-22\n"
        )
        source = self.client.post("/export/semester-source", json={"csv_text": csv_text})
        self.assertEqual(source.status_code, 200, source.text)
        self.assertEqual(source.json()["groups"], [4021])
        settings = {"csv_text": csv_text, "level": "sso", "groups": [4021], "practice": {4021: [1]},
                    "start_date": "2031-02-03", "end_date": "2031-02-04",
                    "paper": "a4-landscape", "columns": 2, "organization": "Новый колледж"}
        response = self.client.post("/export/semester-schedule", json=settings)
        self.assertEqual(response.status_code, 200, response.text)
        report, = response.json()
        self.assertEqual(report["days"][0]["cells"][0]["lessons"][0]["room"], "Д-21")
        self.assertTrue(report["days"][1]["cells"][0]["practice"])
        pdf = self.client.post("/export/semester-schedule.pdf", json=settings)
        self.assertEqual(pdf.status_code, 200, pdf.text[:150])
        page = PdfReader(io.BytesIO(pdf.content)).pages[0]
        self.assertAlmostEqual(float(page.mediabox.width), 841.89, places=1)
        self.assertIn("Новый колледж", page.extract_text())
        self.assertEqual(self.db.query(models.Group).count(), 0)
        self.assertEqual(self.db.query(models.ScheduleEntry).count(), 0)

    def test_semester_mixed_levels_and_csv_round_trip(self):
        csv_text = (
            "date;group;slot;subject;teacher;room\n"
            "2031-02-03;7001;1;География;Орлова А.;303\n"
            "2031-02-03;7002;2;Физика;Иванов П.;114\n"
        )
        settings = {"csv_text": csv_text, "groups": [7001, 7002], "levels": {7002: "pto"},
                    "practice": {7002: [0]}, "start_date": "2031-02-03", "end_date": "2031-02-03"}
        report = self.client.post("/export/semester-schedule", json=settings)
        self.assertEqual(report.status_code, 200, report.text)
        sso, pto = report.json()
        self.assertEqual((sso["groups"], pto["groups"]), ([7001], [7002]))
        self.assertTrue(pto["days"][0]["cells"][0]["practice"])
        pdf = self.client.post("/export/semester-schedule.pdf", json=settings)
        self.assertEqual(pdf.status_code, 200)
        pages = PdfReader(io.BytesIO(pdf.content)).pages
        self.assertTrue(all(page.mediabox.height > page.mediabox.width for page in pages))
        self.assertIn("7001 · ССО", pages[0].extract_text())
        self.assertIn("7002 · ПТО", pages[0].extract_text())
        self.assertIn("ПО", pages[0].extract_text())
        self.assertIn("ОТЛИЧИЯ ПО ДАТАМ", pages[-1].extract_text())
        self.assertIn("7002 · ПТО", pages[-1].extract_text())
        csv_export = self.client.post("/export/semester-schedule.csv", json=settings)
        self.assertEqual(csv_export.status_code, 200)
        self.assertIn("7002,2,Физика,Иванов П.,114", csv_export.content.decode("utf-8-sig"))
        loaded = self.client.post("/export/semester-source", json={"csv_text": csv_export.text})
        self.assertEqual(loaded.json()["groups"], [7001, 7002])

    def test_hours_statement_rejects_missing_resources_and_reversed_periods(self):
        item = self.fixture()
        period = {"start_date": "2026-09-01", "end_date": "2026-09-02", "academic_year_id": item.year.id}
        for path, key, identifier in (
            ("/export/hours-statement.pdf", "group_id", item.group.id),
            ("/export/teacher-hours-statement.pdf", "teacher_id", item.teacher.id),
        ):
            cases = (
                ("missing resource", {key: 99999}, 404),
                ("missing year", {"academic_year_id": 99999}, 404),
                ("reversed period", {"end_date": "2026-08-31"}, 400),
                ("invalid date", {"end_date": "2026-09-31"}, 422),
            )
            for case, overrides, expected in cases:
                with self.subTest(path=path, case=case):
                    response = self.client.get(path, params={**period, key: identifier, **overrides})
                    self.assertEqual(response.status_code, expected, response.text)
                    self.assertTrue(response.headers["content-type"].startswith("application/json"))

    def test_hours_statements_include_both_period_boundaries_and_exclude_outside_lessons(self):
        item = self.fixture()
        second_teacher = models.Teacher(name="Второй преподаватель")
        self.db.add(second_teacher)
        self.db.flush()
        item.plan.teacher2_id = second_teacher.id
        self.db.add_all([
            models.ScheduleEntry(
                group_id=item.group.id, academic_year_id=item.year.id if day % 2 else None, term_id=item.term.id, plan_id=item.plan.id,
                subject_name=item.plan.subject_name, teacher_id=item.teacher.id, teacher2_id=second_teacher.id,
                schedule_date=date(2026, 9, day) if day % 2 else None, week_number=1, day_of_week=day + 1, time_slot=1,
            )
            for day in (1, 2, 3, 4)
        ])
        self.db.commit()
        params = {"start_date": "2026-09-02", "end_date": "2026-09-03", "academic_year_id": item.year.id}
        for path, selection in (
            ("/export/hours-statement.pdf", {"group_id": item.group.id}),
            ("/export/teacher-hours-statement.pdf", {"teacher_id": second_teacher.id}),
        ):
            with self.subTest(path=path), patch.object(hours_pdf, "Table", wraps=hours_pdf.Table) as table:
                response = self.client.get(path, params={**params, **selection})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))
                self.assertTrue(response.content.startswith(b"%PDF-"))
                pages = PdfReader(io.BytesIO(response.content)).pages
                self.assertEqual(len(pages), 1)
                self.assertIn("02.09.2026", pages[0].extract_text())
                self.assertIn("03.09.2026", pages[0].extract_text())
                rows = table.call_args.args[0]
                if "group_id" in selection:
                    self.assertEqual(rows[0][3:5], ["2", "3"])
                    self.assertEqual(rows[1][3:6], ["1", "1", "2"])
                else:
                    self.assertEqual(next(row for row in rows if row[0] == "Всего"), ["Всего", 2, 2])

    def test_teacher_statement_uses_each_allocation_and_only_overlapping_semesters(self):
        item = self.fixture()
        other = models.Teacher(name="Второй преподаватель")
        next_term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=item.group.id, term_number=2, name="Семестр 2",
            start_week=19, weeks=4, start_date=date(2027, 1, 4), end_date=date(2027, 1, 31),
        )
        self.db.add_all([other, next_term])
        self.db.flush()
        item.plan.teacher2_id = other.id
        item.plan.total_hours, item.plan.teacher_hours, item.plan.teacher2_hours = 32, 20, 12
        self.db.add(models.CoursePlan(
            group_id=item.group.id, term_id=next_term.id, subject_name="Второй семестр",
            teacher_id=item.teacher.id, total_hours=8,
        ))
        self.db.commit()
        for teacher, start_date, end_date, expected in (
            (item.teacher, "2026-09-01", "2026-09-30", 20),
            (other, "2026-09-01", "2026-09-30", 12),
            (item.teacher, "2027-01-04", "2027-01-31", 8),
            (item.teacher, "2026-09-01", "2027-01-31", 28),
        ):
            with self.subTest(teacher=teacher.id, start_date=start_date, end_date=end_date):
                with patch.object(hours_pdf, "Table", wraps=hours_pdf.Table) as table:
                    response = self.client.get("/export/teacher-hours-statement.pdf", params={
                        "teacher_id": teacher.id, "academic_year_id": item.year.id,
                        "start_date": start_date, "end_date": end_date,
                    })
                self.assertEqual(response.status_code, 200, response.text if not response.is_success else "")
                self.assertEqual(next(row for row in table.call_args.args[0] if row[0] == "По плану"),
                                 ["По плану", expected, expected])

    def test_schedule_pdf_rejects_reversed_period(self):
        item = self.fixture()
        for path in ("/export/schedule.pdf", "/export/teachers.pdf"):
            with self.subTest(path=path):
                response = self.client.get(path, params={
                    "academic_year_id": item.year.id, "start_date": "2026-09-03", "end_date": "2026-09-02",
                })
                self.assertEqual(response.status_code, 400, response.text)

    def pdf_table_slots(self, path, params):
        with patch.object(schedule_pdf, "Table", wraps=schedule_pdf.Table) as table:
            response = self.client.get(path, params=params)
        self.assertEqual(response.status_code, 200)
        self.assertGreater(len(PdfReader(io.BytesIO(response.content)).pages), 0)
        slot_columns = []
        for call in table.call_args_list:
            rows = call.args[0]
            if path == "/export/schedule.pdf":
                slot_columns.append([int(row[1]) for row in rows[1:]])
            else:
                slot_columns.append([int(slot) for slot in rows[0][1:]])
        return slot_columns

    def test_schedule_pdf_downloads_include_empty_grid_slots(self):
        item = self.fixture()
        self.client.put("/schedule/grid-settings", json={"default_slots": 8})
        params = {"academic_year_id": item.year.id, "day": 2, "grid_group_id": item.group.id}
        for path in ("/export/schedule.pdf", "/export/teachers.pdf"):
            with self.subTest(path=path):
                self.assertEqual(self.pdf_table_slots(path, params), [list(range(1, 9))])
                expanded = self.pdf_table_slots(path, {**params, "grid_slots": 30, "grid_week_number": 1})
                self.assertEqual([slot for table in expanded for slot in table], list(range(1, 31)))
                self.assertEqual(self.client.get(path, params={**params, "grid_slots": 31}).status_code, 422)

    def test_schedule_pdf_range_only_expands_the_selected_week(self):
        item = self.fixture()
        item.group.has_saturday = True
        self.db.commit()
        self.client.put("/schedule/grid-settings", json={"default_slots": 8})
        params = {
            "academic_year_id": item.year.id, "start_date": "2026-09-05", "end_date": "2026-09-07",
            "grid_group_id": item.group.id, "grid_week_number": 1, "grid_slots": 15,
        }
        for path in ("/export/schedule.pdf", "/export/teachers.pdf"):
            with self.subTest(path=path):
                slots = self.pdf_table_slots(path, params)
                self.assertEqual([slot for table in slots[:-1] for slot in table], list(range(1, 16)))
                self.assertEqual(slots[-1], list(range(1, 9)))

    def test_schedule_pdf_range_includes_undated_lessons_on_their_own_week(self):
        item = self.fixture()
        item.term.end_date = date(2026, 9, 10)
        self.db.add_all([
            models.ScheduleEntry(
                group_id=item.group.id, term_id=item.term.id, teacher_id=item.teacher.id,
                subject_name=name, week_number=week, day_of_week=2, time_slot=1,
                academic_year_id=None, schedule_date=None, room_name="101",
            )
            for week, name in ((1, "Первая лекция"), (2, "Вторая лекция"))
        ])
        self.db.commit()
        for path in ("/export/schedule.pdf", "/export/teachers.pdf"):
            with self.subTest(path=path):
                def pages(**params):
                    response = self.client.get(path, params={"academic_year_id": item.year.id, **params})
                    self.assertEqual(response.status_code, 200)
                    return [" ".join(page.extract_text().split()) for page in PdfReader(io.BytesIO(response.content)).pages]

                self.assertIn("Первая лекция", " ".join(pages(week_number=1, day=2)))
                first = " ".join(pages(start_date="2026-09-01", end_date="2026-09-01"))
                self.assertIn("Первая лекция", first)
                self.assertNotIn("Вторая лекция", first)
                period = pages(start_date="2026-09-01", end_date="2026-09-08")
                on_first = next(page for page in period if "01.09.2026" in page)
                on_second = next(page for page in period if "08.09.2026" in page)
                self.assertIn("Первая лекция", on_first)
                self.assertNotIn("Вторая лекция", on_first)
                self.assertIn("Вторая лекция", on_second)
                self.assertNotIn("Первая лекция", on_second)

    def test_teacher_schedule_pdf_shows_both_groups_in_one_slot(self):
        item = self.fixture()
        other = models.Group(number=711)
        self.db.add(other)
        self.db.flush()
        term = models.GroupTerm(
            academic_year_id=item.year.id, group_id=other.id, term_number=1, name="Семестр",
            start_week=1, weeks=1, start_date=item.term.start_date, end_date=item.term.end_date,
        )
        self.db.add(term)
        self.db.flush()
        for group, group_term, year_id, room in (
            (item.group, item.term, item.year.id, "101"),
            (other, term, None, "202"),
        ):
            self.db.add(models.ScheduleEntry(
                group_id=group.id, term_id=group_term.id, academic_year_id=year_id,
                teacher_id=item.teacher.id, subject_name="Практикум",
                day_of_week=2, week_number=1, time_slot=1, room_name=room,
            ))
        self.db.commit()
        pdf = self.client.get("/export/teachers.pdf", params={"academic_year_id": item.year.id, "day": 2})
        self.assertEqual(pdf.status_code, 200)
        content = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.content)).pages)
        self.assertRegex(content, r"Гр\.\s+345\s+·\s+каб\.\s+101")
        self.assertRegex(content, r"Гр\.\s+711\s+·\s+каб\.\s+202")

    def test_teacher_schedule_pdf_paginates_large_shared_lessons(self):
        item = self.fixture()
        for number in range(801, 809):
            group = models.Group(number=number)
            self.db.add(group)
            self.db.flush()
            self.db.add_all([
                models.GroupTerm(
                    academic_year_id=item.year.id, group_id=group.id, term_number=1, name="Семестр",
                    start_week=1, weeks=1, start_date=item.term.start_date, end_date=item.term.end_date,
                ),
                models.ScheduleEntry(
                    academic_year_id=item.year.id, group_id=group.id, teacher_id=item.teacher.id,
                    subject_name="Большая общая пара по практической подготовке специалистов " * 7,
                    room_name="101", day_of_week=2, week_number=1, time_slot=1,
                ),
            ])
        self.db.commit()
        response = self.client.get("/export/teachers.pdf", params={"academic_year_id": item.year.id, "day": 2})
        self.assertEqual(response.status_code, 200)
        pages = PdfReader(io.BytesIO(response.content)).pages
        self.assertGreater(len(pages), 1)
        content = " ".join(page.extract_text() for page in pages)
        for number in range(801, 809):
            self.assertRegex(content, rf"Гр\.\s+{number}\s+·\s+каб\.\s+101")


if __name__ == "__main__":
    unittest.main()
