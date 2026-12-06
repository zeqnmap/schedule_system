"""Local-only recovery when a user has lost their authenticator."""

import argparse
from datetime import datetime, timezone

from . import database, models
from .migrations import require_current
from .security import revoke_user_sessions


def main() -> None:
    parser = argparse.ArgumentParser(description="Отключить 2FA и отозвать сессии пользователя с доступом к серверу")
    parser.add_argument("login")
    parser.add_argument("--confirm", action="store_true", help="подтвердить сброс двухфакторной защиты")
    args = parser.parse_args()
    if not args.confirm:
        parser.error("Для сброса укажите --confirm")
    require_current()
    with database.SessionLocal() as db:
        user = db.query(models.User).filter_by(login=args.login).first()
        if not user:
            raise SystemExit("Пользователь не найден")
        db.query(models.UserMFA).filter_by(user_id=user.id).delete(synchronize_session=False)
        revoke_user_sessions(user.id, db)
        db.add(models.AuditLog(user_id=user.id, action="mfa_reset_local", method="LOCAL", path="reset_mfa",
                               status_code=200, created_at=datetime.now(timezone.utc).replace(tzinfo=None)))
        db.commit()
    print("Двухфакторная защита сброшена; все сессии пользователя отозваны.")


if __name__ == "__main__":
    main()
