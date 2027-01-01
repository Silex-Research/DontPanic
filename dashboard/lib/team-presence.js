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
    try { previous?.disconnect(); } catch { /* the connection is already gone */ }
  }

  // From here an expired lease and a revocation look the same, so a lost session
  // gets one fresh attempt. A retry has to show a view or renew before the next
  // one, otherwise it counts as refused.
  function open(retrying) {
    if (detached) return;
    disconnect('Connecting');
    const current = generation;
    let revision = -1;
    const closed = () => {
      if (current !== generation) return;
      if (session && !retrying) open(true);
      else disconnect('Access unavailable');
    };
    try {
      const connection = connect({
        project_id: projectId,
        onClose: closed,
        onSnapshot(view) {
          if (current !== generation || view.project_id !== projectId
              || !Number.isSafeInteger(view.revision) || view.revision <= revision) return;
          revision = view.revision;
          retrying = false;
          update(view, 'Online');
        },
      });
      if (!connection) return closed();
      if (current !== generation) return connection.disconnect();
      session = connection;
      heartbeat = setInterval(() => {
        if (current !== generation) return;
        try {
          if (connection.renew()) retrying = false;
          else closed();
        } catch { closed(); }
      }, connection.heartbeatMs);
    } catch {
      closed();
    }
  }

  const reconnect = () => open(false);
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
