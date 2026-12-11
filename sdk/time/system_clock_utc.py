import time

from sdk.time.clock import Clock


class SystemClockUTC(Clock):
    def millis(self):
        # Epoch milliseconds, which are UTC whatever the machine's time
        # zone.
        return time.time_ns() // 1_000_000
