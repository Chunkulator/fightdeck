from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import get_current_user, require_user
from app.core.database import get_db
from app.core.templating import templates
from app.models import Arena, Entry, Event, Match, MatchParticipant, Robot, Stage, User, WeightClass
from app.services import match_state

router = APIRouter(prefix="/admin")


@router.get("")
async def pick_event(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Event).order_by(Event.start_date))
    events = result.scalars().all()
    return templates.TemplateResponse(request, "admin_pick_event.html", {"user": user, "events": events})


@router.get("/{event_id}")
async def dashboard(
    request: Request, event_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    event = await db.get(Event, event_id)
    arenas_result = await db.execute(select(Arena).where(Arena.event_id == event_id).order_by(Arena.name))
    arenas = arenas_result.scalars().all()

    queues = {}
    for arena in arenas:
        m_result = await db.execute(
            select(Match)
            .where(Match.arena_id == arena.id, Match.state != "complete")
            .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
            .order_by(Match.queue_position)
        )
        queues[arena.id] = m_result.scalars().all()

    wc_result = await db.execute(
        select(WeightClass)
        .where(WeightClass.event_id == event_id)
        .options(selectinload(WeightClass.entries).selectinload(Entry.robot))
    )
    weight_classes = wc_result.scalars().all()

    return templates.TemplateResponse(request, "admin_dashboard.html",
        {
            "request": request,
            "user": user,
            "event": event,
            "arenas": arenas,
            "queues": queues,
            "weight_classes": weight_classes,
        },
    )


@router.post("/{event_id}/match/{match_id}/move")
async def move_match(
    event_id: str,
    match_id: str,
    direction: str = Form(...),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    match = await db.get(Match, match_id)
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == match.arena_id, Match.state != "complete")
        .order_by(Match.queue_position)
    )
    queue = result.scalars().all()
    idx = next(i for i, m in enumerate(queue) if m.id == match.id)
    swap_idx = idx - 1 if direction == "up" else idx + 1
    if 0 <= swap_idx < len(queue):
        other = queue[swap_idx]
        match.queue_position, other.queue_position = other.queue_position, match.queue_position
        await db.commit()
    return RedirectResponse(url=f"/admin/{event_id}", status_code=303)


@router.post("/{event_id}/entry/{entry_id}/status")
async def set_entry_status(
    event_id: str,
    entry_id: str,
    status: str = Form(...),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    entry = await db.get(Entry, entry_id)
    entry.status = status
    await db.commit()
    return RedirectResponse(url=f"/admin/{event_id}", status_code=303)
