import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { FIREBASE_REQUIRED_KEYS, initFirebaseRealtime } from '../../config-firebase.js';
import { createJarvis, pageModules } from '../../core.js';
import { createTeamService } from '../../functions/lib/team-session.js';
import firebasePage from '../../index-firebase.html?raw';
import vectors from '../../../scripts/dontpanic_orchestrate/tests/fixtures/seat_policy_vectors.json' with { type: 'json' };
import { createFirestoreStub } from '../helpers/firestore-stub.js';
import { setupChartMock, setupDOM } from '../helpers/setup.js';
import agents from '../fixtures/agents.json' with { type: 'json' };
import architecture from '../fixtures/architecture-view-state.json' with { type: 'json' };
import configInventory from '../fixtures/config-inventory.json' with { type: 'json' };
import snapshot from '../fixtures/state-snapshot.json' with { type: 'json' };
import tasks from '../fixtures/tasks.json' with { type: 'json' };
import whatNow from '../fixtures/what-now.json' with { type: 'json' };
import capabilities from '../fixtures/real-state/capabilities-status.json' with { type: 'json' };
import fleetSummary from '../fixtures/real-state/fleet-summary.json' with { type: 'json' };
import fleetWhatNow from '../fixtures/real-state/fleet-what-now.json' with { type: 'json' };
import operatorChannels from '../fixtures/real-state/operator-channels.json' with { type: 'json' };
import triage from '../fixtures/real-state/operator-triage.json' with { type: 'json' };

const projectId = 'demo-team';
const plan_id = 'plan-1';
const gate = 'pre_merge';
const now = '2026-12-31T23:55:00Z';
const gates = ['F001', 'F002'].map(feature_id => ({
  plan_id, gate_name: gate, feature_id, paused_at: now, approval_required: true,
  reason: 'private pause',
}));
const streams = {
  gates,
  decisions: [{ plan_id, decision_id: 'D001', title: 'Review <img>', by: 'uid-a', ts: now, body: 'private text' }],
  evidence_refs: [{ plan_id, feature_id: 'F002', uri: 'evidence/report', note: 'private note' }],
};
const history = [{ plan_id, gate: 'pre_impl', action: 'approve', by: 'uid-b', ts: now, feature_id: null }];
const initial = { project_id: projectId, revision: 1, streams, history };
const config = { projectId };
const roles = ['operator', 'collaborator', 'reviewer', 'approver', 'auditor', 'observer'];
const views = [];
beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  for (const view of views.splice(0)) view.handle.detach();
  document.body.replaceChildren();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

// T2b stand-in. The rights come from T2a's expected outcomes, never the client.
function setup({ submit = vi.fn(async () => true), source = initial } = {}) {
  const seats = { a: 'a_operator', b: 'b_operator' };
  const resolve = key => vectors.identities[key];
  const authorize = vi.fn((identity, request) => {
    const key = identity.uid === 'uid-a' ? 'a' : 'b';
    const seat = seats[key];
    const seatCase = seat === 'b_approver_pre_merge' ? 'b_approver' : seat;
    const row = vectors.seat_cases.find(r =>
      r.identity === key && r.seat === seatCase && r.plan?.plan_id === (request.plan_id || plan_id)
      && r.plan.owner_uid === 'uid-a');
    if (request.project_id !== projectId || !row) return { code: 'no_seat' };
    if (request.action === 'approve_gate' && request.gate !== 'pre_impl') {
      const match = vectors.gate_cases.find(r => r.action === request.action
        && r.identity === key && r.seat === seat && r.gate === request.gate
        && r.plan?.plan_id === request.plan_id && r.feature_id === request.feature_id
        && r.gate_state === 'two_features_on_pre_merge');
      return { code: match?.expect ?? 'gate_not_assigned' };
    }
    return { code: row.expect[request.action], redact_level: row.redact_level };
  });
  const service = createTeamService({
    projectId, leaseMs: 6000, now: () => Date.now(), resolve, authorize, submit,
  });
  if (source) service.publish(source);
  async function open(key, { jarvis = createJarvis(), transport = session => session } = {}) {
    const root = document.createElement('section');
    document.body.append(root);
    const connect = vi.fn(options => transport(service.connect(key, options)));
    const sdkLoader = vi.fn();
    const handle = await initFirebaseRealtime({ jarvis, config, team: { root, connect }, sdkLoader });
    expect(sdkLoader).not.toHaveBeenCalled();
    expect(handle?.attached).toBe(true);
    const view = { root, jarvis, handle, connect };
    views.push(view);
    return view;
  }
  return { service, open, seats, submit, authorize };
}

it.each(['a', 'b'])('uses the six T2a seats for identity %s, including ownership and gate assignment', async key => {
  const { service, open, seats } = setup();
  const other = { ...gates[0], gate_name: 'pre_impl', feature_id: null };
  service.publish({ ...initial, revision: 2, streams: { ...streams, gates: [other] } });
  for (const role of roles) {
    seats[key] = key + '_' + role;
    const { root, jarvis, handle } = await open(key);
    const allowed = role === 'operator' || (key === 'a' && ['collaborator', 'approver'].includes(role));
    expect(root.querySelectorAll('button')).toHaveLength(Number(allowed));
    expect(root.textContent).toContain('pre_impl');
    expect(root.querySelector('img')).toBeNull();
    expect(root.textContent).toContain('Review <img>');
    if (role === 'observer') {
      expect(root.textContent + JSON.stringify(jarvis.state)).not.toMatch(/private|uid-|evidence\/report/);
    } else {
      expect(root.textContent).toContain('uid-b');
      expect(root.textContent).toContain('evidence/report');
    }
    handle.detach();
  }
});

it('reconciles two clients after exactly one competing approval, preserving the sibling', async () => {
  const { open, service, submit, seats } = setup();
  seats.b = 'b_approver_pre_merge';
  const a = await open('a');
  const b = await open('b');
  expect(a.root.textContent).toContain('uid-b');
  expect(b.root.textContent).toContain('uid-a');
  const buttons = [a, b].map(v => v.root.querySelectorAll('button')[1]);
  expect(buttons.every(Boolean)).toBe(true);
  buttons.forEach(button => button.click());
  await vi.advanceTimersByTimeAsync(0);
  expect(submit).toHaveBeenCalledTimes(1);
  expect(submit).toHaveBeenCalledWith(vectors.identities.a, {
    project_id: projectId, plan_id, gate, feature_id: 'F002', action: 'approve_gate',
  });
  const record = { plan_id, gate, feature_id: 'F002', action: 'approve', by: 'uid-a', ts: now };
  service.publish({ ...initial, revision: 2, streams: { ...streams, gates: gates.slice(0, 1) },
    history: [...history, record] });
  service.publish(initial);
  for (const view of [a, b]) {
    expect(view.root.querySelectorAll('button')).toHaveLength(1);
    expect(view.jarvis.state.team.gates[0].feature_id).toBe('F001');
    expect(view.root.textContent).toMatch(/pre_merge.*F002.*uid-a/);
  }
  expect(a.jarvis.state.team.decisions).toEqual(b.jarvis.state.team.decisions);
});

it('removes a lost session at the lease boundary while live heartbeats keep other sessions present', async () => {
  const { open, service } = setup();
  const a = await open('a');
  const lost = service.connect('b', { project_id: projectId, onSnapshot: vi.fn(), onClose: vi.fn() });
  await vi.advanceTimersByTimeAsync(5999);
  expect(a.jarvis.state.team.presence).toEqual(['uid-a', 'uid-b']);
  await vi.advanceTimersByTimeAsync(1);
  expect(a.jarvis.state.team.presence).toEqual(['uid-a']);
  expect(lost.renew()).toBe(false);
  const b = await open('b');
  const second = await open('b');
  expect(a.jarvis.state.team.presence).toEqual(['uid-a', 'uid-b']);
  b.handle.detach();
  expect(a.jarvis.state.team.presence).toContain('uid-b');
  second.handle.detach();
  expect(a.jarvis.state.team.presence).toEqual(['uid-a']);
  a.handle.detach();
  expect(vi.getTimerCount()).toBe(0);
});

it('clears private data on downgrade, disconnect and denied reconnect, ignoring late deliveries', async () => {
  const { open, seats, service, submit } = setup();
  const a = await open('a');
  const b = await open('b');
  const stale = a.connect.mock.calls[0][0];
  const button = a.root.querySelector('button');
  const cached = a.jarvis.state.team;
  seats.a = 'a_observer';
  service.refresh();
  expect(JSON.stringify(a.jarvis.state) + a.root.textContent).not.toMatch(/private|uid-|evidence\/report/);
  stale.onSnapshot(cached);
  expect(a.root.textContent).not.toMatch(/private/);
  expect(a.root.querySelector('button')).toBeNull();
  a.handle.disconnect();
  expect(a.jarvis.state.team).toBeNull();
  expect(b.jarvis.state.team.presence).toEqual(['uid-b']);
  expect(b.root.textContent).toContain('D001 · uid-a');
  seats.a = 'a_operator_revoked';
  a.handle.reconnect();
  expect(a.connect).toHaveBeenCalledTimes(2);
  stale.onSnapshot({ ...cached, revision: 999 });
  stale.onClose();
  button.click();
  expect(submit).not.toHaveBeenCalled();
  expect(a.jarvis.state.team).toBeNull();
  expect(a.root.textContent).toMatch(/access/i);
  expect(a.root.textContent).not.toMatch(/private/);
  expect(b.jarvis.state.team.presence).toEqual(['uid-b']);
  seats.a = 'a_operator';
  a.handle.reconnect();
  expect(a.root.textContent).toContain('private text');
  a.handle.detach();
  window.dispatchEvent(new Event('online'));
  expect(a.connect).toHaveBeenCalledTimes(3);
  expect(a.root.textContent).toBe('');
});

it('refuses a revoked click before the next refresh and releases the listener', async () => {
  const { open, seats, service, submit } = setup();
  const a = await open('a');
  seats.a = 'a_operator_revoked';
  a.root.querySelector('button').click();
  await vi.advanceTimersByTimeAsync(0);
  expect(submit).not.toHaveBeenCalled();
  expect(a.jarvis.state.team).toBeNull();
  service.publish({ ...initial, revision: 3 });
  expect(a.jarvis.state.team).toBeNull();
  expect(vi.getTimerCount()).toBe(0);
});

it('rejects stale, cross-project, ambiguous and unassigned requests even without a button', async () => {
  const { service, seats, submit } = setup();
  seats.b = 'b_approver_pre_merge';
  let view;
  const session = service.connect('b', {
    project_id: projectId, onSnapshot: snapshot => { view = snapshot; }, onClose: vi.fn(),
  });
  const request = { project_id: projectId, gate, plan_id, feature_id: 'F001', revision: view.revision };
  for (const changes of [{ project_id: 'demo-other' }, { plan_id: 'plan-2' },
    { feature_id: null }, { feature_id: 'F003' }, { gate: 'pre_impl' }]) {
    expect(await session.approveGate({ ...request, ...changes })).toBe(false);
  }
  service.publish({ ...initial, revision: 2 });
  expect(await session.approveGate(request)).toBe(false);
  expect(submit).not.toHaveBeenCalled();
  expect(await session.approveGate({ ...request, revision: view.revision })).toBe(true);
  session.disconnect();
});

it('keeps rejected approvals pending and never displays transport errors as history', async () => {
  const submit = vi.fn().mockRejectedValueOnce(new Error('internal detail')).mockResolvedValue(true);
  const { open } = setup({ submit });
  const a = await open('a');
  a.root.querySelector('button').click();
  await vi.advanceTimersByTimeAsync(0);
  expect(a.root.textContent).toMatch(/could not/i);
  expect(a.root.textContent).not.toContain('internal detail');
  expect(a.jarvis.state.team.gates).toHaveLength(2);
  a.root.querySelector('button').click();
  expect(submit).toHaveBeenCalledTimes(2);
});

it('shuts down the legacy overlay and rejects late snapshots when entering team mode', async () => {
  const { service } = setup();
  const root = document.createElement('div');
  const jarvis = createJarvis();
  const firestore = createFirestoreStub(streams);
  let late;
  const sdkLoader = async () => ({
    callableFactory: () => vi.fn(),
    collection(path) {
      return { onSnapshot(next, error) {
        if (path.endsWith('/decisions')) late = next;
        return firestore.collection(path).onSnapshot(next, error);
      } };
    },
  });
  await initFirebaseRealtime({ jarvis, config, sdkLoader });
  expect(jarvis.state.decisions[0].body).toBe('private text');
  const handle = await initFirebaseRealtime({
    jarvis, config, team: { root, connect: options => service.connect('a_unverified', options) },
  });
  expect(firestore._listenerCount()).toBe(0);
  late(streams.decisions);
  expect(JSON.stringify(jarvis.state)).not.toMatch(/private|uid-/);
  expect(jarvis.realtimeActions).toBeFalsy();
  handle.detach();
});

it('prevents a delayed SDK bootstrap from restoring the raw overlay over a team session', async () => {
  const { service } = setup();
  const jarvis = createJarvis();
  const root = document.createElement('div');
  let finish;
  const loading = initFirebaseRealtime({
    jarvis, config, sdkLoader: () => new Promise(resolve => { finish = resolve; }),
  });
  const handle = await initFirebaseRealtime({
    jarvis, config, team: { root, connect: options => service.connect('a', options) },
  });
  const firestore = createFirestoreStub(streams);
  finish(firestore);
  expect(await loading).toBeNull();
  expect(firestore._listenerCount()).toBe(0);
  expect(jarvis.state.team.presence).toEqual(['uid-a']);
  handle.detach();
});

it('reconnects to the current snapshot after a network loss and discards old callbacks', async () => {
  const { service, open } = setup();
  const a = await open('a');
  const previous = a.connect.mock.calls[0][0];
  window.dispatchEvent(new Event('offline'));
  expect(a.root.textContent).toContain('Offline');
  expect(a.jarvis.state.team).toBeNull();
  service.publish({ ...initial, revision: 2, streams: { ...streams, gates: [] } });
  window.dispatchEvent(new Event('online'));
  previous.onClose();
  expect(a.root.textContent).toContain('No pending approvals');
  expect(a.jarvis.state.team.gates).toEqual([]);
  expect(a.connect).toHaveBeenCalledTimes(2);
});

it('invalidates a previously enabled action when ownership or the grant changes', async () => {
  const { open, seats, submit, service } = setup();
  seats.a = 'a_collaborator';
  const a = await open('a');
  expect(a.root.querySelectorAll('button')).toHaveLength(2);
  seats.a = 'a_approver';
  a.root.querySelector('button').click();
  await vi.advanceTimersByTimeAsync(0);
  expect(submit).not.toHaveBeenCalled();
  expect(a.root.querySelectorAll('button')).toHaveLength(0);
  service.publish({ ...initial, revision: 2, streams: {
    ...streams, gates: [{ ...gates[0], gate_name: 'pre_impl', feature_id: null }],
  } });
  expect(a.root.querySelectorAll('button')).toHaveLength(1);
});

it('does not restore private state from a late submission after revocation', async () => {
  let finish;
  const submit = vi.fn(() => new Promise(resolve => { finish = resolve; }));
  const { open, seats, service } = setup({ submit });
  const a = await open('a');
  a.root.querySelector('button').click();
  seats.a = 'a_operator_revoked';
  service.refresh();
  finish(true);
  await vi.advanceTimersByTimeAsync(0);
  expect(a.jarvis.state.team).toBeNull();
  expect(a.root.textContent).toContain('Access unavailable');
  expect(a.root.textContent).not.toMatch(/private|uid-|submitted/);
});

it('ignores foreign snapshots and withholds unavailable evidence and future actions', async () => {
  const { service, open, authorize } = setup();
  const original = authorize.getMockImplementation();
  authorize.mockImplementation((identity, request) => request.action === 'read_evidence'
    ? { code: 'role_not_permitted' } : original(identity, request));
  service.publish({ ...initial, revision: 2, streams: {
    ...streams, gates: [gates[0], { ...gates[1], approval_required: false }],
  } });
  const a = await open('a');
  service.publish({ ...initial, project_id: 'demo-other', revision: 3 });
  expect(a.jarvis.state.team.gates).toHaveLength(1);
  expect(a.jarvis.state.team.evidence_refs).toEqual([]);
  expect(a.root.textContent).not.toMatch(/F002|evidence\/report/);
});

// A laptop that slept or a tab the browser slowed: the clock moves, no timer ran.
const sleep = ms => vi.setSystemTime(Date.now() + ms);

it('restores the board with one fresh connection when a lease expires and access is intact', async () => {
  const { open, submit } = setup();
  const a = await open('a');
  for (const connections of [2, 3]) {
    sleep(10_000);
    await vi.advanceTimersByTimeAsync(3000);
    expect(a.connect).toHaveBeenCalledTimes(connections);
    expect(a.root.textContent).toMatch(/^TeamOnline.*private text/);
    expect(a.jarvis.state.team.presence).toEqual(['uid-a']);
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(a.connect).toHaveBeenCalledTimes(connections);
  }
  a.root.querySelector('button').click();
  await vi.advanceTimersByTimeAsync(0);
  expect(submit).toHaveBeenCalledTimes(1);
  expect(a.root.textContent).toContain('Approval submitted.');
  a.handle.detach();
  expect(vi.getTimerCount()).toBe(0);
});

it('keeps the board of a tab whose heartbeats always come later than the lease', async () => {
  const { open } = setup();
  const slowed = session => session && { ...session, heartbeatMs: 60_000 };
  const a = await open('a', { transport: slowed });
  for (let minute = 0; minute < 10; minute++) {
    await vi.advanceTimersByTimeAsync(60_000);
    expect(a.root.textContent).toMatch(/^TeamOnline.*private text/);
  }
});

it('survives repeated expiry while the first queue is still on its way', async () => {
  const { open, service } = setup({ source: null });
  const a = await open('a');
  for (let i = 0; i < 3; i++) {
    sleep(10_000);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(a.root.textContent).toBe('TeamConnecting');
  }
  service.publish(initial);
  expect(a.root.textContent).toMatch(/^TeamOnline.*private text/);
});

it('refuses a person revoked while the lease was expired after exactly one attempt', async () => {
  const { open, seats, submit } = setup();
  const a = await open('a');
  const button = a.root.querySelector('button');
  seats.a = 'a_operator_revoked';
  sleep(10_000);
  await vi.advanceTimersByTimeAsync(3000);
  const refused = () => {
    expect(a.root.textContent).toBe('TeamAccess unavailable');
    expect(a.jarvis.state).toEqual({ team: null });
  };
  refused();
  await vi.advanceTimersByTimeAsync(10 * 60_000);
  button.click();
  refused();
  expect(a.connect).toHaveBeenCalledTimes(2);
  expect(submit).not.toHaveBeenCalled();
  expect(vi.getTimerCount()).toBe(0);
});

it('makes one attempt after a dead connection, and none after a refusal that arrives late', async () => {
  const { open } = setup();
  const dead = () => { throw new Error('socket closed'); };
  const a = await open('a', { transport: session => ({ ...session, disconnect: dead }) });
  a.connect.mockImplementation(options => {
    setTimeout(options.onClose, 50);
    return { heartbeatMs: 3000, renew: () => true, disconnect: dead };
  });
  expect(() => a.connect.mock.calls[0][0].onClose()).not.toThrow();
  expect(a.connect).toHaveBeenCalledTimes(2);
  expect(a.root.textContent).toBe('TeamConnecting');
  await vi.advanceTimersByTimeAsync(10 * 60_000);
  expect(a.connect).toHaveBeenCalledTimes(2);
  expect(a.root.textContent).toBe('TeamAccess unavailable');
});

// The real shell with every shipped page, on a host that serves the static state files.
let boots = 0;
async function bootShell() {
  setupDOM();
  setupChartMock();
  const files = {
    agents, tasks, 'what-now': whatNow, 'fleet-summary': fleetSummary, 'fleet-what-now': fleetWhatNow,
    'capabilities-status': capabilities, 'architecture-view-state': architecture,
    'config-inventory': configInventory, 'operator-channels': operatorChannels,
    'operator-triage': { ...triage, generated_at: new Date().toISOString() },
    'state-snapshot': { ...snapshot, streams: { ...snapshot.streams, decisions: streams.decisions } },
  };
  const fetch = vi.fn(async url => {
    const file = files[url.replace(/.*\//, '').replace('.json', '')];
    return { ok: Boolean(file), json: async () => file };
  });
  vi.stubGlobal('fetch', fetch);
  const jarvis = createJarvis();
  vi.stubGlobal('Jarvis', jarvis);
  boots++;
  for (const page of pageModules) await import(`../../${page}?team=${boots}`);
  return { jarvis, fetch };
}

function expectOnlyTeam({ root, jarvis }) {
  expect(Object.keys(jarvis.state)).toEqual(['team']);
  for (const id of ['view-nav', 'page-container', 'project-selector-container']) {
    expect(document.getElementById(id).innerHTML).toBe('');
  }
  expect(document.querySelectorAll('button')).toHaveLength(root.querySelectorAll('button').length);
}

// Now, and after the time in which the shell would have reloaded its static files.
async function expectStaysClosed(view, status) {
  for (const wait of [0, 31_000]) {
    await vi.advanceTimersByTimeAsync(wait);
    // Checked before the link below, which would open any page that is still there.
    expect(view.jarvis.pages).toEqual([]);
    location.hash = '#mission-control';
    window.dispatchEvent(new Event('hashchange'));
    expect(view.root.textContent).toContain(status);
    expect(view.root.textContent + JSON.stringify(view.jarvis.state)).not.toMatch(/private|uid-|evidence\/report/);
    expectOnlyTeam(view);
  }
}

it('clears and stops every static page of the real shell, also after revocation and reconnect', async () => {
  const { open, seats, service } = setup();
  const { jarvis, fetch } = await bootShell();
  jarvis.ready = jarvis.init();
  await jarvis.ready;
  for (const { id } of jarvis.pages) {
    jarvis.switchTo(id);
    expect(jarvis.getPageEl(id).textContent.length).toBeGreaterThan(100);
  }
  jarvis.switchTo('cockpit');
  expect(document.querySelectorAll('[data-resolution]').length).toBeGreaterThan(0);
  expect(jarvis.state.operatorTriage.items).toHaveLength(7);
  await vi.advanceTimersByTimeAsync(30_000);
  const loaded = fetch.mock.calls.length;

  seats.a = 'a_observer';
  const a = await open('a', { jarvis });
  await expectStaysClosed(a, 'Online');
  seats.a = 'a_operator_revoked';
  service.refresh();
  await expectStaysClosed(a, 'Access unavailable');
  a.handle.reconnect();
  await expectStaysClosed(a, 'Access unavailable');
  a.handle.detach();
  await expectStaysClosed(a, '');
  expect(fetch).toHaveBeenCalledTimes(loaded);
  expect(vi.getTimerCount()).toBe(1); // only the header clock
});

it.each(['first load', 'reload'])('discards a static %s that finishes after team mode starts', async when => {
  const { open, seats } = setup();
  const { jarvis, fetch } = await bootShell();
  const serve = fetch.getMockImplementation();
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const hold = () => fetch.mockImplementation(async url => { await held; return serve(url); });
  let loading;
  if (when === 'first load') {
    hold();
    loading = jarvis.init();
  } else {
    await jarvis.init();
    hold();
    loading = jarvis.refreshState();
  }
  seats.a = 'a_observer';
  const a = await open('a', { jarvis });
  release();
  await loading;
  await vi.advanceTimersByTimeAsync(31_000);
  expect(jarvis.state.team.count).toBe(1);
  expect(document.getElementById('sync-status').textContent).toBe('Online');
  expectOnlyTeam(a);
});

it('never loads the static files when team mode starts before the shell does', async () => {
  const { open } = setup();
  const { jarvis, fetch } = await bootShell();
  const a = await open('a', { jarvis });
  await jarvis.init();
  await vi.advanceTimersByTimeAsync(31_000);
  expect(fetch).not.toHaveBeenCalled();
  expect(a.root.textContent).toContain('private text');
  expectOnlyTeam(a);
});

it('closes the static pages even when the team connection is not configured', async () => {
  const { jarvis } = await bootShell();
  await jarvis.init();
  const root = document.createElement('section');
  expect(await initFirebaseRealtime({ jarvis, config: null, team: { root, connect: vi.fn() } })).toBeNull();
  await vi.advanceTimersByTimeAsync(31_000);
  expect(JSON.stringify(jarvis.state)).not.toContain('private');
  expectOnlyTeam({ root, jarvis });
});

// Runs the script that index-firebase.html ships. Only the SDK download is replaced.
function runPageScript(sdkLoader) {
  const [, script] = firebasePage.match(/<script type="module">([^]*?)<\/script>/);
  const body = script.replace("import { initFirebaseRealtime } from './config-firebase.js';", '');
  expect(body).not.toBe(script);
  new Function('initFirebaseRealtime', body)(options => initFirebaseRealtime({ ...options, sdkLoader }));
}

const starts = ['before the page script', 'after the page script', 'on a page without its own config'];
it.each(starts.flatMap(start => [[start, 'a_observer', 'Online'], [start, 'a_operator_revoked', 'Access unavailable']]))(
  'keeps the page script out when team mode starts before the first load ends, %s, seat %s', async (start, seat, status) => {
    const { open, seats, service } = setup();
    seats.a = seat;
    const { jarvis, fetch } = await bootShell();
    const serve = fetch.getMockImplementation();
    let release;
    const held = new Promise(resolve => { release = resolve; });
    fetch.mockImplementation(async url => { await held; return serve(url); });
    jarvis.ready = jarvis.init();
    if (start !== starts[2]) {
      vi.stubGlobal('__JARVIS_FIREBASE_CONFIG__', Object.fromEntries(
        FIREBASE_REQUIRED_KEYS.map(key => [key, projectId])));
    }
    const firestore = createFirestoreStub(streams);
    const sdkLoader = vi.fn(async () => ({ ...firestore, callableFactory: () => vi.fn() }));

    if (start === starts[1]) {
      runPageScript(sdkLoader);
      await vi.advanceTimersByTimeAsync(0); // now it waits for the first load, ahead of the team call
    }
    const opening = open('a', { jarvis });
    if (start !== starts[1]) runPageScript(sdkLoader);
    release();
    const a = await opening;
    const expectTeamOnly = async (view, expected) => {
      await expectStaysClosed(view, expected);
      expect(firestore._listenerCount()).toBe(0);
      expect(jarvis.realtimeActions).toBeUndefined();
    };
    await expectTeamOnly(a, status);
    seats.a = 'a_operator_revoked';
    service.refresh();
    a.handle.reconnect();
    await expectTeamOnly(a, 'Access unavailable');
    // The next sign-in on the same page is a team call and still gets its board.
    seats.b = 'b_observer';
    await expectTeamOnly(await open('b', { jarvis }), 'Online');
    expect(sdkLoader).not.toHaveBeenCalled();
  });
