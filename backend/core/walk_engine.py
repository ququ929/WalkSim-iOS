"""WalkSim-iOS walking physics engine and anti-teleport displacement guard.

Implements all movement rules from SPEC.md §3–§7:
- Unlocked -> Locked state machine (no coordinate teleport after locking).
- Hard speed ceiling ``MAX_SPEED_KMH = 18.0`` with unconditional clamp.
- Linear 1.0–1.5s acceleration / deceleration curves (zero instant jumps).
- Smooth low-frequency ±0.5 km/h cruise variation, never exceeding 18.0 km/h.
- Zero lateral drift: strictly geodesic forward movement along heading/target.
- Pre-push Haversine single-step displacement guard with 1.15x tolerance.
- Fixed-rate persistent coordinate pushes (250ms moving / 500ms locked idle).
- Atomic ``state.json`` persistence every 1.0s.
- Immediate halt and ``DISCONNECTED`` state on any connection failure
  (zero retries, zero background reconnection).
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from config import (
    ACCEL_TIME_S,
    CRUISE_VARIATION_KMH,
    DECEL_TIME_S,
    DEFAULT_SPEED_KMH,
    IDLE_KEEPALIVE_INTERVAL_S,
    MAX_SPEED_KMH,
    RESTORE_CONFIRM_DISTANCE_M,
    STATE_FILE,
    STATE_PERSIST_INTERVAL_S,
    STEP_GUARD_TOLERANCE,
    TARGET_ARRIVAL_RADIUS_M,
    TICK_INTERVAL_S,
    WAYPOINT_FAR_START_CONFIRM_M,
    WAYPOINT_PASS_RADIUS_M,
)
from models.schemas import Coordinate, SessionState
from services.json_safe import safe_load_json, safe_write_json
from services.location_service import DeviceLostError, LocationService

logger = logging.getLogger("walksim.engine")

EARTH_RADIUS_M = 6_371_000.0


class StepGuardViolationError(RuntimeError):
    """Raised when a proposed single-step displacement exceeds the Haversine
    anti-teleport limit ``(MAX_SPEED_KMH / 3.6) * dt * STEP_GUARD_TOLERANCE``."""

    def __init__(self, step_m: float, max_allowed_m: float, dt: float) -> None:
        self.step_m = step_m
        self.max_allowed_m = max_allowed_m
        self.dt = dt
        super().__init__(
            f"Single-step displacement guard blocked jump: "
            f"step={step_m:.3f}m > max_allowed={max_allowed_m:.3f}m (dt={dt:.3f}s)"
        )


def clamp_speed_kmh(speed_kmh: float) -> float:
    """Clamp any requested speed into ``[0.0, MAX_SPEED_KMH]``."""
    try:
        val = float(speed_kmh)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val):
        return 0.0
    return max(0.0, min(val, MAX_SPEED_KMH))


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in metres between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_M * c


def bearing_deg(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Initial forward azimuth in degrees ``[0, 360)`` from point 1 to point 2."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lng2 - lng1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def destination_point(
    lat: float,
    lng: float,
    bearing: float,
    distance_m: float,
) -> tuple[float, float]:
    """Compute exact spherical destination along ``bearing`` (degrees) for
    ``distance_m`` metres with zero lateral offset."""
    if distance_m <= 0.0:
        return lat, lng
    phi1 = math.radians(lat)
    lambda1 = math.radians(lng)
    theta = math.radians(bearing % 360.0)
    delta = distance_m / EARTH_RADIUS_M

    sin_phi2 = math.sin(phi1) * math.cos(delta) + math.cos(phi1) * math.sin(delta) * math.cos(theta)
    sin_phi2 = max(-1.0, min(1.0, sin_phi2))
    phi2 = math.asin(sin_phi2)
    lambda2 = lambda1 + math.atan2(
        math.sin(theta) * math.sin(delta) * math.cos(phi1),
        math.cos(delta) - math.sin(phi1) * math.sin(phi2),
    )
    new_lat = math.degrees(phi2)
    new_lng = ((math.degrees(lambda2) + 540.0) % 360.0) - 180.0
    return new_lat, new_lng


def load_saved_state(state_file: Path = STATE_FILE) -> dict | None:
    """Load the persisted ``state.json`` snapshot if valid."""
    raw = safe_load_json(state_file)
    if not isinstance(raw, dict):
        return None
    if "lat" not in raw or "lng" not in raw:
        return None
    try:
        lat = float(raw["lat"])
        lng = float(raw["lng"])
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None
    return raw


class WalkEngine:
    """Single-session walking simulator with strict anti-teleport guarantees."""

    def __init__(
        self,
        udid: str,
        location_service: LocationService,
        *,
        on_event: Callable[[str, dict], Awaitable[None]] | None = None,
        on_disconnect: Callable[[str, str, str], Awaitable[None]] | None = None,
        state_file: Path = STATE_FILE,
        rng: random.Random | None = None,
    ) -> None:
        self.udid = udid
        self._location_service = location_service
        self._on_event = on_event
        self._on_disconnect = on_disconnect
        self._state_file = state_file
        self._rng = rng or random.Random()

        self.state: SessionState = SessionState.UNLOCKED
        self.start_position: Coordinate | None = None
        self.current_position: Coordinate | None = None
        self.target_position: Coordinate | None = None

        # Multi-point waypoint walking state (strictly finite; no infinite loop)
        self.waypoints: list[Coordinate] = []
        self.waypoint_index: int = 0
        self.waypoint_round_trip: bool = False

        self.target_speed_kmh: float = DEFAULT_SPEED_KMH
        self.current_speed_kmh: float = 0.0
        self.bearing_deg: float | None = None
        self.last_error: str | None = None

        # Smooth deceleration reference speed & low-frequency cruise drift
        self._decel_ref_speed_kmh: float = DEFAULT_SPEED_KMH
        self._cruise_offset_kmh: float = 0.0
        self._cruise_offset_target_kmh: float = 0.0
        self._cruise_retarget_s: float = 0.0

        # Background tick loop & timing
        self._loop_task: asyncio.Task | None = None
        self._push_lock = asyncio.Lock()
        self._idle_push_accum_s: float = 0.0
        self._last_persist_monotonic: float = 0.0
        self._dirty_state: bool = False

    # ── Read-only helpers ────────────────────────────────────

    @property
    def is_locked(self) -> bool:
        return self.start_position is not None and self.state not in (
            SessionState.UNLOCKED,
            SessionState.DISCONNECTED,
        )

    @property
    def is_moving(self) -> bool:
        return self.state in (
            SessionState.WALKING_KEYBOARD,
            SessionState.WALKING_TARGET,
            SessionState.WALKING_WAYPOINTS,
            SessionState.STOPPING,
        )

    def _clear_waypoints(self) -> None:
        self.waypoints = []
        self.waypoint_index = 0
        self.waypoint_round_trip = False

    def waypoint_remaining_m(self) -> float | None:
        """Return total remaining geodesic distance along the active waypoint sequence."""
        if (
            self.state != SessionState.WALKING_WAYPOINTS
            or not self.waypoints
            or self.current_position is None
            or self.waypoint_index >= len(self.waypoints)
        ):
            return None
        total = haversine_m(
            self.current_position.lat,
            self.current_position.lng,
            self.waypoints[self.waypoint_index].lat,
            self.waypoints[self.waypoint_index].lng,
        )
        for i in range(self.waypoint_index, len(self.waypoints) - 1):
            a = self.waypoints[i]
            b = self.waypoints[i + 1]
            total += haversine_m(a.lat, a.lng, b.lat, b.lng)
        return total

    def check_waypoint_start_distance(self, first_waypoint: Coordinate) -> dict:
        """Check whether the locked position is > 500m from a route's first waypoint."""
        if self.current_position is None:
            raise RuntimeError("Start coordinate is not locked")
        dist_m = haversine_m(
            self.current_position.lat,
            self.current_position.lng,
            first_waypoint.lat,
            first_waypoint.lng,
        )
        dist_km = dist_m / 1000.0
        requires = dist_m > WAYPOINT_FAR_START_CONFIRM_M
        msg = (
            f"目前鎖定位置距離此路徑第 1 點約 {dist_km:.2f} 公里（超過 {int(WAYPOINT_FAR_START_CONFIRM_M)} 公尺）。"
            "系統嚴禁瞬移，將會依目前速限從目前位置直線平滑步行銜接至第 1 點後再沿路徑前進。確定要開始執行嗎？"
            if requires
            else f"距離路徑第 1 點約 {round(dist_m)} 公尺，將直接平滑步行銜接。"
        )
        return {
            "requires_confirmation": requires,
            "distance_to_first_m": round(dist_m, 2),
            "distance_to_first_km": round(dist_km, 3),
            "threshold_m": WAYPOINT_FAR_START_CONFIRM_M,
            "message": msg,
        }

    def distance_from_start_m(self) -> float:
        if self.start_position is None or self.current_position is None:
            return 0.0
        return haversine_m(
            self.start_position.lat,
            self.start_position.lng,
            self.current_position.lat,
            self.current_position.lng,
        )

    def distance_to_target_m(self) -> float | None:
        if self.target_position is None or self.current_position is None:
            return None
        return haversine_m(
            self.current_position.lat,
            self.current_position.lng,
            self.target_position.lat,
            self.target_position.lng,
        )

    def check_restore_confirmation(self) -> dict:
        """Compute distance from locked origin and whether > 150m confirmation is needed."""
        dist_m = self.distance_from_start_m()
        dist_km = dist_m / 1000.0
        requires = dist_m > RESTORE_CONFIRM_DISTANCE_M
        msg = (
            f"目前位置距離初始起點約 {dist_km:.2f} 公里，直接還原將使裝置定位瞬間跳回真實位置。"
            "建議先關閉裝置前景依賴定位之應用程式，或手動移回起點附近後再還原。確定要立即還原嗎？"
            if requires
            else "距離初始起點在 150 公尺內，可直接還原真實定位。"
        )
        return {
            "requires_confirmation": requires,
            "distance_m": round(dist_m, 2),
            "distance_km": round(dist_km, 3),
            "threshold_m": RESTORE_CONFIRM_DISTANCE_M,
            "message": msg,
        }

    def snapshot(
        self,
        *,
        device_name: str | None = None,
        connection_type: str | None = None,
    ) -> dict:
        return {
            "state": self.state.value,
            "locked": self.is_locked,
            "udid": self.udid,
            "device_name": device_name,
            "connection_type": connection_type,
            "start_position": self.start_position.model_dump() if self.start_position else None,
            "current_position": self.current_position.model_dump() if self.current_position else None,
            "target_position": self.target_position.model_dump() if self.target_position else None,
            "waypoints": [w.model_dump() for w in self.waypoints],
            "waypoint_index": self.waypoint_index if self.waypoints else 0,
            "waypoint_total": len(self.waypoints),
            "waypoint_round_trip": self.waypoint_round_trip if self.waypoints else False,
            "waypoint_remaining_m": (
                round(r, 2) if (r := self.waypoint_remaining_m()) is not None else None
            ),
            "target_speed_kmh": round(self.target_speed_kmh, 2),
            "current_speed_kmh": round(self.current_speed_kmh, 2),
            "bearing_deg": round(self.bearing_deg, 2) if self.bearing_deg is not None else None,
            "distance_from_start_m": round(self.distance_from_start_m(), 2),
            "distance_to_target_m": (
                round(d, 2) if (d := self.distance_to_target_m()) is not None else None
            ),
            "last_error": self.last_error,
            "saved_state": load_saved_state(self._state_file),
        }

    # ── Lifecycle & controls ─────────────────────────────────

    async def lock_start(
        self,
        lat: float,
        lng: float,
        speed_kmh: float | None = None,
        *,
        start_loop: bool = True,
    ) -> Coordinate:
        """Lock the session's initial coordinate (permitted ONCE per session)."""
        if self.state != SessionState.UNLOCKED:
            raise RuntimeError("Session is already locked or disconnected")

        if speed_kmh is not None:
            self.target_speed_kmh = clamp_speed_kmh(speed_kmh)

        coord = Coordinate(lat=lat, lng=lng)
        async with self._push_lock:
            try:
                await self._location_service.set(coord.lat, coord.lng)
            except Exception as exc:
                await self._handle_connection_failure(exc)
                raise

        self.start_position = coord
        self.current_position = coord
        self.target_position = None
        self._clear_waypoints()
        self.current_speed_kmh = 0.0
        self.bearing_deg = None
        self.last_error = None
        self.state = SessionState.LOCKED_IDLE
        self._idle_push_accum_s = 0.0
        self._persist_state(force=True)

        if start_loop:
            self._start_loop()

        await self._emit("session_locked", self.snapshot())
        return coord

    def set_speed(self, speed_kmh: float) -> float:
        """Set target cruise speed with hard clamp to ``[0.0, MAX_SPEED_KMH]``."""
        clamped = clamp_speed_kmh(speed_kmh)
        self.target_speed_kmh = clamped
        return clamped

    def set_target(self, lat: float, lng: float) -> Coordinate:
        """Walk straight toward a map click target (never teleports)."""
        if not self.is_locked or self.current_position is None:
            raise RuntimeError("Start coordinate is not locked")

        # Single-target click cancels any active multi-point waypoint sequence.
        self._clear_waypoints()

        target = Coordinate(lat=lat, lng=lng)
        dist_m = haversine_m(
            self.current_position.lat,
            self.current_position.lng,
            target.lat,
            target.lng,
        )
        if dist_m < TARGET_ARRIVAL_RADIUS_M:
            # Already within arrival radius: stay still and do not jump.
            self.target_position = None
            if self.current_speed_kmh > 0.05:
                self._enter_stopping()
            else:
                self.current_speed_kmh = 0.0
                self.bearing_deg = None
                self.state = SessionState.LOCKED_IDLE
            return target

        self.target_position = target
        self.bearing_deg = bearing_deg(
            self.current_position.lat,
            self.current_position.lng,
            target.lat,
            target.lng,
        )
        self.state = SessionState.WALKING_TARGET
        return target

    def set_waypoints(
        self,
        waypoints: list[Coordinate],
        *,
        round_trip: bool = False,
    ) -> list[Coordinate]:
        """Begin smooth multi-point waypoint walking from the current locked position.

        Guarantees:
        - NEVER teleports: always walks smoothly from ``current_position`` to
          ``waypoints[0]`` and then sequentially through each waypoint.
        - Smooth corner transitions at intermediate waypoints (< 2.5m) without
          braking to zero speed; smooth braking to a halt at the final waypoint.
        - Strictly finite: single pass by default, or single reverse return when
          ``round_trip=True``. Infinite looping is never permitted.
        """
        if not self.is_locked or self.current_position is None:
            raise RuntimeError("Start coordinate is not locked")
        if not waypoints:
            raise ValueError("At least one waypoint is required")

        base = [Coordinate(lat=w.lat, lng=w.lng) for w in waypoints]
        if round_trip:
            if len(base) >= 2:
                sequence = base + list(reversed(base[:-1]))
            else:
                sequence = [
                    base[0],
                    Coordinate(
                        lat=self.current_position.lat,
                        lng=self.current_position.lng,
                    ),
                ]
        else:
            sequence = base

        cur = self.current_position
        idx = 0
        while idx < len(sequence) - 1:
            if (
                haversine_m(cur.lat, cur.lng, sequence[idx].lat, sequence[idx].lng)
                < WAYPOINT_PASS_RADIUS_M
            ):
                idx += 1
            else:
                break

        # If only the final waypoint remains and we are already within arrival radius, stay still.
        final_wp = sequence[idx]
        if idx == len(sequence) - 1 and (
            haversine_m(cur.lat, cur.lng, final_wp.lat, final_wp.lng)
            < TARGET_ARRIVAL_RADIUS_M
        ):
            self._clear_waypoints()
            self.target_position = None
            if self.current_speed_kmh > 0.05:
                self._enter_stopping()
            else:
                self.current_speed_kmh = 0.0
                self.bearing_deg = None
                self.state = SessionState.LOCKED_IDLE
            return sequence

        self.waypoints = sequence
        self.waypoint_index = idx
        self.waypoint_round_trip = bool(round_trip)
        self.target_position = sequence[idx]
        self.bearing_deg = bearing_deg(
            cur.lat,
            cur.lng,
            sequence[idx].lat,
            sequence[idx].lng,
        )
        self.state = SessionState.WALKING_WAYPOINTS
        return sequence

    def set_keyboard_input(self, bearing: float | None, active: bool) -> None:
        """Handle held WASD / arrow key input.

        Pressing any movement key immediately cancels any map target pin or
        active waypoint route and takes over manual control. Releasing triggers
        smooth 1.0–1.5s deceleration.
        """
        if not self.is_locked:
            raise RuntimeError("Start coordinate is not locked")

        # Keyboard interaction always cancels map target pin and active waypoint route.
        self.target_position = None
        self._clear_waypoints()

        if active and bearing is not None:
            val = float(bearing)
            if not math.isfinite(val):
                raise ValueError("Bearing must be a finite number")
            self.bearing_deg = val % 360.0
            self.state = SessionState.WALKING_KEYBOARD
        else:
            self._enter_stopping()

    def pause(self) -> None:
        """Cancel any target pin or waypoint route and smoothly decelerate to a stop."""
        if not self.is_locked:
            return
        self.target_position = None
        self._clear_waypoints()
        self._enter_stopping()

    def _enter_stopping(self) -> None:
        if self.current_speed_kmh > 0.05 and self.bearing_deg is not None:
            if self.state != SessionState.STOPPING:
                self._decel_ref_speed_kmh = max(self.current_speed_kmh, 1.0)
            self.state = SessionState.STOPPING
        else:
            self.current_speed_kmh = 0.0
            self.bearing_deg = None
            if self.state != SessionState.DISCONNECTED:
                self.state = SessionState.LOCKED_IDLE

    async def stop_loop(self) -> None:
        """Stop the background tick loop without clearing simulated location."""
        task = self._loop_task
        self._loop_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def restore_and_stop(self) -> dict:
        """Clear simulated location on the device and stop the engine."""
        summary = self.check_restore_confirmation()
        await self.stop_loop()
        self.target_position = None
        self._clear_waypoints()
        self.current_speed_kmh = 0.0
        self.bearing_deg = None

        async with self._push_lock:
            try:
                await self._location_service.clear()
            except DeviceLostError:
                logger.warning("Device already lost while clearing simulated location")

        self.start_position = None
        self.current_position = None
        self.state = SessionState.UNLOCKED
        await self._emit("session_restored", summary)
        return summary

    async def force_disconnect(self, reason: str, message: str) -> None:
        """Immediately halt movement and transition to ``DISCONNECTED``."""
        if self.state == SessionState.DISCONNECTED:
            return
        self.state = SessionState.DISCONNECTED
        self.target_position = None
        self._clear_waypoints()
        self.current_speed_kmh = 0.0
        self.bearing_deg = None
        self.last_error = message
        await self.stop_loop()
        await self._emit(
            "device_disconnected",
            {
                "udid": self.udid,
                "reason": reason,
                "message": message,
            },
        )

    # ── Single-step displacement guard & physics ─────────────

    def guard_step(
        self,
        prev_lat: float,
        prev_lng: float,
        new_lat: float,
        new_lng: float,
        dt: float,
    ) -> float:
        """Validate proposed step against ``(MAX_SPEED_KMH / 3.6) * dt * 1.15``."""
        effective_dt = max(dt, 1e-6)
        step_m = haversine_m(prev_lat, prev_lng, new_lat, new_lng)
        max_allowed_m = (MAX_SPEED_KMH / 3.6) * effective_dt * STEP_GUARD_TOLERANCE
        if step_m > max_allowed_m:
            err = StepGuardViolationError(step_m, max_allowed_m, effective_dt)
            self.last_error = str(err)
            logger.error(
                "Anti-teleport guard rejected push on %s: prev=(%.6f, %.6f) -> "
                "new=(%.6f, %.6f), step=%.3fm > max=%.3fm (dt=%.3fs)",
                self.udid, prev_lat, prev_lng, new_lat, new_lng,
                step_m, max_allowed_m, effective_dt,
            )
            raise err
        return step_m

    async def guarded_push(self, new_lat: float, new_lng: float, dt: float) -> None:
        """Run the Haversine step guard and push coordinates to the device."""
        if self.current_position is None:
            raise RuntimeError("Cannot push position before locking start coordinate")

        self.guard_step(
            self.current_position.lat,
            self.current_position.lng,
            new_lat,
            new_lng,
            dt,
        )
        async with self._push_lock:
            try:
                await self._location_service.set(new_lat, new_lng)
            except Exception as exc:
                await self._handle_connection_failure(exc)
                raise

        self.current_position = Coordinate(lat=new_lat, lng=new_lng)
        self._dirty_state = True
        self._persist_state(force=False)

    def _update_cruise_offset(self, dt: float) -> float:
        """Smooth low-frequency ±0.5 km/h random variation during cruising."""
        self._cruise_retarget_s -= dt
        if self._cruise_retarget_s <= 0.0:
            self._cruise_offset_target_kmh = self._rng.uniform(
                -CRUISE_VARIATION_KMH, CRUISE_VARIATION_KMH,
            )
            self._cruise_retarget_s = self._rng.uniform(2.5, 4.5)

        max_delta = 0.35 * dt
        diff = self._cruise_offset_target_kmh - self._cruise_offset_kmh
        if abs(diff) <= max_delta:
            self._cruise_offset_kmh = self._cruise_offset_target_kmh
        else:
            self._cruise_offset_kmh += math.copysign(max_delta, diff)

        self._cruise_offset_kmh = max(
            -CRUISE_VARIATION_KMH,
            min(CRUISE_VARIATION_KMH, self._cruise_offset_kmh),
        )
        return self._cruise_offset_kmh

    def _desired_cruise_speed_kmh(self, dt: float) -> float:
        base = clamp_speed_kmh(self.target_speed_kmh)
        if base <= 0.0:
            return 0.0
        offset = self._update_cruise_offset(dt)
        varied = clamp_speed_kmh(base + offset)
        if base >= 1.0:
            varied = max(0.5, varied)
        return clamp_speed_kmh(varied)

    async def step(self, dt: float) -> bool:
        """Advance the walking simulation by ``dt`` seconds.

        Returns ``True`` if a coordinate was pushed to the device, ``False`` otherwise.
        """
        if not self.is_locked or self.current_position is None:
            return False

        dt = max(0.01, min(dt, 1.0))

        # ── Locked idle: periodic 500ms keep-pinning ──
        if self.state == SessionState.LOCKED_IDLE:
            self._idle_push_accum_s += dt
            if self._idle_push_accum_s >= IDLE_KEEPALIVE_INTERVAL_S:
                self._idle_push_accum_s = 0.0
                await self.guarded_push(
                    self.current_position.lat,
                    self.current_position.lng,
                    dt,
                )
                return True
            self._persist_state(force=False)
            return False

        self._idle_push_accum_s = 0.0
        cur = self.current_position

        # ── Stopping (smooth 1.0–1.5s deceleration) ──
        if self.state == SessionState.STOPPING:
            decel_rate = max(self._decel_ref_speed_kmh, 1.0) / DECEL_TIME_S
            self.current_speed_kmh = max(0.0, self.current_speed_kmh - decel_rate * dt)
            if self.current_speed_kmh <= 0.01 or self.bearing_deg is None:
                self.current_speed_kmh = 0.0
                self.bearing_deg = None
                self.state = SessionState.LOCKED_IDLE
                self._persist_state(force=True)
                await self._emit("status", self.snapshot())
                return False

            step_m = (self.current_speed_kmh / 3.6) * dt
            new_lat, new_lng = destination_point(cur.lat, cur.lng, self.bearing_deg, step_m)
            await self.guarded_push(new_lat, new_lng, dt)
            await self._emit("status", self.snapshot())
            return True

        # ── Keyboard walking (8-direction geodesic, zero lateral drift) ──
        if self.state == SessionState.WALKING_KEYBOARD:
            if self.bearing_deg is None:
                self._enter_stopping()
                return False
            desired = self._desired_cruise_speed_kmh(dt)
            accel_rate = max(self.target_speed_kmh, 1.0) / ACCEL_TIME_S
            decel_rate = max(self.current_speed_kmh, self.target_speed_kmh, 1.0) / DECEL_TIME_S
            if self.current_speed_kmh < desired:
                self.current_speed_kmh = min(desired, self.current_speed_kmh + accel_rate * dt)
            else:
                self.current_speed_kmh = max(desired, self.current_speed_kmh - decel_rate * dt)
            self.current_speed_kmh = clamp_speed_kmh(self.current_speed_kmh)

            if self.current_speed_kmh <= 0.0:
                return False

            step_m = (self.current_speed_kmh / 3.6) * dt
            new_lat, new_lng = destination_point(cur.lat, cur.lng, self.bearing_deg, step_m)
            await self.guarded_push(new_lat, new_lng, dt)
            await self._emit("status", self.snapshot())
            return True

        # ── Target walking (straight geodesic to pin, auto-brake & stop < 1.5m) ──
        if self.state == SessionState.WALKING_TARGET:
            target = self.target_position
            if target is None:
                self._enter_stopping()
                return False

            dist_m = haversine_m(cur.lat, cur.lng, target.lat, target.lng)
            if dist_m < TARGET_ARRIVAL_RADIUS_M:
                self.current_speed_kmh = 0.0
                self.target_position = None
                self.bearing_deg = None
                self.state = SessionState.LOCKED_IDLE
                self._persist_state(force=True)
                await self._emit("target_arrived", self.snapshot())
                await self._emit("status", self.snapshot())
                return False

            self.bearing_deg = bearing_deg(cur.lat, cur.lng, target.lat, target.lng)

            cruise_desired = self._desired_cruise_speed_kmh(dt)
            # Compute smooth braking envelope over DECEL_TIME_S so speed tapers
            # cleanly as the remaining distance approaches TARGET_ARRIVAL_RADIUS_M.
            target_mps = max(self.target_speed_kmh, 1.0) / 3.6
            decel_mps2 = target_mps / DECEL_TIME_S
            rem_to_stop = max(0.0, dist_m - (TARGET_ARRIVAL_RADIUS_M * 0.5))
            brake_speed_kmh = math.sqrt(2.0 * decel_mps2 * rem_to_stop) * 3.6
            # Maintain a gentle approach speed so we never stall outside 1.5m.
            approach_desired = min(cruise_desired, max(1.0, brake_speed_kmh))
            approach_desired = clamp_speed_kmh(approach_desired)

            accel_rate = max(self.target_speed_kmh, 1.0) / ACCEL_TIME_S
            decel_rate = max(self.current_speed_kmh, self.target_speed_kmh, 1.0) / DECEL_TIME_S
            if self.current_speed_kmh < approach_desired:
                self.current_speed_kmh = min(approach_desired, self.current_speed_kmh + accel_rate * dt)
            else:
                # Allow following the braking envelope so we don't overshoot
                self.current_speed_kmh = max(
                    approach_desired,
                    self.current_speed_kmh - max(decel_rate, (self.current_speed_kmh - approach_desired) / dt) * dt,
                )
            self.current_speed_kmh = clamp_speed_kmh(self.current_speed_kmh)

            if self.current_speed_kmh <= 0.0:
                return False

            step_m = (self.current_speed_kmh / 3.6) * dt
            # Prevent overshooting past the target pin
            if step_m >= dist_m:
                step_m = max(0.0, dist_m - 0.5)

            new_lat, new_lng = destination_point(cur.lat, cur.lng, self.bearing_deg, step_m)
            await self.guarded_push(new_lat, new_lng, dt)

            # Check arrival immediately after pushing the final step
            post_dist = haversine_m(new_lat, new_lng, target.lat, target.lng)
            if post_dist < TARGET_ARRIVAL_RADIUS_M:
                self.current_speed_kmh = 0.0
                self.target_position = None
                self.bearing_deg = None
                self.state = SessionState.LOCKED_IDLE
                self._persist_state(force=True)
                await self._emit("target_arrived", self.snapshot())

            await self._emit("status", self.snapshot())
            return True

        # ── Multi-point waypoint walking (smooth corners < 2.5m, brake at final < 1.5m) ──
        if self.state == SessionState.WALKING_WAYPOINTS:
            if not self.waypoints or self.waypoint_index >= len(self.waypoints):
                self._clear_waypoints()
                self.target_position = None
                self._enter_stopping()
                return False

            # Advance past any intermediate waypoint already within pass radius (no stop).
            while self.waypoint_index < len(self.waypoints) - 1:
                wp_cur = self.waypoints[self.waypoint_index]
                if (
                    haversine_m(cur.lat, cur.lng, wp_cur.lat, wp_cur.lng)
                    < WAYPOINT_PASS_RADIUS_M
                ):
                    self.waypoint_index += 1
                else:
                    break

            wp = self.waypoints[self.waypoint_index]
            is_final = self.waypoint_index == len(self.waypoints) - 1
            dist_to_wp = haversine_m(cur.lat, cur.lng, wp.lat, wp.lng)

            if is_final and dist_to_wp < TARGET_ARRIVAL_RADIUS_M:
                self.current_speed_kmh = 0.0
                self._clear_waypoints()
                self.target_position = None
                self.bearing_deg = None
                self.state = SessionState.LOCKED_IDLE
                self._persist_state(force=True)
                await self._emit("waypoints_completed", self.snapshot())
                await self._emit("status", self.snapshot())
                return False

            self.target_position = wp
            self.bearing_deg = bearing_deg(cur.lat, cur.lng, wp.lat, wp.lng)

            # Brake ONLY as the total remaining path distance approaches the final waypoint.
            remaining_total_m = self.waypoint_remaining_m()
            if remaining_total_m is None:
                remaining_total_m = dist_to_wp

            cruise_desired = self._desired_cruise_speed_kmh(dt)
            target_mps = max(self.target_speed_kmh, 1.0) / 3.6
            decel_mps2 = target_mps / DECEL_TIME_S
            rem_to_stop = max(0.0, remaining_total_m - (TARGET_ARRIVAL_RADIUS_M * 0.5))
            brake_speed_kmh = math.sqrt(2.0 * decel_mps2 * rem_to_stop) * 3.6
            approach_desired = clamp_speed_kmh(min(cruise_desired, max(1.0, brake_speed_kmh)))

            accel_rate = max(self.target_speed_kmh, 1.0) / ACCEL_TIME_S
            decel_rate = max(self.current_speed_kmh, self.target_speed_kmh, 1.0) / DECEL_TIME_S
            if self.current_speed_kmh < approach_desired:
                self.current_speed_kmh = min(
                    approach_desired, self.current_speed_kmh + accel_rate * dt,
                )
            else:
                self.current_speed_kmh = max(
                    approach_desired,
                    self.current_speed_kmh
                    - max(decel_rate, (self.current_speed_kmh - approach_desired) / dt) * dt,
                )
            self.current_speed_kmh = clamp_speed_kmh(self.current_speed_kmh)

            if self.current_speed_kmh <= 0.0:
                return False

            # Move smoothly along polyline segments up to step_m; chord length <= step_m
            # by the spherical triangle inequality, preserving the Haversine step guard.
            step_m = (self.current_speed_kmh / 3.6) * dt
            pos_lat, pos_lng = cur.lat, cur.lng
            budget_m = step_m
            while budget_m > 1e-6 and self.waypoint_index < len(self.waypoints):
                seg_wp = self.waypoints[self.waypoint_index]
                seg_is_final = self.waypoint_index == len(self.waypoints) - 1
                seg_dist = haversine_m(pos_lat, pos_lng, seg_wp.lat, seg_wp.lng)
                if not seg_is_final and seg_dist < WAYPOINT_PASS_RADIUS_M:
                    self.waypoint_index += 1
                    continue
                if seg_dist > 1e-6:
                    self.bearing_deg = bearing_deg(pos_lat, pos_lng, seg_wp.lat, seg_wp.lng)
                if seg_is_final:
                    move_m = min(budget_m, max(0.0, seg_dist - 0.5))
                    if move_m > 0.0 and self.bearing_deg is not None:
                        pos_lat, pos_lng = destination_point(
                            pos_lat, pos_lng, self.bearing_deg, move_m,
                        )
                    budget_m = 0.0
                    break
                if budget_m >= seg_dist:
                    pos_lat, pos_lng = seg_wp.lat, seg_wp.lng
                    budget_m -= seg_dist
                    self.waypoint_index += 1
                else:
                    pos_lat, pos_lng = destination_point(
                        pos_lat, pos_lng, self.bearing_deg, budget_m,
                    )
                    budget_m = 0.0
                    if (
                        haversine_m(pos_lat, pos_lng, seg_wp.lat, seg_wp.lng)
                        < WAYPOINT_PASS_RADIUS_M
                    ):
                        self.waypoint_index += 1
                    break

            await self.guarded_push(pos_lat, pos_lng, dt)

            # Re-sync active waypoint pointer & check final arrival
            while self.waypoint_index < len(self.waypoints) - 1:
                next_wp = self.waypoints[self.waypoint_index]
                if (
                    haversine_m(pos_lat, pos_lng, next_wp.lat, next_wp.lng)
                    < WAYPOINT_PASS_RADIUS_M
                ):
                    self.waypoint_index += 1
                else:
                    break

            active_wp = self.waypoints[self.waypoint_index]
            if self.waypoint_index == len(self.waypoints) - 1:
                post_dist = haversine_m(pos_lat, pos_lng, active_wp.lat, active_wp.lng)
                if post_dist < TARGET_ARRIVAL_RADIUS_M:
                    self.current_speed_kmh = 0.0
                    self._clear_waypoints()
                    self.target_position = None
                    self.bearing_deg = None
                    self.state = SessionState.LOCKED_IDLE
                    self._persist_state(force=True)
                    await self._emit("waypoints_completed", self.snapshot())
                    await self._emit("status", self.snapshot())
                    return True

            self.target_position = active_wp
            self.bearing_deg = bearing_deg(pos_lat, pos_lng, active_wp.lat, active_wp.lng)
            await self._emit("status", self.snapshot())
            return True

        return False

    # ── Internal loop & persistence ──────────────────────────

    def _start_loop(self) -> None:
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._loop_task = asyncio.create_task(self._run_loop())

    async def _run_loop(self) -> None:
        last_t = time.monotonic()
        try:
            while self.is_locked:
                await asyncio.sleep(TICK_INTERVAL_S)
                now = time.monotonic()
                dt = now - last_t
                last_t = now
                try:
                    await self.step(dt)
                except StepGuardViolationError as exc:
                    # Guard rejected an invalid jump; halt movement immediately and notify UI
                    self.target_position = None
                    self._clear_waypoints()
                    self.current_speed_kmh = 0.0
                    self.bearing_deg = None
                    if self.state != SessionState.DISCONNECTED:
                        self.state = SessionState.LOCKED_IDLE
                    await self._emit("guard_blocked", {"error": str(exc)})
                    await self._emit("status", self.snapshot())
                except DeviceLostError:
                    # Already transitioned to DISCONNECTED inside _handle_connection_failure
                    return
                except Exception as exc:
                    logger.exception("Unexpected error in WalkEngine loop: %s", exc)
                    await self._handle_connection_failure(exc)
                    return
        except asyncio.CancelledError:
            raise

    async def _handle_connection_failure(self, exc: Exception) -> None:
        reason = (
            getattr(exc, "reason", None)
            or DeviceLostError.REASON_UNKNOWN
        )
        msg = str(exc) or "裝置連線中斷"
        logger.warning(
            "Connection failure on %s (reason=%s): %s — stopping immediately (no auto-reconnect)",
            self.udid, reason, msg,
        )
        self.state = SessionState.DISCONNECTED
        self.target_position = None
        self._clear_waypoints()
        self.current_speed_kmh = 0.0
        self.bearing_deg = None
        self.last_error = msg
        self._persist_state(force=True)

        if self._on_disconnect is not None:
            try:
                await self._on_disconnect(self.udid, reason, msg)
            except Exception:
                logger.exception("on_disconnect callback failed for %s", self.udid)

    def _persist_state(self, *, force: bool = False) -> None:
        if self.current_position is None:
            return
        now = time.monotonic()
        if not force:
            if not self._dirty_state:
                return
            if now - self._last_persist_monotonic < STATE_PERSIST_INTERVAL_S:
                return
        payload = {
            "lat": round(self.current_position.lat, 7),
            "lng": round(self.current_position.lng, 7),
            "start_lat": round(self.start_position.lat, 7) if self.start_position else None,
            "start_lng": round(self.start_position.lng, 7) if self.start_position else None,
            "udid": self.udid,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if safe_write_json(self._state_file, payload):
            self._last_persist_monotonic = now
            self._dirty_state = False

    async def _emit(self, event_type: str, data: dict) -> None:
        if self._on_event is None:
            return
        try:
            await self._on_event(event_type, data)
        except Exception:
            logger.debug("WalkEngine event emit %s failed", event_type, exc_info=True)
