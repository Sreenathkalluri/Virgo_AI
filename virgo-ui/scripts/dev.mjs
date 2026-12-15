import { spawn } from 'node:child_process';
import { existsSync, readdirSync } from 'node:fs';
import { createConnection } from 'node:net';
import { delimiter, resolve } from 'node:path';
import { setTimeout as wait } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { createServer, loadEnv } from 'vite';

const backend = fileURLToPath(new URL('../../backend/', import.meta.url));
const windows = process.platform === 'win32';
const python = resolve(backend, windows ? 'venv/Scripts/python.exe' : 'venv/bin/python');
const apiHost = '127.0.0.1';
const frontend = fileURLToPath(new URL('../', import.meta.url));
const apiPort = Number(loadEnv('development', frontend, 'VIRGO_DEV_API_').VIRGO_DEV_API_PORT ?? 8000);
if (!Number.isInteger(apiPort) || apiPort < 1 || apiPort > 65535) {
  throw new Error('VIRGO_DEV_API_PORT must be a valid local port.');
}
const shutdown = new AbortController();
let ownedApi;
let vite;

function portIsListening() {
  return new Promise(resolvePort => {
    const socket = createConnection({ host: apiHost, port: apiPort });
    function finish(listening) {
      socket.destroy();
      resolvePort(listening);
    }
    socket.once('connect', () => finish(true));
    socket.once('error', () => finish(false));
    socket.setTimeout(1000, () => finish(false));
  });
}

function stopOwnedApi() {
  if (!ownedApi?.pid) return;
  if (windows) {
    // The Windows virtual-environment launcher starts Python as a child process.
    spawn('taskkill.exe', ['/PID', String(ownedApi.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
      .on('error', () => ownedApi?.kill());
  } else {
    ownedApi.kill();
  }
}

function apiEnvironment() {
  if (!windows || !process.env.ProgramFiles) return process.env;
  const postgres = resolve(process.env.ProgramFiles, 'PostgreSQL');
  if (!existsSync(postgres)) return process.env;

  // Psycopg can use the installed libpq if Windows blocks its bundled DLL.
  const libraryPaths = readdirSync(postgres, { withFileTypes: true })
    .filter(entry => entry.isDirectory())
    .map(entry => resolve(postgres, entry.name, 'bin'))
    .filter(bin => existsSync(resolve(bin, 'libpq.dll')))
    .sort((first, second) => second.localeCompare(first, undefined, { numeric: true }));
  if (!libraryPaths.length) return process.env;

  const pathKey = Object.keys(process.env).find(key => key.toLowerCase() === 'path') ?? 'PATH';
  const searchPath = [process.env[pathKey], ...libraryPaths].filter(Boolean).join(delimiter);
  return { ...process.env, [pathKey]: searchPath };
}

async function startApi() {
  if (await portIsListening()) return;
  if (!existsSync(python)) throw new Error('Create backend/venv and install backend/requirements.txt before starting the app.');
  if (shutdown.signal.aborted) return;
  const child = spawn(python, ['-m', 'uvicorn', 'main:app', '--host', apiHost, '--port', String(apiPort)], {
    cwd: backend, env: apiEnvironment(), stdio: 'inherit', windowsHide: true,
  });
  ownedApi = child;
  child.once('error', error => console.error('[local API]', error.message));
  child.once('close', () => { if (ownedApi === child) ownedApi = undefined; });
}

async function waitForApi() {
  for (let attempt = 0; attempt < 30 && !shutdown.signal.aborted; attempt += 1) {
    try {
      const response = await fetch('http://' + apiHost + ':' + apiPort + '/auth/session', { signal: AbortSignal.timeout(1000) });
      const session = response.ok ? await response.json() : null;
      if (session && Object.hasOwn(session, 'user')) return;
    } catch {
      // Uvicorn can still be starting.
    }
    await wait(500, undefined, { signal: shutdown.signal });
  }
  throw new Error(`The local API did not become ready on port ${apiPort}. Check the FastAPI output above.`);
}

async function superviseApi() {
  while (!shutdown.signal.aborted) {
    await wait(3000, undefined, { signal: shutdown.signal });
    if (ownedApi || await portIsListening()) continue;
    try {
      console.log('[local API] Restarting FastAPI.');
      await startApi();
      await waitForApi();
    } catch (error) {
      if (!shutdown.signal.aborted) console.error('[local API]', error.message);
    }
  }
}

function stop() {
  if (shutdown.signal.aborted) return;
  shutdown.abort();
  stopOwnedApi();
  void vite?.close();
}

process.once('SIGINT', stop);
process.once('SIGTERM', stop);

try {
  await startApi();
  await waitForApi();
  vite = await createServer({ configLoader: 'native' });
  if (!shutdown.signal.aborted) {
    await vite.listen();
    vite.printUrls();
    await superviseApi();
  } else {
    await vite.close();
  }
} catch (error) {
  if (!shutdown.signal.aborted) {
    console.error('[dev]', error.message);
    process.exitCode = 1;
    stop();
  }
}
