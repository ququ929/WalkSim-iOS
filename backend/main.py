"""WalkSim-iOS FastAPI application entry point.

Serves the REST API, WebSocket control channel, and static frontend directory
on ``127.0.0.1:8000`` (auto-incrementing port if occupied).

Key operational guarantees (SPEC.md §2–§3):
- No background auto-connect on startup and no background reconnect watchdogs.
- Closing browser tabs does NOT stop the server or disconnect the iOS device;
  active movement smoothly pauses in place.
- Auto-opens the system default browser on startup (unless ``--no-browser`` or
  ``WALKSIM_NO_BROWSER=1`` is set).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Ensure `python main.py` and `from main import app_state` share one module.
if __name__ == "__main__":
    sys.modules.setdefault("main", sys.modules[__name__])

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from config import (
    API_HOST,
    API_PORT,
    API_PORT_MAX_TRIES,
    APP_NAME,
    DEFAULT_SPEED_KMH,
    FRONTEND_DIR,
    LOG_DIR,
    STATE_FILE,
)
from core.device_manager import DeviceManager
from core.walk_engine import WalkEngine, load_saved_state
from models.schemas import SessionState

# Configure logging — console + rotating file in ~/.walksim-ios/logs/
_log_fmt = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _file_handler = RotatingFileHandler(
        LOG_DIR / "backend.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    _file_handler.setFormatter(logging.Formatter(_log_fmt))
    _file_handler.setLevel(logging.INFO)
    _handlers: list[logging.Handler] = [logging.StreamHandler(), _file_handler]
except Exception:
    _handlers = [logging.StreamHandler()]
logging.basicConfig(level=logging.INFO, format=_log_fmt, handlers=_handlers, force=True)
logger = logging.getLogger("walksim")


class AppState:
    """Central runtime state shared across FastAPI routers and WebSocket."""

    def __init__(self, *, state_file: Path = STATE_FILE) -> None:
        self.device_manager = DeviceManager()
        self.walk_engine: WalkEngine | None = None
        self.active_udid: str | None = None
        self.default_speed_kmh: float = DEFAULT_SPEED_KMH
        self.state_file: Path = state_file
        self.server_host: str = API_HOST
        self.server_port: int = API_PORT

    def _active_conn_meta(self) -> tuple[str | None, str | None]:
        udid = self.active_udid or (self.walk_engine.udid if self.walk_engine else None)
        if not udid:
            return None, None
        conn = self.device_manager._connections.get(udid)
        if conn is None:
            return None, None
        return getattr(conn, "name", None), getattr(conn, "connection_type", None)

    def get_status_dict(self) -> dict:
        device_name, conn_type = self._active_conn_meta()
        if self.walk_engine is not None:
            return self.walk_engine.snapshot(
                device_name=device_name,
                connection_type=conn_type,
            )
        return {
            "state": SessionState.UNLOCKED.value,
            "locked": False,
            "udid": self.active_udid,
            "device_name": device_name,
            "connection_type": conn_type,
            "start_position": None,
            "current_position": None,
            "target_position": None,
            "waypoints": [],
            "waypoint_index": 0,
            "waypoint_total": 0,
            "waypoint_round_trip": False,
            "waypoint_remaining_m": None,
            "target_speed_kmh": round(self.default_speed_kmh, 2),
            "current_speed_kmh": 0.0,
            "bearing_deg": None,
            "distance_from_start_m": 0.0,
            "distance_to_target_m": None,
            "last_error": None,
            "saved_state": load_saved_state(self.state_file),
        }

    async def ensure_engine_for_device(
        self, udid: str, *, replace: bool = False
    ) -> WalkEngine:
        """Create or reuse a ``WalkEngine`` bound to the connected device's
        persistent ``LocationService``."""
        if (
            not replace
            and self.walk_engine is not None
            and self.walk_engine.udid == udid
            and self.walk_engine.state != SessionState.DISCONNECTED
        ):
            self.active_udid = udid
            return self.walk_engine

        if self.walk_engine is not None:
            await self.walk_engine.stop_loop()

        from api.websocket import broadcast

        loc_service = await self.device_manager.get_location_service(udid)

        async def _on_event(event_type: str, data: dict) -> None:
            if event_type == "status":
                await broadcast("status", self.get_status_dict())
            else:
                await broadcast(event_type, data)

        async def _on_disconnect(lost_udid: str, reason: str, message: str) -> None:
            await self.handle_device_disconnected(
                lost_udid,
                reason=reason,
                message=message,
                clear_location=False,
            )

        engine = WalkEngine(
            udid,
            loc_service,
            on_event=_on_event,
            on_disconnect=_on_disconnect,
            state_file=self.state_file,
        )
        engine.set_speed(self.default_speed_kmh)
        self.walk_engine = engine
        self.active_udid = udid
        logger.info("WalkEngine created for device %s (unlocked, no position pushed)", udid)
        return engine

    def pause_if_moving(self) -> None:
        """Called when the last browser WebSocket tab closes: keep the device
        connected and gently pause in place if currently moving."""
        eng = self.walk_engine
        if eng is not None and eng.is_locked and eng.is_moving:
            logger.info("All browser tabs closed while moving; pausing WalkEngine in place")
            eng.pause()

    async def handle_device_disconnected(
        self,
        udid: str,
        *,
        reason: str = "unknown",
        message: str = "USB 裝置連線中斷",
        clear_location: bool = False,
    ) -> None:
        """Immediately halt walking, clear target/waypoints, mark DISCONNECTED,
        and tear down the USB device connection — NEVER retry or auto-reconnect."""
        from api.websocket import broadcast

        eng = self.walk_engine
        if eng is not None and eng.udid == udid:
            await eng.force_disconnect(reason, message)

        try:
            if self.device_manager.is_connected(udid):
                await self.device_manager.disconnect(udid, clear_location=clear_location)
        except Exception:
            logger.debug("Disconnect cleanup error for %s", udid, exc_info=True)

        if self.active_udid == udid:
            self.active_udid = None

        await broadcast(
            "device_disconnected",
            {"udid": udid, "reason": reason, "message": message},
        )
        await broadcast("status", self.get_status_dict())


app_state = AppState()


def _install_windows_connreset_filter() -> None:
    """Suppress harmless WinError 10054 ProactorEventLoop noise on abrupt client close."""
    if sys.platform != "win32":
        return
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def _handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        if (
            isinstance(context.get("exception"), ConnectionResetError)
            and "_call_connection_lost" in context.get("message", "")
        ):
            return
        if previous is not None:
            previous(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)


@asynccontextmanager
async def lifespan(application: FastAPI):
    _install_windows_connreset_filter()
    logger.info(
        "%s backend ready at http://%s:%d (manual connect mode; auto-reconnect disabled)",
        APP_NAME, app_state.server_host, app_state.server_port,
    )
    yield

    logger.info("%s shutting down...", APP_NAME)
    if app_state.walk_engine is not None:
        await app_state.walk_engine.stop_loop()
    await app_state.device_manager.disconnect_all()
    logger.info("%s shutdown complete", APP_NAME)


app = FastAPI(
    title=APP_NAME,
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1",
        "http://localhost",
    ],
    allow_origin_regex=r"^http://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register API & WebSocket routers BEFORE static files
from api.device import router as device_router
from api.location import router as location_router
from api.websocket import router as ws_router
from api.system import router as system_router

app.include_router(device_router)
app.include_router(location_router)
app.include_router(ws_router)
app.include_router(system_router)


@app.get("/api/health")
async def health() -> dict:
    return {
        "status": "ok",
        "app": APP_NAME,
        "port": app_state.server_port,
    }


@app.api_route(
    "/api/{rest:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    include_in_schema=False,
)
async def api_not_found(rest: str):
    raise HTTPException(status_code=404, detail="Not Found")


@app.get("/", include_in_schema=False)
async def serve_index():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return JSONResponse({
        "app": APP_NAME,
        "status": "backend_ready",
        "message": "Frontend static files not built yet.",
    })


@app.get("/{asset_path:path}", include_in_schema=False)
async def serve_frontend_asset(asset_path: str):
    """Serve static frontend assets while keeping /api/* and /ws/* strictly isolated."""
    if asset_path.startswith("api/") or asset_path == "api" or asset_path.startswith("ws/"):
        raise HTTPException(status_code=404, detail="Not Found")
    if not FRONTEND_DIR.exists():
        raise HTTPException(status_code=404, detail="Not Found")
    root = FRONTEND_DIR.resolve()
    candidate = (root / asset_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=404, detail="Not Found")
    if candidate.is_file():
        return FileResponse(candidate)
    raise HTTPException(status_code=404, detail="Not Found")


def find_available_port(
    host: str = API_HOST,
    start_port: int = API_PORT,
    max_tries: int = API_PORT_MAX_TRIES,
) -> int:
    """Find the first bindable TCP port starting at ``start_port``."""
    for offset in range(max_tries):
        candidate = start_port + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    raise RuntimeError(
        f"No available port found on {host} in range {start_port}-{start_port + max_tries - 1}"
    )


def _open_browser_later(url: str, delay_s: float = 0.8) -> None:
    def _worker() -> None:
        time.sleep(delay_s)
        try:
            webbrowser.open(url)
        except Exception:
            logger.debug("Failed to open default browser for %s", url, exc_info=True)

    threading.Thread(target=_worker, daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} backend server")
    parser.add_argument("--host", default=API_HOST)
    parser.add_argument("--port", type=int, default=API_PORT)
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the browser")
    args = parser.parse_args()

    port = find_available_port(args.host, args.port)
    app_state.server_host = args.host
    app_state.server_port = port

    url = f"http://{args.host}:{port}"
    print(f"[{APP_NAME}] Server starting at {url}")
    if sys.platform == "win32":
        from services.privileges import is_admin
        if not is_admin():
            logger.warning(
                "Running without Windows administrator privileges. "
                "iOS 17+ USB device connection requires running start.bat as Administrator."
            )
            print(
                f"[{APP_NAME}] [警告] 目前非系統管理員權限！iOS 17+ 純 USB 連線需要系統管理員權限，"
                "請關閉後重新以系統管理員身分執行 start.bat。"
            )
    if port != args.port:
        print(f"[{APP_NAME}] Port {args.port} is busy; automatically switched to port {port}")

    no_browser = args.no_browser or os.environ.get("WALKSIM_NO_BROWSER", "").strip() in ("1", "true", "yes")
    if not no_browser:
        _open_browser_later(url)

    uvicorn.run(app, host=args.host, port=port, log_level="info")


if __name__ == "__main__":
    main()
