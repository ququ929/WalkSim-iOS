"""Pydantic schemas for WalkSim-iOS."""

from __future__ import annotations

from enum import Enum
from pydantic import BaseModel, Field


class Coordinate(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0, description="Latitude in degrees")
    lng: float = Field(ge=-180.0, le=180.0, description="Longitude in degrees")


class SessionState(str, Enum):
    UNLOCKED = "unlocked"
    LOCKED_IDLE = "locked_idle"
    WALKING_KEYBOARD = "walking_keyboard"
    WALKING_TARGET = "walking_target"
    WALKING_WAYPOINTS = "walking_waypoints"
    STOPPING = "stopping"
    DISCONNECTED = "disconnected"


# ── Device (Pure USB) ────────────────────────────────────


class DeviceInfo(BaseModel):
    udid: str
    name: str
    ios_version: str
    connection_type: str = "USB"
    is_connected: bool = False
    developer_mode_enabled: bool | None = None


# ── Location / Walk control (NO teleport endpoints) ──────


class LockStartRequest(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lng: float = Field(ge=-180.0, le=180.0)
    udid: str | None = None
    speed_kmh: float | None = None


class WalkTargetRequest(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lng: float = Field(ge=-180.0, le=180.0)


class WaypointWalkRequest(BaseModel):
    """Multi-point waypoint walk request.

    Strictly single-pass or single round-trip (reverse back to start and stop).
    Infinite looping is intentionally unsupported.
    """

    waypoints: list[Coordinate] = Field(min_length=1, max_length=500)
    round_trip: bool = False
    confirm_far_start: bool = False


class KeyboardMoveRequest(BaseModel):
    bearing: float | None = Field(default=None, ge=0.0, le=360.0)
    active: bool = False


class SpeedUpdateRequest(BaseModel):
    speed_kmh: float


class RestoreRequest(BaseModel):
    force: bool = False


# ── Status & System responses ────────────────────────────


class WalkStatusResponse(BaseModel):
    state: SessionState = SessionState.UNLOCKED
    locked: bool = False
    udid: str | None = None
    device_name: str | None = None
    connection_type: str | None = None
    start_position: Coordinate | None = None
    current_position: Coordinate | None = None
    target_position: Coordinate | None = None
    waypoints: list[Coordinate] = Field(default_factory=list)
    waypoint_index: int = 0
    waypoint_total: int = 0
    waypoint_round_trip: bool = False
    waypoint_remaining_m: float | None = None
    target_speed_kmh: float = 18.0
    current_speed_kmh: float = 0.0
    bearing_deg: float | None = None
    distance_from_start_m: float = 0.0
    distance_to_target_m: float | None = None
    last_error: str | None = None
    saved_state: dict | None = None


class SystemInfoResponse(BaseModel):
    app_name: str
    is_admin: bool
    requires_admin: bool = False
    platform: str
    host: str
    port: int
    max_speed_kmh: float
    min_speed_kmh: float
    default_speed_kmh: float
    restore_confirm_distance_m: float
    geo_accuracy_max_m: float
    waypoint_pass_radius_m: float = 2.5
    waypoint_far_start_confirm_m: float = 500.0
