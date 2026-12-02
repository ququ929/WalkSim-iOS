"""Walking session & anti-teleport location control endpoints for WalkSim-iOS.

Strictly NO teleport endpoints exist in this module:
- Before locking, ``POST /api/location/lock`` sets the session's single starting
  coordinate and transitions the engine to ``LOCKED_IDLE``.
- Once locked, any further call to ``/lock`` is rejected with HTTP 409.
- Movement happens exclusively via smooth physics in ``WalkEngine``
  (keyboard WASD bearing or map-click target walking) guarded by
  ``MAX_SPEED_KMH = 18.0`` and the Haversine single-step displacement guard.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

from core.walk_engine import StepGuardViolationError
from models.schemas import (
    KeyboardMoveRequest,
    LockStartRequest,
    RestoreRequest,
    SessionState,
    SpeedUpdateRequest,
    WalkStatusResponse,
    WalkTargetRequest,
    WaypointWalkRequest,
)
from services.location_service import DeviceLostError

router = APIRouter(prefix="/api/location", tags=["location"])

logger = logging.getLogger("walksim.location")


def _require_locked_engine():
    from main import app_state

    eng = app_state.walk_engine
    if eng is not None and eng.state == SessionState.DISCONNECTED:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "device_disconnected",
                "message": "裝置已中斷連線，請確認連線後重新連接裝置。",
            },
        )
    if eng is None:
        if not app_state.device_manager.connected_udids:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "device_disconnected",
                    "message": "尚未連接任何 iOS 裝置，請先連線後再操作。",
                },
            )
        raise HTTPException(
            status_code=400,
            detail={
                "code": "not_locked",
                "message": "尚未鎖定起點座標，請先設定並鎖定起點。",
            },
        )
    if not eng.is_locked:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "not_locked",
                "message": "尚未鎖定起點座標，請先設定並鎖定起點。",
            },
        )
    return eng


@router.get("/status", response_model=WalkStatusResponse)
async def get_status() -> WalkStatusResponse:
    """Return full walking session status, coordinates, speed, and saved state."""
    from main import app_state

    return WalkStatusResponse(**app_state.get_status_dict())


@router.post("/lock")
async def lock_start(req: LockStartRequest) -> dict:
    """Lock the initial coordinate and begin the walking session.

    Permitted ONLY while unlocked. Once locked, subsequent calls are rejected
    with HTTP 409 to prevent coordinate teleportation.
    """
    from main import app_state

    dm = app_state.device_manager
    target_udid = req.udid or app_state.active_udid or (
        dm.connected_udids[0] if dm.connected_udids else None
    )
    if target_udid is None or not dm.is_connected(target_udid):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "no_device",
                "message": "尚未連接任何 iOS 裝置，請先透過 USB 連線。",
            },
        )

    existing = app_state.walk_engine
    if existing is not None and existing.is_locked:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "already_locked",
                "message": "起點已鎖定，為防止瞬移禁止重新指定座標。如需變更請先還原真實定位。",
            },
        )

    try:
        eng = await app_state.ensure_engine_for_device(target_udid)
        coord = await eng.lock_start(req.lat, req.lng, speed_kmh=req.speed_kmh)
    except DeviceLostError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "device_lost",
                "reason": exc.reason,
                "message": f"裝置連線中斷，已停止操作：{exc}",
            },
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "lock_rejected", "message": str(exc)},
        )
    except Exception as exc:
        logger.exception("Failed to lock start position on %s", target_udid)
        raise HTTPException(
            status_code=500,
            detail={"code": "lock_failed", "message": f"無法寫入初始座標：{exc}"},
        )

    return {
        "status": "locked",
        "udid": target_udid,
        "start_position": coord.model_dump(),
        "session": app_state.get_status_dict(),
    }


@router.post("/target")
async def set_walk_target(req: WalkTargetRequest) -> dict:
    """Set a map click destination to walk straight toward (never teleports)."""
    from main import app_state
    from api.websocket import broadcast

    eng = _require_locked_engine()
    try:
        target = eng.set_target(req.lat, req.lng)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_state", "message": str(exc)},
        )
    status = app_state.get_status_dict()
    await broadcast("status", status)
    return {"status": "walking_target", "target": target.model_dump(), "session": status}


@router.post("/waypoints")
async def set_walk_waypoints(req: WaypointWalkRequest) -> dict:
    """Walk smoothly through a multi-point waypoint sequence (never teleports).

    - Always starts from the current locked position and walks smoothly to
      waypoint #1 before continuing along the sequence.
    - If distance to waypoint #1 exceeds 500m and ``confirm_far_start`` is False,
      returns ``status="confirm_required"`` without starting.
    - Strictly single-pass (default) or single reverse return (``round_trip=True``).
    """
    from main import app_state
    from api.websocket import broadcast

    eng = _require_locked_engine()
    check = eng.check_waypoint_start_distance(req.waypoints[0])
    if check["requires_confirmation"] and not req.confirm_far_start:
        return {
            "status": "confirm_required",
            **check,
        }

    try:
        seq = eng.set_waypoints(req.waypoints, round_trip=req.round_trip)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_waypoints", "message": str(exc)},
        )

    status = app_state.get_status_dict()
    await broadcast("status", status)
    return {
        "status": eng.state.value,
        "requires_confirmation": False,
        "total_waypoints": len(seq),
        "round_trip": req.round_trip,
        "distance_to_first_m": check["distance_to_first_m"],
        "session": status,
    }


@router.post("/keyboard")
async def set_keyboard_move(req: KeyboardMoveRequest) -> dict:
    """Apply WASD / arrow key input (active=True with bearing, or active=False to stop)."""
    from main import app_state
    from api.websocket import broadcast

    eng = _require_locked_engine()
    if req.active and req.bearing is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "missing_bearing", "message": "移動時必須提供方位角（bearing）。"},
        )
    eng.set_keyboard_input(req.bearing, req.active)
    status = app_state.get_status_dict()
    await broadcast("status", status)
    return {"status": eng.state.value, "session": status}


@router.post("/speed")
async def set_speed(req: SpeedUpdateRequest) -> dict:
    """Update target walking speed with hard clamp to ``[0.0, 18.0]`` km/h."""
    from main import app_state
    from api.websocket import broadcast

    eng = app_state.walk_engine
    if eng is None:
        from core.walk_engine import clamp_speed_kmh
        clamped = clamp_speed_kmh(req.speed_kmh)
        app_state.default_speed_kmh = clamped
        return {
            "target_speed_kmh": clamped,
            "clamped": clamped != req.speed_kmh,
        }

    clamped = eng.set_speed(req.speed_kmh)
    app_state.default_speed_kmh = clamped
    status = app_state.get_status_dict()
    await broadcast("status", status)
    return {
        "target_speed_kmh": clamped,
        "clamped": clamped != req.speed_kmh,
        "session": status,
    }


@router.post("/pause")
async def pause_walking() -> dict:
    """Cancel any active target pin and smoothly decelerate to a stop."""
    from main import app_state
    from api.websocket import broadcast

    eng = _require_locked_engine()
    eng.pause()
    status = app_state.get_status_dict()
    await broadcast("status", status)
    return {"status": eng.state.value, "session": status}


@router.post("/restore")
async def restore_real_location(req: RestoreRequest | None = None) -> dict:
    """Restore real device GPS location with > 150m double-confirmation guard.

    If current position is > 150m from the locked start point and ``force`` is
    False, returns ``status="confirm_required"`` without clearing so the UI can
    display the confirmation dialog specified in SPEC §7.
    """
    from main import app_state
    from api.websocket import broadcast

    force = bool(req.force) if req is not None else False
    eng = app_state.walk_engine

    if eng is None or not eng.is_locked:
        # Even if not locked, allow cleaning up a connected device if force=True
        if app_state.active_udid and app_state.device_manager.is_connected(app_state.active_udid):
            udid = app_state.active_udid
            await app_state.device_manager.disconnect(udid, clear_location=True)
            app_state.walk_engine = None
            app_state.active_udid = None
            await broadcast("status", app_state.get_status_dict())
        return {
            "status": "restored",
            "requires_confirmation": False,
            "distance_m": 0.0,
            "distance_km": 0.0,
            "message": "已還原真實定位。",
        }

    check = eng.check_restore_confirmation()
    if check["requires_confirmation"] and not force:
        return {
            "status": "confirm_required",
            **check,
        }

    udid = eng.udid
    try:
        summary = await eng.restore_and_stop()
    except StepGuardViolationError as exc:
        raise HTTPException(status_code=400, detail={"code": "guard_error", "message": str(exc)})
    except Exception as exc:
        logger.exception("Error while clearing simulated location on %s", udid)
        raise HTTPException(
            status_code=500,
            detail={"code": "restore_failed", "message": f"還原真實定位失敗：{exc}"},
        )

    # Disconnect USB device after restoring real GPS (SPEC §7)
    try:
        await app_state.device_manager.disconnect(udid, clear_location=False)
    except Exception:
        logger.debug("Disconnect after restore raised for %s", udid, exc_info=True)

    app_state.walk_engine = None
    app_state.active_udid = None
    status = app_state.get_status_dict()
    await broadcast("status", status)

    return {
        "status": "restored",
        "requires_confirmation": False,
        "distance_m": summary["distance_m"],
        "distance_km": summary["distance_km"],
        "message": "已還原真實定位並中斷連線。",
        "session": status,
    }
