"""
app/api/v1/endpoints/orders.py
---------------------------------
Tạo đơn hàng, cập nhật trạng thái đơn hàng (STAFF/ADMIN thao tác).
"""

from fastapi import APIRouter, Depends, Query
from decimal import Decimal

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.exceptions import AppException
from app.core.security import require_roles
from app.models.billing import Invoice
from app.models.order import Order, OrderDetail, OrderStatus
from app.models.robot_ws import RobotTask
from app.models.table import Table, TableStatus
from app.schemas.common import SuccessResponse
from app.schemas.order import (
    OrderCreate,
    OrderDetailServedUpdate,
    OrderResponse,
    OrderStatusUpdate,
)
from app.services.order_service import OrderService

router = APIRouter(prefix="/orders", tags=["Orders - Đơn hàng"])
public_router = APIRouter(prefix="/public/orders", tags=["Public orders - Tra cứu đơn"])
staff_router = APIRouter(prefix="/staff/orders", tags=["Staff - Đơn hàng"])

staff_or_admin = Depends(require_roles("ADMIN", "STAFF"))


async def cancel_order_detail(
    db: AsyncSession,
    detail_id: str,
    table_id: int | None = None,
) -> Order:
    detail = (
        await db.execute(
            select(OrderDetail).where(OrderDetail.detail_id == detail_id).with_for_update()
        )
    ).scalar_one_or_none()
    if detail is None:
        raise AppException(404, "Không tìm thấy món trong đơn hàng")

    order = (
        await db.execute(
            select(Order).where(Order.order_id == detail.order_id).with_for_update()
        )
    ).scalar_one_or_none()
    if order is None:
        raise AppException(404, "Không tìm thấy đơn hàng")
    if table_id is not None and order.table_id != table_id:
        raise AppException(403, "Món không thuộc bàn này")
    if order.order_status in (OrderStatus.DELIVERING, OrderStatus.COMPLETED, OrderStatus.CANCELLED):
        raise AppException(409, "Không thể hủy món sau khi đơn đã sẵn sàng thanh toán")

    invoice = (
        await db.execute(select(Invoice.invoice_id).where(Invoice.order_id == order.order_id).limit(1))
    ).scalar_one_or_none()
    if invoice is not None:
        raise AppException(409, "Không thể hủy món của đơn đã tạo hóa đơn")
    if detail.served_status is True or (detail.served_quantity or 0) > 0:
        raise AppException(409, "Không thể hủy món đã giao hoặc đang giao")

    task = (
        await db.execute(
            select(RobotTask)
            .where(RobotTask.detail_id == detail.detail_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if task is not None and task.task_status in ("DELIVERING", "DELIVERED"):
        raise AppException(409, "Không thể hủy món đang giao hoặc đã giao")
    if task is not None:
        task.task_status = "FAILED"
        task.detail_id = None
        task.order_id = None
        task.table_number = None

    await db.delete(detail)
    await db.flush()

    remaining = (
        await db.execute(
            select(OrderDetail)
            .where(OrderDetail.order_id == order.order_id)
            .order_by(OrderDetail.detail_id)
        )
    ).scalars().all()
    if not remaining:
        order.order_status = OrderStatus.CANCELLED
        order.total_amount = Decimal("0")
        table = (
            await db.execute(select(Table).where(Table.table_id == order.table_id).with_for_update())
        ).scalar_one_or_none()
        if table is not None:
            active_order = (
                await db.execute(
                    select(Order.order_id)
                    .where(
                        Order.table_id == table.table_id,
                        Order.order_id != order.order_id,
                        Order.order_status.notin_((OrderStatus.COMPLETED, OrderStatus.CANCELLED)),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if active_order is None:
                table.status = TableStatus.EMPTY
    else:
        order.total_amount = sum(
            (Decimal(str(item.price_at_time)) * (item.quantity or 1) for item in remaining),
            Decimal("0"),
        )
        if (
            all(item.served_status is True for item in remaining)
            and order.order_status in (
                OrderStatus.PENDING,
                OrderStatus.PREPARING,
                OrderStatus.PROCESSING,
            )
        ):
            order.order_status = OrderStatus.DELIVERING

    await db.commit()
    return (
        await db.execute(
            select(Order)
            .options(selectinload(Order.order_details))
            .where(Order.order_id == order.order_id)
        )
    ).scalar_one()


@router.post("", response_model=SuccessResponse[OrderResponse])
async def create_order(payload: OrderCreate, db: AsyncSession = Depends(get_db)):
    service = OrderService(db)
    order = await service.create_order(payload)
    return SuccessResponse(data=OrderResponse.model_validate(order), message="Tạo đơn hàng thành công")


@router.get("", response_model=SuccessResponse[list[OrderResponse]], dependencies=[staff_or_admin])
async def list_orders(
    status: str | None = None,
    search: str | None = Query(None, min_length=1, max_length=100),
    db: AsyncSession = Depends(get_db),
):
    query = select(Order).options(selectinload(Order.order_details)).order_by(Order.order_id.desc())
    if status:
        try:
            query = query.where(Order.order_status == OrderStatus(status))
        except ValueError as exc:
            raise AppException(400, f"Trạng thái không hợp lệ: {status}") from exc
    if search:
        term = f"%{search.strip()}%"
        query = query.join(Table, Table.table_id == Order.table_id).where(
            Order.order_id.ilike(term)
            | cast(Order.table_id, String).ilike(term)
            | cast(Table.table_number, String).ilike(term)
        )
    orders = (await db.execute(query)).scalars().unique().all()
    return SuccessResponse(data=[OrderResponse.model_validate(order) for order in orders])


@router.get("/{order_id}", response_model=SuccessResponse[OrderResponse])
async def get_order(order_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Order).options(selectinload(Order.order_details)).where(Order.order_id == order_id)
    )
    order = result.scalar_one_or_none()
    if order is None:
        raise AppException(status_code=404, message="Không tìm thấy đơn hàng")
    return SuccessResponse(data=OrderResponse.model_validate(order))


@public_router.get(
    "",
    response_model=SuccessResponse[list[OrderResponse]],
    summary="Lấy các đơn đang hoạt động tại bàn cho giao diện khách hàng",
)
async def get_customer_active_orders(
    table_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.order_details))
        .where(
            Order.table_id == table_id,
            Order.order_status.notin_((OrderStatus.COMPLETED, OrderStatus.CANCELLED)),
        )
        .order_by(Order.created_at.desc(), Order.order_id.desc())
    )
    orders = result.scalars().unique().all()
    for order in orders:
        tasks = (
            await db.execute(
                select(RobotTask.detail_id, RobotTask.task_status)
                .where(RobotTask.order_id == order.order_id)
            )
        ).all()
        task_status_by_detail = {
            detail_id: task_status
            for detail_id, task_status in tasks
        }
        for detail in order.order_details:
            detail_status = task_status_by_detail.get(detail.detail_id)
            detail.cancellable = (
                detail.served_status is not True
                and (detail.served_quantity or 0) == 0
                and detail_status not in ("DELIVERING", "DELIVERED")
            )
    return SuccessResponse(
        data=[OrderResponse.model_validate(order) for order in orders]
    )


@public_router.get(
    "/{order_id}",
    response_model=SuccessResponse[OrderResponse],
    summary="Tra cứu đơn hàng theo mã đơn và mã bàn",
)
async def get_customer_order(
    order_id: str,
    table_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.order_details))
        .where(Order.order_id == order_id, Order.table_id == table_id)
    )
    order = result.scalar_one_or_none()
    if order is None:
        raise AppException(404, "Không tìm thấy đơn hàng tại bàn này")
    tasks = (
        await db.execute(
            select(RobotTask.detail_id, RobotTask.task_status)
            .where(RobotTask.order_id == order.order_id)
        )
    ).all()
    task_status_by_detail = {
        detail_id: task_status
        for detail_id, task_status in tasks
    }
    for detail in order.order_details:
        detail_status = task_status_by_detail.get(detail.detail_id)
        detail.cancellable = (
            detail.served_status is not True
            and (detail.served_quantity or 0) == 0
            and detail_status not in ("DELIVERING", "DELIVERED")
        )
    return SuccessResponse(data=OrderResponse.model_validate(order))


@public_router.delete(
    "/details/{detail_id}",
    response_model=SuccessResponse[OrderResponse],
    summary="Khách hủy món chưa giao trong đơn của bàn",
)
async def cancel_customer_order_detail(
    detail_id: str,
    table_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
):
    order = await cancel_order_detail(db, detail_id, table_id)
    message = (
        "Đơn đã hủy vì tất cả món đã được hủy"
        if order.order_status == OrderStatus.CANCELLED
        else "Đã hủy món chưa giao"
    )
    return SuccessResponse(
        data=OrderResponse.model_validate(order),
        message=message,
    )


@staff_router.patch("/{order_id}/status", response_model=SuccessResponse[OrderResponse], dependencies=[staff_or_admin])
async def update_order_status(order_id: str, payload: OrderStatusUpdate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Order).where(Order.order_id == order_id).with_for_update()
    )
    order = result.scalar_one_or_none()
    if order is None:
        raise AppException(status_code=404, message="Không tìm thấy đơn hàng")

    previous_status = order.order_status
    next_status = OrderStatus(payload.order_status)
    try:
        current_status = OrderStatus(order.order_status)
    except (TypeError, ValueError) as exc:
        raise AppException(409, "Đơn hàng đang có trạng thái không hợp lệ") from exc
    allowed_transitions = {
        OrderStatus.PENDING: {OrderStatus.PROCESSING, OrderStatus.CANCELLED},
        OrderStatus.PROCESSING: {OrderStatus.DELIVERING, OrderStatus.CANCELLED},
        OrderStatus.DELIVERING: set(),
        OrderStatus.COMPLETED: set(),
        OrderStatus.CANCELLED: set(),
    }
    if next_status not in allowed_transitions[current_status]:
        raise AppException(
            409,
            f"Không thể chuyển trạng thái đơn từ {order.order_status} sang {next_status}",
        )
    if next_status == OrderStatus.DELIVERING:
        unserved = await db.execute(
            select(OrderDetail.detail_id)
            .where(
                OrderDetail.order_id == order.order_id,
                OrderDetail.served_status.is_not(True),
            )
            .limit(1)
            .with_for_update()
        )
        if unserved.scalar_one_or_none() is not None:
            raise AppException(409, "Chỉ chuyển sang đang giao khi tất cả món đã được phục vụ")
    if next_status == OrderStatus.CANCELLED:
        invoice = await db.execute(
            select(Invoice.invoice_id).where(Invoice.order_id == order.order_id).limit(1)
        )
        if invoice.scalar_one_or_none() is not None:
            raise AppException(409, "Không thể hủy đơn đã có hóa đơn")
        served = await db.execute(
            select(OrderDetail.detail_id)
            .where(OrderDetail.order_id == order.order_id, OrderDetail.served_status.is_(True))
            .limit(1)
        )
        if served.scalar_one_or_none() is not None:
            raise AppException(409, "Không thể hủy đơn đã phục vụ món")

    order.order_status = next_status
    if next_status == OrderStatus.CANCELLED:
        active_orders = await db.execute(
            select(Order.order_id)
            .where(
                Order.table_id == order.table_id,
                Order.order_id != order.order_id,
                Order.order_status.notin_((OrderStatus.COMPLETED, OrderStatus.CANCELLED)),
            )
            .limit(1)
        )
        if active_orders.scalar_one_or_none() is None:
            table = (
                await db.execute(select(Table).where(Table.table_id == order.table_id))
            ).scalar_one_or_none()
            if table is not None and table.status == TableStatus.OCCUPIED:
                table.status = TableStatus.EMPTY

    await db.commit()
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.order_details))
        .where(Order.order_id == order_id)
    )
    order = result.scalar_one()
    return SuccessResponse(
        data=OrderResponse.model_validate(order),
        message=f"Cập nhật trạng thái đơn hàng từ {previous_status} sang {order.order_status} thành công",
    )


@staff_router.patch(
    "/details/{detail_id}/served",
    response_model=SuccessResponse[OrderResponse],
    dependencies=[staff_or_admin],
)
async def update_order_detail_served(
    detail_id: str,
    payload: OrderDetailServedUpdate,
    db: AsyncSession = Depends(get_db),
):
    detail_result = await db.execute(
        select(OrderDetail).where(OrderDetail.detail_id == detail_id)
    )
    detail = detail_result.scalar_one_or_none()
    if detail is None:
        raise AppException(404, "Không tìm thấy món trong đơn hàng")

    order = (
        await db.execute(
            select(Order).where(Order.order_id == detail.order_id).with_for_update()
        )
    ).scalar_one_or_none()
    if order is None:
        raise AppException(404, "Không tìm thấy đơn hàng")
    if order.order_status != OrderStatus.PROCESSING:
        raise AppException(409, "Chỉ cập nhật món đã phục vụ khi đơn đang chế biến")

    detail.served_status = payload.served_status
    if payload.served_status:
        detail.served_quantity = detail.quantity if detail.quantity is not None else 1
    else:
        detail.served_quantity = 0
    if payload.served_status:
        unserved = await db.execute(
            select(OrderDetail.detail_id)
            .where(
                OrderDetail.order_id == order.order_id,
                OrderDetail.detail_id != detail.detail_id,
                OrderDetail.served_status.is_not(True),
            )
            .limit(1)
            .with_for_update()
        )
        if unserved.scalar_one_or_none() is None:
            order.order_status = OrderStatus.DELIVERING

    await db.commit()
    updated_order = (
        await db.execute(
            select(Order)
            .options(selectinload(Order.order_details))
            .where(Order.order_id == order.order_id)
        )
    ).scalar_one()
    message = (
        "Đã phục vụ món; đơn đã sẵn sàng thanh toán"
        if order.order_status == OrderStatus.DELIVERING
        else "Đã cập nhật trạng thái phục vụ món"
    )
    return SuccessResponse(data=OrderResponse.model_validate(updated_order), message=message)


@staff_router.delete(
    "/details/{detail_id}",
    response_model=SuccessResponse[OrderResponse],
    dependencies=[staff_or_admin],
)
async def cancel_staff_order_detail(
    detail_id: str,
    db: AsyncSession = Depends(get_db),
):
    order = await cancel_order_detail(db, detail_id)
    message = (
        "Đơn đã hủy vì tất cả món đã được hủy"
        if order.order_status == OrderStatus.CANCELLED
        else "Đã hủy món chưa giao"
    )
    return SuccessResponse(
        data=OrderResponse.model_validate(order),
        message=message,
    )
