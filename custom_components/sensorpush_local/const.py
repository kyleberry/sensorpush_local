"""Constants for the SensorPush Local integration."""

DOMAIN = "sensorpush_local"
# The core integration that owns the SensorPush devices we attach to
SENSORPUSH_DOMAIN = "sensorpush"

# GATT Characteristics
CHAR_MODEL = "EF090002-11D6-42BA-93B8-9DD7EC090AA9"
CHAR_BATTERY = "EF090007-11D6-42BA-93B8-9DD7EC090AA9"
# HT1 clock: uint32 LE Unix seconds, read/write. Resets to 0 on power loss, and
# the sensor stops sending readings until it's set again (SENS-35).
CHAR_CLOCK = "EF090008-11D6-42BA-93B8-9DD7EC090AA9"

# Options keys and defaults
CONF_DAILY_AUDIT_HOUR = "daily_audit_hour"
CONF_MAX_RETRIES = "max_retries"
DEFAULT_DAILY_AUDIT_HOUR = 3
DEFAULT_MAX_RETRIES = 2
