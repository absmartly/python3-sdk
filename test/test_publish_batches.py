import json
import unittest
from concurrent.futures import Future
from unittest.mock import patch

from requests import HTTPError, Response

from sdk.absmartly import ABsmartly
from sdk.context_config import ContextConfig
from sdk.context_event_logger import EventType
from sdk.json.context_data import ContextData


class PublishBatchesTest(unittest.TestCase):
    def setUp(self):
        self.sdk = ABsmartly.create("https://example.invalid", "key", "app", "dev")
        self.client = self.sdk.client
        self.addCleanup(self.client.executor.shutdown)
        self.client.http_client.put = self.put
        config = ContextConfig()
        config.units = {"user": "a", "session": "b"}
        config.publish_delay = -1
        config.refresh_interval = 0
        data = ContextData()
        data.experiments = []
        self.context = self.sdk.create_context_with(config, data)
        self.requests = []
        self.sizes = []
        self.respond = lambda names: 200
        self.logged = []
        self.context.event_logger = self

    def handle_event(self, kind, event):
        if kind == EventType.PUBLISH:
            self.logged.append([item.name for item in
                                (event.exposures or []) + (event.goals or [])])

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
        self.assertEqual(self.logged, [["first"], ["second"]])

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
        self.assertEqual(self.logged, [["exposure", "a"]])
        self.context.close()
        self.assertEqual(self.logged, [["exposure", "a"], ["b", "c", "during"]])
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

    def test_batch_fitting_exactly_at_target_stays_together(self):
        def publish_pair(padding):
            self.context.track("first", {"value": padding})
            self.context.track("second", {})
            self.context.publish()

        publish_pair("")
        publish_pair("x" * ((9 << 20) - self.sizes[0]))
        self.assertEqual(self.requests, [["first", "second"], ["first", "second"]])
        self.assertEqual(self.sizes[1], 9 << 20)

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
            self.context.publish_async().result(timeout=10)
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

    def test_repeated_rejections_preserve_progress_and_logs(self):
        self.respond = lambda names: 413 if any(name.startswith("bad") for name in names) else 200
        self.context.get_treatment("bad1")
        self.context.get_treatment("ok1")
        self.context.track("bad2", {})
        self.context.track("ok2", {})
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.assertEqual(self.logged, [["ok1"], ["ok2"]])
        for i in range(3):
            self.context.get_treatment(f"exp{i}")
            self.context.track(f"goal{i}", {})
            with self.assertRaises(HTTPError):
                self.context.publish()
            self.assertEqual(self.context.get_pending_count(), 2)
        self.respond = lambda names: 200
        self.context.publish()
        self.assertEqual([name for batch in self.logged for name in batch], [
            "ok1", "ok2", "exp0", "goal0", "exp1", "goal1", "exp2", "goal2", "bad2", "bad1"])

    def test_recovery_budget_counts_successes(self):
        delivered = []

        def respond(names):
            if any(int(name) % 2 == 0 for name in names):
                return 413
            delivered.extend(names)
            return 200

        self.respond = respond
        for i in range(1000):
            self.context.track(str(i), {})
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.assertLessEqual(len(self.requests), 33)
        self.assertTrue(delivered)
        self.assertEqual(self.context.get_pending_count(), 1000 - len(delivered))
        self.respond = lambda names: delivered.extend(names) or 200
        self.context.publish()
        self.assertCountEqual(delivered, [str(i) for i in range(1000)])

    def test_recovers_batch_size_after_large_pair(self):
        accepted = []

        def respond(batch):
            if "big1" in batch and "big2" in batch:
                return 413
            accepted.append(batch)
            return 200

        self.respond = respond
        names = ["big1", "big2"] + [str(i) for i in range(2500)]
        for name in names:
            self.context.track(name, {})
        self.context.publish()
        self.assertEqual(accepted[:2], [["big1"], ["big2"]])
        self.assertTrue(any(len(batch) > 1 for batch in accepted[2:]))
        self.assertEqual([name for batch in accepted for name in batch], names)
        self.assertLessEqual(len(self.requests), 33)
        self.assertEqual(self.context.get_pending_count(), 0)

    def test_both_types_progress_during_singleton_only_recovery(self):
        delivered = []

        def respond(batch):
            if len(batch) > 1:
                return 413
            delivered.extend(batch)
            return 200

        self.respond = respond
        self.context.track("goal", {})
        names = ["goal"]
        for i in range(3):
            for j in range(63):
                name = f"exp{i}-{j}"
                names.append(name)
                self.context.get_treatment(name)
                if i == 2:
                    names.append(f"goal{j}")
                    self.context.track(f"goal{j}", {})
            before = len(self.requests)
            accepted = len(delivered)
            with self.assertRaises(HTTPError) as error:
                self.context.publish()
            self.assertEqual(error.exception.response.status_code, 413)
            attempts = self.requests[before:]
            first_rejection = next(i for i, batch in enumerate(attempts) if len(batch) > 1)
            self.assertLessEqual(len(attempts) - first_rejection - 1, 32)
            self.assertEqual(self.context.get_pending_count(), len(names) - len(delivered))
            if i == 1:
                self.assertIn("goal", delivered)
            elif i == 2:
                self.assertTrue(any(name.startswith("exp") for name in delivered[accepted:]))
        self.respond = lambda batch: delivered.extend(batch) or 200
        self.context.publish()
        self.assertCountEqual(delivered, names)
        self.assertEqual(self.context.get_pending_count(), 0)

    def test_instance_serializer_receives_original_request(self):
        serialize = self.client.serializer.serialize
        calls = []

        def nonempty(event):
            if not event.goals and not event.exposures:
                raise ValueError("empty publish")
            calls.append([goal.name for goal in event.goals])
            return serialize(event)

        self.client.serializer.serialize = nonempty
        self.context.track("a", {})
        self.context.track("b", {})
        self.context.publish()
        self.assertEqual(calls, [["a", "b"]])
        self.assertEqual(self.requests, calls)
        self.assertEqual(self.context.get_pending_count(), 0)

    def test_instance_overrides_receive_original_request(self):
        for target, method in ((self.context.event_handler, "publish"),
                               (self.client, "publish"), (self.client, "send_put")):
            with self.subTest(method=method), patch.object(target, method) as override:
                ready = Future()
                ready.set_result(None)
                override.return_value = ready
                self.context.track("a", {})
                self.context.track("b", {})
                self.context.publish()
                override.assert_called_once()
                self.assertEqual([g.name for g in override.call_args.args[-1].goals], ["a", "b"])
        self.assertEqual(self.requests, [])
        self.assertEqual(self.logged, [["a", "b"]] * 3)

    def test_adjacent_rejections_do_not_block_later_events(self):
        for kind in ("goals", "exposures"):
            with self.subTest(kind=kind):
                self.logged.clear()
                delivered = []

                def respond(names):
                    if any(name.startswith("bad") for name in names):
                        return 413
                    delivered.extend(names)
                    return 200

                self.respond = respond
                for name in ("bad1", "bad2", "tail"):
                    if kind == "goals":
                        self.context.track(name, {})
                    else:
                        self.context.get_treatment(name)
                for i in range(3):
                    self.context.track(f"fresh{i}", {})
                    with self.assertRaises(HTTPError):
                        self.context.publish()
                if kind == "goals":
                    self.assertEqual(delivered, ["tail", "fresh0", "fresh1", "fresh2"])
                else:
                    self.assertEqual(delivered, ["fresh0", "fresh1", "tail", "fresh2"])
                self.assertEqual(self.context.get_pending_count(), 2)
                self.respond = lambda names: 200
                self.context.publish()
                self.assertEqual([name for batch in self.logged for name in batch],
                                 delivered + ["bad1", "bad2"])

    def test_normal_publish_has_no_recovery_budget(self):
        for i in range(40):
            self.context.track(str(i), {})
        with patch("sdk.internal.publish_batches._MAX_MESSAGES", 2):
            self.context.publish()
        self.assertEqual(self.requests, [[str(i)] for i in range(40)])
        self.assertEqual(self.context.get_pending_count(), 0)

    def test_interrupted_retry_keeps_unattempted_rejections_deferred(self):
        self.respond = lambda names: 413 if any(name.startswith("bad") for name in names) else 200
        for i in range(4):
            self.context.track(f"bad{i}", {})
            self.context.track(f"ok{i}", {})
        for i in range(3):
            if i == 2:
                self.context.track("fresh", {})
            with self.assertRaises(HTTPError):
                self.context.publish()
            self.assertEqual(self.context.get_pending_count(), 4)
        self.respond = lambda names: 200
        self.context.publish()
        self.assertEqual(self.context.get_pending_count(), 0)
        delivered = [name for batch in self.logged for name in batch]
        self.assertEqual(delivered[:5], ["ok0", "ok1", "ok2", "ok3", "fresh"])
        self.assertCountEqual(delivered[5:], ["bad0", "bad1", "bad2", "bad3"])

    def test_recovered_event_progresses_within_deferred_backlog(self):
        for kind in ("goals", "exposures", "mixed"):
            with self.subTest(kind=kind):
                self.logged.clear()
                self.respond = lambda names: 413
                if kind == "mixed":
                    self.context.track("recover", {})
                    with self.assertRaises(HTTPError):
                        self.context.publish()
                    self.context.get_treatment("mixed1")
                    self.context.get_treatment("mixed2")
                else:
                    for name in ("bad1", "bad2", "recover"):
                        if kind == "goals":
                            self.context.track(name, {})
                        else:
                            self.context.get_treatment(name)
                for _ in range(3):
                    with self.assertRaises(HTTPError):
                        self.context.publish()
                self.assertEqual(self.context.get_pending_count(), 3)
                self.respond = lambda names: 200 if names == ["recover"] else 413
                for _ in range(3):
                    with self.assertRaises(HTTPError):
                        self.context.publish()
                delivered = self.logged.copy()
                remaining = self.context.get_pending_count()
                self.respond = lambda names: 200
                self.context.publish()
                self.assertEqual(delivered, [["recover"]])
                self.assertEqual(remaining, 2)

    def test_repeated_exposure_rejections_do_not_duplicate_confirmed_events(self):
        self.respond = lambda names: 413 if any(name.startswith("bad") for name in names) else 200
        for group in (("bad1",), ("bad2",), ("ok1",), ("bad3", "ok2")):
            for name in group:
                self.context.get_treatment(name)
            with self.assertRaises(HTTPError):
                self.context.publish()
        self.respond = lambda names: 200
        self.context.publish()
        self.assertCountEqual([name for batch in self.logged for name in batch],
                              ["bad1", "bad2", "ok1", "bad3", "ok2"])
        self.assertEqual(self.context.get_pending_count(), 0)

    def test_recovered_event_progresses_during_continuous_rejections(self):
        for recover, kind in (("goal", "goals"), ("goal", "exposures"), ("exposure", "goals")):
            for delay in range(4):
                with self.subTest(recover=recover, kind=kind, delay=delay):
                    self.logged.clear()
                    self.respond = lambda names: 413
                    name = f"recover{delay}"
                    if recover == "exposure":
                        self.context.get_treatment(name)
                    else:
                        self.context.track(name, {})
                    with self.assertRaises(HTTPError):
                        self.context.publish()

                    def respond(names):
                        if any(item.startswith("bad") for item in names):
                            return 413
                        return 413 if i < delay and name in names else 200

                    self.respond = respond
                    for i in range(12):
                        self.context.track(f"fresh{i}", {})
                        for j in range(2):
                            if kind == "goals":
                                self.context.track(f"bad{i}-{j}", {})
                            else:
                                self.context.get_treatment(f"bad{delay}-{i}-{j}")
                        with self.assertRaises(HTTPError):
                            self.context.publish()
                    delivered = [name for batch in self.logged for name in batch]
                    remaining = self.context.get_pending_count()
                    self.respond = lambda names: 200
                    self.context.publish()
                    self.assertCountEqual(delivered, [name] + [f"fresh{i}" for i in range(12)])
                    self.assertEqual(remaining, 24)

    def test_partial_deferred_recovery_does_not_duplicate_goals(self):
        rejected = {"exposure", "goal"}
        self.respond = lambda names: 413 if rejected.intersection(names) else 200
        self.context.get_treatment("exposure")
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.context.track("goal", {})
        with self.assertRaises(HTTPError):
            self.context.publish()
        rejected.remove("exposure")
        with self.assertRaises(HTTPError):
            self.context.publish()
        self.assertEqual(self.logged, [["exposure"]])
        self.assertEqual(self.context.get_pending_count(), 1)
        self.context.track("new1", {})
        self.context.track("new2", {})
        with self.assertRaises(HTTPError):
            self.context.publish()
        rejected.clear()
        self.context.publish()
        self.assertEqual([name for batch in self.logged for name in batch],
                         ["exposure", "new1", "new2", "goal"])

    def test_discarded_queue_does_not_affect_recovered_context(self):
        loading = Future()
        config = ContextConfig()
        config.units = {"user": "a"}
        config.publish_delay = -1
        config.refresh_interval = 0
        with patch.object(self.sdk.context_data_provider, "get_context_data", return_value=loading) as load:
            context = self.sdk.create_context(config)
            self.respond = lambda names: 413
            context.track("bad1", {})
            context.track("bad2", {})
            with self.assertRaises(HTTPError):
                context.publish()
            loading.set_exception(RuntimeError("fetch failed"))
            context.publish()
            self.assertEqual(context.get_pending_count(), 0)
            data = ContextData()
            data.experiments = []
            load.return_value = Future()
            load.return_value.set_result(data)
            context.refresh()
            self.respond = lambda names: 200
            context.track("good", {})
            context.close()
            self.assertEqual(self.requests[-1], ["good"])
            self.assertEqual(context.get_pending_count(), 0)
