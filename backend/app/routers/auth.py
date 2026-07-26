from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.templating import templates
from app.models import User

router = APIRouter()


@router.get("/login")
async def login_page(request: Request, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).order_by(User.display_name))
    users = result.scalars().all()
    return templates.TemplateResponse(request, "login.html", {"users": users})


@router.post("/dev-login/{user_id}")
async def dev_login(user_id: str, db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if user:
        user.last_login_at = datetime.utcnow()
        await db.commit()
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie("fd_dev_session", user_id, httponly=True, max_age=60 * 60 * 24 * 30)
    return resp


@router.get("/logout")
async def logout():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie("fd_dev_session")
    return resp


@router.get("/")
async def home(request: Request, user: User | None = Depends(get_current_user)):
    if user is None:
        return RedirectResponse(url="/login")
    return RedirectResponse(url="/events")
