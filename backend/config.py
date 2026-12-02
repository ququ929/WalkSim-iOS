"""WalkSim-iOS backend configuration and physical safety constants."""

from __future__ import annotations

import tempfile
from pathlib import Path

APP_NAME = "WalkSim-iOS"

# Directories & files
PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"
STATE_FILE = PROJECT_ROOT / "state.json"

DATA_DIR = Path.home() / ".walksim-ios"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    DATA_DIR = Path(tempfile.gettempdir()) / "walksim-ios"
LOG_DIR = DATA_DIR / "logs"
DEVICE_NAMES_FILE = DATA_DIR / "device_names.json"

# Hard speed limits & movement physics (SPEC §6)
MAX_SPEED_KMH: float = 18.0        # Hard upper limit (~5.0 m/s)
MIN_SPEED_KMH: float = 1.0         # UI slider minimum
DEFAULT_SPEED_KMH: float = 18.0    # Initial speed

TICK_INTERVAL_S: float = 0.25             # 250ms fixed update tick (<= 500ms)
IDLE_KEEPALIVE_INTERVAL_S: float = 0.5    # 500ms persistent pin while locked idle
ACCEL_TIME_S: float = 1.25                # 1.0-1.5s smooth acceleration curve
DECEL_TIME_S: float = 1.25                # 1.0-1.5s smooth braking curve
CRUISE_VARIATION_KMH: float = 0.5         # ±0.5 km/h smooth low-frequency cruise drift

# Anti-teleport & safety thresholds (SPEC §3, §4, §5, §7)
TARGET_ARRIVAL_RADIUS_M: float = 1.5           # Auto-stop within 1.5m of final target
WAYPOINT_PASS_RADIUS_M: float = 2.5            # Smooth corner transition within 2-3m of intermediate waypoint
WAYPOINT_FAR_START_CONFIRM_M: float = 500.0    # Confirmation threshold when > 500m from route's first waypoint
STEP_GUARD_TOLERANCE: float = 1.15             # 15% scheduling tolerance on Haversine guard
RESTORE_CONFIRM_DISTANCE_M: float = 150.0      # Double-confirmation threshold on restore
GEO_ACCURACY_MAX_M: float = 200.0              # Browser geolocation max allowed error (m)
STATE_PERSIST_INTERVAL_S: float = 1.0          # Persist last known position every 1s

# Local HTTP server (SPEC §2)
API_HOST: str = "127.0.0.1"
API_PORT: int = 8000
API_PORT_MAX_TRIES: int = 20
