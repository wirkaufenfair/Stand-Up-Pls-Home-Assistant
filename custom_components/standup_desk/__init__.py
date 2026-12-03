# pylint: disable=too-many-lines
"""Stand Up Pls Desk integration for Home Assistant.

Controls TiMotion TWD1 Bluetooth sit-stand desks via BLE (Nordic UART Service).
Protocol reverse-engineered from the "Stand Up Pls" iOS/Android app.
"""
from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import Any

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)
from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
import voluptuous as vol

from .const import (
    CHECKSUM_MASK,
    CONF_SIT_HEIGHT,
    CONF_STAND_HEIGHT,
    DEFAULT_SIT_HEIGHT,
    DEFAULT_STAND_HEIGHT,
    DOMAIN,
    MANUFACTURER,
    MAX_MOVEMENT_STEPS,
    MAX_NO_PROGRESS_STEPS,
    MAX_STALL_REPORTS,
    MODEL,
    MOVEMENT_INTERVAL,
    RX_CHAR_UUID,
    SERVICE_HEIGHT_MAX,
    SERVICE_HEIGHT_MIN,
    STOP_COMMAND,
    STOP_FRAME_COUNT,
    STOP_SETTLE_TIMEOUT,
    TARGET_COMMAND,
    TX_CHAR_UUID,
)

_LOGGER = logging.getLogger(__name__)

BLE_EXCEPTIONS = (BleakError, asyncio.TimeoutError, OSError)

PLATFORMS = [Platform.SENSOR, Platform.NUMBER, Platform.BUTTON]

# Some desks emit transient idle packets during normal movement that can
# last several hundred milliseconds before motion resumes.  Confirm idle
# for up to 500 ms (10 × 50 ms) before treating it as a panel interrupt.
IDLE_ABORT_CONFIRM_STEPS = 10
IDLE_ABORT_CONFIRM_INTERVAL = 0.05
IDLE_ABORT_MIN_IDLE_NOTIFICATIONS = 2
IDLE_ABORT_CONFIRMED_EPISODES = 2
IDLE_ABORT_RESUME_GRACE_STEPS = 4
IDLE_ABORT_POST_EPISODE_SILENCE_GRACE_STEPS = 10
PANEL_HANDOFF_COOLDOWN_SECONDS = 3.0
PANEL_HANDOFF_DISCONNECT_DELAY = 1.0
HEIGHT_PROGRESS_FAIL_WINDOWS = 2
UP_SLOW_PROGRESS_GRACE_WINDOWS = 1
UP_STEADY_PROGRESS_MIN_MOVING_UPDATES = 10


def decode_desk_status(data: bytes) -> dict[str, Any] | None:
    """Decode a 5-byte status packet from the desk.

    Format: [0x99, direction, height_hi, height_lo, checksum]
    """
    if len(data) < 5 or data[0] != 0x99 or data[2] != 0x01 or not data[3]:
        return None

    collision = bool(data[1] & 0x10)
    direction_byte = data[1] & ~0x10
    if direction_byte not in (0x40, 0x41, 0x42):
        return None
    raw_height = (data[2] << 8) | data[3]
    height_cm = round(raw_height - 256, 1)

    expected_cs = sum(data[:4]) & CHECKSUM_MASK
    if data[4] != expected_cs:
        _LOGGER.debug(
            "Checksum mismatch: expected 0x%02X, got 0x%02X (data: %s)",
            expected_cs, data[4], data.hex(),
        )
        return None

    if direction_byte == 0x42:
        direction = "up"
        is_moving = True
    elif direction_byte == 0x41:
        direction = "down"
        is_moving = True
    else:
        direction = "idle"
        is_moving = False

    return {
        "height_cm": height_cm,
        "height_raw": raw_height,
        "is_moving": is_moving,
        "direction": direction,
        "collision": collision,
    }


class StandUpDeskConnection:
    """Manages BLE connection to a TiMotion TWD1 desk."""

    def __init__(self, mac_address: str, hass: HomeAssistant) -> None:
        self.mac_address = mac_address
        self.hass = hass
        self.client: BleakClient | None = None
        self.is_connected = False
        self.current_status: dict[str, Any] = {}
        self.sit_height: int = DEFAULT_SIT_HEIGHT
        self.stand_height: int = DEFAULT_STAND_HEIGHT
        self._callbacks: list = []
        self._stop_requested = False
        self._collision_detected = False
        self._move_lock = asyncio.Lock()
        self._notification_count: int = 0
        self._idle_notification_count: int = 0
        self._moving_notification_count: int = 0
        self._expecting_disconnect: bool = False
        self._panel_handoff_cooldown_until: float = 0.0
        self._skip_status_request_once: bool = False
        self._panel_handoff_disconnect_task: asyncio.Task | None = None
        self._target: tuple[int, int] | None = None
        self._target_seen = asyncio.Event()
        # Set on every idle packet to wake a move waiting for the desk to settle.
        self._panel_idle_event: asyncio.Event = asyncio.Event()

    def _state_snapshot(self) -> str:
        """Return a compact diagnostic snapshot for movement/handoff logs."""
        status = self.current_status or {}
        cooldown_remaining = max(
            0.0,
            self._panel_handoff_cooldown_until - monotonic(),
        )
        disconnect_pending = (
            self._panel_handoff_disconnect_task is not None
            and not self._panel_handoff_disconnect_task.done()
        )
        height = float(status.get("height_cm", 0.0))
        direction = status.get("direction", "unknown")
        moving = status.get("is_moving", False)
        return (
            f"height={height:.1f} direction={direction} moving={moving} "
            f"connected={self.is_connected} "
            f"stop_requested={self._stop_requested} "
            f"notif={self._notification_count} "
            f"idle_notif={self._idle_notification_count} "
            f"moving_notif={self._moving_notification_count} "
            f"cooldown={cooldown_remaining:.2f}s "
            f"delayed_disconnect={disconnect_pending}"
        )

    async def connect(self) -> bool:
        """Open the BLE connection and subscribe to desk updates."""
        try:
            _LOGGER.info(
                "Connecting to desk: %s (%s)",
                self.mac_address,
                self._state_snapshot(),
            )
            ble_device = async_ble_device_from_address(
                self.hass,
                self.mac_address,
                connectable=True,
            )
            if ble_device is None:
                _LOGGER.error("BLE device not found: %s", self.mac_address)
                self.is_connected = False
                return False

            self.client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                self.mac_address,
                self._on_disconnected,
            )
            await self.client.start_notify(
                TX_CHAR_UUID,
                self._notification_handler,
            )

            # Ask desk for a fresh status packet right after subscribing.
            # After a physical panel handoff, skip this once because the
            # status request is implemented as a STOP frame and some TiMotion
            # firmware revisions dislike an immediate BLE STOP right after a
            # panel interaction.
            # Cancel any stale panel-handoff disconnect task now that we
            # have a fresh connection.  The old client object was already
            # decoupled from self.client, so its disconnect would target the
            # desk while our new session is already live — avoid that.
            if (
                self._panel_handoff_disconnect_task
                and not self._panel_handoff_disconnect_task.done()
            ):
                _LOGGER.debug(
                    "Cancelling stale panel-handoff disconnect "
                    "after reconnect "
                    "(%s)",
                    self._state_snapshot(),
                )
                self._panel_handoff_disconnect_task.cancel()
                self._panel_handoff_disconnect_task = None

            if self._skip_status_request_once:
                self._skip_status_request_once = False
                _LOGGER.info(
                    "Skipping initial status request after panel handoff "
                    "(%s)",
                    self._state_snapshot(),
                )
            else:
                try:
                    await self.request_status()
                except BLE_EXCEPTIONS as error:
                    _LOGGER.debug("Initial status request failed: %s", error)

            self.is_connected = True
            _LOGGER.info("Connected to desk")
            return True
        except BLE_EXCEPTIONS as error:
            _LOGGER.error("Connection error: %s", error)
            self.is_connected = False
            return False

    async def disconnect(self) -> None:
        """Close the BLE connection and stop desk notifications."""
        if (
            self._panel_handoff_disconnect_task
            and not self._panel_handoff_disconnect_task.done()
        ):
            _LOGGER.debug(
                "Cancelling delayed panel-handoff disconnect (%s)",
                self._state_snapshot(),
            )
            self._panel_handoff_disconnect_task.cancel()
            self._panel_handoff_disconnect_task = None
        if self.client and self.is_connected:
            try:
                self._expecting_disconnect = True
                await self.client.stop_notify(TX_CHAR_UUID)
                await self.client.disconnect()
            except BLE_EXCEPTIONS as error:
                _LOGGER.debug("Disconnect error: %s", error)
            finally:
                self.is_connected = False
                self._expecting_disconnect = False

    async def _disconnect_without_stop_notify(
        self,
        reason: str,
        client: BleakClient | None = None,
    ) -> None:
        """Disconnect BLE link without sending stop_notify first.

        Some TiMotion firmware revisions can lock panel control when
        stop_notify is sent during a panel preset transition. For panel
        handoff paths we therefore disconnect directly.
        """
        client_to_disconnect = client or self.client
        if not client_to_disconnect:
            return

        try:
            self._expecting_disconnect = True
            client_any = client_to_disconnect  # type: Any
            await client_any.disconnect()
            _LOGGER.info(
                "Released BLE control after panel interrupt (%s, %s)",
                reason,
                self._state_snapshot(),
            )
        except (BleakError, asyncio.TimeoutError, OSError) as error:
            _LOGGER.debug(
                "BLE disconnect without stop_notify failed (%s): %s",
                reason,
                error,
            )
        finally:
            if client is None or client_to_disconnect is self.client:
                self.is_connected = False
                self.client = None
            self._expecting_disconnect = False

    async def _delayed_panel_handoff_disconnect(
        self,
        client: BleakClient,
        reason: str,
    ) -> None:
        """Disconnect old BLE client after a short panel-handoff cooldown."""
        try:
            _LOGGER.debug(
                "Scheduling delayed panel-handoff disconnect in %.2f s "
                "(%s, %s)",
                PANEL_HANDOFF_DISCONNECT_DELAY,
                reason,
                self._state_snapshot(),
            )
            await asyncio.sleep(PANEL_HANDOFF_DISCONNECT_DELAY)
            _LOGGER.debug(
                "Running delayed panel-handoff disconnect (%s, %s)",
                reason,
                self._state_snapshot(),
            )
            await self._disconnect_without_stop_notify(reason, client)
        except asyncio.CancelledError:
            _LOGGER.debug(
                "Cancelled delayed panel-handoff disconnect (%s, %s)",
                reason,
                self._state_snapshot(),
            )
            raise

    async def _release_ble_control_after_panel_interrupt(self) -> None:
        """Quarantine BLE after panel handoff without immediate GATT ops.

        Some desks lock up completely if Home Assistant sends *any* further
        GATT operation immediately after a physical panel interaction. To be
        conservative, mark the connection unusable locally right away, avoid
        the next initial STOP-based status request, and only attempt a raw
        disconnect after a short cooldown.
        """
        client = self.client
        self._stop_requested = True
        self._skip_status_request_once = True
        self._panel_handoff_cooldown_until = (
            monotonic() + PANEL_HANDOFF_COOLDOWN_SECONDS
        )
        _LOGGER.warning(
            "Panel handoff detected; quarantining BLE client for %.1f s and "
            "skipping next status request (%s)",
            PANEL_HANDOFF_COOLDOWN_SECONDS,
            self._state_snapshot(),
        )
        self.is_connected = False
        self.client = None
        if (
            self._panel_handoff_disconnect_task
            and not self._panel_handoff_disconnect_task.done()
        ):
            self._panel_handoff_disconnect_task.cancel()
        if client is not None:
            self._panel_handoff_disconnect_task = asyncio.create_task(
                self._delayed_panel_handoff_disconnect(
                    client,
                    "panel_interrupt",
                )
            )

    async def ensure_connected(self) -> bool:
        """Return whether the desk is connected, reconnecting if needed."""
        cooldown_remaining = self._panel_handoff_cooldown_until - monotonic()
        if cooldown_remaining > 0:
            _LOGGER.info(
                "Delaying BLE reconnect for %.1f s after panel handoff "
                "(%s)",
                cooldown_remaining,
                self._state_snapshot(),
            )
            return False
        if self.is_connected:
            return True
        return await self.connect()

    async def _idle_abort_confirmed(self, direction: str) -> bool:
        """Return True when idle-abort should be treated as real interrupt.

        TiMotion desks occasionally emit idle packets during normal movement
        that can persist for several hundred milliseconds before motion
        resumes.  Wait up to 500 ms (10 × 50 ms) to see whether target-
        direction movement resumes before declaring a real panel interrupt.
        """
        moving_baseline = self._moving_notification_count

        for _ in range(IDLE_ABORT_CONFIRM_STEPS):
            current_direction = self.current_status.get("direction", "idle")
            is_moving = self.current_status.get("is_moving", False)

            if is_moving and current_direction == direction:
                return False

            if self._moving_notification_count > moving_baseline:
                if current_direction == direction:
                    return False
                if current_direction in {"up", "down"}:
                    return True

            await asyncio.sleep(IDLE_ABORT_CONFIRM_INTERVAL)

        return True

    def _on_disconnected(self, _client: BleakClient) -> None:
        """Handle an unexpected BLE disconnect callback."""
        if self._expecting_disconnect:
            _LOGGER.info("BLE disconnected (expected): %s", self.mac_address)
        else:
            _LOGGER.warning("BLE disconnected: %s", self.mac_address)
        self.is_connected = False

    def _notification_handler(
        self,
        _characteristic: Any,
        data: bytearray,
    ) -> None:
        """Process incoming BLE notifications from the desk."""
        status = decode_desk_status(data)
        if status:
            self._notification_count += 1
            if not status["is_moving"]:
                self._idle_notification_count += 1
                self._panel_idle_event.set()
            else:
                self._moving_notification_count += 1
            self.current_status = status
            if status["collision"] and self._move_lock.locked():
                self._collision_detected = True
            if self._target is not None:
                target_cm, sign = self._target
                direction = "up" if sign > 0 else "down"
                if (
                    status["direction"] in ("idle", direction)
                    and sign * (status["height_cm"] - target_cm) >= 0
                ):
                    self._target_seen.set()
            for callback in self._callbacks:
                self.hass.async_create_task(callback(status))

    def register_callback(self, callback) -> None:
        """Register a coroutine callback for status updates."""
        self._callbacks.append(callback)

    def unregister_callback(self, callback) -> None:
        """Remove a previously registered status callback."""
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    async def request_status(self) -> None:
        """Request a fresh status packet from desk.

        The desk typically responds to a STOP frame with a notification
        containing current height/direction, which lets sensors avoid an
        initial 'unknown'.
        """
        if not self.client:
            return
        await self.client.write_gatt_char(
            RX_CHAR_UUID,
            STOP_COMMAND,
            response=False,
        )

    async def move_to_height(
        self, target_cm: float, direction: str | None = None,
    ) -> None:
        """Send a native target height, optionally requiring a direction."""
        if direction not in (None, "up", "down"):
            _LOGGER.error("Cannot move: invalid direction %s", direction)
            return
        if not SERVICE_HEIGHT_MIN <= target_cm <= SERVICE_HEIGHT_MAX:
            _LOGGER.error("Cannot move: invalid target height %s", target_cm)
            return
        async with self._move_lock:
            self._stop_requested = False
            self._collision_detected = False
            await self._move_to_height(int(target_cm + 0.5), direction)

    async def _move_to_height(self, target_cm: int, required_direction: str | None) -> None:
        if not await self.ensure_connected() or not self.client:
            _LOGGER.error("Cannot move: not connected")
            return

        if self._stop_requested:
            return
        await self.request_status()
        await asyncio.sleep(0.3)
        start_cm = self.current_status.get("height_cm")
        if self._stop_requested or not self.is_connected:
            return
        if start_cm is None:
            _LOGGER.warning("Cannot move: desk height is unknown")
            return

        if target_cm == start_cm:
            return
        direction = "up" if target_cm > start_cm else "down"
        if required_direction and direction != required_direction:
            return

        frame = bytes((0xD9, 0xFF, TARGET_COMMAND, target_cm))
        cmd = frame + bytes((sum(frame) & CHECKSUM_MASK,))
        sign = 1 if direction == "up" else -1
        opposite = "down" if direction == "up" else "up"
        client = self.client
        progress_cm = start_cm
        notification_count = self._notification_count
        steps_without_progress = 0
        stationary_reports = 0
        has_started = False
        finishing_at_target = False
        self._target_seen.clear()
        self._target = (target_cm, sign)
        _LOGGER.info(
            "Moving %s: %.0f cm -> %.0f cm",
            direction,
            start_cm,
            target_cm,
        )

        try:
            for _step in range(MAX_MOVEMENT_STEPS):
                if self._stop_requested or not self.is_connected or self.client is not client:
                    break
                if self._collision_detected:
                    _LOGGER.warning("Movement aborted: desk reported a collision")
                    break
                if self.current_status.get("direction") == opposite:
                    _LOGGER.info("Desk reported movement in the opposite direction")
                    break

                current_cm = self.current_status.get("height_cm", progress_cm)
                if self._target_seen.is_set() or sign * (current_cm - target_cm) >= 0:
                    finishing_at_target = True
                    break

                if self._notification_count != notification_count:
                    notification_count = self._notification_count
                    if sign * (current_cm - progress_cm) > 0:
                        has_started = True
                        progress_cm = current_cm
                        steps_without_progress = 0
                        stationary_reports = 0
                    else:
                        stationary_reports += 1
                if steps_without_progress >= MAX_NO_PROGRESS_STEPS or (
                    has_started and stationary_reports >= MAX_STALL_REPORTS
                ):
                    _LOGGER.warning(
                        "Movement aborted at %.0f cm (target: %.0f cm) after "
                        "%d command intervals without height progress (%d with new reports)",
                        current_cm,
                        target_cm,
                        steps_without_progress,
                        stationary_reports,
                    )
                    break

                await client.write_gatt_char(RX_CHAR_UUID, cmd, response=False)
                steps_without_progress += 1
                try:
                    async with asyncio.timeout(MOVEMENT_INTERVAL):
                        await self._target_seen.wait()
                except TimeoutError:
                    pass
        finally:
            self._target = None
            if self.is_connected and self.client is client:
                try:
                    if finishing_at_target:
                        await self._finish_target_move(client)
                    else:
                        await client.write_gatt_char(RX_CHAR_UUID, STOP_COMMAND, response=False)
                except BLE_EXCEPTIONS as error:
                    _LOGGER.warning("Could not send final desk stop: %s", error)

        final_cm = self.current_status.get("height_cm", progress_cm)
        if final_cm == target_cm and self.current_status.get("direction") == "idle":
            _LOGGER.info("Target reached at %.0f cm", final_cm)
        elif not self._stop_requested:
            _LOGGER.warning(
                "Movement ended with last reported height %.0f cm (target: %.0f cm)",
                final_cm,
                target_cm,
            )

    async def _finish_target_move(self, client: BleakClient) -> None:
        """Send Stop on arrival and wait for the desk to report idle."""
        self._panel_idle_event.clear()
        for _ in range(STOP_FRAME_COUNT):
            if not self.is_connected or self.client is not client:
                return
            await client.write_gatt_char(RX_CHAR_UUID, STOP_COMMAND, response=False)
            if self.current_status.get("direction") == "idle":
                return
            await asyncio.sleep(MOVEMENT_INTERVAL)

        try:
            async with asyncio.timeout(STOP_SETTLE_TIMEOUT):
                await self._panel_idle_event.wait()
        except TimeoutError:
            pass

    async def stop(self) -> None:
        """Stop desk movement."""
        self._stop_requested = True
        cooldown_remaining = self._panel_handoff_cooldown_until - monotonic()
        if cooldown_remaining > 0:
            _LOGGER.info(
                "Stop requested during panel-handoff cooldown "
                "(%.1f s remaining);"
                " STOP frame suppressed (%s)",
                cooldown_remaining,
                self._state_snapshot(),
            )
            return
        if await self.ensure_connected() and self.client:
            await self.client.write_gatt_char(
                RX_CHAR_UUID,
                STOP_COMMAND,
                response=False,
            )
            _LOGGER.info("Stop command sent")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Stand Up Pls Desk from a config entry."""
    mac_address = entry.data["mac"]
    device_name = entry.data.get("device_name", "stand UP- 3131")

    connection = StandUpDeskConnection(mac_address, hass)
    connection.sit_height = entry.options.get(
        CONF_SIT_HEIGHT,
        DEFAULT_SIT_HEIGHT,
    )
    connection.stand_height = entry.options.get(
        CONF_STAND_HEIGHT,
        DEFAULT_STAND_HEIGHT,
    )

    if not await connection.connect():
        _LOGGER.warning("Initial connection failed, will retry")

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, mac_address)},
        manufacturer=MANUFACTURER,
        model=MODEL,
        name=device_name,
    )

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = connection

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    # Register services (once)
    if not hass.data[DOMAIN].get("_services_registered"):
        _register_services(hass)
        hass.data[DOMAIN]["_services_registered"] = True

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    connection: StandUpDeskConnection = hass.data[DOMAIN][entry.entry_id]
    await connection.disconnect()
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry,
        PLATFORMS,
    )
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok


async def _async_options_updated(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Handle options update — sync heights to connection."""
    connection: StandUpDeskConnection = hass.data[DOMAIN].get(entry.entry_id)
    if connection:
        connection.sit_height = entry.options.get(
            CONF_SIT_HEIGHT,
            DEFAULT_SIT_HEIGHT,
        )
        connection.stand_height = entry.options.get(
            CONF_STAND_HEIGHT,
            DEFAULT_STAND_HEIGHT,
        )


def _get_connections(hass: HomeAssistant) -> list[StandUpDeskConnection]:
    """Get all active desk connections."""
    return [
        v for v in hass.data.get(DOMAIN, {}).values()
        if isinstance(v, StandUpDeskConnection)
    ]


def _register_services(hass: HomeAssistant) -> None:
    """Register standup_desk services."""

    async def handle_control(call: ServiceCall) -> None:
        action = call.data["action"]
        target_height = call.data.get("target_height")

        for conn in _get_connections(hass):
            if action == "stop":
                await conn.stop()
            elif action == "up":
                height = target_height or conn.stand_height
                await conn.move_to_height(float(height), "up")
            elif action == "down":
                height = target_height or conn.sit_height
                await conn.move_to_height(float(height), "down")

    async def handle_move_to(call: ServiceCall) -> None:
        height = call.data["height"]
        for conn in _get_connections(hass):
            await conn.move_to_height(float(height))

    hass.services.async_register(
        DOMAIN, "control",
        handle_control,
        schema=vol.Schema({
            vol.Required("action"): vol.In(["up", "down", "stop"]),
            vol.Optional("target_height"): vol.Coerce(float),
        }, extra=vol.ALLOW_EXTRA),
    )

    hass.services.async_register(
        DOMAIN, "move_to",
        handle_move_to,
        schema=vol.Schema({
            vol.Required("height"): vol.All(
                vol.Coerce(float),
                vol.Range(min=SERVICE_HEIGHT_MIN, max=SERVICE_HEIGHT_MAX),
            ),
        }, extra=vol.ALLOW_EXTRA),
    )
