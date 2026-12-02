"""WebSocket status & low-latency walking control channel for WalkSim-iOS.

Browser tab close protection (SPEC §2):
When all WebSocket clients disconnect, the Python backend and iOS device
connection stay alive; if the engine is actively moving, it smoothly pauses
in place so reopening the browser resumes seamlessly.
"""

from __future__ import annotations

import json
import logging
import math
import re

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

router = APIRouter(tags=["websocket"])
logger = logging.getLogger("walksim.ws")

_ALLOWED_WS_ORIGIN_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", re.IGNORECASE)

_connections: list[WebSocket] = []


def is_allowed_ws_origin(origin: str | None) -> bool:
    """Allow local loopback origins (or non-browser clients without Origin) only."""
    if not origin:
        return True
    return bool(_ALLOWED_WS_ORIGIN_RE.match(origin.strip()))


def connected_client_count() -> int:
    return len(_connections)


async def broadcast(event_type: str, data: dict) -> None:
    """Broadcast an event JSON frame to all connected WebSocket clients."""
    message = json.dumps({"type": event_type, "data": data}, ensure_ascii=False)
    dead: list[WebSocket] = []
    for ws in list(_connections):
        try:
            await ws.send_text(message)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in _connections:
            _connections.remove(ws)


@router.websocket("/ws/status")
async def websocket_endpoint(ws: WebSocket) -> None:
    from main import app_state

    origin = ws.headers.get("origin")
    if not is_allowed_ws_origin(origin):
        logger.warning("Rejected WebSocket connection from disallowed origin: %s", origin)
        await ws.close(code=1008)
        return

    await ws.accept()
    _connections.append(ws)
    logger.info("WebSocket client connected (%d total)", len(_connections))

    # Immediately send current full status so a reopened browser tab resumes seamlessly.
    try:
        await ws.send_text(
            json.dumps({"type": "status", "data": app_state.get_status_dict()}, ensure_ascii=False)
        )
    except Exception:
        pass

    try:
        while True:
            text = await ws.receive_text()
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue

            msg_type = msg.get("type", "")
            data = msg.get("data") if isinstance(msg.get("data"), dict) else {}

            if msg_type == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))
                continue

            eng = app_state.walk_engine

            if msg_type == "keyboard_input":
                if eng is not None and eng.is_locked:
                    active = bool(data.get("active", False))
                    bearing = data.get("bearing")
                    parsed_bearing: float | None = None
                    if bearing is not None:
                        try:
                            parsed_bearing = float(bearing)
                            if not math.isfinite(parsed_bearing):
                                raise ValueError("bearing must be finite")
                        except (TypeError, ValueError):
                            await ws.send_text(json.dumps({
                                "type": "error",
                                "data": {"message": "無效的方位角數值（bearing）"},
                            }, ensure_ascii=False))
                            continue
                    try:
                        eng.set_keyboard_input(parsed_bearing, active)
                    except (TypeError, ValueError, RuntimeError) as exc:
                        await ws.send_text(json.dumps({
                            "type": "error",
                            "data": {"message": str(exc)},
                        }, ensure_ascii=False))
                        continue
                    await broadcast("status", app_state.get_status_dict())

            elif msg_type in ("keyboard_stop", "pause"):
                if eng is not None and eng.is_locked:
                    eng.pause()
                    await broadcast("status", app_state.get_status_dict())

            elif msg_type == "set_target":
                if eng is not None and eng.is_locked and "lat" in data and "lng" in data:
                    try:
                        eng.set_target(float(data["lat"]), float(data["lng"]))
                        await broadcast("status", app_state.get_status_dict())
                    except (TypeError, ValueError, RuntimeError) as exc:
                        await ws.send_text(json.dumps({
                            "type": "error",
                            "data": {"message": str(exc)},
                        }, ensure_ascii=False))

            elif msg_type == "set_waypoints":
                if eng is not None and eng.is_locked and isinstance(data.get("waypoints"), list):
                    from models.schemas import Coordinate
                    try:
                        coords = [
                            Coordinate(lat=float(pt["lat"]), lng=float(pt["lng"]))
                            for pt in data["waypoints"]
                            if isinstance(pt, dict) and "lat" in pt and "lng" in pt
                        ]
                        if not coords:
                            raise ValueError("至少需要 1 個有效路徑節點。")
                        check = eng.check_waypoint_start_distance(coords[0])
                        confirm_far = bool(data.get("confirm_far_start", False))
                        if check["requires_confirmation"] and not confirm_far:
                            await ws.send_text(json.dumps({
                                "type": "waypoints_confirm_required",
                                "data": check,
                            }, ensure_ascii=False))
                            continue
                        eng.set_waypoints(coords, round_trip=bool(data.get("round_trip", False)))
                        await broadcast("status", app_state.get_status_dict())
                    except Exception as exc:
                        await ws.send_text(json.dumps({
                            "type": "error",
                            "data": {"message": str(exc)},
                        }, ensure_ascii=False))

            elif msg_type == "set_speed":
                if "speed_kmh" in data:
                    try:
                        speed_val = float(data["speed_kmh"])
                    except (TypeError, ValueError):
                        continue
                    if eng is not None:
                        clamped = eng.set_speed(speed_val)
                        app_state.default_speed_kmh = clamped
                    else:
                        from core.walk_engine import clamp_speed_kmh
                        app_state.default_speed_kmh = clamp_speed_kmh(speed_val)
                    await broadcast("status", app_state.get_status_dict())

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("WebSocket closed with error: %s", exc)
    finally:
        if ws in _connections:
            _connections.remove(ws)
        logger.info("WebSocket client disconnected (%d remaining)", len(_connections))
        # Browser tab close protection (SPEC §2):
        # Keep backend and device connection alive; pause active movement in place.
        if len(_connections) == 0:
            app_state.pause_if_moving()
