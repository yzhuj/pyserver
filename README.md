# PyServer

Build a local browser interface for a Python application. Python owns the data and runs commands. JavaScript renders the interface. Each application runs independently on one port, with no frontend build step.

## Design

**Commands have a caller. Updates have an audience.** HTTP pairs each command with its return value. A shared WebSocket lets Python push updates to every connected tab without polling. The two paths operate independently, so either message can arrive first.

![A browser calls increment over HTTP and receives its own result. Python sends state and events to all connected tabs over WebSockets.](docs/architecture.png)

**Serialize access to shared resources.** The server's `actions` dictionary maps a command name to a Python function and queue. A FIFO queue lets one command at a time modify a resource across all tabs. Separate queues let unrelated work proceed. FIFO order starts when validated requests enter the queue, so it can differ from click order.

**Keep state separate from history.** A display needs the current count. A log needs each change. PyServer uses different storage for these two requirements.

| | Python server | JavaScript client |
| --- | --- | --- |
| `publish` | Replace the value in the `latest` dictionary for that topic. | Cache the value in the tab's `latest` map for new listeners. |
| `emit` | Append to one bounded ring buffer shared by all event topics. | Deliver the event to current listeners without caching it. |

Each client has its own read position. The server merges unread events and changed state in write order. Publishing uses no event slots.

![With five slots and events A through G, a tab that read E gets F and G. A tab that read A gets a gap notice for B followed by C through G.](docs/history.png)

A gap notice counts unread events evicted from the buffer. Reconnecting restores current state and starts a fresh event subscription. Record important history separately.

## Installation

Use Python 3.10+ and a modern browser. From the PyServer project root, run the following in your application's Python environment.

```sh
python3 -m pip install .
```

For development, use `python3 -m pip install -e .` instead. The package includes the JavaScript client and installs `aiohttp`. The application runs offline.

## First app

Create a folder containing `main.py`, `web/index.html` and `web/app.js`. Only put public files under `web/`.

**main.py**

```python
from pathlib import Path
from PyServer import App

app = App(Path(__file__).parent / "web")
count = 0
app.publish("count", count)

@app.api
def increment():
    global count
    count += 1
    app.publish("count", count)
    app.emit("log", f"Count increased to {count}")
    return count

if __name__ == "__main__":
    app.run()
```

**web/index.html**

```html
<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Shared counter</title>
<button disabled>Add 1</button>
<p>Your last result <output id="result">—</output></p>
<p>Shared count <output id="count">—</output></p>
<ul id="log"></ul>
<script type="module" src="/app.js"></script>
</html>
```

**web/app.js**

```js
import {call, on, onConnect, onDisconnect} from '/PyServer.js';

const button = document.querySelector('button');
onConnect(() => button.disabled = false);
onDisconnect(() => button.disabled = true);

button.onclick = async () => {
  document.querySelector('#result').textContent = await call('increment');
};

on('count', value => {
  document.querySelector('#count').textContent = value;
});

on('log', text => {
  const row = document.createElement('li');
  row.textContent = text;
  document.querySelector('#log').append(row);
});
```

Run `python3 main.py` and open the printed URL in two tabs. Click **Add 1** in one. Only that tab shows a personal result. Both show the new count and log entry. Reload the second tab to see the count restored with an empty log. Press Ctrl+C to stop.

## API reference

### [Python](PyServer/__init__.py)

| Signature | Behavior |
| --- | --- |
| `App(directory, *, history_size=1000)` | Serve public files from `directory`. Set the ring capacity in events. |
| `@app.api` | Expose a function by name on the default FIFO queue. JSON keys become keyword arguments. |
| `@app.api(queue="files")` | Serialize calls with other actions on the named queue. |
| `@app.api(concurrent=True)` | Allow overlapping calls. Use for independent, thread-safe work. |
| `app.publish(topic, value)` | Update current state. Intermediate values may be skipped. |
| `app.emit(topic, value)` | Send an ordered event to connected clients. |
| `app.run(port=8000, *, ip="127.0.0.1")` | Start the server and block. Port `0` selects a free port. |
| `app.server(port=8000, *, ip="127.0.0.1")` | Return a bound server for manual startup and shutdown. |

Both update methods accept JSON values or binary data (`bytes`, `bytearray`, `memoryview`). Queues govern HTTP calls only. Synchronize shared data accessed by background threads separately.

**Network access.** Keep the loopback default for personal use. PyServer has no authentication or TLS.

### [JavaScript](PyServer/PyServer.js)

Import functions from `/PyServer.js`. The first `on()` opens the tab's shared WebSocket. The `topics` map associates each topic with a set of callbacks. Filtering happens in the browser.

| Signature | Behavior |
| --- | --- |
| `call(name, args = {})` | Return a promise for the HTTP result. Requires no WebSocket. |
| `on(topic, callback)` | Invoke `callback(value, kind)` for matching updates. A cached publication is delivered immediately. |
| `onConnect(fn)`, `onDisconnect(fn)` | Observe connection changes. |
| `onGap(fn)` | Receive the number of missed events. |
| `disconnect()`, `connect()` | Stop automatic retries or reopen the shared connection. |

Each listener registration returns an unsubscribe function. The callback's `kind` is `"publish"` or `"emit"`. Binary payloads arrive as `ArrayBuffer`. Closing the socket clears the tab's cache and preserves its listeners.
