import asyncio
import base64
import binascii
import json
import uuid
from datetime import datetime

from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.dish import Dish
from app.models.order import Order, OrderDetail
from app.models.robot_ws import (
    RobotBestImage,
    RobotCommand,
    RobotDeliveryState,
    RobotDetection,
    RobotEvent,
    RobotTask,
)
from app.models.table import Table
from app.schemas.robot_ws import (
    AckPayload,
    BestImagePayload,
    CurrentTaskPayload,
    DetectionPayload,
    EventPayload,
    StatusPayload,
)
from app.services.thingsboard_service import schedule_robot_telemetry

ACTIVE_ORDER_STATUSES = ("PENDING", "PREPARING", "PROCESSING")


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


async def delivery_destination(db: AsyncSession, task: RobotTask | None) -> dict:
    if task is None or task.detail_id is None:
        return {"has_task": False, "table_number": None, "order_id": None}
    detail = (
        await db.execute(
            select(OrderDetail).where(OrderDetail.detail_id == task.detail_id)
        )
    ).scalar_one_or_none()
    if detail is None:
        return {"has_task": False, "table_number": None, "order_id": None}
    quantity = int(detail.quantity if detail.quantity is not None else 1)
    served_quantity = max(int(detail.served_quantity or 0), 0)
    return {
        "has_task": True,
        "task_id": task.task_id,
        "detail_id": task.detail_id,
        "dish_id": task.dish_id,
        "table_number": int(task.table_number) if task.table_number is not None else None,
        "order_id": task.order_id,
        "quantity": quantity,
        "served_quantity": served_quantity,
        "remaining_quantity": max(quantity - served_quantity, 0),
    }


def _task_telemetry(robot_id: str, task: RobotTask) -> dict:
    return {
        "robot_id": robot_id,
        "task_id": task.task_id,
        "dish_id": task.dish_id,
        "table_number": task.table_number,
        "task_status": task.task_status,
    }


async def _dish_exists(db: AsyncSession, dish_id: int) -> bool:
    return (await db.execute(select(exists().where(Dish.dish_id == dish_id)))).scalar()


async def _candidate_for_dish(db: AsyncSession, dish_id: int):
    task_for_detail = exists().where(RobotTask.detail_id == OrderDetail.detail_id)
    result = await db.execute(
        select(OrderDetail.detail_id, Order.order_id, Table.table_number)
        .join(Order, Order.order_id == OrderDetail.order_id)
        .join(Table, Table.table_id == Order.table_id)
        .where(
            OrderDetail.dish_id == dish_id,
            OrderDetail.served_status.is_(False),
            Order.order_status.in_(ACTIVE_ORDER_STATUSES),
            ~task_for_detail,
        )
        .order_by(Order.created_at.asc(), Table.table_number.asc(), OrderDetail.detail_id.asc())
        .with_for_update()
        .limit(1)
    )
    return result.first()


async def _assign(db: AsyncSession, task: RobotTask) -> None:
    if task.detail_id is not None or task.dish_id is None:
        return
    for _ in range(3):
        candidate = await _candidate_for_dish(db, task.dish_id)
        if candidate is None:
            return
        try:
            async with db.begin_nested():
                task.detail_id = candidate.detail_id
                task.order_id = candidate.order_id
                task.table_number = candidate.table_number
                task.task_status = "WAITING_FOR_DISH"
                await db.flush()
            return
        except IntegrityError:
            await db.refresh(task)
            continue


async def _get_or_create_task(
    db: AsyncSession, robot_id: str, task_id: int, dish_id: int | None = None
) -> RobotTask:
    task = (
        await db.execute(
            select(RobotTask).where(
                RobotTask.robot_id == robot_id, RobotTask.task_id == task_id
            )
        )
    ).scalar_one_or_none()
    if task is None:
        task = RobotTask(robot_id=robot_id, task_id=task_id, dish_id=dish_id)
        db.add(task)
        await db.flush()
    return task


async def receive_detections(db: AsyncSession, robot_id: str, data: dict) -> dict:
    body = DetectionPayload.model_validate(data)
    if not await _dish_exists(db, body.dish_id):
        raise ValueError("Không tìm thấy món")

    db.add(
        RobotDetection(
            detection_id=str(uuid.uuid4()),
            robot_id=robot_id,
            task_id=body.task_id,
            dish_id=body.dish_id,
        )
    )
    task = await _get_or_create_task(db, robot_id, body.task_id, body.dish_id)
    if task.dish_id != body.dish_id and task.task_status == "WAITING_FOR_DISH":
        task.dish_id = body.dish_id
        task.detail_id = None
        task.order_id = None
        task.table_number = None
    if task.detail_id is None:
        task.dish_id = body.dish_id
        await _assign(db, task)
    await db.commit()
    schedule_robot_telemetry(_task_telemetry(robot_id, task))
    return {
        "ok": True,
        **await delivery_destination(
            db, None if task.task_status == "DELIVERED" else task
        ),
    }


async def get_current_task(db: AsyncSession, robot_id: str, data: dict) -> dict:
    body = CurrentTaskPayload.model_validate(data)
    task = (
        await db.execute(
            select(RobotTask).where(
                RobotTask.robot_id == robot_id, RobotTask.task_id == body.task_id
            )
        )
    ).scalar_one_or_none()
    if task is not None and task.task_status == "DELIVERED":
        schedule_robot_telemetry(_task_telemetry(robot_id, task))
        return await delivery_destination(db, None)
    if task is not None and task.detail_id is not None and task.task_status != "FAILED":
        schedule_robot_telemetry(_task_telemetry(robot_id, task))
        return await delivery_destination(db, task)

    dish_id = body.dish_id
    if dish_id is None:
        detection = (
            await db.execute(
                select(RobotDetection.dish_id)
                .where(
                    RobotDetection.robot_id == robot_id,
                    RobotDetection.task_id == body.task_id,
                )
                .order_by(RobotDetection.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        dish_id = detection
    if dish_id is None:
        return await delivery_destination(db, None)
    if not await _dish_exists(db, dish_id):
        raise ValueError("Không tìm thấy món")
    task = task or await _get_or_create_task(db, robot_id, body.task_id, dish_id)
    if task.detail_id is None:
        task.dish_id = dish_id
        await _assign(db, task)
        await db.commit()
    schedule_robot_telemetry(_task_telemetry(robot_id, task))
    if task.task_status == "DELIVERED":
        return await delivery_destination(db, None)
    return await delivery_destination(db, task)


async def upload_best_image(db: AsyncSession, robot_id: str, data: dict) -> dict:
    body = BestImagePayload.model_validate(data)
    if not body.content_type.startswith("image/"):
        raise ValueError("Chỉ chấp nhận file ảnh")
    try:
        raw = await asyncio.to_thread(base64.b64decode, body.image_base64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("image_base64 không hợp lệ") from exc
    if not raw:
        raise ValueError("Ảnh rỗng")
    if len(raw) > settings.ROBOT_MAX_IMAGE_BYTES:
        raise ValueError(f"Ảnh vượt quá {settings.ROBOT_MAX_IMAGE_BYTES // (1024 * 1024)} MB")

    task = (
        await db.execute(
            select(RobotTask).where(
                RobotTask.robot_id == robot_id, RobotTask.task_id == body.task_id
            )
        )
    ).scalar_one_or_none()
    dish_id = body.dish_id if body.dish_id is not None else (task.dish_id if task else None)
    if dish_id is not None and not await _dish_exists(db, dish_id):
        raise ValueError("Không tìm thấy món")

    image_id = f"IMAGE_{uuid.uuid4().hex[:12].upper()}"
    stmt = mysql_insert(RobotBestImage).values(
        image_id=image_id,
        robot_id=robot_id,
        task_id=body.task_id,
        dish_id=dish_id,
        mime_type=body.content_type,
        image_data=raw,
        updated_at=func.now(),
    )
    await db.execute(
        stmt.on_duplicate_key_update(
            image_id=stmt.inserted.image_id,
            dish_id=stmt.inserted.dish_id,
            mime_type=stmt.inserted.mime_type,
            image_data=stmt.inserted.image_data,
            updated_at=func.now(),
        )
    )
    await db.commit()
    return {"ok": True, "saved": True, "image_id": image_id}


async def receive_event(db: AsyncSession, robot_id: str, data: dict) -> dict:
    body = EventPayload.model_validate(data)
    db.add(
        RobotEvent(
            event_id=str(uuid.uuid4()),
            robot_id=robot_id,
            event_type=body.event_type,
            severity=body.severity,
            message=body.message,
        )
    )
    await db.commit()
    schedule_robot_telemetry(
        {
            "robot_id": robot_id,
            "event_type": body.event_type,
            "severity": body.severity,
            "message": body.message,
        }
    )
    return {"ok": True}


async def receive_status(db: AsyncSession, robot_id: str, data: dict) -> dict:
    body = StatusPayload.model_validate(data)
    task = None
    detail = None
    order = None

    if body.detail_id is not None:
        task = (
            await db.execute(
                select(RobotTask)
                .where(
                    RobotTask.robot_id == robot_id,
                    RobotTask.detail_id == body.detail_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if task is None or task.detail_id is None:
            raise ValueError("Không tìm thấy nhiệm vụ giao món")
    elif body.delivery_status in {"DELIVERING", "DELIVERED"}:
        if body.task_id is None or body.order_id is None or body.dish_id is None:
            raise ValueError("Cần detail_id hoặc đủ order_id, task_id và dish_id")
        task = (
            await db.execute(
                select(RobotTask)
                .where(
                    RobotTask.robot_id == robot_id,
                    RobotTask.task_id == body.task_id,
                    RobotTask.order_id == body.order_id,
                    RobotTask.dish_id == body.dish_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if task is None or task.detail_id is None:
            raise ValueError("Không tìm thấy nhiệm vụ giao món")

    if task is not None:
        detail = (
            await db.execute(
                select(OrderDetail)
                .where(
                    OrderDetail.detail_id == task.detail_id,
                    OrderDetail.order_id == task.order_id,
                    OrderDetail.dish_id == task.dish_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if detail is None:
            raise ValueError("Không tìm thấy món trong nhiệm vụ giao hàng")
        order = (
            await db.execute(
                select(Order).where(Order.order_id == task.order_id).with_for_update()
            )
        ).scalar_one_or_none()
        if order is None:
            raise ValueError("Không tìm thấy đơn hàng")

        if body.order_id is not None and body.order_id != task.order_id:
            raise ValueError("order_id không khớp nhiệm vụ giao hàng")
        if body.task_id is not None and body.task_id != task.task_id:
            raise ValueError("task_id không khớp nhiệm vụ giao hàng")
        if body.dish_id is not None and body.dish_id != task.dish_id:
            raise ValueError("dish_id không khớp nhiệm vụ giao hàng")

    if body.delivery_status == "NOT_DELIVERED":
        if task is not None:
            if task.task_status not in ("WAITING_FOR_DISH", "DELIVERING"):
                raise ValueError("Task không thể chuyển sang trạng thái chưa giao")
            failed_order_id = task.order_id
            failed_table_number = task.table_number
            task.task_status = "FAILED"
            task.detail_id = None
            task.order_id = None
            task.table_number = None
    elif body.delivery_status == "WAITING_FOR_DISH":
        if task is None:
            raise ValueError("Cần detail_id cho trạng thái giao món")
        task.task_status = "WAITING_FOR_DISH"
    elif body.delivery_status in {"DELIVERING", "DELIVERED"}:
        if task is None or detail is None or order is None:
            raise ValueError("Không tìm thấy nhiệm vụ giao món")
        if task.task_status == "FAILED":
            raise ValueError("Nhiệm vụ giao món đã thất bại")
        quantity = int(detail.quantity if detail.quantity is not None else 1)
        if quantity < 1:
            raise ValueError("Số lượng món trong đơn không hợp lệ")
        current_served_quantity = max(int(detail.served_quantity or 0), 0)
        if body.delivery_status == "DELIVERED":
            served_quantity = quantity if body.served_quantity is None else body.served_quantity
        else:
            served_quantity = current_served_quantity if body.served_quantity is None else body.served_quantity
        if served_quantity > quantity:
            raise ValueError("Số lượng đã phục vụ vượt quá số lượng đặt")
        served_quantity = max(current_served_quantity, served_quantity)
        detail.served_quantity = served_quantity
        detail.served_status = served_quantity >= quantity
        task.task_status = "DELIVERED" if detail.served_status else "DELIVERING"

        if detail.served_status:
            await db.flush()
            unserved = await db.execute(
                select(exists().where(
                    OrderDetail.order_id == order.order_id,
                    OrderDetail.served_status.is_not(True),
                ))
            )
            if not unserved.scalar() and order.order_status in ("PENDING", "PREPARING", "PROCESSING"):
                order.order_status = "DELIVERING"

    if body.delivery_status == "NOT_DELIVERED" and task is not None:
        resolved_order_id = failed_order_id
        resolved_table_number = failed_table_number
    else:
        resolved_order_id = task.order_id if task is not None else body.order_id
        resolved_table_number = task.table_number if task is not None else body.table_number
    stmt = mysql_insert(RobotDeliveryState).values(
        robot_id=robot_id,
        delivery_status=body.delivery_status,
        table_number=resolved_table_number,
        order_id=resolved_order_id,
        obstacle_detected=body.obstacle_detected,
        updated_at=func.now(),
    )
    await db.execute(
        stmt.on_duplicate_key_update(
            delivery_status=stmt.inserted.delivery_status,
            table_number=stmt.inserted.table_number,
            order_id=stmt.inserted.order_id,
            obstacle_detected=stmt.inserted.obstacle_detected,
            updated_at=stmt.inserted.updated_at,
        )
    )

    await db.commit()
    schedule_robot_telemetry(
        {
            "robot_id": robot_id,
            "delivery_status": body.delivery_status,
            "obstacle_detected": body.obstacle_detected,
            "table_number": resolved_table_number,
            "order_id": resolved_order_id,
            "task_id": task.task_id if task is not None else body.task_id,
            "dish_id": task.dish_id if task is not None else body.dish_id,
            "served_quantity": detail.served_quantity if detail is not None else body.served_quantity,
        }
    )
    response = {
        "ok": True,
        "robot_id": robot_id,
        "status": body.delivery_status,
        "detail_id": body.detail_id or (task.detail_id if task is not None else None),
    }
    if task is not None and detail is not None:
        quantity = int(detail.quantity if detail.quantity is not None else 1)
        served_quantity = max(int(detail.served_quantity or 0), 0)
        response.update(
            {
                "task_id": task.task_id,
                "task_status": task.task_status,
                "served_quantity": served_quantity,
                "quantity": quantity,
                "remaining_quantity": max(quantity - served_quantity, 0),
            }
        )
    return response


async def get_pending_commands(db: AsyncSession, robot_id: str) -> list[dict]:
    rows = (
        await db.execute(
            select(RobotCommand)
            .where(
                RobotCommand.robot_id == robot_id,
                RobotCommand.command_status == "PENDING",
            )
            .order_by(RobotCommand.created_at.asc())
            .limit(20)
        )
    ).scalars().all()
    commands = []
    for row in rows:
        try:
            payload = json.loads(row.payload_json or "{}")
        except (TypeError, json.JSONDecodeError):
            payload = {}
        commands.append(
            {"command_id": row.command_id, "command": row.command, "payload": payload}
        )
    return commands


async def acknowledge_command(db: AsyncSession, robot_id: str, data: dict) -> dict:
    body = AckPayload.model_validate(data)
    command = (
        await db.execute(
            select(RobotCommand).where(
                RobotCommand.command_id == body.command_id,
                RobotCommand.robot_id == robot_id,
            )
        )
    ).scalar_one_or_none()
    if command is None:
        raise ValueError("Không tìm thấy lệnh")
    command.command_status = body.status
    command.completed_at = datetime.now()
    if command.command == "RESET_STATUS" and body.status == "DONE":
        state = mysql_insert(RobotDeliveryState).values(
            robot_id=robot_id,
            delivery_status="NOT_DELIVERED",
            table_number=None,
            order_id=None,
            obstacle_detected=False,
            updated_at=func.now(),
        )
        await db.execute(
            state.on_duplicate_key_update(
                delivery_status="NOT_DELIVERED",
                table_number=None,
                order_id=None,
                obstacle_detected=False,
                updated_at=func.now(),
            )
        )
        await db.execute(
            update(RobotTask)
            .where(
                RobotTask.robot_id == robot_id,
                RobotTask.task_status.in_(("WAITING_FOR_DISH", "DELIVERING")),
            )
            .values(task_status="FAILED", detail_id=None, order_id=None, table_number=None)
        )
    await db.commit()
    telemetry_data = {
        "robot_id": robot_id,
        "command": command.command,
        "command_status": command.command_status,
    }
    if command.command == "RESET_STATUS" and body.status == "DONE":
        telemetry_data["delivery_status"] = "NOT_DELIVERED"
        telemetry_data["obstacle_detected"] = False
    schedule_robot_telemetry(telemetry_data)
    return {"ok": True}


async def create_command(
    db: AsyncSession, robot_id: str, command: str, payload: dict
) -> RobotCommand:
    command_row = RobotCommand(
        command_id=str(uuid.uuid4()),
        robot_id=robot_id,
        command=command,
        payload_json=_dumps(payload),
        command_status="PENDING",
    )
    db.add(command_row)
    await db.commit()
    schedule_robot_telemetry(
        {
            "robot_id": robot_id,
            "command": command_row.command,
            "command_status": command_row.command_status,
        }
    )
    return command_row


async def dispatch_action(db: AsyncSession, robot_id: str, action: str, data: dict) -> dict:
    handlers = {
        "send_detections": receive_detections,
        "get_current_task": get_current_task,
        "upload_best_image": upload_best_image,
        "send_event": receive_event,
        "send_status": receive_status,
        "get_commands": lambda session, device, payload: get_pending_commands(session, device),
        "acknowledge_command": acknowledge_command,
    }
    handler = handlers.get(action)
    if handler is None:
        raise ValueError(f"Action không được hỗ trợ: {action}")
    result = await handler(db, robot_id, data)
    return {"commands": result} if action == "get_commands" else result
