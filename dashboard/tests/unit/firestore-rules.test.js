// @vitest-environment node
// Run against a disposable Firestore emulator only. Set FIRESTORE_EMULATOR_JAR
// to the local emulator jar. No SDK, production config, or network account.
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { spawn } from 'node:child_process';
import { createServer } from 'node:net';
import { setTimeout as delay } from 'node:timers/promises';

const rules = readFileSync(new URL('../../../firestore.rules', import.meta.url), 'utf8');
const project = 'demo-198-seat-enforcement';
const jar = process.env.FIRESTORE_EMULATOR_JAR;
let emulator, base;

// Unsigned emulator identities. Even an operator claim cannot supply a seat.
function identity(uid) {
  const now = Math.floor(Date.now() / 1000);
  const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');
  return [encode({ alg: 'none', typ: 'JWT' }), encode({
    sub: uid, user_id: uid, aud: project, iat: now, exp: now + 3600,
    iss: 'https://securetoken.google.com/' + project, auth_time: now,
    firebase: { sign_in_provider: 'custom' }, dontpanic_role: 'operator',
  }), ''].join('.');
}

async function install(content) {
  const response = await fetch(base + '/emulator/v1/projects/' + project + ':securityRules', {
    method: 'PUT', headers: { 'content-type':'application/json' },
    body: JSON.stringify({ rules: { files: [{ name:'firestore.rules', content }] } }),
  });
  expect(response.status, await response.text()).toBe(200);
}

function request(path, uid, method='GET') {
  return fetch(base + '/v1/projects/' + project + '/databases/(default)/documents/' + path, {
    method, headers: uid ? { authorization: 'Bearer ' + identity(uid) } : {},
    body: method === 'PATCH' ? JSON.stringify({fields:{}}) : undefined,
  }).then(r => r.status);
}

describe.skipIf(!jar)('single-project mirror permissions', () => {
  beforeAll(async () => {
    const socket = createServer();
    await new Promise(resolve => socket.listen(0, '127.0.0.1', resolve));
    const port = socket.address().port;
    await new Promise(resolve => socket.close(resolve));
    base = 'http://127.0.0.1:' + port;
    emulator = spawn('java', ['-XX:ActiveProcessorCount=2', '-jar', jar, '--host', '127.0.0.1',
      '--port', String(port), '--project_id', project], { stdio:'ignore' });
    for (let i = 0; i < 100; i++) {
      if (emulator.exitCode !== null) throw Error('Firestore emulator exited');
      if (await fetch(base).catch(() => null)) return;
      await delay(100);
    }
    throw Error('Firestore emulator did not start');
  }, 15000);

  afterAll(async () => {
    if (emulator?.pid && emulator.exitCode === null) {
      const stopped = new Promise(resolve => emulator.once('exit', resolve));
      emulator.kill();
      await stopped;
    }
  }, 15000);

  const path = 'projects/demo-team/gates/one';
  it('fails closed without an authority, including for an authenticated claim', async () => {
    await install(rules);
    expect(await request(path, 'uid-a')).toBe(403);
    expect(await request(path)).toBe(403);
  });

  it('injects only the assignment lookup and exercises reads, writes and reconnect', async () => {
    // The fixture replaces the unresolved repository, never the permission checks.
    const roles = ['operator','collaborator','reviewer','approver','auditor','observer','unknown'];
    const assignments = roles.map(role => "request.auth.uid == '" + role + "' ? '" + role + "' : ").join('');
    await install(rules.replace('return null; // seat repository',
      "return projectId == 'demo-team' ? (" + assignments + "null) : null;"));
    for (const role of roles) {
      const allowed = !['unknown','observer'].includes(role);
      // A missing document is 404 only after a successful read authorization.
      expect(await request(path, role)).toBe(allowed ? 404 : 403);
      expect(await request('projects/demo-team/plans', role)).toBe(allowed ? 200 : 403);
      expect(await request('projects/demo-other/gates/one', role)).toBe(403);
      expect(await request('projects/demo-team/raw/one', role)).toBe(403);
      expect(await request(path, role, 'PATCH')).toBe(403);
      expect(await request(path, role, 'DELETE')).toBe(403);
    }
    expect(await request(path, 'unassigned')).toBe(403);
    expect(await request(path)).toBe(403);
    await install(rules);
    expect(await request(path, 'operator')).toBe(403);
  }, 15000);
});
