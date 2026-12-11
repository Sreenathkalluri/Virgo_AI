import react from '@vitejs/plugin-react';
import { setDefaultResultOrder } from 'node:dns';
import { fileURLToPath } from 'node:url';
import { defineConfig, loadEnv } from 'vite';

setDefaultResultOrder('ipv4first');

const contentSecurityPolicy = [
  "default-src 'self'", "script-src 'self'", "style-src 'self' 'unsafe-inline'",
  "font-src 'self'", "img-src 'self' data:", "connect-src 'self'", "object-src 'none'",
  "base-uri 'none'", "form-action 'self'",
].join('; ');

export default defineConfig(({ mode }) => {
  const devApiPort = Number(loadEnv(mode, process.cwd(), 'VIRGO_DEV_API_').VIRGO_DEV_API_PORT ?? 8000);
  if (!Number.isInteger(devApiPort) || devApiPort < 1 || devApiPort > 65535) {
    throw new Error('VIRGO_DEV_API_PORT must be a valid local port.');
  }
  const publicEnv = loadEnv(mode, process.cwd(), 'VITE_');
  const privateNames = Object.keys(publicEnv).filter(name =>
    /(?:API_?KEY|TOKEN|SECRET|PASSWORD|PRIVATE_?KEY|CREDENTIAL|DATABASE_?URL)/i.test(name));
  if (privateNames.length) {
    throw new Error(`Move secret settings out of the frontend environment: ${privateNames.join(', ')}`);
  }
  return {
  plugins: [react(), {
    name: 'virgo-content-security-policy',
    apply: 'build',
    transformIndexHtml() {
      return [{ tag: 'meta', attrs: { 'http-equiv': 'Content-Security-Policy', content: contentSecurityPolicy },
        injectTo: 'head-prepend' }];
    },
  }],
  preview: {
    headers: {
      'Content-Security-Policy': contentSecurityPolicy + "; frame-ancestors 'none'",
      'X-Content-Type-Options': 'nosniff',
      'X-Frame-Options': 'DENY',
      'Referrer-Policy': 'no-referrer',
      'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
    },
  },
  server: {
    host: 'localhost',
    port: 5713,
    strictPort: true,
    fs: {
      strict: true,
      allow: [fileURLToPath(new URL('.', import.meta.url))],
      deny: ['.env', '.env.*', '*.{crt,pem,key,pfx,p12,dump,backup,bak,sql,sqlite,sqlite3}',
        '**/.git/**', '**/.aws/**', '**/.codex/**'],
    },
    proxy: {
      '^/api(?:/|$)': {
        target: `http://127.0.0.1:${devApiPort}`,
        changeOrigin: false,
        ws: true,
        rewrite: path => path.replace(/^\/api/, ''),
        configure: proxy => {
          proxy.on('error', (_error, _request, response) => {
            if ('writeHead' in response && !response.headersSent && !response.writableEnded) {
              response.writeHead(503, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
              response.end(JSON.stringify({ detail: 'The local API is temporarily unavailable. Please try again shortly.' }));
            }
          });
        },
      },
    },
  },
  };
});
