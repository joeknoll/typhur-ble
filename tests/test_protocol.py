"""Tests for BluFi framing, the Typhur envelope and status parsing."""

from __future__ import annotations

import json

import pytest

from conftest import FIXTURES, protocol, zstd


def _status_message() -> dict:
    return json.loads((FIXTURES / "status_report.json").read_text())


def _device_envelope(json_bytes: bytes, compressed: bytes) -> bytes:
    """An envelope as a base sends it, with real zstd output inside."""
    body = len(compressed).to_bytes(2, "little") + len(json_bytes).to_bytes(2, "little") + compressed
    return (
        b"\xaa\xaa"
        + body
        + protocol.crc16(body).to_bytes(2, "little")
        + protocol.crc16(json_bytes).to_bytes(2, "little")
    )


# --- CRC and envelope ------------------------------------------------------


def test_crc16_xmodem_check_value():
    # Standard check value for CRC-16/XMODEM.
    assert protocol.crc16(b"123456789") == 0x31C3


def test_envelope_round_trip():
    raw = json.dumps({"cmdType": "device:status:request", "cmdData": {}}).encode()
    packed = protocol.pack_envelope(raw)
    assert packed[:2] == b"\xaa\xaa"
    assert protocol.unpack_envelope(packed) == raw


def test_envelope_from_real_zstd():
    raw = (FIXTURES / "status_report.json").read_bytes()
    compressed = bytes.fromhex((FIXTURES / "status_report.zst19.hex").read_text().strip())
    message = protocol.decode_message(_device_envelope(raw, compressed))
    assert message["cmdType"] == "WT04:status:report"


def test_envelope_rejects_bad_crc():
    packed = bytearray(protocol.pack_envelope(b'{"a":1}'))
    packed[7] ^= 0xFF
    with pytest.raises(protocol.ProtocolError):
        protocol.unpack_envelope(bytes(packed))


def test_envelope_rejects_wrong_length():
    packed = protocol.pack_envelope(b'{"a":1}')
    with pytest.raises(protocol.ProtocolError):
        protocol.unpack_envelope(packed + b"\x00")


def test_stored_frames_work_without_a_library():
    raw = b'{"cmdType":"BT:apply:trust"}'
    packed = protocol.pack_envelope(raw)
    zlen = int.from_bytes(packed[2:4], "little")
    assert zstd.decompress_pure(packed[6 : 6 + zlen]) == raw


# --- BluFi framing ---------------------------------------------------------


def test_single_frame():
    frames = protocol.build_frames(b"hello", 0, 244)
    assert frames == [bytes([0x4D, 0x00, 0x00, 5]) + b"hello"]


def test_fragments_follow_blufi():
    payload = bytes(range(256)) * 2  # 512 bytes
    frames = protocol.build_frames(payload, 7, 64)  # 58-byte chunks
    chunk = 64 - 4 - 2
    for index, frame in enumerate(frames[:-1]):
        assert frame[0] == 0x4D
        assert frame[1] == protocol.FC_FRAGMENT
        assert frame[2] == 7 + index
        assert frame[3] == len(frame) - 4 == chunk + 2
        # Every fragment carries the count of bytes remaining, this one included.
        assert int.from_bytes(frame[4:6], "little") == len(payload) - index * chunk
    last = frames[-1]
    assert last[1] == 0 and len(last) <= 64
    rebuilt = b"".join(f[6:] for f in frames[:-1]) + last[4:]
    assert rebuilt == payload


def test_short_tail_joins_the_last_frame():
    # 60 bytes with 58-byte chunks: the 2 left over go into one last frame.
    frames = protocol.build_frames(bytes(60), 0, 64)
    assert len(frames) == 1 and frames[0][3] == 60


def test_assembler_round_trip_split_notifications():
    payload = protocol.pack_envelope(json.dumps(_status_message()).encode())
    frames = protocol.build_frames(payload, 0, 100)
    stream = b"".join(frames)
    assembler = protocol.FrameAssembler()
    results = []
    # Feed in awkward pieces, as notifications may split or join frames.
    for start in range(0, len(stream), 37):
        results += assembler.feed(stream[start : start + 37])
    assert results == [(0x4D, payload)]


def test_assembler_drops_repeated_frames():
    payload = protocol.pack_envelope(json.dumps(_status_message()).encode())
    assembler = protocol.FrameAssembler()
    results = []
    sequence = 250  # the 8-bit sequence number wraps during the second message
    for _ in range(2):
        frames = protocol.build_frames(payload, sequence, 100)
        sequence = (sequence + len(frames)) & 0xFF
        for frame in frames:
            results += assembler.feed(frame)
            results += assembler.feed(frame)
    assert results == [(0x4D, payload)] * 2


def test_assembler_rejects_encrypted_frames():
    with pytest.raises(protocol.ProtocolError):
        protocol.FrameAssembler().feed(bytes([0x4D, protocol.FC_ENCRYPTED, 0, 1, 0]))


# --- Commands and receipts -------------------------------------------------


def test_build_trust_command():
    command = protocol.build_command(
        protocol.CMD_APPLY_TRUST,
        protocol.trust_data(protocol.PLACEHOLDER_USER_ID, "C"),
        seq_no=1,
        device_id=protocol.device_id_from_address("aa:bb:cc:dd:ee:ff"),
        device_type="WT05",
        cmd_id="0123456789abcdef0123456789abcdef",
        now=1_732_800_000.5,
    )
    assert command == {
        "cmdId": "0123456789abcdef0123456789abcdef",
        "cmdSeqNo": 1,
        "cmdType": "BT:apply:trust",
        "serverTime": 1_732_800_000_500,
        "serverTimeSecond": 1_732_800_000,
        "deviceId": "AABBCCDDEEFF",
        "deviceType": "WT05",
        "cmdData": {
            "userId": "000000000000000000",
            "deviceModel": "Home Assistant",
            "mode": "direct",
            "lengthUnit": "cm",
            "temperatureUnit": "C",
            "weightUnit": "g",
        },
        "protocol": "BT",
    }


def test_receipt_with_bound_user():
    receipt = protocol.parse_receipt(
        {
            "cmdType": "device:cmd:receipt",
            "userId": "987654321098765432",
            "cmdData": {
                "cmdId": "0123456789abcdef0123",
                "cmdType": "BT:apply:trust",
                "executeResult": "failure",
                "cmdError": 5,
            },
        }
    )
    assert not receipt.success
    assert receipt.user_id == "987654321098765432"
    assert receipt.error_text == "base error"
    # Bases may shorten the cmdId they echo back.
    assert protocol.cmd_ids_match("0123456789abcdef0123456789abcdef", receipt.cmd_id)
    assert not protocol.cmd_ids_match("ffff456789abcdef0123456789abcdef", receipt.cmd_id)


def test_cmd_data_as_string():
    message = {"cmdType": "x", "cmdData": json.dumps({"executeResult": "success"})}
    assert protocol.parse_receipt(message).success


# --- Status ----------------------------------------------------------------


def test_temperature_decoding():
    assert protocol.decode_temperature(1342, 7) == 134.27
    assert protocol.decode_temperature(1342) == 134.2
    assert protocol.decode_temperature(-40) == -4.0
    assert protocol.decode_temperature(None, 3) is None
    assert protocol.decode_temperature(1342, 12) == 134.2  # not a single digit: ignored


def test_parse_status_report():
    status = protocol.parse_status(_status_message())
    assert status.model == "WT04"
    assert status.global_status == "cooking"
    assert status.battery == 87
    assert status.wifi_rssi == -55
    assert status.wifi_configured is True
    assert status.app_version == "1.3.7"
    assert sorted(status.probes) == [1, 2, 3, 4]

    p1 = status.probes[1]
    assert p1.temperature == 134.27
    assert p1.ambient_temperature == 225.13
    assert p1.target_temperature == 145.0
    assert p1.sensor_temperatures == (134.27, 138.81, 145.0, 170.25, 201.09)
    assert p1.elapsed_seconds == 2712
    assert p1.remaining_seconds == 840
    assert not p1.has_problem

    p2 = status.probes[2]
    assert p2.cooking_state == "charging"
    assert p2.temperature == 71.2  # no percentile list: tenths only

    p3 = status.probes[3]
    assert p3.has_problem
    assert p3.failed_sensors == [5]

    p4 = status.probes[4]
    assert p4.cooking_state == "lost"
    assert p4.temperature is None


def test_wt03_probe_colors():
    message = {
        "cmdType": "WT03:status:report",
        "cmdData": {"probes": [{"probeColor": "bright"}, {"probeColor": "dark"}]},
    }
    status = protocol.parse_status(message)
    assert status.probes[1].color == "dark"
    assert status.probes[2].color == "bright"


def test_probes_as_json_string():
    message = {"cmdType": "WT05:status:report", "cmdData": {"probes": json.dumps([{"probeColor": "probe2"}])}}
    assert list(protocol.parse_status(message).probes) == [2]


def test_floats_accepted():
    probe = protocol.parse_probe({"curTemperature": 1342.0, "batteryValue": 50.0}, 0)
    assert probe.temperature == 134.2 and probe.battery == 50


# --- Advertisement ---------------------------------------------------------


def test_parse_advertisement():
    # Byte 0: type 3 (WT04), serial follows. The 16-bit manufacturer data key
    # is the first two bytes of that buffer, little-endian.
    serial = b"WT04ABCDEFGH1234".ljust(20, b"\0")
    buf = bytes([0x03]) + serial + bytes([7, 0x4B, 0x21, 0x63])
    manufacturer_data = {int.from_bytes(buf[:2], "little"): buf[2:]}
    adv = protocol.parse_advertisement(manufacturer_data)
    assert adv.model == "WT04"
    assert adv.serial == "WT04ABCDEFGH1234"
    assert adv.version == 7
    # 0x4B = 0100 1011: connected to phone, has user, charging, pairing.
    assert adv.connected_to_phone and adv.has_user and adv.charging and adv.pairing
    assert not adv.low_battery
    assert adv.probe_states == (3, 6, 1, 2)


def test_appliance_advertisement_is_not_a_base():
    # Type 11 is the AF04 air fryer: parsed, but no thermometer model.
    buf = bytes([11]) + b"AF04XXXXXXXX".ljust(20, b"\0") + bytes([1, 0, 0, 0])
    adv = protocol.parse_advertisement({int.from_bytes(buf[:2], "little"): buf[2:]})
    assert adv.model is None
    assert adv.device_type in protocol.APPLIANCE_TYPES


def test_parse_advertisement_empty():
    assert protocol.parse_advertisement({}) is None


def test_model_from_name():
    assert protocol.model_from_name("Typhur-WT05-1A2B") == "WT05"
    assert protocol.model_from_name("Typhur") is None
