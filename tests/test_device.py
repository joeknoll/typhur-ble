"""Session tests for device.py against a simulated base station.

bleak and bleak-retry-connector are replaced with small stubs, so this runs
without Home Assistant or a Bluetooth adapter.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types

from conftest import FIXTURES, PACKAGE, protocol

# --- bleak stubs -------------------------------------------------------------


class BleakError(Exception):
    pass


def _install_stubs() -> None:
    if "bleak" in sys.modules and hasattr(sys.modules["bleak"], "_typhur_stub"):
        return
    bleak = types.ModuleType("bleak")
    bleak._typhur_stub = True
    bleak.BleakClient = object
    exc = types.ModuleType("bleak.exc")
    exc.BleakError = BleakError
    backends = types.ModuleType("bleak.backends")
    characteristic = types.ModuleType("bleak.backends.characteristic")
    characteristic.BleakGATTCharacteristic = object
    device = types.ModuleType("bleak.backends.device")
    device.BLEDevice = object
    retry = types.ModuleType("bleak_retry_connector")
    retry.BleakClientWithServiceCache = object

    async def establish_connection(_cls, ble_device, _name, **kwargs):
        ble_device.disconnected_callback = kwargs.get("disconnected_callback")
        ble_device.client.connected = True
        return ble_device.client

    retry.establish_connection = establish_connection
    sys.modules.update(
        {
            "bleak": bleak,
            "bleak.exc": exc,
            "bleak.backends": backends,
            "bleak.backends.characteristic": characteristic,
            "bleak.backends.device": device,
            "bleak_retry_connector": retry,
        }
    )


_install_stubs()


def _load_device():
    package = types.ModuleType("typhur_ble")
    package.__path__ = [str(PACKAGE)]
    sys.modules["typhur_ble"] = package
    for name in ("zstd", "protocol", "device"):
        spec = importlib.util.spec_from_file_location(f"typhur_ble.{name}", PACKAGE / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"typhur_ble.{name}"] = module
        spec.loader.exec_module(module)
    return sys.modules["typhur_ble.device"]


device_module = _load_device()

# --- simulated base ----------------------------------------------------------

class FakeChar:
    uuid = protocol.WRITE_CHAR_UUID
    properties = ["write", "write-without-response"]


class FakeServices:
    def get_characteristic(self, _uuid):
        return FakeChar()


class FakeBase:
    """Behaves like a base, based on a factory-fresh WT10 and the official app.

    owner: the user ID the base is paired with (None when factory fresh).
    app_owner: the owner is a Typhur app account, so a refused direct session
        names it (as ha-typhur-sync-gold-ble saw).
    confirm: whether someone taps OK on the pairing prompt. If nobody does,
        the base sends a failure (error 11) when the prompt times out, as the
        WT10 did.
    """

    def __init__(
        self,
        *,
        owner: str | None = None,
        app_owner: bool = False,
        confirm: bool = True,
        answer_status: str = "device:status:request",
    ) -> None:
        self.owner = owner
        self.app_owner = app_owner
        self.confirm = confirm
        self.answer_status = answer_status
        self.trusted = False
        self.client = FakeClient(self)
        self.disconnected_callback = None
        self.received: list[dict] = []
        self.frames_in: list[bytes] = []
        self._assembler = protocol.FrameAssembler()
        self._seq = 0

    def on_write(self, frame: bytes) -> None:
        self.frames_in.append(frame)
        for _type, payload in self._assembler.feed(frame):
            message = protocol.decode_message(payload)
            self.received.append(message)
            self.respond(message)

    def send(self, message: dict, delay: float = 0) -> None:
        payload = protocol.pack_envelope(json.dumps(message).encode())
        loop = asyncio.get_running_loop()
        for frame in protocol.build_frames(payload, self._seq, 64):
            self._seq += 1
            # Deliver later, as a real notification would arrive.
            loop.call_later(delay, self.client.notify, frame)

    def receipt(self, command: dict, success: bool, error: int | None = None, **extra) -> dict:
        data = {
            # Bases shorten the echoed cmdId.
            "cmdId": command["cmdId"][:20],
            "cmdType": command["cmdType"],
            "executeResult": "success" if success else "failure",
        }
        if error is not None:
            data["cmdError"] = error
        return {
            "cmdId": "dev" + command["cmdId"][:10],
            "cmdSeqNo": 1,
            "cmdType": "device:cmd:receipt",
            "deviceTimeSecond": 1,
            "appVersion": "1.3.7",
            "controlBoardVersion": "2.1.0",
            "protocol": "BT",
            **extra,
            "cmdData": data,
        }

    def respond(self, command: dict) -> None:
        cmd_type = command["cmdType"]
        if cmd_type == "BT:apply:trust":
            user = command["cmdData"]["userId"]
            mode = command["cmdData"]["mode"]
            if mode == "direct":
                if self.owner is not None and user == self.owner:
                    self.trusted = True
                    self.send(self.receipt(command, True))
                elif self.owner is not None and self.app_owner:
                    self.send(self.receipt(command, False, 11, userId=self.owner))
                else:
                    self.send(self.receipt(command, False, 11))
            else:  # pair: prompt on the screen, answer again after OK
                self.send(self.receipt(command, False, 10))
                if self.confirm:
                    self.owner, self.app_owner, self.trusted = user, False, True
                    self.send(self.receipt(command, True), delay=0.05)
                else:
                    self.send(self.receipt(command, False, 11), delay=0.1)
        elif cmd_type == self.answer_status and self.trusted:
            report = json.loads((FIXTURES / "status_report.json").read_text())
            report["userId"] = self.owner
            self.send(report)


class FakeClient:
    def __init__(self, base: FakeBase) -> None:
        self.base = base
        self.connected = False
        self.services = FakeServices()
        self.mtu_size = 100
        self._callback = None

    @property
    def is_connected(self) -> bool:
        return self.connected

    async def start_notify(self, _uuid, callback) -> None:
        self._callback = callback

    async def write_gatt_char(self, _char, data, response=True) -> None:
        assert len(data) <= self.mtu_size - 3
        self.base.on_write(bytes(data))

    def notify(self, frame: bytes) -> None:
        if self._callback:
            self._callback(None, bytearray(frame))

    async def disconnect(self) -> None:
        self.connected = False


def _run(coro):
    return asyncio.run(coro)


def _make(fake: FakeBase, *, has_user: bool | None = None, **kwargs):
    base = device_module.TyphurBase("AA:BB:CC:DD:EE:FF", "Typhur test", **kwargs)
    saved: dict = {}
    base.set_save_callback(saved.update)
    base.set_ble_device(fake)
    if has_user is not None:
        base.set_advertisement(
            protocol_adv(has_user=has_user)
        )
    return base, saved


def protocol_adv(*, has_user: bool):
    adv_cls = sys.modules["typhur_ble.protocol"].Advertisement
    return adv_cls(
        device_type=12, model="WT10", serial=None, version=3, charging=False,
        low_battery=False, has_user=has_user, connected_to_phone=False, pairing=False,
        base_state=0, probe_states=(0, 0, 0, 0),
    )


def _trust(fake: FakeBase) -> list[tuple[str, str]]:
    return [
        (m["cmdData"]["mode"], m["cmdData"]["userId"])
        for m in fake.received
        if m["cmdType"] == "BT:apply:trust"
    ]


def test_factory_fresh_base_pairs():
    """The WT10 case: no owner, advertisement says no user. Pair straight away."""
    async def scenario():
        fake = FakeBase()
        base, saved = _make(fake, has_user=False)
        await base.connect(pair=True)
        trust = _trust(fake)
        assert [mode for mode, _ in trust] == ["pair"]
        user = trust[0][1]
        assert len(user) == 18 and user.isdigit() and user != protocol.PLACEHOLDER_USER_ID
        assert saved["user_id"] == user and saved["paired"] is True
        assert base.trusted and base.paired
        assert "BT:Pair:Result" in [m["cmdType"] for m in fake.received]
        assert base.status is not None and base.status.probes[1].temperature == 134.27
        trust_cmd = next(m for m in fake.received if m["cmdType"] == "BT:apply:trust")
        assert trust_cmd["cmdData"]["deviceModel"] == "Home Assistant"
        # Messages longer than one frame were fragmented and reassembled.
        assert any(f[1] & protocol.FC_FRAGMENT for f in fake.frames_in)

    _run(scenario())


def test_background_connection_never_pairs():
    """Without pair=True, a base that needs pairing raises instead of prompting."""
    async def scenario():
        fake = FakeBase()
        base, saved = _make(fake, has_user=False)
        try:
            await base.connect()
        except device_module.PairingRequired:
            pass
        else:
            raise AssertionError("expected PairingRequired")
        # The advertisement already said it's unpaired: nothing was sent.
        assert _trust(fake) == []
        assert not base.connected and not fake.client.connected
        assert "paired" not in saved and "user_id" not in saved

    _run(scenario())


def test_paired_entry_on_reset_base_requires_pairing():
    """A base reset after pairing refuses the saved ID; that also needs the dialog."""
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False, user_id="111111111111111111", paired=True)
        try:
            await base.connect()
        except device_module.PairingRequired:
            pass
        else:
            raise AssertionError("expected PairingRequired")
        assert _trust(fake) == [("direct", "111111111111111111")]

    _run(scenario())


def test_fresh_base_unknown_advertisement_falls_back_to_pairing():
    """Without an advertisement, a direct session is tried first; error 11 leads to pairing."""
    async def scenario():
        fake = FakeBase()
        base, saved = _make(fake)
        await base.connect(pair=True)
        assert [mode for mode, _ in _trust(fake)] == ["direct", "pair"]
        assert base.paired and saved["paired"] is True

    _run(scenario())


def test_paired_base_uses_direct_session():
    async def scenario():
        fake = FakeBase(owner="111111111111111111")
        base, saved = _make(
            fake, has_user=True, user_id="111111111111111111", paired=True
        )
        await base.connect()
        assert _trust(fake) == [("direct", "111111111111111111")]
        assert base.status is not None
        assert "user_id" not in saved and "paired" not in saved

    _run(scenario())


def test_notifications_delivered_twice():
    async def scenario():
        fake = FakeBase(owner="111111111111111111")
        notify = fake.client.notify

        def notify_twice(frame: bytes) -> None:
            notify(frame)
            notify(frame)

        fake.client.notify = notify_twice
        base, _ = _make(fake, has_user=True, user_id="111111111111111111", paired=True)
        await base.connect()
        assert _trust(fake) == [("direct", "111111111111111111")]
        assert base.status is not None

    _run(scenario())


def test_reconnect_after_pairing_is_direct():
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False)
        await base.connect(pair=True)
        await base.disconnect()
        fake.trusted = False
        fake.client.connected = False
        fake.received.clear()
        await base.connect()
        assert [mode for mode, _ in _trust(fake)] == ["direct"]

    _run(scenario())


def test_app_paired_base_adopts_owner():
    """A base set up in the Typhur app names its owner when refusing a direct session."""
    async def scenario():
        fake = FakeBase(owner="987654321098765432", app_owner=True)
        base, saved = _make(fake, has_user=True)
        await base.connect()
        assert _trust(fake) == [
            ("direct", protocol.PLACEHOLDER_USER_ID),
            ("direct", "987654321098765432"),
        ]
        assert saved["user_id"] == "987654321098765432" and saved["paired"] is True
        assert base.status is not None

    _run(scenario())


def test_pairing_not_confirmed():
    """The prompt timed out: the base's error-11 receipt ends the wait."""
    async def scenario():
        fake = FakeBase(confirm=False)
        base, saved = _make(fake, has_user=False)
        try:
            await asyncio.wait_for(base.connect(pair=True), 5)
        except device_module.PairingNotConfirmed:
            pass
        else:
            raise AssertionError("expected PairingNotConfirmed")
        assert not base.connected and not fake.client.connected and not base.paired
        # The generated ID is kept, so the next attempt pairs with the same one.
        assert saved["paired"] is False and len(saved["user_id"]) == 18

    _run(scenario())


def test_closing_the_dialog_drops_the_link():
    """Cancelling a pairing connect (the setup dialog was closed) disconnects."""
    async def scenario():
        device_module._CONFIRM_TIMEOUT = 30
        fake = FakeBase(confirm=False)
        base, _ = _make(fake, has_user=False)
        task = asyncio.ensure_future(base.connect(pair=True))
        await asyncio.sleep(0.05)  # waiting for OK by now
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert not base.connected and not fake.client.connected

    _run(scenario())


def test_model_specific_status_request_fallback():
    async def scenario():
        device_module._STATUS_TIMEOUT = 0.2
        fake = FakeBase(answer_status="WT04:status:request")
        base, _ = _make(fake, model="WT04")
        await base.connect(pair=True)
        types_sent = [m["cmdType"] for m in fake.received]
        assert types_sent[-2:] == ["device:status:request", "WT04:status:request"]
        assert base.status is not None

    _run(scenario())


def test_only_decoded_messages_count_as_activity():
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False)
        await base.connect(pair=True)
        payload = protocol.pack_envelope(b'{"cmdType": "test"}')
        (good,) = protocol.build_frames(payload, 0, 200)
        (corrupt,) = protocol.build_frames(payload[:-1], 1, 200)
        encrypted = bytes([protocol.FRAME_TYPE_CUSTOM_DATA, protocol.FC_ENCRYPTED, 2, 1, 0])

        base.last_message_monotonic = 0.0
        fake.client.notify(corrupt)
        fake.client.notify(encrypted)
        assert base.last_message_monotonic == 0.0
        fake.client.notify(good)
        assert base.last_message_monotonic > 0.0

    _run(scenario())


def test_command_fields():
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False, model="WT05", temperature_unit="C")
        await base.connect(pair=True)
        trust = fake.received[0]
        assert trust["deviceId"] == "AABBCCDDEEFF"
        assert trust["deviceType"] == "WT05"
        assert trust["protocol"] == "BT"
        assert trust["cmdData"]["temperatureUnit"] == "C"
        assert [m["cmdSeqNo"] for m in fake.received] == list(range(1, len(fake.received) + 1))

    _run(scenario())
