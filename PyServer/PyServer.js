const decoder = new TextDecoder();

export async function call(name, args = {}) {
  let response;
  const body = JSON.stringify(args);
  try {
    response = await fetch('/api/' + encodeURIComponent(name), {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body
    });
  } catch (error) {
    throw new Error('Cannot reach the server for ' + name + '. Check that it is running.', {cause:error});
  }
  let result;
  try {
    result = await response.json();
  } catch (error) {
    throw new Error('Invalid or incomplete response for ' + name + ' (HTTP ' + response.status + ').', {cause:error});
  }
  if (!response.ok) throw new Error(result?.error || 'Request failed (HTTP ' + response.status + ').');
  return result;
}

function decode(data) {
  if (typeof data === 'string') return JSON.parse(data);
  const size = new DataView(data).getUint32(0);
  const header = decoder.decode(new Uint8Array(data, 4, size));
  return {...JSON.parse(header), value: data.slice(4 + size)};
}

// One socket per imported module. Registration alone never sends topic names.
const topics = new Map();
const latest = new Map();
const opened = new Set();
const closed = new Set();
const gaps = new Set();
let stop = null;
let online = false;

function invoke(handler, ...args) {
  try {
    const result = handler(...args);
    if (result instanceof Promise) result.catch(error => console.error(error));
  } catch (error) {
    console.error(error);
  }
}

function notify(handlers, ...args) {
  // A handler may register or remove listeners during delivery.
  for (const handler of [...handlers]) {
    if (handlers.has(handler)) invoke(handler, ...args);
  }
}

function listen(handlers, handler) {
  if (typeof handler !== 'function') throw new TypeError('Expected a callback');
  handlers.add(handler);
  return () => handlers.delete(handler);
}

export function on(topic, handler) {
  if (typeof topic !== 'string' || !topic) throw new TypeError('Expected a nonempty topic');
  const handlers = topics.get(topic) ?? new Set();
  const fresh = !handlers.has(handler);
  const remove = listen(handlers, handler);
  topics.set(topic, handlers);
  connect();
  if (fresh && latest.has(topic)) invoke(handler, latest.get(topic), 'publish');
  return () => {
    if (remove() && !handlers.size) topics.delete(topic);
  };
}

export function onConnect(handler) {
  const fresh = !opened.has(handler);
  const remove = listen(opened, handler);
  if (fresh && online) invoke(handler);
  return remove;
}

export function onDisconnect(handler) {
  return listen(closed, handler);
}

export function onGap(handler) {
  return listen(gaps, handler);
}

function dispatch(topic, value, kind) {
  if (kind === 'publish') latest.set(topic, value);
  const handlers = topics.get(topic);
  if (handlers) notify(handlers, value, kind);
}

function changeStatus(connected) {
  if (!connected) latest.clear();
  if (online === connected) return;
  online = connected;
  notify(online ? opened : closed);
}

function warnGap(n) {
  console.warn('Missed events', n);
}

export function connect() {
  if (!stop) stop = openSocket();
  return disconnect;
}

export function disconnect() {
  if (!stop) return;
  stop();
  stop = null;
  changeStatus(false);
}

function openSocket() {
  const url = new URL('/ws', location.href);
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  let socket, timer, stopped = false, delay = 500;
  function open() {
    socket = new WebSocket(url);
    socket.binaryType = 'arraybuffer';
    socket.onopen = () => {
      delay = 500;
      changeStatus(true);
    };
    socket.onmessage = ({data}) => {
      const msg = decode(data);
      if (msg.kind === 'gap') {
        if (gaps.size) notify(gaps, msg.missed);
        else warnGap(msg.missed);
      } else dispatch(msg.topic, msg.value, msg.kind);
    };
    socket.onclose = () => {
      if (stopped) return;
      timer = setTimeout(open, delay);
      delay = Math.min(10000, delay * 2);
      changeStatus(false);
    };
  }
  open();
  return () => {
    stopped = true;
    clearTimeout(timer);
    socket.onopen = socket.onmessage = socket.onclose = null;
    socket.close();
  };
}
