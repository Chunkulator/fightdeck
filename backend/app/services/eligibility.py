"""Robot eligibility - has this robot passed weigh-in and every safety inspection item for its
weight class? Missing weigh-in/inspection rows count as not-yet-checked (ineligible), not
implicitly compliant - a robot that's never been scrutineered can't fight. This is read-only,
unlike the scrutineering page's own inline version of this check, which also creates
placeholder "pending"/"not_checked" rows on first view - this doesn't create anything, it just
checks whatever's already there, since it's used to gate starting a match, not to render a
checklist.
"""
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Entry, InspectionItemDefinition, RobotEventInspectionStatus, RobotEventWeighIn, Stage


async def get_weight_class_id_for_stage(db: AsyncSession, stage_id: str) -> str:
    result = await db.execute(select(Stage.weight_class_id).where(Stage.id == stage_id))
    return result.scalar_one()


async def get_ineligible_robot_ids_for_weight_class(db: AsyncSession, weight_class_id: str) -> set[str]:
    """Batch version of is_robot_eligible - every entrant's eligibility in one weight class,
    computed in a handful of queries instead of one robot at a time. For pages that need to
    show eligibility across many matches at once (the referee queue view)."""
    entries_result = await db.execute(select(Entry.robot_id).where(Entry.weight_class_id == weight_class_id))
    robot_ids = {row[0] for row in entries_result.all()}
    if not robot_ids:
        return set()

    compliant_result = await db.execute(
        select(RobotEventWeighIn.robot_id).where(
            RobotEventWeighIn.weight_class_id == weight_class_id,
            RobotEventWeighIn.status == "compliant",
            RobotEventWeighIn.robot_id.in_(robot_ids),
        )
    )
    compliant_robot_ids = {row[0] for row in compliant_result.all()}
    ineligible = robot_ids - compliant_robot_ids

    item_ids_result = await db.execute(
        select(InspectionItemDefinition.id).where(InspectionItemDefinition.weight_class_id == weight_class_id)
    )
    item_ids = [row[0] for row in item_ids_result.all()]
    if item_ids and compliant_robot_ids:
        passed_counts_result = await db.execute(
            select(RobotEventInspectionStatus.robot_id, func.count())
            .where(
                RobotEventInspectionStatus.robot_id.in_(compliant_robot_ids),
                RobotEventInspectionStatus.item_id.in_(item_ids),
                RobotEventInspectionStatus.status == "passed",
            )
            .group_by(RobotEventInspectionStatus.robot_id)
        )
        passed_counts = dict(passed_counts_result.all())
        for robot_id in compliant_robot_ids:
            if passed_counts.get(robot_id, 0) < len(item_ids):
                ineligible.add(robot_id)
    return ineligible


async def is_robot_eligible(db: AsyncSession, robot_id: str, weight_class_id: str) -> bool:
    weighin_result = await db.execute(
        select(RobotEventWeighIn.status).where(
            RobotEventWeighIn.robot_id == robot_id, RobotEventWeighIn.weight_class_id == weight_class_id
        )
    )
    if weighin_result.scalar_one_or_none() != "compliant":
        return False

    items_result = await db.execute(
        select(InspectionItemDefinition.id).where(InspectionItemDefinition.weight_class_id == weight_class_id)
    )
    item_ids = [row[0] for row in items_result.all()]
    if not item_ids:
        return True

    statuses_result = await db.execute(
        select(RobotEventInspectionStatus.item_id, RobotEventInspectionStatus.status).where(
            RobotEventInspectionStatus.robot_id == robot_id, RobotEventInspectionStatus.item_id.in_(item_ids)
        )
    )
    passed_item_ids = {item_id for item_id, status in statuses_result.all() if status == "passed"}
    return all(item_id in passed_item_ids for item_id in item_ids)
