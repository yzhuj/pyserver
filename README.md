# pyserver

Build a browser interface for a Python app. Expose Python functions as HTTP commands, publish live state and stream events to connected tabs. The JavaScript client ships with the server. No frontend build step is required.

[Quick start](#quick-start) · [Architecture](#architecture) · [Python API](#python-api) · [JavaScript API](#javascript-api) · [App manager](#app-manager) · [Development](#development)

| Task | Python | JavaScript | Delivery |
| --- | --- | --- | --- |
| Run a command | [`@app.api`](#commands) | [`call()`](#calling-python) | One HTTP response to the caller |
| Display current state | [`app.publish()`](#state-and-events) | [`on()`](#subscriptions) | Latest value per topic, including on reconnect |
| Stream events | [`app.emit()`](#state-and-events) | [`on()`, `onGap()`](#subscriptions) | Ordered events for subscribed clients, within the history limits |

## Quick start

Use Python 3.10 or newer. From the pyserver checkout, install the package and its dependencies into your Python environment.

```sh
python -m pip install .
```

Create a separate app folder with the three files below. Only put public files in `web/`. The server supplies `./pyserver.js` automatically.

**main.py**

```python
from pathlib import Path
from pyserver import App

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
<script type="module" src="./app.js"></script>
</html>
```

**web/app.js**

```js
import {call, on, onConnect, onDisconnect} from './pyserver.js';

const button = document.querySelector('button');
onConnect(() => button.disabled = false);
onDisconnect(() => button.disabled = true);

button.onclick = async () => {
  const output = document.querySelector('#result');
  try {
    output.textContent = await call('increment');
  } catch (error) {
    output.textContent = error.message;
  }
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

1. Run `python -m pyserver` in the installed environment. If the manager is running, open its dashboard.
2. Choose **Manage apps → Add app**, select the folder containing `main.py`, and set the shortcut to `counter`.
3. Open **/counter** in two tabs and click **Add 1** in one. Both tabs show the shared count and log entry. Only the caller shows the return value.
4. Reload the second tab. Its count returns with an empty log. Use **Stop** on the dashboard to stop this app.

Use relative URLs for assets, imports, workers and links. The manager serves this example under `/counter/` and starts its Python process when you open the shortcut.

## Architecture

![A browser calls increment over HTTP and receives its own result. Python sends state and events to subscribed tabs over WebSockets.](docs/architecture.png)

In the counter example, `return count` completes one HTTP request. `publish("count", count)` and `emit("log", ...)` travel over each tab’s WebSocket. The two transports operate independently, so an update can arrive before or after the HTTP response.

### Processes and connections

```text
Browser tabs                 Manager process            App processes
                             ┌──────────────────┐
A and B  ⇄  /latex/     ⇄    │                  │  ⇄  LaTeX editor
                             │ HTTP + WebSocket │     ├─ asyncio event loop
                             │ gateway          │     └─ worker thread pool
C        ⇄  /scope/     ⇄    │                  │  ⇄  Oscilloscope
                             └──────────────────┘     ├─ asyncio event loop
                                                      └─ worker thread pool
```

The manager launches one Python process per running app and forwards requests to its private port. Tabs A and B share the editor’s memory, queues and worker pool. Opening another tab or making a call reuses that process. The manager checks permissions before routing remote requests. Each app accepts only requests carrying its per-launch gateway credential.

### From request to worker

```text
HTTP POST /api/{name}
          │
          ▼
  Look up the handler and validate the arguments
          │
          ├── default queue ───┐
          ├── named queue ─────┤  One call at a time per queue
          └── concurrent=True ─┘  Bypass the queues
                               ▼
                          Handler type
                         ╱            ╲
                      def              async def
                       │                   │
                       ▼                   ▼
              Shared thread pool       Event loop
                       │                   │
                       └─────────┬─────────┘
                                 ▼
             Encode JSON or copy bytes, then release the queue
                                 │
                                 ▼
                       HTTP response to caller
```

**The queue controls when a call can start. The handler type controls where it runs.** Each queue uses an `asyncio.Lock` shared across tabs. First in, first out (FIFO) order begins when a validated request reaches the lock. Requests can reach the lock in a different order than users clicked.

Suppose two tabs submit saves to the same queue while a compilation runs on another. One possible schedule is shown below.

```text
                    Time ───────────────────────────────────────►
files queue         [ save A       ][ save B       ]
compiler queue      [ compile A                                ]

Worker 1            [ save A       ][ save B       ]  idle
Worker 2            [ compile A                                ]
```

While save A runs, save B waits without occupying a thread. Once admitted, save B can use **any** available worker. `asyncio.to_thread()` uses the event loop’s default pool. Python creates threads on demand and reuses them. If all workers are busy at the pool limit, another synchronous call waits for capacity.

While a request waits for a lock, a worker or network I/O, the event loop can handle other requests and WebSockets. A lock release, worker completion or network notification lets the loop resume the waiting task. An `async def` handler holds its queue across `await`, even when other tasks run.

| Workload | Recommended implementation |
| --- | --- |
| Blocking file or device I/O | Use `def`. Group operations on the same resource in one queue. |
| Asynchronous I/O | Use `async def` with awaitable libraries. Blocking code here stalls the app’s event loop. |
| CPU-intensive Python | On CPython with the GIL enabled, threads share the interpreter lock. For parallel execution, offload the calculation to an app-managed process pool. pyserver provides no process pool of its own. |

### WebSocket delivery

```text
Python handler or background thread           Each subscribed tab
  publish(topic, value) → latest[topic] ─┐
                                         ├─► WebSocket ─► topics[topic]
  emit(topic, value)    → ring buffer ───┘                  └─ callbacks
```

A thread lock protects the latest values and one shared event buffer. Writes wake the WebSocket sender for each interested connection through `loop.call_soon_threadsafe()`. Each sender reads from its own cursor, merges changed state and unread events in write order, and sends them after releasing the lock.

![With five slots and events A through G, a tab that read E gets F and G. A tab that read A gets a gap notice for B followed by C through G.](docs/history.png)

In this five-event buffer, Tab 2 has collected A. By the time it reads again, B has been evicted. The client calls the registered gap handler with `1` before delivering C through G. The cursor tracks what the server collected for sending. There is no browser acknowledgment. Persist events separately if loss is unacceptable.

## Python API

```python
from pyserver import App
```

### App

`App(directory, *, history_size=1000, history_bytes=None)`

| Parameter | Meaning |
| --- | --- |
| `directory` | Existing public directory. The root URL serves `index.html`. The package reserves `pyserver.js` for its client. |
| `history_size` | Positive integer. Maximum number of events across all topics. |
| `history_bytes` | Optional positive integer. Maximum encoded event bytes, including metadata. |

When a new event would exceed either limit, the server evicts the oldest events until it fits. A single event larger than `history_bytes` raises `ValueError`. Published values, in-flight sends and Python object overhead fall outside these limits.

### Commands

`app.api(function=None, *, queue=None, concurrent=False)`

Register a function under its Python name. The `actions` dictionary stores the handler, queue, signature and whether it is asynchronous. Duplicate names raise `ValueError`. A direct Python call to the function bypasses HTTP scheduling.

| Decorator | Scheduling |
| --- | --- |
| `@app.api` | Run one call at a time on the shared default queue. |
| `@app.api(queue="files")` | Run one call at a time on `files`. Use a nonempty queue name. |
| `@app.api(concurrent=True)` | Allow overlapping calls, including simultaneous invocations of the same function. |

Choose either `queue` or `concurrent=True`. Periodic jobs and HTTP commands share these queues. Protect shared data separately when background threads or other queues also modify it. For example, put every command that controls the same `device` on one queue.

```python
@app.api(queue="device")
def set_gain(gain):
    if type(gain) not in (int, float) or not 0 <= gain <= 10:
        raise ValueError("Gain must be between 0 and 10")
    device.set_gain(gain)
    return {"gain": gain}
```

The browser sends `call("set_gain", {gain: 2})`. The server binds object keys as keyword arguments and encodes the return value as JSON. See [HTTP errors](#http-errors) for validation and exception handling.

### Binary command results

Return `bytes`, `bytearray` or `memoryview` for a single binary response. The server snapshots the buffer before releasing the queue. The gateway streams the raw bytes with media type `application/octet-stream` to the caller. A command can return more than 1 MiB. The 1 MiB limit applies to the request body.

```python
@app.api
def capture():
    return bytes([0, 127, 128, 255])
```

```js
const samples = new Uint8Array(await call('capture'));  // 0, 127, 128, 255
```

The HTTP body contains only the data. Agree on shape, dtype and byte order when transferring numeric arrays. WebSocket binary frames keep their separate topic header. Other supported command results use JSON, including Python `None` as JavaScript `null`.

### State and events

| Method | Behavior |
| --- | --- |
| `app.publish(topic, value)` | Replace the stored value for a topic. Slow clients can skip intermediate values. New subscribers receive the current state. |
| `app.emit(topic, value)` | Append an event to the shared history. Only clients subscribed to this topic at the time of the event can receive it. |

Both methods are thread-safe and return `None`. Use a nonempty string for `topic`. Values may be JSON data or binary buffers (`bytes`, `bytearray`, `memoryview`). Published state consumes no event slots. [WebSocket delivery](#websocket-delivery) describes ordering and overflow.

### Server lifecycle

`app.run()` starts the app in the process launched by the manager and blocks until shutdown. The manager assigns a private loopback port. Use the dashboard shortcut for browser access. Closing the control connection stops the app. Register hooks and jobs before calling `app.run()`. Each process owns its resources even with zero tabs open.

Launch the manager with `python -m pyserver`. Running an app’s `main.py` directly exits with instructions before binding a server socket. Set the dashboard port in [configuration](#configuration).

### Lifecycle hooks and jobs

For a sensor with asynchronous I/O, use one connection for acquisition and browser commands. In this example `sensor` is the device driver and `events` is an `asyncio.Queue` of log entries.

```python
@app.lifecycle
async def instrument():
    await sensor.connect()
    try:
        yield
    finally:
        await sensor.disconnect()

@app.periodic(seconds=1, queue="sensor")
async def measure():
    app.publish("temperature", await sensor.read())

@app.api(queue="sensor")
async def identify():
    return await sensor.identify()

@app.background
async def forward_events():
    while True:
        app.emit("log", await events.get())

app.run()
```

- **Setup.** Each `@app.lifecycle` hook is a zero-argument async generator with exactly one `yield`. The server enters hooks in registration order on the HTTP and WebSocket event loop before reporting readiness. If setup raises, the app never reports ready and previously entered hooks unwind in reverse order.
- **Background work.** Each `@app.background` coroutine starts once after setup. Returning ends that job. A loop should await I/O or a queue so other work can progress. Use `finally` for cancellation cleanup.
- **Sampling.** `@app.periodic(seconds=..., queue=...)` accepts a positive finite interval in seconds. The first invocation runs immediately after setup. Later ticks follow a monotonic clock. An invocation waits for its queue, runs once and releases the lock before sleeping. The scheduler skips missed ticks. A synchronous function runs in the worker pool and an async function runs on the server loop. Omitting `queue` selects the default API queue.
- **Failures.** An uncaught job exception or unexpected cancellation logs the task name and traceback, signals failure to the dashboard and stops the app. PyServer never automatically restarts the job. Handle recoverable errors inside the job. Open the app again after fixing a failure to launch a new process.
- **Shutdown.** The server stops scheduling ticks and accepting commands, drains or cancels active requests, cancels and awaits managed tasks, then exits hooks in reverse order. A cancelled blocking call keeps its queue until the worker returns. Set timeouts on device operations. The manager allows ten seconds in total for a running child to stop, including HTTP shutdown and resource cleanup. It then kills the process, which can interrupt cleanup. A script stopped before it establishes its manager connection can be terminated during startup.

Use the thread-safe `app.has_subscribers("camera/1")` to skip expensive optional preview work. Its result is a point-in-time observation. Keep continuous acquisition independent of viewer count.

```python
if app.has_subscribers("camera/1"):
    app.publish("camera/1", encode_preview(frame))
```

## JavaScript API

```js
import {call, on, onGap, onConnect, onDisconnect, connect, disconnect}
  from './pyserver.js';
```

### Calling Python

`call(name, args = {}) → Promise`

Send a JSON object to `POST ./api/{name}`. The promise resolves with the decoded result or rejects with an `Error` on a failed request, network failure or invalid response. The result is an `ArrayBuffer` for a successful binary response and a decoded JSON value otherwise. Calls work without a WebSocket. Only an explicit session-expired rejection before dispatch permits a retry after renewal. A network failure or incomplete response leaves delivery uncertain, so the client never replays that call.

### HTTP errors

| Status | Cause |
| --- | --- |
| 400 | Invalid JSON, a non-object argument, a signature mismatch or a handler raising `ValueError`. The caller receives the validation message. |
| 404 | Unknown command name. |
| 413 | Request body exceeds 1 MiB. |
| 415 | Content type differs from `application/json`. |
| 500 | Unexpected handler exception. The server logs the traceback and returns `Application error`. |

### Subscriptions

`on(topic, handler) → unsubscribe`

The first `on()` opens a shared WebSocket at `./ws`. The browser’s `topics` map associates each topic with a set of callbacks. The first listener subscribes to a topic on the server. Each connection receives only its requested topics, including binary frames. On open or reconnect the client sends the current set once. The server captures the latest publication at subscription time and then sends live changes. Earlier events are never replayed.

```js
const unsubscribe = on('count', (value, kind) => {
  console.log(kind, value);
});
unsubscribe();
```

`kind` is `"publish"` or `"emit"`. Binary values arrive as `ArrayBuffer`. The tab’s `latest` map caches publications and immediately supplies the current value to a new listener. Events have no client-side replay. Removing the last listener for a topic drops its cached value and unsubscribes, leaving the socket open. `onGap` counts only unread events evicted while the connection was subscribed to their topics. State coalescing never counts as a gap.

The bundled client negotiates WebSocket subprotocol `pyserver.topics.v1` on both hops. It sends text controls such as `{"subscribe":"camera/1"}` or `{"unsubscribe":"camera/1"}`, one per message. Each socket supports up to 4,096 active topics and controls up to 16 KiB. Commands stay on HTTP. A legacy client that connects without a subprotocol receives every topic and counts as a subscriber to all topics. Subscriptions control traffic. Access permissions still apply to the whole app.

| Function | Behavior |
| --- | --- |
| `onGap(handler)` | Invoke `handler(missed)` before the surviving events when the server detects a gap. Without a listener, the client logs a warning. |
| `onConnect(handler)` | Invoke on connection and immediately if already connected. |
| `onDisconnect(handler)` | Invoke when a connected socket goes offline. |

Each registration returns an unsubscribe function. Only `on()` and `connect()` initiate a connection.

### Connection lifecycle

| Function | Behavior |
| --- | --- |
| `connect()` | Open the shared socket if needed. Return `disconnect`. |
| `disconnect()` | Close the socket and stop automatic retries. Call `connect()` to resume. |

An unexpected close triggers retries with a delay starting at 0.5 seconds and doubling up to 10 seconds. Disconnecting clears cached values and keeps listeners. Reconnecting restores current state and starts a fresh event subscription. Events sent while offline produce no replay or gap count.

## App manager

The manager gives each app a stable URL and starts its Python process on demand. Use the local dashboard to control apps and authorize remote browsers.

### Installation and upgrades

Use Python 3.10 or newer. Run `python -m pip install .` from the project root in the manager environment and in each app environment. Use `python -m pip install -e .` for development. The package includes the dashboard and browser client and installs aiohttp and cryptography.

Save work and stop the previous manager. Install the same checkout in the manager and each app environment before restarting. The manager and child processes must agree on how managed apps start. Use `from pyserver import App` and import the JavaScript module from `./pyserver.js`. Use relative URLs for assets, app-specific APIs, workers and links so the app works under its shortcut. Change existing apps to call `app.run()` with no arguments. Remove manual server creation and app-specific port or browser launch options.

If you have an older `~/.pyserver.ini`, update it manually before starting. Rename app sections such as `[latex]` to `[app:latex]` and use `[app:proxy]` for an app named `proxy`. In `[remote]`, rename `cert` and `key` to `https_cert` and `https_key`. Unsupported sections and options stop startup and leave the file unchanged.

### Start the manager

Run `python -m pyserver` or `pyserver` from any directory in the installed environment. The default browser opens the loopback dashboard. If necessary, use the address printed in the terminal. The first launch creates `~/.pyserver.ini` with direct HTTPS and proxy access disabled. The manager uses the active interpreter unless an app specifies its own.

#### Network configuration

The top of the local dashboard lists **Local admin**, **Direct HTTPS** and **Proxy**. Each row shows whether the listener is on, its listening address and port, and any configured browser origin. An off row shows the configured address for reference. `127.0.0.1` means this computer only. `0.0.0.0` means all local IPv4 interfaces. For remote access, open the HTTPS origin in the browser.

#### Add or remove an app

1. Open [the dashboard](http://localhost:8000/) and click **Add app** under **Manage apps**.
2. Click **Browse** or enter a full directory path. Choose a trusted folder with a regular `main.py` directly inside it. The picker runs on the server computer. On Windows, check the taskbar if the dialog is behind another window. A stalled Windows picker closes after three minutes. If Browse is unavailable, check the pyserver terminal for details or paste the path without quotes. You can use `~` for your home folder.
3. Edit the suggested shortcut if needed. For example, use `latex` for the LaTeX Editor.
4. To use a separate Python environment, browse for its folder or enter its full path, such as `~/.venvs/latex`. Leave **Virtual environment** blank to use the manager’s Python. Click **Add app** to save the registration. The app appears in all dashboards and stays stopped until you open it.
5. Click the linked **/latex** heading or bookmark [localhost:8000/latex](http://localhost:8000/latex) for the example above. Starting an app runs its code with your account's permissions.

To deregister an app, save any work, **Stop** it, then click **Remove app** under **Manage apps**. Choose the app and confirm with **Remove app**. Running apps are marked **stop first**. This removes its INI section and shortcut, leaving the project files intact. You can remove a missing or failed app too. Re-adding the folder creates a fresh registration.

#### App lifecycle

| Action | Effect |
| --- | --- |
| Open `/appname` | Start the app in its directory or reuse its running process. Additional tabs share the same app. |
| **Restart** | Stop this app and run its saved Python code again on an available private port. Its URL stays the same. In-memory state resets. Refresh open tabs for new frontend files. |
| **Stop** | Stop the app and release its port. Opening its shortcut starts it again. |
| **Stop All** | Stop running and starting apps. The dashboard remains available. |
| **Ctrl+C** in the terminal | Stop the manager and its children. Closing a dashboard tab leaves the processes running. |

Save work before stopping or restarting. These controls act without confirmation. A second manager cannot use the same loopback port.

The dashboard displays process IDs, private ports, startup times and WebSocket connection counts. A single user can open several connections. Updates arrive over WebSockets. The manager forwards HTTP requests, binary streams and WebSocket updates. The terminal shows each app’s standard output and errors.

**Startup troubleshooting.** After ten seconds in **Starting**, check for a native picker, terminal errors or a different pyserver version in the app environment. After 30 seconds the browser stops waiting, but the app can still start. Complete any folder selection and refresh, or click **Stop** to cancel. The local app page shows launch errors and exit codes.

### Configuration

On the local dashboard, open **Manage apps**.

- **View INI file** displays the active file and its path. Reopen the viewer to check for changes on disk. If the file is missing, the viewer reports an error and leaves it missing.
- **Edit INI file** opens that file on the computer running pyserver. macOS uses the default text editor. Windows and Linux use the application associated with INI files. If the desktop launcher is unavailable, open the displayed path manually.

Save the file, then restart pyserver to apply manual changes. Save work in running apps before restarting. Only the local dashboard offers these controls.

```ini
[server]
port = 8000

[remote]
enabled = false
port = 8443
origin =
https_cert =
https_key =

[proxy]
enabled = false
port = 9000
origin =

[app:latex]
path = ~/Software/LaTeX Editor
; venv = ~/.venvs/latex
```

At startup pyserver validates the entire INI before filling in missing listener defaults. It preserves existing settings and comments. Active listeners must use distinct ports. Unknown options, invalid values, duplicate registrations and invalid access grants stop startup and leave the file unchanged. With direct HTTPS enabled, pyserver also loads the certificate and private key before opening any listener. Missing app files or interpreters produce warnings in the terminal and dashboard.

The dashboard rejects duplicate shortcuts, duplicate entry scripts, file selections and folders without a top-level `main.py`. Canceling makes no changes. If the INI changes on disk, restart the manager before adding or removing apps. Invalid settings are reported in the terminal. A failed write leaves the dashboard unchanged.

Use trusted scripts that call `app.run()`. The manager selects a free loopback port and disables interactive standard input.

| Setting | Meaning |
| --- | --- |
| `[server]` | The dashboard always binds to `127.0.0.1`. Change `port` if 8000 is busy and adjust bookmarked URLs. |
| `[remote]` | Optional [direct HTTPS](#direct-https) with a certificate and key on the manager. |
| `[proxy]` | Optional [tunnel or reverse proxy](#tunnel-or-reverse-proxy) using HTTP on `127.0.0.1`. |
| `[app:name]` | Shortcut name in lowercase letters, digits, hyphens or underscores. Start with a letter or digit. Names `server`, `remote`, `auth`, `ws` and `api` are reserved. |
| `path` | App folder containing `main.py`. Explicit script paths are rejected. Paths expand `~` and resolve relative to the INI file. Leave spaces unquoted. |
| `venv` | Optional environment directory. pyserver selects `bin/python` or Windows `Scripts/python.exe`. |
| `python` | Explicit interpreter path. Omit `venv` when using this option. |

By default apps inherit the manager's interpreter. Install the same pyserver version and the app's dependencies in each selected environment. Restart the manager after manual INI edits. Dashboard edits take effect immediately.

### Remote access

**Keep the admin port private.** The local dashboard grants full administrator access. Never direct a tunnel, reverse proxy or router port forward to the `[server]` port (8000 by default). Restrict write access to the INI to its owner.

Enable direct HTTPS, a local proxy, both, or neither. Both remote listeners use the same users, browser approvals, app permissions and running processes. Each has its own sign-in challenges and session cookies. The [network configuration](#network-configuration) at the top of the local dashboard reports each listener separately. An active proxy listener means pyserver is ready to accept connections from the connector. Check the tunnel provider separately for public availability.

Set each `origin` to the exact public HTTPS address seen by the browser. Use a lowercase hostname, include any nonstandard public port and omit port 443, paths and trailing slashes. The examples below can run together.

#### Direct HTTPS

Edit `[remote]` and restart pyserver. Use a PEM certificate chain for your hostname and its matching private key. Use `https_cert` and `https_key` for their paths.

```ini
[remote]
enabled = true
port = 8443
origin = https://home.example.com:8443
https_cert = /path/to/fullchain.pem
https_key = /path/to/private-key.pem
session_minutes = 30
```

The public port must match `port`. For testing on the same computer, use `https://localhost:1111` with `port = 1111` and a matching certificate. For `localhost` and `127.0.0.1`, the listener binds only to IPv4 loopback and still requires browser approval. Other hostnames bind to all IPv4 interfaces. Set firewall rules accordingly. For proxy-only use, leave `[remote]` disabled and its HTTPS fields blank.

#### Tunnel or reverse proxy

Use this option when a connector on the same machine handles HTTPS for the browser. pyserver runs the protected app gateway over HTTP on IPv4 loopback. The connector must support WebSockets. This listener needs no local certificate or key.

```ini
[proxy]
enabled = true
port = 9000
origin = https://apps.example.com
```

1. Choose an HTTPS hostname you control. Set `origin` to its public address. Set `port` to the **local** port for the connector. Restart pyserver.
2. Run your connector separately on the manager computer. For [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/), set the published hostname to `apps.example.com` and the service URL to `http://127.0.0.1:9000`. Keep the proxy port private. There is no need to forward it on the router.
3. Keep the public `Host` header and the browser's original `Origin` header. If the connector replaces the host, set its [HTTP Host Header](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#httphostheader) to `apps.example.com` (include the public port if nonstandard). Forward paths, cookies and WebSocket upgrades. Bypass shared caching for this hostname. pyserver ignores forwarded headers for authentication and admin access.
4. Visit `https://apps.example.com` in a browser. Expect the approval page on first use. A 403 at the root usually means the public host or origin does not match. Check the connector target and header settings.

#### Users and browser approvals

Browsers keep keys separately for different origins. If one person uses both example addresses, approve the browser key from each address under that same user. Changing app permissions affects both listeners immediately. The optional `session_minutes` in `[remote]` controls both session lifetimes, even in proxy-only mode. It defaults to 30 minutes.

Usernames can include spaces, punctuation and Unicode, for example `María L. García` or `王小明`. The dashboard trims surrounding whitespace. Names must be unique regardless of case. Leave out square brackets, line breaks and control characters. Even a user named `admin` can only access their assigned apps. Browser key labels are separate and still use lowercase letters, digits, underscores and hyphens.

1. On the local dashboard, choose **Remote users → Add user**. Enter a username, assign applications and save. A user can have zero authorized browsers. **App access** changes only the app list. Choose **All apps** to grant access to every current and future registered app (`apps = *` in the INI). Browser approval is still required. For a fixed list, leave **All apps** unchecked. Check the applications to assign. Search by shortcut to filter the list without changing any selections. Clearing a saved **All apps** selection starts the fixed list with the currently registered apps. Remove any unwanted apps before saving.
2. The remote user visits the HTTPS origin and sends you the public key shown on the approval page. Verify the sender through a trusted channel. The browser stores its non-exportable ECDSA P-256 private key in IndexedDB. It reuses the pair for the same browser profile and origin (scheme, host and port).
3. Choose **Browsers** beside that user. Paste the public key and click **Authorize**. A blank label generates a name such as `browser-1`. Expand an entry to inspect its key. The INI stores the user's `apps` list and any `key_<label>` entries under `[user:username]`. Private browser keys stay in the browser.
4. The user clicks **Check access**. Subsequent visits authenticate automatically by signing a single-use challenge. A short-lived HTTPS-only cookie references an in-memory session. Sessions expire on restart. Browser approvals survive.
5. **Revoke** removes one browser immediately and ends its sessions. **Forget this browser** revokes the current key on the server and then clears the local key. Both actions preserve the user and their app assignments. **Remove user** revokes every browser and deletes the user. Clearing site storage directly loses the local key without notifying pyserver. Use **Browsers** to revoke any leftover approval.

**Trust boundary.** Only grant access to trusted people. Each grant covers the entire app, including its commands, shared state and live updates. Apps run with the host account’s privileges and share a browser origin on each listener. A grant does not sandbox filesystem access or isolate users within an app. In particular, document editing, compiling, library management and deletion can affect files on the host. Review each app before granting access. Run only trusted scripts.

### How the manager works

The manager publishes `apps` when membership changes and `app/<name>` for each app’s status. A change in client count updates one row. The removal menu keeps its selection while unrelated apps change.

The gateway maintains separate connection pools for HTTP requests and WebSockets. These limits are independent of the [worker thread pool](#from-request-to-worker) inside each app. Each pool allows 100 active connections across all managed apps and listeners. Long-lived WebSockets leave the HTTP pool available for commands and file transfers. The gateway allows five seconds to acquire a connection and establish it. This timeout does not limit the duration of a transfer.

The manager indexes validated browser keys by owner. It checks access again after waiting for an app to start. Removing an app updates all affected users in one INI write. Existing comments and unrelated settings in their sections are preserved.

The manager authenticates forwarded requests with a per-launch credential. Each launch uses a separate loopback control connection with a one-time token. The child reports its listening port and client count there. Closing the connection requests shutdown. The manager observes process exit independently of terminal output. If a running app takes longer than ten seconds to exit, the manager kills that process. Apps should clean up their own helper processes.

### Source files

| Source | Responsibility |
| --- | --- |
| [`__main__.py`](pyserver/__main__.py) | Launch the manager |
| [_gateway.py](pyserver/_gateway.py) | HTTP and WebSocket forwarding, direct HTTPS and loopback proxy listeners |
| [_auth.py](pyserver/_auth.py) | Browser keys, challenges and in-memory sessions |
| [manager.py](pyserver/manager.py) | Dashboard API, shortcuts and child process management |
| [_config.py](pyserver/_config.py) | Validate folders, load settings and atomically update the INI |
| [_picker.py](pyserver/_picker.py) | Folder picker for Windows and Linux |
| [server.py](pyserver/server.py) | Lifecycle hooks, scheduled work, HTTP actions, queues and WebSocket delivery |
| [pyserver.js](pyserver/pyserver.js) | Browser requests, callbacks and reconnects |
| [dashboard.js](pyserver/dashboard/dashboard.js) | Local app controls and status |
| [users.js](pyserver/dashboard/users.js) | Local user management, browser approval and app assignments |
| [access.js](pyserver/dashboard/access.js) and [identity.js](pyserver/dashboard/identity.js) | Remote app list, browser identity and sign-in |

## Development

Install with `python -m pip install -e .` to work from this checkout. See [manager setup and upgrades](#installation-and-upgrades) for apps in separate environments.

See the [source files](#source-files) for the implementation of the manager, app server and JavaScript client.

Run the tests from the checkout. Python tests open temporary loopback ports. Only the JavaScript tests require Node.js.

```sh
python -B -m unittest discover -s pyserver/tests
node --test pyserver/tests/client.mjs
```
