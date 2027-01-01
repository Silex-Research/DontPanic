// Each connection owns its callbacks. An old close or delayed snapshot must
// never affect the next sign-in, even if the same person comes back.
export function watchTeam({ projectId, connect, update }) {
  let session;
  let heartbeat;
  let generation = 0;
  let detached = false;

  function disconnect(status = 'Offline') {
    generation++;
    clearInterval(heartbeat);
    const previous = session;
    session = null;
    update(null, status);
    previous?.disconnect();
  }

  function reconnect() {
    if (detached) return;
    disconnect('Connecting');
    const current = generation;
    let revision = -1;
    const denied = () => {
      if (current === generation) disconnect('Access unavailable');
    };
    try {
      const connection = connect({
        project_id: projectId,
        onClose: denied,
        onSnapshot(view) {
          if (current !== generation || view.project_id !== projectId
              || !Number.isSafeInteger(view.revision) || view.revision <= revision) return;
          revision = view.revision;
          update(view, 'Online');
        },
      });
      if (!connection) return denied();
      if (current !== generation) return connection.disconnect();
      session = connection;
      heartbeat = setInterval(() => {
        if (current !== generation) return;
        try { if (!connection.renew()) denied(); } catch { denied(); }
      }, connection.heartbeatMs);
    } catch {
      denied();
    }
  }

  const offline = () => { if (!detached) disconnect(); };
  window.addEventListener('offline', offline);
  window.addEventListener('online', reconnect);
  reconnect();
  return {
    disconnect: offline,
    reconnect,
    approveGate: request => session?.approveGate(request) ?? false,
    detach() {
      if (detached) return;
      detached = true;
      window.removeEventListener('offline', offline);
      window.removeEventListener('online', reconnect);
      disconnect();
    },
  };
}
