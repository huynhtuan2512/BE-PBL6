from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TrainingJobResponse(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    job_id: str
    dish_label: str
    dish_id: int | None = None
    image_count: int
    images: list[str] = Field(default_factory=list)
    status: str
    epochs: int
    current_epoch: int = 0
    progress: float = 0.0                  # 0..100
    eta_seconds: int | None = None
    train_started_at: datetime | None = None
    train_finished_at: datetime | None = None
    metrics: dict | None = None
    model_version: str | None = None
    model_size_bytes: int | None = None
    model_sha256: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    latest_deployment: "OtaDeploymentResponse | None" = None


class OtaDeployRequest(BaseModel):
    robot_id: str = Field(min_length=1, max_length=50)


class OtaDeploymentResponse(BaseModel):
    deployment_id: str
    job_id: str
    version: str
    robot_id: str
    status: str
    message: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None


class RobotModelInfo(BaseModel):
    robot_id: str
    online: bool = False
    current_version: str | None = None       # bản OTA gần nhất cài thành công
    installed_at: datetime | None = None
    active_deployment: OtaDeploymentResponse | None = None


# ---- Pi ----
OtaReportStatus = Literal["WAITING_IDLE", "DOWNLOADING", "INSTALLING", "DONE", "FAILED"]


class OtaStatusReport(BaseModel):
    status: OtaReportStatus
    message: str | None = Field(default=None, max_length=2000)


TrainingJobResponse.model_rebuild()
