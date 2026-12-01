import os
import subprocess
import sys
import time
import unittest

from sdk.time.system_clock_utc import SystemClockUTC

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Reads the SDK clock and the true epoch in a child, under a given TZ.
PROBE = (
    "import time\n"
    "from sdk.time.system_clock_utc import SystemClockUTC\n"
    "before = time.time_ns() // 1_000_000\n"
    "value = SystemClockUTC().millis()\n"
    "after = time.time_ns() // 1_000_000\n"
    "print(before, value, after, time.timezone)\n")


class SystemClockUTCTest(unittest.TestCase):
    def test_millis_is_epoch_milliseconds(self):
        before = time.time_ns() // 1_000_000
        value = SystemClockUTC().millis()
        after = time.time_ns() // 1_000_000
        self.assertIsInstance(value, int)
        self.assertLessEqual(before, value)
        self.assertLessEqual(value, after)

    def test_millis_has_millisecond_resolution(self):
        # Whole seconds would make every reading a multiple of 1000.
        clock = SystemClockUTC()
        readings = set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(readings) < 50:
            readings.add(clock.millis() % 1000)
            time.sleep(0.0013)
        self.assertGreater(len(readings), 1)

    @unittest.skipUnless(hasattr(time, "tzset"), "needs TZ support")
    def test_millis_ignores_the_local_time_zone(self):
        # New York (-5h/-4h), Kolkata (+5:30) and Kiritimati (+14h): the
        # reading is the same UTC epoch instant in every zone.
        for zone in ("UTC", "America/New_York", "Asia/Kolkata",
                     "Pacific/Kiritimati"):
            env = dict(os.environ, TZ=zone, PYTHONPATH=ROOT)
            out = subprocess.run([sys.executable, "-c", PROBE], env=env,
                                 cwd=ROOT, capture_output=True, text=True,
                                 check=True).stdout.split()
            before, value, after, offset = (int(v) for v in out)
            if zone != "UTC":
                self.assertNotEqual(0, offset, zone)
            self.assertLessEqual(before, value, zone)
            self.assertLessEqual(value, after, zone)


if __name__ == "__main__":
    unittest.main()


# A context made through ABsmartly.create_context_with (which uses
# SystemClockUTC) publishes one event; prints every timestamp it carries and
# the true epoch range around the calls.
EVENT_PROBE = '''
import json, time
from concurrent.futures import Future
from sdk.absmartly import ABsmartly
from sdk.absmartly_config import ABsmartlyConfig
from sdk.context_config import ContextConfig
from sdk.context_publisher import ContextPublisher
from sdk.json.context_data import ContextData
from sdk.json.experiment import Experiment
from test.holdout_fixtures import FakeClient

published = []


class Publisher(ContextPublisher):
    def publish(self, context, event):
        published.append(event)
        future = Future()
        future.set_result(None)
        return future


experiment = Experiment()
experiment.id, experiment.name, experiment.unitType = 1, "exp", "session_id"
experiment.iteration, experiment.seedHi, experiment.seedLo = 1, 1, 2
experiment.split, experiment.trafficSplit = [0.5, 0.5], [0.0, 1.0]
experiment.trafficSeedHi, experiment.trafficSeedLo = 3, 4
experiment.fullOnVariant, experiment.variants = 0, []
data = ContextData()
data.experiments = [experiment]
config = ABsmartlyConfig()
config.client = FakeClient()
config.context_publisher = Publisher()
context_config = ContextConfig()
context_config.units = {"session_id": "u1"}
context_config.publish_delay = -1
context_config.refresh_interval = 0
before = time.time_ns() // 1_000_000
context = ABsmartly(config).create_context_with(context_config, data)
context.set_attribute("tier", "gold")
context.get_treatment("exp")
context.track("goal", {"amount": 1})
context.publish()
after = time.time_ns() // 1_000_000
event = published[0]
print(json.dumps({"before": before, "after": after,
                  "publishedAt": event.publishedAt,
                  "exposedAt": [e.exposedAt for e in event.exposures],
                  "achievedAt": [g.achievedAt for g in event.goals],
                  "setAt": [a.setAt for a in event.attributes]}))
'''


class EventTimestampTimeZoneTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(time, "tzset"), "needs TZ support")
    def test_event_timestamps_are_utc_epoch_ms_outside_utc(self):
        import json
        env = dict(os.environ, TZ="America/New_York", PYTHONPATH=ROOT)
        out = subprocess.run([sys.executable, "-c", EVENT_PROBE], env=env,
                             cwd=ROOT, capture_output=True, text=True,
                             check=True).stdout
        stamps = json.loads(out.strip().splitlines()[-1])
        values = [stamps["publishedAt"]] + stamps["exposedAt"] + \
            stamps["achievedAt"] + stamps["setAt"]
        self.assertEqual(4, len(values), stamps)
        for value in values:
            self.assertLessEqual(stamps["before"], value, stamps)
            self.assertLessEqual(value, stamps["after"], stamps)
