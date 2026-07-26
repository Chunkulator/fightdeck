from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import get_current_user, require_user
from app.core.database import get_db
from app.core.templating import templates
from app.models import Arena, Match, MatchParticipant, Robot, User
from app.services import match_state

router = APIRouter(prefix="/judge")


async def _current_match_for_arena(db: AsyncSession, arena_id: str) -> Match | None:
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.state != "complete")
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position)
    )
    return result.scalars().first()


@router.get("")
async def judge_arena_picker(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Arena).where(Arena.status == "active").order_by(Arena.name))
    arenas = result.scalars().all()
    return templates.TemplateResponse(request, "judge_pick_arena.html", {"user": user, "arenas": arenas})


@router.get("/{arena_id}")
async def judge_console(
    request: Request, arena_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    arena = await db.get(Arena, arena_id)
    match = await _current_match_for_arena(db, arena_id)
    clock = match_state.current_clock_seconds(match) if match else None
    return templates.TemplateResponse(request, "judge_console.html",
        {"user": user, "arena": arena, "match": match, "clock": clock},
    )


@router.post("/{arena_id}/start")
async def action_start(arena_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    match = await _current_match_for_arena(db, arena_id)
    if match:
        await match_state.start_timer(db, match, user.id)
    return RedirectResponse(url=f"/judge/{arena_id}", status_code=303)


@router.post("/{arena_id}/pause")
async def action_pause(
    arena_id: str, reason: str = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    match = await _current_match_for_arena(db, arena_id)
    if match:
        await match_state.pause_timer(db, match, reason, user.id)
    return RedirectResponse(url=f"/judge/{arena_id}", status_code=303)


@router.post("/{arena_id}/resume")
async def action_resume(arena_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    match = await _current_match_for_arena(db, arena_id)
    if match:
        await match_state.resume_timer(db, match, user.id)
    return RedirectResponse(url=f"/judge/{arena_id}", status_code=303)


@router.post("/{arena_id}/countdown")
async def action_countdown(
    arena_id: str, kind: str = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    match = await _current_match_for_arena(db, arena_id)
    if match:
        await match_state.start_countdown(db, match, kind, user.id)
    return RedirectResponse(url=f"/judge/{arena_id}", status_code=303)


@router.post("/{arena_id}/declare")
async def action_declare(
    arena_id: str,
    condition: str = Form(...),
    robot_id: str | None = Form(default=None),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    match = await _current_match_for_arena(db, arena_id)
    if match:
        await match_state.declare_end_condition(db, match, condition, robot_id, user.id)
    return RedirectResponse(url=f"/judge/{arena_id}", status_code=303)


@router.post("/{arena_id}/time-expire")
async def action_time_expire(arena_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    match = await _current_match_for_arena(db, arena_id)
    if match:
        await match_state.time_expire(db, match, user.id)
    return RedirectResponse(url=f"/judge/{arena_id}", status_code=303)


@router.post("/{arena_id}/decision")
async def action_decision(
    arena_id: str,
    winner_robot_id: str | None = Form(default=None),
    tie: str | None = Form(default=None),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    match = await _current_match_for_arena(db, arena_id)
    if match:
        await match_state.submit_informal_decision(db, match, winner_robot_id, tie == "1", user.id)
    return RedirectResponse(url=f"/judge/{arena_id}", status_code=303)
