# pyserver

Build a local browser interface for a Python application. Python owns the data and runs commands. JavaScript renders the interface. Each application runs independently on one port, with no frontend build step.

## Design

**Commands have a caller. Updates have an audience.** HTTP pairs each command with its return value. A shared WebSocket lets Python push updates to every connected tab without polling. The two paths operate independently, so either message can arrive first.

![A browser calls increment over HTTP and receives its own result. Python sends state and events to all connected tabs over WebSockets.](docs/architecture.png)

**Serialize access to shared resources.** The server's `actions` dictionary maps a command name to a Python function, its queue and its cached call signature. Duplicate action names raise an error at registration. A FIFO queue lets one command at a time modify a resource across all tabs. Separate queues let unrelated work proceed. FIFO order starts when validated requests enter the queue, so it can differ from click order.

**Keep state separate from history.** A display needs the current count. A log needs each change. pyserver uses different storage for these two requirements.

| | Python server | JavaScript client |
| --- | --- | --- |
| `publish` | Replace the value in the `latest` dictionary for that topic. | Cache the value in the tab's `latest` map for new listeners. |
| `emit` | Append to one bounded ring buffer shared by all event topics. | Deliver the event to current listeners without caching it. |

Each client has its own read position. The server reads the unread end of the event buffer and the most recently changed topics, merging them in write order. Publishing uses no event slots. A slow client can miss events and skip intermediate state changes.

![With five slots and events A through G, a tab that read E gets F and G. A tab that read A gets a gap notice for B followed by C through G.](docs/history.png)

A gap notice counts unread events evicted from the buffer. Reconnecting restores current state and starts a fresh event subscription. Record important history separately.

## Installation

Use Python 3.10 or newer. In the manager environment and each app environment, install this checkout from its project root with `python -m pip install .`. For development use `python -m pip install -e .`. The package includes the dashboard, JavaScript client, aiohttp dependency and cryptography dependency. It needs no frontend build step.

### Upgrading

Save work and stop the previous manager. Install the same checkout in the manager and each app environment before restarting. The manager and child processes must agree on how managed apps start. Use `from pyserver import App` and import the JavaScript module from `./pyserver.js`. Use relative URLs for assets, app-specific APIs, workers and links so the app works both standalone and under its shortcut.

If you have an older `~/.pyserver.ini`, update it manually before starting. Rename app sections such as `[latex]` to `[app:latex]` and use `[app:proxy]` for an app named `proxy`. In `[remote]`, rename `cert` and `key` to `https_cert` and `https_key`. Unsupported sections and options stop startup and leave the file unchanged.

## Manage apps from one terminal

Run `python -m pyserver` or `pyserver` from any directory in the installed environment. The default browser opens the loopback dashboard. If necessary, use the address printed in the terminal. The first launch creates `~/.pyserver.ini` with direct HTTPS and proxy access disabled. The manager uses the active interpreter unless an app specifies its own.

### Network configuration

The top of the local dashboard lists **Local admin**, **Direct HTTPS** and **Proxy**. Each row shows whether the listener is on, its listening address and port, and any configured browser origin. An off row shows the configured address for reference. `127.0.0.1` means this computer only. `0.0.0.0` means all local IPv4 interfaces. For remote access, open the HTTPS origin in the browser.

### Add or remove an app

1. Open [the dashboard](http://localhost:8000/) and click **Add app** under **Manage apps**.
2. Click **Browse** or enter a full directory path. Choose a trusted folder with a regular `main.py` directly inside it. The picker runs on the server computer. On Windows, check the taskbar if the dialog is behind another window. A stalled Windows picker closes after three minutes. If Browse is unavailable, check the pyserver terminal for details or paste the path without quotes. You can use `~` for your home folder.
3. Edit the suggested shortcut if needed. For example, use `latex` for the LaTeX Editor.
4. To use a separate Python environment, browse for its folder or enter its full path, such as `~/.venvs/latex`. Leave **Virtual environment** blank to use the manager’s Python. Click **Add app** to save the registration. The app appears in all dashboards and stays stopped until you open it.
5. Click the linked **/latex** heading or bookmark [localhost:8000/latex](http://localhost:8000/latex) for the example above. Starting an app runs its code with your account's permissions.

To deregister an app, save any work, **Stop** it, then click **Remove app** under **Manage apps**. Choose the app and confirm with **Remove app**. Running apps are marked **stop first**. This removes its INI section and shortcut, leaving the project files intact. You can remove a missing or failed app too. Re-adding the folder creates a fresh registration.

```text
Browser → localhost:8000/latex → manager starts or reuses the editor
Browser ↔ localhost:8000/latex/ ↔ private editor process (HTTP and WebSocket)
```

- Click **/appname** beside the status dot to open the app in a new tab. pyserver starts it in its own directory if needed. Opening the same shortcut again reuses the running process. The manager reserves its loopback port, so a second manager on that port cannot start.
- **Restart** stops just that app and runs the saved Python code again. The operating system selects an available private port on every launch. The browser URL stays the same. In-memory state resets. Refresh open tabs for new HTML, CSS or JavaScript. **Stop** releases the port. Use the shortcut next time.
- **Stop All** under **Manage apps** stops all running and starting apps and leaves the dashboard available. **Stop**, **Stop All** and **Restart** act without confirmation. Save your work first.
- **Ctrl+C** stops the manager and all its children. Closing the dashboard leaves everything running.
- The dashboard shows process IDs, ports, startup times and connected WebSockets. Counts represent connections, not unique people. Changes arrive over WebSockets without polling. The terminal shows the apps’ standard output and errors. The manager forwards app requests, binary streams and WebSocket updates. Only the manager holds the per-launch credential needed to reach a managed child directly.
- After ten seconds in **Starting**, check for a native picker, errors in the terminal and the pyserver version in the app’s environment. After 30 seconds, the browser stops waiting, but the app can still start. Finish any folder selection, then refresh. Use **Stop** to cancel. If startup fails, the local app page shows the launch error or exit code. Check the pyserver terminal for the app’s own messages.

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

Use trusted scripts that call `app.run()` or `app.server()`. The manager supplies an available loopback port. Managed apps receive no interactive standard input. Standalone launches retain their own port settings and run independently of the manager.

| Setting | Meaning |
| --- | --- |
| `[server]` | The dashboard always binds to `127.0.0.1`. Change `port` if 8000 is busy and adjust bookmarked URLs. |
| `[remote]` | Optional [direct HTTPS](#direct-https) with a certificate and key on the manager. |
| `[proxy]` | Optional [tunnel or reverse proxy](#tunnel-or-reverse-proxy) using HTTP on `127.0.0.1`. |
| `[app:name]` | Shortcut name in lowercase letters, digits, hyphens or underscores. Start with a letter or digit. Names `server`, `remote`, `auth`, `ws` and `api` are reserved. |
| `path` | App folder containing `main.py`. Explicit script paths are rejected. Paths expand `~` and resolve relative to the INI file. Leave spaces unquoted. |
| `venv` | Optional environment directory. pyserver selects `bin/python` or Windows `Scripts/python.exe`. |
| `python` | Explicit interpreter path. Omit `venv` when using this option. |

By default apps inherit the manager's interpreter. Install pyserver 0.7.0 and the app's dependencies in each selected environment. Restart the manager after manual INI edits. Dashboard edits take effect immediately. No app code changes are required to switch between standalone and managed use.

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

The gateway uses separate pools for HTTP requests and WebSockets. Each pool allows 100 active connections across all managed apps and listeners. Long-lived WebSockets leave the HTTP pool available for commands and file transfers. The gateway allows five seconds to acquire a connection and establish it. This timeout does not limit the duration of a transfer.

The manager indexes validated browser keys by owner. It checks access again after waiting for an app to start. Removing an app updates all affected users in one INI write. Existing comments and unrelated settings in their sections are preserved.

Each launch uses a separate loopback connection with a one-time token. The child reports its listening port and client count there. Closing the connection requests shutdown. The manager observes process exit independently of terminal output. If a running app takes longer than three seconds to exit, the manager kills that process. Apps should clean up their own helper processes.

| Source | Responsibility |
| --- | --- |
| [__main__.py](pyserver/__main__.py) | Launch the manager |
| [_gateway.py](pyserver/_gateway.py) | HTTP and WebSocket forwarding, direct HTTPS and loopback proxy listeners |
| [_auth.py](pyserver/_auth.py) | Browser keys, challenges and in-memory sessions |
| [manager.py](pyserver/manager.py) | Dashboard API, shortcuts and child process management |
| [_config.py](pyserver/_config.py) | Validate folders, load settings and atomically update the INI |
| [_picker.py](pyserver/_picker.py) | Folder picker for Windows and Linux |
| [server.py](pyserver/server.py) | HTTP actions, FIFO queues, WebSockets, published state and event history |
| [pyserver.js](pyserver/pyserver.js) | Browser requests, callbacks and reconnects |
| [dashboard.js](pyserver/dashboard/dashboard.js) | Local app controls and status |
| [users.js](pyserver/dashboard/users.js) | Local user management, browser approval and app assignments |
| [access.js](pyserver/dashboard/access.js) and [identity.js](pyserver/dashboard/identity.js) | Remote app list, browser identity and sign-in |

## First app

Create a folder containing `main.py`, `web/index.html` and `web/app.js`. Only put public files under `web/`.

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

### [Python](pyserver/server.py)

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

**Network access.** Keep the loopback default for personal use. Standalone apps have no authentication or TLS. Use the manager for remote access.

### [JavaScript](pyserver/pyserver.js)

Import functions from `./pyserver.js`. The first `on()` opens the tab's shared WebSocket. The `topics` map associates each topic with a set of callbacks. Filtering happens in the browser.

| Signature | Behavior |
| --- | --- |
| `call(name, args = {})` | Return a promise for the HTTP result. Failures reject with a server, connection or response error. Requires no WebSocket. |
| `on(topic, callback)` | Invoke `callback(value, kind)` for matching updates. A cached publication is delivered immediately. |
| `onConnect(fn)`, `onDisconnect(fn)` | Observe connection changes. |
| `onGap(fn)` | Receive the number of missed events. |
| `disconnect()`, `connect()` | Stop automatic retries or reopen the shared connection. |

Each listener registration returns an unsubscribe function. The callback's `kind` is `"publish"` or `"emit"`. Binary payloads arrive as `ArrayBuffer`. Closing the socket clears the tab's cache and preserves its listeners.

## Tests

From the checkout, run `python -B -m unittest discover -s pyserver/tests` in the pyserver environment. These tests open temporary loopback ports. Run `node --test pyserver/tests/client.mjs` for the browser client. Node is only needed for this test.
