"""Unit tests for ks_bridge: protocol frames, colour mapping, Alexa intent handling and HTTP."""
from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ks_bridge  # noqa: E402
from ks_bridge import (  # noqa: E402
    Bridge,
    AlexaVerificationError,
    BleakUnavailable,
    LightState,
    KsBle,
    colour_frame,
    describe_colour,
    describe_state,
    make_handler,
    parse_state,
    power_frame,
    resolve_colour,
    validate_cert_chain_url,
)


class FakeBle:
    def __init__(self, state: LightState | None = None, fail: bool = False):
        self.state = state or LightState(on=False, r=255, g=255, b=255, brightness=100)
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail

    def execute(self, mode: str, **params) -> LightState:
        self.calls.append((mode, params))
        if self.fail:
            raise BleakUnavailable("test failure")
        st = self.state
        if mode == "on":
            st = replace(st, on=True)
        elif mode == "off":
            st = replace(st, on=False)
        elif mode == "colour":
            r, g, b = params["rgb"]
            level = st.brightness if st.brightness > 0 else 100
            st = replace(st, on=True, r=r, g=g, b=b, brightness=level)
        elif mode == "brightness":
            level = params["level"]
            st = replace(st, on=level > 0, brightness=level) if level > 0 else replace(st, on=False, brightness=0)
        elif mode == "brighter":
            st = replace(st, on=True, brightness=min(100, (st.brightness or 100) + params.get("step", 20)))
        elif mode == "dimmer":
            st = replace(st, on=True, brightness=max(1, (st.brightness or 100) - params.get("step", 20)))
        self.state = st
        return st

    def known_state(self) -> LightState:
        return self.state


def intent_request(name: str, slots: dict | None = None) -> dict:
    shaped = {}
    for key, value in (slots or {}).items():
        shaped[key] = {"name": key, "value": value}
    return {
        "version": "1.0",
        "session": {
            "application": {"applicationId": "amzn1.ask.skill.test"},
            "user": {"userId": "test"},
        },
        "request": {
            "type": "IntentRequest",
            "requestId": "test",
            "timestamp": "2026-12-27T12:00:00Z",
            "intent": {"name": name, "slots": shaped},
        },
    }


def speech(response: dict) -> str:
    return response["response"]["outputSpeech"]["text"]


class ProtocolTests(unittest.TestCase):
    def test_modern_power_frames(self):
        self.assertEqual(power_frame(True).hex(" "), "5b f0 00 b5")
        self.assertEqual(power_frame(False).hex(" "), "5b 0f 00 b5")

    def test_modern_colour_frame(self):
        self.assertEqual(colour_frame(0x3F, 0x00, 0xFF, 0x23).hex(" "), "5a 00 01 3f 00 ff 00 23 00 a5")

    def test_colour_frame_validation(self):
        with self.assertRaises(ValueError):
            colour_frame(256, 0, 0)
        # brightness is clamped rather than rejected
        self.assertEqual(colour_frame(1, 2, 3, 140)[7], 100)

    def test_legacy_frames(self):
        self.assertEqual(power_frame(True, legacy=True).hex(" "), "7e 04 04 f0 01 01 ff 00 ef")
        self.assertEqual(colour_frame(255, 0, 0, legacy=True).hex(" "), "7e 07 05 03 ff 00 00 00 ef")

    def test_parse_state_real_capture(self):
        # Captured from the user's strip on 27 Dec 2026: on, (63, 0, 255), brightness 35.
        state = parse_state(bytes.fromhex("5f0601f03f00ff00233b005f"))
        self.assertEqual(state, LightState(on=True, r=63, g=0, b=255, brightness=35))

    def test_parse_state_rejects_garbage(self):
        self.assertIsNone(parse_state(b"\x5f\x01\x00\xf5"))
        self.assertIsNone(parse_state(b""))

    def test_parse_state_caps_brightness(self):
        state = parse_state(bytes.fromhex("5f0601f001020300c8005f"))
        self.assertEqual(state.brightness, 100)


class ColourTests(unittest.TestCase):
    def test_presets(self):
        self.assertEqual(resolve_colour("blue"), (0, 0, 255))
        self.assertEqual(resolve_colour("Warm White"), (255, 180, 110))
        self.assertEqual(resolve_colour("cyan"), (0, 255, 255))

    def test_aliases(self):
        self.assertEqual(resolve_colour("warm"), (255, 180, 110))
        self.assertEqual(resolve_colour("light blue"), (0, 255, 255))
        self.assertEqual(resolve_colour("violet"), (170, 0, 255))

    def test_hex(self):
        self.assertEqual(resolve_colour("#FF8800"), (255, 136, 0))
        self.assertEqual(resolve_colour("ff8800"), (255, 136, 0))

    def test_unknown(self):
        self.assertIsNone(resolve_colour("ultraviolet"))
        self.assertIsNone(resolve_colour(None))

    def test_describe(self):
        self.assertEqual(describe_colour((0, 0, 255)), "blue")
        self.assertEqual(describe_colour((63, 0, 255)), "#3F00FF")
        self.assertEqual(describe_state(LightState(False, 0, 0, 255, 35)), "The lights are off.")
        self.assertEqual(describe_state(LightState(True, 0, 0, 255, 35)), "The lights are on, blue, at 35 percent.")


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(ks_bridge.DEFAULTS, silent_success=False)
        self.ble = FakeBle(LightState(on=False, r=0, g=0, b=255, brightness=45))
        self.bridge = Bridge(self.config, ble=self.ble)

    def test_silent_success_is_default(self):
        bridge = Bridge(dict(ks_bridge.DEFAULTS), ble=self.ble)
        response = bridge.handle_alexa(intent_request("TurnOnIntent"))
        self.assertNotIn("outputSpeech", response["response"])
        self.assertTrue(response["response"]["shouldEndSession"])

    def test_launch_keeps_session_open(self):
        response = self.bridge.handle_alexa({"request": {"type": "LaunchRequest"}})
        self.assertFalse(response["response"]["shouldEndSession"])
        self.assertIn("KS Light is ready", speech(response))
        self.assertEqual(self.ble.calls, [])

    def test_turn_on(self):
        response = self.bridge.handle_alexa(intent_request("TurnOnIntent"))
        self.assertEqual(self.ble.calls, [("on", {})])
        self.assertEqual(speech(response), "OK, turning the lights on.")
        self.assertTrue(response["response"]["shouldEndSession"])

    def test_turn_off(self):
        self.bridge.handle_alexa(intent_request("TurnOffIntent"))
        self.assertEqual(self.ble.calls, [("off", {})])

    def test_set_colour(self):
        response = self.bridge.handle_alexa(intent_request("SetColourIntent", {"colour": "blue"}))
        self.assertEqual(self.ble.calls, [("colour", {"rgb": (0, 0, 255)})])
        self.assertEqual(speech(response), "OK, setting the lights to blue.")
        self.assertEqual((self.ble.state.r, self.ble.state.g, self.ble.state.b), (0, 0, 255))
        self.assertTrue(self.ble.state.on)

    def test_set_colour_unknown(self):
        response = self.bridge.handle_alexa(intent_request("SetColourIntent", {"colour": "ultraviolet"}))
        self.assertEqual(self.ble.calls, [])
        self.assertIn("don't know the colour ultraviolet", speech(response))

    def test_set_colour_missing_slot(self):
        response = self.bridge.handle_alexa(intent_request("SetColourIntent", {}))
        self.assertEqual(self.ble.calls, [])
        self.assertIn("don't know the colour", speech(response))

    def test_set_brightness(self):
        response = self.bridge.handle_alexa(intent_request("SetBrightnessIntent", {"brightness": "65"}))
        self.assertEqual(self.ble.calls, [("brightness", {"level": 65})])
        self.assertEqual(speech(response), "OK, brightness set to 65 percent.")

    def test_set_brightness_zero_turns_off(self):
        response = self.bridge.handle_alexa(intent_request("SetBrightnessIntent", {"brightness": "0"}))
        self.assertEqual(self.ble.calls, [("off", {})])
        self.assertEqual(speech(response), "OK, turning the lights off.")

    def test_set_brightness_invalid(self):
        response = self.bridge.handle_alexa(intent_request("SetBrightnessIntent", {"brightness": "banana"}))
        self.assertEqual(self.ble.calls, [])
        self.assertIn("between 1 and 100 percent", speech(response))

        response = self.bridge.handle_alexa(intent_request("SetBrightnessIntent", {"brightness": "150"}))
        self.assertEqual(self.ble.calls, [])
        self.assertIn("between 1 and 100 percent", speech(response))

    def test_brighten_and_dim(self):
        self.bridge.handle_alexa(intent_request("BrightenIntent"))
        self.assertEqual(self.ble.calls, [("brighter", {"step": 20})])
        self.bridge.handle_alexa(intent_request("DimIntent"))
        self.assertEqual(self.ble.calls[-1], ("dimmer", {"step": 20}))

    def test_get_state(self):
        self.ble.state = LightState(True, 0, 0, 255, 35)
        response = self.bridge.handle_alexa(intent_request("GetStateIntent"))
        self.assertEqual(speech(response), "The lights are on, blue, at 35 percent.")

    def test_help_and_stop(self):
        response = self.bridge.handle_alexa(intent_request("AMAZON.HelpIntent"))
        self.assertFalse(response["response"]["shouldEndSession"])
        self.assertIn("turn on the lights", speech(response))
        response = self.bridge.handle_alexa(intent_request("AMAZON.StopIntent"))
        self.assertEqual(speech(response), "OK.")

    def test_unknown_intent(self):
        response = self.bridge.handle_alexa(intent_request("SomethingElse"))
        self.assertFalse(response["response"]["shouldEndSession"])
        self.assertIn("didn't understand", speech(response))

    def test_ble_failure_is_spoken(self):
        self.ble.fail = True
        response = self.bridge.handle_alexa(intent_request("TurnOnIntent"))
        self.assertIn("couldn't reach the lights", speech(response))

    def test_session_ended_and_exception(self):
        for rtype in ("SessionEndedRequest", "System.ExceptionEncountered"):
            response = self.bridge.handle_alexa({"request": {"type": rtype}})
            self.assertTrue(response["response"]["shouldEndSession"])
            self.assertNotIn("outputSpeech", response["response"])


class CertUrlTests(unittest.TestCase):
    def test_valid(self):
        validate_cert_chain_url("https://s3.amazonaws.com/echo.api/echo-api-cert.pem")

    def test_invalid(self):
        for url in (
            None,
            "",
            "http://s3.amazonaws.com/echo.api/echo-api-cert.pem",
            "https://evil.example.com/echo.api/echo-api-cert.pem",
            "https://s3.amazonaws.com.evil.example.com/echo.api/x.pem",
            "https://s3.amazonaws.com/other/echo-api-cert.pem",
            "https://s3.amazonaws.com:8443/echo.api/echo-api-cert.pem",
        ):
            with self.assertRaises(AlexaVerificationError, msg=str(url)):
                validate_cert_chain_url(url)


class HttpTests(unittest.TestCase):
    def setUp(self):
        config = dict(ks_bridge.DEFAULTS, verify_alexa=False, silent_success=False)
        self.ble = FakeBle(LightState(on=False, r=0, g=0, b=255, brightness=45))
        bridge = Bridge(config, ble=self.ble)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, bridge))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def test_health(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as response:
            data = json.loads(response.read())
        self.assertTrue(data["ok"])
        self.assertEqual(data["state"]["b"], 255)

    def test_alexa_post(self):
        body = json.dumps(intent_request("TurnOnIntent")).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/alexa",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            data = json.loads(response.read())
        self.assertEqual(data["response"]["outputSpeech"]["text"], "OK, turning the lights on.")
        self.assertEqual(self.ble.calls, [("on", {})])

    def test_unknown_path(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/nope", timeout=5)
        self.assertEqual(caught.exception.code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
