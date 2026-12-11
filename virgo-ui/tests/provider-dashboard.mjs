import assert from 'node:assert/strict';

// Run only against the isolated local preview and browser documented in PMS_ARCHITECTURE.md.
const endpoint = 'http://127.0.0.1:9347';
const origin = 'http://127.0.0.1:5179';
const tab = await (await fetch(endpoint + '/json/new?about:blank', { method: 'PUT' })).json();
const socket = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
let id = 0;
let fixture;
const pending = new Map();
const day = '2026-12-10';
const ready = { available: true, complete: true, fresh: true };
const cases = [
  { provider: 'cloudbeds', label: 'Cloudbeds', name: 'Harbor Hotel', lookup: true, daily: true, availability: false },
  { provider: 'mews', label: 'Mews', name: 'Park Hotel', lookup: false, daily: false, availability: true },
  { provider: 'example', label: 'Example Stay', name: 'Example Hotel', lookup: false, daily: false, availability: false },
];
function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    pending.set(++id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
socket.onmessage = ({ data }) => {
  const message = JSON.parse(data);
  if (message.id) {
    const item = pending.get(message.id);
    if (message.error) item?.reject(new Error(message.error.message));
    else item?.resolve(message.result);
    pending.delete(message.id);
  }
  if (message.method === 'Fetch.requestPaused') {
    const { request, requestId } = message.params;
    const path = new URL(request.url).pathname;
    const { provider, label, name, lookup, daily, availability } = fixture;
    const integration = { display_name: label, resources: ['reservations', 'rooms'], capabilities: {
      availability_sync: availability, booked_night_lookup: lookup, provider_daily_report: daily,
      operational_occupancy: false,
    } };
    const email = 'fixture@example.test';
    let body = [];
    if (path === '/api/auth/session') body = { user: { email } };
    if (path === '/api/auth/profile') body = { email, display_name: 'Tester' };
    if (path === '/api/hotels') body = [{ id: provider, name: label, property_name: name, provider, integration, latest_date: day }];
    if (path === '/api/hotels/dashboard') body = {
      date: day, reportingToday: day, integration, liveUpdates: false,
      kpis: { occupancyToday: 0, roomsOccupied: 0, roomsAvailable: 8 },
      arrivalsToday: 1, departuresToday: 2,
      financial: { revenue: { status: ready, totals: { USD: '100' } } },
      dataStatus: { occupancy: ready, arrivals: ready, departures: ready },
      ...(daily ? { cloudbedsDashboard: { status: ready, metrics: { arrivals: 1 } } } : {}),
      ...(availability ? { availabilitySync: 'ready' } : {}),
    };
    if (path.endsWith('/occupancy-pacing')) body = { points: [], fresh: true };
    void send('Fetch.fulfillRequest', { requestId, responseCode: 200,
      responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
      body: Buffer.from(JSON.stringify(body)).toString('base64') }).catch(() => {});
  }
};
async function evaluate(expression) {
  const result = await send('Runtime.evaluate', { expression, returnByValue: true });
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.text);
  return result.result.value;
}
async function waitFor(expression) {
  for (let attempt = 0; attempt < 80; attempt++) {
    if (await evaluate(expression)) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error(expression + ' | ' + await evaluate('document.body.innerText.slice(0,500)'));
}
try {
  await send('Fetch.enable', { patterns: [{ urlPattern: origin + '/api/*' }] });
  for (fixture of cases) {
    await send('Page.navigate', { url: origin + '/?case=' + fixture.provider });
    await waitFor('Boolean([...document.querySelectorAll(".nav-item")].find(e => e.textContent.trim() === "Dashboard"))');
    await evaluate('[...document.querySelectorAll(".nav-item")].find(e => e.textContent.trim() === "Dashboard").click()');
    await waitFor('document.querySelector(".dashboard h1")?.textContent.includes(' + JSON.stringify(fixture.name) + ') && Boolean(document.querySelector(".dashboard-report"))');
    assert.equal(await evaluate('Boolean(document.querySelector(".booked-night-action"))'), fixture.lookup);
    assert.equal(await evaluate('Boolean(document.querySelector(".cloudbeds-daily-report"))'), fixture.daily);
    assert.equal(await evaluate('document.body.innerText.includes("Sync availability")'), fixture.availability);
    assert.equal(await evaluate('document.querySelector(".dashboard-report").textContent.includes("Booked occupancy")'), true);
    console.log(fixture.label + ': dashboard rendered with declared features.');
  }
} finally {
  socket.close();
  await fetch(endpoint + '/json/close/' + tab.id);
}
