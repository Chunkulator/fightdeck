"""Robot eligibility - has this robot passed weigh-in and every safety inspection item for its
weight class? Missing weigh-in/inspection rows count as not-yet-checked (ineligible), not
implicitly compliant - a robot that's never been scrutineered can't fight. This is read-only,
unlike the scrutineering page's own inline version of this check, which also creates
placeholder "pending"/"not_checked" rows on first view - this doesn't create anything, it just
checks whatever's already there, since it's used to gate starting a match, not to render a
checklist.
"""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import InspectionItemDefinition, RobotEventInspectionStatus, RobotEventWeighIn, Stage


async def get_weight_class_id_for_stage(db: AsyncSession, stage_id: str) -> str:
    result = await db.execute(select(Stage.weight_class_id).where(Stage.id == stage_id))
    return result.scalar_one()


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
