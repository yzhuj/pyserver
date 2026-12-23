// Optional browser-client checks using Node's built-in test runner.
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';

const source = await readFile(new URL('../PyServer.js', import.meta.url), 'utf8');

test('topic dispatch, caching, reconnection and independent legacy sockets', async () => {
  const sockets = [];
  globalThis.location = new URL('http://127.0.0.1:8000/');
  globalThis.WebSocket = class {
    constructor(url) {
      assert.equal(url.href, 'ws://127.0.0.1:8000/ws');
      sockets.push(this);
    }
    close() { this.onclose?.(); }
    sendToBrowser(message) { this.onmessage({data: JSON.stringify(message)}); }
  };
  globalThis.fetch = async () => ({ok: true, json: async () => 4});
  const client = await import('data:text/javascript,' + encodeURIComponent(source));
  const status = [], first = [], second = [], events = [], missed = [];
  client.onConnect(() => status.push(true));
  client.onDisconnect(() => status.push(false));
  client.onGap(n => missed.push(n));
  assert.equal(await client.call('square', {number: 2}), 4);
  assert.equal(sockets.length, 0);

  const remove = client.on('count', v => first.push(v));
  client.connect();
  assert.equal(sockets.length, 1);
  const socket = sockets[0];
  socket.onopen();
  socket.sendToBrowser({kind: 'publish', topic: 'count', value: 0});
  socket.sendToBrowser({kind: 'emit', topic: 'log', value: 'old'});
  client.on('count', v => second.push(v));
  client.on('log', v => events.push(v));
  assert.deepEqual(second, [0]);
  assert.deepEqual(events, []);
  socket.sendToBrowser({kind: 'publish', topic: 'count', value: 1});
  remove();
  socket.sendToBrowser({kind: 'publish', topic: 'count', value: 2});
  socket.sendToBrowser({kind: 'emit', topic: 'log', value: 'new'});
  socket.sendToBrowser({kind: 'gap', missed: 3});
  assert.deepEqual(first, [0, 1]);
  assert.deepEqual(second, [0, 1, 2]);
  assert.deepEqual(events, ['new']);
  assert.deepEqual(missed, [3]);

  socket.close();
  const late = [];
  client.on('count', v => late.push(v));
  assert.deepEqual(late, []);
  await new Promise(resolve => setTimeout(resolve, 550));
  assert.equal(sockets.length, 2);
  sockets[1].onopen();
  sockets[1].sendToBrowser({kind: 'publish', topic: 'count', value: 3});
  assert.deepEqual(late, [3]);
  client.disconnect();
  assert.deepEqual(status, [true, false, true, false]);
  client.connect();
  sockets[2].onopen();
  sockets[2].sendToBrowser({kind: 'publish', topic: 'count', value: 4});
  assert.deepEqual(late, [3, 4]);
  const received = [];
  const stop = client.connect((...args) => received.push(args));
  sockets[3].sendToBrowser({kind: 'emit', topic: 'log', value: 'legacy'});
  assert.deepEqual(received, [['log', 'legacy', 'emit']]);
  stop();
  client.disconnect();
});
