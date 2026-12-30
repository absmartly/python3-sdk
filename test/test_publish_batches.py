import json
import unittest

from requests import HTTPError, Response

from sdk.absmartly import ABsmartly
from sdk.context_config import ContextConfig
from sdk.json.context_data import ContextData


class PublishBatchesTest(unittest.TestCase):
    def setUp(self):
        sdk = ABsmartly.create("https://example.invalid", "key", "app", "dev")
        self.addCleanup(sdk.client.executor.shutdown)
        self.client = sdk.client
        self.client.http_client.put = self.put
        config = ContextConfig()
        config.units = {"user": "a", "session": "b"}
        config.publish_delay = -1
        config.refresh_interval = 0
        data = ContextData()
        data.experiments = []
        self.context = sdk.create_context_with(config, data)
        self.requests = []
        self.sizes = []
        self.respond = lambda names: 200

    def put(self, url, query, headers, body):
        event = json.loads(body)
        names = [entry["name"] for key in ("exposures", "goals")
                 for entry in event.get(key, [])]
        self.requests.append(names)
        self.sizes.append(len(body))
        response = Response()
        response.status_code = self.respond(names)
        response._content = b"{}" if response.ok else b"<html></html>"
        return response

    def test_outage(self):
        def respond(names):
            if len(self.requests) == 1:
                return 401
            return 413 if self.sizes[-1] > 10 << 20 else 200

        self.respond = respond
        properties = {"value": "😄" * 450000}
        self.context.track("first", properties)
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 1)
        self.context.track("second", properties)
        self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 0)
        self.assertEqual(self.requests, [["first"], ["first"], ["second"]])

    def test_partial_failure(self):
        self.context.get_treatment("exposure")
        for name in ("a", "b", "c"):
            self.context.track(name, {})

        def respond(names):
            if len(self.requests) == 1:
                return 413
            if len(self.requests) == 3:
                self.context.track("during", {})
                return 401
            return 200

        self.respond = respond
        with self.assertRaises(HTTPError) as error:
            self.context.publish()
        self.assertEqual(error.exception.response.status_code, 401)
        self.assertEqual(self.context.get_pending_count(), 3)
        self.context.close()
        self.assertEqual(self.requests, [
            ["exposure", "a", "b", "c"], ["exposure", "a"],
            ["b", "c"], ["b", "c", "during"]])

    def test_fanout(self):
        for i in range(4501):
            self.context.track(str(i), {})
        self.context.close()
        self.assertEqual([len(batch) for batch in self.requests], [4500, 1])
        self.assertEqual(self.requests[-1], ["4500"])

    def test_local_limits(self):
        self.context.track("edge", {"value": ""})
        self.context.publish()
        size = (10 << 20) - self.sizes[0]
        self.context.track("edge", {"value": "x" * size})
        self.context.track("edge", {"value": "x" * (size + 1)})
        self.context.track("ok", {})
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.context.close()
        self.assertEqual(self.context.get_pending_count(), 1)
        self.assertEqual(self.requests, [["edge"], ["edge"], ["ok"]])
        self.assertEqual(self.sizes[1], 10 << 20)
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.context.publish()
        self.assertEqual(len(self.requests), 3)

    def test_target_includes_metadata(self):
        self.context.set_attribute("value", "x" * (1 << 20))
        for name in ("a", "b"):
            self.context.track(name, {"value": "x" * (4 << 20)})
        self.context.publish()
        self.assertEqual(self.requests, [["a"], ["b"]])
        for size in self.sizes:
            self.assertGreater(size, 5 << 20)
            self.assertLessEqual(size, 9 << 20)

    def test_rejected_single(self):
        for name in ("a", "bad", "c", "d"):
            self.context.track(name, {})
        self.respond = lambda names: 413 if "bad" in names else 200
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 1)
        self.respond = lambda names: 200
        self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 0)
        self.assertEqual(self.requests, [
            ["a", "bad", "c", "d"], ["a", "bad"], ["a"],
            ["bad"], ["c"], ["d"], ["bad"]])

    def test_bounded_rejection(self):
        for i in range(64):
            self.context.track(str(i), {})
        self.respond = lambda names: 413
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 64)
        self.assertEqual(len(self.requests), 8)

    def test_reuse_server_limit(self):
        for i in range(16):
            self.context.track(str(i), {})
        self.respond = lambda names: 413 if len(names) > 4 else 200
        self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 0)
        self.assertEqual([len(batch) for batch in self.requests], [16, 8, 4, 4, 4, 4])

    def test_custom_serializer(self):
        class CustomSerializer(type(self.client.serializer)):
            pass

        self.client.serializer = CustomSerializer()
        self.respond = lambda names: 413
        self.context.track("a", {})
        self.context.track("b", {})
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 2)
        self.assertEqual(self.requests, [["a", "b"]])

    def test_recovery_partitions(self):
        for rejected in range(32):
            with self.subTest(mask=rejected):
                names = [f"{rejected}-{i}" for i in range(5)]
                for name in names[:2]:
                    self.context.get_treatment(name)
                for name in names[2:]:
                    self.context.track(name, {})

                delivered = []

                def respond(batch):
                    if any(rejected & (1 << names.index(name)) for name in batch):
                        return 413
                    delivered.extend(batch)
                    return 200

                self.respond = respond
                if rejected:
                    with self.assertRaises(HTTPError):
                        self.context.publish()
                else:
                    self.context.publish()
                self.assertEqual(self.context.get_pending_count(), 5 - len(delivered))
                self.respond = lambda batch: delivered.extend(batch) or 200
                self.context.publish()
                self.assertEqual(self.context.get_pending_count(), 0)
                self.assertCountEqual(delivered, names)

    def test_response_decoder_failure_after_confirmation(self):
        def fail(*args):
            raise RuntimeError("decoder failed")

        self.client.deserializer.deserialize = fail
        self.context.track("accepted", {})
        with self.assertRaisesRegex(RuntimeError, "decoder failed"):
            self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 0)
        self.context.publish()
        self.assertEqual(self.requests, [["accepted"]])
