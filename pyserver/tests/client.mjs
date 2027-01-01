// Optional browser-client checks using Node's built-in test runner.
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';

const source = await readFile(new URL('../pyserver.js', import.meta.url), 'utf8');

test('topic dispatch, caching, reconnection and error handling', async () => {
  const sockets = [];
  // Give the in-memory module the same URL it would have behind the gateway.
  const moduleURL = 'http://127.0.0.1:8000/demo/pyserver.js';
  const script = source.replace('import.meta.url', JSON.stringify(moduleURL));
  globalThis.WebSocket = class {
    constructor(url, protocol) {
      assert.equal(url.href, 'ws://127.0.0.1:8000/demo/ws');
      assert.equal(protocol, 'pyserver.topics.v1');
      this.sent = [];
      sockets.push(this);
    }
    send(data) { this.sent.push(JSON.parse(data)); }
    close() { this.onclose?.(); }
    sendToBrowser(message) { this.onmessage({data: JSON.stringify(message)}); }
  };
  globalThis.fetch = async url => {
    assert.equal(url.href, 'http://127.0.0.1:8000/demo/api/square');
    return {ok: true, json: async () => 4};
  };
  const client = await import('data:text/javascript,' + encodeURIComponent(script));
  const status = [], first = [], second = [], events = [], missed = [];
  client.onConnect(() => status.push(true));
  client.onDisconnect(() => status.push(false));
  client.onGap(n => missed.push(n));
  assert.equal(await client.call('square', {number: 2}), 4);
  const bytes = [0, 127, 128, 255];
  globalThis.fetch = async () => new Response(new Uint8Array(bytes), {
    headers: {'Content-Type':'Application/Octet-Stream; charset=binary'}
  });
  assert.deepEqual([...new Uint8Array(await client.call('capture'))], bytes);
  globalThis.fetch = async () => new Response(new Uint8Array());
  await assert.rejects(client.call('invalid'), /incomplete response/);
  globalThis.fetch = async () => new Response('{"error":"device busy"}', {status:400});
  await assert.rejects(client.call('capture'), /device busy/);
  const requests = [];
  globalThis.fetch = async url => {
    requests.push(String(url));
    if (requests.length === 1) return new Response('', {status:401, headers:{'X-Session':'expired'}});
    if (url === '/auth/apps') return Response.json({apps:['demo']});
    return new Response(new Uint8Array(), {headers:{'Content-Type':'application/octet-stream'}});
  };
  assert.equal((await client.call('capture')).byteLength, 0);
  assert.deepEqual(requests, ['http://127.0.0.1:8000/demo/api/capture', '/auth/apps',
                              'http://127.0.0.1:8000/demo/api/capture']);
  assert.equal(sockets.length, 0);

  const remove = client.on('count', v => first.push(v));
  client.connect();
  assert.equal(sockets.length, 1);
  const socket = sockets[0];
  client.on('removed before open', () => {})();
  assert.deepEqual(socket.sent, []);
  socket.onopen();
  assert.deepEqual(socket.sent, [{subscribe:'count'}]);
  socket.sendToBrowser({kind: 'publish', topic: 'count', value: 0});
  socket.sendToBrowser({kind: 'emit', topic: 'log', value: 'old'});
  client.on('count', v => second.push(v));
  client.on('log', v => events.push(v));
  assert.deepEqual(second, [0]);
  assert.deepEqual(events, []);
  socket.sendToBrowser({kind: 'publish', topic: 'count', value: 1});
  remove();
  assert.deepEqual(socket.sent, [{subscribe:'count'}, {subscribe:'log'}]);
  socket.sendToBrowser({kind: 'publish', topic: 'count', value: 2});
  socket.sendToBrowser({kind: 'emit', topic: 'log', value: 'new'});
  socket.sendToBrowser({kind: 'gap', missed: 3});
  assert.deepEqual(first, [0, 1]);
  assert.deepEqual(second, [0, 1, 2]);
  assert.deepEqual(events, ['new']);
  assert.deepEqual(missed, [3]);

  const binary = [];
  client.on('data', v => binary.push([...new Uint8Array(v)]));
  const header = new TextEncoder().encode(JSON.stringify({kind:'emit',topic:'data'}));
  const frame = new Uint8Array(4 + header.length + 2);
  new DataView(frame.buffer).setUint32(0, header.length);
  frame.set(header, 4);
  frame.set([10, 20], 4 + header.length);
  socket.onmessage({data:frame.buffer});
  socket.onmessage({data:frame.buffer});
  assert.deepEqual(binary, [[10,20],[10,20]]);
  const cached = [];
  const off = client.on('camera', v => cached.push(v));
  socket.sendToBrowser({kind:'publish', topic:'camera', value:1});
  off();
  off();
  socket.sendToBrowser({kind:'publish', topic:'camera', value:2});
  client.on('camera', v => cached.push(v))();
  assert.deepEqual(cached, [1]);
  assert.deepEqual(socket.sent.slice(3), [{subscribe:'camera'}, {unsubscribe:'camera'},
                                         {subscribe:'camera'}, {unsubscribe:'camera'}]);

  socket.close();
  const late = [];
  client.on('count', v => late.push(v));
  assert.deepEqual(late, []);
  await new Promise(resolve => setTimeout(resolve, 550));
  assert.equal(sockets.length, 2);
  sockets[1].onopen();
  assert.deepEqual(sockets[1].sent, [{subscribe:'count'}, {subscribe:'log'}, {subscribe:'data'}]);
  sockets[1].sendToBrowser({kind: 'publish', topic: 'count', value: 3});
  assert.deepEqual(late, [3]);
  client.disconnect();
  assert.deepEqual(status, [true, false, true, false]);
  client.connect();
  sockets[2].onopen();
  sockets[2].sendToBrowser({kind: 'publish', topic: 'count', value: 4});
  assert.deepEqual(late, [3, 4]);
  client.disconnect();
  globalThis.fetch = async () => ({status:502, json:async () => {throw new SyntaxError();}});
  await assert.rejects(client.call('test'), /incomplete response.*502/);
  let attempts = 0;
  globalThis.fetch = async () => { attempts++; throw new TypeError(); };
  await assert.rejects(client.call('test'), /Cannot reach/);
  assert.equal(attempts, 1);
});
