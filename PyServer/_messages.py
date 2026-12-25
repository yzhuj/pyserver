"""One shared event history, plus replaceable state for each topic."""
import asyncio
import json
import threading
from collections import OrderedDict, deque
from itertools import islice


def _encode(kind, topic, value):
    if not isinstance(topic, str) or not topic:
        raise ValueError("Expected a non-empty topic string")
    metadata = {"kind": kind, "topic": topic}
    if isinstance(value, (bytes, bytearray, memoryview)):
        header = json.dumps(metadata, separators=(",", ":")).encode()
        return len(header).to_bytes(4, "big") + header + bytes(value)
    return json.dumps({**metadata, "value": value}, allow_nan=False, separators=(",", ":"))


class Messages:
    def __init__(self, history_size, history_bytes=None):
        if type(history_size) is not int or history_size < 1:
            raise ValueError("history_size must be a positive integer")
        if history_bytes is not None and (type(history_bytes) is not int or history_bytes < 1):
            raise ValueError("history_bytes must be a positive integer or None")
        self.byte_limit = history_bytes
        self.stored_bytes = 0
        self.lock = threading.Lock()
        self.latest = OrderedDict()
        self.history = deque(maxlen=history_size)
        self.version = 0
        self.event_count = 0
        self.listeners = set()

    def write(self, kind, topic, value):
        payload = _encode(kind, topic, value)
        # JSON frames use ASCII escapes, so len is the wire size for both frame types.
        if kind == "emit" and self.byte_limit and len(payload) > self.byte_limit:
            raise ValueError("Encoded event exceeds history_bytes")
        with self.lock:
            self.version += 1
            item = (self.version, payload)
            if kind == "publish":
                self.latest[topic] = item
                self.latest.move_to_end(topic)
            else:
                if self.byte_limit:
                    while (len(self.history) == self.history.maxlen or
                           self.stored_bytes + len(payload) > self.byte_limit):
                        self.stored_bytes -= len(self.history.popleft()[1])
                    self.stored_bytes += len(payload)
                self.history.append(item)
                self.event_count += 1
            for listener in self.listeners:
                listener.notify()

    def forget(self, topic):
        """Exclude a retired dashboard entry from future snapshots."""
        with self.lock:
            self.latest.pop(topic, None)

    def subscribe(self):
        with self.lock:
            listener = Subscription(self)
            self.listeners.add(listener)
            return listener


class Subscription:
    """One cursor per client. Access shared state only under the broker lock."""
    def __init__(self, messages):
        self.messages = messages
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.pending = False
        # Capture the state before the handshake. Earlier events are never replayed.
        self.initial = list(messages.latest.values())
        self.version = messages.version
        self.event_count = messages.event_count

    def close(self):
        with self.messages.lock:
            self.messages.listeners.discard(self)

    def notify(self):
        # Coalesce wakeups, including those sent by acquisition threads.
        if not self.pending:
            self.pending = True
            self.loop.call_soon_threadsafe(self.ready.set)

    async def read(self):
        await self.ready.wait()
        self.ready.clear()
        m = self.messages
        with m.lock:
            self.pending = False
            count = m.event_count - self.event_count
            lost = max(0, count - len(m.history))
            # Both tails are newest first. Never scan the already-read history.
            items = []
            for item in reversed(m.latest.values()):
                if item[0] <= self.version:
                    break
                items.append(item)
            if count:
                items.extend(islice(reversed(m.history), count - lost))
            self.version = m.version
            self.event_count = m.event_count
        items.sort()
        return lost, items
