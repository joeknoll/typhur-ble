"""BLE connection handling for a Typhur base station."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import secrets
import time
from typing import Any

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .protocol import (
    CMD_APPLY_TRUST,
    CMD_PAIR_RESULT,
    CMD_RECEIPT,
    CMD_STATUS_REQUEST,
    ERROR_CONFIRM_ON_BASE,
    FRAME_TYPE_CUSTOM_DATA,
    MODE_DIRECT,
    MODE_PAIR,
    NOTIFY_CHAR_UUID,
    PLACEHOLDER_USER_ID,
    PROBE_SEARCH_SUFFIX,
    WRITE_CHAR_UUID,
    Advertisement,
    BaseStatus,
    FrameAssembler,
    ProtocolError,
    Receipt,
    build_command,
    build_frames,
    cmd_ids_match,
    decode_message,
    device_id_from_address,
    encode_command,
    is_status_report,
    parse_receipt,
    parse_status,
    trust_data,
)

_LOGGER = logging.getLogger(__name__)

# Seconds to wait for a receipt to a command.
_RECEIPT_TIMEOUT = 10.0
# Seconds to wait for someone to tap OK on the base. The base shows the
# pairing prompt for about 29 seconds; the app waits 35.
_CONFIRM_TIMEOUT = 35.0
# Seconds to wait for the first status report after asking for one.
_STATUS_TIMEOUT = 10.0
# Pause between writing fragments of one message.
_FRAGMENT_DELAY = 0.05
# Used when the link doesn't report its MTU: the BLE minimum of 23, minus 3.
_DEFAULT_MAX_FRAME = 20
# The app negotiates an MTU of 251; larger frames gain nothing.
_MAX_FRAME = 247


class PairingRequired(BleakError):
    """The base must be paired, and this connection wasn't allowed to pair."""


class PairingNotConfirmed(BleakError):
    """Nobody tapped OK on the base's pairing prompt in time."""


class TrustRefused(BleakError):
    """The base refused to start a session."""


def new_user_id() -> str:
    """A random 18-digit ID, shaped like a Typhur account ID, to pair with."""
    return str(secrets.randbelow(9 * 10**17) + 10**17)


class TyphurBase:
    """A connection to one Typhur base and its latest readings."""

    def __init__(
        self,
        address: str,
        name: str,
        *,
        user_id: str | None = None,
        paired: bool = False,
        model: str | None = None,
        temperature_unit: str = "F",
    ) -> None:
        self.address = address
        self.name = name
        # The ID the base knows us by. Either generated here and confirmed by
        # pairing, or the Typhur account ID of a base set up in the app.
        self.user_id = user_id
        self.paired = paired
        self.model = model
        self.temperature_unit = temperature_unit
        self._on_save: Callable[[dict[str, Any]], None] | None = None

        self.status: BaseStatus | None = None
        self.advertisement: Advertisement | None = None
        self.last_message_monotonic: float | None = None
        self.last_status_monotonic: float | None = None
        self.last_receipt: Receipt | None = None
        self.last_unknown_message: dict[str, Any] | None = None
        self.trusted: bool | None = None

        self._ble_device: BLEDevice | None = None
        self._client: BleakClient | None = None
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._assembler = FrameAssembler()
        self._sequence = 0
        self._cmd_seq_no = 0
        self._pending: dict[str, asyncio.Queue[Receipt | None]] = {}
        self._status_event = asyncio.Event()
        self._listeners: list[Callable[[], None]] = []

    # -- state / listeners -------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def busy(self) -> bool:
        """True while a connection is being set up."""
        return self._connect_lock.locked()

    def set_save_callback(self, on_save: Callable[[dict[str, Any]], None] | None) -> None:
        """Persist what the base teaches us (user_id, paired, model)."""
        self._on_save = on_save

    def set_ble_device(self, ble_device: BLEDevice) -> None:
        self._ble_device = ble_device

    def set_advertisement(self, advertisement: Advertisement | None) -> None:
        if advertisement is None:
            return
        self.advertisement = advertisement
        if advertisement.model and not self.model:
            self.model = advertisement.model
            self._save(model=advertisement.model)

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for state changes; returns an unsubscribe function."""
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def _notify_listeners(self) -> None:
        for listener in list(self._listeners):
            listener()

    def _save(self, **values: Any) -> None:
        if self._on_save is not None:
            self._on_save(values)

    # -- connection --------------------------------------------------------

    async def connect(self, *, pair: bool = False) -> None:
        """Connect, start a trusted session, and ask for the first status report.

        pair: allow pairing, which needs someone at the base to tap OK.
        Without it, a base that needs pairing raises PairingRequired.
        """
        async with self._connect_lock:
            if self.connected:
                return
            if self._ble_device is None:
                raise BleakError(f"{self.address} has not been seen by any Bluetooth adapter")

            _LOGGER.debug("%s: connecting", self.address)
            client = await establish_connection(
                BleakClientWithServiceCache,
                self._ble_device,
                self.name,
                disconnected_callback=self._handle_disconnect,
                ble_device_callback=lambda: self._ble_device,
                max_attempts=3,
            )
            self._assembler.reset()
            self._sequence = 0
            self._status_event.clear()
            # Readings from an earlier connection aren't current any more.
            self.status = None
            self.last_status_monotonic = None
            self.last_message_monotonic = time.monotonic()
            self._client = client
            try:
                await self._acquire_mtu(client)
                await client.start_notify(NOTIFY_CHAR_UUID, self._handle_notification)
                await self._start_session(pair)
                if not await self.request_status():
                    _LOGGER.warning(
                        "%s: connected, but the base sent no status report", self.address
                    )
            except BaseException:  # cancellation too: never leave the link open
                self._client = None
                self._cancel_pending()
                await self._disconnect_client(client)
                raise
            _LOGGER.info("%s: connected", self.address)
            self._notify_listeners()

    async def _acquire_mtu(self, client: BleakClient) -> None:
        """Learn the negotiated MTU so messages go out in as few frames as possible.

        On BlueZ, bleak reports the 23-byte default until its private
        _acquire_mtu() is called; ESPHome proxies report the real value
        already. Failing here only means smaller frames.
        """
        backend = getattr(client, "_backend", None)
        acquire = getattr(backend, "_acquire_mtu", None)
        if acquire is None:  # only the BlueZ backend has it
            return
        try:
            await acquire()
        except Exception as err:  # noqa: BLE001 - best effort
            _LOGGER.debug("%s: couldn't read the MTU: %r", self.address, err)
        _LOGGER.debug("%s: MTU %s", self.address, getattr(client, "mtu_size", None))

    async def _start_session(self, pair: bool) -> None:
        """Send BT:apply:trust the way the official app does.

        The app uses mode "direct" for a base already in the user's device
        list and mode "pair" to add a new one. In pair mode the base answers
        with error 10, shows "<name> would like to pair with your device", and
        sends a second receipt once someone taps OK. A base refuses direct
        sessions (error 11) until it has been paired.

        A base set up in the Typhur app names its owner's account ID when it
        refuses a direct session; ha-typhur-sync-gold-ble found that a direct
        session with that ID works, so that is tried before pairing.
        """
        unpaired = self.advertisement is not None and not self.advertisement.has_user
        if self.paired or not unpaired:
            if await self._try_direct(self.user_id or PLACEHOLDER_USER_ID):
                return
        if not pair:
            self.trusted = False
            raise PairingRequired("the base needs to be paired with Home Assistant")
        await self._pair()

    async def _try_direct(self, user_id: str) -> bool:
        for attempt in range(2):
            receipt = await self._trust(user_id, MODE_DIRECT)
            if receipt is None:
                # Some firmware may not answer at all; carry on and see
                # whether readings arrive.
                _LOGGER.debug("%s: no reply to %s", self.address, CMD_APPLY_TRUST)
                self.trusted = None
                return True
            if receipt.success:
                self._trusted(user_id)
                return True
            _LOGGER.debug(
                "%s: direct session refused (%s)", self.address, receipt.error_text
            )
            if attempt == 0 and receipt.user_id and receipt.user_id != user_id:
                user_id = receipt.user_id
                continue
            return False
        return False

    async def _pair(self) -> None:
        if not self.user_id or self.user_id == PLACEHOLDER_USER_ID:
            self.user_id = new_user_id()
            self._save(user_id=self.user_id, paired=False)
        _LOGGER.info("%s: asking the base to pair with Home Assistant", self.address)
        cmd_id, queue = await self._send_tracked(
            CMD_APPLY_TRUST, trust_data(self.user_id, self.temperature_unit, MODE_PAIR)
        )
        try:
            receipt = await self._next_receipt(queue, _RECEIPT_TIMEOUT)
            if receipt is not None and receipt.error_code == ERROR_CONFIRM_ON_BASE:
                # The base's Bluetooth symbol blinks quickly while it waits.
                _LOGGER.info("%s: waiting for OK to be tapped on the base", self.address)
                receipt = await self._next_receipt(queue, _CONFIRM_TIMEOUT)
                # When the prompt times out the base sends a failure (error 11).
                if receipt is None or not receipt.success:
                    self.trusted = False
                    raise PairingNotConfirmed("OK wasn't tapped on the base in time")
        finally:
            self._pending.pop(cmd_id, None)

        if receipt is None:
            self.trusted = None
            raise TrustRefused("the base didn't answer the pairing request")
        if not receipt.success:
            self.trusted = False
            raise TrustRefused(f"the base refused to pair ({receipt.error_text})")
        _LOGGER.info("%s: paired with Home Assistant", self.address)
        self._trusted(self.user_id)
        # The app tells the base the pairing is complete once the base is
        # registered with Typhur's servers; there is no server here.
        await self._send(CMD_PAIR_RESULT, {"result": "success"})

    def _trusted(self, user_id: str) -> None:
        self.trusted = True
        changes: dict[str, Any] = {}
        if user_id != PLACEHOLDER_USER_ID and user_id != self.user_id:
            self.user_id = user_id
            changes["user_id"] = user_id
        if not self.paired:
            self.paired = True
            changes["paired"] = True
            if self.user_id and "user_id" not in changes:
                changes["user_id"] = self.user_id
        if changes:
            self._save(**changes)

    async def _trust(self, user_id: str, mode: str) -> Receipt | None:
        cmd_id, queue = await self._send_tracked(
            CMD_APPLY_TRUST, trust_data(user_id, self.temperature_unit, mode)
        )
        try:
            return await self._next_receipt(queue, _RECEIPT_TIMEOUT)
        finally:
            self._pending.pop(cmd_id, None)

    async def request_status(self) -> bool:
        """Ask for a status report; returns True once one arrives.

        The app sends device:status:request; ha-typhur-sync-gold-ble found
        <MODEL>:status:request works too, so that is tried second.
        """
        cmd_types = [CMD_STATUS_REQUEST]
        if self.model:
            cmd_types.append(f"{self.model}:status:request")
        for cmd_type in cmd_types:
            self._status_event.clear()
            await self._send(cmd_type, {})
            try:
                await asyncio.wait_for(self._status_event.wait(), _STATUS_TIMEOUT)
            except TimeoutError:
                _LOGGER.debug("%s: no status report after %s", self.address, cmd_type)
                continue
            return True
        return False

    async def reconnect_probe(self, color: str) -> None:
        """Ask the base to re-scan for and reconnect to a probe (<MODEL>:probe:search)."""
        if not self.model:
            raise BleakError("the base's model isn't known yet")
        if not self.connected:
            await self.connect()
        await self._send(f"{self.model}{PROBE_SEARCH_SUFFIX}", {"probeColor": color})

    async def _disconnect_client(self, client: BleakClient) -> None:
        try:
            await client.disconnect()
        except BleakError as err:
            _LOGGER.debug("%s: error while disconnecting: %s", self.address, err)

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        self._cancel_pending()
        if client is not None:
            await self._disconnect_client(client)
        self._notify_listeners()

    def _handle_disconnect(self, client: BleakClient) -> None:
        if client is not self._client:
            return
        _LOGGER.info("%s: disconnected", self.address)
        self._client = None
        self._cancel_pending()
        self._notify_listeners()

    def _cancel_pending(self) -> None:
        # None in a receipt queue means "disconnected".
        for queue in self._pending.values():
            queue.put_nowait(None)
        self._pending.clear()

    # -- sending -----------------------------------------------------------

    def _command(self, cmd_type: str, cmd_data: dict[str, Any]) -> dict[str, Any]:
        self._cmd_seq_no += 1
        return build_command(
            cmd_type,
            cmd_data,
            seq_no=self._cmd_seq_no,
            device_id=device_id_from_address(self.address),
            device_type=self.model or "thermometer",
        )

    async def _send(self, cmd_type: str, cmd_data: dict[str, Any]) -> str:
        command = self._command(cmd_type, cmd_data)
        await self._write_message(command)
        return command["cmdId"]

    async def _send_tracked(
        self, cmd_type: str, cmd_data: dict[str, Any]
    ) -> tuple[str, asyncio.Queue[Receipt | None]]:
        """Send a command whose receipts arrive on the returned queue.

        The caller must remove the cmd_id from self._pending when done.
        """
        command = self._command(cmd_type, cmd_data)
        queue: asyncio.Queue[Receipt | None] = asyncio.Queue()
        self._pending[command["cmdId"]] = queue
        try:
            await self._write_message(command)
        except BaseException:
            self._pending.pop(command["cmdId"], None)
            raise
        return command["cmdId"], queue

    async def _next_receipt(
        self, queue: asyncio.Queue[Receipt | None], timeout: float
    ) -> Receipt | None:
        """The next receipt, or None on timeout. Raises if the link drops."""
        try:
            receipt = await asyncio.wait_for(queue.get(), timeout)
        except TimeoutError:
            return None
        if receipt is None:
            raise BleakError("disconnected while waiting for a reply")
        return receipt

    async def _write_message(self, command: dict[str, Any]) -> None:
        client = self._client
        if client is None or not client.is_connected:
            raise BleakError("not connected")
        payload = encode_command(command)
        char = client.services.get_characteristic(WRITE_CHAR_UUID)
        if char is None:
            raise BleakError(f"characteristic {WRITE_CHAR_UUID} not found on {self.address}")
        response = "write" in char.properties
        mtu = getattr(client, "mtu_size", 0) or 0
        max_frame = min(mtu - 3, _MAX_FRAME) if mtu > 23 else _DEFAULT_MAX_FRAME
        async with self._write_lock:
            frames = build_frames(payload, self._sequence, max_frame)
            self._sequence = (self._sequence + len(frames)) & 0xFF
            _LOGGER.debug(
                "%s: sending %s in %d frame(s): %s",
                self.address,
                command["cmdType"],
                len(frames),
                command,
            )
            for index, frame in enumerate(frames):
                if index:
                    await asyncio.sleep(_FRAGMENT_DELAY)
                await client.write_gatt_char(char, frame, response=response)

    # -- receiving ---------------------------------------------------------

    def _handle_notification(self, _char: BleakGATTCharacteristic, data: bytearray) -> None:
        try:
            payloads = self._assembler.feed(bytes(data))
        except ProtocolError as err:
            _LOGGER.debug("%s: bad frame %s: %s", self.address, bytes(data).hex(" "), err)
            self._assembler.reset()
            return
        changed = False
        for frame_type, payload in payloads:
            if frame_type != FRAME_TYPE_CUSTOM_DATA:
                _LOGGER.debug(
                    "%s: ignoring BluFi frame 0x%02X: %s", self.address, frame_type, payload.hex(" ")
                )
                continue
            try:
                message = decode_message(payload)
            except (ProtocolError, ValueError) as err:
                _LOGGER.debug("%s: undecodable payload %s: %s", self.address, payload.hex(" "), err)
                continue
            # Only a decoded message counts as a sign of life, so the watchdog
            # reconnects when a link delivers nothing but garbage.
            self.last_message_monotonic = time.monotonic()
            _LOGGER.debug("%s: received %s", self.address, message)
            changed |= self._handle_message(message)
        if changed:
            self._notify_listeners()

    def _handle_message(self, message: dict[str, Any]) -> bool:
        cmd_type = message.get("cmdType")
        if cmd_type == CMD_RECEIPT:
            receipt = parse_receipt(message)
            self.last_receipt = receipt
            for cmd_id, queue in self._pending.items():
                if cmd_ids_match(cmd_id, receipt.cmd_id) or cmd_ids_match(cmd_id, message.get("cmdId")):
                    queue.put_nowait(receipt)
                    break
            return False
        if is_status_report(message):
            status = parse_status(message)
            self.status = status
            self.last_status_monotonic = time.monotonic()
            self._status_event.set()
            if status.model and status.model != self.model:
                self.model = status.model
                self._save(model=status.model)
            return True
        self.last_unknown_message = message
        return False
