"""Comprehensive unit tests for WalkSim-iOS backend (Pure USB + Waypoint Route).

Covers:
1. Unlocked/Locked state machine & complete absence of teleport / Wi-Fi routes.
2. Hard speed ceiling (18.0 km/h) and unconditional clamp.
3. 1.0–1.5s smooth linear acceleration and deceleration curves.
4. ±0.5 km/h smooth low-frequency cruise fluctuation (never > 18.0) & zero lateral drift.
5. Map-click straight-line walking, < 1.5m auto-stop, and keyboard takeover.
6. Multi-point Waypoint Route: zero teleport approach, > 500m confirmation guard,
   smooth intermediate cornering (< 2.5m without stopping to 0), final braking stop,
   single-pass & round-trip (strictly finite; no infinite loop), keyboard/pause takeover.
7. Haversine single-step displacement guard (1.15x tolerance) blocking jumps.
8. Immediate stop on USB disconnect and zero background auto-reconnect.
9. Pure-USB discovery filter & mandatory Windows administrator privilege check (HTTP 403).
10. Restore real location 150m confirmation guard (force=False vs force=True).
11. Atomic state.json read/write and browser WebSocket disconnect -> pause in place.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure backend directory is importable
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import main as backend_main
from api import device as device_api
from api import websocket as ws_api
from config import (
    DEFAULT_SPEED_KMH,
    MAX_SPEED_KMH,
    RESTORE_CONFIRM_DISTANCE_M,
    STEP_GUARD_TOLERANCE,
    TARGET_ARRIVAL_RADIUS_M,
    WAYPOINT_FAR_START_CONFIRM_M,
    WAYPOINT_PASS_RADIUS_M,
)
from core.device_manager import DeviceManager, _ActiveConnection
from core.walk_engine import (
    StepGuardViolationError,
    WalkEngine,
    bearing_deg,
    clamp_speed_kmh,
    destination_point,
    haversine_m,
    load_saved_state,
)
from models.schemas import Coordinate, SessionState, WaypointWalkRequest
from services.location_service import (
    DeviceLostError,
    DvtLocationService,
    LegacyLocationService,
    LocationService,
)


class FakeLocationService(LocationService):
    """In-memory mock LocationService recording every set/clear call."""

    def __init__(self) -> None:
        self.history: list[tuple[float, float]] = []
        self.clear_count: int = 0
        self.fail_next_set: Exception | None = None

    async def set(self, lat: float, lng: float) -> None:
        if self.fail_next_set is not None:
            exc = self.fail_next_set
            self.fail_next_set = None
            raise exc
        self.history.append((lat, lng))

    async def clear(self) -> None:
        self.clear_count += 1


async def asgi_request(
    app,
    method: str,
    path: str,
    body: dict | None = None,
) -> tuple[int, dict | str]:
    """Minimal ASGI HTTP caller (no httpx dependency required)."""
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [(b"host", b"127.0.0.1:8000")]
    if body is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(raw_body)).encode("ascii")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }

    body_sent = False
    status_code = 500
    response_chunks: list[bytes] = []

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            response_chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    text = b"".join(response_chunks).decode("utf-8", errors="replace")
    try:
        return status_code, json.loads(text)
    except json.JSONDecodeError:
        return status_code, text


class TestGeodesicAndSpeedLimits(unittest.TestCase):
    def test_speed_hard_cap_and_clamp(self):
        self.assertEqual(MAX_SPEED_KMH, 18.0)
        self.assertEqual(DEFAULT_SPEED_KMH, 18.0)
        self.assertEqual(clamp_speed_kmh(15.0), 15.0)
        self.assertEqual(clamp_speed_kmh(18.0), 18.0)
        self.assertEqual(clamp_speed_kmh(18.01), 18.0)
        self.assertEqual(clamp_speed_kmh(120.0), 18.0)
        self.assertEqual(clamp_speed_kmh(-10.0), 0.0)
        self.assertEqual(clamp_speed_kmh(float("nan")), 0.0)
        self.assertEqual(clamp_speed_kmh(float("inf")), 0.0)

    def test_destination_and_haversine_zero_lateral_drift(self):
        lat0, lng0 = 25.0375, 121.5637
        lat1, lng1 = destination_point(lat0, lng0, 90.0, 100.0)
        dist = haversine_m(lat0, lng0, lat1, lng1)
        self.assertAlmostEqual(dist, 100.0, delta=0.05)
        # Moving due East from Northern Hemisphere keeps forward azimuth ~90 deg
        b = bearing_deg(lat0, lng0, lat1, lng1)
        self.assertAlmostEqual(b, 90.0, delta=0.01)


class TestWalkEnginePhysicsAndSafety(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.state_file = Path(self._tmpdir.name) / "state.json"
        self.fake_loc = FakeLocationService()
        self.events: list[tuple[str, dict]] = []
        self.disconnects: list[tuple[str, str, str]] = []

        async def _on_event(evt: str, data: dict) -> None:
            self.events.append((evt, data))

        async def _on_disconnect(udid: str, reason: str, msg: str) -> None:
            self.disconnects.append((udid, reason, msg))

        self.engine = WalkEngine(
            "TEST-UDID-001",
            self.fake_loc,
            on_event=_on_event,
            on_disconnect=_on_disconnect,
            state_file=self.state_file,
            rng=random.Random(42),
        )

    async def asyncTearDown(self) -> None:
        await self.engine.stop_loop()
        self._tmpdir.cleanup()

    async def test_lock_once_and_state_json_persistence(self):
        self.assertEqual(self.engine.state, SessionState.UNLOCKED)
        self.assertFalse(self.engine.is_locked)

        # Cannot walk before locking
        with self.assertRaises(RuntimeError):
            self.engine.set_target(25.038, 121.564)
        with self.assertRaises(RuntimeError):
            self.engine.set_keyboard_input(90.0, True)

        await self.engine.lock_start(25.0375, 121.5637, start_loop=False)
        self.assertEqual(self.engine.state, SessionState.LOCKED_IDLE)
        self.assertTrue(self.engine.is_locked)
        self.assertEqual(len(self.fake_loc.history), 1)

        # Second lock must be rejected (no teleport)
        with self.assertRaises(RuntimeError):
            await self.engine.lock_start(25.1000, 121.6000, start_loop=False)
        self.assertEqual(len(self.fake_loc.history), 1)

        # state.json persisted atomically
        saved = load_saved_state(self.state_file)
        self.assertIsNotNone(saved)
        self.assertAlmostEqual(saved["lat"], 25.0375, places=6)
        self.assertAlmostEqual(saved["lng"], 121.5637, places=6)

    async def test_smooth_acceleration_and_deceleration_1_to_1_5s(self):
        await self.engine.lock_start(25.0375, 121.5637, speed_kmh=15.0, start_loop=False)
        self.engine.set_keyboard_input(0.0, True)  # Due North

        dt = 0.25
        speeds_up: list[float] = []
        for _ in range(8):  # 2.0s total
            await self.engine.step(dt)
            speeds_up.append(self.engine.current_speed_kmh)

        # Tick 1 (0.25s) must NOT jump straight to 15.0 km/h
        self.assertGreater(speeds_up[0], 0.0)
        self.assertLess(speeds_up[0], 5.0)
        # At t=1.0s (index 3) still ramping (~12 km/h); reaches cruise by t=1.25-1.5s (index 4-5)
        self.assertLess(speeds_up[3], 14.5)
        self.assertGreaterEqual(speeds_up[5], 14.4)
        self.assertLessEqual(speeds_up[5], 15.6)

        # Release key -> smooth deceleration over 1.0–1.5s
        self.engine.set_keyboard_input(None, False)
        self.assertEqual(self.engine.state, SessionState.STOPPING)

        decel_steps = 0
        decel_speeds: list[float] = []
        while self.engine.state == SessionState.STOPPING and decel_steps < 12:
            await self.engine.step(dt)
            decel_steps += 1
            decel_speeds.append(self.engine.current_speed_kmh)

        decel_time = decel_steps * dt
        self.assertEqual(self.engine.state, SessionState.LOCKED_IDLE)
        self.assertEqual(self.engine.current_speed_kmh, 0.0)
        self.assertGreaterEqual(decel_time, 1.0)
        self.assertLessEqual(decel_time, 1.75)
        # Speed decreased monotonically
        for a, b in zip(decel_speeds, decel_speeds[1:]):
            self.assertGreaterEqual(a, b)

    async def test_cruise_fluctuation_bounds_max_18_and_zero_lateral_drift(self):
        # Test at 15.0 km/h for ±0.5 fluctuation and zero lateral offset (due North)
        await self.engine.lock_start(25.0375, 121.5637, speed_kmh=15.0, start_loop=False)
        self.engine.set_keyboard_input(0.0, True)

        dt = 0.25
        cruise_speeds: list[float] = []
        for i in range(80):  # 20 seconds
            await self.engine.step(dt)
            if i >= 10:  # after initial 1.25s ramp-up
                cruise_speeds.append(self.engine.current_speed_kmh)

        self.assertTrue(all(14.5 - 1e-6 <= s <= 15.5 + 1e-6 for s in cruise_speeds))
        # Must show low-frequency variation (not flat constant)
        self.assertGreater(max(cruise_speeds) - min(cruise_speeds), 0.05)
        # Adjacent tick changes are smooth (low-frequency)
        max_tick_delta = max(abs(b - a) for a, b in zip(cruise_speeds, cruise_speeds[1:]))
        self.assertLess(max_tick_delta, 0.25)

        # Going due North: longitude must remain identical (zero lateral drift!)
        for _lat, lng in self.fake_loc.history:
            self.assertAlmostEqual(lng, 121.5637, places=9)

        # Now set speed above cap -> clamped to 18.0; cruise fluctuation MUST NEVER exceed 18.0
        clamped = self.engine.set_speed(30.0)
        self.assertEqual(clamped, MAX_SPEED_KMH)
        for _ in range(80):
            await self.engine.step(dt)
            self.assertLessEqual(self.engine.current_speed_kmh, MAX_SPEED_KMH)

    async def test_map_target_walk_auto_stop_and_keyboard_takeover(self):
        start_lat, start_lng = 25.0375, 121.5637
        await self.engine.lock_start(start_lat, start_lng, speed_kmh=18.0, start_loop=False)

        # Target 25m due North
        tgt_lat, tgt_lng = destination_point(start_lat, start_lng, 0.0, 25.0)
        self.engine.set_target(tgt_lat, tgt_lng)
        self.assertEqual(self.engine.state, SessionState.WALKING_TARGET)

        dt = 0.25
        for _ in range(120):
            await self.engine.step(dt)
            if self.engine.state == SessionState.LOCKED_IDLE:
                break

        self.assertEqual(self.engine.state, SessionState.LOCKED_IDLE)
        self.assertIsNone(self.engine.target_position)
        self.assertEqual(self.engine.current_speed_kmh, 0.0)
        final_dist = haversine_m(
            self.engine.current_position.lat,
            self.engine.current_position.lng,
            tgt_lat,
            tgt_lng,
        )
        self.assertLess(final_dist, TARGET_ARRIVAL_RADIUS_M)
        # Zero lateral drift on target walk
        self.assertAlmostEqual(self.engine.current_position.lng, start_lng, places=9)

        # Now set another target and press keyboard key -> immediate takeover & target cleared
        tgt2_lat, tgt2_lng = destination_point(
            self.engine.current_position.lat, self.engine.current_position.lng, 90.0, 50.0,
        )
        self.engine.set_target(tgt2_lat, tgt2_lng)
        self.assertIsNotNone(self.engine.target_position)
        self.engine.set_keyboard_input(180.0, True)
        self.assertEqual(self.engine.state, SessionState.WALKING_KEYBOARD)
        self.assertIsNone(self.engine.target_position)
        self.assertEqual(self.engine.bearing_deg, 180.0)

    async def test_haversine_step_guard_blocks_jump(self):
        await self.engine.lock_start(25.0375, 121.5637, speed_kmh=18.0, start_loop=False)
        before_count = len(self.fake_loc.history)

        # Valid 0.25s step at 18 km/h (1.25m <= 1.4375m) succeeds
        ok_lat, ok_lng = destination_point(25.0375, 121.5637, 0.0, 1.25)
        await self.engine.guarded_push(ok_lat, ok_lng, dt=0.25)
        self.assertEqual(len(self.fake_loc.history), before_count + 1)

        # Injected jump exceeding 1.15x tolerance (3.0m in 0.25s) MUST be rejected & logged as ERROR
        bad_lat, bad_lng = destination_point(ok_lat, ok_lng, 0.0, 3.0)
        with self.assertLogs("walksim.engine", level="ERROR") as log_ctx:
            with self.assertRaises(StepGuardViolationError):
                await self.engine.guarded_push(bad_lat, bad_lng, dt=0.25)
        # Device location_service.set was NOT called for the blocked jump
        self.assertEqual(len(self.fake_loc.history), before_count + 1)
        self.assertAlmostEqual(self.engine.current_position.lat, ok_lat, places=9)
        self.assertIsNotNone(self.engine.last_error)
        self.assertIn("guard blocked jump", self.engine.last_error)
        self.assertTrue(
            any("Anti-teleport guard rejected push" in m for m in log_ctx.output),
            f"Expected ERROR log for guard violation, got: {log_ctx.output}",
        )

    async def test_run_loop_halts_and_emits_guard_blocked_on_step_violation(self):
        await self.engine.lock_start(25.0375, 121.5637, speed_kmh=18.0, start_loop=False)
        self.engine.set_keyboard_input(0.0, True)
        self.engine.current_speed_kmh = 15.0

        async def _injected_bad_step(dt: float) -> bool:
            bad_lat, bad_lng = destination_point(
                self.engine.current_position.lat,
                self.engine.current_position.lng,
                0.0,
                50.0,
            )
            await self.engine.guarded_push(bad_lat, bad_lng, dt)
            return True

        with patch.object(self.engine, "step", side_effect=_injected_bad_step), \
             patch("core.walk_engine.TICK_INTERVAL_S", 0.02), \
             self.assertLogs("walksim.engine", level="ERROR"):
            self.engine._start_loop()
            await asyncio.sleep(0.08)
            await self.engine.stop_loop()

        self.assertEqual(self.engine.state, SessionState.LOCKED_IDLE)
        self.assertEqual(self.engine.current_speed_kmh, 0.0)
        self.assertIsNone(self.engine.bearing_deg)
        self.assertIsNone(self.engine.target_position)
        self.assertEqual(len(self.fake_loc.history), 1)  # Only initial lock_start
        event_types = [evt for evt, _ in self.events]
        self.assertIn("guard_blocked", event_types)
        self.assertIn("status", event_types)

    async def test_disconnect_stops_immediately_with_no_retry(self):
        await self.engine.lock_start(25.0375, 121.5637, speed_kmh=15.0, start_loop=False)
        tgt_lat, tgt_lng = destination_point(25.0375, 121.5637, 0.0, 100.0)
        self.engine.set_target(tgt_lat, tgt_lng)

        self.fake_loc.fail_next_set = DeviceLostError(
            "USB cable unplugged", reason=DeviceLostError.REASON_USB_GONE,
        )
        with self.assertRaises(DeviceLostError):
            await self.engine.step(0.25)

        self.assertEqual(self.engine.state, SessionState.DISCONNECTED)
        self.assertIsNone(self.engine.target_position)
        self.assertEqual(self.engine.current_speed_kmh, 0.0)
        self.assertEqual(len(self.disconnects), 1)
        self.assertEqual(self.disconnects[0][1], DeviceLostError.REASON_USB_GONE)

    async def test_waypoint_route_smooth_cornering_without_stop_and_final_brake(self):
        start_lat, start_lng = 25.0375, 121.5637
        await self.engine.lock_start(start_lat, start_lng, speed_kmh=18.0, start_loop=False)

        # L-shaped route: 30m North -> 30m East
        wp1_lat, wp1_lng = destination_point(start_lat, start_lng, 0.0, 30.0)
        wp2_lat, wp2_lng = destination_point(wp1_lat, wp1_lng, 90.0, 30.0)
        self.engine.set_waypoints(
            [Coordinate(lat=wp1_lat, lng=wp1_lng), Coordinate(lat=wp2_lat, lng=wp2_lng)],
            round_trip=False,
        )
        self.assertEqual(self.engine.state, SessionState.WALKING_WAYPOINTS)
        self.assertEqual(len(self.engine.waypoints), 2)

        dt = 0.25
        speed_at_corner_switch: float | None = None
        prev_idx = 0
        for _ in range(200):
            await self.engine.step(dt)
            self.assertLessEqual(self.engine.current_speed_kmh, MAX_SPEED_KMH)
            if prev_idx == 0 and self.engine.waypoint_index == 1 and speed_at_corner_switch is None:
                speed_at_corner_switch = self.engine.current_speed_kmh
            prev_idx = self.engine.waypoint_index
            if self.engine.state == SessionState.LOCKED_IDLE:
                break

        # Must turn smoothly at intermediate waypoint without braking to 0
        self.assertIsNotNone(speed_at_corner_switch)
        self.assertGreater(speed_at_corner_switch, 10.0)

        # Must brake and stop cleanly at final waypoint
        self.assertEqual(self.engine.state, SessionState.LOCKED_IDLE)
        self.assertEqual(self.engine.current_speed_kmh, 0.0)
        self.assertEqual(self.engine.waypoints, [])
        final_dist = haversine_m(
            self.engine.current_position.lat,
            self.engine.current_position.lng,
            wp2_lat,
            wp2_lng,
        )
        self.assertLess(final_dist, TARGET_ARRIVAL_RADIUS_M)
        self.assertTrue(any(evt == "waypoints_completed" for evt, _ in self.events))

    async def test_waypoint_route_round_trip_reverses_and_stops_finitely(self):
        start_lat, start_lng = 25.0375, 121.5637
        await self.engine.lock_start(start_lat, start_lng, speed_kmh=18.0, start_loop=False)

        wp1_lat, wp1_lng = destination_point(start_lat, start_lng, 0.0, 15.0)
        wp2_lat, wp2_lng = destination_point(wp1_lat, wp1_lng, 0.0, 15.0)
        seq = self.engine.set_waypoints(
            [Coordinate(lat=wp1_lat, lng=wp1_lng), Coordinate(lat=wp2_lat, lng=wp2_lng)],
            round_trip=True,
        )
        # [W0, W1] with round_trip -> [W0, W1, W0] (strictly finite; never loops)
        self.assertEqual(len(seq), 3)
        self.assertAlmostEqual(seq[2].lat, wp1_lat, places=6)
        self.assertAlmostEqual(seq[2].lng, wp1_lng, places=6)

        for _ in range(240):
            await self.engine.step(0.25)
            if self.engine.state == SessionState.LOCKED_IDLE:
                break

        # Must have returned to W0 and stopped permanently
        self.assertEqual(self.engine.state, SessionState.LOCKED_IDLE)
        self.assertEqual(self.engine.current_speed_kmh, 0.0)
        dist_to_w0 = haversine_m(
            self.engine.current_position.lat,
            self.engine.current_position.lng,
            wp1_lat,
            wp1_lng,
        )
        self.assertLess(dist_to_w0, TARGET_ARRIVAL_RADIUS_M)
        # Ensure WaypointWalkRequest has no infinite loop field
        self.assertNotIn("loop", WaypointWalkRequest.model_fields)

    async def test_waypoint_route_aborted_immediately_by_keyboard_and_pause(self):
        start_lat, start_lng = 25.0375, 121.5637
        await self.engine.lock_start(start_lat, start_lng, speed_kmh=15.0, start_loop=False)
        wp1_lat, wp1_lng = destination_point(start_lat, start_lng, 0.0, 60.0)
        wp2_lat, wp2_lng = destination_point(wp1_lat, wp1_lng, 90.0, 60.0)

        self.engine.set_waypoints(
            [Coordinate(lat=wp1_lat, lng=wp1_lng), Coordinate(lat=wp2_lat, lng=wp2_lng)],
            round_trip=False,
        )
        await self.engine.step(0.25)
        self.assertEqual(self.engine.state, SessionState.WALKING_WAYPOINTS)

        # Pressing WASD immediately cancels waypoint route and hands over manual control
        self.engine.set_keyboard_input(270.0, True)
        self.assertEqual(self.engine.state, SessionState.WALKING_KEYBOARD)
        self.assertEqual(self.engine.waypoints, [])
        self.assertIsNone(self.engine.target_position)
        self.assertEqual(self.engine.bearing_deg, 270.0)

        # Restart waypoint route and hit pause (Space) -> cancels waypoints & enters STOPPING
        self.engine.set_waypoints(
            [Coordinate(lat=wp1_lat, lng=wp1_lng), Coordinate(lat=wp2_lat, lng=wp2_lng)],
            round_trip=False,
        )
        await self.engine.step(0.25)
        self.engine.pause()
        self.assertEqual(self.engine.waypoints, [])
        self.assertIsNone(self.engine.target_position)
        self.assertIn(self.engine.state, (SessionState.STOPPING, SessionState.LOCKED_IDLE))

    async def test_waypoint_route_usb_disconnect_stops_immediately(self):
        start_lat, start_lng = 25.0375, 121.5637
        await self.engine.lock_start(start_lat, start_lng, speed_kmh=15.0, start_loop=False)
        wp1_lat, wp1_lng = destination_point(start_lat, start_lng, 0.0, 80.0)
        self.engine.set_waypoints([Coordinate(lat=wp1_lat, lng=wp1_lng)])

        self.fake_loc.fail_next_set = DeviceLostError(
            "USB cable unplugged", reason=DeviceLostError.REASON_USB_GONE,
        )
        with self.assertRaises(DeviceLostError):
            await self.engine.step(0.25)

        self.assertEqual(self.engine.state, SessionState.DISCONNECTED)
        self.assertEqual(self.engine.waypoints, [])
        self.assertEqual(self.engine.current_speed_kmh, 0.0)


class TestNoAutoReconnectInCoreModules(unittest.IsolatedAsyncioTestCase):
    async def test_no_watchdog_or_reconnect_helpers_exist(self):
        self.assertFalse(hasattr(DeviceManager, "full_reconnect"))
        self.assertFalse(hasattr(DeviceManager, "get_fresh_dvt_provider"))
        self.assertFalse(hasattr(DvtLocationService, "_reconnect"))
        self.assertFalse(hasattr(device_api, "_per_tunnel_watchdog"))
        self.assertFalse(hasattr(device_api, "_attempt_tunnel_restart"))
        self.assertFalse(hasattr(backend_main, "_usbmux_presence_watchdog"))

    async def test_dvt_location_service_fails_fast_without_reconnect(self):
        fake_sim = MagicMock()
        fake_sim.connect = AsyncMock()
        fake_sim.set = AsyncMock(side_effect=ConnectionResetError("socket dropped"))
        fake_dvt = MagicMock()

        svc = DvtLocationService(fake_dvt)
        svc._location_sim = fake_sim

        with self.assertRaises(DeviceLostError):
            await svc.set(25.0, 121.5)
        self.assertEqual(fake_sim.set.await_count, 1)

    async def test_legacy_location_service_fails_fast_without_retry(self):
        fake_lockdown = MagicMock()
        fake_lockdown.start_lockdown_developer_service = AsyncMock(
            side_effect=OSError("usb gone")
        )
        svc = LegacyLocationService(fake_lockdown)

        with self.assertRaises(DeviceLostError):
            await svc.set(25.0, 121.5)
        self.assertEqual(fake_lockdown.start_lockdown_developer_service.await_count, 1)


class TestApiContractsPermissionsRestoreAndWs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.state_file = Path(self._tmpdir.name) / "state.json"

        # Reset global app_state cleanly for each test
        self._orig_state = backend_main.app_state
        backend_main.app_state = backend_main.AppState(state_file=self.state_file)
        ws_api._connections.clear()

        # Attach a mock connected USB device with FakeLocationService
        self.udid = "00008120-0011223344556677"
        self.fake_loc = FakeLocationService()
        conn = _ActiveConnection(
            udid=self.udid,
            lockdown=MagicMock(),
            ios_version="17.5",
            connection_type="USB",
            name="Test iPhone",
            location_service=self.fake_loc,
        )
        backend_main.app_state.device_manager._connections[self.udid] = conn
        backend_main.app_state.active_udid = self.udid

    async def asyncTearDown(self) -> None:
        if backend_main.app_state.walk_engine is not None:
            await backend_main.app_state.walk_engine.stop_loop()
        ws_api._connections.clear()
        backend_main.app_state = self._orig_state
        self._tmpdir.cleanup()

    async def test_no_teleport_wifi_or_excluded_routes_registered(self):
        paths = set(backend_main.app.openapi()["paths"].keys())
        location_paths = {p for p in paths if p.startswith("/api/location/")}
        expected_location_paths = {
            "/api/location/status",
            "/api/location/lock",
            "/api/location/target",
            "/api/location/waypoints",
            "/api/location/keyboard",
            "/api/location/speed",
            "/api/location/pause",
            "/api/location/restore",
        }
        self.assertEqual(location_paths, expected_location_paths)

        # Ensure only allowed top-level API prefixes exist
        api_prefixes = {
            "/".join(p.split("/")[:3]) for p in paths if p.startswith("/api/")
        }
        self.assertEqual(
            api_prefixes,
            {"/api/device", "/api/location", "/api/system", "/api/health"},
        )

        for forbidden_path in (
            "/api/location/teleport",
            "/api/location/set",
            "/api/location/jump",
            "/api/teleport",
            "/api/route/start",
            "/api/device/wifi/tunnel/start",
            "/api/device/wifi/tunnel/start-and-connect",
            "/api/device/wifi/diagnose",
            "/api/device/wifi/scan",
        ):
            status, _ = await asgi_request(
                backend_main.app, "POST", forbidden_path, {"lat": 25.0, "lng": 121.5},
            )
            self.assertEqual(status, 404, f"Expected 404 for forbidden route {forbidden_path}")

        # Ensure no registered route path contains teleport/jump/route/geocode/bookmark/gpx/wifi
        for path in paths:
            lower = path.lower()
            for banned in ("teleport", "jump", "route", "geocode", "bookmark", "gpx", "wifi"):
                self.assertNotIn(banned, lower, f"Banned route keyword {banned!r} found in {path}")

    async def test_api_lock_rejects_second_lock_and_clamps_speed(self):
        # Before lock -> target & keyboard rejected
        st, _ = await asgi_request(
            backend_main.app, "POST", "/api/location/target", {"lat": 25.038, "lng": 121.564},
        )
        self.assertEqual(st, 400)

        # Lock start succeeds
        st, data = await asgi_request(
            backend_main.app,
            "POST",
            "/api/location/lock",
            {"lat": 25.0375, "lng": 121.5637, "speed_kmh": 50.0},
        )
        self.assertEqual(st, 200)
        self.assertEqual(data["status"], "locked")
        self.assertEqual(data["session"]["target_speed_kmh"], 18.0)

        # Second lock is rejected (HTTP 409)
        st2, data2 = await asgi_request(
            backend_main.app,
            "POST",
            "/api/location/lock",
            {"lat": 25.1, "lng": 121.6},
        )
        self.assertEqual(st2, 409)
        self.assertEqual(data2["detail"]["code"], "already_locked")

        # Speed API clamps 25.0 km/h -> 18.0 km/h and -5.0 km/h -> 0.0 km/h
        st3, data3 = await asgi_request(
            backend_main.app, "POST", "/api/location/speed", {"speed_kmh": 25.0},
        )
        self.assertEqual(st3, 200)
        self.assertEqual(data3["target_speed_kmh"], 18.0)
        self.assertTrue(data3["clamped"])
        self.assertEqual(data3["session"]["target_speed_kmh"], 18.0)

        st3b, data3b = await asgi_request(
            backend_main.app, "POST", "/api/location/speed", {"speed_kmh": -5.0},
        )
        self.assertEqual(st3b, 200)
        self.assertEqual(data3b["target_speed_kmh"], 0.0)
        self.assertTrue(data3b["clamped"])
        self.assertEqual(data3b["session"]["target_speed_kmh"], 0.0)

        # Saved state endpoint reads state.json
        st4, saved = await asgi_request(backend_main.app, "GET", "/api/system/saved-state")
        self.assertEqual(st4, 200)
        self.assertTrue(saved["exists"])
        self.assertAlmostEqual(saved["state"]["lat"], 25.0375, places=6)

    async def test_usb_connect_blocked_without_windows_admin(self):
        with patch.object(device_api.privileges, "is_admin", return_value=False), \
             patch.object(device_api.sys, "platform", "win32"):
            st_info, info = await asgi_request(backend_main.app, "GET", "/api/system/info")
            self.assertEqual(st_info, 200)
            self.assertFalse(info["is_admin"])
            self.assertTrue(info["requires_admin"])

            st, body = await asgi_request(
                backend_main.app, "POST", f"/api/device/{self.udid}/connect",
            )
            self.assertEqual(st, 403)
            self.assertEqual(body["detail"]["code"], "admin_required")
            self.assertIn("start.bat", body["detail"]["message"])
            self.assertIn("系統管理員", body["detail"]["message"])

    async def test_discover_devices_filters_to_usb_only(self):
        usb_raw = MagicMock(serial="USB-SERIAL-1", connection_type="USB")
        net_raw = MagicMock(serial="NET-SERIAL-2", connection_type="Network")
        fake_lockdown = MagicMock()
        fake_lockdown.all_values = {"DeviceName": "Test USB iPhone", "ProductVersion": "18.2"}
        fake_lockdown.get_developer_mode_status = AsyncMock(return_value=True)

        dm = DeviceManager()
        with patch("core.device_manager.list_devices", AsyncMock(return_value=[usb_raw, net_raw])), \
             patch("core.device_manager.create_using_usbmux", AsyncMock(return_value=fake_lockdown)):
            found = await dm.discover_devices()

        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].udid, "USB-SERIAL-1")
        self.assertEqual(found[0].connection_type, "USB")

    async def test_waypoints_api_500m_far_start_confirmation_and_no_teleport(self):
        start_lat, start_lng = 25.0375, 121.5637
        st, _ = await asgi_request(
            backend_main.app, "POST", "/api/location/lock", {"lat": start_lat, "lng": start_lng},
        )
        self.assertEqual(st, 200)
        eng = backend_main.app_state.walk_engine
        await eng.stop_loop()

        # First waypoint 700m away (> 500m threshold)
        far_lat, far_lng = destination_point(start_lat, start_lng, 0.0, 700.0)
        wp2_lat, wp2_lng = destination_point(far_lat, far_lng, 90.0, 100.0)
        payload = {
            "waypoints": [
                {"lat": far_lat, "lng": far_lng},
                {"lat": wp2_lat, "lng": wp2_lng},
            ],
            "round_trip": False,
            "confirm_far_start": False,
        }

        # Without confirmation -> returns confirm_required, does NOT start or teleport
        st1, body1 = await asgi_request(backend_main.app, "POST", "/api/location/waypoints", payload)
        self.assertEqual(st1, 200)
        self.assertEqual(body1["status"], "confirm_required")
        self.assertTrue(body1["requires_confirmation"])
        self.assertGreater(body1["distance_to_first_m"], WAYPOINT_FAR_START_CONFIRM_M)
        self.assertEqual(eng.state, SessionState.LOCKED_IDLE)
        self.assertAlmostEqual(eng.current_position.lat, start_lat, places=6)

        # With confirmation -> starts walking smoothly from CURRENT position (never teleports!)
        payload["confirm_far_start"] = True
        st2, body2 = await asgi_request(backend_main.app, "POST", "/api/location/waypoints", payload)
        self.assertEqual(st2, 200)
        self.assertEqual(body2["status"], SessionState.WALKING_WAYPOINTS.value)
        self.assertEqual(eng.state, SessionState.WALKING_WAYPOINTS)
        # Position did NOT teleport to far_lat/far_lng
        self.assertAlmostEqual(eng.current_position.lat, start_lat, places=6)
        self.assertAlmostEqual(eng.current_position.lng, start_lng, places=6)
        # First step moves smoothly within Haversine step limit
        await eng.step(0.25)
        moved = haversine_m(start_lat, start_lng, eng.current_position.lat, eng.current_position.lng)
        self.assertGreater(moved, 0.0)
        self.assertLess(moved, 2.0)

    async def test_restore_150m_confirmation_guard(self):
        # Lock start at Taipei City Hall
        st, _ = await asgi_request(
            backend_main.app, "POST", "/api/location/lock", {"lat": 25.0375, "lng": 121.5637},
        )
        self.assertEqual(st, 200)
        eng = backend_main.app_state.walk_engine
        await eng.stop_loop()

        # Move 220m away (> 150m threshold)
        far_lat, far_lng = destination_point(25.0375, 121.5637, 0.0, 220.0)
        eng.current_position = eng.current_position.model_copy(update={"lat": far_lat, "lng": far_lng})

        # Restore without force -> requires_confirmation=True, clear NOT called
        st1, body1 = await asgi_request(
            backend_main.app, "POST", "/api/location/restore", {"force": False},
        )
        self.assertEqual(st1, 200)
        self.assertEqual(body1["status"], "confirm_required")
        self.assertTrue(body1["requires_confirmation"])
        self.assertGreater(body1["distance_m"], RESTORE_CONFIRM_DISTANCE_M)
        self.assertEqual(self.fake_loc.clear_count, 0)
        self.assertTrue(eng.is_locked)

        # Restore with force=True -> clears and disconnects
        st2, body2 = await asgi_request(
            backend_main.app, "POST", "/api/location/restore", {"force": True},
        )
        self.assertEqual(st2, 200)
        self.assertEqual(body2["status"], "restored")
        self.assertFalse(body2["requires_confirmation"])
        self.assertEqual(self.fake_loc.clear_count, 1)
        self.assertFalse(backend_main.app_state.device_manager.is_connected(self.udid))

    async def test_restore_within_150m_executes_directly(self):
        st, _ = await asgi_request(
            backend_main.app, "POST", "/api/location/lock", {"lat": 25.0375, "lng": 121.5637},
        )
        self.assertEqual(st, 200)
        eng = backend_main.app_state.walk_engine
        await eng.stop_loop()

        near_lat, near_lng = destination_point(25.0375, 121.5637, 90.0, 100.0)
        eng.current_position = eng.current_position.model_copy(update={"lat": near_lat, "lng": near_lng})

        st1, body1 = await asgi_request(
            backend_main.app, "POST", "/api/location/restore", {"force": False},
        )
        self.assertEqual(st1, 200)
        self.assertEqual(body1["status"], "restored")
        self.assertFalse(body1["requires_confirmation"])
        self.assertEqual(self.fake_loc.clear_count, 1)

    async def test_browser_ws_close_pauses_movement_without_disconnecting_device(self):
        st, _ = await asgi_request(
            backend_main.app, "POST", "/api/location/lock", {"lat": 25.0375, "lng": 121.5637},
        )
        self.assertEqual(st, 200)
        eng = backend_main.app_state.walk_engine
        await eng.stop_loop()

        # Simulate browser WebSocket session: connect, start walking, then close tab
        incoming = [
            {"type": "websocket.connect"},
            {
                "type": "websocket.receive",
                "text": json.dumps({
                    "type": "keyboard_input",
                    "data": {"bearing": 90.0, "active": True},
                }),
            },
            {"type": "websocket.disconnect", "code": 1001},
        ]
        sent_frames: list[dict] = []

        async def _ws_receive():
            if incoming:
                msg = incoming.pop(0)
                if msg["type"] == "websocket.disconnect":
                    # Advance one step while connected so speed > 0 before tab closes
                    await eng.step(0.25)
                return msg
            return {"type": "websocket.disconnect", "code": 1001}

        async def _ws_send(message):
            sent_frames.append(message)

        ws_scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/ws/status",
            "raw_path": b"/ws/status",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 50001),
            "server": ("127.0.0.1", 8000),
            "subprotocols": [],
        }

        await backend_main.app(ws_scope, _ws_receive, _ws_send)

        # Device MUST remain connected and locked; movement transitioned to STOPPING (pausing in place)
        self.assertTrue(backend_main.app_state.device_manager.is_connected(self.udid))
        self.assertTrue(eng.is_locked)
        self.assertEqual(eng.state, SessionState.STOPPING)
        self.assertIsNone(eng.target_position)
        # Initial status snapshot was pushed on connect
        text_frames = [json.loads(f["text"]) for f in sent_frames if f["type"] == "websocket.send"]
        self.assertTrue(any(f.get("type") == "status" for f in text_frames))

    async def test_ws_speed_clamps_25_and_minus_5_and_rejects_bad_bearing(self):
        st, _ = await asgi_request(
            backend_main.app, "POST", "/api/location/lock", {"lat": 25.0375, "lng": 121.5637},
        )
        self.assertEqual(st, 200)
        eng = backend_main.app_state.walk_engine
        await eng.stop_loop()

        incoming = [
            {"type": "websocket.connect"},
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "set_speed", "data": {"speed_kmh": 25.0}}),
            },
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "set_speed", "data": {"speed_kmh": -5.0}}),
            },
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "keyboard_input", "data": {"bearing": "bad", "active": True}}),
            },
            {"type": "websocket.receive", "text": json.dumps({"type": "ping"})},
            {"type": "websocket.disconnect", "code": 1000},
        ]
        sent_frames: list[dict] = []

        async def _ws_receive():
            if incoming:
                return incoming.pop(0)
            return {"type": "websocket.disconnect", "code": 1000}

        async def _ws_send(message):
            sent_frames.append(message)

        ws_scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/ws/status",
            "raw_path": b"/ws/status",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 50002),
            "server": ("127.0.0.1", 8000),
            "subprotocols": [],
        }

        await backend_main.app(ws_scope, _ws_receive, _ws_send)

        frames = [json.loads(f["text"]) for f in sent_frames if f["type"] == "websocket.send"]
        status_speeds = [f["data"]["target_speed_kmh"] for f in frames if f.get("type") == "status"]
        # Initial 15.0 -> 18.0 (from 25.0) -> 0.0 (from -5.0)
        self.assertIn(18.0, status_speeds)
        self.assertIn(0.0, status_speeds)
        self.assertEqual(eng.target_speed_kmh, 0.0)
        # Invalid bearing returned error frame WITHOUT killing the WS (pong still arrived after)
        self.assertTrue(any(f.get("type") == "error" for f in frames))
        self.assertTrue(any(f.get("type") == "pong" for f in frames))

    async def test_ws_rejects_non_local_origin_and_allows_loopback(self):
        self.assertTrue(ws_api.is_allowed_ws_origin(None))
        self.assertTrue(ws_api.is_allowed_ws_origin("http://127.0.0.1:8000"))
        self.assertTrue(ws_api.is_allowed_ws_origin("http://localhost:8080"))
        self.assertFalse(ws_api.is_allowed_ws_origin("https://evil.example"))
        self.assertFalse(ws_api.is_allowed_ws_origin("http://127.0.0.1.evil.example"))

        sent_frames: list[dict] = []

        async def _ws_receive():
            return {"type": "websocket.connect"}

        async def _ws_send(message):
            sent_frames.append(message)

        bad_scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/ws/status",
            "raw_path": b"/ws/status",
            "query_string": b"",
            "headers": [(b"origin", b"https://evil.example")],
            "client": ("127.0.0.1", 50003),
            "server": ("127.0.0.1", 8000),
            "subprotocols": [],
        }

        await backend_main.app(bad_scope, _ws_receive, _ws_send)

        self.assertFalse(any(f["type"] == "websocket.accept" for f in sent_frames))
        close_frames = [f for f in sent_frames if f["type"] == "websocket.close"]
        self.assertEqual(len(close_frames), 1)
        self.assertEqual(close_frames[0]["code"], 1008)
        self.assertEqual(ws_api.connected_client_count(), 0)


class AppleDriverDetectionTests(unittest.TestCase):
    """Tests for Windows Apple Mobile Device Service detection used by setup.bat."""

    def test_status_ready_when_usbmuxd_reachable(self) -> None:
        from services import apple_driver

        with patch.object(apple_driver, "is_usbmuxd_reachable", return_value=True):
            self.assertEqual(apple_driver.check_apple_driver_status(), apple_driver.STATUS_READY)

    def test_status_installed_but_stopped(self) -> None:
        from services import apple_driver

        with patch.object(apple_driver, "is_usbmuxd_reachable", return_value=False), \
             patch.object(apple_driver, "is_apple_driver_installed", return_value=True):
            self.assertEqual(
                apple_driver.check_apple_driver_status(),
                apple_driver.STATUS_INSTALLED_STOPPED,
            )

    def test_status_not_installed(self) -> None:
        from services import apple_driver

        with patch.object(apple_driver, "is_usbmuxd_reachable", return_value=False), \
             patch.object(apple_driver, "is_apple_driver_installed", return_value=False):
            self.assertEqual(
                apple_driver.check_apple_driver_status(),
                apple_driver.STATUS_NOT_INSTALLED,
            )


if __name__ == "__main__":
    unittest.main()
