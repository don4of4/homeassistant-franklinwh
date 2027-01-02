"""FranklinWH cloud client, vendored from richo/franklinwh-python.

Base: upstream main @ 77504d8 (2026-08-15), MIT licensed. Local changes, all
marked in client.py: a None guard in get_stats(), set_mode_reserve() from
upstream PR #37, the installer-only /manage/ endpoint removed, one login shared
by parallel requests, a refused login remembered, an account with multi-factor
authentication recognised, an explicit timeout, debug
logging without private data (debug_log.py), mode and circuit changes that
check what they send and what comes back, circuit state from SwNMode, command
387 for the newer smart-circuit module (after jkt628/franklinwh-python, MIT), and
statistics that survive a refused smart-circuit read (code 181). To sync,
diff against that upstream commit.
"""

from .constants import DEFAULT_TIMEOUT, DEFAULT_URL_BASE
from .client import (
    AccessoryType,
    AccountLockedException,
    CREDENTIAL_ERRORS,
    ChangeQueuedException,
    Client,
    Current,
    DeviceTimeoutException,
    ExportMode,
    ExportSettings,
    GatewayOfflineException,
    GridStatus,
    HttpClientFactory,
    InvalidCredentialsException,
    InvalidDataException,
    MfaRequiredException,
    MODE_EMERGENCY_BACKUP,
    MODE_MAP,
    MODE_SELF_CONSUMPTION,
    MODE_TIME_OF_USE,
    Mode,
    NoSuchModeException,
    PermissionDeniedException,
    RequestRefusedException,
    Stats,
    SwitchState,
    TokenExpiredException,
    TokenFetcher,
    Totals,
    UnknownMethodsClient,
    WORK_MODE_TO_NAME,
)

__all__ = [
    "CREDENTIAL_ERRORS",
    "DEFAULT_TIMEOUT",
    "DEFAULT_URL_BASE",
    "AccessoryType",
    "AccountLockedException",
    "ChangeQueuedException",
    "Client",
    "Current",
    "DeviceTimeoutException",
    "ExportMode",
    "ExportSettings",
    "GatewayOfflineException",
    "GridStatus",
    "HttpClientFactory",
    "InvalidCredentialsException",
    "InvalidDataException",
    "MfaRequiredException",
    "MODE_EMERGENCY_BACKUP",
    "MODE_MAP",
    "MODE_SELF_CONSUMPTION",
    "MODE_TIME_OF_USE",
    "Mode",
    "NoSuchModeException",
    "PermissionDeniedException",
    "RequestRefusedException",
    "Stats",
    "SwitchState",
    "TokenExpiredException",
    "TokenFetcher",
    "Totals",
    "UnknownMethodsClient",
    "WORK_MODE_TO_NAME",
]
