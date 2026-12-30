import gzip
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

from sdk.absmartly import ABsmartly
from sdk.context_config import ContextConfig
from sdk.context_event_logger import ContextEventLogger, EventType
from sdk.default_http_client import DefaultHTTPClient
from sdk.default_http_client_config import DefaultHTTPClientConfig
from sdk.json.publish_event import PublishEvent
from test.accept_encoding import accepts
from test import brotli_support
from test.brotli_support import requires_brotli, without_brotli


RECORDED = []
CONTEXT = {"experiments": []}
ENCODINGS = ["identity"]
INVALID_BR = None
WRITE_BR = None


def _negotiate(accept_encoding):
    for coding in ENCODINGS:
        if coding == "identity" or accepts(accept_encoding, coding):
            return coding
    return "identity"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        headers = {k.lower(): v for k, v in self.headers.items()}
        served = _negotiate(headers.get("accept-encoding"))
        RECORDED.append({
            "method": "GET",
            "path": self.path,
            "headers": headers,
            "body": None,
            "served": served,
        })
        payload = json.dumps(CONTEXT).encode("utf-8")
        if INVALID_BR is not None and served == "br":
            payload = INVALID_BR
        elif served == "br":
            try:
                import brotlicffi as brotli
            except ImportError:
                import brotli
            payload = brotli.compress(payload)
        elif served == "gzip":
            payload = gzip.compress(payload)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if served != "identity":
            self.send_header("Content-Encoding", served)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_PUT(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        RECORDED.append({
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": json.loads(raw.decode("utf-8")) if raw else None,
        })
        payload = WRITE_BR if WRITE_BR is not None else b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if WRITE_BR is not None:
            self.send_header("Content-Encoding", "br")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


    do_POST = do_PUT

class RecordingLogger(ContextEventLogger):
    def __init__(self):
        self.events = []
        self.error_logged = threading.Event()
        self.ready_logged = threading.Event()

    def handle_event(self, event_type, data):
        self.events.append((event_type, data))
        if event_type == EventType.ERROR:
            self.error_logged.set()
        elif event_type == EventType.READY:
            self.ready_logged.set()


class LocalServerIntegrationTest(unittest.TestCase):
    """Hermetic integration test: a real local HTTP server on an ephemeral port,
    driven by the public SDK API so the real DefaultHTTPClient makes GET/PUT
    /context calls matching the wire contract."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        RECORDED.clear()
        CONTEXT.clear()
        CONTEXT["experiments"] = []
        ENCODINGS[:] = ["identity"]
        global INVALID_BR, WRITE_BR
        INVALID_BR = None
        WRITE_BR = None

    def test_real_get_and_put_context(self):
        sdk = ABsmartly.create(
            endpoint=self.base_url,
            api_key="test-api-key",
            application="website",
            environment="dev",
        )

        context_config = ContextConfig()
        context_config.units = {"user_id": "123456789"}

        context = sdk.create_context(context_config)
        context.wait_until_ready()

        get_reqs = [r for r in RECORDED if r["method"] == "GET"]
        self.assertTrue(len(get_reqs) >= 1, "expected a GET /context")
        get = get_reqs[0]
        parsed = urlparse(get["path"])
        self.assertEqual(parsed.path, "/context")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get("application"), ["website"])
        self.assertEqual(qs.get("environment"), ["dev"])

        context.track("payment", {"value": 99})
        context.publish()

        put_reqs = [r for r in RECORDED if r["method"] == "PUT"]
        self.assertTrue(len(put_reqs) >= 1, "expected a PUT /context")
        put = put_reqs[0]
        self.assertEqual(urlparse(put["path"]).path, "/context")

        h = put["headers"]
        self.assertEqual(h.get("x-api-key"), "test-api-key")
        self.assertEqual(h.get("x-application"), "website")
        self.assertEqual(h.get("x-environment"), "dev")
        self.assertEqual(h.get("x-application-version"), "0")
        self.assertTrue(h.get("x-agent"))
        self.assertIn("application/json", h.get("content-type", ""))
        self.assertEqual(get["headers"].get("accept-encoding"),
                         h.get("accept-encoding"))
        self.assertEqual(brotli_support.INSTALLED,
                         accepts(h.get("accept-encoding"), "br"))

        DefaultHTTPClient(DefaultHTTPClientConfig()).post(
            self.base_url + "/context", {}, {}, bytearray(b'{"probe": "sdk-post"}'))
        requests.post(self.base_url + "/context", data=b"{}", timeout=5)
        post, baseline = [r for r in RECORDED if r["method"] == "POST"]
        self.assertEqual(baseline["headers"].get("accept-encoding"),
                         post["headers"].get("accept-encoding"))
        self.assertEqual(brotli_support.INSTALLED,
                         accepts(post["headers"].get("accept-encoding"), "br"))
        self.assertEqual({"probe": "sdk-post"}, post["body"])

        body = put["body"]
        self.assertIn("hashed", body)
        self.assertIsInstance(body["units"], list)
        self.assertTrue(len(body["units"]) > 0)
        self.assertIn("type", body["units"][0])
        self.assertIn("uid", body["units"][0])
        self.assertIn("publishedAt", body)
        self.assertIsInstance(body["publishedAt"], int)
        self.assertIn("goals", body)
        self.assertTrue(len(body["goals"]) > 0)
        self.assertEqual(body["goals"][0]["name"], "payment")

        context.close()

    def test_oversize_publish_and_close_retain_events_without_http(self):
        for kind in ("event", "metadata"):
            with self.subTest(kind=kind):
                context = self._create_context()
                context.publish_delay = -1
                value = ["x" * (10 << 20)]
                if kind == "metadata":
                    context.set_attribute("large", value)
                    names = ["first", "second"]
                    for name in names:
                        context.track(name, {})
                else:
                    names = ["large"]
                    context.track("large", {"value": value})
                before = len(RECORDED)
                for send in (context.publish, context.close):
                    with self.assertRaisesRegex(ValueError, f"Publish {kind} exceeds"):
                        send()
                    self.assertEqual(len(RECORDED), before)
                    self.assertEqual(context.get_pending_count(), len(names))
                value.clear()
                context.close()
                self.assertEqual(context.get_pending_count(), 0)
                self.assertEqual([goal["name"] for request in RECORDED[before:]
                                  for goal in request["body"]["goals"]], names)

    @requires_brotli
    def test_http_put_and_post_decode_brotli_acknowledgements(self):
        from urllib3.response import brotli

        global WRITE_BR
        payload = {"experiments": [self._experiment("ack", 1, [1, 0, 0])]}
        WRITE_BR = brotli.compress(json.dumps(payload).encode("utf-8"))
        sdk = ABsmartly.create(endpoint=self.base_url, api_key="test-api-key",
                               application="website", environment="dev")
        acknowledgement = sdk.client.publish(PublishEvent()).result(timeout=10)
        self.assertEqual("ack", acknowledgement.experiments[0].name)
        response = sdk.client.http_client.post(
            self.base_url + "/context", {}, {}, bytearray(b"{}"))
        response.raise_for_status()
        self.assertEqual(payload, response.json())
        self.assertEqual(["PUT", "POST"], [r["method"] for r in RECORDED])

    @requires_brotli
    def test_mislabeled_brotli_publish_without_logger_raises_and_requeues(self):
        global WRITE_BR
        context = self._create_context()
        context.track("payment", {"value": 99})
        WRITE_BR = b'{"experiments": []}'
        with self.assertRaises(requests.exceptions.ContentDecodingError):
            context.publish()
        self.assertEqual(1, context.get_pending_count())
        WRITE_BR = None
        context.publish()
        context.close()
        writes = [r["body"]["goals"] for r in RECORDED if r["method"] == "PUT"]
        self.assertEqual(2, len(writes))
        self.assertEqual(writes[0], writes[1])

    @requires_brotli
    def test_mislabeled_brotli_publish_response_requeues_goal(self):
        global WRITE_BR
        logger = RecordingLogger()
        context = self._create_context(logger)
        self.assertTrue(logger.ready_logged.wait(timeout=10))
        context.track("payment", {"value": 99})

        WRITE_BR = b'{"experiments": []}'
        with self.assertRaises(requests.exceptions.ContentDecodingError) as raised:
            context.publish_async().result(timeout=10)
        errors = [data for event, data in logger.events
                  if event == EventType.ERROR]
        self.assertEqual([raised.exception], errors)
        self.assertEqual(1, sum(r["method"] == "PUT" for r in RECORDED))

        WRITE_BR = None
        context.publish_async().result(timeout=10)
        context.close()
        writes = [r["body"] for r in RECORDED if r["method"] == "PUT"]
        self.assertEqual(2, len(writes))
        goal, = writes[0]["goals"]
        self.assertEqual("payment", goal["name"])
        self.assertEqual({"value": 99}, goal["properties"])
        self.assertEqual(writes[0]["goals"], writes[1]["goals"])

    def test_caller_nulls_reach_the_wire_and_null_fields_do_not(self):
        # A real PUT /context: nulls inside attribute values and goal
        # properties are sent as given; a goal without properties and an
        # attribute whose whole value is None carry no such field.
        sdk = ABsmartly.create(
            endpoint=self.base_url,
            api_key="test-api-key",
            application="website",
            environment="dev",
        )
        context_config = ContextConfig()
        context_config.units = {"user_id": "123456789"}
        context = sdk.create_context(context_config)
        context.wait_until_ready()
        context.set_attribute("profile", {"city": None, "tags": [None, "a"]})
        context.set_attribute("cleared", None)
        context.track("purchase", {"amount": None, "order": {"coupon": None}})
        context.track("signup", None)
        context.publish()

        body = [r for r in RECORDED if r["method"] == "PUT"][0]["body"]
        attributes = {a["name"]: a for a in body["attributes"]}
        self.assertEqual({"city": None, "tags": [None, "a"]},
                         attributes["profile"]["value"])
        self.assertNotIn("value", attributes["cleared"])
        goals = {g["name"]: g for g in body["goals"]}
        self.assertEqual({"amount": None, "order": {"coupon": None}},
                         goals["purchase"]["properties"])
        self.assertNotIn("properties", goals["signup"])
        context.close()

    def test_holdouts_over_real_get_and_put(self):
        # session_id e791e240... is in arm 0 (held out) of a [0.1, 0.9]
        # holdout with seeds 13/111, and in variant 1 of the experiments.
        def experiment(id, name, holdout_ids):
            return {
                "id": id, "name": name, "iteration": 1,
                "unitType": "session_id", "seedHi": 100, "seedLo": 200,
                "split": [0.5, 0.5], "trafficSeedHi": 1, "trafficSeedLo": 2,
                "trafficSplit": [0, 1], "fullOnVariant": 0,
                "applications": [{"name": "website"}],
                "variants": [{"name": "A", "config": None},
                             {"name": "B", "config": None}],
                "audienceStrict": False, "audience": None,
                "holdoutIds": holdout_ids,
            }

        CONTEXT["experiments"] = [experiment(1, "exp_covered", [11]),
                                  experiment(2, "exp_plain", None)]
        CONTEXT["holdouts"] = [{
            "id": 11, "name": "holdout_a", "unitType": "session_id",
            "iteration": 1, "seedHi": 13, "seedLo": 111, "split": [0.1, 0.9],
            "futureField": {"x": [1]},
        }]
        sdk = ABsmartly.create(endpoint=self.base_url, api_key="test-api-key",
                               application="website", environment="dev")
        config = ContextConfig()
        config.units = {"session_id": "e791e240fcd3df7d238cfc285f475e8152fcc0ec"}
        config.publish_delay = -1
        context = sdk.create_context(config)
        context.wait_until_ready()

        self.assertEqual(0, context.get_treatment("exp_covered"))
        self.assertEqual(1, context.get_treatment("exp_plain"))
        context.publish()

        body = [r for r in RECORDED if r["method"] == "PUT"][0]["body"]
        self.assertEqual(
            [(11, "holdout_a", 0, True), (2, "exp_plain", 1, True)],
            [(e["id"], e["name"], e["variant"], e["assigned"])
             for e in body["exposures"]])
        context.close()

    def test_switchback_exposure_time_over_real_put(self):
        # A read just before a period boundary publishes the time that chose
        # the period, even when the clock has crossed the boundary by the
        # time the exposure is queued.
        hour = 3_600_000
        anchor = 1_767_225_600_000

        class Clock:
            def __init__(self):
                self.reads = [anchor + hour - 1]

            def millis(self):
                return self.reads.pop(0) if self.reads else anchor + hour

        experiment = {
            "id": 7, "name": "exp_sb", "iteration": 1, "unitType": "store_id",
            "seedHi": -5, "seedLo": -7, "split": [0.5, 0.5],
            "trafficSeedHi": 1, "trafficSeedLo": 2, "trafficSplit": [0, 1],
            "fullOnVariant": 0, "applications": [{"name": "website"}],
            "variants": [{"name": "A", "config": None},
                         {"name": "B", "config": None}],
            "audienceStrict": False, "audience": None,
            "randomizationType": "switchback",
            "switchbackClusters": {"store_id": "store_key"},
            "switchbackStartAt": anchor, "switchbackPeriodMs": hour,
        }
        CONTEXT["experiments"] = [experiment]
        sdk = ABsmartly.create(endpoint=self.base_url, api_key="test-api-key",
                               application="website", environment="dev")
        config = ContextConfig()
        config.units = {"store_id": "e791e240fcd3df7d238cfc285f475e8152fcc0ec"}
        context = sdk.create_context(config)
        context.wait_until_ready()
        clock = Clock()
        context.clock = clock
        clock.reads = [anchor]
        context.set_attribute("store_key", "store-42")
        clock.reads = [anchor + hour - 1]
        # Period 0 of "store-42" under seed (-5, -7) draws 0, period 1 draws 1.
        self.assertEqual(0, context.get_treatment("exp_sb"))
        context.publish()

        body = [r for r in RECORDED if r["method"] == "PUT"][0]["body"]
        self.assertEqual(
            [(7, "exp_sb", "store_id", 0, anchor + hour - 1)],
            [(e["id"], e["name"], e["unit"], e["variant"], e["exposedAt"])
             for e in body["exposures"]])
        context.close()

    def test_switchback_periods_over_real_get_and_put(self):
        # A switchback payload received over GET is served per period: the
        # same store reads arm 0 in period 0 and arm 1 in period 1, and both
        # are published. A unit experiment would stay on one arm.
        hour = 3_600_000
        anchor = 1_767_225_600_000
        CONTEXT["experiments"] = [{
            "id": 7, "name": "exp_sb", "iteration": 1, "unitType": "store_id",
            "seedHi": -5, "seedLo": -7, "split": [0.5, 0.5],
            "trafficSeedHi": 1, "trafficSeedLo": 2, "trafficSplit": [0, 1],
            "fullOnVariant": 0, "applications": [{"name": "website"}],
            "variants": [{"name": "A", "config": None},
                         {"name": "B", "config": None}],
            "audienceStrict": False, "audience": None,
            "randomizationType": "switchback",
            "switchbackClusters": {"store_id": "store_key"},
            "switchbackStartAt": anchor, "switchbackPeriodMs": hour,
        }]

        class Clock:
            now = anchor

            def millis(self):
                return self.now

        sdk = ABsmartly.create(endpoint=self.base_url, api_key="test-api-key",
                               application="website", environment="dev")
        config = ContextConfig()
        config.units = {"store_id": "e791e240fcd3df7d238cfc285f475e8152fcc0ec"}
        config.publish_delay = -1
        context = sdk.create_context(config)
        context.wait_until_ready()
        clock = context.clock = Clock()
        context.set_attribute("store_key", "store-42")
        clock.now = anchor + hour - 1
        first = context.get_treatment("exp_sb")
        clock.now = anchor + hour
        second = context.get_treatment("exp_sb")
        context.publish()

        self.assertEqual((0, 1), (first, second))
        body = [r for r in RECORDED if r["method"] == "PUT"][0]["body"]
        self.assertEqual(
            [(0, anchor + hour - 1), (1, anchor + hour)],
            [(e["variant"], e["exposedAt"]) for e in body["exposures"]])
        context.close()

    def test_contains_audience_over_real_get_and_put(self):
        # A strict audience using `contains`, received over GET, matches:
        # the unit gets its assigned variant and the exposure records no
        # audience mismatch.
        CONTEXT["experiments"] = [{
            "id": 3, "name": "exp_gold", "iteration": 1,
            "unitType": "session_id", "seedHi": 100, "seedLo": 200,
            "split": [0.5, 0.5], "trafficSeedHi": 1, "trafficSeedLo": 2,
            "trafficSplit": [0, 1], "fullOnVariant": 0,
            "applications": [{"name": "website"}],
            "variants": [{"name": "A", "config": None},
                         {"name": "B", "config": None}],
            "audienceStrict": True,
            "audience": json.dumps({"filter": [{"contains": [
                {"var": "tags"}, {"value": "gold"}]}]}),
        }]
        sdk = ABsmartly.create(endpoint=self.base_url, api_key="test-api-key",
                               application="website", environment="dev")
        config = ContextConfig()
        config.units = {"session_id": "e791e240fcd3df7d238cfc285f475e8152fcc0ec"}
        config.publish_delay = -1
        context = sdk.create_context(config)
        context.wait_until_ready()
        context.set_attribute("tags", ["gold"])
        self.assertEqual(1, context.get_treatment("exp_gold"))
        context.publish()

        body = [r for r in RECORDED if r["method"] == "PUT"][0]["body"]
        self.assertEqual(
            [(3, 1, True, False)],
            [(e["id"], e["variant"], e["assigned"], e["audienceMismatch"])
             for e in body["exposures"]])
        context.close()

    def _compressed_context_round(self, encodings, expected_served):
        ENCODINGS[:] = encodings
        CONTEXT["experiments"] = [
            self._experiment("exp_compressed", 1, [0, 1, 0])]
        context = self._create_context()
        self.assertFalse(context.is_failed())
        self._assert_assignment(context, 1, 1)

        CONTEXT["experiments"] = [
            self._experiment("exp_compressed", 2, [0, 0, 1])]
        context.refresh_async().result(timeout=10)
        self._assert_assignment(context, 2, 2)
        context.close()

        gets = [r for r in RECORDED if r["method"] == "GET"]
        self.assertEqual(2, len(gets))
        self.assertEqual([expected_served] * 2, [g["served"] for g in gets])
        return [g["headers"].get("accept-encoding") for g in gets]

    @staticmethod
    def _experiment(name, iteration, split):
        # A one-sided split decides the variant, so it tells which context
        # body the SDK decoded; the new iteration makes refresh reassign.
        # Variant C is neither the control fallback nor iteration 1's
        # variant, and only it defines `refreshed`.
        return {
            "id": 1, "name": name, "iteration": iteration,
            "unitType": "user_id", "seedHi": 0, "seedLo": 0, "split": split,
            "trafficSeedHi": 0, "trafficSeedLo": 0, "trafficSplit": [0, 1],
            "fullOnVariant": 0, "applications": [{"name": "website"}],
            "variants": [{"name": "A", "config": None},
                         {"name": "B", "config": None},
                         {"name": "C", "config": '{"refreshed": true}'}],
        }

    def _assert_assignment(self, context, iteration, variant):
        self.assertEqual(["exp_compressed"], context.get_experiments())
        self.assertEqual(iteration, context.get_data().experiments[0].iteration)
        self.assertEqual(variant, context.peek_treatment("exp_compressed"))
        self.assertIs(variant == 2,
                      context.peek_variable_value("refreshed", False))

    @requires_brotli
    def test_context_fetch_negotiates_and_decodes_brotli(self):
        # The cross-SDK contextFetchBrotli probe.
        for header in self._compressed_context_round(
                ["br", "gzip", "identity"], "br"):
            self.assertTrue(accepts(header, "br"), header)

    def test_context_fetch_negotiates_and_decodes_gzip(self):
        self._compressed_context_round(["gzip", "identity"], "gzip")

    def _create_context(self, event_logger=None):
        sdk = ABsmartly.create(
            endpoint=self.base_url,
            api_key="test-api-key",
            application="website",
            environment="dev",
            event_logger=event_logger,
        )
        context_config = ContextConfig()
        context_config.units = {"user_id": "123456789"}
        context = sdk.create_context(context_config)
        # Bounded, so a fetch that never settles fails the test instead of
        # hanging the run.
        context.wait_until_ready_async().result(timeout=10)
        return context

    @requires_brotli
    def test_context_fetch_of_a_corrupt_br_body_fails_the_context(self):
        for body in (b'not brotli', b'{"experiments": []}'):
            with self.subTest(body=body):
                self._check_bad_br_create(body)

    def _check_bad_br_create(self, body):
        RECORDED.clear()
        global INVALID_BR
        INVALID_BR = body
        ENCODINGS[:] = ["br", "gzip", "identity"]
        logger = RecordingLogger()
        context = self._create_context(logger)
        self.assertTrue(context.is_ready())
        self.assertTrue(context.is_failed())
        self.assertIsInstance(context.ready_error,
                              requests.exceptions.ContentDecodingError)
        self.assertTrue(logger.error_logged.wait(timeout=10))
        self.assertEqual([(EventType.ERROR, context.ready_error)], logger.events)
        CONTEXT["experiments"] = [
            self._experiment("exp_compressed", 1, [0, 1, 0])]
        INVALID_BR = None
        context.refresh_async().result(timeout=10)
        self.assertFalse(context.is_failed())
        self.assertIsNone(context.ready_error)
        self._assert_assignment(context, 1, 1)
        self.assertEqual([EventType.ERROR, EventType.REFRESH],
                         [event for event, _ in logger.events])
        self.assertEqual(["br", "br"], [r["served"] for r in RECORDED
                                        if r["method"] == "GET"])
        context.close()

    @requires_brotli
    def test_refresh_of_a_corrupt_br_body_raises_and_keeps_the_data(self):
        for body in (b'not brotli', b'{"experiments": []}'):
            with self.subTest(body=body):
                self._check_bad_br_refresh(body)

    def _check_bad_br_refresh(self, body):
        RECORDED.clear()
        global INVALID_BR
        INVALID_BR = None
        ENCODINGS[:] = ["br", "gzip", "identity"]
        CONTEXT["experiments"] = [
            self._experiment("exp_compressed", 1, [0, 1, 0])]
        logger = RecordingLogger()
        context = self._create_context(logger)
        self.assertTrue(logger.ready_logged.wait(timeout=10))
        self._assert_assignment(context, 1, 1)

        INVALID_BR = body
        CONTEXT["experiments"] = [
            self._experiment("exp_compressed", 2, [0, 0, 1])]
        with self.assertRaises(requests.exceptions.ContentDecodingError) as raised:
            context.refresh_async().result(timeout=10)
        self.assertEqual([EventType.READY, EventType.ERROR],
                         [event for event, _ in logger.events])
        self.assertIs(raised.exception, logger.events[-1][1])
        self.assertFalse(context.is_failed())
        self._assert_assignment(context, 1, 1)
        INVALID_BR = None
        context.refresh_async().result(timeout=10)
        self.assertEqual([EventType.READY, EventType.ERROR, EventType.REFRESH],
                         [event for event, _ in logger.events])
        self.assertEqual(['br', 'br', 'br'], [r['served'] for r in RECORDED
                                               if r['method'] == 'GET'])
        self._assert_assignment(context, 2, 2)
        context.close()

    @without_brotli
    def test_plain_install_falls_back_to_gzip(self):
        for header in self._compressed_context_round(
                ["br", "gzip", "identity"], "gzip"):
            self.assertFalse(accepts(header, "br"), header)

    def test_context_fetch_without_content_encoding(self):
        self._compressed_context_round(["identity"], "identity")


if __name__ == "__main__":
    unittest.main()
