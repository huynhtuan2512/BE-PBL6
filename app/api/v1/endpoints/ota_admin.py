"""Admin: upload ảnh món mới, train (giả lập) và OTA model xuống robot."""

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_roles
from app.schemas.common import SuccessResponse
from app.schemas.ota import (
    OtaDeployRequest,
    OtaDeploymentResponse,
    RobotModelInfo,
    TrainingJobResponse,
)
from app.services import ota_service as svc

router = APIRouter(prefix="/admin/ota", tags=["Admin - OTA model nhận diện"])

admin_only = require_roles("ADMIN")


@router.get("/robots", response_model=SuccessResponse[list[RobotModelInfo]])
async def list_robot_models(db: AsyncSession = Depends(get_db), _user=Depends(admin_only)):
    return SuccessResponse(data=await svc.robots_model_info(db))


@router.get("/training-jobs", response_model=SuccessResponse[list[TrainingJobResponse]])
async def list_training_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _user=Depends(admin_only),
):
    return SuccessResponse(data=await svc.list_jobs(db, limit))


@router.post("/training-jobs", response_model=SuccessResponse[TrainingJobResponse], status_code=201)
async def create_training_job(
    dish_label: str = Form(...),
    dish_id: int | None = Form(default=None),
    files: list[UploadFile] = File(...),
    db: AsyncSession = Depends(get_db),
    user=Depends(admin_only),
):
    job = await svc.create_job(db, dish_label, dish_id, files, user.user_id)
    return SuccessResponse(data=job, message=f"Đã upload {job.image_count} ảnh")


@router.get("/training-jobs/{job_id}", response_model=SuccessResponse[TrainingJobResponse])
async def get_training_job(job_id: str, db: AsyncSession = Depends(get_db), _user=Depends(admin_only)):
    return SuccessResponse(data=await svc.get_job(db, job_id))


@router.post("/training-jobs/{job_id}/train", response_model=SuccessResponse[TrainingJobResponse])
async def train(job_id: str, db: AsyncSession = Depends(get_db), user=Depends(admin_only)):
    job = await svc.start_training(db, job_id, user.user_id)
    return SuccessResponse(data=job, message="Đã bắt đầu train")


@router.post("/training-jobs/{job_id}/deploy", response_model=SuccessResponse[OtaDeploymentResponse])
async def deploy(
    job_id: str,
    payload: OtaDeployRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(admin_only),
):
    deployment = await svc.deploy(db, job_id, payload.robot_id, user.user_id)
    return SuccessResponse(
        data=deployment,
        message=f"Đã tạo lệnh OTA {deployment.version} cho robot {deployment.robot_id}. "
                "Robot sẽ cập nhật khi đang rảnh ở bếp.",
    )


@router.get("/deployments/{deployment_id}", response_model=SuccessResponse[OtaDeploymentResponse])
async def get_deployment(deployment_id: str, db: AsyncSession = Depends(get_db), _user=Depends(admin_only)):
    return SuccessResponse(data=await svc.get_deployment(db, deployment_id))
