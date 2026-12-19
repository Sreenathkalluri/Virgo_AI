import assert from 'node:assert/strict';
import { test } from 'node:test';
import { watchDashboard } from '../src/dashboardLive.ts';

test('dashboard reconnects after repeated transient failures and deduplicates revisions', (t) => {
  const sockets = [];
  const timers = new Map();
  let nextTimer = 0;
  const originalWindow = globalThis.window;
  const originalDocument = globalThis.document;
  const originalWebSocket = globalThis.WebSocket;
  let stop;
  t.after(() => {
    stop?.();
    globalThis.window = originalWindow;
    globalThis.document = originalDocument;
    globalThis.WebSocket = originalWebSocket;
  });
  globalThis.window = {
    location: { href: 'https://virgo.example.invalid/' },
    setTimeout(callback, delay) {
      timers.set(++nextTimer, { callback, delay });
      return nextTimer;
    },
    clearTimeout(id) { timers.delete(id); },
  };
  globalThis.document = { hidden: false, addEventListener() {}, removeEventListener() {} };
  globalThis.WebSocket = class {
    constructor(url) { this.url = url; sockets.push(this); }
    close() {}
  };

  const revisions = [];
  let offline = 0;
  stop = watchDashboard('hotel-a', '2026-12-18', revision => revisions.push(revision), () => offline++);
  for (let attempt = 0; attempt < 5; attempt++) {
    sockets.at(-1).onclose({ code: 1013 });
    assert.equal(timers.size, 1);
    const [id, timer] = [...timers.entries()][0];
    assert.ok(timer.delay <= 37_500);
    timers.delete(id);
    timer.callback();
  }
  assert.equal(sockets.length, 6);
  assert.equal(offline, 5);
  assert.equal(sockets.at(-1).url.pathname, '/api/hotels/hotel-a/dashboard/live');
  sockets.at(-1).onmessage({ data: '{"revision":"one"}' });
  sockets.at(-1).onmessage({ data: '{"revision":"one"}' });
  assert.deepEqual(revisions, ['one']);
  sockets.at(-1).onclose({ code: 1008 });
  assert.equal(timers.size, 0);
  stop();
});
