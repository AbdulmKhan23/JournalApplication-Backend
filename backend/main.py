from datetime import date

from fastapi import FastAPI, HTTPException, Query
import os

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database import Base, engine, get_db
from backend.user import User

from fastapi import HTTPException
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from pydantic import BaseModel

from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models import JournalRequest, JournalResponse
from backend.services import GeminiUnavailable
from backend.services import analyze_journal, TokenLimitExceeded
from fastapi import FastAPI, HTTPException, Request
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from backend.models import DailyQuoteResponse
from backend.services import get_daily_quote
from backend.models import (
    ReflectQuestionRequest,
    ReflectQuestionResponse,
)
from backend.services import generate_reflection_question
from backend.database import get_db

from backend.auth_security import (
    create_session,
    revoke_session,
    rotate_refresh_token,
)

class GoogleTokenRequest(BaseModel):
    id_token: str

class RefreshTokenRequest(BaseModel):
    refresh_token: str


class SessionResponse(BaseModel):
    name: str
    email: str
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class AuthenticatedUser(BaseModel):
    name: str
    email: str

Base.metadata.create_all(bind=engine)

limiter = Limiter(key_func=get_remote_address)



app = FastAPI(
    title="AI Journal API"
)

app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    _rate_limit_exceeded_handler,
)

@app.get("/")
@limiter.limit("30/minute")
def home(request: Request):
    return {
        "message": "AI Journal API is running."
    }

@app.get("/daily-quote", response_model=DailyQuoteResponse)
@limiter.limit("30/minute")
def daily_quote(
    request: Request,
    day: date = Query(alias="date"),
):
    try:
        return get_daily_quote(day.isoformat())
    except GeminiUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Today's quote is temporarily unavailable.",
            headers={"Retry-After": "30"},
        ) from exc

@app.post(
    "/reflect-question",
    response_model=ReflectQuestionResponse
)
@limiter.limit("10/minute")
def reflect_question(
    request: Request,
    payload: ReflectQuestionRequest,
):
    try:
        result = generate_reflection_question(
            payload.excluded_questions
        )

        return ReflectQuestionResponse(
            question=result["question"]
        )

    except GeminiUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="A unique reflection question is temporarily unavailable.",
            headers={"Retry-After": "30"},
        ) from exc

@app.post("/analyze", response_model=JournalResponse)
@limiter.limit("5/minute")
def analyze(request: Request, journal: JournalRequest):

    if len(journal.entry.strip()) == 0:
        raise HTTPException(
            status_code=400,
            detail="Journal entry cannot be empty."
        )

    if len(journal.entry.strip()) < 5:
        raise HTTPException(
            status_code=400,
            detail="Journal entry is too short."
        )

    try:

        result = analyze_journal(journal.entry)

        return JournalResponse(
            mood=result.get("mood", ""),
            supportive_message=result.get( "supportive_message",""),
            suggestions=result.get("suggestions",[])
        )

    except TokenLimitExceeded as exc:
        raise HTTPException(
            status_code=413,
            detail=str(exc),
        ) from exc

    except GeminiUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="AI analysis is temporarily unavailable. Please try again later.",
            headers={"Retry-After": "30"},
        ) from exc
    except Exception as e:
        raise HTTPException(
             status_code=500,
             detail=str(e)
            )


@app.get("/database-health")
def database_health(
    db: Session = Depends(get_db),
):
    database_name = db.execute(
        text("SELECT current_database()")
    ).scalar_one()

    return {
        "status": "connected",
        "database": database_name,
    }


@app.post("/auth/google", response_model=SessionResponse)
def authenticate_with_google(
    request_body: GoogleTokenRequest,
    db: Session = Depends(get_db),
):
    web_client_id = os.getenv("GOOGLE_WEB_CLIENT_ID")

    if not web_client_id:
        raise HTTPException(
            status_code=500,
            detail="GOOGLE_WEB_CLIENT_ID is not configured",
        )

    try:
        token_information = id_token.verify_oauth2_token(
            request_body.id_token,
            google_requests.Request(),
            web_client_id,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=401,
            detail="Invalid Google ID token",
        ) from error

    if not token_information.get("email_verified"):
        raise HTTPException(
            status_code=401,
            detail="Google email is not verified",
        )

    google_sub = token_information["sub"]
    email = token_information.get("email")
    name = token_information.get("name", "Google User")

    if not email:
        raise HTTPException(
            status_code=400,
            detail="Google account did not provide an email",
        )

    user = db.get(User, google_sub)

    if user is None:
        user = User(
            google_sub=google_sub,
            email=email,
            name=name,
        )
        db.add(user)
    else:
        user.email = email
        user.name = name

    db.commit()
    db.refresh(user)

    access_token, refresh_token = create_session(
        db=db,
        google_sub=user.google_sub,
    )

    return SessionResponse(
        name=user.name,
        email=user.email,
        access_token=access_token,
        refresh_token=refresh_token,
    )


@app.post("/auth/refresh", response_model=SessionResponse)
def refresh_session(
    request_body: RefreshTokenRequest,
    db: Session = Depends(get_db),
):
    google_sub, access_token, refresh_token = rotate_refresh_token(
        db=db,
        refresh_token=request_body.refresh_token,
    )

    user = db.get(User, google_sub)

    if user is None:
        raise HTTPException(
            status_code=401,
            detail="User no longer exists",
        )

    return SessionResponse(
        name=user.name,
        email=user.email,
        access_token=access_token,
        refresh_token=refresh_token,
    )


@app.post("/auth/logout", status_code=204)
def logout(
    request_body: RefreshTokenRequest,
    db: Session = Depends(get_db),
):
    revoke_session(
        db=db,
        refresh_token=request_body.refresh_token,
    )