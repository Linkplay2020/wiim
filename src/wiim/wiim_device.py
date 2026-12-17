# wiim/wiim_device.py
from __future__ import annotations

import asyncio
import json
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import timedelta
from html import unescape
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urljoin, urlparse

from async_upnp_client.aiohttp import AiohttpNotifyServer
from async_upnp_client.client import UpnpDevice, UpnpService, UpnpStateVariable
from async_upnp_client.event_handler import UpnpEventHandler
from async_upnp_client.exceptions import UpnpError

from .consts import (
    _PLAYER_TO_PLAYING,
    AUDIO_AUX_MODE_IDS,
    CMD_TO_MODE_MAP,
    GEQ_PLUGIN_URI,
    MANUFACTURER_WIIM,
    PLAY_MEDIUMS_CTRL,
    PLAYING_TO_INPUT_MAP,
    SDK_LOGGER,
    SUPPORTED_INPUT_MODES_BY_MODEL,
    SUPPORTED_OUTPUT_MODES_BY_MODEL,
    TRACK_SOURCES_CTRL,
    UPNP_AV_TRANSPORT_SERVICE_ID,
    UPNP_RENDERING_CONTROL_SERVICE_ID,
    UPNP_TIMEOUT_TIME,
    UPNP_WIIM_PLAY_QUEUE_SERVICE_ID,
    VALID_PLAY_MEDIUMS,
    AudioOutputHwMode,
    DeviceAttribute,
    InputMode,
    LoopMode,
    MuteMode,
    PlayerAttribute,
    PlayerStatus,
    PlayingMode,
    PlayingStatus,
    PlayMediumToInputMode,
    WiimHttpCommand,
    wiimDeviceType,
)
from .endpoint import WiimApiEndpoint
from .exceptions import (
    WiimDeviceException,
    WiimInvalidDataException,
    WiimRequestException,
)
from .handler import parse_last_change_event
from .manufacturers import MODELS_WIIM_MINI, get_info_from_project
from .models import (
    WiimDeviceDiagnostics,
    WiimGroupRole,
    WiimLoopState,
    WiimMediaMetadata,
    WiimPreset,
    WiimQueueItem,
    WiimQueueSnapshot,
    WiimRepeatMode,
    WiimTransportCapabilities,
)

if TYPE_CHECKING:
    from aiohttp import ClientSession
    from async_upnp_client.client import UpnpRequester

    from .controller import WiimController

DEFAULT_AVAILABILITY_POLLING_INTERVAL = 60

_MINI_INPUT_COMMANDS = {
    "Network": "wifi",
    "Bluetooth": "bluetooth",
    "Aux In": "line-in",
}
_MINI_OUTPUT_NAMES = {1: "Optical Out", 2: "Aux Out"}

GeneralEventCallback = Callable[["WiimDevice"], None]
UpnpServiceEventCallback = Callable[[UpnpService, list[UpnpStateVariable]], None]


class WiimDevice:
    """
    Represents a WiiM device, handling state and UPnP/HTTP interactions.
    """

    _device_info_properties: dict[DeviceAttribute, str]
    _player_properties: dict[PlayerAttribute, str]
    _custom_player_properties: dict[Any, Any]

    av_transport_event_callback: UpnpServiceEventCallback | None = None
    rendering_control_event_callback: UpnpServiceEventCallback | None = None
    play_queue_event_callback: UpnpServiceEventCallback | None = None
    general_event_callback: GeneralEventCallback | None = None
    equalizer_event_callback: GeneralEventCallback | None = None

    def __init__(
        self,
        upnp_device: UpnpDevice,
        session: ClientSession,
        http_api_endpoint: WiimApiEndpoint | None = None,
        local_host: str | None = None,
        polling_interval: int = DEFAULT_AVAILABILITY_POLLING_INTERVAL,
    ):
        """Initialize the WiiM device."""
        self.upnp_device = upnp_device
        self._session = session
        self.logger = SDK_LOGGER

        self._device_info_properties = dict.fromkeys(
            DeviceAttribute.__members__.values(), ""
        )
        self._player_properties = dict.fromkeys(
            PlayerAttribute.__members__.values(), ""
        )
        self._custom_player_properties = {}

        self._name: str = (
            upnp_device.friendly_name
            if hasattr(upnp_device, "friendly_name")
            else "Unknown WiiM Device"
        )
        self._udn: str = (
            upnp_device.udn
            if hasattr(upnp_device, "udn")
            else f"uuid:unknown-{id(self)}"
        )
        self._model_name: str = (
            upnp_device.model_name if hasattr(upnp_device, "model_name") else None
        ) or "WiiM Device"
        self._manufacturer: str = (
            upnp_device.manufacturer if hasattr(upnp_device, "manufacturer") else None
        ) or MANUFACTURER_WIIM
        self._device_type: str = (
            upnp_device.device_type
            if hasattr(upnp_device, "device_type")
            else "UnknownType"
        )
        self._presentation_url: str | None = (
            upnp_device.presentation_url
            if hasattr(upnp_device, "presentation_url")
            else None
        )

        self.av_transport: UpnpService | None = None
        self.rendering_control: UpnpService | None = None
        self.play_queue_service: UpnpService | None = None

        self._notify_server: AiohttpNotifyServer | None = None
        self._event_handler: UpnpEventHandler | None = None

        self.requester_for_eventing: UpnpRequester | None = None
        if hasattr(self.upnp_device, "requester") and self.upnp_device.requester:
            self.requester_for_eventing = self.upnp_device.requester  # type: ignore

        self.local_host = local_host
        self.volume: int = 0
        self.is_muted: bool = False
        self._playing_status: PlayingStatus = PlayingStatus.STOPPED
        self._current_track_info: dict[str, Any] = {}
        self._current_track_uri: str | None = None
        self._play_mode: str = ""
        self.input_source: str
        self._loop_mode: LoopMode = LoopMode.SHUFFLE_DISABLE_REPEAT_NONE
        self.equalizer_mode: str | None = None
        self._equalizer_modes: tuple[str, ...] = ()
        self._equalizer_lock = asyncio.Lock()
        self._current_position: int = 0
        self._current_track_duration: int = 0
        self.next_track_uri: str | None = None
        self._output_mode: str | None = None
        self._input_capabilities: dict[str, str] | None = None
        self._output_capabilities: dict[str, dict[str, Any]] | None = None
        self.input_mode: InputMode = InputMode.WIFI
        self.slave_action: str | None = None
        self.slave_udn: str | None = None
        self.event_data: dict[str, Any] = {}

        self._http_api: WiimApiEndpoint | None = http_api_endpoint

        self._available: bool = True
        self._cancel_event_renewal: asyncio.TimerHandle | None = None
        self._event_handler_started: bool = False
        self._controller: WiimController | None = None

        self._polling_interval = polling_interval
        self._polling_task: asyncio.Task | None = None
        self._last_upnp_event_ts: float | None = None

    def _mark_upnp_event_received(self) -> None:
        """Record the time of the latest UPnP event to reduce polling."""
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:
            now = time.monotonic()
        self._last_upnp_event_ts = now

    def _supported_model_name(self) -> str | None:
        """Return the best model name available for capability lookups."""
        model_name = self.model_name
        if (
            model_name == MODELS_WIIM_MINI
            or model_name in SUPPORTED_INPUT_MODES_BY_MODEL
            or model_name in SUPPORTED_OUTPUT_MODES_BY_MODEL
        ):
            return model_name

        if self._udn.startswith("uuid:") and len(self._udn) >= 13:
            return wiimDeviceType.get(self._udn[5:13], model_name)

        return model_name

    @property
    def _is_wiim_mini(self) -> bool:
        return self._supported_model_name() == MODELS_WIIM_MINI

    def attach_controller(self, controller: WiimController | None) -> None:
        """Attach or detach the managing controller for group-aware behavior."""
        self._controller = controller

    def as_diagnostics(self) -> WiimDeviceDiagnostics:
        """Return a stable diagnostics snapshot for integration consumers."""
        return WiimDeviceDiagnostics(
            name=self.name,
            udn=self.udn,
            model_name=self.model_name,
            manufacturer=self.manufacturer,
            firmware_version=self.firmware_version,
            ip_address=self.ip_address,
            available=self.available,
            supports_http_api=self.supports_http_api,
            presentation_url_available=self.presentation_url is not None,
            event_subscriptions_active=self._event_handler_started,
            input_modes=tuple(self.supported_input_modes),
            output_modes=tuple(self.supported_output_modes),
            play_mode=self.play_mode,
            output_mode=self.output_mode,
            volume=self.volume,
            muted=self.is_muted,
        )

    def _resolve_group_device(
        self,
        *,
        for_commands: bool,
    ) -> WiimDevice:
        """Return the effective grouped target for state reads or commands."""
        if self._controller is None:
            return self

        group_snapshot = self._controller.get_group_snapshot(self.udn)
        if group_snapshot.role != WiimGroupRole.FOLLOWER:
            return self

        target_udn = (
            group_snapshot.command_target_udn
            if for_commands
            else group_snapshot.leader_udn
        )
        if target_udn == self.udn:
            return self

        return self._controller.get_device(target_udn)

    def _state_source_device(self) -> WiimDevice:
        """Return the device whose playback state should back this device."""
        return self._resolve_group_device(for_commands=False)

    def _command_target_device(self) -> WiimDevice:
        """Return the device that should receive grouped control commands."""
        return self._resolve_group_device(for_commands=True)

    def _clear_playback_state(self) -> None:
        """Reset cached playback state when device-local state is no longer valid."""
        self._playing_status = PlayingStatus.STOPPED
        self._current_track_info = {}
        self._current_track_uri = None
        self._play_mode = ""
        self._current_position = 0
        self._current_track_duration = 0
        self._player_properties[PlayerAttribute.PLAYING_STATUS] = (
            PlayingStatus.STOPPED.value
        )

    async def async_init_services_and_subscribe(self) -> bool:
        """
        Initialize UPnP services and subscribe to events.
        Also fetches initial HTTP status as a baseline.
        Returns True if successful, False otherwise.
        """
        if self.requester_for_eventing:
            try:
                loop = asyncio.get_event_loop()
                local_ip = self.local_host
                device_ip = self.ip_address
                device_address = self._parse_ip_address(device_ip)
                is_ipv6 = device_address is not None and device_address.version == 6
                source_ip = local_ip or ("::" if is_ipv6 else "0.0.0.0")
                source = (source_ip, 0)

                if self.av_transport:
                    self.av_transport = None
                if self.rendering_control:
                    self.rendering_control = None
                if self.play_queue_service:
                    self.play_queue_service = None

                if self._notify_server:
                    try:
                        await self._notify_server.async_stop_server()
                    except Exception as e:  # noqa: BLE001
                        self.logger.warning(
                            "Failed to stop previous notify server: %s", e
                        )
                    self._notify_server = None

                self._notify_server = AiohttpNotifyServer(
                    requester=self.upnp_device.requester,
                    source=source,
                    loop=loop,
                )

                if self._event_handler:
                    self._event_handler = None

                self.logger.debug(
                    "Device %s: UpnpEventHandler and AiohttpNotifyServer initialized.",
                    self.name,
                )
            except Exception as e:
                self.logger.warning(
                    "Device %s: Failed to initialize AiohttpNotifyServer or UpnpEventHandler: %s. Eventing will be disabled.",
                    self.name,
                    e,
                    exc_info=True,
                )
                self._notify_server = None
                self._event_handler = None
        else:
            self.logger.warning(
                "Device %s: UpnpDevice has no valid requester. Eventing will not be available.",
                self.name,
            )

        try:
            if hasattr(self.upnp_device, "service"):
                self.av_transport = self.upnp_device.service(
                    UPNP_AV_TRANSPORT_SERVICE_ID
                )
                self.rendering_control = self.upnp_device.service(
                    UPNP_RENDERING_CONTROL_SERVICE_ID
                )
                self.play_queue_service = self.upnp_device.service(
                    UPNP_WIIM_PLAY_QUEUE_SERVICE_ID
                )
            else:
                self.logger.warning(
                    "Device %s: upnp_device object does not have 'service' method. UPnP services not loaded.",
                    self.name,
                )
                self.av_transport = None
                self.rendering_control = None
                self.play_queue_service = None

            if not self.play_queue_service:
                self.logger.debug(
                    "Device %s: Custom PlayQueue service (%s) not found.",
                    self.name,
                    UPNP_WIIM_PLAY_QUEUE_SERVICE_ID,
                )

            if not self.av_transport or not self.rendering_control:
                self.logger.warning(
                    "Device %s: Missing required UPnP services (AVTransport or RenderingControl). Event subscription will be skipped for these.",
                    self.name,
                )

            if self._notify_server and self._notify_server.event_handler:
                if not self._event_handler_started:
                    try:
                        await self._notify_server.async_start_server()
                        self._event_handler = self._notify_server.event_handler
                        if self._event_handler is None:
                            raise WiimDeviceException(
                                f"Device {self.name}: notify server has no event handler."
                            )
                        self._event_handler._notify_server = self._notify_server
                        self.logger.info(
                            "Notify server started at %s (override for device: %s)",
                            self._notify_server.callback_url,
                            self._event_handler.callback_url,
                        )
                        self._event_handler_started = True
                        self.logger.info(
                            "Device %s: AiohttpNotifyServer for UPnP events started at: %s",
                            self.name,
                            self._notify_server.callback_url,
                        )
                    except Exception as e:
                        self.logger.warning(
                            "Device %s: Failed to start AiohttpNotifyServer: %s",
                            self.name,
                            e,
                            exc_info=True,
                        )
                        self._event_handler_started = False

                if self._event_handler_started and self._event_handler:
                    if self.av_transport:
                        self.av_transport.on_event = (
                            self._internal_handle_av_transport_event
                        )
                        await self._event_handler.async_subscribe(
                            self.av_transport,
                            timeout=timedelta(seconds=UPNP_TIMEOUT_TIME),
                        )
                        self._schedule_subscription_renewal(UPNP_TIMEOUT_TIME)
                    if self.rendering_control:
                        self.rendering_control.on_event = (
                            self._internal_handle_rendering_control_event
                        )
                        await self._event_handler.async_subscribe(
                            self.rendering_control,
                            timeout=timedelta(seconds=UPNP_TIMEOUT_TIME),
                        )
                        self._schedule_subscription_renewal(UPNP_TIMEOUT_TIME)
                    if self.play_queue_service:
                        self.play_queue_service.on_event = (
                            self._internal_handle_play_queue_event
                        )
                        await self._event_handler.async_subscribe(
                            self.play_queue_service,
                            timeout=timedelta(seconds=UPNP_TIMEOUT_TIME),
                        )
                        self._schedule_subscription_renewal(UPNP_TIMEOUT_TIME)
                    self.logger.info(
                        "Device %s: Subscribed to available UPnP service events.",
                        self.name,
                    )

                    self._start_polling()

                else:
                    self.logger.warning(
                        "Device %s: Notify server not started, cannot subscribe to service events.",
                        self.name,
                    )
            elif not self._event_handler:
                self.logger.warning(
                    "Device %s: No event handler (init failed), cannot subscribe to service events.",
                    self.name,
                )

            await self.async_update_http_status()
            await self.async_refresh_audio_capabilities()
            if self._event_handler_started:
                await self._fetch_initial_upnp_states()

            self._available = True
            self.logger.info("Device %s: Finished service initialization.", self.name)
            return True

        except UpnpError as err:
            self.logger.warning(
                "Device %s: Error initializing UPnP aspects: %s", self.name, err
            )
            try:
                await self.async_update_http_status()
                self._available = False
                return False
            except WiimRequestException:
                self._available = False
                return False
        except WiimRequestException as err:
            self.logger.warning(
                "Device %s: Error fetching initial HTTP status: %s", self.name, err
            )
            self._available = False
            return False
        except Exception as err:
            self.logger.warning(
                "Device %s: Unexpected error during async_init_services_and_subscribe: %s",
                self.name,
                err,
                exc_info=True,
            )
            self._available = False
            return False

    async def _fetch_initial_upnp_states(self):
        """Fetch initial state from UPnP LastChange variables if possible."""
        # if the device supports GetStateVariable on LastChange.
        if self.rendering_control and self.rendering_control.has_state_variable(
            "LastChange"
        ):
            try:
                self.logger.debug(
                    "Device %s: RenderingControl has LastChange. Initial state will come via NOTIFY or HTTP.",
                    self.name,
                )
            except UpnpError as e:
                self.logger.debug(
                    "Device %s: Could not query initial RenderingControl LastChange: %s",
                    self.name,
                    e,
                )

        if self.av_transport and self.av_transport.has_state_variable("LastChange"):
            try:
                self.logger.debug(
                    "Device %s: AVTransport has LastChange. Initial state will come via NOTIFY or HTTP.",
                    self.name,
                )
            except UpnpError as e:
                self.logger.debug(
                    "Device %s: Could not query initial AVTransport LastChange: %s",
                    self.name,
                    e,
                )

    async def _renew_subscriptions(self) -> bool:
        """Renew UPnP event subscriptions."""
        if not self._event_handler or not self._event_handler_started:
            self.logger.warning(
                "Device %s: Event handler not available or not started, cannot renew subscriptions.",
                self.name,
            )
            self._available = False
            return False

        self.logger.debug("Device %s: Renewing UPnP subscriptions.", self.name)
        success_all = True
        try:
            if self.av_transport:
                await self._renew_service_subscription(
                    self._event_handler, self.av_transport
                )
        except UpnpError as err_av:
            self.logger.warning(
                "Device %s: Failed to renew AVTransport subscription: %s",
                self.name,
                err_av,
            )
            success_all = False

        try:
            if self.rendering_control:
                await self._renew_service_subscription(
                    self._event_handler, self.rendering_control
                )
        except UpnpError as err_rc:
            self.logger.warning(
                "Device %s: Failed to renew RenderingControl subscription: %s",
                self.name,
                err_rc,
            )
            success_all = False

        try:
            if self.play_queue_service:
                await self._renew_service_subscription(
                    self._event_handler, self.play_queue_service
                )
        except UpnpError as err_pq:
            self.logger.warning(
                "Device %s: Failed to renew PlayQueue subscription: %s",
                self.name,
                err_pq,
            )
            success_all = False

        if success_all:
            self._schedule_subscription_renewal(UPNP_TIMEOUT_TIME)
            self.logger.info(
                "Device %s: Successfully renewed UPnP subscriptions.", self.name
            )
            return True
        else:
            self.logger.warning(
                "Device %s: One or more UPnP subscriptions failed to renew.", self.name
            )
            if not (self.av_transport and self.av_transport.service_id) or not (
                self.rendering_control and self.rendering_control.service_id
            ):
                self.logger.warning(
                    "Device %s: Core AVT/RC subscriptions lost. Marking as unavailable.",
                    self.name,
                )

            if self._notify_server:
                try:
                    await self._notify_server.async_stop_server()
                    self._notify_server = None
                    self.logger.info(
                        "Device %s: AiohttpNotifyServer stopped.", self.name
                    )
                except Exception as err:
                    self.logger.warning(
                        "Device %s: Error stopping AiohttpNotifyServer: %s",
                        self.name,
                        err,
                        exc_info=True,
                    )
            self._available = False
            self._event_handler_started = False
            return False

    async def _renew_service_subscription(
        self, event_handler: UpnpEventHandler, service: UpnpService
    ) -> None:
        """Renew one service subscription, subscribing afresh if its SID was dropped."""
        # resubscribing a service the handler holds no SID for raises a plain KeyError;
        # the device dropped the subscription, so only a full subscribe brings it back.
        if event_handler.sid_for_service(service) is None:
            await event_handler.async_subscribe(
                service, timeout=timedelta(seconds=UPNP_TIMEOUT_TIME)
            )
            return
        await event_handler.async_resubscribe(
            service, timeout=timedelta(seconds=UPNP_TIMEOUT_TIME)
        )

    def _schedule_subscription_renewal(self, timeout: int) -> None:
        """Schedule the next subscription renewal."""
        renew_in = max(30, timeout - 60)
        self.logger.debug(
            "Device %s: Scheduling next subscription renewal in %s seconds.",
            self.name,
            renew_in,
        )
        if self._cancel_event_renewal:
            self._cancel_event_renewal.cancel()
        loop = asyncio.get_event_loop()
        self._cancel_event_renewal = loop.call_later(
            renew_in, lambda: asyncio.create_task(self._renew_subscriptions())
        )

    def _internal_handle_av_transport_event(
        self, service: UpnpService, state_variables: Sequence[UpnpStateVariable]
    ) -> None:
        """Internal handler for AVTransport events, calls external callback."""
        self.logger.debug(
            "Device %s: Internal AVTransport event: %s", self.name, state_variables
        )

        last_change_sv = next(
            (sv for sv in state_variables if sv.name == "LastChange"), None
        )
        if not last_change_sv or last_change_sv.value is None:
            SDK_LOGGER.debug(
                "Device %s: No LastChange in AVTransport event or value is None.",
                self.name,
            )
            return
        self._mark_upnp_event_received()

        try:
            event_data = parse_last_change_event(str(last_change_sv.value), SDK_LOGGER)
        except Exception as e:
            SDK_LOGGER.error(
                "Device %s: Error parsing AVTransport LastChange event: %s. Data: %s",
                self.name,
                e,
                last_change_sv.value,
                exc_info=True,
            )
            raise

        self._update_state_from_av_transport_event_data(event_data)

        if self.av_transport_event_callback:
            try:
                self.event_data = event_data
                self.av_transport_event_callback(service, list(state_variables))
            except Exception as e:
                self.logger.warning(
                    "Device %s: Error in HA-provided av_transport_event_callback: %s",
                    self.name,
                    e,
                    exc_info=True,
                )

    def _internal_handle_rendering_control_event(
        self, service: UpnpService, state_variables: Sequence[UpnpStateVariable]
    ) -> None:
        """Internal handler for RenderingControl events, calls external callback."""
        self.logger.debug(
            "Device %s: Internal RenderingControl event: %s", self.name, state_variables
        )

        last_change_sv = next(
            (sv for sv in state_variables if sv.name == "LastChange"), None
        )
        if not last_change_sv or last_change_sv.value is None:
            SDK_LOGGER.debug(
                "Device %s: No LastChange in RenderingControl event or value is None.",
                self.name,
            )
            return
        self._mark_upnp_event_received()

        try:
            event_data = parse_last_change_event(str(last_change_sv.value), SDK_LOGGER)
        except Exception as e:
            SDK_LOGGER.error(
                "Device %s: Error parsing RenderingControl LastChange event: %s. Data: %s",
                self.name,
                e,
                last_change_sv.value,
                exc_info=True,
            )
            raise

        try:
            if not any(key in event_data for key in ("Volume", "Mute", "commonevent")):
                last_change_sv = next(
                    (sv for sv in state_variables if sv.name == "LastChange"), None
                )
                if last_change_sv is not None:
                    self._async_process_rendering_control_event(
                        str(last_change_sv.value)
                    )
                return

            # Update _device's internal state
            if "Volume" in event_data:
                vol_data = event_data["Volume"]
                master_volume_val = None
                if isinstance(vol_data, list):
                    master_channel_vol = next(
                        (
                            ch_vol
                            for ch_vol in vol_data
                            if ch_vol.get("channel") == "Master"
                        ),
                        None,
                    )
                    if master_channel_vol:
                        master_volume_val = master_channel_vol.get("val")
                elif isinstance(vol_data, dict):
                    master_volume_val = vol_data.get("val")

                if master_volume_val is not None:
                    try:
                        self.volume = int(master_volume_val)
                    except ValueError:
                        SDK_LOGGER.warning(
                            "Device: Invalid volume value from event: %s",
                            master_volume_val,
                        )

            if "Mute" in event_data:
                mute_data = event_data["Mute"]
                master_mute_val = None
                if isinstance(mute_data, list):
                    master_channel_mute = next(
                        (
                            ch_mute
                            for ch_mute in mute_data
                            if ch_mute.get("channel") == "Master"
                        ),
                        None,
                    )
                    if master_channel_mute:
                        master_mute_val = master_channel_mute.get("val")
                elif isinstance(mute_data, dict):
                    master_mute_val = mute_data.get("val")

                if master_mute_val is not None:
                    new_mute_state = (
                        str(master_mute_val) == "1" or master_mute_val is True
                    )
                    self.is_muted = new_mute_state

            commonevent_str = event_data.get("commonevent")
            if not commonevent_str:
                return

            try:
                commonevent = json.loads(commonevent_str)
                category = commonevent.get("category")
                body = commonevent.get("body", {})

                if category == "equaliser":
                    if self.equalizer_event_callback:
                        self.equalizer_event_callback(self)

                elif category in ("bluetooth", "audiocast"):
                    connected = body.get("connected")
                    if connected in (1, "1") and (
                        category == "audiocast" or body.get("type") == "a2dp_source"
                    ):
                        self._output_mode = AudioOutputHwMode.OTHER_OUT.display_name  # type: ignore[attr-defined]

                elif category == "hardware":
                    output_mode_val = body.get("output_mode")
                    if output_mode_val is not None:
                        try:
                            if self._is_wiim_mini:
                                self._output_mode = {
                                    "AUDIO_OUTPUT_SPDIF_MODE": _MINI_OUTPUT_NAMES[1],
                                    "AUDIO_OUTPUT_AUX_MODE": _MINI_OUTPUT_NAMES[2],
                                }.get(output_mode_val, "Other Out")
                            elif self._output_capabilities is not None:
                                name = self._match_output_capability(
                                    {
                                        **body,
                                        "mode": output_mode_val,
                                        **(
                                            {"devName": body["dev_name"]}
                                            if "dev_name" in body
                                            else {}
                                        ),
                                    }
                                )
                                self._output_mode = name or "Other Out"
                            elif (
                                self._udn
                                and any(key in self._udn for key in AUDIO_AUX_MODE_IDS)
                                and output_mode_val == "AUDIO_OUTPUT_AUX_MODE"
                            ):
                                self._output_mode = (
                                    AudioOutputHwMode.SPEAKER_OUT.display_name  # type: ignore[attr-defined]
                                )
                            else:
                                self._output_mode = (
                                    self.get_display_name_by_command_str(
                                        output_mode_val
                                    )
                                )

                        except ValueError:
                            SDK_LOGGER.warning(
                                "Device: Unknown AudioOutputHwMode value received in hardware event: %s",
                                output_mode_val,
                            )

            except json.JSONDecodeError as e:
                SDK_LOGGER.debug(f"Failed to parse commonevent JSON: {e}")

        finally:
            if self.rendering_control_event_callback:
                try:
                    self.rendering_control_event_callback(
                        service, list(state_variables)
                    )
                except Exception as e:
                    self.logger.warning(
                        "Device %s: Error in HA-provided rendering_control_event_callback: %s",
                        self.name,
                        e,
                        exc_info=True,
                    )

    def _internal_handle_play_queue_event(
        self, service: UpnpService, state_variables: Sequence[UpnpStateVariable]
    ) -> None:
        """Internal handler for PlayQueue events, calls external callback."""
        self.logger.debug(
            "Device %s: Internal PlayQueue event: %s", self.name, state_variables
        )

        last_change_sv = next(
            (sv for sv in state_variables if sv.name == "LastChange"), None
        )
        if not last_change_sv or last_change_sv.value is None:
            SDK_LOGGER.debug(
                "Device %s: No LastChange in PlayQueue event or value is None.",
                self.name,
            )
            return
        self._mark_upnp_event_received()

        try:
            event_data = parse_last_change_event(str(last_change_sv.value), SDK_LOGGER)
        except Exception as e:
            SDK_LOGGER.error(
                "Device %s: Error parsing PlayQueue LastChange event: %s. Data: %s",
                self.name,
                e,
                last_change_sv.value,
                exc_info=True,
            )
            raise

        # Update _device's internal state
        if "LoopMode" in event_data:  # Corrected from LoopMode
            loop_mode_val = event_data["LoopMode"]
            try:
                self._loop_mode = LoopMode(loop_mode_val)
            except ValueError:
                SDK_LOGGER.warning(
                    "Device: Invalid loopmode value (not an integer) from PlayQueue event: %s",
                    loop_mode_val,
                )

        if "LoopMpde" in event_data:  # Corrected from LoopMpde
            loop_mode_val = event_data["LoopMpde"]
            try:
                self._loop_mode = LoopMode(loop_mode_val)
            except ValueError:
                SDK_LOGGER.warning(
                    "Device: Invalid loopmode value (not an integer) from PlayQueue event: %s",
                    loop_mode_val,
                )

        if self.play_queue_event_callback:
            try:
                self.play_queue_event_callback(service, list(state_variables))
            except Exception as e:
                self.logger.warning(
                    "Device %s: Error in HA-provided play_queue_event_callback: %s",
                    self.name,
                    e,
                    exc_info=True,
                )

    def get_display_name_by_command_str(self, command_str: str) -> str | None:
        """Helper to get display name from command string for AudioOutputHwMode."""
        for mode in AudioOutputHwMode:
            if hasattr(mode, "command_str") and mode.command_str == command_str:
                return mode.display_name  # type: ignore[attr-defined]
        return AudioOutputHwMode.OTHER_OUT.display_name  # type: ignore[attr-defined]

    def _async_process_rendering_control_event(self, last_change_sv: str) -> None:
        # New: Handle Slave action="add" and Slave action="del" events
        raw_xml_value = last_change_sv
        try:
            root = ET.fromstring(raw_xml_value)
            rcs_ns = {"rcs": "urn:schemas-upnp-org:metadata-1-0/RCS/"}
            instance_id_elem = root.find(".//rcs:InstanceID", namespaces=rcs_ns)

            if instance_id_elem:
                slave_elements = instance_id_elem.findall(
                    ".//rcs:Slave", namespaces=rcs_ns
                )
                for slave_elem in slave_elements:
                    action = slave_elem.get("action")
                    slave_udn = slave_elem.get("val")

                    if action and slave_udn:
                        SDK_LOGGER.debug(
                            "Device: Detected Slave action=%s for UDN=%s",
                            action,
                            slave_udn,
                        )

                        def restore_uuid(cleaned):
                            prefix = cleaned[:8]
                            part1 = cleaned[0:8]
                            part2 = cleaned[8:12]
                            part3 = cleaned[12:16]
                            part4 = cleaned[16:20]
                            part5 = cleaned[20:] + prefix
                            return f"uuid:{part1}-{part2}-{part3}-{part4}-{part5}"

                        slave_udn_format = restore_uuid(slave_udn)

                        if action == "rm":
                            SDK_LOGGER.debug(
                                "Device: Slave %s removed from group, clearing metadata.",
                                slave_udn_format,
                            )
                            if self._controller is not None:
                                # the slave can be a LinkPlay device this controller
                                # does not manage; its group entry must still go
                                with suppress(ValueError):
                                    self._controller.get_device(
                                        slave_udn_format
                                    )._clear_playback_state()
                                self._controller.remove_group_member(
                                    self.udn, slave_udn_format
                                )
                        elif action == "add":
                            SDK_LOGGER.debug(
                                "Device: Slave %s added to group, triggering full state update for it.",
                                slave_udn_format,
                            )
                            if self._controller is not None:
                                self._controller.add_group_member(
                                    self.udn, slave_udn_format
                                )

                    self.slave_action = action
                    self.slave_udn = slave_udn
        except ET.ParseError as xml_e:
            SDK_LOGGER.warning(
                "Device: Failed to parse XML for Slave action in RenderingControl event: %s",
                xml_e,
            )
        except Exception as general_e:
            SDK_LOGGER.error(
                "Device: Unexpected error processing Slave action in RenderingControl event: %s",
                general_e,
                exc_info=True,
            )
            raise

    def _update_state_from_av_transport_event_data(self, event_data: dict[str, Any]):
        """(Primarily for HTTP cache) Update device state based on parsed AVTransport event data."""
        # This method is now mostly for populating _player_properties from LastChange,
        if "TransportState" in event_data:
            state_map = {
                "PLAYING": PlayingStatus.PLAYING,
                "PAUSED_PLAYBACK": PlayingStatus.PAUSED,
                "STOPPED": PlayingStatus.STOPPED,
                "TRANSITIONING": PlayingStatus.LOADING,
                "NO_MEDIA_PRESENT": PlayingStatus.STOPPED,
            }
            self._playing_status = state_map.get(
                event_data["TransportState"], self._playing_status
            )
            self._player_properties[PlayerAttribute.PLAYING_STATUS] = (
                self._playing_status.value
            )

        self._current_track_uri = event_data.get("CurrentTrackURI")

        if "CurrentTrackDuration" in event_data:
            duration = self.parse_duration(event_data["CurrentTrackDuration"])
            self._current_track_duration = duration

        if "RelativeTimePosition" in event_data:
            position = self.parse_duration(event_data["RelativeTimePosition"])
            position = max(position, 0)
            self._current_position = position

        if "A_ARG_TYPE_SeekTarget" in event_data:
            position_str = event_data["A_ARG_TYPE_SeekTarget"]
            SDK_LOGGER.debug(f"Device: Using A_ARG_TYPE_SeekTarget: {position_str}")

            if position_str:
                try:
                    position = self.parse_duration(position_str)
                    self._current_position = position
                    SDK_LOGGER.debug(
                        f"Device: Updated media position to {position} seconds."
                    )
                except ValueError:
                    SDK_LOGGER.warning(
                        f"Device: Could not parse position string '{position_str}'."
                    )

        if "PlaybackStorageMedium" in event_data:
            playMedium = PlayMediumToInputMode.get(
                event_data["PlaybackStorageMedium"], 1
            )
            new_mode = InputMode(playMedium)  # type: ignore[call-arg]
            if self._is_wiim_mini and new_mode == InputMode.LINE_IN:
                new_mode = InputMode.AUX_IN
            self._play_mode = new_mode.display_name  # type: ignore[attr-defined]

        # Prioritize AVTransportURIMetaData for media metadata if available, otherwise fallback to CurrentTrackMetaData
        media_metadata_key = None
        if event_data.get("AVTransportURIMetaData"):
            media_metadata_key = "AVTransportURIMetaData"
        elif event_data.get("CurrentTrackMetaData"):
            media_metadata_key = "CurrentTrackMetaData"

        if media_metadata_key:
            self._current_track_info = self._parse_track_metadata(
                event_data[media_metadata_key], media_metadata_key
            )

    def _parse_track_metadata(self, payload: Any, source_key: str) -> dict[str, Any]:
        """Normalize a DIDL-Lite or JSON metadata payload into track info."""
        meta: Any = payload
        try:
            if isinstance(meta, str):
                # LastChange event payloads arrive XML-escaped; polled payloads
                # are already decoded and unescaping them corrupts literal &amp;.
                raw_meta = meta.strip()
                if raw_meta[:1] not in ("<", "{", "["):
                    raw_meta = unescape(raw_meta).strip()
                if raw_meta.startswith(("{", "[")):
                    SDK_LOGGER.debug(
                        "Device: %s is raw JSON. Attempting to parse.",
                        source_key,
                    )
                    parsed_meta = json.loads(raw_meta)
                    if isinstance(parsed_meta, dict):
                        meta = parsed_meta
                    else:
                        SDK_LOGGER.warning(
                            "Device: %s JSON payload is not an object.",
                            source_key,
                        )
                        meta = {}
                else:
                    SDK_LOGGER.debug(
                        "Device: %s is raw XML, not parsed by SDK. Attempting to parse.",
                        source_key,
                    )
                    try:
                        root = ET.fromstring(raw_meta)
                    except ET.ParseError:
                        root = ET.fromstring(unescape(raw_meta))
                    didl_ns = {
                        "didl": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
                        "dc": "http://purl.org/dc/elements/1.1/",
                        "upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
                    }
                    item_elem = root.find("didl:item", namespaces=didl_ns)
                    if item_elem is not None:
                        res_elem = item_elem.find("res", namespaces=didl_ns)
                    else:
                        res_elem = None

                    duration_str = (
                        res_elem.get("duration", "") if res_elem is not None else ""
                    )
                    try:
                        duration = int(duration_str) if duration_str else 0
                    except ValueError:
                        duration = 0

                    if item_elem is not None:
                        meta = {
                            "title": item_elem.findtext(
                                "dc:title", default="", namespaces=didl_ns
                            ),
                            "artist": item_elem.findtext(
                                "upnp:artist", default="", namespaces=didl_ns
                            ),
                            "album": item_elem.findtext(
                                "upnp:album", default="", namespaces=didl_ns
                            ),
                            "albumArtURI": item_elem.findtext(
                                "upnp:albumArtURI", default="", namespaces=didl_ns
                            ),
                            "res": item_elem.findtext(
                                "res", default="", namespaces=didl_ns
                            ),
                            "duration": duration,
                        }
                    else:
                        SDK_LOGGER.warning(
                            "Device: No 'item' element found in parsed %s XML.",
                            source_key,
                        )
                        meta = {}
            if isinstance(meta, dict) and "artist" not in meta and "creator" in meta:
                meta["artist"] = meta.get("creator")
            if isinstance(meta, dict) and "res" not in meta:
                track_uris = meta.get("trackURIs")
                if isinstance(track_uris, list) and track_uris:
                    meta["res"] = track_uris[0]
        except json.JSONDecodeError as json_e:
            SDK_LOGGER.error(
                "Device: Failed to parse JSON from %s: %s",
                source_key,
                json_e,
            )
            meta = {}
        except ET.ParseError as xml_e:
            SDK_LOGGER.error(
                "Device: Failed to parse XML from %s: %s",
                source_key,
                xml_e,
            )
            meta = {}

        if not isinstance(meta, dict):
            SDK_LOGGER.warning(
                "Device: %s payload is not a mapping (%s); ignoring.",
                source_key,
                type(meta).__name__,
            )
            meta = {}

        return {
            "title": meta.get("title"),
            "artist": meta.get("artist"),
            "album": meta.get("album"),
            "uri": meta.get("res"),
            "duration": (
                self.parse_duration(meta.get("duration"))
                if meta.get("duration")
                else None
            ),
            "albumArtURI": self.make_absolute_url(meta.get("albumArtURI")),
            "album_art_uri": self.make_absolute_url(meta.get("albumArtURI")),
        }

    @staticmethod
    def _track_metadata_is_populated(track_info: dict[str, Any]) -> bool:
        """Return True if track info carries at least one usable field."""
        return any(
            track_info.get(field)
            for field in ("title", "artist", "album", "albumArtURI")
        )

    def _apply_polled_track_metadata(
        self, media_info: dict[str, Any], known_track_info: dict[str, Any]
    ) -> None:
        """Populate track info from polled metadata without clobbering events."""
        if self._current_track_info is not known_track_info:
            return

        raw_meta = media_info.get("TrackMetaData")
        if not raw_meta:
            return

        track_info = self._parse_track_metadata(raw_meta, "TrackMetaData")
        if not self._track_metadata_is_populated(track_info):
            return

        track_uri = media_info.get("TrackURI")
        if not track_info.get("uri") and isinstance(track_uri, str) and track_uri:
            track_info["uri"] = track_uri

        track_duration = media_info.get("TrackDuration")
        if (
            not track_info.get("duration")
            and isinstance(track_duration, str)
            and track_duration
        ):
            track_info["duration"] = self.parse_duration(track_duration)

        if track_info != self._current_track_info:
            SDK_LOGGER.debug(
                "Device %s: Track metadata refreshed from polled GetInfoEx.",
                self.name,
            )
        self._current_track_info = track_info

    async def _http_request(
        self, command: WiimHttpCommand | str, params: str | None = None
    ) -> dict[str, Any]:
        """Make an HTTP request to the device."""
        if not self._http_api:
            raise WiimDeviceException(
                f"Device {self.name}: HTTP API endpoint not configured."
            )

        cmd_str = command.value if isinstance(command, WiimHttpCommand) else command
        full_command = cmd_str.format(params) if params else cmd_str

        try:
            return await self._http_api.json_request(full_command)
        except WiimRequestException as err:
            self.logger.warning(
                "Device %s: HTTP request failed for command %s: %s",
                self.name,
                full_command,
                err,
            )
            raise

    async def _http_command_ok(
        self, command: WiimHttpCommand | str, params: str | None = None
    ) -> None:
        """Make an HTTP request and expect 'OK'."""
        if not self._http_api:
            raise WiimDeviceException(
                f"Device {self.name}: HTTP API endpoint not configured."
            )

        cmd_str = command.value if isinstance(command, WiimHttpCommand) else command
        full_command = cmd_str.format(params) if params else cmd_str
        try:
            await self._http_api.request(full_command)
        except WiimRequestException as err:
            self.logger.warning(
                "Device %s: HTTP command_ok failed for %s: %s",
                self.name,
                full_command,
                err,
            )
            raise

    async def async_refresh_audio_capabilities(self) -> None:
        """Refresh optional device capabilities, retaining cached or legacy defaults."""
        if self._http_api is None or self._is_wiim_mini:
            return

        try:
            response = await self._http_request(WiimHttpCommand.AUDIO_INPUT_CAPABILITY)
            inputs = response.get("audioInput")
            if not isinstance(inputs, list):
                raise WiimInvalidDataException("Missing audioInput array")
            known_names: dict[str, str] = {
                mode.command_name.casefold(): mode.display_name  # type: ignore[attr-defined]
                for mode in InputMode
            }
            input_modes: dict[str, str] = {}
            for item in inputs:
                if not isinstance(item, dict):
                    raise WiimInvalidDataException("Invalid input capability")
                mode = item.get("mode")
                if not isinstance(mode, str) or not mode:
                    raise ValueError("Empty input mode")
                if mode.casefold() in ("udisk", "usb-in"):
                    continue
                name = known_names.get(mode.casefold(), mode)
                if name in input_modes and input_modes[name] != mode:
                    raise ValueError("Ambiguous input name")
                input_modes[name] = mode
            self._input_capabilities = input_modes
        except (WiimRequestException, WiimInvalidDataException, ValueError) as err:
            self.logger.debug(
                "Device %s: Input capabilities unavailable: %s", self.name, err
            )

        try:
            outputs = await self._http_api.json_list_request(
                WiimHttpCommand.SOUND_CARD_SUPPORT_LIST
            )
            output_modes: dict[str, dict[str, Any]] = {}
            for item in outputs:
                if not isinstance(item, dict):
                    raise WiimInvalidDataException("Invalid output capability")
                card = item.get("soundCard")
                output_mode = item.get("mode")
                if (
                    not isinstance(card, dict)
                    or not isinstance(output_mode, str)
                    or not output_mode
                ):
                    raise ValueError("Missing output mode or soundCard")
                output_name = card.get("devName")
                if not isinstance(output_name, str) or not output_name:
                    raise ValueError("Missing output name")
                output = {"mode": output_mode, "devName": output_name}
                for key, source in (("index", item), ("cardId", card)):
                    if key in source:
                        output[key] = source[key]
                label = output_name
                if label in output_modes:
                    label = f"{output_name} ({output.get('cardId', output.get('index', output_mode))})"
                if label in output_modes:
                    raise ValueError("Ambiguous output name")
                output_modes[label] = output
            self._output_capabilities = output_modes
        except (WiimRequestException, WiimInvalidDataException, ValueError) as err:
            self.logger.debug(
                "Device %s: Output capabilities unavailable: %s", self.name, err
            )

    def _match_output_capability(self, output: dict[str, Any]) -> str | None:
        """Match a device output without confusing multiple cards of the same mode."""
        candidates = [
            name
            for name, item in (self._output_capabilities or {}).items()
            if item["mode"] == output.get("mode")
            and all(
                str(item.get(key)) == str(output[key])
                for key in ("cardId", "index", "devName")
                if key in output
            )
        ]
        return candidates[0] if len(candidates) == 1 else None

    async def async_update_http_status(self) -> None:
        """Fetch device and player status via HTTP API."""
        if not self._http_api:
            self.logger.debug(
                "Device %s: No HTTP API, skipping HTTP status update.", self.name
            )
            return

        try:
            device_data = await self._http_request(WiimHttpCommand.DEVICE_STATUS)
            self._device_info_properties.update(
                cast(dict[DeviceAttribute, str], device_data)
            )

            player_data = await self._http_request(WiimHttpCommand.PLAYER_STATUS)
            self._player_properties.update(
                cast(dict[PlayerAttribute, str], player_data)
            )

            if PlayerAttribute.VOLUME in self._player_properties:
                try:
                    self.volume = int(self._player_properties[PlayerAttribute.VOLUME])
                except ValueError:
                    self.logger.warning(
                        "Invalid volume in HTTP status: %s",
                        self._player_properties[PlayerAttribute.VOLUME],
                    )

            if PlayerAttribute.MUTED in self._player_properties:
                self.is_muted = (
                    self._player_properties[PlayerAttribute.MUTED] == MuteMode.MUTED
                )

            http_playing_status_str = self._player_properties.get(
                PlayerAttribute.PLAYING_STATUS
            )
            if http_playing_status_str:
                try:
                    ps = PlayerStatus(http_playing_status_str)
                    http_playing_status = _PLAYER_TO_PLAYING.get(
                        ps, PlayingStatus.UNKNOWN
                    )
                    if self._playing_status != http_playing_status:
                        self._playing_status = http_playing_status
                except ValueError:
                    self.logger.warning(
                        "Invalid playing_status in HTTP status: %s",
                        http_playing_status_str,
                    )

            def get_input_mode_from_playing_mode(value: str) -> InputMode:
                try:
                    playing_mode = PlayingMode(value)
                except ValueError:
                    return InputMode.WIFI

                return PLAYING_TO_INPUT_MAP.get(playing_mode, InputMode.WIFI)

            http_play_mode_str = self._player_properties.get(
                PlayerAttribute.PLAYBACK_MODE
            )
            if self._is_wiim_mini:
                if (
                    mini_mode := player_data.get(PlayerAttribute.PLAYBACK_MODE)
                ) not in (
                    None,
                    "",
                ):
                    self._play_mode = {"40": "Aux In", "41": "Bluetooth"}.get(
                        str(mini_mode), "Network"
                    )
            elif http_play_mode_str:
                try:
                    self._play_mode = get_input_mode_from_playing_mode(
                        http_play_mode_str
                    ).display_name  # type: ignore[attr-defined]
                except ValueError:
                    self.logger.warning(
                        "Invalid playback_mode in HTTP status: %s", http_play_mode_str
                    )

            http_loop_mode_str = self._player_properties.get(
                PlayerAttribute.PLAYLIST_MODE
            )
            if http_loop_mode_str:
                try:
                    self._loop_mode = LoopMode(int(http_loop_mode_str))
                except ValueError:
                    self.logger.warning(
                        "Invalid playback_mode in HTTP status: %s", http_play_mode_str
                    )

            http_name = self._device_info_properties.get(DeviceAttribute.DEVICE_NAME)
            if http_name and http_name != self._name:
                self.logger.info(
                    "Device %s: Name updated via HTTP from '%s' to '%s'",
                    self._udn,
                    self._name,
                    http_name,
                )
                self._name = http_name

            project_id = self._device_info_properties.get(DeviceAttribute.PROJECT)
            if project_id:
                manufacturer, model = get_info_from_project(project_id)
                self._manufacturer = manufacturer
                self._model_name = model

        except WiimRequestException as err:
            self.logger.warning(
                "Device %s: Failed to update status via HTTP: %s", self.name, err
            )
            raise
        except ValueError as err:
            self.logger.warning(
                "Device %s: Error parsing HTTP status data: %s. Player Data: %s, Device Data: %s",
                self.name,
                err,
                self._player_properties,
                self._device_info_properties,
            )

    async def _invoke_upnp_action(
        self, service_name: str, action_name: str, **kwargs
    ) -> dict:
        """Helper to invoke a UPnP action."""
        service: UpnpService | None = None
        if service_name == "AVTransport" and self.av_transport:
            service = self.av_transport
        elif service_name == "RenderingControl" and self.rendering_control:
            service = self.rendering_control
        elif service_name == "PlayQueue" and self.play_queue_service:
            service = self.play_queue_service

        if not service:
            raise WiimDeviceException(
                f"Device {self.name}: Service {service_name} is not available or not initialized."
            )

        if not hasattr(service, "has_action") or not service.has_action(action_name):
            raise WiimDeviceException(
                f"Device {self.name}: Service {service_name} has no action {action_name}"
            )

        action = service.action(action_name)
        try:
            self.logger.debug(
                "Device %s: Invoking UPnP Action %s.%s with %s",
                self.name,
                service_name,
                action_name,
                kwargs,
            )
            if "InstanceID" not in kwargs:
                kwargs["InstanceID"] = 0
            result = await action.async_call(**kwargs)
            self.logger.debug(
                "Device %s: UPnP Action %s.%s result: %s",
                self.name,
                service_name,
                action_name,
                result,
            )
            return result  # type: ignore
        except UpnpError as err:
            self.logger.warning(
                "Device %s: UPnP action %s.%s failed: %s",
                self.name,
                service_name,
                action_name,
                err,
            )
            raise WiimDeviceException(
                f"UPnP action {action_name} failed: {err}"
            ) from err

    async def async_play(
        self, uri: str | None = None, metadata: str | None = None
    ) -> None:
        """
        Start playback. If URI is provided, plays that URI. Otherwise, resumes.
        Metadata is typically DIDL-Lite XML string.
        """
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_play(uri, metadata)
            return

        if uri:
            didl_metadata = (
                metadata
                or '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"><item id="0" parentID="-1" restricted="1"><dc:title>Unknown</dc:title><upnp:class>object.item.audioItem.musicTrack</upnp:class></item></DIDL-Lite>'
            )
            await self._invoke_upnp_action(
                "AVTransport",
                "SetAVTransportURI",
                CurrentURI=uri,
                CurrentURIMetaData=didl_metadata,
            )
        await self._invoke_upnp_action("AVTransport", "Play", Speed="1")
        self._playing_status = PlayingStatus.PLAYING

    async def async_pause(self) -> None:
        """Pause playback."""
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_pause()
            return

        await self._invoke_upnp_action("AVTransport", "Pause")
        self._playing_status = PlayingStatus.PAUSED

    async def async_stop(self) -> None:
        """Stop playback."""
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_stop()
            return

        await self._invoke_upnp_action("AVTransport", "Stop")
        self._playing_status = PlayingStatus.STOPPED

    async def async_next(self) -> None:
        """Play next track."""
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_next()
            return

        await self._invoke_upnp_action("AVTransport", "Next")

    async def async_previous(self) -> None:
        """Play previous track."""
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_previous()
            return

        await self._invoke_upnp_action("AVTransport", "Previous")

    async def async_seek(self, position_seconds: int) -> None:
        """Seek to a position in the current track (in seconds)."""
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_seek(position_seconds)
            return

        time_str = self._format_duration(position_seconds)
        await self._invoke_upnp_action(
            "AVTransport", "Seek", Unit="REL_TIME", Target=time_str
        )

    async def async_set_volume(self, volume_percent: int) -> None:
        """Set volume (0-100)."""
        if not 0 <= volume_percent <= 100:
            self.logger.warning(
                "Attempted to set volume outside 0-100 range: %s", volume_percent
            )
            volume_percent = max(0, min(100, volume_percent))
        await self._http_command_ok(WiimHttpCommand.SET_VOLUME, str(volume_percent))
        self.volume = volume_percent

    async def async_set_mute(self, mute: bool) -> None:
        """Set mute state."""
        await self._invoke_upnp_action(
            "RenderingControl",
            "SetMute",
            Channel="Master",
            DesiredMute=mute,
        )
        self.is_muted = mute

    async def async_set_AVT_cmd(self, cmd: str) -> dict[str, Any]:
        """Set common AVT cmd."""
        result = await self._invoke_upnp_action("AVTransport", cmd)
        return result

    async def async_set_play_mode(self, input_mode: str) -> None:
        """Set this device's input mode using HTTP API."""
        DISPLAY_TO_COMMAND = {
            mode.display_name: mode.command_name  # type: ignore[attr-defined]
            for mode in InputMode  # type: ignore[attr-defined]
        }

        if self._is_wiim_mini:
            if input_mode == "Line In":
                input_mode = "Aux In"
            command_map = _MINI_INPUT_COMMANDS
        else:
            command_map = (
                self._input_capabilities
                if self._input_capabilities is not None
                else DISPLAY_TO_COMMAND
            )
        http_mode_val = command_map.get(input_mode)
        if http_mode_val is None:
            raise WiimDeviceException(f"Unsupported input mode: {input_mode}")
        if http_mode_val and self._http_api:
            try:
                await self._http_command_ok(WiimHttpCommand.SWITCH_MODE, http_mode_val)
                self._play_mode = input_mode
            except WiimRequestException as e:
                self.logger.warning(
                    "Device %s: Failed to set play mode to %s via HTTP: %s",
                    self.name,
                    input_mode,
                    e,
                )
                raise
        elif not self._http_api:
            self.logger.warning(
                "Device %s: HTTP API unavailable, cannot set play mode %s.",
                self.name,
                input_mode,
            )
            raise WiimDeviceException(
                f"HTTP API unavailable to set play mode {input_mode}"
            )
        else:
            self.logger.warning(
                "Device %s: No HTTP command mapping for play mode %s.",
                self.name,
                input_mode,
            )
            raise WiimDeviceException(
                f"Cannot set play mode {input_mode} without HTTP mapping."
            )

    async def async_set_output_mode(self, output_mode: str) -> None:
        """Set this device's hardware output independently of its group."""

        is_mini = self._is_wiim_mini
        if not is_mini and self._output_capabilities is not None:
            output = self._output_capabilities.get(output_mode)
            if output is None:
                raise WiimDeviceException(f"Unsupported output mode: {output_mode}")
            payload = {**output, "devNameHex": output["devName"].encode("utf-8").hex()}
            await self._http_command_ok(
                WiimHttpCommand.SOUND_CARD_OUTPUT_SET,
                quote(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    safe="",
                ),
            )
            self._output_mode = output_mode
            return

        if is_mini:
            if output_mode == "Line Out":
                output_mode = _MINI_OUTPUT_NAMES[2]
            command_map = {name: cmd for cmd, name in _MINI_OUTPUT_NAMES.items()}
            command_map["Other Out"] = 64
            if output_mode not in command_map:
                raise WiimDeviceException(f"Unsupported output mode: {output_mode}")
            http_mode_val = command_map[output_mode]
        else:
            display_to_command = {
                mode.display_name: mode.cmd  # type: ignore[attr-defined]
                for mode in AudioOutputHwMode
            }
            http_mode_val = display_to_command[output_mode]
            if (
                any(key in self._udn for key in AUDIO_AUX_MODE_IDS)
                and http_mode_val == 7
            ):
                http_mode_val = 2
        if http_mode_val > 0 and http_mode_val != 64 and self._http_api:
            try:
                await self._http_command_ok(
                    WiimHttpCommand.AUDIO_OUTPUT_HW_MODE_SET, str(http_mode_val)
                )
                self._output_mode = output_mode
            except WiimRequestException as e:
                self.logger.warning(
                    "Device %s: Failed to set output mode to %s via HTTP: %s",
                    self.name,
                    output_mode,
                    e,
                )
                raise
        elif http_mode_val == 64:
            self.logger.debug("other mode no action.")
        elif not self._http_api:
            self.logger.warning(
                "Device %s: HTTP API unavailable, cannot set output mode %s.",
                self.name,
                output_mode,
            )
            raise WiimDeviceException(
                f"HTTP API unavailable to set output mode {output_mode}"
            )
        else:
            self.logger.warning(
                "Device %s: No HTTP command mapping for output mode %s.",
                self.name,
                output_mode,
            )
            raise WiimDeviceException(
                f"Cannot set output mode {output_mode} without HTTP mapping."
            )

    async def async_set_loop_mode(self, loop: LoopMode) -> None:
        """Set loop/repeat mode using UPnP."""
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_set_loop_mode(loop)
            return

        await self._invoke_upnp_action(
            "PlayQueue", "SetQueueLoopMode", LoopMode=int(loop)
        )
        self._loop_mode = loop

    async def async_get_transport_capabilities(self) -> WiimTransportCapabilities:
        """Return normalized transport capabilities for the current media context."""
        target_device = self._command_target_device()
        if target_device is not self:
            return await target_device.async_get_transport_capabilities()

        if not self.supports_http_api:
            return WiimTransportCapabilities()

        known_track_info = self._current_track_info
        media_info = await self.async_set_AVT_cmd(WiimHttpCommand.MEDIA_INFO)
        if not isinstance(media_info, dict):
            return WiimTransportCapabilities()

        self._apply_polled_track_metadata(media_info, known_track_info)

        play_medium = media_info.get("PlayMedium")
        if not isinstance(play_medium, str):
            play_medium = ""

        track_source = media_info.get("TrackSource")
        if not isinstance(track_source, str):
            track_source = ""

        can_next = True
        can_previous = True
        if play_medium in PLAY_MEDIUMS_CTRL:
            can_next = False
            can_previous = False
        elif track_source in TRACK_SOURCES_CTRL:
            can_previous = False

        loop_supported = play_medium in VALID_PLAY_MEDIUMS and track_source != ""

        return WiimTransportCapabilities(
            can_next=can_next,
            can_previous=can_previous,
            can_repeat=loop_supported,
            can_shuffle=loop_supported,
            play_medium=play_medium,
            track_source=track_source,
        )

    async def async_play_queue_with_index(self, index: int) -> None:
        """Set loop/repeat mode using UPnP."""
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.async_play_queue_with_index(index)
            return

        await self._invoke_upnp_action(
            "PlayQueue", "PlayQueueWithIndex", QueueName="CurrentQueue", Index=index
        )

    @property
    def supported_equalizer_modes(self) -> tuple[str, ...]:
        """Return the GEQ presets and custom names reported by this device."""
        return self._equalizer_modes

    async def async_refresh_equalizer(self) -> None:
        """Refresh optional GEQ V2 support and the current selection."""
        if self._http_api is None:
            return
        payload = quote(json.dumps({"pluginURI": GEQ_PLUGIN_URI}), safe="")
        try:
            result = await self._http_api.json_request(
                WiimHttpCommand.EQUALIZER_LIST.format(payload)
            )
            names: dict[str, None] = {}
            for key in ("preset", "custom"):
                items = result.get(key)
                if not isinstance(items, list):
                    raise WiimInvalidDataException("Missing GEQ preset/custom list")
                for item in items:
                    if (
                        not isinstance(item, dict)
                        or not isinstance(name := item.get("Name"), str)
                        or not name
                    ):
                        raise WiimInvalidDataException("Invalid GEQ name")
                    names[name] = None
            await self.async_get_equalizer_mode()
            self._equalizer_modes = tuple(names)
        except WiimInvalidDataException as err:
            self.logger.debug("Device %s: GEQ refresh unavailable: %s", self.name, err)

    async def async_get_equalizer_mode(self) -> str | None:
        """Read the GEQ selection for this device's current input."""
        async with self._equalizer_lock:
            result = await self._http_request(
                WiimHttpCommand.EQUALIZER_STATE, quote(GEQ_PLUGIN_URI, safe="")
            )
            name = result.get("Name")
            if (
                str(result.get("status", "")).casefold() != "ok"
                or not isinstance(name, str)
                or result.get("EQStat") not in ("On", "Off")
            ):
                raise WiimInvalidDataException("Invalid GEQ state")
            self.equalizer_mode = name if result["EQStat"] == "On" and name else None
            return self.equalizer_mode

    async def async_set_equalizer_mode(self, eq_mode: str) -> None:
        """Load a GEQ V2 preset for this device's current input source."""
        if eq_mode not in self._equalizer_modes:
            raise WiimDeviceException(f"Unsupported GEQ mode: {eq_mode}")
        payload = quote(
            json.dumps(
                {
                    "pluginURI": GEQ_PLUGIN_URI,
                    "Name": eq_mode,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            safe="",
        )
        async with self._equalizer_lock:
            result = await self._http_request(WiimHttpCommand.EQUALIZER_LOAD, payload)
            if str(result.get("status", "")).casefold() != "ok":
                raise WiimInvalidDataException("GEQ preset load failed")
            self.equalizer_mode = eq_mode
            self._custom_player_properties[PlayerAttribute.EQUALIZER_MODE] = eq_mode

    async def async_get_favorites(self) -> list:
        """Get Presets from the PlayQueue service (speculative)."""
        target_device = self._command_target_device()
        if target_device is not self:
            return await target_device.async_get_favorites()

        if not self.play_queue_service:
            self.logger.warning(
                "Device %s: PlayQueue service not available.", self.name
            )
            return []
        result = await self._invoke_upnp_action("PlayQueue", "GetKeyMapping")
        return self._parse_preset_data(result.get("QueueContext", ""))

    async def async_get_presets(self) -> tuple[WiimPreset, ...]:
        """Return normalized presets for browsing."""
        target_device = self._command_target_device()
        if target_device is not self:
            return await target_device.async_get_presets()

        presets = await self.async_get_favorites()
        results: list[WiimPreset] = []
        for item in presets:
            preset_id = item.get("uri")
            if not preset_id or not str(preset_id).isdigit():
                continue

            preset_name = item.get("name", "")
            title = (
                preset_name.split("_#~", 1)[0] if "_#~" in preset_name else preset_name
            )
            results.append(
                WiimPreset(
                    preset_id=int(preset_id),
                    title=title,
                    image_url=item.get("image_url"),
                )
            )
        return tuple(results)

    def _parse_preset_data(self, xml_str: str) -> list:
        """Parse queue data from PlayQueue service (needs actual format)."""
        try:
            root = ET.fromstring(xml_str)
        except ET.ParseError as e:
            self.logger.warning("Failed to parse KeyList XML: %s", e)
            return []

        results = []
        for key_elem in root:
            tag = key_elem.tag
            if not tag.startswith("Key"):
                continue

            try:
                idx = int(tag[3:])
            except ValueError:
                continue

            name = key_elem.findtext("Name", default="")
            url = key_elem.findtext("PicUrl", default="")

            if not name and not url:
                continue

            results.append({"uri": str(idx), "name": name, "image_url": url})

        return results

    async def async_get_queue_items(self) -> list:
        """Get items from the PlayQueue service (speculative)."""
        target_device = self._command_target_device()
        if target_device is not self:
            return await target_device.async_get_queue_items()

        if not self.play_queue_service:
            self.logger.warning(
                "Device %s: PlayQueue service not available.", self.name
            )
            return []
        result = await self._invoke_upnp_action(
            "PlayQueue", "BrowseQueue", QueueName="CurrentQueue"
        )
        return self._parse_queue_data(result.get("QueueContext", ""))

    async def async_get_queue_snapshot(self) -> WiimQueueSnapshot:
        """Return normalized queue information for browsing."""
        target_device = self._command_target_device()
        if target_device is not self:
            return await target_device.async_get_queue_snapshot()

        queue_items = await self.async_get_queue_items()
        source_name = next(
            (
                item["SourceName"]
                for item in queue_items
                if isinstance(item, dict) and "SourceName" in item
            ),
            None,
        )

        media_info = await self.async_set_AVT_cmd(WiimHttpCommand.MEDIA_INFO)
        if not isinstance(media_info, dict):
            return WiimQueueSnapshot(items=(), source_name=source_name)

        play_medium = media_info.get("PlayMedium")
        if not isinstance(play_medium, str):
            play_medium = ""

        track_source = media_info.get("TrackSource")
        if not isinstance(track_source, str):
            track_source = ""

        browseable = (
            play_medium in VALID_PLAY_MEDIUMS
            and track_source != ""
            and (
                source_name is None
                or source_name == "MyFavouriteQueue"
                or track_source in source_name
            )
        )

        normalized_items = tuple(
            WiimQueueItem(
                queue_index=int(item["uri"]),
                title=item["name"],
                image_url=item.get("image_url"),
            )
            for item in queue_items
            if isinstance(item, dict)
            and str(item.get("uri", "")).isdigit()
            and "name" in item
        )

        return WiimQueueSnapshot(
            items=normalized_items,
            source_name=source_name,
            play_medium=play_medium,
            track_source=track_source,
            is_active=browseable,
        )

    def _parse_queue_data(self, xml_str: str) -> list:
        """Parse queue data from PlayQueue service (needs actual format)."""
        self.logger.debug("Device %s: Parsing queue data.", self.name)
        try:
            root = ET.fromstring(xml_str)
            tracks_elem = root.find("Tracks")
            if tracks_elem is None:
                self.logger.debug("tracks is null")
                return []

            results = []
            didl_ns = {
                "didl": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
                "dc": "http://purl.org/dc/elements/1.1/",
                "upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
            }

            list_info_element = root.find("ListInfo")
            # Find the <SourceName> element within <ListInfo>
            if list_info_element is not None:
                source_name_element = list_info_element.find("SourceName")
                if source_name_element is not None:
                    results.append({"SourceName": source_name_element.text})

            for idx, track_elem in enumerate(tracks_elem, start=1):
                metadata_raw = track_elem.findtext("Metadata")
                if not metadata_raw:
                    self.logger.debug("metadata_raw is null")
                    continue

                metadata_xml = unescape(metadata_raw)
                self.logger.debug("metadata_xml is %s", metadata_xml)

                try:
                    didl_root = ET.fromstring(metadata_xml)
                except ET.ParseError:
                    self.logger.warning("Failed to parse DIDL-Lite for track #%d", idx)
                    continue

                item_elem = didl_root.find("didl:item", namespaces=didl_ns)
                if item_elem is None:
                    self.logger.debug("item_elem is null")
                    continue

                title = item_elem.findtext("dc:title", default="", namespaces=didl_ns)
                album_art = item_elem.findtext(
                    "upnp:albumArtURI", default="", namespaces=didl_ns
                )

                results.append({"uri": str(idx), "name": title, "image_url": album_art})

            return results

        except ET.ParseError as e:
            self.logger.warning("Failed to parse queue XML: %s", e)
            return []

    @property
    def name(self) -> str:
        """Return the name of the device."""
        # Ensure _device_info_properties is initialized before accessing
        if hasattr(self, "_device_info_properties") and self._device_info_properties:
            http_name = self._device_info_properties.get(DeviceAttribute.DEVICE_NAME)
            if http_name:
                return http_name
        return self._name

    @property
    def udn(self) -> str:
        """Return the UDN (Unique Device Name) of the device."""
        return self._udn

    @property
    def model_name(self) -> str:
        """Return the model name of the device."""
        if hasattr(self, "_device_info_properties") and self._device_info_properties:
            project_id = self._device_info_properties.get(DeviceAttribute.PROJECT)
            if project_id:
                _, model = get_info_from_project(project_id)
                if model != "WiiM":
                    return model
        return (
            self.upnp_device.model_name
            if hasattr(self.upnp_device, "model_name") and self.upnp_device.model_name
            else "WiiM Device"
        )

    @property
    def supported_input_modes(self) -> tuple[str, ...]:
        """Return this device's supported input mode display names."""
        if self._is_wiim_mini:
            return tuple(_MINI_INPUT_COMMANDS)
        if self._input_capabilities is not None:
            return tuple(self._input_capabilities)
        model_name = self._supported_model_name()
        if not model_name:
            return ()

        modes_flag = SUPPORTED_INPUT_MODES_BY_MODEL.get(model_name)
        if modes_flag is None:
            return ()

        return tuple(
            mode.display_name  # type: ignore[attr-defined]
            for mode in InputMode
            if modes_flag & mode.value
        )

    @property
    def supported_output_modes(self) -> tuple[str, ...]:
        """Return the supported output mode display names for the device."""
        if self._is_wiim_mini:
            return (*_MINI_OUTPUT_NAMES.values(), "Other Out")
        if self._output_capabilities is not None:
            return tuple(dict.fromkeys((*self._output_capabilities, "Other Out")))
        model_name = self._supported_model_name()
        if not model_name:
            return ()

        modes_flag = SUPPORTED_OUTPUT_MODES_BY_MODEL.get(model_name)
        if modes_flag is None:
            return ()

        return tuple(
            mode.display_name  # type: ignore[attr-defined]
            for mode in AudioOutputHwMode
            if modes_flag & mode.value
        )

    @property
    def firmware_version(self) -> str | None:
        """Return the firmware version from HTTP API."""
        if hasattr(self, "_device_info_properties") and self._device_info_properties:
            return self._device_info_properties.get(DeviceAttribute.FIRMWARE)
        return None

    @property
    def ip_address(self) -> str | None:
        """Return the IP address of the device."""
        if (
            self.upnp_device
            and hasattr(self.upnp_device, "device_url")
            and self.upnp_device.device_url
        ):
            try:
                return urlparse(self.upnp_device.device_url).hostname
            except ValueError:
                pass
        if self._http_api:
            try:
                return urlparse(str(self._http_api)).hostname
            except ValueError:
                pass
        return None

    @property
    def http_api_url(self) -> str | None:
        """Return the base URL for the HTTP API if configured."""
        return str(self._http_api) if self._http_api else None

    @property
    def playing_status(self) -> PlayingStatus:
        """Return grouped playback status."""
        return self._state_source_device()._playing_status

    @property
    def play_mode(self) -> str:
        """Return grouped input/play mode."""
        return self._state_source_device()._play_mode

    @property
    def local_input_mode(self) -> str:
        """Return this device's input mode, normalized to Network for followers."""
        if (
            self._controller is not None
            and self._controller.get_group_snapshot(self.udn).role
            == WiimGroupRole.FOLLOWER
        ):
            return str(InputMode.WIFI)
        return self._play_mode

    @property
    def output_mode(self) -> str | None:
        """Return this device's hardware output mode."""
        return self._output_mode

    @property
    def loop_mode(self) -> LoopMode:
        """Return grouped loop mode."""
        return self._state_source_device()._loop_mode

    @property
    def available(self) -> bool:
        """Return True if the device is considered available."""
        upnp_dev_available = True
        if hasattr(self.upnp_device, "available"):
            upnp_dev_available = self.upnp_device.available
        self.logger.debug(
            "Device self available = %s, upnp avaliable = %s.",
            self._available,
            upnp_dev_available,
        )
        return self._available and upnp_dev_available

    @property
    def album_art_uri(self) -> str | None:
        """Return the current track's album art URI."""
        if media := self.current_media:
            return media.image_url
        return None

    @property
    def current_media(self) -> WiimMediaMetadata | None:
        """Return normalized current media metadata."""
        state_device = self._state_source_device()
        if not state_device._current_track_info:
            return None

        return WiimMediaMetadata(
            title=state_device._current_track_info.get("title"),
            artist=state_device._current_track_info.get("artist"),
            album=state_device._current_track_info.get("album"),
            image_url=state_device._current_track_info.get("albumArtURI")
            or state_device._current_track_info.get("album_art_uri"),
            uri=state_device._current_track_info.get("uri"),
            duration=state_device._current_track_duration
            or state_device._current_track_info.get("duration"),
            position=state_device._current_position,
        )

    @property
    def loop_state(self) -> WiimLoopState:
        """Return normalized repeat/shuffle settings for the current loop mode."""
        loop_mode = self._state_source_device().loop_mode
        mapping = {
            LoopMode.SHUFFLE_DISABLE_REPEAT_ALL: WiimLoopState(
                repeat=WiimRepeatMode.ALL,
                shuffle=False,
            ),
            LoopMode.SHUFFLE_DISABLE_REPEAT_ONE: WiimLoopState(
                repeat=WiimRepeatMode.ONE,
                shuffle=False,
            ),
            LoopMode.SHUFFLE_ENABLE_REPEAT_ALL: WiimLoopState(
                repeat=WiimRepeatMode.ALL,
                shuffle=True,
            ),
            LoopMode.SHUFFLE_ENABLE_REPEAT_NONE: WiimLoopState(
                repeat=WiimRepeatMode.OFF,
                shuffle=True,
            ),
            LoopMode.SHUFFLE_DISABLE_REPEAT_NONE: WiimLoopState(
                repeat=WiimRepeatMode.OFF,
                shuffle=False,
            ),
            LoopMode.SHUFFLE_ENABLE_REPEAT_ONE: WiimLoopState(
                repeat=WiimRepeatMode.ONE,
                shuffle=True,
            ),
        }
        return mapping.get(
            loop_mode,
            WiimLoopState(repeat=WiimRepeatMode.OFF, shuffle=False),
        )

    @staticmethod
    def _parse_ip_address(host: str | None) -> IPv4Address | IPv6Address | None:
        """Return the device address, or None if it is not a literal address."""
        if not host:
            return None
        try:
            return ip_address(host)
        except ValueError:
            return None

    @staticmethod
    def build_loop_mode(repeat: WiimRepeatMode, shuffle: bool) -> LoopMode:
        """Return the SDK loop mode for the given repeat and shuffle settings."""
        if repeat == WiimRepeatMode.ALL:
            return (
                LoopMode.SHUFFLE_ENABLE_REPEAT_ALL
                if shuffle
                else LoopMode.SHUFFLE_DISABLE_REPEAT_ALL
            )
        if repeat == WiimRepeatMode.ONE:
            return (
                LoopMode.SHUFFLE_ENABLE_REPEAT_ONE
                if shuffle
                else LoopMode.SHUFFLE_DISABLE_REPEAT_ONE
            )
        return (
            LoopMode.SHUFFLE_ENABLE_REPEAT_NONE
            if shuffle
            else LoopMode.SHUFFLE_DISABLE_REPEAT_NONE
        )

    @property
    def manufacturer(self) -> str | None:
        return self._manufacturer

    @property
    def model(self) -> str | None:
        return self._model_name

    @property
    def presentation_url(self) -> str | None:
        return self._presentation_url

    @property
    def supports_http_api(self) -> bool:
        return self._command_target_device()._http_api is not None

    def set_available(self, available: bool) -> None:
        self._available = available

    async def get_audio_output_hw_mode(self) -> str | None:
        """Fetch this device's hardware output independently of its group."""
        if self._is_wiim_mini:
            return await self._get_mini_audio_output_mode()

        if self._output_capabilities is not None:
            try:
                output = await self._http_request(
                    WiimHttpCommand.SOUND_CARD_ACTIVE_MODE
                )
                if any(
                    output.get(key) in (1, "1") for key in ("btSource", "audioCast")
                ):
                    self._output_mode = "Other Out"
                    return self._output_mode
                name = self._match_output_capability(output)
                self._output_mode = name or "Other Out"
                return self._output_mode
            except (WiimRequestException, WiimInvalidDataException) as err:
                self.logger.debug(
                    "Device %s: Active sound card unavailable: %s", self.name, err
                )

        response = await self._http_request(WiimHttpCommand.AUDIO_OUTPUT_HW_MODE)

        hardware_output_mode: dict[str, Any] = {}
        if isinstance(response, dict):
            hardware_output_mode = response
        elif isinstance(response, str):
            try:
                hardware_output_mode = json.loads(response)
            except ValueError:
                SDK_LOGGER.warning(
                    "Device %s: Failed to parse output mode JSON: %s",
                    self.entity_id,
                    response,
                )
                return

        hardware = hardware_output_mode.get("hardware")
        if hardware is None:
            output_mode = 0
        else:
            output_mode = int(hardware)
        source = hardware_output_mode.get("source")
        if source is None:
            source_mode = 0
        else:
            source_mode = int(source)
        if source_mode == 1:
            self.sound_mode = AudioOutputHwMode.OTHER_OUT.display_name  # type: ignore[attr-defined]
        elif (
            self._udn
            and any(key in self._udn for key in AUDIO_AUX_MODE_IDS)
            and output_mode == 2
        ):
            self.sound_mode = AudioOutputHwMode.SPEAKER_OUT.display_name  # type: ignore[attr-defined]
        else:

            def get_output_mode_display_name_by_cmd(
                cmd: int,
            ) -> str:
                mode = CMD_TO_MODE_MAP.get(cmd)
                if mode:
                    return mode.display_name  # type: ignore[attr-defined]
                return AudioOutputHwMode.OTHER_OUT.display_name  # type: ignore[attr-defined]

            try:
                self.sound_mode = get_output_mode_display_name_by_cmd(output_mode)
            except ValueError:
                self.sound_mode = AudioOutputHwMode.OTHER_OUT.display_name  # type: ignore[attr-defined]
                SDK_LOGGER.debug("Output mode is out range.")

        self._output_mode = self.sound_mode

        if (
            self._output_capabilities is not None
            and self._output_mode not in self._output_capabilities
        ):
            self._output_mode = "Other Out"

        return self._output_mode

    async def _get_mini_audio_output_mode(self) -> str:
        """Read the Mini's output, giving Bluetooth priority over wired output."""
        response = await self._http_request(WiimHttpCommand.AUDIO_OUTPUT_HW_MODE)
        if response.get("source") in (1, "1"):
            self._output_mode = "Other Out"
            return self._output_mode

        try:
            hardware = int(response["hardware"])
        except (KeyError, TypeError, ValueError) as err:
            raise WiimInvalidDataException(
                "Invalid Mini hardware output mode", data=str(response)
            ) from err

        self._output_mode = _MINI_OUTPUT_NAMES.get(hardware, "Other Out")
        return self._output_mode

    async def async_get_current_media(self) -> WiimMediaMetadata | None:
        """Sync device position then return metadata."""
        state_device = self._state_source_device()
        if state_device is not self:
            return await state_device.async_get_current_media()

        if not self._current_track_info:
            return None

        await self.sync_device_duration_and_position()

        return self.current_media

    async def sync_device_duration_and_position(self) -> None:
        state_device = self._state_source_device()
        if state_device is not self:
            await state_device.sync_device_duration_and_position()
            return

        try:
            known_track_info = self._current_track_info

            # Call GetPositionInfo directly on the AVTransport service
            position_response = await self.async_set_AVT_cmd(
                WiimHttpCommand.POSITION_INFO
            )

            if isinstance(position_response, dict):
                self._apply_polled_track_metadata(
                    position_response,
                    known_track_info,
                )

            position_str = position_response.get("RelTime")
            duration_str = position_response.get("TrackDuration")
            if position_str:
                position = self.parse_duration(position_str)
                position = max(position, 0)
                duration = self.parse_duration(duration_str)
                self._current_position = position
                self._current_track_duration = duration

                SDK_LOGGER.debug(
                    f"Device: Fetched position {position} and duration {duration} from GetPositionInfo after play command."
                )
            else:
                SDK_LOGGER.debug(
                    "Device: No RelTime in GetPositionInfo response after play command."
                )
        except Exception as e:
            SDK_LOGGER.warning(
                f"Device: Failed to get position info from GetPositionInfo after play: {e}"
            )
            raise

    async def ensure_subscriptions(self) -> None:
        ok = await self._renew_subscriptions()
        if not ok:
            self._available = True
            await self.async_init_services_and_subscribe()
            await self._renew_subscriptions()

    async def play_preset(self, preset: int) -> None:
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.play_preset(preset)
            return

        if not self.supports_http_api:
            raise RuntimeError("HTTP API not supported")
        await self._http_command_ok(WiimHttpCommand.PLAY_PRESET, str(preset))

    async def play_url(self, url: str) -> None:
        target_device = self._command_target_device()
        if target_device is not self:
            await target_device.play_url(url)
            return

        if not self.supports_http_api:
            raise RuntimeError("HTTP API not supported")
        await self._http_command_ok(WiimHttpCommand.PLAY, url)

    def parse_duration(self, time_str: str | None) -> int:
        """Parse HH:MM:SS or HH:MM:SS.mmm duration string to seconds."""
        if not time_str:
            return 0
        if time_str.upper() == "NOT_IMPLEMENTED" or not time_str.strip():
            return 0

        parts = time_str.split(".")[0].split(":")
        try:
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            elif len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            elif len(parts) == 1:
                return int(parts[0])
        except ValueError:
            self.logger.warning("Could not parse duration string: '%s'", time_str)
            return 0
        self.logger.warning("Unhandled duration string format: '%s'", time_str)
        return 0

    def _format_duration(self, seconds: int) -> str:
        """Format seconds into HH:MM:SS string."""
        if not isinstance(seconds, (int, float)) or seconds < 0:
            seconds = 0
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = int(seconds % 60)
        return f"{h:02}:{m:02}:{s:02}"

    def make_absolute_url(self, relative_url: str | None) -> str | None:
        """Convert a relative URL from UPnP metadata to an absolute one."""
        if not relative_url:
            return None

        base_for_url_join = None
        if (
            self.upnp_device
            and hasattr(self.upnp_device, "device_url")
            and self.upnp_device.device_url
        ):
            base_for_url_join = self.upnp_device.device_url
        elif (
            self.upnp_device
            and hasattr(self.upnp_device, "presentation_url")
            and self.upnp_device.presentation_url
        ):
            base_for_url_join = self.upnp_device.presentation_url
        elif self.http_api_url:
            base_for_url_join = self.http_api_url

        if base_for_url_join:
            try:
                return urljoin(base_for_url_join, relative_url)
            except ValueError as e:
                self.logger.warning(
                    "Could not join URL '%s' with base '%s': %s",
                    relative_url,
                    base_for_url_join,
                    e,
                )
                return relative_url

        self.logger.debug(
            "Cannot make URL absolute: No base URL available for relative path %s",
            relative_url,
        )
        if urlparse(relative_url).scheme and urlparse(relative_url).netloc:
            return relative_url
        return None

    async def disconnect(self) -> None:
        """Clean up resources, unsubscribe from events."""
        self.logger.info(
            "Device %s: Disconnecting...", self.name
        )  # self.name is safe here
        if self._cancel_event_renewal:
            self._cancel_event_renewal.cancel()
            self._cancel_event_renewal = None

        await self.async_stop_polling()

        if self._event_handler and self._event_handler_started:
            try:
                if (
                    self.av_transport
                    and hasattr(self.av_transport, "event_subscription_sid")
                    and self.av_transport.event_subscription_sid
                ):
                    await self._event_handler.async_unsubscribe(self.av_transport)
                if (
                    self.rendering_control
                    and hasattr(self.rendering_control, "event_subscription_sid")
                    and self.rendering_control.event_subscription_sid
                ):
                    await self._event_handler.async_unsubscribe(self.rendering_control)
                if (
                    self.play_queue_service
                    and hasattr(self.play_queue_service, "event_subscription_sid")
                    and self.play_queue_service.event_subscription_sid
                ):
                    await self._event_handler.async_unsubscribe(self.play_queue_service)
            except UpnpError as err:
                self.logger.warning(
                    "Device %s: Error during UPnP unsubscribe: %s", self.name, err
                )
            except Exception as err:
                self.logger.warning(
                    "Device %s: Unexpected error during UPnP unsubscribe: %s",
                    self.name,
                    err,
                    exc_info=True,
                )

        if self._notify_server:
            try:
                await self._notify_server.async_stop_server()
                self._notify_server = None
                self.logger.info("Device %s: AiohttpNotifyServer stopped.", self.name)
            except Exception as err:
                self.logger.warning(
                    "Device %s: Error stopping AiohttpNotifyServer: %s",
                    self.name,
                    err,
                    exc_info=True,
                )

        if self._http_api:
            try:
                await self._http_api.async_close()
            except Exception as err:
                self.logger.warning(
                    "Device %s: Error closing HTTP API session: %s",
                    self.name,
                    err,
                    exc_info=True,
                )
            finally:
                self._http_api = None

        self._event_handler_started = False
        self._available = False

    def _format_time_for_sync(self) -> str:
        """Helper to format current time for TIMESYNC HTTP command."""
        import time

        return time.strftime("%Y%m%d%H%M%S")

    async def _async_polling_loop(self) -> None:
        """
        Background task to periodically poll the device's status for availability.
        If the device is configured for HTTP API, it will use DEVICE_STATUS command.
        """
        self.logger.debug(
            "Device %s: Starting availability polling loop with interval %s seconds.",
            self.name,
            self._polling_interval,
        )
        while True:
            try:
                await asyncio.sleep(self._polling_interval)
                loop = asyncio.get_running_loop()
                if self._last_upnp_event_ts is not None:
                    since_event = loop.time() - self._last_upnp_event_ts
                    if since_event < self._polling_interval:
                        self.logger.debug(
                            "Device %s: Skipping polling due to recent UPnP event (%.1fs ago).",
                            self.name,
                            since_event,
                        )
                        continue

                if not self._http_api:
                    self.logger.debug(
                        "Device %s: HTTP API not available for polling. Marking as unavailable.",
                        self.name,
                    )
                    if self._available:
                        self._available = False
                    continue

                await self._http_request(WiimHttpCommand.DEVICE_STATUS)

                if not self._available:
                    self.logger.info(
                        "Device %s: Polling successful, marking as available = %s.",
                        self.name,
                        self._available,
                    )
                    if self.general_event_callback:
                        self._available = True
                        self.general_event_callback(self)

            except WiimRequestException as e:
                if self._available:
                    self.logger.warning(
                        "Device %s: Polling failed (HTTP error: %s). Marking as unavailable and disconnecting.",
                        self.name,
                        e,
                    )

                    if self.general_event_callback:
                        self._available = False
                        self.general_event_callback(self)

                else:
                    self.logger.debug(
                        "Device %s: Polling failed again while already unavailable: %s",
                        self.name,
                        e,
                    )
            except asyncio.CancelledError:
                self.logger.debug("Polling loop for %s cancelled.", self.name)
                break
            except Exception as e:
                self.logger.warning(
                    "Device %s: Unexpected error in polling loop: %s",
                    self.name,
                    e,
                    exc_info=True,
                )
                if self._available:
                    self.logger.warning(
                        "Device %s: Unexpected error during polling. Marking as unavailable and disconnecting.",
                        self.name,
                    )

                    if self.general_event_callback:
                        self._available = False
                        self.general_event_callback(self)

    def _start_polling(self) -> None:
        """Ensure the polling task is running; if not, start it and attach restart callback."""
        if self._polling_task is None or self._polling_task.done():
            self.logger.debug(
                "Device %s: Starting availability polling task.", self.name
            )
            self._polling_task = asyncio.create_task(self._async_polling_loop())
            self._polling_task.add_done_callback(self._on_polling_done)

    def _on_polling_done(self, fut: asyncio.Task) -> None:
        """Called whenever the polling task finishes."""
        self.logger.info("Device %s: Restarting polling task.", self.name)

    async def async_stop_polling(self) -> None:
        """Clean up on unloading the integration."""
        if self._polling_task and not self._polling_task.done():
            self._polling_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._polling_task
