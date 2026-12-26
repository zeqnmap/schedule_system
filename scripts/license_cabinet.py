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
from fastapi.responses import HTMLResponse, RedirectResponse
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

    def render(error="", status=200, fields=None):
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
        fields = fields or {}
        label = escape(fields.get("label", ""))
        installation = escape(fields.get("installation", ""))
        valid_through = escape(fields.get("valid_through", ""))
        feedback = f'<p class="feedback" role="alert">{escape(error)}</p>' if error else ""
        html = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Лицензии ELUNAVI</title>
<style>
:root{{color-scheme:light dark;--surface:#fff;--background:#f4f7f5;--text:#0f172a;--muted:#475569;--border:#dce7e2;--danger:#9f1239;--danger-bg:#fff1f2}}
@media(prefers-color-scheme:dark){{:root{{--surface:#242424;--background:#171717;--text:#f1f1f1;--muted:#c6c6c6;--border:#414141;--danger:#fda4af;--danger-bg:#3a2028}}}}
*{{box-sizing:border-box}}
body{{font:16px/1.5 Inter,system-ui,sans-serif;color:var(--text);background:var(--background);max-width:69rem;margin:clamp(1.75rem,5vw,4rem) auto;padding:0 1rem}}
header p,.hint{{color:var(--muted);margin:.35rem 0}} h1,h2{{line-height:1.2;margin:0;letter-spacing:-.03em}} h1{{font-size:clamp(1.75rem,4vw,2.7rem)}} h2{{font-size:1.25rem}}
section{{background:var(--surface);padding:clamp(1rem,3vw,1.8rem);border:1px solid var(--border);border-radius:1.4rem;margin:1.1rem 0;box-shadow:0 15px 40px -30px #0f172a66}}
form{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));align-items:end;gap:1rem;margin-top:1rem}}
label{{display:grid;gap:.35rem;font-weight:650}}
input,button,textarea{{font:inherit;min-width:0;border-radius:.7rem;padding:.65rem .75rem}}
input,textarea{{border:1px solid var(--border);background:var(--background);color:var(--text)}}
button{{background:#047857;color:#fff;border:1px solid transparent;cursor:pointer;font-weight:750;justify-self:start}}
button:hover{{background:#065f46}}
:is(button,input,textarea):focus-visible{{outline:2px solid #059669;outline-offset:2px}}
code{{overflow-wrap:anywhere}} .hint{{font-size:.875rem}} .feedback{{background:var(--danger-bg);color:var(--danger);padding:.6rem .8rem;border-radius:.7rem}}
td,th{{text-align:left;padding:.65rem;vertical-align:top}} table{{width:100%;border-collapse:collapse;margin-top:.7rem}}
td{{border-top:1px solid var(--border)}} th{{color:var(--muted);font-size:.85rem}}
.table-scroll{{overflow:auto}} textarea{{min-width:12rem;width:100%;font-size:.8rem;resize:vertical}}
@media(max-width:620px){{form{{grid-template-columns:minmax(0,1fr)}}}}
</style>
<header><h1>Лицензии ELUNAVI</h1><p>Кабинет поставщика</p></header>
<section><h2>Выдать или продлить</h2>
<p class="hint">Ключ проверки для выпуска: <code>{public_key}</code></p>
{feedback}
<form method="post"><input type="hidden" name="csrf" value="{csrf}">
<label>Метка колледжа <input name="label" required maxlength="100" value="{label}"></label>
<label>Код установки <input name="installation" required pattern="[0-9a-f]{{32}}" maxlength="32" value="{installation}"></label>
<label>Действует по дату включительно (UTC) <input name="valid_through" type="date" required value="{valid_through}"></label>
<button>Выдать лицензию</button></form></section>
<section class="history"><h2>Выданные лицензии</h2><div class="table-scroll"><table>
<tr><th>Колледж</th><th>Установка</th><th>Окончание</th><th>Код для активации</th></tr>
{''.join(rows)}</table></div></section></html>"""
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
        fields = {}
        try:
            values = parse_qs(body.decode(), max_num_fields=4)
            if not secrets.compare_digest(values.get("csrf", [""])[0].encode(), csrf.encode()):
                raise HTTPException(403, "Неверный токен формы.")
            fields = {name: values[name][0].strip() for name in ("label", "installation", "valid_through")}
            label = fields["label"]
            installation = fields["installation"]
            if not label or len(label) > 100:
                raise ValueError("Введите метку колледжа до 100 символов.")
            token, expires = issue(key, installation, date.fromisoformat(fields["valid_through"]),
                                   datetime.now(timezone.utc))
        except (ValueError, KeyError, OverflowError) as exc:
            return render(str(exc) if isinstance(exc, ValueError) else "Проверьте поля формы.", 400, fields)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("INSERT INTO issued(label, installation, expires, token) VALUES (?, ?, ?, ?)",
                       (label, installation, expires, token))
        return RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})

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
