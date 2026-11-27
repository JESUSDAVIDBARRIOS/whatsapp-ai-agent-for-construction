"""Small process-local pacer for live evaluation provider requests."""

import time


class RequestPacer:
    """Keep sequential eval requests below a provider's per-minute rate cap."""

    def __init__(self, interval_seconds=6.0):
        if interval_seconds < 0:
            raise ValueError("Request interval cannot be negative")
        self.interval_seconds = float(interval_seconds)
        self.next_request_at = 0.0

    def wait(self):
        now = time.monotonic()
        delay = self.next_request_at - now
        if delay > 0:
            time.sleep(delay)
            now = time.monotonic()
        self.next_request_at = max(now, self.next_request_at) + self.interval_seconds
