"""Events over both entrances of the integration: each event id fires once.

Runs without Home Assistant installed (the few names ``api.py`` needs are
stubbed)::

    python3 -m unittest discover -s tests
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "car2home"
TOKEN = "token-1"


class _Response:
    def __init__(self, body=None, status=200, text=None, headers=None):
        self.body, self.status, self.text = body, status, text
        self.headers = headers or {}


class _Coordinator:
    """The parts of the real coordinator the views touch."""

    def __init__(self, entry_id="entry-1", token=TOKEN):
        self.entry = types.SimpleNamespace(
            entry_id=entry_id,
            data={
                "tokens": {"phone-1": token},
                "targets": {"car-1": {"vin": "VIN1", "device_slug": "opel_zafira"}},
            },
        )
        self.states = []

    def handle_state(self, frame):
        self.states.append(frame)


def _load_api():
    def module(name, **names):
        mod = types.ModuleType(name)
        mod.__dict__.update(names)
        sys.modules[name] = mod
        return mod

    web = types.SimpleNamespace(
        Response=_Response,
        StreamResponse=_Response,
        Request=object,
        WebSocketResponse=object,
        json_response=lambda body, status=200, headers=None: _Response(
            body, status, headers=headers
        ),
    )
    module("aiohttp", web=web, WSMsgType=types.SimpleNamespace(TEXT=1, ERROR=2))
    module("homeassistant")
    module("homeassistant.components")
    module("homeassistant.components.http", HomeAssistantView=object)
    module("homeassistant.const", Platform=types.SimpleNamespace(
        SENSOR="sensor", BINARY_SENSOR="binary_sensor",
        DEVICE_TRACKER="device_tracker", SWITCH="switch"))
    module("homeassistant.core", HomeAssistant=object)
    package = module("car2home_under_test")
    package.__path__ = [str(ROOT)]
    module("car2home_under_test.coordinator", Car2HomeCoordinator=_Coordinator)
    spec = importlib.util.spec_from_file_location(
        "car2home_under_test.api", ROOT / "api.py"
    )
    api = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = api
    spec.loader.exec_module(api)
    return api


api = _load_api()


class _Request:
    def __init__(self, body, token=TOKEN):
        self.headers = {"Authorization": f"Bearer {token}"}
        self.query = {}
        self._body = body

    async def json(self):
        return json.loads(json.dumps(self._body))


class _Ws:
    def __init__(self):
        self.sent = []

    async def send_json(self, frame):
        self.sent.append(frame)


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.fired = []
        self.coord = _Coordinator()
        self.hass = types.SimpleNamespace(
            data={"car2home": {"entry-1": self.coord, "_ws_view_registered": True}},
            bus=types.SimpleNamespace(
                async_fire=lambda name, data: self.fired.append((name, data))
            ),
        )
        self.ws_view = api.Car2HomeWsView(self.hass)
        self.ingest = api.Car2HomeIngestView(self.hass)

    def post(self, body, token=TOKEN):
        return asyncio.run(self.ingest.post(_Request(body, token)))

    def over_ws(self, frame):
        ws = _Ws()
        asyncio.run(self.ws_view._handle_text(ws, self.coord, json.dumps(frame)))
        return ws.sent

    @staticmethod
    def event(event_id, name="trip_ended", ts=1000):
        return {"event": name, "ts": ts, "data": {"event_id": event_id, "car_id": "car-1"}}

    def batch(self, *ids):
        return {"type": "event", "v": 2, "events": [self.event(i) for i in ids]}

    def test_batch_fires_in_order_with_the_car_and_its_own_time(self):
        body = {"type": "event", "v": 2, "events": [
            self.event("a", "trip_ended", 1000), self.event("b", "parking_detected", 2000)]}
        self.assertEqual(200, self.post(body).status)
        self.assertEqual(["car2home_trip_ended", "car2home_parking_detected"],
                         [name for name, _ in self.fired])
        self.assertEqual("VIN1", self.fired[0][1]["vin"])
        self.assertEqual("opel_zafira", self.fired[0][1]["device_slug"])
        self.assertEqual([1000, 2000], [d["timestamp_ms"] for _, d in self.fired])

    def test_single_event(self):
        self.assertEqual(200, self.post({"type": "event", "v": 2, **self.event("a")}).status)
        self.assertEqual(1, len(self.fired))

    def test_the_same_id_over_both_entrances_fires_once(self):
        self.post(self.batch("a"))
        self.over_ws({"type": "event", "v": 2, **self.event("a")})
        self.over_ws({"type": "event", "v": 2, **self.event("b")})
        self.post(self.batch("b"))
        self.assertEqual(["a", "b"], [d["event_id"] for _, d in self.fired])

    def test_a_repeated_batch_fires_nothing_and_is_accepted(self):
        self.post(self.batch("a", "b"))
        self.assertEqual(200, self.post(self.batch("a", "b")).status)
        self.assertEqual(2, len(self.fired))

    def test_the_answer_says_how_many_events_were_read(self):
        read = lambda answer: answer.headers.get("X-Car2Home-Events")
        self.assertEqual("2", read(self.post(self.batch("a", "b"))))
        self.assertEqual("2", read(self.post(self.batch("a", "b"))), "a repeat was read too")
        self.assertEqual("1", read(self.post({"type": "event", "v": 2, **self.event("c")})))
        self.assertIsNone(read(self.post({"type": "state", "values": {}})))
        self.assertIsNone(read(self.post(self.batch("d"), "other")))

    def test_the_memory_outlives_a_reload_of_the_entry(self):
        self.post(self.batch("a"))
        self.hass.data["car2home"]["entry-1"] = _Coordinator()
        self.post(self.batch("a"))
        self.assertEqual(1, len(self.fired))

    def test_each_pairing_has_its_own_memory(self):
        self.post(self.batch("a"))
        self.hass.data["car2home"]["entry-2"] = _Coordinator("entry-2", "token-2")
        self.post(self.batch("a"), "token-2")
        self.assertEqual(2, len(self.fired))

    def test_an_event_without_an_id_fires_every_time(self):
        frame = {"type": "event", "event": "trip_ended", "data": {}}
        self.over_ws(frame)
        self.over_ws(frame)
        self.assertEqual(2, len(self.fired))

    def test_a_wrong_token_fires_nothing(self):
        self.assertEqual(401, self.post(self.batch("a"), "other").status)
        self.assertEqual([], self.fired)

    def test_the_other_frames_answer_as_before(self):
        self.assertEqual(200, self.post({"type": "state", "values": {}}).status)
        self.assertEqual(1, len(self.coord.states))
        self.assertEqual(400, self.post({"type": "nope"}).status)
        self.assertEqual("pong", self.over_ws({"type": "ping", "seq": 7})[0]["type"])
        self.assertEqual("unknown_type", self.over_ws({"type": "nope"})[0]["code"])

    def test_an_odd_batch_is_accepted_without_firing(self):
        self.assertEqual(200, self.post({"type": "event", "events": [None, {"ts": 1}, []]}).status)
        self.assertEqual([], self.fired)


if __name__ == "__main__":
    unittest.main()
