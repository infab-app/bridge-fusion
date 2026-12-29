import os
import sys
from pathlib import Path

ADDIN_NAME = "Bridge"
COMPANY_NAME = "Infab"
VERSION = "0.2.1"

# Palette contract version. The web app turns off Fusion write actions below 2.
PROTOCOL = 2

ADDIN_DIR = Path(os.path.dirname(os.path.realpath(__file__)))

# Dev mode: set to True to use localhost URLs for testing
DEV_MODE = True

# URLs
if DEV_MODE:
    AUTH_URL = "http://localhost:4000"
    BRIDGE_APP_URL = "http://localhost:5176"
    API_URL = "http://localhost:3000"
else:
    AUTH_URL = "https://auth.infab.app"
    BRIDGE_APP_URL = "https://bridge.infab.app"
    API_URL = "https://api.infab.app"

# Command IDs
CMD_BRIDGE = "bridge_open"
CMD_VIEW_LOG = "bridge_view_log"

# Toolbar IDs
TOOLBAR_TAB_ID = "BridgeTab"
TOOLBAR_PANEL_ID = "BridgePanel"

# Palette IDs
PALETTE_BRIDGE_ID = "BridgePalette"
PALETTE_BRIDGE_NAME = "Infab Bridge"

# Palette dimensions
PALETTE_BRIDGE_WIDTH = 500
PALETTE_BRIDGE_HEIGHT = 700

# Export formats supported
ALLOWED_EXPORT_FORMATS = ["f3d", "step", "stl", "igs"]

# Platform-dependent paths
if sys.platform == "win32":
    _BASE_DIR = Path(os.environ.get("APPDATA", Path.home())) / ".bridge"
else:
    _BASE_DIR = Path.home() / ".bridge"

SESSION_FILE = _BASE_DIR / "session.json"
SETTINGS_FILE = _BASE_DIR / "settings.json"
TEMP_EXPORT_DIR = _BASE_DIR / "temp_exports"
CAM_TEMP_DIR = TEMP_EXPORT_DIR / "cam"
LOG_DIR = _BASE_DIR / "logs"

# Update system
CMD_CHECK_UPDATE = "bridge_check_update"
CUSTOM_EVENT_UPDATE_CHECK = "Bridge_UpdateCheck"
CUSTOM_EVENT_TASK_DONE = "Bridge_TaskDone"
GITHUB_OWNER = "infab-app"
GITHUB_REPO = "bridge-fusion"
GITHUB_API_BASE = "https://api.github.com"
UPDATE_CHECK_TIMEOUT = 15
UPDATE_STAGING_DIR = _BASE_DIR / "update_staging"
UPDATE_PENDING_FILE = _BASE_DIR / "update_pending.json"
UPDATE_BACKUP_DIR = _BASE_DIR / "update_backup"

# Startup readiness timing
AUTO_START_READY_TIMEOUT = 60
AUTO_START_READY_POLL = 2
AUTO_START_POST_READY_DELAY = 3

# Icon resource paths
ICON_BRIDGE = str(ADDIN_DIR / "resources" / "bridge")

# Workspaces to add toolbar to
TARGET_WORKSPACES = ["FusionSolidEnvironment", "CAMEnvironment"]

# Session refresh interval (seconds)
SESSION_REFRESH_INTERVAL = 6 * 60 * 60

# HTTP request timeout (seconds)
HTTP_TIMEOUT = 30

# S3 upload timeout (seconds)
S3_UPLOAD_TIMEOUT = 300

# Model download timeout for open-file (seconds)
DOWNLOAD_TIMEOUT = 300

# Largest model that open-file downloads (bytes)
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024

# Age after which the add-in deletes temp export, download and CAM folders (seconds)
TEMP_MAX_AGE = 24 * 60 * 60

# Age after which the outbox deletes a reply that the web app did not confirm (seconds)
OUTBOX_MAX_AGE = 24 * 60 * 60

# Toolpath generation timeout for CAM actions (seconds). A request can ask for up to the max.
DEFAULT_TOOLPATH_TIMEOUT = 600
MAX_TOOLPATH_TIMEOUT = 3600

# Hosts of the presigned URLs that upload and open-file use (https only)
FILE_URL_HOST_SUFFIXES = (".amazonaws.com",)

# Hosts that open-url may open in the system browser (https only).
# In DEV_MODE, http://localhost on any port also opens.
OPEN_URL_HOSTS = ("console.infab.app", "docs.infab.app")
