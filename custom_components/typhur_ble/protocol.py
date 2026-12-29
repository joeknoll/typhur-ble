"""Typhur Bluetooth protocol: framing, envelope, commands and parsing.

Worked out from Typhur and checked against
ha-typhur-sync-gold-ble, which was tested on WT01, WT03, WT04, WT05 and WT10
bases. This module has no Home Assistant dependency.

Layers, outermost first
=======================

1. GATT: Espressif BluFi service 0xFFFF. Write characteristic 0xFF01,
   notify characteristic 0xFF02.

2. BluFi frames. The app turns off BluFi security, so there is no key
   exchange, encryption or checksum. Each frame is
   ``type | frame control | sequence | data length | data``.
   Payloads travel as BluFi "custom data" frames (type 0x4D). A long payload
   is split into fragments: every fragment except the last has frame control
   bit 4 set and starts with a 2-byte little-endian count of the bytes that
   remain (this fragment's included). The phone's sequence number starts at 0
   on each connection.

3. Typhur envelope (thermometers, models WTxx)::

       AA AA | zlen u16 | rawlen u16 | zstd(json) | crc(bytes 2..) u16 | crc(json) u16

   CRC-16/XMODEM, stored little-endian.

4. JSON commands ``{cmdId, cmdSeqNo, cmdType, ..., cmdData, protocol: "BT"}``.
   The base replies to commands with ``device:cmd:receipt`` and pushes
   ``<MODEL>:status:report`` with the probe readings.

Temperatures are Fahrenheit x 10. ``temperaturePercentile`` optionally adds a
hundredths digit: degrees F = value / 10 + digit / 100.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import time
from typing import Any
import uuid

try:
    from . import zstd
except ImportError:  # loaded by path in the tests
    import zstd  # type: ignore[no-redef]

# --- GATT ------------------------------------------------------------------

SERVICE_UUID = "0000ffff-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"

# --- BluFi -----------------------------------------------------------------

FRAME_TYPE_CUSTOM_DATA = 0x4D  # data frame, subtype 0x13
FC_ENCRYPTED = 0x01
FC_CHECKSUM = 0x02
FC_TO_PHONE = 0x04
FC_REQUIRE_ACK = 0x08
FC_FRAGMENT = 0x10
FRAME_HEADER_LEN = 4

# --- Commands --------------------------------------------------------------

CMD_APPLY_TRUST = "BT:apply:trust"
CMD_PAIR_RESULT = "BT:Pair:Result"
CMD_RECEIPT = "device:cmd:receipt"
CMD_STATUS_REQUEST = "device:status:request"
STATUS_REPORT_SUFFIX = ":status:report"
PROBE_SEARCH_SUFFIX = ":probe:search"

# BT:apply:trust modes. The app pairs a new base with "pair" and starts later
# sessions with "direct".
MODE_PAIR = "pair"
MODE_DIRECT = "direct"

# Receipt error: the base is showing a pairing prompt; a second receipt
# follows once someone taps OK on the base.
ERROR_CONFIRM_ON_BASE = 10
# Receipt error a factory-fresh WT10 gives to a direct session (not paired yet).
ERROR_NOT_PAIRED = 11

# Sent in direct mode to a base set up in the Typhur app, whose refusal then
# names the owner's account ID (see TyphurBase in device.py).
PLACEHOLDER_USER_ID = "000000000000000000"

# Shown on the base's pairing prompt: "<name> would like to pair with your device".
CLIENT_NAME = "Home Assistant"

ENVELOPE_MAGIC = b"\xaa\xaa"

# --- Models ----------------------------------------------------------------

# Advertised device type number (manufacturer data byte 0, low 7 bits) to model.
ADVERTISED_TYPES: dict[int, str] = {
    1: "WT03",
    3: "WT04",
    4: "WT05",
    6: "WT08",
    8: "WT01",
    12: "WT10",
    16: "WT14",
    17: "WT13",
}

# Typhur appliances sharing the advertisement format. The app only uses BLE to
# put these on Wi-Fi and controls them through the cloud, so they aren't bases.
APPLIANCE_TYPES: dict[int, str] = {
    0: "AF03",  # Dome air fryer
    11: "AF04",  # Dome 2 air fryer
    14: "CV03",  # oven
    15: "AF13",
}

MODEL_NAMES: dict[str, str] = {
    "WT01": "Sync One",
    "WT03": "Sync Dual",
    "WT04": "Sync Gold Quad",
    "WT05": "Sync Gold Dual",
    "WT08": "Sync Quad",
    "WT10": "Sync Gold Lite",
    "WT13": "Sync (WT13)",
    "WT14": "Sync (WT14)",
}

MODEL_PROBE_COUNTS: dict[str, int] = {
    "WT01": 1,
    "WT03": 2,
    "WT04": 4,
    "WT05": 2,
    "WT08": 4,
    "WT10": 1,
}
MAX_PROBES = 4

# Probe colors used by the base. WT03 calls its two probes dark and bright.
PROBE_COLOR_SLOTS: dict[str, int] = {
    "probe1": 1,
    "probe2": 2,
    "probe3": 3,
    "probe4": 4,
    "dark": 1,
    "bright": 2,
}

COOKING_STATES = [
    "standby",
    "searching",
    "charging",
    "charged",
    "cooking",
    "ready",
    "remove",
    "resting",
    "overheat",
    "error",
    "lost",
]
GLOBAL_STATUSES = ["online", "offline", "cooking", "error", "upgrading", "probe-pairing"]
BATTERY_STATUSES = ["normal", "charging", "charged"]

# Number of sensors along each probe (T1..T5) and their meaning in errorCode.
NUM_SENSORS = 5

RECEIPT_ERRORS: dict[int, str] = {
    1: "repeated command",
    2: "invalid target temperature",
    3: "probe not ready to start cooking",
    4: "probe is not cooking",
    5: "base error",
    6: "command format error",
    8: "probe is cooking and cannot do that",
    ERROR_CONFIRM_ON_BASE: "waiting for OK to be tapped on the base",
    ERROR_NOT_PAIRED: "not paired with this base",
}


class ProtocolError(ValueError):
    """Raised for frames or messages that can't be decoded."""


# ---------------------------------------------------------------------------
# CRC and envelope
# ---------------------------------------------------------------------------


def crc16(data: bytes) -> int:
    """CRC-16/XMODEM: polynomial 0x1021, initial value 0, no reflection."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def pack_envelope(json_bytes: bytes) -> bytes:
    """Wrap JSON bytes in the compressed Typhur envelope."""
    compressed = zstd.compress(json_bytes)
    if len(compressed) > 0x7FFF or len(json_bytes) > 0xFFFF:
        raise ProtocolError("message too large")
    body = len(compressed).to_bytes(2, "little") + len(json_bytes).to_bytes(2, "little") + compressed
    return (
        ENVELOPE_MAGIC
        + body
        + crc16(body).to_bytes(2, "little")
        + crc16(json_bytes).to_bytes(2, "little")
    )


def unpack_envelope(payload: bytes) -> bytes:
    """Validate a Typhur envelope and return the JSON bytes inside."""
    if len(payload) < 10 or payload[:2] != ENVELOPE_MAGIC:
        raise ProtocolError("not a Typhur envelope")
    zlen = int.from_bytes(payload[2:4], "little")
    rawlen = int.from_bytes(payload[4:6], "little")
    if len(payload) != zlen + 10:
        raise ProtocolError(f"envelope length {len(payload)} does not match {zlen + 10}")
    package_crc = int.from_bytes(payload[6 + zlen : 8 + zlen], "little")
    if crc16(payload[2 : 6 + zlen]) != package_crc:
        raise ProtocolError("envelope CRC mismatch")
    try:
        raw = zstd.decompress(payload[6 : 6 + zlen], max(rawlen, 1))
    except Exception as err:  # zstd libraries raise their own error types
        raise ProtocolError(f"zstd decompression failed: {err}") from err
    if len(raw) != rawlen:
        raise ProtocolError(f"decompressed {len(raw)} bytes, expected {rawlen}")
    if crc16(raw) != int.from_bytes(payload[8 + zlen : 10 + zlen], "little"):
        raise ProtocolError("message CRC mismatch")
    return raw


# ---------------------------------------------------------------------------
# BluFi framing
# ---------------------------------------------------------------------------


def build_frames(payload: bytes, first_sequence: int, max_frame: int) -> list[bytes]:
    """Split a payload into BluFi custom data frames.

    max_frame is the largest frame the link can carry (ATT MTU - 3).
    """
    chunk_size = min(max_frame, 255 + FRAME_HEADER_LEN) - FRAME_HEADER_LEN - 2
    if chunk_size < 1:
        raise ProtocolError("MTU too small")
    frames = []
    sequence = first_sequence
    remaining = payload
    while True:
        if len(remaining) <= chunk_size + 2:
            # Last frame: no fragment flag, no length prefix.
            frames.append(
                bytes([FRAME_TYPE_CUSTOM_DATA, 0, sequence & 0xFF, len(remaining)]) + remaining
            )
            return frames
        chunk = remaining[:chunk_size]
        data = len(remaining).to_bytes(2, "little") + chunk
        frames.append(bytes([FRAME_TYPE_CUSTOM_DATA, FC_FRAGMENT, sequence & 0xFF, len(data)]) + data)
        remaining = remaining[chunk_size:]
        sequence += 1


@dataclass(slots=True)
class Frame:
    frame_type: int
    control: int
    sequence: int
    data: bytes


class FrameAssembler:
    """Turns notification chunks into complete BluFi payloads."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._fragments = bytearray()
        self._fragment_type: int | None = None
        self._last_frame: Frame | None = None

    def reset(self) -> None:
        self._buffer.clear()
        self._fragments.clear()
        self._fragment_type = None
        self._last_frame = None

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        """Add notification bytes; return completed (frame type, payload) pairs."""
        self._buffer += data
        done: list[tuple[int, bytes]] = []
        while len(self._buffer) >= FRAME_HEADER_LEN:
            control = self._buffer[1]
            length = self._buffer[3]
            total = FRAME_HEADER_LEN + length + (2 if control & FC_CHECKSUM else 0)
            if len(self._buffer) < total:
                break
            frame = Frame(
                self._buffer[0],
                control,
                self._buffer[2],
                bytes(self._buffer[FRAME_HEADER_LEN : FRAME_HEADER_LEN + length]),
            )
            del self._buffer[:total]
            # Notifications can arrive twice (seen on BlueZ after a reconnect).
            # The sequence number makes consecutive frames differ, so an
            # identical one is a repeat.
            if frame == self._last_frame:
                continue
            self._last_frame = frame
            if frame.control & FC_ENCRYPTED:
                raise ProtocolError("encrypted BluFi frame (security negotiation is not supported)")
            if frame.control & FC_FRAGMENT:
                if len(frame.data) < 2:
                    raise ProtocolError("fragment without length prefix")
                self._fragment_type = frame.frame_type
                self._fragments += frame.data[2:]
                continue
            if self._fragments:
                payload = bytes(self._fragments) + frame.data
                self._fragments.clear()
                self._fragment_type = None
            else:
                payload = frame.data
            done.append((frame.frame_type, payload))
        return done


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def new_cmd_id() -> str:
    return uuid.uuid4().hex


def build_command(
    cmd_type: str,
    cmd_data: dict[str, Any],
    *,
    seq_no: int,
    device_id: str,
    device_type: str,
    cmd_id: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    now = time.time() if now is None else now
    return {
        "cmdId": cmd_id or new_cmd_id(),
        "cmdSeqNo": seq_no,
        "cmdType": cmd_type,
        "serverTime": int(now * 1000),
        "serverTimeSecond": int(now),
        "deviceId": device_id,
        "deviceType": device_type,
        "cmdData": cmd_data,
        "protocol": "BT",
    }


def trust_data(user_id: str, temperature_unit: str, mode: str = MODE_DIRECT) -> dict[str, Any]:
    """cmdData for BT:apply:trust. The base also adopts these display units."""
    fahrenheit = temperature_unit == "F"
    return {
        "userId": user_id,
        "deviceModel": CLIENT_NAME,
        "mode": mode,
        "lengthUnit": "inch" if fahrenheit else "cm",
        "temperatureUnit": "F" if fahrenheit else "C",
        "weightUnit": "oz" if fahrenheit else "g",
    }


def encode_command(command: dict[str, Any]) -> bytes:
    return pack_envelope(json.dumps(command, separators=(",", ":")).encode())


def decode_message(payload: bytes) -> dict[str, Any]:
    raw = unpack_envelope(payload)
    message = json.loads(raw.decode("utf-8"))
    if not isinstance(message, dict):
        raise ProtocolError("message is not a JSON object")
    return message


def device_id_from_address(address: str) -> str:
    return address.upper().replace(":", "")


def cmd_ids_match(sent: str, received: Any) -> bool:
    """Bases may return a shortened cmdId in receipts, so compare a prefix."""
    if not isinstance(received, str) or len(received) < 8:
        return False
    return sent.startswith(received) or received.startswith(sent[:20])


def model_from_cmd_type(cmd_type: Any) -> str | None:
    if isinstance(cmd_type, str) and ":" in cmd_type:
        prefix = cmd_type.split(":", 1)[0]
        if prefix.startswith("WT") and len(prefix) == 4:
            return prefix
    return None


def message_data(message: dict[str, Any]) -> dict[str, Any]:
    """Return cmdData as a dict; some firmware sends it as a JSON string."""
    data = message.get("cmdData")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return {}
    return data if isinstance(data, dict) else {}


@dataclass(slots=True, frozen=True)
class Receipt:
    cmd_id: str | None
    cmd_type: str | None
    success: bool
    error_code: int | None
    error_reason: str | None
    user_id: str | None

    @property
    def error_text(self) -> str | None:
        if self.error_reason:
            return self.error_reason
        if self.error_code is not None:
            return RECEIPT_ERRORS.get(self.error_code, f"error {self.error_code}")
        return None


def parse_receipt(message: dict[str, Any]) -> Receipt:
    data = message_data(message)
    error_code = data.get("cmdError")
    user_id = message.get("userId") or data.get("userId")
    return Receipt(
        cmd_id=data.get("cmdId") if isinstance(data.get("cmdId"), str) else None,
        cmd_type=data.get("cmdType") if isinstance(data.get("cmdType"), str) else None,
        success=data.get("executeResult") == "success",
        error_code=error_code if isinstance(error_code, int) and not isinstance(error_code, bool) else None,
        error_reason=data.get("errorReason") if isinstance(data.get("errorReason"), str) else None,
        user_id=user_id if isinstance(user_id, str) and user_id else None,
    )


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _int(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def decode_temperature(value: Any, hundredths: Any = None) -> float | None:
    """Fahrenheit x 10 plus an optional hundredths digit, to degrees F."""
    number = _number(value)
    if number is None:
        return None
    extra = _number(hundredths)
    result = number / 10
    if extra is not None and 0 <= extra <= 9:
        result += extra / 100
    return round(result, 2)


@dataclass(slots=True, frozen=True)
class ProbeStatus:
    """One probe from a status report."""

    slot: int
    color: str | None
    serial: str | None
    cooking_state: str | None
    battery: int | None
    temperature: float | None  # internal (food), degrees F
    ambient_temperature: float | None
    target_temperature: float | None
    sensor_temperatures: tuple[float | None, ...]  # T1..T5
    error_code: int | None
    elapsed_seconds: int | None
    total_seconds: int | None
    remaining_seconds: int | None
    raw: dict[str, Any] = field(repr=False, compare=False)

    @property
    def failed_sensors(self) -> list[int]:
        """Sensors (1-based) the probe reports as faulty in errorCode."""
        if not self.error_code:
            return []
        return [n for n in range(1, NUM_SENSORS + 2) if self.error_code & (1 << (n - 1))]

    @property
    def has_problem(self) -> bool:
        return bool(self.failed_sensors) or self.cooking_state in ("overheat", "error")


@dataclass(slots=True, frozen=True)
class BaseStatus:
    """A parsed <MODEL>:status:report."""

    model: str | None
    user_id: str | None
    app_version: str | None
    board_version: str | None
    global_status: str | None
    connect_status: str | None
    battery: int | None
    battery_status: str | None
    wifi_rssi: int | None
    wifi_configured: bool | None
    error_code: int | None
    probes: dict[int, ProbeStatus]
    raw: dict[str, Any] = field(repr=False, compare=False)


def parse_probe(raw: dict[str, Any], index: int) -> ProbeStatus:
    color = _str(raw.get("probeColor"))
    slot = PROBE_COLOR_SLOTS.get(color or "", index + 1)
    percentiles = _list(raw.get("temperaturePercentile"))

    def pct(i: int) -> Any:
        return percentiles[i] if i < len(percentiles) else None

    area = _list(raw.get("areaTemperature"))
    sensors = tuple(
        decode_temperature(area[i] if i < len(area) else None, pct(i + 2)) for i in range(NUM_SENSORS)
    )
    target = None
    set_params = _list(raw.get("setParams"))
    if set_params and isinstance(set_params[0], dict):
        target = decode_temperature(set_params[0].get("setTemperature"))
    return ProbeStatus(
        slot=slot,
        color=color,
        serial=_str(raw.get("deviceSn")),
        cooking_state=_str(raw.get("cookingState")),
        battery=_int(raw.get("batteryValue")),
        temperature=decode_temperature(raw.get("curTemperature"), pct(0)),
        ambient_temperature=decode_temperature(raw.get("curAmbientTemperature"), pct(1)),
        target_temperature=target,
        sensor_temperatures=sensors,
        error_code=_int(raw.get("errorCode")),
        elapsed_seconds=_int(raw.get("curCookSec")),
        total_seconds=_int(raw.get("totalCookSec")),
        remaining_seconds=_int(raw.get("curRemainedSec")),
        raw=raw,
    )


def is_status_report(message: dict[str, Any]) -> bool:
    cmd_type = message.get("cmdType")
    return isinstance(cmd_type, str) and cmd_type.endswith(STATUS_REPORT_SUFFIX)


def parse_status(message: dict[str, Any]) -> BaseStatus:
    data = message_data(message)
    probes: dict[int, ProbeStatus] = {}
    for index, raw in enumerate(_list(data.get("probes"))):
        if isinstance(raw, dict):
            probe = parse_probe(raw, index)
            probes[probe.slot] = probe
    wifi_configured = data.get("hasWifiConfig")
    return BaseStatus(
        model=model_from_cmd_type(message.get("cmdType")),
        user_id=_str(message.get("userId")),
        app_version=_str(message.get("appVersion")),
        board_version=_str(message.get("controlBoardVersion")),
        global_status=_str(data.get("globalStatus")),
        connect_status=_str(data.get("connectStatus")),
        battery=_int(data.get("batteryValue")),
        battery_status=_str(data.get("batteryStatus")),
        wifi_rssi=_int(data.get("wifiRssi")),
        wifi_configured=wifi_configured if isinstance(wifi_configured, bool) else None,
        error_code=_int(data.get("errorCode")),
        probes=probes,
        raw=message,
    )


# ---------------------------------------------------------------------------
# Advertisement
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class Advertisement:
    """Manufacturer data a base broadcasts (parsed the way the app does)."""

    device_type: int
    model: str | None
    serial: str | None
    version: int | None
    charging: bool
    low_battery: bool
    has_user: bool
    connected_to_phone: bool
    pairing: bool
    base_state: int
    probe_states: tuple[int, int, int, int]


def parse_advertisement(manufacturer_data: dict[int, bytes]) -> Advertisement | None:
    """Parse Typhur manufacturer data.

    The app rebuilds a 26-byte buffer from every manufacturer data entry:
    the 16-bit key (little-endian) followed by its value. The key is not a
    real company ID; its low byte is the device type.
    """
    if not manufacturer_data:
        return None
    buf = bytearray()
    for key, value in manufacturer_data.items():
        buf += key.to_bytes(2, "little") + bytes(value)
    buf = bytes(buf[:26]).ljust(26, b"\0")
    device_type = buf[0] & 0x7F
    serial = None
    if not buf[0] & 0x80:
        serial = buf[1:21].rstrip(b"\0").decode("ascii", "replace") or None
    flags = buf[22]
    return Advertisement(
        device_type=device_type,
        model=ADVERTISED_TYPES.get(device_type),
        serial=serial,
        version=buf[21] if buf[21] else None,
        connected_to_phone=bool(flags & 0x01),
        has_user=bool(flags & 0x02),
        low_battery=bool(flags & 0x04),
        charging=bool(flags & 0x08),
        base_state=(flags >> 4) & 0x03,
        pairing=bool(flags & 0x40),
        probe_states=(buf[24] & 0x0F, buf[24] >> 4, buf[23] & 0x0F, buf[23] >> 4),
    )


def model_from_name(name: str | None) -> str | None:
    """Advertised names look like Typhur-WT05-xxxx."""
    if not name:
        return None
    for part in name.replace("_", "-").split("-"):
        if part.upper() in MODEL_NAMES:
            return part.upper()
    return None
