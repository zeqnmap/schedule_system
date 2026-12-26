"""Issuer's local operator cabinet. Run from the repository with python -m scripts.license_cabinet."""

import argparse
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from datetime import date
from html import escape
import json
import os
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn

from backend.app.licensing import INSTALLATION_ID, SIGNATURE_CONTEXT, encode


def load_key(directory: Path) -> Ed25519PrivateKey:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ValueError("Каталог кабинета должен иметь права 700.")
    path = directory / "issuer.key"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if path.stat().st_mode & 0o077:
            raise ValueError("Файл issuer.key должен иметь права 600.")
        return Ed25519PrivateKey.from_private_bytes(path.read_bytes())
    key = Ed25519PrivateKey.generate()
    with os.fdopen(fd, "wb") as target:
        target.write(key.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        ))
    return key


def issue(key, installation, valid_through, now):
    if not INSTALLATION_ID.fullmatch(installation):
        raise ValueError("Введите код установки из раздела «Доступы» колледжа.")
    end = datetime.combine(valid_through + timedelta(days=1), time.min, tzinfo=timezone.utc)
    if end <= now:
        raise ValueError("Дата окончания должна быть сегодняшней или будущей по UTC.")
    claims = {"installation": installation, "issued": int(now.timestamp()), "expires": int(end.timestamp())}
    raw = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode()
    return f"{encode(raw)}.{encode(key.sign(SIGNATURE_CONTEXT + raw))}", claims["expires"]


def create_app(directory: Path, key: Ed25519PrivateKey, password: str, port: int):
    origin = f"http://127.0.0.1:{port}"
    csrf = secrets.token_urlsafe(32)
    auth = HTTPBasic()

    def authorize(credentials: HTTPBasicCredentials = Depends(auth)):
        if not (secrets.compare_digest(credentials.username.encode(), b"issuer")
                and secrets.compare_digest(credentials.password.encode(), password.encode())):
            raise HTTPException(401, "Требуется вход", headers={"WWW-Authenticate": "Basic"})

    db_path = directory / "issued.sqlite3"
    db_path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS issued (
            id INTEGER PRIMARY KEY, label TEXT NOT NULL, installation TEXT NOT NULL,
            expires INTEGER NOT NULL, token TEXT NOT NULL
        )""")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(authorize)])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])

    def render(error="", status=200):
        with closing(sqlite3.connect(db_path)) as db:
            licenses = db.execute(
                "SELECT label, installation, expires, token FROM issued ORDER BY id DESC"
            ).fetchall()
        now = int(datetime.now(timezone.utc).timestamp())
        rows = []
        for label, installation, expires, token in licenses:
            until = datetime.fromtimestamp(expires, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            days = max(0, (expires - now + 86399) // 86400)
            expiry_text = f"{days} дн." if days else "Истекла"
            rows.append(f"<tr><td>{escape(label)}</td><td><code>{installation}</code></td>"
                        f"<td>{until}<br>{expiry_text}</td>"
                        f"<td><textarea readonly aria-label='Код лицензии'>{escape(token)}</textarea></td></tr>")
        public_key = encode(key.public_key().public_bytes_raw())
        html = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Лицензии ELUNAVI</title>
<style>
body{{font:16px system-ui;color:#172125;background:#f4f7f5;max-width:62rem;margin:3rem auto;padding:0 1.2rem}}
section{{background:white;padding:1.5rem;border-radius:1rem;margin:1.5rem 0}}
form,label{{display:grid;gap:.55rem}} form{{max-width:26rem}} input,button,textarea{{font:inherit;padding:.45rem}}
button{{background:#175844;color:white;border:0;border-radius:.35rem}} td,th{{text-align:left;padding:.6rem}}
table{{width:100%;border-collapse:collapse}} td{{border-top:1px solid #ddd}} .history{{overflow:auto}}
</style>
<h1>Лицензии ELUNAVI</h1>
<section><h2>Выдать или продлить</h2>
<p>Ключ проверки для выпуска: <code>{public_key}</code></p>
<p role="alert">{escape(error)}</p>
<form method="post"><input type="hidden" name="csrf" value="{csrf}">
<label>Метка колледжа <input name="label" required maxlength="100"></label>
<label>Код установки <input name="installation" required pattern="[0-9a-f]{{32}}" maxlength="32"></label>
<label>Действует по дату включительно (UTC) <input name="valid_through" type="date" required></label>
<button>Выдать лицензию</button></form></section>
<section class="history"><h2>Выданные лицензии</h2><table>
<tr><th>Колледж</th><th>Установка</th><th>Окончание</th><th>Код для активации</th></tr>
{''.join(rows)}</table></section></html>"""
        return HTMLResponse(html, status_code=status, headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
            # Browsers send a null Origin for a form POST under no-referrer.
            # Keep the origin available for same-origin submissions only.
            "Referrer-Policy": "same-origin",
        })

    @app.get("/")
    def index():
        return render()

    @app.post("/")
    async def create(request: Request):
        if request.headers.get("origin") != origin:
            raise HTTPException(403, "Источник запроса недопустим.")
        if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
            raise HTTPException(415)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 2048:
                raise HTTPException(413)
        try:
            values = parse_qs(body.decode(), max_num_fields=4)
            if not secrets.compare_digest(values.get("csrf", [""])[0].encode(), csrf.encode()):
                raise HTTPException(403, "Неверный токен формы.")
            label = values["label"][0].strip()
            installation = values["installation"][0].strip()
            if not label or len(label) > 100:
                raise ValueError("Введите метку колледжа до 100 символов.")
            token, expires = issue(key, installation, date.fromisoformat(values["valid_through"][0]),
                                   datetime.now(timezone.utc))
        except (ValueError, KeyError, OverflowError) as exc:
            return render(str(exc) if isinstance(exc, ValueError) else "Проверьте поля формы.", 400)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("INSERT INTO issued(label, installation, expires, token) VALUES (?, ?, ?, ?)",
                       (label, installation, expires, token))
        return render()

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state_directory", type=Path)
    parser.add_argument("--port", type=int, default=18770)
    args = parser.parse_args()
    key = load_key(args.state_directory)
    password = secrets.token_urlsafe(24)
    app = create_app(args.state_directory, key, password, args.port)
    password_path = args.state_directory / "issuer.password"
    with TemporaryDirectory(dir=args.state_directory) as directory:
        candidate = Path(directory) / password_path.name
        fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as target:
            target.write(password + "\n")
        candidate.replace(password_path)
    print(f"Кабинет: http://127.0.0.1:{args.port}/ | Логин: issuer | Файл пароля: {password_path}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
