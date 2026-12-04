import time

from sdk.time.clock import Clock


class SystemClockUTC(Clock):
    def millis(self):
        # Epoch milliseconds, which are UTC whatever the machine's time
        # zone. time.mktime(time.gmtime()) read the UTC fields as local
        # time, so it was shifted by the local UTC offset and truncated to
        # whole seconds.
        return time.time_ns() // 1_000_000
