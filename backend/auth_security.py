import hashlib
import hmac
import os
import secrets

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.user import AuthSession


ACCESS_TOKEN_LIFETIME = timedelta(minutes=15)
REFRESH_TOKEN_LIFETIME = timedelta(days=30)

JWT_SECRET = os.environ["JWT_SECRET"]
JWT_ALGORITHM = "HS256"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _create_access_token(
    google_sub: str,
    session_id: UUID,
) -> str:
    now = _now()

    return jwt.encode(
        {
            "sub": google_sub,
            "sid": str(session_id),
            "type": "access",
            "iat": now,
            "exp": now + ACCESS_TOKEN_LIFETIME,
        },
        JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )


def _create_refresh_token(
    session_id: UUID,
) -> tuple[str, str]:
    secret = secrets.token_urlsafe(48)
    token = f"{session_id}.{secret}"

    return token, _hash_token(secret)


def create_session(
    db: Session,
    google_sub: str,
) -> tuple[str, str]:
    session_id = uuid4()
    refresh_token, refresh_hash = _create_refresh_token(session_id)

    session = AuthSession(
        session_id=session_id,
        user_google_sub=google_sub,
        refresh_token_hash=refresh_hash,
        previous_refresh_token_hash=None,
        expires_at=_now() + REFRESH_TOKEN_LIFETIME,
        revoked_at=None,
        created_at=_now(),
    )

    db.add(session)
    db.commit()

    access_token = _create_access_token(
        google_sub=google_sub,
        session_id=session_id,
    )

    return access_token, refresh_token


def rotate_refresh_token(
    db: Session,
    refresh_token: str,
) -> tuple[str, str, str]:
    try:
        session_id_text, secret = refresh_token.split(".", maxsplit=1)
        session_id = UUID(session_id_text)
    except (ValueError, TypeError) as error:
        raise HTTPException(
            status_code=401,
            detail="Invalid refresh token",
        ) from error

    session = db.scalar(
        select(AuthSession)
        .where(AuthSession.session_id == session_id)
        .with_for_update()
    )

    if (
        session is None
        or session.revoked_at is not None
        or session.expires_at <= _now()
    ):
        raise HTTPException(
            status_code=401,
            detail="Session has expired",
        )

    supplied_hash = _hash_token(secret)

    if (
        session.previous_refresh_token_hash is not None
        and hmac.compare_digest(
            supplied_hash,
            session.previous_refresh_token_hash,
        )
    ):
        session.revoked_at = _now()
        db.commit()

        raise HTTPException(
            status_code=401,
            detail="Refresh token reuse detected",
        )

    if not hmac.compare_digest(
        supplied_hash,
        session.refresh_token_hash,
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid refresh token",
        )

    new_refresh_token, new_refresh_hash = _create_refresh_token(
        session.session_id
    )

    session.previous_refresh_token_hash = session.refresh_token_hash
    session.refresh_token_hash = new_refresh_hash

    db.commit()

    access_token = _create_access_token(
        google_sub=session.user_google_sub,
        session_id=session.session_id,
    )

    return (
        session.user_google_sub,
        access_token,
        new_refresh_token,
    )


def revoke_session(
    db: Session,
    refresh_token: str,
) -> None:
    try:
        session_id_text, _ = refresh_token.split(".", maxsplit=1)
        session_id = UUID(session_id_text)
    except (ValueError, TypeError):
        return

    session = db.get(AuthSession, session_id)

    if session is not None:
        session.revoked_at = _now()
        db.commit()