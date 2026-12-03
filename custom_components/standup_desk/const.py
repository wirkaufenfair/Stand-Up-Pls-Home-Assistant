"""Constants for the Stand Up Pls Desk integration."""

DOMAIN = "standup_desk"

# Nordic UART Service (NUS) UUIDs
SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # desk → phone (notify)
RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # phone → desk (write)

# TiMotion TWD1 protocol 1 (see the protocol reference in README.md).
STOP_COMMAND = bytes([0xD9, 0xFF, 0x00, 0x00, 0x58])
TARGET_COMMAND = 0x04
CHECKSUM_MASK = 0x7F

# Config keys
CONF_SIT_HEIGHT = "sit_height"
CONF_STAND_HEIGHT = "stand_height"

# Defaults
DEFAULT_SIT_HEIGHT = 77
DEFAULT_STAND_HEIGHT = 124

# Height limits (cm)
HEIGHT_MIN = 65
HEIGHT_MAX = 130
SERVICE_HEIGHT_MIN = 55
SERVICE_HEIGHT_MAX = 135

# Movement parameters
MOVEMENT_INTERVAL = 0.1  # Resend the target like the phone app.
MAX_MOVEMENT_STEPS = 300  # 30 s maximum movement window
MAX_STALL_REPORTS = 10  # Fresh stationary reports before stopping a started move.
MAX_NO_PROGRESS_STEPS = 30  # Allow up to 3 s for startup or missing reports.
STOP_FRAME_COUNT = 6
STOP_SETTLE_TIMEOUT = 2.0
# Minimum cm the desk must advance per 15-step (3 s) progress window.
HEIGHT_PROGRESS_MIN_CM = 2.0

# Manufacturer info
MANUFACTURER = "TiMotion"
MODEL = "TWD1"
