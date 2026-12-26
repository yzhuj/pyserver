# PyServer

Build a local browser interface for a Python application. Python owns the data and runs commands. JavaScript renders the interface. Each application runs independently on one port, with no frontend build step.

## Design

**Commands have a caller. Updates have an audience.** HTTP pairs each command with its return value. A shared WebSocket lets Python push updates to every connected tab without polling. The two paths operate independently, so either message can arrive first.

![A browser calls increment over HTTP and receives its own result. Python sends state and events to all connected tabs over WebSockets.](docs/architecture.png)

**Serialize access to shared resources.** The server's `actions` dictionary maps a command name to a Python function, its queue and its cached call signature. Duplicate action names raise an error at registration. A FIFO queue lets one command at a time modify a resource across all tabs. Separate queues let unrelated work proceed. FIFO order starts when validated requests enter the queue, so it can differ from click order.

**Keep state separate from history.** A display needs the current count. A log needs each change. PyServer uses different storage for these two requirements.

| | Python server | JavaScript client |
| --- | --- | --- |
| `publish` | Replace the value in the `latest` dictionary for that topic. | Cache the value in the tab's `latest` map for new listeners. |
| `emit` | Append to one bounded ring buffer shared by all event topics. | Deliver the event to current listeners without caching it. |

Each client has its own read position. The server reads the unread end of the event buffer and the most recently changed topics, merging them in write order. Publishing uses no event slots. A slow client can miss events and skip intermediate state changes.

![With five slots and events A through G, a tab that read E gets F and G. A tab that read A gets a gap notice for B followed by C through G.](docs/history.png)

A gap notice counts unread events evicted from the buffer. Reconnecting restores current state and starts a fresh event subscription. Record important history separately.

## Installation

Use Python 3.10+ and a modern browser. From the PyServer project root, run the following in your application's Python environment.

```sh
python3 -m pip install .
```

For development, use `python3 -m pip install -e .` instead. The package includes the JavaScript client and installs `aiohttp`. The application runs offline.

### Upgrading to 0.6.0

- Stop the previous manager after saving your work. Install this checkout with `python -m pip install .` in the manager and every app environment. The new process status protocol requires the updated library in managed apps. Relaunch with `python3 run.py` and refresh old browser tabs.
- Use the app directory in each INI `path`. For example, change `~/Software/LaTeX Editor/main.py` to `~/Software/LaTeX Editor`. Each directory must contain `main.py`. Missing folders remain visible so they can be removed.
- Use `run.py` as the manager entry point. Standalone apps can still run with `python3 main.py`. When managing a server manually, call `server.serve_forever()` without arguments.
- In JavaScript use `on(topic, handler)`, `onConnect`, `onDisconnect` and `onGap` in place of callbacks passed to `connect`. All listeners in a tab share one socket.

## Manage apps from one terminal

Run `python3 run.py` from the PyServer folder. The launcher uses the project's `.venv` first, then `~/.venvs/pyserver`, then the current Python interpreter. The first launch creates `~/.pyserver.ini` with the loopback address, port 8000 and no registered apps. Subsequent launches keep your settings.

### Add or remove an app

1. Open [the dashboard](http://localhost:8000/) and click **Add app** under **Manage apps**.
2. Click **Browse** or enter a full directory path. Choose a trusted folder with a regular `main.py` directly inside it. The picker runs on the server computer. If the native dialog is unavailable, paste the path without quotes. You can use `~` for your home folder.
3. Edit the suggested shortcut if needed. For example, use `latex` for the LaTeX Editor.
4. To use a separate Python environment, browse for its folder or enter its full path, such as `~/.venvs/latex`. Leave **Virtual environment** blank to use the manager’s Python. Click **Add app** to save the registration. The app appears in all dashboards and stays stopped until you open it.
5. Click the linked **/latex** heading or bookmark [localhost:8000/latex](http://localhost:8000/latex) for the example above. Starting an app runs its code with your account's permissions.

To deregister an app, save any work, **Stop** it, then click **Remove app** under **Manage apps**. Choose the app and confirm with **Remove app**. Running apps are marked **stop first**. This removes its INI section and shortcut, leaving the project files intact. You can remove a missing or failed app too. Re-adding the folder creates a fresh registration.

```text
Browser → localhost:8000/latex → manager starts or reuses the editor
Browser ↔ 127.0.0.1:<assigned port> ↔ editor process (HTTP and WebSocket)
```

- Click **/appname** beside the status dot to open the app in a new tab. PyServer starts it in its own directory if needed. Opening the same shortcut again reuses the running process. The manager reserves its loopback port, so a second manager on that port cannot start.
- **Restart** stops just that app and runs the saved Python code again and tries to reuse its port. If the port is busy, PyServer picks a free one and displays a notice. Reopen the shortcut to reach the new port. In-memory state resets. Refresh open tabs for new HTML, CSS or JavaScript. **Stop** releases the port. Use the shortcut next time.
- **Stop All** under **Manage apps** stops all running and starting apps and leaves the dashboard available. **Stop**, **Stop All** and **Restart** act without confirmation. Save your work first.
- **Ctrl+C** stops the manager and all its children. Closing the dashboard leaves everything running.
- The dashboard shows process IDs, ports, startup times and connected WebSockets. Counts represent connections, not unique people. Changes arrive over WebSockets without polling. The terminal shows the apps’ standard output and errors. App traffic goes directly to the child.
- After ten seconds in **Starting**, check for a native picker, errors in the terminal and the PyServer version in the app’s environment. PyServer keeps waiting so you can finish selecting a folder. Use **Stop** to cancel.

### Configuration

Click **View INI file** under **Manage apps** to see the active path and current file contents in a read-only dialog. Reopen it to see changes on disk. The terminal also prints the active INI path. To use a separate configuration, run `python3 run.py --config /path/to/apps.ini`. If the file is missing at launch or when viewed, PyServer creates it with host `127.0.0.1`, port `8000` and no app sections. Its parent directory must exist. If this happens while running, restart to use the new settings. Relative config paths use the terminal's working directory. A previous `pyserver.ini` beside `run.py` is only loaded if specified explicitly. To migrate, copy its sections to `~/.pyserver.ini` and adjust relative paths.

```ini
[server]
host = 127.0.0.1
port = 8000

[latex]
path = ~/Software/LaTeX Editor
; venv = ~/.venvs/latex
```

The dashboard rejects duplicate shortcuts, duplicate entry scripts, file selections and folders without a top-level `main.py`. Canceling makes no changes. If the INI changes on disk, restart the manager before adding or removing apps. Invalid settings are reported in the terminal. A failed write leaves the dashboard unchanged.

Use trusted scripts that call `app.run()` or `app.server()`. The manager supplies an available loopback port. Managed apps receive no interactive standard input. Standalone launches retain their own port settings and run independently of the manager.

| Setting | Meaning |
| --- | --- |
| `[server]` | Localhost only. Change `port` if 8000 is busy and adjust bookmarked URLs. |
| `[name]` | Shortcut name in lowercase letters, digits, hyphens or underscores. Start with a letter or digit. Names `server`, `ws` and `api` are reserved. |
| `path` | App folder containing `main.py`. Explicit script paths are rejected. Paths expand `~` and resolve relative to the INI file. Leave spaces unquoted. |
| `venv` | Optional environment directory. PyServer selects `bin/python` or Windows `Scripts/python.exe`. |
| `python` | Explicit interpreter path. Omit `venv` when using this option. |

By default apps inherit the manager's interpreter. Install PyServer 0.6.0 and the app's dependencies in each selected environment. Restart the manager after manual INI edits. Dashboard edits take effect immediately. No app code changes are required to switch between standalone and managed use.

### How the manager works

The manager publishes `apps` when membership changes and `app/<name>` for each app’s status. A change in client count updates one row. The removal menu keeps its selection while unrelated apps change.

Each launch uses a separate loopback connection with a one-time token. The child reports its listening port and client count there. Closing the connection requests shutdown. The manager observes process exit independently of terminal output. If a running app takes longer than three seconds to exit, the manager kills that process. Apps should clean up their own helper processes.

| Source | Responsibility |
| --- | --- |
| [run.py](run.py) | Choose the environment and launch the manager |
| [manager.py](PyServer/manager.py) | Dashboard API and shortcuts |
| [_config.py](PyServer/_config.py) | Validate folders, load settings and atomically update the INI |
| [_process.py](PyServer/_process.py) | Start, monitor and stop child processes |
| [server.py](PyServer/server.py) | HTTP actions, FIFO queues and WebSockets |
| [_messages.py](PyServer/_messages.py) | Published state, event history and client cursors |
| [PyServer.js](PyServer/PyServer.js) | Browser requests, callbacks and reconnects |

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

### [Python](PyServer/server.py)

| Signature | Behavior |
| --- | --- |
| `App(directory, *, history_size=1000, history_bytes=None)` | Serve public files from `directory`. Limit shared event history by event count and optionally by encoded bytes. |
| `@app.api` | Expose a function by name on the default FIFO queue. JSON keys become keyword arguments. |
| `@app.api(queue="files")` | Serialize calls with other actions on the named queue. |
| `@app.api(concurrent=True)` | Allow overlapping calls. Use for independent, thread-safe work. |
| `app.publish(topic, value)` | Update current state. Intermediate values may be skipped. |
| `app.emit(topic, value)` | Send an ordered event to connected clients. |
| `app.run(port=8000, *, ip="127.0.0.1")` | Start the server and block. Port `0` selects a free port. |
| `app.server(port=8000, *, ip="127.0.0.1")` | Return a bound server for manual startup and shutdown. |

For a binary stream, `App(web, history_size=1000, history_bytes=16 * 1024 * 1024)` retains up to 1,000 events within 16 MiB. The first limit reached evicts the oldest entries. The byte count covers encoded JSON and binary events, including metadata. A single oversized event raises `ValueError` before entering history. The limits exclude published state, in-flight sends and Python object overhead. Both limits require positive integers when set.

Both update methods accept JSON values or binary data (`bytes`, `bytearray`, `memoryview`). Queues govern HTTP calls only. Synchronize shared data accessed by background threads separately.

**Network access.** Keep the loopback default for personal use. PyServer has no authentication or TLS.

### [JavaScript](PyServer/PyServer.js)

Import functions from `/PyServer.js`. The first `on()` opens the tab's shared WebSocket. The `topics` map associates each topic with a set of callbacks. Filtering happens in the browser.

| Signature | Behavior |
| --- | --- |
| `call(name, args = {})` | Return a promise for the HTTP result. Failures reject with a server, connection or response error. Requires no WebSocket. |
| `on(topic, callback)` | Invoke `callback(value, kind)` for matching updates. A cached publication is delivered immediately. |
| `onConnect(fn)`, `onDisconnect(fn)` | Observe connection changes. |
| `onGap(fn)` | Receive the number of missed events. |
| `disconnect()`, `connect()` | Stop automatic retries or reopen the shared connection. |

Each listener registration returns an unsubscribe function. The callback's `kind` is `"publish"` or `"emit"`. Binary payloads arrive as `ArrayBuffer`. Closing the socket clears the tab's cache and preserves its listeners.

## Tests

From the checkout, run `python -B -m unittest discover -s PyServer/tests` in the PyServer environment. These tests open temporary loopback ports. Run `node --test PyServer/tests/client.mjs` for the browser client. Node is only needed for this test.
