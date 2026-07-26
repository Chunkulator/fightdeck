from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.templating import templates
from app.models import Arena, Event, Match, MatchParticipant, Stage, WeightClass

router = APIRouter(prefix="/audience")


@router.get("")
async def pick_event(request: Request, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Event).order_by(Event.start_date))
    events = result.scalars().all()
    return templates.TemplateResponse(request, "audience_pick_event.html", {"events": events, "user": None})


@router.get("/{event_id}")
async def public_view(request: Request, event_id: str, db: AsyncSession = Depends(get_db)):
    event = await db.get(Event, event_id)
    arenas_result = await db.execute(select(Arena).where(Arena.event_id == event_id).order_by(Arena.name))
    arenas = arenas_result.scalars().all()

    live = {}
    for arena in arenas:
        m_result = await db.execute(
            select(Match)
            .where(Match.arena_id == arena.id, Match.state != "complete")
            .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
            .order_by(Match.queue_position)
            .limit(4)
        )
        live[arena.id] = m_result.scalars().all()

    wc_result = await db.execute(select(WeightClass).where(WeightClass.event_id == event_id))
    weight_classes = wc_result.scalars().all()

    standings = {}
    for wc in weight_classes:
        s_result = await db.execute(
            select(Match)
            .join(Stage, Stage.id == Match.stage_id)
            .where(Match.state == "complete", Stage.weight_class_id == wc.id)
            .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        )
        standings[wc.id] = s_result.scalars().unique().all()

    return templates.TemplateResponse(request, "audience_view.html",
        {
            "request": request,
            "user": None,
            "event": event,
            "arenas": arenas,
            "live": live,
            "weight_classes": weight_classes,
            "standings": standings,
        },
    )
