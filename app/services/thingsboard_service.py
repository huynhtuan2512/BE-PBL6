"""
app/services/thingsboard_service.py
-------------------------------------
Giao tiếp với ThingsBoard IoT Platform:
- REST API: gửi telemetry vận hành và gửi RPC command xuống robot.
- Dữ liệu cảm biến như pin/vị trí có thể do ESP32/Raspberry Pi tự đẩy qua MQTT.
"""

import asyncio
import logging

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)
_telemetry_tasks: set[asyncio.Task] = set()


async def push_robot_telemetry(payload: dict) -> None:
    """Send robot telemetry without allowing ThingsBoard failures to affect BE flows."""
    device_token = settings.THINGSBOARD_DEVICE_TOKEN
    if not device_token:
        return

    clean_payload = {key: value for key, value in payload.items() if value is not None}
    if not clean_payload:
        return

    base_url = settings.THINGSBOARD_REST_URL.rstrip("/")
    url = f"{base_url}/api/v1/{device_token}/telemetry"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(url, json=clean_payload)
            response.raise_for_status()
    except Exception as exc:
        logger.warning(
            "Không thể gửi telemetry robot tới ThingsBoard (%s)",
            type(exc).__name__,
        )


def schedule_robot_telemetry(payload: dict) -> None:
    if not settings.THINGSBOARD_DEVICE_TOKEN or not payload:
        return

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    task = asyncio.create_task(push_robot_telemetry(dict(payload)))
    _telemetry_tasks.add(task)
    task.add_done_callback(_telemetry_tasks.discard)


class ThingsBoardService:
    """Client mỏng để gọi REST API của ThingsBoard."""

    def __init__(self):
        self.base_url = settings.THINGSBOARD_REST_URL.rstrip("/")
        self._jwt_token: str | None = None

    async def _login(self) -> str:
        """Đăng nhập lấy JWT token của ThingsBoard (khác hoàn toàn JWT nội bộ của app)."""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.base_url}/api/auth/login",
                json={
                    "username": settings.THINGSBOARD_USERNAME,
                    "password": settings.THINGSBOARD_PASSWORD,
                },
                timeout=10,
            )
            resp.raise_for_status()
            self._jwt_token = resp.json()["token"]
            return self._jwt_token

    async def send_rpc_command(self, device_id: str, method: str, params: dict) -> dict:
        """
        Gửi lệnh điều khiển từ Backend xuống thiết bị thông qua ThingsBoard Server-Side RPC.
        Ví dụ: method="emergencyStop", params={} để dừng khẩn cấp robot từ xa qua Dashboard Admin.
        """
        if self._jwt_token is None:
            await self._login()

        headers = {"X-Authorization": f"Bearer {self._jwt_token}"}
        payload = {"method": method, "params": params, "timeout": 5000}

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.base_url}/api/rpc/oneway/{device_id}",
                json=payload,
                headers=headers,
                timeout=10,
            )
            # Nếu token hết hạn, đăng nhập lại 1 lần rồi thử lại
            if resp.status_code == 401:
                await self._login()
                headers = {"X-Authorization": f"Bearer {self._jwt_token}"}
                resp = await client.post(
                    f"{self.base_url}/api/rpc/oneway/{device_id}", json=payload, headers=headers, timeout=10
                )

            resp.raise_for_status()
            return {"status": "sent", "method": method}


# Instance dùng chung (stateless-ish, chỉ cache JWT token của ThingsBoard)
thingsboard_service = ThingsBoardService()
