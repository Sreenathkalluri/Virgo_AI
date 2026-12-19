export function watchDashboard(
  hotel: string,
  date: string,
  onRevision: (revision: string) => void,
  onOffline: () => void,
) {
  const url = new URL(`/api/hotels/${encodeURIComponent(hotel)}/dashboard/live`, window.location.href);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  url.searchParams.set('snapshot_date', date);
  let socket: WebSocket | undefined;
  let retry: number | undefined;
  let watchdog: number | undefined;
  let delay = 1000;
  let revision: string | undefined;

  function connect() {
    if (document.hidden) return;
    const connection = new WebSocket(url);
    socket = connection;
    const waitForHeartbeat = () => {
      window.clearTimeout(watchdog);
      watchdog = window.setTimeout(() => connection.close(), 45_000);
    };
    waitForHeartbeat();
    connection.onmessage = event => {
      if (socket !== connection) return;
      let message: { revision?: unknown } | null;
      try {
        message = JSON.parse(event.data);
      } catch {
        return;
      }
      const received = message?.revision;
      if (typeof received !== 'string') return;
      waitForHeartbeat();
      delay = 1000;
      if (revision !== received) {
        revision = received;
        onRevision(received);
      }
    };
    connection.onclose = event => {
      if (socket !== connection) return;
      stop();
      onOffline();
      if ([1000, 1008].includes(event.code)) return;
      retry = window.setTimeout(connect, delay * (0.75 + Math.random() * 0.5));
      delay = Math.min(delay * 2, 30_000);
    };
  }

  function stop() {
    window.clearTimeout(retry);
    window.clearTimeout(watchdog);
    const previous = socket;
    socket = undefined;
    revision = undefined;
    previous?.close();
  }

  function visibilityChanged() {
    if (document.hidden) {
      stop();
      onOffline();
    } else {
      delay = 1000;
      connect();
    }
  }

  document.addEventListener('visibilitychange', visibilityChanged);
  connect();
  return () => {
    document.removeEventListener('visibilitychange', visibilityChanged);
    stop();
  };
}
