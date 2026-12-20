from pathlib import Path


BASE_DIR = Path(__file__).resolve().parents[2]
UPLOADS_DIR = BASE_DIR / "uploads"
DISH_IMAGES_DIR = UPLOADS_DIR / "dishes"

# Ảnh admin upload để train món mới (phục vụ tĩnh qua /uploads/training/...)
TRAINING_IMAGES_DIR = UPLOADS_DIR / "training"
# Gói model .zip đã "train" xong (dựng lại được từ BASE_MODEL_DIR nếu mất)
MODEL_BUNDLES_DIR = UPLOADS_DIR / "models"
# Model giả lập = đúng model đang chạy trên Pi (commit cùng repo để Render có sẵn)
BASE_MODEL_DIR = BASE_DIR / "ml_assets" / "base_model"
