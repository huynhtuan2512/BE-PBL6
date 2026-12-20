"""
OTA model nhận diện món (train giả lập).

Luồng:
1. Admin upload ảnh món mới  -> create_job()      (status UPLOADED, ảnh lưu uploads/training/{job_id}/)
2. Admin bấm Train           -> start_training()  (status TRAINING, ghi giờ bắt đầu + kết quả giả lập)
3. FE hỏi lại tiến độ        -> get_job()         tiến độ tính theo thời gian đã trôi qua, KHÔNG cần
   tác vụ nền (Render khởi động lại giữa chừng vẫn đúng). Hết thời gian -> _finalize(): đóng gói
   model giả lập (= model đang chạy trên Pi, ml_assets/base_model) thành .zip, status TRAINED.
4. Admin bấm Xác thực OTA    -> deploy()          tạo ota_deployments PENDING cho robot.
5. Pi (ota_agent) hỏi        -> pending_for_robot(), tải download, báo tiến độ qua report().

Gói .zip dựng tất định (ZIP_STORED, ngày giờ cố định) nên mất file trên ổ (Render) thì dựng lại
được y hệt, sha256 không đổi.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import random
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.storage import BASE_MODEL_DIR, MODEL_BUNDLES_DIR, TRAINING_IMAGES_DIR
from app.models.billing import AuditLog
from app.models.dish import Dish
from app.models.ota import ModelTrainingJob, ModelVersion, OtaDeployment
from app.models.robot_ws import RobotDeliveryState
from app.schemas.ota import (
    OtaDeploymentResponse,
    OtaStatusReport,
    RobotModelInfo,
    TrainingJobResponse,
)

MODEL_FILE = "MobileNetV3-Small_best.onnx"
MODEL_DATA_FILE = "MobileNetV3-Small_best.onnx.data"
CLASSES_FILE = "class_names.json"
BUNDLE_FILES = (MODEL_FILE, MODEL_DATA_FILE, CLASSES_FILE)

ACTIVE_DEPLOY_STATUSES = ("PENDING", "WAITING_IDLE", "DOWNLOADING", "INSTALLING")
FINAL_DEPLOY_STATUSES = ("DONE", "FAILED", "CANCELLED")
ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_ZIP_DATE = (2020, 1, 1, 0, 0, 0)

# robot_id -> time.monotonic() lần cuối Pi hỏi OTA (Pi dùng HTTP nên không có trong WS manager)
_last_seen: dict[str, float] = {}
ONLINE_WINDOW_SECONDS = 30.0


def _now() -> datetime:
    """Giờ UTC không kèm múi giờ (FE coi chuỗi ngày giờ không có múi là UTC)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _audit(db: AsyncSession, user_id: str | None, action: str, table: str, description: str) -> None:
    db.add(
        AuditLog(
            log_id=f"LOG_{uuid.uuid4().hex[:12].upper()}",
            user_id=user_id,
            action=action,
            table_name=table,
            description=description,
        )
    )


# ============================================================== Ảnh + job
async def create_job(
    db: AsyncSession,
    dish_label: str,
    dish_id: int | None,
    files: list[UploadFile],
    user_id: str | None,
) -> TrainingJobResponse:
    dish_label = (dish_label or "").strip()
    if not dish_label or len(dish_label) > 100:
        raise AppException(400, "Tên món cần train phải có 1-100 ký tự")
    if dish_id is not None:
        exists = (await db.execute(select(Dish.dish_id).where(Dish.dish_id == dish_id))).scalar_one_or_none()
        if exists is None:
            raise AppException(404, "Không tìm thấy món trong thực đơn")
    if len(files) < settings.OTA_MIN_IMAGES:
        raise AppException(400, f"Cần ít nhất {settings.OTA_MIN_IMAGES} ảnh để train")
    if len(files) > settings.OTA_MAX_IMAGES:
        raise AppException(400, f"Tối đa {settings.OTA_MAX_IMAGES} ảnh mỗi lần train")

    job_id = f"TRAIN_{uuid.uuid4().hex[:10].upper()}"
    job_dir = TRAINING_IMAGES_DIR / job_id
    blobs: list[tuple[str, bytes]] = []
    for index, file in enumerate(files):
        ext = Path(file.filename or "").suffix.lower()
        if not (file.content_type or "").startswith("image/") or ext not in ALLOWED_IMAGE_EXT:
            raise AppException(400, f"File '{file.filename}' không phải ảnh JPG/PNG/WEBP/BMP")
        content = await file.read()
        if not content:
            raise AppException(400, f"File '{file.filename}' rỗng")
        if len(content) > settings.OTA_MAX_IMAGE_BYTES:
            raise AppException(
                400, f"Ảnh '{file.filename}' vượt quá {settings.OTA_MAX_IMAGE_BYTES // (1024 * 1024)} MB"
            )
        blobs.append((f"{index:03d}_{uuid.uuid4().hex[:8]}{ext}", content))

    def _write() -> None:
        job_dir.mkdir(parents=True, exist_ok=True)
        for name, content in blobs:
            (job_dir / name).write_bytes(content)

    await asyncio.to_thread(_write)
    urls = [f"/uploads/training/{job_id}/{name}" for name, _ in blobs]

    job = ModelTrainingJob(
        job_id=job_id,
        dish_label=dish_label,
        dish_id=dish_id,
        image_count=len(urls),
        images_json=json.dumps(urls),
        status="UPLOADED",
        created_at=_now(),
        epochs=settings.OTA_TRAIN_EPOCHS,
        train_seconds=settings.OTA_TRAIN_SECONDS,
        created_by=user_id,
    )
    db.add(job)
    _audit(db, user_id, "OTA_UPLOAD", "model_training_jobs",
           f"Upload {len(urls)} ảnh món '{dish_label}' ({job_id})")
    await db.commit()
    return await _to_response(db, job)


async def start_training(db: AsyncSession, job_id: str, user_id: str | None) -> TrainingJobResponse:
    job = await _get_job_row(db, job_id, for_update=True)
    if job.status == "TRAINING":
        raise AppException(409, "Job đang train")
    if job.status == "TRAINED":
        raise AppException(409, "Job đã train xong, hãy tạo job mới nếu muốn train lại")
    job.status = "TRAINING"
    job.train_started_at = _now()
    job.train_finished_at = None
    job.error_message = None
    job.epochs = settings.OTA_TRAIN_EPOCHS
    job.train_seconds = settings.OTA_TRAIN_SECONDS
    job.metrics_json = json.dumps(_simulate_metrics(job), ensure_ascii=False)
    _audit(db, user_id, "OTA_TRAIN", "model_training_jobs",
           f"Bắt đầu train món '{job.dish_label}' ({job_id})")
    await db.commit()
    return await _to_response(db, job)


async def get_job(db: AsyncSession, job_id: str) -> TrainingJobResponse:
    job = await _get_job_row(db, job_id)
    job = await _finalize_if_due(db, job)
    return await _to_response(db, job)


async def list_jobs(db: AsyncSession, limit: int = 20) -> list[TrainingJobResponse]:
    rows = (
        await db.execute(
            select(ModelTrainingJob).order_by(ModelTrainingJob.created_at.desc()).limit(limit)
        )
    ).scalars().all()
    result = []
    for job in rows:
        job = await _finalize_if_due(db, job)
        result.append(await _to_response(db, job))
    return result


async def _get_job_row(db: AsyncSession, job_id: str, for_update: bool = False) -> ModelTrainingJob:
    stmt = select(ModelTrainingJob).where(ModelTrainingJob.job_id == job_id)
    if for_update:   # populate_existing: đọc lại giá trị mới nhất thay vì bản cũ trong session
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    job = (await db.execute(stmt)).scalar_one_or_none()
    if job is None:
        raise AppException(404, "Không tìm thấy job train")
    return job


def _elapsed(job: ModelTrainingJob) -> float:
    if job.train_started_at is None:
        return 0.0
    return max((_now() - job.train_started_at).total_seconds(), 0.0)


async def _finalize_if_due(db: AsyncSession, job: ModelTrainingJob) -> ModelTrainingJob:
    if job.status != "TRAINING" or _elapsed(job) < job.train_seconds:
        return job
    job = await _get_job_row(db, job.job_id, for_update=True)   # chống 2 request cùng chốt
    if job.status != "TRAINING":
        await db.commit()
        return job
    try:
        built_at = _now()
        version = f"v{built_at:%Y%m%d-%H%M%S}-{job.job_id[-4:].lower()}"
        bundle = await asyncio.to_thread(_ensure_bundle, version, built_at.isoformat(), job.job_id, job.dish_label)
        db.add(
            ModelVersion(
                version=version,
                job_id=job.job_id,
                file_name=bundle["file_name"],
                sha256=bundle["sha256"],
                size_bytes=bundle["size_bytes"],
                built_at=built_at.isoformat(),
            )
        )
        metrics = json.loads(job.metrics_json or "{}")
        metrics["model_size_bytes"] = bundle["size_bytes"]
        job.metrics_json = json.dumps(metrics, ensure_ascii=False)
        job.model_version = version
        job.status = "TRAINED"
        job.train_finished_at = built_at
    except Exception as exc:     # thiếu model gốc, hết ổ đĩa...
        job.status = "FAILED"
        job.error_message = f"Không đóng gói được model: {exc}"[:2000]
        job.train_finished_at = _now()
    await db.commit()
    return job


async def _to_response(db: AsyncSession, job: ModelTrainingJob) -> TrainingJobResponse:
    metrics = json.loads(job.metrics_json) if job.metrics_json else None
    progress, current_epoch, eta = 0.0, 0, None
    if job.status == "TRAINING":
        elapsed = _elapsed(job)
        ratio = min(elapsed / max(job.train_seconds, 1), 0.99)
        progress = round(ratio * 100, 1)
        current_epoch = min(int(ratio * job.epochs), job.epochs)
        eta = max(int(math.ceil(job.train_seconds - elapsed)), 0)
        if metrics:   # chỉ lộ các epoch đã "chạy xong", chưa có kết quả cuối
            metrics = {
                "history": metrics.get("history", [])[:current_epoch],
                "train_images": metrics.get("train_images"),
                "val_images": metrics.get("val_images"),
            }
    elif job.status == "TRAINED":
        progress, current_epoch = 100.0, job.epochs

    version_row = None
    if job.model_version:
        version_row = await db.get(ModelVersion, job.model_version)

    latest = (
        await db.execute(
            select(OtaDeployment)
            .where(OtaDeployment.job_id == job.job_id)
            # cùng giây: lệnh bị CANCELLED luôn cũ hơn lệnh đã thay nó
            .order_by(OtaDeployment.created_at.desc(), (OtaDeployment.status == "CANCELLED").asc())
            .limit(1)
        )
    ).scalar_one_or_none()

    return TrainingJobResponse(
        job_id=job.job_id,
        dish_label=job.dish_label,
        dish_id=job.dish_id,
        image_count=job.image_count,
        images=json.loads(job.images_json or "[]"),
        status=job.status,
        epochs=job.epochs,
        current_epoch=current_epoch,
        progress=progress,
        eta_seconds=eta,
        train_started_at=job.train_started_at,
        train_finished_at=job.train_finished_at,
        metrics=metrics,
        model_version=job.model_version,
        model_size_bytes=version_row.size_bytes if version_row else None,
        model_sha256=version_row.sha256 if version_row else None,
        error_message=job.error_message,
        created_at=job.created_at,
        latest_deployment=_deployment_response(latest) if latest else None,
    )


# ============================================================== Giả lập kết quả train
def _base_classes() -> list[str]:
    try:
        return json.loads((BASE_MODEL_DIR / CLASSES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _simulate_metrics(job: ModelTrainingJob) -> dict:
    rng = random.Random(f"{job.job_id}:{job.train_started_at}")
    epochs = job.epochs
    n = job.image_count
    val_images = max(1, round(n * 0.2))
    train_images = max(n - val_images, 1)

    final_acc = rng.uniform(0.925, 0.975)
    history = []
    for e in range(1, epochs + 1):
        t = e / epochs
        shape = (1 - math.exp(-4 * t)) / (1 - math.exp(-4))
        val_acc = 0.42 + (final_acc - 0.42) * shape + (rng.uniform(-0.012, 0.012) if e < epochs else 0)
        train_acc = min(val_acc + rng.uniform(0.005, 0.03), 0.995)
        val_loss = 1.85 * math.exp(-3.2 * t) + 0.11 + rng.uniform(-0.02, 0.02)
        train_loss = max(val_loss - rng.uniform(0.01, 0.06), 0.05)
        history.append({
            "epoch": e,
            "train_loss": round(train_loss, 4),
            "val_loss": round(val_loss, 4),
            "train_accuracy": round(train_acc, 4),
            "val_accuracy": round(min(val_acc, 0.995), 4),
        })

    precision = min(final_acc + rng.uniform(-0.015, 0.01), 0.995)
    recall = min(final_acc + rng.uniform(-0.02, 0.008), 0.995)
    f1 = 2 * precision * recall / (precision + recall)
    new_precision = min(final_acc + rng.uniform(-0.04, 0.0), 0.99)
    new_recall = min(final_acc + rng.uniform(-0.05, 0.0), 0.99)
    classes = _base_classes()
    return {
        "simulated": True,
        "base_model": "MobileNetV3-Small",
        "accuracy": round(final_acc, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1_score": round(f1, 4),
        "val_loss": history[-1]["val_loss"],
        "train_images": train_images,
        "val_images": val_images,
        "num_classes": len(classes) or None,
        "inference_ms_on_pi": round(rng.uniform(36, 48), 1),
        "new_class": {
            "label": job.dish_label,
            "precision": round(new_precision, 4),
            "recall": round(new_recall, 4),
            "f1_score": round(2 * new_precision * new_recall / (new_precision + new_recall), 4),
            "val_samples": val_images,
        },
        "history": history,
    }


# ============================================================== Gói model
def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _bundle_bytes(version: str, built_at: str, job_id: str, dish_label: str) -> bytes:
    files = {}
    for name in BUNDLE_FILES:
        path = BASE_MODEL_DIR / name
        if not path.is_file():
            raise FileNotFoundError(f"thiếu {path.name} trong ml_assets/base_model")
        files[name] = {"sha256": _sha256_file(path), "size": path.stat().st_size}
    manifest = {
        "version": version,
        "built_at": built_at,
        "job_id": job_id,
        "dish_label": dish_label,
        "model_file": MODEL_FILE,
        "classes_file": CLASSES_FILE,
        "files": files,
        "simulated": True,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        entries = [("manifest.json", json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"))]
        entries += [(name, (BASE_MODEL_DIR / name).read_bytes()) for name in BUNDLE_FILES]
        for name, data in entries:
            info = zipfile.ZipInfo(name, date_time=_ZIP_DATE)
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)
    return buf.getvalue()


def _ensure_bundle(version: str, built_at: str, job_id: str, dish_label: str) -> dict:
    """Dựng (hoặc dựng lại) model_{version}.zip. Trả file_name, sha256, size_bytes."""
    MODEL_BUNDLES_DIR.mkdir(parents=True, exist_ok=True)
    file_name = f"model_{version}.zip"
    path = MODEL_BUNDLES_DIR / file_name
    if not path.is_file():
        data = _bundle_bytes(version, built_at, job_id, dish_label)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return {"file_name": file_name, "sha256": _sha256_file(path), "size_bytes": path.stat().st_size}


async def bundle_path(db: AsyncSession, version: str) -> tuple[Path, ModelVersion]:
    row = await db.get(ModelVersion, version)
    if row is None:
        raise AppException(404, "Không tìm thấy phiên bản model")
    job = await db.get(ModelTrainingJob, row.job_id)
    info = await asyncio.to_thread(
        _ensure_bundle, row.version, row.built_at, row.job_id, job.dish_label if job else ""
    )
    if info["sha256"] != row.sha256:
        raise AppException(500, "Gói model trên server không khớp sha256 đã lưu")
    return MODEL_BUNDLES_DIR / info["file_name"], row


# ============================================================== Triển khai OTA
def _deployment_response(row: OtaDeployment) -> OtaDeploymentResponse:
    return OtaDeploymentResponse(
        deployment_id=row.deployment_id,
        job_id=row.job_id,
        version=row.version,
        robot_id=row.robot_id,
        status=row.status,
        message=row.message,
        created_at=row.created_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
    )


async def deploy(db: AsyncSession, job_id: str, robot_id: str, user_id: str | None) -> OtaDeploymentResponse:
    job = await _get_job_row(db, job_id)
    job = await _finalize_if_due(db, job)
    if job.status != "TRAINED" or not job.model_version:
        raise AppException(409, "Model chưa train xong, chưa thể OTA")
    robot = await db.get(RobotDeliveryState, robot_id)
    if robot is None:
        raise AppException(404, f"Không tìm thấy robot {robot_id}")

    now = _now()
    active = (
        await db.execute(
            select(OtaDeployment)
            .where(OtaDeployment.robot_id == robot_id, OtaDeployment.status.in_(ACTIVE_DEPLOY_STATUSES))
            .with_for_update()
        )
    ).scalars().all()
    for old in active:      # chỉ giữ một lệnh OTA đang chờ cho mỗi robot
        old.status = "CANCELLED"
        old.message = "Bị thay bằng lệnh OTA mới hơn"
        old.updated_at = now
        old.completed_at = now

    row = OtaDeployment(
        deployment_id=f"OTA_{uuid.uuid4().hex[:10].upper()}",
        job_id=job.job_id,
        version=job.model_version,
        robot_id=robot_id,
        status="PENDING",
        message="Đang chờ robot nhận lệnh",
        created_by=user_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    _audit(db, user_id, "OTA_DEPLOY", "ota_deployments",
           f"OTA model {job.model_version} (món '{job.dish_label}') xuống robot {robot_id}")
    await db.commit()
    return _deployment_response(row)


async def get_deployment(db: AsyncSession, deployment_id: str) -> OtaDeploymentResponse:
    row = await db.get(OtaDeployment, deployment_id)
    if row is None:
        raise AppException(404, "Không tìm thấy lệnh OTA")
    return _deployment_response(row)


async def robots_model_info(db: AsyncSession) -> list[RobotModelInfo]:
    robots = (await db.execute(select(RobotDeliveryState.robot_id).order_by(RobotDeliveryState.robot_id))).scalars().all()
    result = []
    now = time.monotonic()
    for robot_id in robots:
        done = (
            await db.execute(
                select(OtaDeployment)
                .where(OtaDeployment.robot_id == robot_id, OtaDeployment.status == "DONE")
                .order_by(OtaDeployment.completed_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        active = (
            await db.execute(
                select(OtaDeployment)
                .where(OtaDeployment.robot_id == robot_id, OtaDeployment.status.in_(ACTIVE_DEPLOY_STATUSES))
                .order_by(OtaDeployment.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        seen = _last_seen.get(robot_id)
        result.append(
            RobotModelInfo(
                robot_id=robot_id,
                online=seen is not None and now - seen <= ONLINE_WINDOW_SECONDS,
                current_version=done.version if done else None,
                installed_at=done.completed_at if done else None,
                active_deployment=_deployment_response(active) if active else None,
            )
        )
    return result


# ============================================================== Phía Pi
async def pending_for_robot(db: AsyncSession, robot_id: str) -> dict | None:
    _last_seen[robot_id] = time.monotonic()
    row = (
        await db.execute(
            select(OtaDeployment)
            .where(OtaDeployment.robot_id == robot_id, OtaDeployment.status.in_(ACTIVE_DEPLOY_STATUSES))
            .order_by(OtaDeployment.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    version = await db.get(ModelVersion, row.version)
    if version is None:
        return None
    return {
        "deployment_id": row.deployment_id,
        "version": row.version,
        "status": row.status,
        "file_name": version.file_name,
        "sha256": version.sha256,
        "size_bytes": version.size_bytes,
        "download_path": f"/api/v1/robots/{robot_id}/ota/models/{row.version}/download",
    }


async def report(db: AsyncSession, robot_id: str, deployment_id: str, body: OtaStatusReport) -> dict:
    _last_seen[robot_id] = time.monotonic()
    row = (
        await db.execute(
            select(OtaDeployment)
            .where(OtaDeployment.deployment_id == deployment_id, OtaDeployment.robot_id == robot_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise AppException(404, "Không tìm thấy lệnh OTA")

    now = _now()
    if row.status == "CANCELLED" and body.status not in ("DONE", "FAILED"):
        await db.commit()
        return {"ok": True, "cancelled": True, "status": row.status}
    if row.status in ("DONE", "FAILED") and body.status not in ("DONE", "FAILED"):
        await db.commit()
        return {"ok": True, "cancelled": False, "status": row.status}

    row.status = body.status
    row.message = body.message
    row.updated_at = now
    if body.status in ("DONE", "FAILED"):
        row.completed_at = now
        _audit(db, None, "OTA_RESULT", "ota_deployments",
               f"Robot {robot_id} báo OTA {row.version}: {body.status}"
               + (f" - {body.message}" if body.message else ""))
    await db.commit()
    return {"ok": True, "cancelled": False, "status": row.status}
