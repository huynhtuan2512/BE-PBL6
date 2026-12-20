"""
Bảng cho chức năng OTA model nhận diện món:
- model_training_jobs : một lần admin upload ảnh món mới + train (giả lập)
- model_versions      : gói model sinh ra sau khi train xong
- ota_deployments     : một lần đẩy model xuống một robot (Pi tự hỏi qua HTTP)

Không dùng bảng robot_commands vì cột command/command_status ở DB là ENUM cố định.
Các bảng này được tạo tự động lúc backend khởi động (xem app/main.py).
"""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, func
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

_LongText = Text().with_variant(LONGTEXT(), "mysql", "mariadb")


class ModelTrainingJob(Base):
    __tablename__ = "model_training_jobs"

    job_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    dish_label: Mapped[str] = mapped_column(String(100), nullable=False)
    dish_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    images_json: Mapped[str | None] = mapped_column(_LongText, nullable=True)
    # UPLOADED -> TRAINING -> TRAINED | FAILED
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="UPLOADED")
    epochs: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    train_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    train_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    train_finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    metrics_json: Mapped[str | None] = mapped_column(_LongText, nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class ModelVersion(Base):
    __tablename__ = "model_versions"

    version: Mapped[str] = mapped_column(String(50), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    built_at: Mapped[str] = mapped_column(String(40), nullable=False)   # ghi trong manifest
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())


class OtaDeployment(Base):
    __tablename__ = "ota_deployments"

    deployment_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(50), nullable=False)
    robot_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # PENDING -> WAITING_IDLE -> DOWNLOADING -> INSTALLING -> DONE | FAILED ; CANCELLED khi có lệnh mới hơn
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
