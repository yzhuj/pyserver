"""One shared event history, plus replaceable state for each topic."""
import asyncio
import json
import threading
from collections import deque


def _encode(kind, topic, value):
    if not isinstance(topic, str) or not topic:
        raise ValueError("Expected a non-empty topic string")
    metadata = {"kind": kind, "topic": topic}
    if isinstance(value, (bytes, bytearray, memoryview)):
        header = json.dumps(metadata, separators=(",", ":")).encode()
        return len(header).to_bytes(4, "big") + header + bytes(value)
    return json.dumps({**metadata, "value": value}, allow_nan=False, separators=(",", ":"))


class Messages:
    def __init__(self, history_size):
        if type(history_size) is not int or history_size < 1:
            raise ValueError("history_size must be a positive integer")
        self.lock = threading.Lock()
        self.latest = {}
        self.history = deque(maxlen=history_size)
        self.version = 0
        self.event_count = 0
        self.listeners = set()

    def write(self, kind, topic, value):
        payload = _encode(kind, topic, value)
        with self.lock:
            self.version += 1
            item = (self.version, payload)
            if kind == "publish":
                self.latest[topic] = item
            else:
                self.history.append(item)
                self.event_count += 1
            for listener in self.listeners:
                listener.notify()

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
        self.initial = sorted(messages.latest.values())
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
            items = [item for item in m.latest.values() if item[0] > self.version]
            if count:
                items.extend(item for item in m.history if item[0] > self.version)
            self.version = m.version
            self.event_count = m.event_count
        return lost, sorted(items)
