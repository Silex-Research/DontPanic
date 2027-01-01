// In-process team adapter for a single project. Only the trusted sync side
// calls publish, with a complete operator projection and approval_history.
// Bind connect's context at the authenticated boundary. resolve and authorize
// are injected T2b lookups, submit is the authorized gate writer. No client
// supplied identity, local role table, Firestore writes or durable leases.
export function createTeamService({ projectId, leaseMs, now, resolve, authorize, submit }) {
  if (!projectId || !Number.isSafeInteger(leaseMs) || leaseMs < 2) {
    throw new Error('Project and lease duration required');
  }
  const sessions = new Set();
  const claimed = new Set();
  let source;
  let sequence = 0;

  function decision(identity, action, target = {}) {
    return authorize(identity, { project_id: projectId, action, ...target });
  }

  function access(session) {
    if (now() >= session.expires) return null;
    const identity = resolve(session.context);
    if (identity?.verified !== true || !identity.uid || identity.uid !== session.uid) return null;
    const read = decision(identity, 'read_state');
    if (read?.code !== 'allowed' || !['public', 'operator'].includes(read.redact_level)) return null;
    return { identity, level: read.redact_level };
  }

  function target(row) {
    return { plan_id: row.plan_id, gate: row.gate_name, feature_id: row.feature_id ?? null };
  }

  function key(row) {
    return JSON.stringify([row.plan_id, row.gate_name, row.feature_id ?? null, row.paused_at]);
  }

  function visible({ identity, level }, row) {
    if (!row.plan_id || (row.project_id != null && row.project_id !== projectId)) return false;
    const read = decision(identity, 'read_state', { plan_id: row.plan_id });
    return read?.code === 'allowed' && read.redact_level === level;
  }

  function canApprove(reader, row) {
    return reader?.level === 'operator' && row.approval_required === true
      && !claimed.has(key(row))
      && decision(reader.identity, 'approve_gate', target(row))?.code === 'allowed';
  }

  function project(reader, presence) {
    const privateView = reader.level === 'operator';
    const { streams, history = [] } = source;
    const permitted = row => visible(reader, row);
    const gates = streams.gates.filter(row => row.approval_required === true && permitted(row))
      .map(row => ({
        ...target(row),
        paused_at: row.paused_at,
        reason: privateView ? row.reason : null,
        canApprove: canApprove(reader, row),
      }));
    const decisions = streams.decisions.filter(permitted).map(row => ({
      plan_id: row.plan_id, decision_id: row.decision_id, ts: row.ts, title: row.title,
      by: privateView ? row.by : null, body: privateView ? row.body : null,
    }));
    for (const row of history.filter(permitted)) {
      decisions.push({
        plan_id: row.plan_id, gate: row.gate, feature_id: row.feature_id, action: row.action,
        ts: row.ts, by: privateView ? row.by : null,
      });
    }
    decisions.sort((a, b) => Date.parse(b.ts) - Date.parse(a.ts));
    const evidence_refs = privateView ? (streams.evidence_refs || []).filter(permitted)
      .filter(row => decision(reader.identity, 'read_evidence', {
        plan_id: row.plan_id, feature_id: row.feature_id,
      })?.code === 'allowed')
      .map(({ plan_id, feature_id, uri, type }) => ({ plan_id, feature_id, uri, type })) : [];
    return {
      project_id: projectId, revision: sequence, gates, decisions, evidence_refs,
      presence: privateView ? [...presence] : [], count: presence.length,
    };
  }

  function remove(session) {
    clearTimeout(session.timer);
    sessions.delete(session);
  }

  // Reconcile before any delivery, including renewals and membership changes.
  function refresh() {
    sequence++;
    const readers = new Map();
    for (const session of sessions) {
      let reader;
      try { reader = access(session); } catch { /* unavailable authority denies access */ }
      if (reader) readers.set(session, reader);
      else {
        remove(session);
        session.onClose();
      }
    }
    const presence = [...new Set([...sessions].map(s => s.uid))].sort();
    if (!source) return;
    for (const [session, reader] of readers) {
      try {
        session.onSnapshot(project(reader, presence));
      } catch {
        remove(session);
        session.onClose();
      }
    }
  }

  function publish(snapshot) {
    if (snapshot.project_id !== projectId || !Number.isSafeInteger(snapshot.revision)
        || (source && snapshot.revision <= source.revision)) return;
    source = snapshot;
    const current = new Set(source.streams.gates.map(key));
    for (const id of claimed) if (!current.has(id)) claimed.delete(id);
    refresh();
  }

  async function approve(session, request) {
    if (!sessions.has(session) || request.project_id !== projectId
        || !source || request.revision !== sequence) return false;
    const row = source.streams.gates.find(g => g.plan_id === request.plan_id
      && g.gate_name === request.gate && (g.feature_id ?? null) === request.feature_id);
    if (!row || claimed.has(key(row))) return false;
    const scope = target(row);
    const id = key(row);
    let accepted = false;
    try {
      const reader = access(session);
      if (!reader || !visible(reader, row) || !canApprove(reader, row)) return false;
      // Claim before awaiting the writer. Keep it until the next authoritative
      // removal. A successful call alone never fabricates decision history.
      claimed.add(id);
      accepted = await submit(reader.identity, {
        project_id: projectId, action: 'approve_gate', ...scope,
      }) === true;
      return accepted;
    } catch {
      return false;
    } finally {
      if (!accepted) claimed.delete(id);
      refresh();
    }
  }

  function connect(context, { project_id, onSnapshot, onClose }) {
    if (project_id !== projectId) return null;
    const identity = resolve(context);
    if (identity?.verified !== true || !identity.uid) return null;
    const session = { context, uid: identity.uid, onSnapshot, onClose };
    function arm() {
      clearTimeout(session.timer);
      session.expires = now() + leaseMs;
      session.timer = setTimeout(refresh, leaseMs);
    }
    sessions.add(session);
    arm();
    refresh();
    if (!sessions.has(session)) return null;
    return {
      heartbeatMs: Math.floor(leaseMs / 2),
      renew() {
        if (!sessions.has(session)) return false;
        if (now() < session.expires) arm();
        refresh();
        return sessions.has(session);
      },
      disconnect() {
        if (!sessions.has(session)) return;
        remove(session);
        refresh();
      },
      approveGate: request => approve(session, request),
    };
  }

  return { connect, publish, refresh };
}
