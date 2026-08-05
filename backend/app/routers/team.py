"""Team landing page: manage robots, enter events. Each team has a unique URL."""
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import require_user
from app.core.database import get_db
from app.core.ids import generate_unique_short_id
from app.core.storage import InvalidImageUpload, delete_image_upload, save_image_upload
from app.core.templating import templates
from app.models import Entry, Robot, Team, TeamMember, User, WeightClass

router = APIRouter(prefix="/team")


@router.get("")
async def my_teams(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Team).join(TeamMember, TeamMember.team_id == Team.id).where(TeamMember.user_id == user.id))
    teams = result.scalars().all()
    return templates.TemplateResponse(request, "teams_list.html", {"user": user, "teams": teams})


@router.get("/{team_id}")
async def team_landing(request: Request, team_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    team = await db.get(Team, team_id)
    robots_result = await db.execute(select(Robot).where(Robot.team_id == team_id))
    robots = robots_result.scalars().all()

    entries_by_robot = {}
    for robot in robots:
        e_result = await db.execute(select(Entry).where(Entry.robot_id == robot.id).options(selectinload(Entry.weight_class)))
        entries_by_robot[robot.id] = e_result.scalars().all()

    wc_result = await db.execute(select(WeightClass).options(selectinload(WeightClass.event)))
    weight_classes = wc_result.scalars().all()

    return templates.TemplateResponse(
        request,
        "team_landing.html",
        {"user": user, "team": team, "robots": robots, "entries_by_robot": entries_by_robot, "weight_classes": weight_classes},
    )


@router.post("/{team_id}/logo")
async def upload_team_logo(
    team_id: str, logo: UploadFile = File(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    team = await db.get(Team, team_id)
    try:
        url = await save_image_upload(logo, "teams")
    except InvalidImageUpload:
        return RedirectResponse(url=f"/team/{team_id}?error=bad_upload", status_code=303)
    delete_image_upload(team.logo_url)
    team.logo_url = url
    await db.commit()
    return RedirectResponse(url=f"/team/{team_id}", status_code=303)


@router.post("/{team_id}/robots")
async def add_robot(
    team_id: str,
    name: str = Form(...),
    weight_class_label: str = Form(...),
    locomotion_type: str = Form("wheeled"),
    description: str = Form(""),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    db.add(
        Robot(
            id=await generate_unique_short_id(db, Robot), team_id=team_id, name=name, weight_class_label=weight_class_label,
            locomotion_type=locomotion_type, description=description,
        )
    )
    await db.commit()
    return RedirectResponse(url=f"/team/{team_id}", status_code=303)


@router.post("/{team_id}/robots/{robot_id}/edit")
async def edit_robot(
    team_id: str,
    robot_id: str,
    name: str = Form(...),
    weight_class_label: str = Form(...),
    locomotion_type: str = Form("wheeled"),
    description: str = Form(""),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    robot = await db.get(Robot, robot_id)
    robot.name = name
    robot.weight_class_label = weight_class_label
    robot.locomotion_type = locomotion_type
    robot.description = description
    await db.commit()
    return RedirectResponse(url=f"/team/{team_id}", status_code=303)


@router.post("/{team_id}/robots/{robot_id}/photo")
async def upload_robot_photo(
    team_id: str, robot_id: str, photo: UploadFile = File(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    robot = await db.get(Robot, robot_id)
    try:
        url = await save_image_upload(photo, "robots")
    except InvalidImageUpload:
        return RedirectResponse(url=f"/team/{team_id}?error=bad_upload", status_code=303)
    delete_image_upload(robot.photo_url)
    robot.photo_url = url
    await db.commit()
    return RedirectResponse(url=f"/team/{team_id}", status_code=303)


@router.post("/{team_id}/robots/{robot_id}/delete")
async def delete_robot(team_id: str, robot_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    robot = await db.get(Robot, robot_id)
    if robot:
        await db.delete(robot)
        await db.commit()
    return RedirectResponse(url=f"/team/{team_id}", status_code=303)


@router.post("/{team_id}/robots/{robot_id}/enter")
async def enter_event(
    team_id: str, robot_id: str, weight_class_id: str = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    try:
        db.add(Entry(id=await generate_unique_short_id(db, Entry), robot_id=robot_id, weight_class_id=weight_class_id, status="waitlisted"))
        await db.commit()
    except IntegrityError:
        await db.rollback()  # already entered - fine, no-op
    return RedirectResponse(url=f"/team/{team_id}", status_code=303)
