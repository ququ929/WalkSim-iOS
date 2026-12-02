"""WalkSim-iOS core modules."""

from core.device_manager import DeviceManager, UnsupportedIosVersionError
from core.walk_engine import (
    StepGuardViolationError,
    WalkEngine,
    bearing_deg,
    clamp_speed_kmh,
    destination_point,
    haversine_m,
    load_saved_state,
)

__all__ = [
    "DeviceManager",
    "UnsupportedIosVersionError",
    "WalkEngine",
    "StepGuardViolationError",
    "bearing_deg",
    "clamp_speed_kmh",
    "destination_point",
    "haversine_m",
    "load_saved_state",
]
