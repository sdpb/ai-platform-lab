import asyncio
import time


class CircuitBreaker:
    def __init__(self, failure_threshold=3, reset_timeout=1.0):
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.generation = 0
        self.probe_in_flight = False
        self.lock = asyncio.Lock()

    async def before_call(self):
        async with self.lock:
            previous = self.state
            if self.state == "open" and time.monotonic() - self.opened_at >= self.reset_timeout:
                self.state = "half_open"
                self.probe_in_flight = False
            transition = (previous, self.state) if previous != self.state else None
            if self.state == "open":
                return None, transition
            if self.state == "half_open":
                if self.probe_in_flight:
                    return None, transition
                self.probe_in_flight = True
                return (self.generation, True), transition
            return (self.generation, False), transition

    async def record_success(self, token):
        async with self.lock:
            if token[0] != self.generation:
                return None
            previous = self.state
            if self.state == "half_open" and token[1]:
                self.state = "closed"
                self.failures = 0
                self.probe_in_flight = False
                self.generation += 1
            elif self.state == "closed":
                self.failures = 0
            return (previous, self.state) if previous != self.state else None

    async def record_failure(self, token):
        async with self.lock:
            if token[0] != self.generation:
                return None
            previous = self.state
            if self.state == "half_open" and token[1]:
                self._open()
            elif self.state == "closed":
                self.failures += 1
                if self.failures >= self.failure_threshold:
                    self._open()
            return (previous, self.state) if previous != self.state else None

    def _open(self):
        self.state = "open"
        self.opened_at = time.monotonic()
        self.probe_in_flight = False
        self.generation += 1
