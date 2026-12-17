# test_wiim_device.py
import logging
from dataclasses import asdict
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from async_upnp_client.client import UpnpService
from async_upnp_client.event_handler import UpnpEventHandler
from async_upnp_client.exceptions import UpnpConnectionError

from wiim.consts import (
    UPNP_TIMEOUT_TIME,
    DeviceAttribute,
    InputMode,
    LoopMode,
    PlayerAttribute,
    PlayingStatus,
    WiimHttpCommand,
)
from wiim.controller import WiimController
from wiim.endpoint import WiimApiEndpoint
from wiim.exceptions import WiimDeviceException
from wiim.models import WiimGroupRole, WiimGroupSnapshot, WiimRepeatMode
from wiim.wiim_device import WiimDevice

# DIDL-Lite as delivered by both LastChange events and the GetInfoEx action.
_DIDL_LITE_TRACK = (
    '<?xml version="1.0"?>'
    '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/"'
    ' xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"'
    ' xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
    "<upnp:class>object.item.audioItem.musicTrack</upnp:class>"
    '<item id="0">'
    '<res protocolInfo="http-get:*:audio/mpeg:*" duration="00:05:19.000">'
    "Amazon Music</res>"
    "<dc:title>Man in the Mirror</dc:title>"
    "<dc:creator>Michael Jackson</dc:creator>"
    "<upnp:artist>Michael Jackson</upnp:artist>"
    "<upnp:album>&apos;80s Pop</upnp:album>"
    "<upnp:albumArtURI>https://example.com/art.jpg</upnp:albumArtURI>"
    "</item>"
    "</DIDL-Lite>"
)

# The track that follows _DIDL_LITE_TRACK, for tests that need a second,
# unambiguously later track.
_DIDL_LITE_NEXT_TRACK = (
    '<?xml version="1.0"?>'
    '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/"'
    ' xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"'
    ' xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
    "<upnp:class>object.item.audioItem.musicTrack</upnp:class>"
    '<item id="0">'
    "<dc:title>Smooth Criminal</dc:title>"
    "<dc:creator>Michael Jackson</dc:creator>"
    "<upnp:artist>Michael Jackson</upnp:artist>"
    "<upnp:album>Bad</upnp:album>"
    "<upnp:albumArtURI>https://example.com/next.jpg</upnp:albumArtURI>"
    "</item>"
    "</DIDL-Lite>"
)


def _logged_missing_item(caplog) -> bool:
    """Return True if the parser reported a missing DIDL item."""
    return any("No 'item' element" in r.getMessage() for r in caplog.records)


def _build_upnp_device(
    *,
    udn: str,
    name: str,
    model_name: str = "WiiM Pro",
    ip_address: str = "192.168.1.100",
):
    """Build a standalone mocked UPnP device for WiimDevice tests."""
    upnp_device = MagicMock()
    upnp_device.udn = udn
    upnp_device.friendly_name = name
    upnp_device.manufacturer = "Linkplay"
    upnp_device.model_name = model_name
    host = f"[{ip_address}]" if ":" in ip_address else ip_address
    upnp_device.device_url = f"http://{host}:49152/description.xml"

    def _build_service() -> MagicMock:
        service = MagicMock()
        service.has_action.return_value = True
        actions: dict[str, AsyncMock] = {}

        def action_selector(action_name: str):
            action = actions.get(action_name)
            if action is None:
                action = AsyncMock()
                actions[action_name] = action
            return action

        service.action.side_effect = action_selector
        return service

    services = {
        "urn:schemas-upnp-org:service:AVTransport:1": _build_service(),
        "urn:schemas-upnp-org:service:RenderingControl:1": _build_service(),
        "urn:wiimu-com:service:PlayQueue:1": _build_service(),
    }
    upnp_device.service.side_effect = lambda service_id: services.get(service_id)
    upnp_device.requester = MagicMock()
    return upnp_device


@patch("wiim.wiim_device.AiohttpNotifyServer", MagicMock())
@patch("wiim.wiim_device.UpnpEventHandler", MagicMock())
class TestWiimDevice:
    """Tests for the WiimDevice class."""

    @pytest.mark.asyncio
    async def test_initialization(self, mock_upnp_device, mock_session):
        """Test that the device initializes correctly from a UpnpDevice object."""
        device = WiimDevice(mock_upnp_device, mock_session)

        assert device.name == "WiiM Test Device"
        assert device.udn == "uuid:12345678-1234-1234-1234-1234567890ab"
        assert device.model_name == "WiiM Pro"
        assert device.ip_address == "192.168.1.100"
        assert device.playing_status == PlayingStatus.STOPPED

    @pytest.mark.asyncio
    async def test_async_update_http_status_parses_data_correctly(
        self, mock_upnp_device, mock_session
    ):
        """Test that device state is correctly updated from HTTP API responses."""
        device = WiimDevice(mock_upnp_device, mock_session)
        http_api = AsyncMock(spec=WiimApiEndpoint)
        device._http_api = http_api

        # Mock responses from the device's HTTP API
        device_status_response = {
            DeviceAttribute.DEVICE_NAME: "Living Room Speaker",
            DeviceAttribute.FIRMWARE: "1.2.3",
            DeviceAttribute.PROJECT: "WiiM_Pro_with_gc4a",
        }
        player_status_response = {
            PlayerAttribute.VOLUME: "50",
            PlayerAttribute.MUTED: "0",
            PlayerAttribute.PLAYING_STATUS: "play",
            PlayerAttribute.TITLE: "Test Song",
            PlayerAttribute.ARTIST: "Test Artist",
            PlayerAttribute.ALBUM: "Test Album",
            PlayerAttribute.PLAYBACK_MODE: "40",  # line-in
        }
        http_api.json_request.side_effect = [
            device_status_response,
            player_status_response,
        ]

        await device.async_update_http_status()

        assert device.name == "Living Room Speaker"
        assert device.firmware_version == "1.2.3"
        assert device.model_name == "WiiM Pro"
        assert device.volume == 50
        assert not device.is_muted
        assert device.playing_status == PlayingStatus.PLAYING
        assert device.play_mode == InputMode.LINE_IN.display_name
        assert device.local_input_mode == InputMode.LINE_IN.display_name
        assert device._player_properties[PlayerAttribute.TITLE] == "Test Song"

    @pytest.mark.asyncio
    async def test_upnp_actions_are_called_correctly(
        self, mock_upnp_device, mock_session
    ):
        """Test that high-level methods call the correct underlying UPnP actions."""
        device = WiimDevice(mock_upnp_device, mock_session)

        device.av_transport = mock_upnp_device.service(
            "urn:schemas-upnp-org:service:AVTransport:1"
        )
        device.rendering_control = mock_upnp_device.service(
            "urn:schemas-upnp-org:service:RenderingControl:1"
        )

        # Test Play
        await device.async_play()
        device.av_transport.action("Play").async_call.assert_called_with(
            InstanceID=0, Speed="1"
        )

        # Test Pause
        await device.async_pause()
        device.av_transport.action("Pause").async_call.assert_called_with(InstanceID=0)

        # Test Mute
        await device.async_set_mute(True)
        device.rendering_control.action("SetMute").async_call.assert_called_with(
            InstanceID=0, Channel="Master", DesiredMute=True
        )

        # Test Seek
        await device.async_seek(125)  # 2 minutes and 5 seconds
        device.av_transport.action("Seek").async_call.assert_called_with(
            InstanceID=0, Unit="REL_TIME", Target="00:02:05"
        )

    @pytest.mark.asyncio
    async def test_http_actions_are_called_correctly(
        self, mock_upnp_device, mock_session
    ):
        """Test that high-level methods call the correct underlying HTTP commands."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._http_api = AsyncMock(spec=WiimApiEndpoint)
        # Mock the internal helper that makes the actual request
        device._http_command_ok = AsyncMock()

        await device.async_set_play_mode("Line In")
        device._http_command_ok.assert_called_with(
            WiimHttpCommand.SWITCH_MODE, "line-in"
        )
        await device.async_set_volume(75)
        device._http_command_ok.assert_called_with(WiimHttpCommand.SET_VOLUME, "75")

    @pytest.mark.parametrize(
        ("device_ip", "local_host", "expected_source_ip"),
        [
            pytest.param("192.168.1.100", None, "0.0.0.0", id="ipv4"),
            pytest.param("2001:db8::5", None, "::", id="ipv6"),
            pytest.param("wiim.local", None, "0.0.0.0", id="hostname"),
            pytest.param(
                "192.168.1.106",
                "192.168.1.71",
                "192.168.1.71",
                id="configured-local-host",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_event_listener_source_matches_device_family(
        self,
        mock_session,
        device_ip,
        local_host,
        expected_source_ip,
    ):
        """Test the notify server binds an address family the device can reach."""
        upnp_device = _build_upnp_device(
            udn="uuid:test", name="WiiM", ip_address=device_ip
        )
        device = WiimDevice(upnp_device, mock_session, local_host=local_host)

        with patch("wiim.wiim_device.AiohttpNotifyServer") as notify_server:
            notify_server.return_value.async_start_server = AsyncMock()
            await device.async_init_services_and_subscribe()

        assert notify_server.call_args.kwargs["source"] == (
            expected_source_ip,
            0,
        )

    def test_parse_duration(self, mock_upnp_device, mock_session):
        """Test the parsing of various duration string formats."""
        device = WiimDevice(mock_upnp_device, mock_session)
        assert device.parse_duration("01:23:45") == 5025
        assert device.parse_duration("00:02:30.123") == 150
        assert device.parse_duration(None) == 0
        assert device.parse_duration("NOT_IMPLEMENTED") == 0

    def test_supported_modes_from_model(self, mock_upnp_device, mock_session):
        """Test supported input/output modes are derived by the SDK."""
        device = WiimDevice(mock_upnp_device, mock_session)

        assert InputMode.LINE_IN.display_name in device.supported_input_modes  # type: ignore[attr-defined]
        assert "Optical Out" in device.supported_output_modes

    def test_current_media_uses_normalized_metadata(
        self, mock_upnp_device, mock_session
    ):
        """Test current media metadata is exposed through a typed helper."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._current_track_info = {
            "title": "Test Song",
            "artist": "Test Artist",
            "album": "Test Album",
            "uri": "https://example.com/song.mp3",
            "albumArtURI": "https://example.com/art.jpg",
        }
        device._current_track_duration = 210
        device._current_position = 15

        media = device.current_media

        assert media is not None
        assert media.title == "Test Song"
        assert media.artist == "Test Artist"
        assert media.album == "Test Album"
        assert media.uri == "https://example.com/song.mp3"
        assert media.image_url == "https://example.com/art.jpg"
        assert media.duration == 210
        assert media.position == 15
        assert device.album_art_uri == "https://example.com/art.jpg"

    def test_as_diagnostics_returns_stable_device_snapshot(
        self, mock_upnp_device, mock_session
    ):
        """Test diagnostics expose safe runtime data without session objects."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._http_api = AsyncMock(spec=WiimApiEndpoint)
        device._device_info_properties[DeviceAttribute.FIRMWARE] = "4.8.123456"
        device.volume = 35
        device.is_muted = True
        device._event_handler_started = True
        device._supported_model_name = MagicMock(return_value="WiiM Pro")
        mock_upnp_device.available = True

        diagnostics = device.as_diagnostics()

        assert diagnostics.name == "WiiM Test Device"
        assert diagnostics.udn == "uuid:12345678-1234-1234-1234-1234567890ab"
        assert diagnostics.model_name == "WiiM Pro"
        assert diagnostics.manufacturer == "Linkplay"
        assert diagnostics.firmware_version == "4.8.123456"
        assert diagnostics.available is True
        assert diagnostics.supports_http_api is True
        assert diagnostics.event_subscriptions_active is True
        assert diagnostics.input_modes
        assert diagnostics.output_modes
        assert diagnostics.volume == 35
        assert diagnostics.muted is True
        assert "session" not in asdict(diagnostics)

    def test_loop_state_helpers(self, mock_upnp_device, mock_session):
        """Test normalized loop mode helpers."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._loop_mode = LoopMode.SHUFFLE_ENABLE_REPEAT_ONE

        assert device.loop_state.repeat == WiimRepeatMode.ONE
        assert device.loop_state.shuffle is True
        assert (
            WiimDevice.build_loop_mode(WiimRepeatMode.ALL, shuffle=False)
            == LoopMode.SHUFFLE_DISABLE_REPEAT_ALL
        )

    @pytest.mark.asyncio
    async def test_async_get_transport_capabilities(
        self, mock_upnp_device, mock_session
    ):
        """Test MEDIA_INFO is normalized into SDK transport capabilities."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._http_api = AsyncMock(spec=WiimApiEndpoint)
        device.async_set_AVT_cmd = AsyncMock(
            return_value={
                "PlayMedium": "SONGLIST-NETWORK",
                "TrackSource": "Pandora2",
            }
        )

        capabilities = await device.async_get_transport_capabilities()

        assert capabilities.can_next is True
        assert capabilities.can_previous is False
        assert capabilities.can_repeat is True
        assert capabilities.can_shuffle is True
        assert capabilities.track_source == "Pandora2"

    def test_event_metadata_populates_track_info(self, mock_upnp_device, mock_session):
        """Test AVTransport event metadata still populates track info."""
        device = WiimDevice(mock_upnp_device, mock_session)

        device._update_state_from_av_transport_event_data(
            {"CurrentTrackMetaData": _DIDL_LITE_TRACK}
        )

        assert device._current_track_info["title"] == "Man in the Mirror"
        assert device._current_track_info["artist"] == "Michael Jackson"
        assert device._current_track_info["album"] == "'80s Pop"
        assert (
            device._current_track_info["albumArtURI"] == "https://example.com/art.jpg"
        )

    @pytest.mark.asyncio
    async def test_polled_media_info_populates_track_info(
        self, mock_upnp_device, mock_session
    ):
        """Test GetInfoEx TrackMetaData populates track info without eventing."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._http_api = AsyncMock(spec=WiimApiEndpoint)
        device.async_set_AVT_cmd = AsyncMock(
            return_value={
                "PlayMedium": "SONGLIST-NETWORK",
                "TrackSource": "Pandora2",
                "TrackMetaData": _DIDL_LITE_TRACK,
            }
        )

        await device.async_get_transport_capabilities()

        media = device.current_media
        assert media is not None
        assert media.title == "Man in the Mirror"
        assert media.artist == "Michael Jackson"
        assert media.image_url == "https://example.com/art.jpg"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "track_metadata",
        [
            None,
            "",
            (
                '<?xml version="1.0"?><DIDL-Lite '
                'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"></DIDL-Lite>'
            ),
            "not xml and not json",
        ],
        ids=["absent", "empty", "no-item", "unparseable"],
    )
    async def test_polled_media_info_never_clobbers_event_metadata(
        self, mock_upnp_device, mock_session, track_metadata
    ):
        """Test an empty polled payload cannot erase event-sourced metadata."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._http_api = AsyncMock(spec=WiimApiEndpoint)
        device._update_state_from_av_transport_event_data(
            {"CurrentTrackMetaData": _DIDL_LITE_TRACK}
        )
        before = dict(device._current_track_info)

        device.async_set_AVT_cmd = AsyncMock(
            return_value={
                "PlayMedium": "SONGLIST-NETWORK",
                "TrackSource": "Pandora2",
                "TrackMetaData": track_metadata,
            }
        )
        await device.async_get_transport_capabilities()

        assert device._current_track_info == before

    @pytest.mark.asyncio
    async def test_polled_media_info_yields_to_event_arriving_mid_request(
        self, mock_upnp_device, mock_session
    ):
        """Test an event during the request wins over the older polled reply."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._http_api = AsyncMock(spec=WiimApiEndpoint)
        device._update_state_from_av_transport_event_data(
            {"CurrentTrackMetaData": _DIDL_LITE_TRACK}
        )

        async def _reply_after_track_change(*args, **kwargs):
            # The event handler is synchronous, so it lands while this request
            # is outstanding; the reply still describes the earlier track.
            device._update_state_from_av_transport_event_data(
                {"CurrentTrackMetaData": _DIDL_LITE_NEXT_TRACK}
            )
            return {
                "PlayMedium": "SONGLIST-NETWORK",
                "TrackSource": "Pandora2",
                "TrackMetaData": _DIDL_LITE_TRACK,
            }

        device.async_set_AVT_cmd = AsyncMock(side_effect=_reply_after_track_change)
        await device.async_get_transport_capabilities()

        assert device._current_track_info["title"] == "Smooth Criminal"
        assert (
            device._current_track_info["albumArtURI"] == "https://example.com/next.jpg"
        )

    @pytest.mark.asyncio
    async def test_polled_media_info_applies_when_no_event_intervenes(
        self, mock_upnp_device, mock_session
    ):
        """Test the identity guard still lets an uncontested poll through."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device._http_api = AsyncMock(spec=WiimApiEndpoint)
        device._update_state_from_av_transport_event_data(
            {"CurrentTrackMetaData": _DIDL_LITE_TRACK}
        )

        # The track advanced with no event to report it, so the polled reply is
        # the newer of the two.
        device.async_set_AVT_cmd = AsyncMock(
            return_value={
                "PlayMedium": "SONGLIST-NETWORK",
                "TrackSource": "Pandora2",
                "TrackMetaData": _DIDL_LITE_NEXT_TRACK,
                "TrackURI": "https://example.com/next.mp3",
                "TrackDuration": "00:04:52",
            }
        )
        await device.async_get_transport_capabilities()

        media = device.current_media
        assert media is not None
        assert media.title == "Smooth Criminal"
        assert media.image_url == "https://example.com/next.jpg"
        assert media.uri == "https://example.com/next.mp3"
        assert media.duration == 292

    @pytest.mark.parametrize(
        ("payload", "expected_art"),
        [
            pytest.param(
                (
                    '<?xml version="1.0"?>'
                    '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/"'
                    ' xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"'
                    ' xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
                    '<item id="0">'
                    "<dc:title>Song</dc:title>"
                    "<upnp:albumArtURI>https://example.com/art.jpg?a=1&amp;b=2"
                    "</upnp:albumArtURI>"
                    "</item></DIDL-Lite>"
                ),
                "https://example.com/art.jpg?a=1&b=2",
                id="decoded-with-ampersand",
            ),
            pytest.param(
                (
                    "&lt;DIDL-Lite xmlns:dc=&quot;http://purl.org/dc/elements/1.1/&quot;"
                    " xmlns:upnp=&quot;urn:schemas-upnp-org:metadata-1-0/upnp/&quot;"
                    " xmlns=&quot;urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/&quot;&gt;"
                    "&lt;item id=&quot;0&quot;&gt;"
                    "&lt;dc:title&gt;Song&lt;/dc:title&gt;"
                    "&lt;upnp:albumArtURI&gt;https://example.com/art.jpg"
                    "&lt;/upnp:albumArtURI&gt;"
                    "&lt;/item&gt;&lt;/DIDL-Lite&gt;"
                ),
                "https://example.com/art.jpg",
                id="escaped-event-payload",
            ),
        ],
    )
    def test_parse_track_metadata_escaping_variants(
        self, mock_upnp_device, mock_session, payload, expected_art
    ):
        """Test decoded payloads keep entities intact and escaped ones parse."""
        device = WiimDevice(mock_upnp_device, mock_session)

        parsed = device._parse_track_metadata(payload, "TrackMetaData")

        assert parsed["title"] == "Song"
        assert parsed["albumArtURI"] == expected_art

    def test_parse_track_metadata_reads_item_without_child_elements(
        self, mock_upnp_device, mock_session, caplog
    ):
        """Test a DIDL item carrying only attributes is not read as missing."""
        device = WiimDevice(mock_upnp_device, mock_session)
        header = (
            '<?xml version="1.0"?>'
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        )

        with caplog.at_level(logging.WARNING, logger="wiim.sdk"):
            present = device._parse_track_metadata(
                f'{header}<item id="0"/></DIDL-Lite>', "CurrentTrackMetaData"
            )
            warned_on_present = _logged_missing_item(caplog)
            caplog.clear()
            absent = device._parse_track_metadata(
                f"{header}</DIDL-Lite>", "CurrentTrackMetaData"
            )
            warned_on_absent = _logged_missing_item(caplog)

        # An item that is present but carries no children reads as empty fields;
        # only a genuinely absent item leaves them unset.
        assert present["title"] == ""
        assert present["uri"] == ""
        assert absent["title"] is None
        assert absent["uri"] is None
        assert present != absent
        assert not warned_on_present
        assert warned_on_absent

    @pytest.mark.asyncio
    async def test_async_get_presets(self, mock_upnp_device, mock_session):
        """Test presets are normalized for browse consumers."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device.async_get_favorites = AsyncMock(
            return_value=[
                {"uri": "1", "name": "Preset Name_#~meta", "image_url": "art.jpg"},
                {"uri": "x", "name": "Ignored"},
            ]
        )

        presets = await device.async_get_presets()

        assert len(presets) == 1
        assert presets[0].preset_id == 1
        assert presets[0].title == "Preset Name"
        assert presets[0].image_url == "art.jpg"

    @pytest.mark.asyncio
    async def test_async_get_queue_snapshot(self, mock_upnp_device, mock_session):
        """Test queue browse data is normalized for browse consumers."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device.async_get_queue_items = AsyncMock(
            return_value=[
                {"SourceName": "Pandora2 Station"},
                {"uri": "1", "name": "Track One", "image_url": "art1.jpg"},
                {"uri": "2", "name": "Track Two"},
            ]
        )
        device.async_set_AVT_cmd = AsyncMock(
            return_value={
                "PlayMedium": "SONGLIST-NETWORK",
                "TrackSource": "Pandora2",
            }
        )

        snapshot = await device.async_get_queue_snapshot()

        assert snapshot.is_active is True
        assert snapshot.source_name == "Pandora2 Station"
        assert len(snapshot.items) == 2
        assert snapshot.items[0].queue_index == 1
        assert snapshot.items[0].title == "Track One"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "method_name", ["async_get_presets", "async_get_queue_snapshot"]
    )
    async def test_browse_methods_propagate_device_errors(
        self, mock_upnp_device, mock_session, method_name
    ):
        """Test browse methods propagate device communication errors."""
        device = WiimDevice(mock_upnp_device, mock_session)
        device.play_queue_service = MagicMock()
        device._invoke_upnp_action = AsyncMock(
            side_effect=WiimDeviceException("request failed")
        )

        with pytest.raises(WiimDeviceException, match="request failed"):
            await getattr(device, method_name)()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ungrouped_role", [WiimGroupRole.STANDALONE, WiimGroupRole.LEADER]
    )
    async def test_follower_reads_grouped_state_from_leader(
        self, mock_session, ungrouped_role
    ):
        """Test grouped follower reads transparently resolve through the leader."""
        leader = WiimDevice(
            _build_upnp_device(
                udn="uuid:leader-1234",
                name="Leader WiiM Device",
                model_name="WiiM Pro",
                ip_address="192.168.1.101",
            ),
            mock_session,
        )
        follower = WiimDevice(
            _build_upnp_device(
                udn="uuid:follower-5678",
                name="Follower WiiM Device",
                model_name="Unknown Follower",
                ip_address="192.168.1.102",
            ),
            mock_session,
        )
        controller = MagicMock()
        controller.get_group_snapshot.side_effect = lambda udn: (
            WiimGroupSnapshot(
                role=WiimGroupRole.FOLLOWER,
                leader_udn=leader.udn,
                member_udns=(leader.udn, follower.udn),
            )
            if udn == follower.udn
            else WiimGroupSnapshot(
                role=WiimGroupRole.STANDALONE,
                leader_udn=leader.udn,
                member_udns=(leader.udn,),
            )
        )
        controller.get_device.side_effect = lambda udn: (
            leader if udn == leader.udn else follower
        )
        leader.attach_controller(controller)
        follower.attach_controller(controller)

        leader._playing_status = PlayingStatus.PLAYING
        leader._play_mode = "Spotify"
        follower._play_mode = "Network"
        leader._output_mode = "speaker"
        leader._loop_mode = LoopMode.SHUFFLE_ENABLE_REPEAT_ONE
        leader._current_track_info = {
            "title": "Leader Song",
            "artist": "Leader Artist",
            "album": "Leader Album",
            "uri": "https://example.com/leader.mp3",
        }
        leader._current_track_duration = 215
        leader._current_position = 42
        leader._supported_model_name = MagicMock(return_value="WiiM Pro")
        follower._supported_model_name = MagicMock(return_value=None)
        leader._http_api = AsyncMock(spec=WiimApiEndpoint)
        follower._http_api = None
        leader.async_set_AVT_cmd = AsyncMock(
            return_value={
                "PlayMedium": "SONGLIST-NETWORK",
                "TrackSource": "Pandora2",
            }
        )
        follower.async_set_AVT_cmd = AsyncMock()

        assert follower.playing_status == PlayingStatus.PLAYING
        assert follower.play_mode == "Spotify"
        assert follower.local_input_mode == "Network"
        follower._play_mode = "Bluetooth"
        assert follower.local_input_mode == "Network"
        assert follower._play_mode == "Bluetooth"
        assert follower.play_mode == "Spotify"
        assert follower.output_mode is None
        assert follower.loop_state.repeat == WiimRepeatMode.ONE
        assert follower.loop_state.shuffle is True
        assert follower.current_media is not None
        assert follower.current_media.title == "Leader Song"
        assert follower.current_media.album == "Leader Album"
        assert follower.current_media.duration == 215
        assert follower.current_media.position == 42
        assert follower.supported_input_modes == ()
        assert follower.supported_input_modes != leader.supported_input_modes
        assert follower.supports_http_api is True

        capabilities = await follower.async_get_transport_capabilities()

        assert capabilities.can_previous is False
        assert capabilities.can_repeat is True
        follower.async_set_AVT_cmd.assert_not_called()
        leader.async_set_AVT_cmd.assert_awaited_once()

        controller.get_group_snapshot.side_effect = None
        controller.get_group_snapshot.return_value = WiimGroupSnapshot(
            role=ungrouped_role,
            leader_udn=follower.udn,
            member_udns=(follower.udn,),
        )
        assert follower.local_input_mode == "Bluetooth"

    @pytest.mark.asyncio
    async def test_follower_forwards_playback_but_keeps_device_settings_local(
        self, mock_session
    ):
        """Keep input, volume, and mute local while routing playback to the leader."""
        leader = WiimDevice(
            _build_upnp_device(
                udn="uuid:leader-1234",
                name="Leader WiiM Device",
                ip_address="192.168.1.101",
            ),
            mock_session,
        )
        follower = WiimDevice(
            _build_upnp_device(
                udn="uuid:follower-5678",
                name="Follower WiiM Device",
                ip_address="192.168.1.102",
            ),
            mock_session,
        )
        controller = MagicMock()
        controller.get_group_snapshot.side_effect = lambda udn: (
            WiimGroupSnapshot(
                role=WiimGroupRole.FOLLOWER,
                leader_udn=leader.udn,
                member_udns=(leader.udn, follower.udn),
            )
            if udn == follower.udn
            else WiimGroupSnapshot(
                role=WiimGroupRole.STANDALONE,
                leader_udn=leader.udn,
                member_udns=(leader.udn,),
            )
        )
        controller.get_device.side_effect = lambda udn: (
            leader if udn == leader.udn else follower
        )
        leader.attach_controller(controller)
        follower.attach_controller(controller)
        leader._http_api = AsyncMock(spec=WiimApiEndpoint)
        follower._http_api = AsyncMock(spec=WiimApiEndpoint)
        leader._invoke_upnp_action = AsyncMock(return_value={})
        follower._invoke_upnp_action = AsyncMock(return_value={})
        leader._http_command_ok = AsyncMock(return_value={})
        follower._http_command_ok = AsyncMock(return_value={})

        follower.async_play = AsyncMock(wraps=follower.async_play)
        leader.async_play = AsyncMock(wraps=leader.async_play)
        follower.async_seek = AsyncMock(wraps=follower.async_seek)
        leader.async_seek = AsyncMock(wraps=leader.async_seek)
        follower.async_set_play_mode = AsyncMock(wraps=follower.async_set_play_mode)
        leader.async_set_play_mode = AsyncMock(wraps=leader.async_set_play_mode)
        follower.async_set_loop_mode = AsyncMock(wraps=follower.async_set_loop_mode)
        leader.async_set_loop_mode = AsyncMock(wraps=leader.async_set_loop_mode)
        follower.async_set_volume = AsyncMock(wraps=follower.async_set_volume)
        leader.async_set_volume = AsyncMock(wraps=leader.async_set_volume)
        follower.async_set_mute = AsyncMock(wraps=follower.async_set_mute)
        leader.async_set_mute = AsyncMock(wraps=leader.async_set_mute)
        repeat_all_shuffle = follower.build_loop_mode(WiimRepeatMode.ALL, True)

        await follower.async_play()
        await follower.async_seek(90)
        await follower.async_set_play_mode("Line In")
        await follower.async_set_loop_mode(repeat_all_shuffle)
        await follower.async_set_volume(35)
        await follower.async_set_mute(True)

        follower.async_play.assert_awaited_once()
        leader.async_play.assert_awaited_once()
        follower.async_seek.assert_awaited_once_with(90)
        leader.async_seek.assert_awaited_once_with(90)
        follower.async_set_play_mode.assert_awaited_once_with("Line In")
        leader.async_set_play_mode.assert_not_awaited()
        assert follower.local_input_mode == "Network"
        assert follower._play_mode == "Line In"
        follower.async_set_loop_mode.assert_awaited_once_with(repeat_all_shuffle)
        leader.async_set_loop_mode.assert_awaited_once_with(repeat_all_shuffle)
        follower.async_set_volume.assert_awaited_once_with(35)
        follower.async_set_mute.assert_awaited_once_with(True)
        follower._http_command_ok.assert_has_awaits(
            [
                call(WiimHttpCommand.SWITCH_MODE, "line-in"),
                call(WiimHttpCommand.SET_VOLUME, "35"),
            ]
        )
        leader.async_set_volume.assert_not_awaited()
        leader.async_set_mute.assert_not_awaited()

    def test_slave_removed_event_for_unmanaged_device(self, mock_session):
        """Test a slave removal updates the group when the slave is not managed."""
        leader = WiimDevice(
            _build_upnp_device(
                udn="uuid:FF98F09C-CA7D-8C38-1961-D612FF98F09C",
                name="Leader WiiM Device",
            ),
            mock_session,
        )
        controller = WiimController(mock_session)
        controller._devices[leader.udn] = leader
        leader.attach_controller(controller)

        def slave_event(action: str) -> str:
            return (
                '<Event xmlns="urn:schemas-upnp-org:metadata-1-0/RCS/">'
                '<InstanceID val="0">'
                f'<Slave action="{action}" val="FF97F0025A13544A410BC876"/>'
                "</InstanceID></Event>"
            )

        leader._async_process_rendering_control_event(slave_event("add"))
        assert controller.get_group_snapshot(leader.udn).role == WiimGroupRole.LEADER

        leader.general_event_callback = MagicMock()
        leader._async_process_rendering_control_event(slave_event("rm"))
        assert controller.get_group_snapshot(leader.udn) == WiimGroupSnapshot(
            role=WiimGroupRole.STANDALONE,
            leader_udn=leader.udn,
            member_udns=(leader.udn,),
        )
        leader.general_event_callback.assert_called_once_with(leader)


def _device_with_subscribed_services(*subscribed: str) -> WiimDevice:
    """
    Build a device whose real event handler holds SIDs for the named services only.

    The event handler is the real one, so its SID bookkeeping (and the plain KeyError
    it raises for a service it does not know) is exercised, with only its HTTP stubbed.
    """
    upnp_device = MagicMock()
    upnp_device.friendly_name = "WiiM Woonkamer"
    upnp_device.udn = "uuid:test-wiim-renewal"
    upnp_device.device_url = "http://192.168.1.139:49152/description.xml"
    device = WiimDevice(upnp_device=upnp_device, session=MagicMock())
    device.av_transport = MagicMock(spec=UpnpService, name="AVTransport")
    device.rendering_control = MagicMock(spec=UpnpService, name="RenderingControl")
    device.play_queue_service = MagicMock(spec=UpnpService, name="PlayQueue")

    notify_server = MagicMock()
    notify_server.callback_url = "http://192.168.1.10:8000/notify"
    handler = UpnpEventHandler(notify_server, MagicMock())
    handler._subscriptions = {
        f"uuid:sid-{name}": getattr(device, name) for name in subscribed
    }
    handler.async_subscribe = AsyncMock()
    handler._async_do_resubscribe = AsyncMock(
        return_value=("uuid:sid", timedelta(seconds=UPNP_TIMEOUT_TIME))
    )
    device._event_handler = handler
    device._event_handler_started = True
    device._notify_server = MagicMock()
    device._notify_server.async_stop_server = AsyncMock()
    device._available = True
    return device


class TestSubscriptionRenewal:
    """A renewal must survive a dropped SID and always leave the next one armed."""

    @pytest.mark.asyncio
    async def test_dropped_sid_subscribes_afresh(self):
        """A service whose SID was dropped must be subscribed, not resubscribed."""
        device = _device_with_subscribed_services(
            "rendering_control", "play_queue_service"
        )

        assert await device._renew_subscriptions() is True

        device._event_handler.async_subscribe.assert_awaited_once_with(
            device.av_transport, timeout=timedelta(seconds=UPNP_TIMEOUT_TIME)
        )
        assert device._event_handler._async_do_resubscribe.await_count == 2

    @pytest.mark.asyncio
    async def test_dropped_sid_keeps_renewal_armed(self):
        """
        Losing every SID must not kill the renewal timer.

        A KeyError escaping the renewal left the timer unarmed, so the device
        silently stopped reporting state until something else reinitialised it.
        """
        device = _device_with_subscribed_services()
        device._schedule_subscription_renewal = MagicMock()

        assert await device._renew_subscriptions() is True

        device._schedule_subscription_renewal.assert_called_once_with(UPNP_TIMEOUT_TIME)
        assert device._available is True
        assert device._event_handler_started is True

    @pytest.mark.asyncio
    async def test_renewal_armed_once_per_run(self):
        """A fully successful renewal arms one timer, not one per service."""
        device = _device_with_subscribed_services(
            "av_transport", "rendering_control", "play_queue_service"
        )
        device._schedule_subscription_renewal = MagicMock()

        assert await device._renew_subscriptions() is True

        device._schedule_subscription_renewal.assert_called_once_with(UPNP_TIMEOUT_TIME)

    @pytest.mark.asyncio
    async def test_unreachable_device_still_fails(self):
        """An offline device must still fail the renewal and tear the handler down."""
        device = _device_with_subscribed_services(
            "av_transport", "rendering_control", "play_queue_service"
        )
        device._event_handler._async_do_resubscribe = AsyncMock(
            side_effect=UpnpConnectionError("device offline")
        )

        assert await device._renew_subscriptions() is False
        assert device._available is False
        assert device._event_handler_started is False


@pytest.mark.parametrize(
    ("handler", "service_name"),
    [
        ("_internal_handle_av_transport_event", "AVTransport"),
        ("_internal_handle_rendering_control_event", "RenderingControl"),
        ("_internal_handle_play_queue_event", "PlayQueue"),
    ],
)
def test_lastchange_parse_error_is_logged(caplog, handler, service_name):
    """A LastChange that fails to parse is logged with the device and service."""
    device = _device_with_subscribed_services()
    variable = MagicMock()
    variable.name = "LastChange"
    variable.value = "<Event/>"

    with (
        patch(
            "wiim.wiim_device.parse_last_change_event",
            side_effect=ValueError("bad event"),
        ),
        caplog.at_level(logging.ERROR),
        pytest.raises(ValueError, match="bad event"),
    ):
        getattr(device, handler)(MagicMock(), [variable])

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
    ]
    expected = (
        f"Device WiiM Woonkamer: Error parsing {service_name} LastChange event:"
        " bad event. Data: <Event/>"
    )
    assert messages == [expected]
