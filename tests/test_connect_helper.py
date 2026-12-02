#!/usr/bin/env python3
"""Focused tests for Spotify Connect receiver authorization."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock


SOURCE_ROOT = Path(__file__).resolve().parents[1]
HELPER_PATH = SOURCE_ROOT / "scripts" / "spotify-connect-device.py"
SPEC = importlib.util.spec_from_file_location("spotify_connect_device", HELPER_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("could not load Spotify Connect helper")
helper = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = helper
SPEC.loader.exec_module(helper)


class FakeResponse:
    def __init__(self, payload: dict[str, str], status: int = 200) -> None:
        self.payload = json.dumps(payload).encode("utf-8")
        self.status = status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return self.payload


class ConnectHelperTests(unittest.TestCase):
    def test_access_token_exchange_uses_receiver_identity(self) -> None:
        captured: list[object] = []

        def fake_urlopen(request: object, timeout: int) -> FakeResponse:
            captured.extend([request, timeout])
            return FakeResponse({"accessToken": "receiver-access-token-value-1234567890"})

        desktop_token = "desktop-access-token-value-1234567890"
        receiver = {
            "id": "0123456789abcdef0123456789abcdef01234567",
            "clientId": "76642c7bcc9c466bb99a44ce206edbbe",
        }
        with mock.patch.object(helper.spotify_http, "open", side_effect=fake_urlopen):
            result = helper.exchange_access_token(desktop_token, receiver)

        self.assertEqual(result, "receiver-access-token-value-1234567890")
        request = captured[0]
        fields = json.loads(request.data.decode("utf-8"))
        self.assertEqual(fields, {
            "clientId": receiver["clientId"],
            "deviceId": receiver["id"],
        })
        self.assertEqual(request.get_header("Authorization"), f"Bearer {desktop_token}")
        self.assertNotIn(desktop_token, request.full_url)
        self.assertEqual(captured[1], 10)

    def test_sonos_token_exchange_uses_receiver_audience(self) -> None:
        captured: list[object] = []

        def fake_urlopen(request: object, timeout: int) -> FakeResponse:
            captured.extend([request, timeout])
            return FakeResponse({"access_token": "receiver-code-value-1234567890"})

        desktop_token = "desktop-access-token-value-1234567890"
        with mock.patch.object(helper.spotify_http, "open", side_effect=fake_urlopen):
            result = helper.exchange_authorization_code(desktop_token, {
                "brand": "Sonos",
                "clientId": "ignored-for-sonos",
            })

        self.assertEqual(result, "receiver-code-value-1234567890")
        request = captured[0]
        fields = urllib.parse.parse_qs(request.data.decode("utf-8"))
        self.assertEqual(fields["audience"], [helper.SONOS_CLIENT_ID])
        self.assertEqual(fields["client_id"], [helper.SPOTIFY_DESKTOP_CLIENT_ID])
        self.assertEqual(fields["scope"], ["streaming"])
        self.assertEqual(fields["subject_token"], [desktop_token])
        self.assertNotIn(desktop_token, request.full_url)
        self.assertEqual(captured[1], 10)

    def test_invalid_exchange_token_is_rejected_before_network(self) -> None:
        with mock.patch.object(helper.spotify_http, "open") as urlopen:
            with self.assertRaises(helper.ConnectError):
                helper.exchange_authorization_code("too short", {
                    "brand": "Sonos",
                    "clientId": helper.SONOS_CLIENT_ID,
                })
        urlopen.assert_not_called()


    def test_activation_posts_only_the_receiver_credential(self) -> None:
        account_token = "desktop-access-token-value-1234567890"
        receiver_credential = "receiver-credential-value-1234567890"
        for token_type, exchange_name in [
            ("accesstoken", "exchange_access_token"),
            ("authorization_code", "exchange_authorization_code"),
        ]:
            with self.subTest(token_type=token_type):
                receiver = {
                    "id": "0123456789abcdef0123456789abcdef01234567",
                    "address": "192.168.1.20",
                    "port": 5389,
                    "cpath": "/zc",
                    "serviceVersion": "1.0",
                    "tokenType": token_type,
                }
                with mock.patch.object(helper, "find_receiver", return_value=receiver), \
                        mock.patch.object(helper, exchange_name, return_value=receiver_credential) as exchange, \
                        mock.patch.object(helper, "request_json", return_value={"status": 101}) as request:
                    result = helper.activate_receiver(receiver["id"], account_token, "canonical-user")

                self.assertEqual(result, {"id": receiver["id"], "status": "activated"})
                exchange.assert_called_once_with(account_token, receiver)
                request.assert_called_once()
                fields = request.call_args.args[-1]
                self.assertEqual(fields["blob"], receiver_credential)
                self.assertEqual(fields["tokenType"], token_type)
                self.assertEqual(fields["loginId"], "canonical-user")
                self.assertNotIn(account_token, json.dumps(fields))

    def test_activation_stops_before_post_on_exchange_failure_or_legacy_receiver(self) -> None:
        account_token = "desktop-access-token-value-1234567890"
        device_id = "0123456789abcdef0123456789abcdef01234567"
        for token_type in ("accesstoken", "default"):
            with self.subTest(token_type=token_type):
                receiver = {"id": device_id, "tokenType": token_type}
                with mock.patch.object(helper, "find_receiver", return_value=receiver), \
                        mock.patch.object(helper, "exchange_access_token",
                                          side_effect=helper.ConnectError("exchange failed")), \
                        mock.patch.object(helper, "request_json") as request:
                    with self.assertRaises(helper.ConnectError):
                        helper.activate_receiver(device_id, account_token, "canonical-user")
                request.assert_not_called()

    def test_access_token_exchange_rejects_the_original_bearer(self) -> None:
        account_token = "desktop-access-token-value-1234567890"
        receiver = {
            "id": "0123456789abcdef0123456789abcdef01234567",
            "clientId": "76642c7bcc9c466bb99a44ce206edbbe",
        }
        with mock.patch.object(helper.spotify_http, "open",
                               return_value=FakeResponse({"accessToken": account_token})):
            with self.assertRaises(helper.ConnectError):
                helper.exchange_access_token(account_token, receiver)

    def test_sonos_local_volume_control_uses_rendering_service(self) -> None:
        receiver = {
            "id": "4c1e461f8fe6be10d41c504f6e5121a5275d1d6d",
            "address": "192.168.1.10",
            "port": 1400,
            "brand": "Sonos",
        }
        with mock.patch.object(helper, "read_cached_receiver", return_value=receiver), \
                mock.patch.object(helper, "request_sonos_soap") as soap:
            result = helper.control_receiver(receiver["id"], "volume", "37")

        self.assertEqual(result["status"], "controlled")
        soap.assert_called_once_with(
            receiver,
            helper.SONOS_RENDERING_CONTROL,
            "/MediaRenderer/RenderingControl/Control",
            "SetVolume",
            {"InstanceID": "0", "Channel": "Master", "DesiredVolume": "37"},
        )

    def test_sonos_control_uses_discovery_cache_instead_of_avahi(self) -> None:
        receiver = {
            "id": "4c1e461f8fe6be10d41c504f6e5121a5275d1d6d",
            "address": "192.168.1.10",
            "port": 1400,
            "cpath": "/",
            "brand": "Sonos",
            "serviceVersion": "1.0",
        }
        with tempfile.TemporaryDirectory() as raw_runtime:
            runtime_dir = Path(raw_runtime)
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(runtime_dir)}):
                helper.write_receiver_cache([receiver])
                with mock.patch.object(helper, "discover_receivers") as discover, \
                        mock.patch.object(helper, "request_sonos_soap") as soap:
                    result = helper.control_receiver(receiver["id"], "pause")

        self.assertEqual(result["status"], "controlled")
        discover.assert_not_called()
        self.assertEqual(soap.call_args.args[0]["address"], "192.168.1.10")

    def test_sonos_volume_reads_rendering_service_value(self) -> None:
        receiver = {
            "id": "4c1e461f8fe6be10d41c504f6e5121a5275d1d6d",
            "address": "192.168.1.10",
            "port": 1400,
            "brand": "Sonos",
        }
        response = helper.ElementTree.fromstring(
            "<Envelope><Body><GetVolumeResponse>"
            "<CurrentVolume>42</CurrentVolume>"
            "</GetVolumeResponse></Body></Envelope>"
        )
        with mock.patch.object(
            helper, "request_sonos_soap", return_value=response
        ) as soap:
            result = helper.sonos_volume(receiver)

        self.assertEqual(result, 42)
        soap.assert_called_once_with(
            receiver,
            helper.SONOS_RENDERING_CONTROL,
            "/MediaRenderer/RenderingControl/Control",
            "GetVolume",
            {"InstanceID": "0", "Channel": "Master"},
        )

    def test_sonos_seek_formats_relative_time(self) -> None:
        receiver = {
            "id": "4c1e461f8fe6be10d41c504f6e5121a5275d1d6d",
            "address": "192.168.1.10",
            "port": 1400,
            "brand": "Sonos",
        }
        with mock.patch.object(helper, "read_cached_receiver", return_value=receiver), \
                mock.patch.object(helper, "request_sonos_soap") as soap:
            helper.control_receiver(receiver["id"], "seek", "3723")

        self.assertEqual(
            soap.call_args.args[4],
            {"InstanceID": "0", "Unit": "REL_TIME", "Target": "01:02:03"},
        )

    def test_browse_spotify_connect_keeps_stdout_when_avahi_times_out(self) -> None:
        dump = '=;wlp0s20f3;IPv4;office;_spotify-connect._tcp;local;host.local;192.168.1.10;1400;""\n'
        with mock.patch.object(
            helper.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(
                cmd=["avahi-browse"], timeout=8, output=dump.encode("utf-8")
            ),
        ):
            self.assertEqual(helper.browse_spotify_connect(), dump)

    def test_real_timeout_keeps_partial_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "avahi-browse"
            executable.write_text(
                "#!/bin/sh\nprintf 'resolved receiver\\n'\nexec sleep 2\n"
            )
            executable.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": directory + os.pathsep + os.environ["PATH"]}), \
                 mock.patch.object(helper, "AVAHI_BROWSE_TIMEOUT_SECONDS", 0.15):
                self.assertEqual(helper.browse_spotify_connect(), "resolved receiver\n")

    def test_browse_spotify_connect_fails_when_timeout_has_no_stdout(self) -> None:
        with mock.patch.object(
            helper.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(
                cmd=["avahi-browse"], timeout=8, output=""
            ),
        ):
            with self.assertRaises(helper.ConnectError):
                helper.browse_spotify_connect()

    def test_discover_receivers_accepts_ipv4_address_on_ipv6_labeled_record(self) -> None:
        dump = (
            "=;wlp0s20f3;IPv6;sonosRINCON_OFFICE;_spotify-connect._tcp;local;"
            "Sonos-Office.local;192.168.1.10;1400;\"CPath=/spotifyzc\" \"VERSION=1\"\n"
        )
        info = {
            "status": 101,
            "deviceID": "4c1e461f8fe6be10d41c504f6e5121a5275d1d6d",
            "remoteName": "Office",
            "deviceType": "SPEAKER",
            "brandDisplayName": "Sonos",
            "modelDisplayName": "Bookshelf",
            "tokenType": "authorization_code",
            "clientID": "9b377073ea334637b1406f329ce005de",
        }
        with mock.patch.object(helper, "browse_spotify_connect", return_value=dump), \
                mock.patch.object(helper, "request_json", return_value=info) as request:
            devices = helper.discover_receivers()

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["id"], info["deviceID"])
        self.assertEqual(devices[0]["address"], "192.168.1.10")
        self.assertEqual(devices[0]["name"], "Office")
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "192.168.1.10")
        self.assertEqual(request.call_args.args[1], 1400)

    def test_discover_receivers_skips_true_ipv6_addresses(self) -> None:
        dump = (
            "=;wlp0s20f3;IPv6;sonosRINCON_OFFICE;_spotify-connect._tcp;local;"
            "Sonos-Office.local;fd12:3456:789a::10;1400;\"CPath=/spotifyzc\" \"VERSION=1\"\n"
        )
        with mock.patch.object(helper, "browse_spotify_connect", return_value=dump), \
                mock.patch.object(helper, "request_json") as request:
            devices = helper.discover_receivers()

        self.assertEqual(devices, [])
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
