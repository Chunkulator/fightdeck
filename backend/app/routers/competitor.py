from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import require_user
from app.core.database import get_db
from app.core.templating import templates
from app.models import Entry, Match, MatchParticipant, Robot, Team, User, WeightClass

router = APIRouter(prefix="/competitor")


@router.get("")
async def pick_team(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Team).order_by(Team.name))
    teams = result.scalars().all()
    return templates.TemplateResponse(request, "competitor_pick_team.html", {"user": user, "teams": teams})


@router.get("/{team_id}")
async def team_dashboard(
    request: Request, team_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    team = await db.get(Team, team_id)
    robots_result = await db.execute(select(Robot).where(Robot.team_id == team_id))
    robots = robots_result.scalars().all()

    entries = []
    for robot in robots:
        e_result = await db.execute(
            select(Entry)
            .where(Entry.robot_id == robot.id)
            .options(selectinload(Entry.weight_class))
        )
        for entry in e_result.scalars().all():
            # find robot's upcoming/current match, if any, for queue-position context
            m_result = await db.execute(
                select(Match)
                .join(MatchParticipant, MatchParticipant.match_id == Match.id)
                .where(MatchParticipant.robot_id == robot.id, Match.state != "complete")
                .order_by(Match.queue_position)
            )
            next_match = m_result.scalars().first()
            entries.append({"robot": robot, "entry": entry, "next_match": next_match})

    return templates.TemplateResponse(request, "competitor_dashboard.html",
        {"user": user, "team": team, "entries": entries},
    )


@router.post("/{team_id}/entry/{entry_id}/readiness")
async def set_readiness(
    team_id: str,
    entry_id: str,
    readiness: str = Form(...),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    entry = await db.get(Entry, entry_id)
    entry.readiness_status = readiness
    await db.commit()
    return RedirectResponse(url=f"/competitor/{team_id}", status_code=303)
