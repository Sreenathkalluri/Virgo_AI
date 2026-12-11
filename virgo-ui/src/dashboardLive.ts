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
  let consecutiveFailures = 0;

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
      consecutiveFailures = 0;
      if (revision !== received) {
        revision = received;
        onRevision(received);
      }
    };
    connection.onclose = event => {
      if (socket !== connection) return;
      stop();
      onOffline();
      consecutiveFailures += 1;
      if (consecutiveFailures >= 3 || [1000, 1008].includes(event.code)) return;
      retry = window.setTimeout(connect, delay);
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
      consecutiveFailures = 0;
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
