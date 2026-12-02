#!/usr/bin/python3
"""Discover Spotify Connect receivers and activate them with receiver-scoped credentials."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any


MAX_RESPONSE_BYTES = 65_536
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,160}$")
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_DEVICE_AUTH_URL = "https://spclient.wg.spotify.com/device-auth/v1/refresh"
SPOTIFY_DESKTOP_CLIENT_ID = "65b708073fc0480ea92a077233ca87bd"
SONOS_CLIENT_ID = "9b377073ea334637b1406f329ce005de"
SONOS_AVTRANSPORT = "urn:schemas-upnp-org:service:AVTransport:1"
SONOS_RENDERING_CONTROL = "urn:schemas-upnp-org:service:RenderingControl:1"
SONOS_PLAY_MODES = {
    "NORMAL", "REPEAT_ALL", "REPEAT_ONE", "SHUFFLE", "SHUFFLE_NOREPEAT"
}


class ConnectError(Exception):
    pass


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


spotify_http = urllib.request.build_opener(NoRedirects())


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")


def receiver_cache_path() -> Path:
    runtime = str(os.environ.get("XDG_RUNTIME_DIR") or "")
    if not runtime.startswith("/"):
        raise ConnectError("invalid runtime directory")
    return Path(runtime) / "omarchy-spotify" / "connect-receivers.json"


def write_receiver_cache(devices: list[dict[str, Any]]) -> None:
    path = receiver_cache_path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    payload = {
        "schemaVersion": 1,
        "savedAt": int(time.time()),
        "devices": [
            {
                "id": item["id"],
                "address": item["address"],
                "port": item["port"],
                "cpath": item["cpath"],
                "brand": item.get("brand") or "",
                "serviceVersion": item.get("serviceVersion") or "1.0",
            }
            for item in devices
            if item.get("id") and item.get("address") and item.get("port")
        ],
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


def read_cached_receiver(device_id: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(receiver_cache_path().read_text(encoding="utf-8"))
        if int(payload.get("schemaVersion") or 0) != 1:
            return None
        saved_at = int(payload.get("savedAt") or 0)
        if saved_at <= 0 or time.time() - saved_at > 300:
            return None
        for item in payload.get("devices") or []:
            if str((item or {}).get("id") or "") != device_id:
                continue
            port = int(item.get("port"))
            if port < 1 or port > 65535:
                return None
            return {
                "id": device_id,
                "address": safe_address(str(item.get("address") or "")),
                "port": port,
                "cpath": endpoint_path(str(item.get("cpath") or "/")),
                "brand": str(item.get("brand") or ""),
                "serviceVersion": str(item.get("serviceVersion") or "1.0"),
            }
    except (OSError, TypeError, ValueError, json.JSONDecodeError, ConnectError):
        return None
    return None


def avahi_unescape(value: str) -> str:
    return re.sub(r"\\([0-9]{3})", lambda match: chr(int(match.group(1))), value)


def safe_address(value: str) -> str:
    address = ipaddress.ip_address(value)
    if address.is_unspecified or address.is_multicast or address.is_loopback:
        raise ConnectError("unsafe receiver address")
    if not (address.is_private or address.is_link_local):
        raise ConnectError("receiver is not on the local network")
    return str(address)


def endpoint_path(cpath: str) -> str:
    value = str(cpath or "/").strip()
    if not value.startswith("/") or ".." in value or len(value) > 256:
        raise ConnectError("invalid receiver path")
    return value


def request_json(
    address: str,
    port: int,
    path: str,
    method: str = "GET",
    fields: dict[str, str] | None = None,
) -> dict[str, Any]:
    address = safe_address(address)
    path = endpoint_path(path)
    body: bytes | None = None
    headers = {"Connection": "close", "Accept": "application/json"}
    if fields is not None:
        body = urllib.parse.urlencode(fields).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Content-Length"] = str(len(body))

    connection = http.client.HTTPConnection(address, port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ConnectError("receiver response is too large")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ConnectError("receiver returned an invalid response") from error
        if not isinstance(result, dict):
            raise ConnectError("receiver returned an invalid response")
        return result
    except (OSError, TimeoutError, http.client.HTTPException) as error:
        raise ConnectError("receiver did not respond") from error
    finally:
        connection.close()


def request_sonos_soap(
    receiver: dict[str, Any],
    service: str,
    control_path: str,
    action: str,
    arguments: dict[str, str],
) -> ElementTree.Element:
    """Issue one fixed, locally scoped Sonos UPnP control request."""
    address = safe_address(str(receiver.get("address") or ""))
    try:
        port = int(receiver.get("port", 0))
    except (TypeError, ValueError) as error:
        raise ConnectError("invalid receiver port") from error
    if port < 1 or port > 65535:
        raise ConnectError("invalid receiver port")

    soap_namespace = "http://schemas.xmlsoap.org/soap/envelope/"
    envelope = ElementTree.Element(
        f"{{{soap_namespace}}}Envelope",
        {f"{{{soap_namespace}}}encodingStyle": "http://schemas.xmlsoap.org/soap/encoding/"},
    )
    body = ElementTree.SubElement(envelope, f"{{{soap_namespace}}}Body")
    action_node = ElementTree.SubElement(body, f"{{{service}}}{action}")
    for key, value in arguments.items():
        ElementTree.SubElement(action_node, key).text = value
    payload = ElementTree.tostring(envelope, encoding="utf-8", xml_declaration=True)

    connection = http.client.HTTPConnection(address, port, timeout=5)
    try:
        connection.request(
            "POST",
            endpoint_path(control_path),
            body=payload,
            headers={
                "Connection": "close",
                "Content-Type": 'text/xml; charset="utf-8"',
                "Content-Length": str(len(payload)),
                "SOAPACTION": f'"{service}#{action}"',
            },
        )
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ConnectError("receiver response is too large")
        if response.status < 200 or response.status >= 300:
            raise ConnectError("receiver rejected playback control")
        try:
            root = ElementTree.fromstring(raw)
        except ElementTree.ParseError as error:
            raise ConnectError("receiver returned an invalid response") from error
        if any(node.tag.rsplit("}", 1)[-1] == "Fault" for node in root.iter()):
            raise ConnectError("receiver rejected playback control")
        return root
    except ConnectError:
        raise
    except (OSError, TimeoutError, http.client.HTTPException) as error:
        raise ConnectError("receiver did not respond to playback control") from error
    finally:
        connection.close()


def sonos_volume(receiver: dict[str, Any]) -> int:
    """Read a Sonos player's current master volume from RenderingControl."""
    root = request_sonos_soap(
        receiver,
        SONOS_RENDERING_CONTROL,
        "/MediaRenderer/RenderingControl/Control",
        "GetVolume",
        {"InstanceID": "0", "Channel": "Master"},
    )
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "CurrentVolume":
            continue
        value = str(node.text or "").strip()
        if value.isdigit() and int(value) <= 100:
            return int(value)
        break
    raise ConnectError("receiver returned an invalid volume")


def parse_txt(raw: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for key, value in re.findall(r'"?([A-Za-z][A-Za-z0-9_-]*)=([^" ]*)"?', raw):
        values[key.lower()] = avahi_unescape(value)
    return values


def receiver_name(info: dict[str, Any], service_name: str) -> str:
    aliases = info.get("aliases")
    if isinstance(aliases, list):
        for alias in aliases:
            if isinstance(alias, dict) and str(alias.get("name") or "").strip():
                return str(alias["name"]).strip()[:160]
    for value in (info.get("remoteName"), service_name):
        if str(value or "").strip():
            return str(value).strip()[:160]
    return "Spotify Connect device"


AVAHI_BROWSE_TIMEOUT_SECONDS = 8


def browse_spotify_connect() -> str:
    """Return Avahi's parsable `_spotify-connect._tcp` dump.

    `--terminate --resolve` waits until every discovered service is resolved or
    Avahi gives up, which on a busy LAN can exceed a few seconds. Keep stdout
    from a timed-out browse so already-resolved speakers are not discarded.
    """
    command = [
        "avahi-browse", "--resolve", "--parsable", "--terminate",
        "_spotify-connect._tcp",
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=AVAHI_BROWSE_TIMEOUT_SECONDS,
            check=False,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
        return result.stdout or ""
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if stdout.strip():
            return stdout
        raise ConnectError("Spotify Connect discovery is unavailable") from error
    except OSError as error:
        raise ConnectError("Spotify Connect discovery is unavailable") from error


def discover_receivers(include_volume: bool = False) -> list[dict[str, Any]]:
    stdout = browse_spotify_connect()

    discovered: dict[str, dict[str, Any]] = {}
    for line in stdout.splitlines():
        if not line.startswith("=;"):
            continue
        parts = line.split(";", 9)
        if len(parts) != 10:
            continue
        service_name = avahi_unescape(parts[3])
        try:
            address = safe_address(parts[7])
            # Avahi often labels an IPv4 A record as IPv6 when AAAA resolve
            # fails. Keep the speaker if the resolved address is IPv4.
            if ipaddress.ip_address(address).version != 4:
                continue
            port = int(parts[8])
            if port < 1 or port > 65535:
                continue
            txt = parse_txt(parts[9])
            cpath = endpoint_path(txt.get("cpath", "/"))
            version = txt.get("version", "1.0")[:32]
            query = urllib.parse.urlencode({"action": "getInfo", "version": version})
            info = request_json(address, port, f"{cpath}?{query}")
            if int(info.get("status", 0)) != 101:
                continue
            device_id = str(info.get("deviceID") or "").strip()
            if not DEVICE_ID_RE.fullmatch(device_id):
                continue
        except (ConnectError, TypeError, ValueError):
            continue

        model = str(info.get("modelDisplayName") or "").strip()[:120]
        brand = str(info.get("brandDisplayName") or "").strip()[:120]
        device = {
            "id": device_id,
            "name": receiver_name(info, service_name),
            "type": str(info.get("deviceType") or "Speaker").strip().title()[:80],
            "brand": brand,
            "model": model,
            "description": " · ".join(value for value in (brand, model) if value),
            "activeUser": bool(str(info.get("activeUser") or "").strip()),
            "tokenType": str(info.get("tokenType") or "default").strip().lower()[:40],
            "clientId": str(info.get("clientID") or "").strip()[:80],
            "localDiscovery": True,
            "activationRequired": True,
            "address": address,
            "port": port,
            "cpath": cpath,
            "serviceVersion": version,
        }
        if include_volume and brand.casefold() == "sonos":
            try:
                device["volumePercent"] = sonos_volume(device)
            except ConnectError:
                # Discovery and playback control still work when a receiver
                # temporarily declines the supplemental volume query.
                pass
        discovered[device_id] = device
    return sorted(discovered.values(), key=lambda item: item["name"].casefold())


def find_receiver(device_id: str, attempts: int = 5) -> dict[str, Any] | None:
    """Resolve a receiver, tolerating the brief sleep after a playback transfer."""
    for attempt in range(max(1, attempts)):
        try:
            receiver = next(
                (item for item in discover_receivers() if item["id"] == device_id),
                None,
            )
            if receiver is not None:
                return receiver
        except ConnectError:
            pass
        if attempt + 1 < attempts:
            time.sleep(0.4)
    return None


def validated_access_token(access_token: str) -> str:
    token = str(access_token or "").strip()
    if len(token) < 20 or len(token) > 4096 or any(char.isspace() for char in token):
        raise ConnectError("speaker authorization is unavailable")
    return token


def exchange_access_token(access_token: str, receiver: dict[str, Any]) -> str:
    """Mint the access token addressed to an access-token receiver."""
    token = validated_access_token(access_token)
    client_id = str(receiver.get("clientId") or "").strip()
    device_id = str(receiver.get("id") or "").strip()
    if not re.fullmatch(r"[A-Fa-f0-9]{16,80}", client_id) \
            or not DEVICE_ID_RE.fullmatch(device_id):
        raise ConnectError("receiver authorization is unsupported")

    request = urllib.request.Request(
        SPOTIFY_DEVICE_AUTH_URL,
        data=json.dumps({"clientId": client_id, "deviceId": device_id}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "text/plain;charset=UTF-8",
            "User-Agent": "Spotify/124300420 Win32_x86_64/0 (PC desktop)",
        },
        method="POST",
    )
    try:
        with spotify_http.open(request, timeout=10) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            status_code = response.status
    except urllib.error.HTTPError as error:
        raw = error.read(MAX_RESPONSE_BYTES + 1)
        status_code = error.code
    except (OSError, TimeoutError, urllib.error.URLError) as error:
        raise ConnectError("Spotify receiver authorization did not respond") from error

    if len(raw) > MAX_RESPONSE_BYTES:
        raise ConnectError("Spotify receiver authorization returned too much data")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ConnectError("Spotify receiver authorization returned an invalid response") from error
    result = str(payload.get("accessToken") or "") if isinstance(payload, dict) else ""
    if status_code != 200 or result == token:
        raise ConnectError("Spotify could not authorize this receiver")
    return validated_access_token(result)


def exchange_authorization_code(access_token: str, receiver: dict[str, Any]) -> str:
    """Exchange a desktop streaming token for a receiver-scoped login code."""
    token = validated_access_token(access_token)

    brand = str(receiver.get("brand") or "").strip().casefold()
    audience = SONOS_CLIENT_ID if brand == "sonos" else str(receiver.get("clientId") or "")
    if not re.fullmatch(r"[A-Fa-f0-9]{16,80}", audience):
        raise ConnectError("receiver authorization is unsupported")

    fields = {
        "audience": audience,
        "client_id": SPOTIFY_DESKTOP_CLIENT_ID,
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "requested_token_type": "urn:spotify:params:oauth:authorization_code",
        "resource": "urn:spotify:resources:connect",
        "scope": "streaming",
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "subject_token": token,
    }
    request = urllib.request.Request(
        SPOTIFY_TOKEN_URL,
        data=urllib.parse.urlencode(fields).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Spotify/124300420 Win32_x86_64/0 (PC desktop)",
        },
        method="POST",
    )
    try:
        with spotify_http.open(request, timeout=10) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            status_code = response.status
    except urllib.error.HTTPError as error:
        raw = error.read(MAX_RESPONSE_BYTES + 1)
        status_code = error.code
    except (OSError, TimeoutError, urllib.error.URLError) as error:
        raise ConnectError("Spotify receiver authorization did not respond") from error

    if len(raw) > MAX_RESPONSE_BYTES:
        raise ConnectError("Spotify receiver authorization returned too much data")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ConnectError("Spotify receiver authorization returned an invalid response") from error
    result = str(payload.get("access_token") or "") if isinstance(payload, dict) else ""
    if status_code != 200 or result == token or len(result) < 20 or len(result) > 4096 \
            or any(char.isspace() for char in result):
        raise ConnectError("Spotify could not authorize this receiver")
    return result


def activate_receiver(device_id: str, access_token: str, username: str) -> dict[str, Any]:
    if not DEVICE_ID_RE.fullmatch(device_id):
        raise ConnectError("invalid receiver id")
    token = validated_access_token(access_token)
    if not username or len(username) > 256:
        raise ConnectError("speaker authorization is unavailable")
    receiver = find_receiver(device_id)
    if receiver is None:
        raise ConnectError("receiver is no longer discoverable")

    token_type = receiver.get("tokenType")
    if token_type == "authorization_code":
        blob = exchange_authorization_code(token, receiver)
    elif token_type == "accesstoken":
        blob = exchange_access_token(token, receiver)
    else:
        raise ConnectError("receiver does not support scoped authorization")

    origin_name = "Omarchy Spotify"
    fields = {
        "action": "addUser",
        "version": str(receiver["serviceVersion"]),
        "tokenType": token_type,
        "clientKey": "",
        "loginId": username,
        "userName": username,
        "blob": blob,
        "deviceName": origin_name,
        "deviceId": hashlib.sha1(origin_name.encode("utf-8")).hexdigest(),
    }
    response = request_json(
        receiver["address"], receiver["port"], receiver["cpath"], "POST", fields
    )
    status = int(response.get("status", 0))
    if status == 101:
        return {"id": device_id, "status": "activated"}
    raise ConnectError(f"receiver rejected activation ({status or 'unknown'})")


def control_receiver(device_id: str, action: str, value: str = "") -> dict[str, Any]:
    if not DEVICE_ID_RE.fullmatch(device_id):
        raise ConnectError("invalid receiver id")
    receiver = read_cached_receiver(device_id) or find_receiver(device_id, attempts=3)
    if receiver is None:
        raise ConnectError("receiver is no longer discoverable")
    if str(receiver.get("brand") or "").strip().casefold() != "sonos":
        raise ConnectError("local playback control is unsupported for this receiver")

    command = str(action or "").strip().lower()
    raw_value = str(value or "").strip()
    service = SONOS_AVTRANSPORT
    path = "/MediaRenderer/AVTransport/Control"
    soap_action = ""
    arguments: dict[str, str] = {"InstanceID": "0"}
    if command == "play":
        soap_action = "Play"
        arguments["Speed"] = "1"
    elif command == "pause":
        soap_action = "Pause"
    elif command == "next":
        soap_action = "Next"
    elif command == "previous":
        soap_action = "Previous"
    elif command == "seek":
        if not raw_value.isdigit() or int(raw_value) > 86_400:
            raise ConnectError("invalid seek position")
        seconds = int(raw_value)
        soap_action = "Seek"
        arguments["Unit"] = "REL_TIME"
        arguments["Target"] = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    elif command == "mode":
        mode = raw_value.upper()
        if mode not in SONOS_PLAY_MODES:
            raise ConnectError("invalid playback mode")
        soap_action = "SetPlayMode"
        arguments["NewPlayMode"] = mode
    elif command == "volume":
        if not raw_value.isdigit() or int(raw_value) > 100:
            raise ConnectError("invalid volume")
        service = SONOS_RENDERING_CONTROL
        path = "/MediaRenderer/RenderingControl/Control"
        soap_action = "SetVolume"
        arguments["Channel"] = "Master"
        arguments["DesiredVolume"] = str(int(raw_value))
    else:
        raise ConnectError("unsupported playback control")

    request_sonos_soap(receiver, service, path, soap_action, arguments)
    return {"id": device_id, "status": "controlled", "action": command}


def main() -> int:
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    try:
        if command == "discover":
            devices = discover_receivers(include_volume=True)
            try:
                write_receiver_cache(devices)
            except (OSError, ConnectError):
                pass
            for item in devices:
                for private_field in (
                    "address", "port", "cpath", "serviceVersion", "clientId"
                ):
                    item.pop(private_field, None)
            emit({"schemaVersion": 1, "devices": devices})
            return 0
        if command == "activate":
            device_id = sys.stdin.readline(256).strip()
            access_token = sys.stdin.readline(4097).strip()
            username = sys.stdin.readline(258).strip()
            emit(activate_receiver(device_id, access_token, username))
            return 0
        if command == "control":
            device_id = sys.stdin.readline(256).strip()
            action = sys.stdin.readline(65).strip()
            value = sys.stdin.readline(129).strip()
            emit(control_receiver(device_id, action, value))
            return 0
        return 2
    except ConnectError as error:
        # Error messages are intentionally generic and cannot contain response
        # payloads, credentials, encrypted blobs, keys, or endpoint URLs.
        sys.stderr.write(str(error)[:240] + "\n")
        return 6
    except Exception:
        sys.stderr.write("Spotify Connect helper failed\n")
        return 6


if __name__ == "__main__":
    raise SystemExit(main())
