"""System utility and privilege check endpoints for WalkSim-iOS."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException

from config import (
    APP_NAME,
    DEFAULT_SPEED_KMH,
    GEO_ACCURACY_MAX_M,
    LOG_DIR,
    MAX_SPEED_KMH,
    MIN_SPEED_KMH,
    RESTORE_CONFIRM_DISTANCE_M,
    WAYPOINT_FAR_START_CONFIRM_M,
    WAYPOINT_PASS_RADIUS_M,
)
from core.walk_engine import load_saved_state
from models.schemas import SystemInfoResponse
from services import privileges

router = APIRouter(prefix="/api/system", tags=["system"])

logger = logging.getLogger("walksim.system")


def _open_native(path: Path) -> None:
    """Open a file or folder with the OS default application."""
    if sys.platform == "win32":
        try:
            import ctypes
            ASFW_ANY = -1
            ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
        except Exception:
            logger.debug("AllowSetForegroundWindow failed", exc_info=True)
        if path.is_dir():
            subprocess.Popen(["explorer.exe", str(path)])
        else:
            os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


@router.get("/info", response_model=SystemInfoResponse)
async def system_info() -> SystemInfoResponse:
    """Return runtime environment info, Windows administrator status, and safety limits."""
    from main import app_state

    return SystemInfoResponse(
        app_name=APP_NAME,
        is_admin=privileges.is_admin(),
        requires_admin=sys.platform == "win32",
        platform=sys.platform,
        host=app_state.server_host,
        port=app_state.server_port,
        max_speed_kmh=MAX_SPEED_KMH,
        min_speed_kmh=MIN_SPEED_KMH,
        default_speed_kmh=DEFAULT_SPEED_KMH,
        restore_confirm_distance_m=RESTORE_CONFIRM_DISTANCE_M,
        geo_accuracy_max_m=GEO_ACCURACY_MAX_M,
        waypoint_pass_radius_m=WAYPOINT_PASS_RADIUS_M,
        waypoint_far_start_confirm_m=WAYPOINT_FAR_START_CONFIRM_M,
    )


@router.get("/saved-state")
async def get_saved_state() -> dict:
    """Return the last persisted coordinate snapshot from ``state.json``."""
    from main import app_state

    saved = load_saved_state(app_state.state_file)
    return {"exists": saved is not None, "state": saved}


@router.post("/open-log")
async def open_log() -> dict:
    """Open backend.log in the OS default text editor."""
    log_file = LOG_DIR / "backend.log"
    target = log_file if log_file.exists() else LOG_DIR
    if not target.exists():
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        target = LOG_DIR
    try:
        _open_native(target)
    except Exception as exc:
        logger.exception("Failed to open log path %s", target)
        raise HTTPException(
            status_code=500,
            detail={"code": "open_log_failed", "message": f"無法開啟日誌：{exc}"},
        )
    return {"status": "opened", "path": str(target)}


@router.post("/open-log-folder")
async def open_log_folder() -> dict:
    """Open the WalkSim-iOS logs folder in the file manager."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        _open_native(LOG_DIR)
    except Exception as exc:
        logger.exception("Failed to open log folder %s", LOG_DIR)
        raise HTTPException(
            status_code=500,
            detail={"code": "open_log_failed", "message": f"無法開啟日誌資料夾：{exc}"},
        )
    return {"status": "opened", "path": str(LOG_DIR)}
