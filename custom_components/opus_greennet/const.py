"""Constants for the Opus GreenNet Bridge integration."""

from __future__ import annotations

import re
from types import MappingProxyType
from typing import Final

DOMAIN: Final = "opus_greennet"

# Configuration keys (host, port, username and password use Home Assistant's
# shared CONF_* names). The EAG identifier is the gateway's EURID; it anchors
# every device and entity unique ID.
CONF_EAG_ID: Final = "eag_id"

EURID_LOG_VISIBLE_CHARS: Final = 4


def log_eurid(eag_id: object) -> str:
    """Return the EURID shortened for log lines.

    The EURID is the gateway's default password, and logs are often posted in
    issues. Only the last characters stay, enough to tell gateways apart.
    """
    text = str(eag_id)
    return f"…{text[-EURID_LOG_VISIBLE_CHARS:]}"


def log_text(value: object) -> str:
    """Return gateway text (device ids, names) as one printable log line.

    The gateway sends these values: line breaks, escape and other control
    characters become a space, so a value cannot start a forged log line.
    """
    return "".join(char if char.isprintable() else " " for char in str(value))


_MARKDOWN: Final = re.compile(r"([!-/:-@\[-`{-~])")


def markdown_text(value: object) -> str:
    """Return gateway text for a dialog description, which is Markdown.

    A name cannot add a link, a picture or formatting there. Titles and field
    labels are plain text and take the name as it is.
    """
    return _MARKDOWN.sub(r"\\\1", log_text(value))


def markdown_placeholders(**texts: str) -> dict[str, str]:
    """Return each text as it is for the title, and escaped for the description."""
    return texts | {
        f"{key}_markdown": markdown_text(value) for key, value in texts.items()
    }


DEFAULT_PORT: Final = 8080
DEFAULT_USERNAME: Final = "admin"

# Gateway generations. Gateways with firmware before WebUI 2026 serve the REST
# API over plain HTTP (port 8080) with basic authentication; the entry data
# carries no generation for them, and a missing key always means this one.
# Gateways with WebUI 2026 serve the same paths only over HTTPS (port 443) with
# a user login and a token, and a self-signed certificate that is remembered.
CONF_GENERATION: Final = "generation"
# Option: may Home Assistant write device settings to the actuators? A new entry
# starts with False (opt-in, confirmed in the options dialog). An entry set up
# before the option existed has none and keeps writing.
CONF_ALLOW_SETTING_WRITES: Final = "allow_setting_writes"
# Option: seconds of a full run per blind and channel, entered in Home Assistant
# for blinds whose gateway configuration has no travel time.
CONF_COVER_TRAVEL_TIMES: Final = "cover_travel_times"
ISSUE_WRITE_ACCESS_OFF: Final = "write_access_off"
# Repair issue for a device the gateway found but has not taken over yet
# (``operable: false``, REST API 5.3); its fix flow takes it over (5.4).
ISSUE_NEW_DEVICE: Final = "new_device"
# Keys of a repair issue's data.
ISSUE_DATA_CONFIG_ENTRY_ID: Final = "config_entry_id"
ISSUE_DATA_DEVICE_ID: Final = "device_id"
CONF_CERTIFICATE_FINGERPRINT: Final = "certificate_fingerprint"
WEBUI_2026_PORT: Final = 443

# EEP (EnOcean Equipment Profile) to entity type mappings
# Format: EEP -> (entity_type, description)
#
# D2-01 types follow the EEP specification (EnOcean Alliance EEP viewer, the
# same profile format the gateway serves under /devices/<id>/profile). Their
# number is not a channel count: most types are single-channel actuators that
# differ in measurement and local-control features. When the gateway profile
# of a device can be read, it decides switch vs. dimmer and the channel count
# (``EnOceanDevice.profile``); this table is the fallback.
EEP_MAPPINGS: Final = {
    # Electronic switches and dimmers (D2-01-xx)
    "D2-01-00": ("switch", "Switch, 1 channel, energy measurement, local control"),
    "D2-01-01": ("switch", "Switch, 1 channel, local control"),
    "D2-01-02": ("light", "Dimmer, 1 channel, energy measurement, local control"),
    "D2-01-03": ("light", "Dimmer, 1 channel, local control"),
    "D2-01-04": (
        "light",
        "Dimmer, 1 channel, energy and power measurement, local control",
    ),
    "D2-01-05": (
        "light",
        "Dimmer, 1 channel, energy and power measurement, local control",
    ),
    "D2-01-06": ("switch", "Switch, 1 channel, energy measurement"),
    "D2-01-07": ("switch", "Switch, 1 channel"),
    "D2-01-08": (
        "switch",
        "Switch, 1 channel, energy and power measurement, local control",
    ),
    "D2-01-09": (
        "light",
        "Dimmer, 1 channel, energy and power measurement, local control",
    ),
    "D2-01-0A": ("switch", "Switch, 1 channel, power failure detection, local control"),
    "D2-01-0B": (
        "switch",
        "Switch, 1 channel, energy and power measurement, power failure detection, "
        "local control",
    ),
    "D2-01-0C": (
        "switch",
        "Pilot wire controller, energy and power measurement, local control",
    ),
    "D2-01-0D": ("switch", "Switch, 1 channel, local control"),
    # D2-01-0E could not be checked against the EEP viewer; single channel as
    # in the EEP specification, without assumed local control.
    "D2-01-0E": ("switch", "Switch, 1 channel"),
    "D2-01-0F": ("switch", "Switch, 1 channel, external button, local control"),
    "D2-01-10": ("switch", "Switch, 2 channels, energy measurement"),
    "D2-01-11": ("switch", "Switch, 2 channels"),
    "D2-01-12": ("switch", "Switch, 2 channels, external button"),
    # Blinds Control (D2-05-xx)
    "D2-05-00": ("cover", "Blinds Control for Position and Angle"),
    "D2-05-01": ("cover", "Blinds Control for Position"),
    "D2-05-02": ("cover", "Blinds Control for Position and Angle, Lock"),
    # HeatArea (D1-4B-xx) - Proprietary OPUS profiles
    "D1-4B-00": ("sensor", "Moellenhoff Actuator"),
    "D1-4B-01": ("sensor", "Moellenhoff Heat Area"),
    "D1-4B-02": ("sensor", "Moellenhoff Actuator 3.0"),
    "D1-4B-03": ("climate", "Moellenhoff Heat Area 3.0 Physical"),
    "D1-4B-04": ("climate", "Moellenhoff Heat Area 3.0 Virtual"),
    "D1-4B-05": ("climate", "OPUS Valve Area"),
    "D1-4B-06": ("climate", "OPUS CosiTherm Area"),
    "D1-4B-07": ("climate", "OPUS Electro Heating Area"),
    "D1-4B-10": ("sensor", "WirelessMBus Virtual Device"),
    "D1-4B-15": ("sensor", "Pressac Power Clamp"),
    "D1-4B-50": ("sensor", "REG Central Control Unit"),
    # Lighting Control (A5-38-xx)
    "A5-38-08": ("light", "Gateway Dimming"),
    "A5-38-09": ("light", "Gateway Switching"),
    # Rocker Switch (F6-02-xx) - typically used as triggers
    "F6-02-01": ("event", "Rocker Switch, 2 Rocker"),
    "F6-02-02": ("event", "Rocker Switch, 2 Rocker"),
    "F6-02-03": ("event", "Rocker Switch, 2 Rocker"),
    # 4-Button Switch (F6-03-xx)
    "F6-03-01": ("event", "Rocker Switch, 4 Rocker"),
    "F6-03-02": ("event", "Rocker Switch, 4 Rocker"),
    "F6-05-02": ("binary_sensor", "OPUS RWM Smoke Detector"),
    "A5-07-01": ("binary_sensor", "OPUS SMS Presence Detector"),
    "A5-07-03": ("binary_sensor", "OPUS SMS Presence Detector"),
    "A5-04-01": ("sensor", "Temperature and Humidity Sensor"),
    "A5-04-02": ("sensor", "Temperature and Humidity Sensor"),
    "A5-04-03": ("sensor", "Temperature and Humidity Sensor"),
    "A5-08-01": ("sensor", "Light, Temperature and Occupancy Sensor"),
    "A5-20-06": ("sensor", "Harvesting-powered Valve Actuator"),
    "A5-30-03": ("binary_sensor", "Digital Input, 4 Inputs"),
    "D5-00-01": ("binary_sensor", "Single Input Contact"),
    "D2-06-40": ("lock", "HOPPE SecureConnect Window Handle"),
    "D2-11-01": ("sensor", "Bidirectional Room Operating Panel"),
    "D2-14-41": ("sensor", "IoT Multisensor"),
    "D2-14-54": ("sensor", "Temperature, Humidity and Leak Sensor"),
    "D2-32-00": ("sensor", "A.C. Current Clamp, 1 channel"),
    "D2-32-02": ("sensor", "A.C. Current Clamp, 3 channels"),
    "D2-34-10": ("sensor", "Gateway controlled heating actuator"),
    "D2-35-00": ("sensor", "Infrared Heating Actuator"),
    "F6-10-00": ("sensor", "HOPPE Window Handle"),
    "D2-03-10": ("sensor", "HOPPE Window Handle"),
    # Liquid Leakage Sensor (F6-05-01)
    "F6-05-01": ("binary_sensor", "Liquid Leakage Sensor"),
}

# Fallback capabilities of the D2-01 types (EEP specification), used only
# when the gateway profile of a device could not be read.
D2_01_DIMMER_EEPS: Final = frozenset(
    {"D2-01-02", "D2-01-03", "D2-01-04", "D2-01-05", "D2-01-09"}
)
D2_01_CHANNEL_COUNTS: Final = {"D2-01-10": 2, "D2-01-11": 2, "D2-01-12": 2}
LOCAL_CONTROL_EEPS: Final = frozenset(
    {
        "D2-01-00",
        "D2-01-01",
        "D2-01-02",
        "D2-01-03",
        "D2-01-04",
        "D2-01-05",
        "D2-01-08",
        "D2-01-09",
        "D2-01-0A",
        "D2-01-0B",
        "D2-01-0C",
        "D2-01-0D",
        "D2-01-0F",
    }
)
# Gateway dimming (A5-38-08) has no D2-01 profile; it stays a dimmer.
GATEWAY_DIMMER_EEPS: Final = frozenset({"A5-38-08"})

# Blinds with the "Go to Position and Angle" locking mode and repositioning.
LOCKING_MODE_EEPS: Final = frozenset({"D2-05-00", "D2-05-02"})
REPOSITIONING_EEPS: Final = frozenset({"D2-05-00", "D2-05-02"})

# Presence detectors: A5-07-03 reports illumination, A5-07-01 does not.
ILLUMINATION_EEPS: Final = frozenset({"A5-07-03"})
ERROR_CODE_EEPS: Final = frozenset({"A5-07-01", "A5-07-03"})
# Upper end of the A5-07-03 illumination range; "overRange" lies above it.
ILLUMINATION_MAX_LUX: Final = 1000.0

# Rocker switch profiles that may also be announced by actuators.
ROCKER_EEP_PREFIXES: Final = ("F6-02-", "F6-03-")

# Temperature range (degC) per A5-04 profile; heating profiles use 0..40.
A5_04_TEMPERATURE_RANGES: Final = {
    "A5-04-01": (0, 40),
    "A5-04-02": (-20, 60),
    "A5-04-03": (-20, 60),
}

# The OPUS motion detector announces a rocker profile for motion
# (buttonAI = motion, buttonA0 = no motion) plus A5-04-01 for its climate data.
OPUS_MOTION_DETECTOR_EEPS: Final = frozenset({"F6-02-01", "A5-04-01"})
KEY_BUTTON_MOTION: Final = "buttonAI"
KEY_BUTTON_NO_MOTION: Final = "buttonA0"

RWM_EEP: Final = "F6-05-02"
KEY_SMOKE_ALARM: Final = "smokeAlarm"
KEY_BATTERY_LOW_RWM: Final = "batteryLow"

# Function keys used in EnOcean telegrams
KEY_SWITCH: Final = "switch"
KEY_DIMMER: Final = "dimValue"
# D2-01 dimmers: without rampingMode the gateway uses the device's first dim
# timer, a slow fade. "switch" sets the new value at once (like HomeKit);
# rampingTime1 keeps the device's configured fade for HA transitions.
KEY_RAMPING_MODE: Final = "rampingMode"
RAMPING_MODE_SWITCH: Final = "switch"
RAMPING_MODE_FADE: Final = "rampingTime1"
KEY_POSITION: Final = "position"
KEY_STOP: Final = "stop"
# D2-05 "Go to Position and Angle": blockage and reference run.
KEY_LOCKING_MODE: Final = "lockingMode"
LOCKING_MODE_BLOCK: Final = "block"
LOCKING_MODE_UNBLOCK: Final = "unblock"
LOCKING_MODE_ALARM: Final = "alarm"  # D2-05-00 only
LOCKING_MODES: Final = (LOCKING_MODE_BLOCK, LOCKING_MODE_UNBLOCK, LOCKING_MODE_ALARM)
KEY_REPOSITIONING: Final = "repositioning"
REPOSITIONING_DIRECT: Final = "direct"
REPOSITIONING_FIRST_UP: Final = "firstUp"
REPOSITIONING_FIRST_DOWN: Final = "firstDown"
REPOSITIONING_MODES: Final = (
    REPOSITIONING_DIRECT,
    REPOSITIONING_FIRST_UP,
    REPOSITIONING_FIRST_DOWN,
)
# Value of a cover position or angle the device cannot report right now.
VALUE_UNKNOWN: Final = "unknown"
KEY_ANGLE: Final = "angle"
KEY_ROTATION_TIME: Final = "rotationTime"
KEY_VERTICAL_MOVEMENT_TIME: Final = "verticalMovementTime"
# Longest run of a D2-05-02 blind in seconds, a configuration parameter. Not a
# state key: a command of another controller carrying it is not applied.
KEY_MAX_HOLDING_TIME: Final = "maxHoldingTime"
# Configuration parameters of D2-01 dimmers (seconds) and switches (seconds, lux).
KEY_RAMPING_TIME: Final = "rampingTime"
KEY_SHORT_PRESS: Final = "shortPress"
KEY_LONG_PRESS: Final = "longPress"
# D2-01-03 dimmers with the parameter set of gateway firmware 1.21.34 (read from
# two dimmers): ramp times in seconds (0 to 6553 s in 0.1 s steps), the lower and
# upper dimming limit in percent (15 to 80) and the dimming principle.
KEY_RAMPING_TIME_1: Final = "rampingTimeRocker1"
KEY_RAMPING_TIME_2: Final = "rampingTimeRocker2"
KEY_RAMPING_TIME_3: Final = "rampingTimeRocker3"
KEY_RAMPING_TIME_SWITCH: Final = "rampingTimeSwitch"
KEY_LOWER_LIMIT: Final = "lowerLimit"
KEY_UPPER_LIMIT: Final = "upperLimit"
KEY_DIMMER_MODE: Final = "dimmerMode"
KEY_TIMER: Final = "timer"
KEY_TIMER_LONG: Final = "timerLong"
KEY_SWITCH_OFF_WARNING: Final = "switchOffWarning"
KEY_SWITCH_OFF_WARNING_SIGNAL: Final = "switchOffWarningSignal"
KEY_ILLUMINATION_THRESHOLD: Final = "illuminationThreshold"
# A5-07-03 presence detector settings: alive telegram cycle (minutes), time
# until the PIR reports "off" and cycle of the ReCom readiness (seconds).
KEY_ALIVE_CYCLE: Final = "aliveCycle"
KEY_PIR_OFF_TIME: Final = "pirOffTime"
KEY_RECOM_READY_TIME: Final = "recomReadyTime"
# Device settings and the channel field they fill, with the range of the
# gateway's parameter catalog (a reported value outside it keeps the known one).
# Like the holding time they are no state keys: a command of another controller
# carrying them is not applied, and reading them is no state update.
DEVICE_SETTINGS: Final = {
    KEY_RAMPING_TIME: ("ramping_time", 0, 25.5),
    KEY_SHORT_PRESS: ("short_press_time", 0, 2.55),
    KEY_LONG_PRESS: ("long_press_time", 0, 2.55),
    KEY_RAMPING_TIME_1: ("ramping_time_1", 0, 6553),
    KEY_RAMPING_TIME_2: ("ramping_time_2", 0, 6553),
    KEY_RAMPING_TIME_3: ("ramping_time_3", 0, 6553),
    KEY_RAMPING_TIME_SWITCH: ("ramping_time_switch", 0, 6553),
    KEY_LOWER_LIMIT: ("lower_limit", 15, 80),
    KEY_UPPER_LIMIT: ("upper_limit", 15, 80),
    KEY_TIMER: ("timer", 60, 7200),
    KEY_TIMER_LONG: ("timer_long", 60, 18000),
    KEY_SWITCH_OFF_WARNING: ("switch_off_warning", 0, 45),
    KEY_SWITCH_OFF_WARNING_SIGNAL: ("switch_off_warning_signal", 0.2, 2),
    KEY_ILLUMINATION_THRESHOLD: ("illumination_threshold", 0, 1500),
    KEY_ALIVE_CYCLE: ("alive_cycle", 0, 1440),
    KEY_PIR_OFF_TIME: ("pir_off_time", 0, 3600),
    KEY_RECOM_READY_TIME: ("recom_ready_time", 0, 655350),
}
# Device settings with a fixed set of values (select entities): key -> channel
# field. The field holds the value the gateway reported, listed or not; the
# select shows an unlisted value as unknown and never writes it back.
KEY_OPERATION_MODE: Final = "operationMode"
KEY_LED_COLOR: Final = "ledColor"
KEY_LED_CHANNEL: Final = "ledChannel"
KEY_FUNCTION_EXTERNAL_INPUT: Final = "functionExternalInput"
# Function of rocker A and B: the channel a rocker switches, or inactive. A
# D2-01-01 reported the number 0 for rocker A, which is no listed option.
KEY_FUNCTION_ROCKER_A: Final = "functionRockerA"
KEY_FUNCTION_ROCKER_B: Final = "functionRockerB"
# Routing (configuration parameter) is "off" or a time in seconds. A D2-01-01
# switch with ViNET on in the OPUS config tool reported 0.3 (device list,
# 2026-10-31, firmware 1.21.30). It is shown as off/on: any time is "on". "on" is
# written as 0.3 s, the value seen on that device; other times are untested.
# D2-05-02 blinds list the same parameter as the switches; D2-01-03 dimmers
# report none. The repeater mode is no ReCom
# parameter but the device resource /repeaterState (off, level_1, level_2).
KEY_ROUTING_TIME: Final = "routingTime"
KEY_REPEATER_STATE: Final = "repeaterState"
ROUTING_ON_SECONDS: Final = 0.3
# D2-01 switches (catalog read from a D2-01-01 and a D2-01-11).
# Remote management (ReMan) states a gateway lists as ``remanState``, mapped to
# the option keys of the diagnostic sensor. The gateway spells two of them
# "Successfull..."; a value that is not listed here is shown as unknown.
REMAN_STATES: Final = MappingProxyType(
    {
        "NotSeen": "not_seen",
        "NoResponse": "no_response",
        "SuccessfullLearnedIn": "learned_in",
        "UnsupportedEEP": "unsupported_eep",
        "QueryStarting": "query_starting",
        "QueryInProgress": "query_in_progress",
        "SuccessfullQueried": "queried",
        "UnsupportedProductId": "unsupported_product_id",
        "InvalidProductId": "invalid_product_id",
        "UnlockFailed": "unlock_failed",
        "WrongSecureCode": "wrong_secure_code",
    }
)
# Documented ``header.code`` values of a rejected request (gateway REST API
# documentation, sections 3.4 and 5.6), mapped to their translated message.
# They only choose the text: the request stays rejected and is not sent again.
# Any other code keeps the general "request_rejected" message.
GATEWAY_ERROR_KEYS: Final = MappingProxyType(
    {
        4001: "gateway_error_no_answer",
        4000: "gateway_error_invalid_answer",
        4002: "gateway_error_weak_signal",
        3804: "gateway_error_read_only",
        3126: "gateway_error_invalid_value",
        3128: "gateway_error_invalid_value",
        4011: "gateway_error_invalid_value",
        4012: "gateway_error_invalid_value",
        4010: "gateway_error_unknown_parameter",
    }
)
# The gateway reports the end of every remote management session (link tables,
# configuration, repeater) once, also after a failure or abort, as a received
# telegram without functions: ``telegramInfo.rorg`` C5, ``status`` 0
# (succeeded), 1 (failed) or 2 (aborted, the device did not answer in time),
# ``dbm`` the signal of the link check at the start, 0 when there was none or
# the device did not answer. REST API documentation 1.0, section 5.7.
REMAN_SESSION_RORG: Final = "C5"
REMAN_SESSION_RESULTS: Final = MappingProxyType(
    {0: "succeeded", 1: "failed", 2: "aborted"}
)
# Radio link quality by signal strength (dBm): above GOOD is good, down to
# POOR (inclusive) sufficient, below it poor (a repeater is recommended).
SIGNAL_GOOD_DBM: Final = -75
SIGNAL_POOR_DBM: Final = -85
SWITCH_EEPS: Final = ("D2-01-01", "D2-01-11")
# Devices that report the repeater mode. Written on a D2-01-01 switch and on a
# D2-05-02 blind (off and level 1); D2-01-03 was read from a dimmer, not written.
REPEATER_EEPS: Final = (*SWITCH_EEPS, "D2-01-03", "D2-05-02")
# Devices whose parameter catalog lists ViNET routing (``routingTime``, off or
# 0.3 to 2.55 s): the switches and the D2-05-02 blinds. D2-01-03 dimmers list
# none.
ROUTING_EEPS: Final = (*SWITCH_EEPS, "D2-05-02")
ROUTING_OFF: Final = "off"
ROUTING_ON: Final = "on"
# Product IDs the gateway reports for the OPUS BRiDGE universal dimmer 563.076
# (dimming principle, limits, four ramp times): 00400000001B ("1 Kanal
# Universaldimmer", parameter set 2020a) and 00400000001E ("... +", 2020b), both
# from the product catalog of the OPUS config tool 3.0.5.54. The other D2-01-03
# dimmers, for example the 1 channel dimmer from 2017 (004000000003), have the
# ramping, short-press and long-press time. Compared without regard to case.
UNIVERSAL_DIMMER_PRODUCT_IDS: Final = frozenset({"00400000001B", "00400000001E"})

DEVICE_OPTIONS: Final = {
    KEY_OPERATION_MODE: "operation_mode",
    KEY_LED_COLOR: "led_color",
    KEY_LED_CHANNEL: "led_channel",
    KEY_FUNCTION_EXTERNAL_INPUT: "function_external_input",
    KEY_FUNCTION_ROCKER_A: "function_rocker_a",
    KEY_FUNCTION_ROCKER_B: "function_rocker_b",
    KEY_ROUTING_TIME: "routing",
    KEY_REPEATER_STATE: "repeater",
    KEY_DIMMER_MODE: "dimmer_mode",
}
DEVICE_SETTING_KEYS: Final = frozenset(DEVICE_SETTINGS) | frozenset(DEVICE_OPTIONS)
# How long a confirmed setting is protected against the gateway's cached copy of
# the configuration. The device list carries that cache; the gateway reads the
# configuration itself only now and then (nightly in the E0 catalog), so a list
# can repeat the value from before a confirmed write. A list that shows the
# written value or a third value ends the protection earlier.
SETTING_CACHE_GUARD_SECONDS: Final = 26 * 3600.0
# Combinations of settings the OPUS config tool warns about: (name, key that
# should be at least as large, key that should not be larger). A write that
# would create or worsen such a combination is refused before anything is sent.
SETTING_CONSTRAINTS: Final = (
    (
        "holding_time_shorter_than_travel_time",
        KEY_MAX_HOLDING_TIME,
        KEY_VERTICAL_MOVEMENT_TIME,
    ),
    (
        "travel_time_shorter_than_rotation_time",
        KEY_VERTICAL_MOVEMENT_TIME,
        KEY_ROTATION_TIME,
    ),
    ("cleaning_time_shorter_than_run_on_time", KEY_TIMER_LONG, KEY_TIMER),
    ("switch_off_warning_longer_than_run_on_time", KEY_TIMER, KEY_SWITCH_OFF_WARNING),
    ("upper_limit_below_lower_limit", KEY_UPPER_LIMIT, KEY_LOWER_LIMIT),
)
# The protection survives a restart of Home Assistant: its bookkeeping (not a
# device value) is saved under ``<KEY>.<eag_id>`` a few seconds after each change.
SETTING_GUARD_STORE_KEY: Final = "opus_greennet.setting_guards"
SETTING_GUARD_STORE_VERSION: Final = 1
SETTING_GUARD_SAVE_DELAY: Final = 5.0
COVER_MOVEMENT_GRACE_SECONDS: Final = 5.0
# A run into an end stop is reported about 1.4 s later than a partial run
# (measured on one installation of D2-05-02 blinds), so its estimate waits longer.
COVER_END_STOP_GRACE_SECONDS: Final = 7.0
COVER_RECONCILIATION_DELAYS: Final = (10.0, 20.0)
KEY_CHANNEL: Final = "channel"
# Highest output channel of a D2-01 actuator: the EEP channel field has five
# bits, 0x00-0x1D are outputs (0x1E = all, 0x1F = input channel). A gateway
# profile with a larger channel range is not used for the channel count.
D2_01_MAX_OUTPUT_CHANNEL: Final = 0x1D
# Highest channel index the integration stores: the largest value of the
# five-bit EEP channel field. Every index becomes an ``EnOceanChannel``, so a
# larger index from the gateway (faulty or forged) is dropped instead.
MAX_CHANNEL_ID: Final = 0x1F
KEY_LOCAL_CONTROL: Final = "localControl"
KEY_ENERGY: Final = "energy"
KEY_POWER: Final = "power"
KEY_LIQUID_DETECTED: Final = "liquidDetected"
KEY_CONTACT: Final = "contact"
KEY_ILLUMINATION: Final = "illumination"
VALUE_OVER_RANGE: Final = "overRange"
KEY_ERROR_CODE: Final = "errorCode"
# HOPPE SecureConnect (D2-06-40): the handle reports an unlock request
# ("from": requested/notRequested); the controller answers ("to": allowed or
# notAllowed), which unlocks or locks the handle.
KEY_UNLOCK: Final = "unlock"
UNLOCK_ALLOWED: Final = "allowed"
UNLOCK_NOT_ALLOWED: Final = "notAllowed"
ERROR_CODE_NONE: Final = "noError"

# Climate function keys
KEY_TEMPERATURE: Final = "temperature"
KEY_TEMPERATURE_SETPOINT: Final = "temperatureSetpoint"
# Setpoint limits of the gateway in ``/system/info`` (REST API 4.1, 6.3); a
# missing field means the gateway sets no limit on that side.
GATEWAY_SETPOINT_LOWER_LIMIT: Final = "temperatureSetpointLowerLimit"
GATEWAY_SETPOINT_UPPER_LIMIT: Final = "temperatureSetpointUpperLimit"
GATEWAY_SETPOINT_LIMITS: Final = (
    GATEWAY_SETPOINT_LOWER_LIMIT,
    GATEWAY_SETPOINT_UPPER_LIMIT,
)
KEY_HEATER_MODE: Final = "heaterMode"
KEY_HUMIDITY: Final = "humidity"
KEY_WINDOW_OPEN: Final = "windowOpen"
KEY_SUMMER_MODE: Final = "summerMode"
KEY_FEED_TEMPERATURE: Final = "feedTemperature"
KEY_THERMAL_MODE: Final = "thermalMode"
KEY_ENERGY_CONSUMPTION: Final = "energyConsumption"
KEY_POWER_STATE: Final = "powerState"
KEY_TEMPERATURE_ORIGIN: Final = "temperatureOrigin"
KEY_QUERY: Final = "query"

# Climate error/warning keys
KEY_ACTUATOR_DEACTIVATED: Final = "actuatorDeactivated"
KEY_ACTUATOR_LOW_BATTERY: Final = "actuatorLowBattery"
KEY_ACTUATOR_NOT_RESPONDING: Final = "actuatorNotResponding"
KEY_MISSING_TEMPERATURE: Final = "missingTemperature"
KEY_CIRCUIT_IN_USE: Final = "circuitInUse"

# Heat Area 3.0 Physical (D1-4B-03): room control unit (RCU) of a heating
# controller. Valve position is the share of the next hour the valve is open.
KEY_VALVE_POSITION: Final = "valvePosition"
KEY_COMMUNICATION_ERROR: Final = "communicationError"
KEY_HEAT_CIRCUITS_ERROR: Final = "heatCircuitsError"
KEY_LOW_BATTERY: Final = "lowBattery"
KEY_RCU_MALFUNCTION: Final = "rcuMalfunction"

# Rocker switch button keys. F6-02-xx has the rockers A and B, F6-03-xx
# additionally C and D.
ROCKER_2_BUTTON_KEYS: Final = (
    "buttonA0",
    "buttonAI",
    "buttonB0",
    "buttonBI",
    "multipleButtons",
)
BUTTON_KEYS: Final = (
    "buttonA0",
    "buttonAI",
    "buttonB0",
    "buttonBI",
    "buttonC0",
    "buttonCI",
    "buttonD0",
    "buttonDI",
    "multipleButtons",
)
BUTTON_VALUE_PRESSED: Final = "pressed"
BUTTON_VALUE_RELEASED: Final = "released"

# Switch/Light states
STATE_ON: Final = "on"
STATE_OFF: Final = "off"


# Moellenhoff Heat Area 3.0: the unit reports heating or cooling, and the
# gateway profile has no command for the mode.
HEAT_AREA_3_EEPS: Final = frozenset({"D1-4B-03", "D1-4B-04"})

# Climate heater mode values
HEATER_MODE_HEATING: Final = "heating"
HEATER_MODE_COOLING: Final = "cooling"
HEATER_MODE_ON: Final = "on"
HEATER_MODE_OFF: Final = "off"
HEATER_MODE_AUTO_OFF: Final = "autoOff"
HEATER_MODE_CONFIG_INCOMPLETE: Final = "configIncomplete"
HEATER_MODE_ERROR: Final = "error"

# Default values
DEFAULT_CHANNEL: Final = 0

# All known state keys for initial state application
KNOWN_STATE_KEYS: Final = frozenset(
    {
        "switch",
        "dimValue",
        "position",
        "angle",
        KEY_ROTATION_TIME,
        KEY_VERTICAL_MOVEMENT_TIME,
        "localControl",
        "energy",
        "power",
        "liquidDetected",
        KEY_CONTACT,
        "handleState",
        "handle",
        "unlock",
        "mechanics",
        "lock",
        "unlockRequest",
        "mechanicsFault",
        KEY_SMOKE_ALARM,
        "alarm",
        KEY_BATTERY_LOW_RWM,
        "batteryLevel",
        "motionDetector",
        "motionDetected",
        "illuminance",
        "illumination",
        "supplyVoltage",
        "temperature",
        "temperatureSetpoint",
        "heaterMode",
        "humidity",
        "windowOpen",
        "summerMode",
        "feedTemperature",
        "thermalMode",
        "energyConsumption",
        "powerState",
        "temperatureOrigin",
        "actuatorDeactivated",
        "actuatorLowBattery",
        "actuatorNotResponding",
        "missingTemperature",
        "circuitInUse",
        KEY_VALVE_POSITION,
        KEY_COMMUNICATION_ERROR,
        KEY_HEAT_CIRCUITS_ERROR,
        KEY_LOW_BATTERY,
        KEY_RCU_MALFUNCTION,
        KEY_LOCKING_MODE,
        KEY_ERROR_CODE,
        *BUTTON_KEYS,
    }
)
