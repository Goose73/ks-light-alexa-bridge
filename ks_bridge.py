#!/usr/bin/env python3
"""KS Light Alexa bridge.

Small local HTTP service for a Raspberry Pi that lets an Amazon Echo control a
KS03 Bluetooth LED strip (the cheap Keepsmile / KS Light kind).

* ``POST /alexa`` receives Alexa custom-skill requests (signature and timestamp verified),
  turns intents into the modern KS03 Bluetooth LE frames (same ones I use in my PC
  ``ks`` tool and my Gooses Hub Android app), and returns an Alexa JSON response.
* ``GET /health`` reports the service and last known light state (localhost only).
* CLI: ``ks_bridge.py set on|off|<colour>``, ``ks_bridge.py set brightness 40``, ``ks_bridge.py state``.

The strip only accepts one Bluetooth controller at a time, so the bridge connects just
while it sends a command, reads the light's reported state during the handshake and
disconnects straight away. That leaves the Gooses Hub app and the PC ``ks`` tool able to connect.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger("ks_bridge")

DEFAULTS = {
    "name": "KS03~XXXXXX",
    "address": "AA:BB:CC:DD:EE:FF",
    "host": "127.0.0.1",
    "port": 8791,
    "state_file": "state.json",
    "scan_timeout": 5.0,
    "connect_timeout": 12.0,
    "state_wait": 1.8,
    "deadline": 6.5,
    "brightness_step": 20,
    "verify_alexa": True,
    "alexa_app_id": "",
    # Alexa routines fire "ask ks light to ..." silently; don't speak a confirmation for commands.
    "silent_success": True,
}

# --------------------------------------------------------------------------- protocol

QUERY_STATE = bytes([0x5F, 0x01, 0x00, 0xF5])
MAX_BRIGHTNESS = 100


def time_sync_frame(now: datetime | None = None) -> bytes:
    """Handshake for older FFF0-service lights (mirrors the original app)."""
    now = now or datetime.now()
    weekday = now.isoweekday() % 7 + 1  # 1 = Sunday
    return bytes([0x7E, 0x07, 0x83, now.hour, now.minute, now.second, weekday, 0xFF, 0xEF])


def power_frame(on: bool, legacy: bool = False) -> bytes:
    if legacy:
        return bytes([0x7E, 0x04, 0x04, 0xF0 if on else 0x10, 0x01, int(on), 0xFF, 0x00, 0xEF])
    return bytes([0x5B, 0xF0 if on else 0x0F, 0x00, 0xB5])


def _check_byte(value: int, name: str) -> int:
    if not 0 <= int(value) <= 0xFF:
        raise ValueError(f"{name} must be 0-255")
    return int(value)


def colour_frame(r: int, g: int, b: int, level: int = MAX_BRIGHTNESS, legacy: bool = False) -> bytes:
    r, g, b = _check_byte(r, "r"), _check_byte(g, "g"), _check_byte(b, "b")
    level = max(0, min(MAX_BRIGHTNESS, int(level)))
    if legacy:
        return bytes([0x7E, 0x07, 0x05, 0x03, r, g, b, 0x00, 0xEF])
    return bytes([0x5A, 0x00, 0x01, r, g, b, 0x00, level, 0x00, 0xA5])


@dataclass(frozen=True)
class LightState:
    on: bool = False
    r: int = 255
    g: int = 255
    b: int = 255
    brightness: int = 100


def parse_state(data: bytes) -> LightState | None:
    """Decode the ``5F 06 ..`` state report (power, RGB, brightness)."""
    if len(data) < 9 or data[0] != 0x5F or data[1] != 0x06:
        return None
    return LightState(
        on=data[3] == 0xF0,
        r=data[4],
        g=data[5],
        b=data[6],
        brightness=min(data[8], MAX_BRIGHTNESS),
    )


# --------------------------------------------------------------------------- colours

COLOURS: dict[str, tuple[int, int, int]] = {
    "white": (255, 255, 255),
    "warm white": (255, 180, 110),
    "cool white": (235, 245, 255),
    "blue": (0, 0, 255),
    "cyan": (0, 255, 255),
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "purple": (170, 0, 255),
    "pink": (255, 35, 130),
    "amber": (255, 120, 0),
    "orange": (255, 120, 0),
    "yellow": (255, 200, 0),
}

COLOUR_ALIASES = {
    "warm": "warm white",
    "warm light": "warm white",
    "soft white": "warm white",
    "cool": "cool white",
    "cool light": "cool white",
    "daylight": "cool white",
    "light blue": "cyan",
    "turquoise": "cyan",
    "aqua": "cyan",
    "violet": "purple",
    "magenta": "pink",
    "rose": "pink",
}


def resolve_colour(value: str | None) -> tuple[int, int, int] | None:
    """Return RGB for a colour name, alias or #RRGGBB; None if unknown."""
    if value is None:
        return None
    key = " ".join(str(value).strip().lower().split())
    key = COLOUR_ALIASES.get(key, key)
    if key in COLOURS:
        return COLOURS[key]
    hex_value = key.lstrip("#")
    if len(hex_value) == 6 and all(c in "0123456789abcdef" for c in hex_value):
        return tuple(int(hex_value[i:i + 2], 16) for i in (0, 2, 4))
    return None


def describe_colour(rgb: tuple[int, int, int], tolerance: int = 30) -> str:
    best_name, best_diff = None, 999
    for name, preset in COLOURS.items():
        diff = max(abs(a - b) for a, b in zip(rgb, preset))
        if diff < best_diff:
            best_name, best_diff = name, diff
    if best_name is not None and best_diff <= tolerance:
        return best_name
    return "#%02X%02X%02X" % rgb


def describe_state(state: LightState) -> str:
    if not state.on:
        return "The lights are off."
    colour = describe_colour((state.r, state.g, state.b))
    return f"The lights are on, {colour}, at {state.brightness} percent."


# --------------------------------------------------------------------------- BLE


class BleakUnavailable(RuntimeError):
    """The light could not be reached over Bluetooth."""


def _uuid16(short: str) -> str:
    return f"0000{short.lower()}-0000-1000-8000-00805f9b34fb"


# service -> (write characteristic, notify characteristic), in the order the app tries them
CHANNELS = {
    "fff0": ("fff3", "fff3"),  # legacy framing
    "ae00": ("ae01", "ae02"),
    "afd0": ("afd1", "afd2"),  # KS03~ strips report AFD0
}
CHANNEL_ORDER = ("afd0", "ae00", "fff0")


@dataclass
class _Session:
    write: object  # async callable(frame: bytes)
    reported: LightState | None
    legacy: bool


class KsBle:
    def __init__(self, config: dict):
        self.cfg = config
        self._lock = threading.Lock()
        state_path = Path(config.get("state_file", "state.json"))
        self._state_path = state_path if state_path.is_absolute() else ROOT / state_path
        self._state = self._load_state()
        self._need_scan = True
        self._address = str(config["address"])

    # -- persistent last known state ------------------------------------------------
    def _load_state(self) -> LightState:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            return LightState(
                on=bool(raw.get("on", False)),
                r=max(0, min(255, int(raw.get("r", 255)))),
                g=max(0, min(255, int(raw.get("g", 255)))),
                b=max(0, min(255, int(raw.get("b", 255)))),
                brightness=max(0, min(100, int(raw.get("brightness", 100)))),
            )
        except (OSError, ValueError, TypeError):
            return LightState()

    def _save_state(self, state: LightState) -> None:
        self._state = state
        try:
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(state)), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError:
            LOGGER.warning("Could not save state file %s", self._state_path)

    def known_state(self) -> LightState:
        return self._state

    def _merge_reported(self, reported: LightState | None) -> LightState:
        if reported is not None:
            self._save_state(reported)
            return reported
        return self._state

    # -- public API ----------------------------------------------------------------
    def execute(self, mode: str, **params) -> LightState:
        """Run one light action (on/off/colour/brightness/brighter/dimmer/state) and return the new state."""
        with self._lock:
            try:
                return asyncio.run(
                    asyncio.wait_for(self._arun(mode, params), timeout=float(self.cfg.get("deadline", 6.5)))
                )
            except (asyncio.TimeoutError, TimeoutError) as exc:
                raise BleakUnavailable("timed out talking to the light") from exc

    async def _find(self):
        from bleak import BleakScanner

        name = str(self.cfg.get("name", "")).upper()
        address = self._address.upper()

        def match(device, adv):
            advertised = adv.local_name or device.name or ""
            return advertised.upper() == name or device.address.upper() == address

        device = await BleakScanner.find_device_by_filter(match, timeout=float(self.cfg.get("scan_timeout", 5.0)))
        if device is None:
            raise BleakUnavailable(f"{self.cfg.get('name')} was not advertising nearby")
        return device

    async def _arun(self, mode: str, params: dict) -> LightState:
        from bleak.exc import BleakError

        errors = (BleakError, OSError, asyncio.TimeoutError, TimeoutError, EOFError)
        last: Exception | None = None
        if not self._need_scan:
            try:
                return await self._session(self._address, mode, params)
            except errors as exc:
                last = exc
                LOGGER.info("Direct connect failed (%s); rescanning", exc)
                self._need_scan = True
        for _ in range(2):
            device = await self._find()
            try:
                result = await self._session(device, mode, params)
                self._need_scan = False
                return result
            except errors as exc:
                last = exc
                self._need_scan = True
                await asyncio.sleep(0.4)
        raise BleakUnavailable(f"{type(last).__name__}: {last}" if last else "Bluetooth failure")

    async def _session(self, device, mode: str, params: dict) -> LightState:
        from bleak import BleakClient
        from bleak.exc import BleakError

        client = BleakClient(device, timeout=float(self.cfg.get("connect_timeout", 12.0)))
        reported: list[LightState | None] = [None]
        event = asyncio.Event()

        def on_notify(_char, data):
            state = parse_state(bytes(data))
            if state is not None:
                reported[0] = state
                event.set()

        try:
            await client.connect()
            services = client.services
            found = None
            for short in CHANNEL_ORDER:
                service = services.get_service(_uuid16(short))
                if service is not None and service.get_characteristic(_uuid16(CHANNELS[short][0])) is not None:
                    found = short
                    break
            if found is None:
                raise BleakError("No known KS control characteristic (AFD1/AE01/FFF3) on this light")

            legacy = found == "fff0"
            write_char = services.get_characteristic(_uuid16(CHANNELS[found][0]))
            use_response = "write" in (write_char.properties or [])

            async def write(frame: bytes) -> None:
                await client.write_gatt_char(write_char, frame, response=use_response)

            # The official app sends its handshake immediately after service discovery;
            # newer lights drop the link after about two seconds without it.
            await write(time_sync_frame() if legacy else QUERY_STATE)

            notify_char = services.get_characteristic(_uuid16(CHANNELS[found][1]))
            if notify_char is not None and "notify" in (notify_char.properties or []):
                try:
                    await client.start_notify(notify_char, on_notify)
                    if not legacy:
                        await write(QUERY_STATE)
                        try:
                            await asyncio.wait_for(event.wait(), timeout=float(self.cfg.get("state_wait", 1.8)))
                        except asyncio.TimeoutError:
                            pass
                except Exception:  # state reporting is optional; commands still work
                    LOGGER.debug("State notifications unavailable", exc_info=True)

            session = _Session(write=write, reported=reported[0], legacy=legacy)
            return await self._apply(session, mode, params)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def _apply(self, session: _Session, mode: str, params: dict) -> LightState:
        base = self._merge_reported(session.reported)
        legacy = session.legacy

        if mode == "state":
            state = base
        elif mode == "on":
            await session.write(power_frame(True, legacy))
            state = replace(base, on=True)
        elif mode == "off":
            await session.write(power_frame(False, legacy))
            state = replace(base, on=False)
        elif mode == "colour":
            r, g, b = (int(x) for x in params["rgb"])
            level = base.brightness if base.brightness > 0 else MAX_BRIGHTNESS
            await session.write(colour_frame(r, g, b, level, legacy))
            if not base.on:
                await asyncio.sleep(0.1)
                await session.write(power_frame(True, legacy))
            state = replace(base, r=r, g=g, b=b, brightness=level, on=True)
        elif mode in ("brightness", "brighter", "dimmer"):
            if mode == "brightness":
                level = int(params["level"])
            else:
                step = int(params.get("step", self.cfg.get("brightness_step", 20)))
                current = base.brightness if base.brightness > 0 else MAX_BRIGHTNESS
                level = min(MAX_BRIGHTNESS, current + step) if mode == "brighter" else max(1, current - step)
            if level <= 0:
                await session.write(power_frame(False, legacy))
                state = replace(base, brightness=0, on=False)
            else:
                await session.write(colour_frame(base.r, base.g, base.b, level, legacy))
                if not base.on:
                    await asyncio.sleep(0.1)
                    await session.write(power_frame(True, legacy))
                state = replace(base, brightness=level, on=True)
        else:
            raise ValueError(f"unknown light mode: {mode}")

        self._save_state(state)
        return state


# --------------------------------------------------------------------------- Alexa verification


class AlexaVerificationError(Exception):
    """Incoming request was not a genuine, recent request from our Alexa skill."""


def validate_cert_chain_url(url: str | None) -> None:
    if not url:
        raise AlexaVerificationError("missing SignatureCertChainUrl")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise AlexaVerificationError("certificate URL must use https")
    if (parsed.hostname or "").lower() != "s3.amazonaws.com":
        raise AlexaVerificationError("certificate URL has an unexpected host")
    if parsed.port not in (None, 443):
        raise AlexaVerificationError("certificate URL has an unexpected port")
    if not parsed.path.startswith("/echo.api/"):
        raise AlexaVerificationError("certificate URL has an unexpected path")


_cert_cache: dict[str, tuple[float, list]] = {}
_cert_lock = threading.Lock()


def _fetch_cert_chain(url: str) -> list:
    from cryptography import x509

    now = time.time()
    with _cert_lock:
        cached = _cert_cache.get(url)
        if cached and cached[0] > now:
            return cached[1]
    request = urllib.request.Request(url, headers={"User-Agent": "ks-alexa-bridge/1.0"})
    with urllib.request.urlopen(request, timeout=6) as response:
        pem = response.read(200_000)
    certs = x509.load_pem_x509_certificates(pem)
    if not certs:
        raise AlexaVerificationError("certificate chain was empty")
    with _cert_lock:
        _cert_cache[url] = (now + 3600, certs)
    return certs


def _validate_leaf(cert) -> None:
    from cryptography import x509

    now = datetime.now(timezone.utc)
    if now < cert.not_valid_before_utc or now > cert.not_valid_after_utc:
        raise AlexaVerificationError("Alexa certificate is not currently valid")
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = [n.lower() for n in san.get_values_for_type(x509.DNSName)]
    except x509.ExtensionNotFound:
        names = []
    if not any(n in names for n in ("echo-api.amazon.com", "echo.api.amazon.com")):
        raise AlexaVerificationError("certificate is not issued for an Alexa API hostname")


def verify_alexa_request(headers, body: bytes, config: dict) -> dict:
    """Verify the Alexa request signature, timestamp and skill ID. Returns the parsed JSON body."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

    signature_b64 = headers.get("Signature")
    cert_url = headers.get("SignatureCertChainUrl")
    if not signature_b64:
        raise AlexaVerificationError("missing Signature header")
    validate_cert_chain_url(cert_url)
    certs = _fetch_cert_chain(cert_url)
    leaf = certs[0]
    _validate_leaf(leaf)

    try:
        signature = __import__("base64").b64decode(signature_b64)
    except Exception as exc:
        raise AlexaVerificationError("Signature header is not valid base64") from exc

    public_key = leaf.public_key()
    verified = False
    if isinstance(public_key, rsa.RSAPublicKey):
        for digest in (hashes.SHA256(), hashes.SHA1()):
            try:
                public_key.verify(signature, body, padding.PKCS1v15(), digest)
                verified = True
                break
            except InvalidSignature:
                continue
    elif isinstance(public_key, ec.EllipticCurvePublicKey):
        try:
            public_key.verify(signature, body, ec.ECDSA(hashes.SHA256()))
            verified = True
        except InvalidSignature:
            verified = False
    else:
        raise AlexaVerificationError("unsupported certificate key type")
    if not verified:
        raise AlexaVerificationError("signature does not match the request body")

    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise AlexaVerificationError("request body is not JSON") from exc

    timestamp = ((payload.get("request") or {}).get("timestamp")) if isinstance(payload, dict) else None
    if not timestamp:
        raise AlexaVerificationError("request has no timestamp")
    try:
        sent = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except ValueError as exc:
        raise AlexaVerificationError("request timestamp is malformed") from exc
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    if abs((datetime.now(timezone.utc) - sent).total_seconds()) > 150:
        raise AlexaVerificationError("request timestamp is too old or too far ahead")

    expected_app_id = str(config.get("alexa_app_id") or "").strip()
    if expected_app_id:
        actual = (
            ((payload.get("session") or {}).get("application") or {}).get("applicationId")
            or (((payload.get("context") or {}).get("System") or {}).get("application") or {}).get("applicationId")
        )
        if actual != expected_app_id:
            raise AlexaVerificationError("request is for a different Alexa skill")
    return payload


# --------------------------------------------------------------------------- Alexa responses


def _speak(text: str, end: bool = True, reprompt: str | None = None) -> dict:
    response: dict = {
        "outputSpeech": {"type": "PlainText", "text": text},
        "shouldEndSession": end,
    }
    if reprompt:
        response["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": reprompt}}
    return {"version": "1.0", "response": response}


HELP_TEXT = (
    "You can say turn on the lights, turn off the lights, set the lights to blue, "
    "make the lights brighter, or set the brightness to fifty percent."
)
NO_MATCH_TEXT = (
    "Sorry, I didn't understand that. Try asking me to turn the lights on or off, "
    "change colour, or set the brightness."
)


def _slot_value(slots: dict, name: str) -> str | None:
    slot = (slots or {}).get(name) or {}
    value = slot.get("value")
    if value is None:
        return None
    value = str(value).strip()
    return value or None


class Bridge:
    def __init__(self, config: dict, ble=None):
        self.config = config
        self.ble = ble or KsBle(config)

    def handle_alexa(self, body: dict) -> dict:
        request = body.get("request") or {}
        request_type = request.get("type")
        if request_type == "LaunchRequest":
            return _speak(
                "KS Light is ready. " + HELP_TEXT,
                end=False,
                reprompt="What would you like to do?",
            )
        if request_type == "SessionEndedRequest":
            return {"version": "1.0", "response": {"shouldEndSession": True}}
        if request_type == "System.ExceptionEncountered":
            return {"version": "1.0", "response": {"shouldEndSession": True}}
        if request_type != "IntentRequest":
            return _speak(NO_MATCH_TEXT, end=False, reprompt="What would you like to do?")
        intent = request.get("intent") or {}
        return self.handle_intent(str(intent.get("name") or ""), intent.get("slots") or {})

    def handle_intent(self, name: str, slots: dict) -> dict:
        if name == "TurnOnIntent":
            return self._do("on", "OK, turning the lights on.")
        if name == "TurnOffIntent":
            return self._do("off", "OK, turning the lights off.")
        if name == "SetColourIntent":
            value = _slot_value(slots, "colour")
            rgb = resolve_colour(value)
            if rgb is None:
                return _speak(
                    f"Sorry, I don't know the colour {value or 'that'}. "
                    "Try white, warm white, cool white, blue, cyan, red, green, purple, pink, amber, orange or yellow."
                )
            spoken = COLOUR_ALIASES.get(" ".join((value or "").lower().split()), (value or "").lower())
            return self._do("colour", f"OK, setting the lights to {spoken}.", rgb=rgb)
        if name == "SetBrightnessIntent":
            raw = _slot_value(slots, "brightness")
            try:
                level = int(round(float(raw)))
            except (TypeError, ValueError):
                return _speak("Sorry, what brightness would you like, between 1 and 100 percent?")
            if level < 0 or level > 100:
                return _speak("Please choose a brightness between 1 and 100 percent.")
            if level == 0:
                return self._do("off", "OK, turning the lights off.")
            return self._do("brightness", f"OK, brightness set to {level} percent.", level=level)
        if name == "BrightenIntent":
            return self._do("brighter", "OK, making the lights brighter.", step=int(self.config.get("brightness_step", 20)))
        if name == "DimIntent":
            return self._do("dimmer", "OK, making the lights dimmer.", step=int(self.config.get("brightness_step", 20)))
        if name == "GetStateIntent":
            try:
                state = self.ble.execute("state")
            except BleakUnavailable as exc:
                LOGGER.warning("State request failed: %s", exc)
                return _speak("Sorry, I couldn't reach the lights. Please check they have power and are in range.")
            return _speak(describe_state(state))
        if name == "AMAZON.HelpIntent":
            return _speak(HELP_TEXT, end=False, reprompt="What would you like to do?")
        if name in ("AMAZON.StopIntent", "AMAZON.CancelIntent"):
            return _speak("OK.")
        if name == "AMAZON.FallbackIntent":
            return _speak(NO_MATCH_TEXT, end=False, reprompt="What would you like to do?")
        return _speak(NO_MATCH_TEXT, end=False, reprompt="What would you like to do?")

    def _do(self, mode: str, ok_text: str, **params) -> dict:
        try:
            self.ble.execute(mode, **params)
        except BleakUnavailable as exc:
            LOGGER.warning("Light command %s failed: %s", mode, exc)
            return _speak("Sorry, I couldn't reach the lights. Please check they have power and are in range.")
        if self.config.get("silent_success", True):
            return {"version": "1.0", "response": {"shouldEndSession": True}}
        return _speak(ok_text)


# --------------------------------------------------------------------------- HTTP service


def load_config(path: Path | None = None) -> dict:
    config = dict(DEFAULTS)
    config_path = path or ROOT / "config.json"
    try:
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            config.update(loaded)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        LOGGER.warning("Could not read %s; using defaults", config_path)
    return config


def make_handler(config: dict, bridge: Bridge):
    class AlexaHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "KSLightBridge/1.0"

        def log_message(self, fmt, *args):
            LOGGER.info("%s %s", self.address_string(), fmt % args)

        def _send(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if path == "/health":
                self._send(200, {
                    "ok": True,
                    "service": "ks-alexa-bridge",
                    "address": config.get("address"),
                    "state": asdict(bridge.ble.known_state()),
                })
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if path != "/alexa":
                self._send(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0 or length > 64 * 1024:
                self._send(400, {"error": "invalid request length"})
                return
            body = self.rfile.read(length)

            if config.get("verify_alexa", True):
                try:
                    payload = verify_alexa_request(self.headers, body, config)
                except AlexaVerificationError as exc:
                    LOGGER.warning("Rejected Alexa request: %s", exc)
                    self._send(400, {"error": "verification failed"})
                    return
                except Exception:
                    LOGGER.exception("Could not verify Alexa request")
                    self._send(400, {"error": "verification failed"})
                    return
            else:
                try:
                    payload = json.loads(body)
                except ValueError:
                    self._send(400, {"error": "invalid json"})
                    return

            try:
                response = bridge.handle_alexa(payload)
            except Exception:
                LOGGER.exception("Unexpected error handling Alexa request")
                response = _speak("Sorry, something went wrong.")
            self._send(200, response)

    return AlexaHandler


def serve(config: dict) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    bridge = Bridge(config)
    httpd = ThreadingHTTPServer((str(config["host"]), int(config["port"])), make_handler(config, bridge))
    httpd.daemon_threads = True
    LOGGER.info("KS Alexa bridge listening on http://%s:%s (light %s)", config["host"], config["port"], config["name"])
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


# --------------------------------------------------------------------------- CLI


def _cli(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = load_config()
    ble = KsBle(config)

    def show(state: LightState) -> int:
        print(json.dumps(asdict(state)))
        return 0

    try:
        if not argv or argv[0] == "serve":
            return serve(config)
        if argv[0] == "state":
            return show(ble.execute("state"))
        if argv[0] == "set":
            if len(argv) < 2:
                print("usage: ks_bridge.py set on|off|<colour>|brightness <n>", file=sys.stderr)
                return 2
            action = argv[1].lower()
            if action == "on":
                return show(ble.execute("on"))
            if action == "off":
                return show(ble.execute("off"))
            if action in ("brightness", "bright") and len(argv) >= 3:
                return show(ble.execute("brightness", level=int(argv[2])))
            if action == "brighten":
                return show(ble.execute("brighter", step=int(config.get("brightness_step", 20))))
            if action == "dim":
                return show(ble.execute("dimmer", step=int(config.get("brightness_step", 20))))
            rgb = resolve_colour(action)
            if rgb is not None:
                return show(ble.execute("colour", rgb=rgb))
            print(f"unknown colour or action: {action}", file=sys.stderr)
            return 2
        print(f"unknown command: {argv[0]}", file=sys.stderr)
        return 2
    except BleakUnavailable as exc:
        print(f"Could not reach the lights: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
