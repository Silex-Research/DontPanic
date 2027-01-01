// @vitest-environment node
import { describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { decide } from '../lib/auth.js';
import { approveGate, kanbanMove, triggerDispatch, readDashboard } from '../lib/callables.js';
import { createLazyMcpBridge } from '../lib/mcp-bridge.js';

const cases = JSON.parse(readFileSync(new URL('../../../scripts/dontpanic_orchestrate/tests/fixtures/seat_policy_vectors.json', import.meta.url), 'utf8'));
const project_id = 'project-1';
const uid = 'uid-a';
const planId = 'plan-1';
const gateName = 'pre_merge';
const featureId = 'F002';
const context = { auth: { uid, token: { dontpanic_role: 'operator' } } };

function request(role = 'operator') {
  const plan = {
    plan_id: planId, owner_uid: uid, project_id,
    human_gates: ['pre_merge'],
    gate_state: cases.gate_states.two_features_on_pre_merge,
  };
  const seat = { uid, role, project_id, active: true, gates: [[planId, gateName]] };
  const bridge = { call: vi.fn(async () => ({ ok: true })) };
  const deps = {
    bridge, project_id,
    resolveIdentity: vi.fn(async () => ({ uid, verified: true })),
    repository: {
      getSeat: vi.fn(async () => seat),
      getPlan: vi.fn(async () => plan),
    },
  };
  const data = { project_id, planId, gateName, featureId, currentColumn: 'todo', newColumn: 'in_progress' };
  return { deps, data, context, seat, plan };
}

describe('same role and gate decisions as T2a', () => {
  function decision(row, action, gate, state) {
    return decide({
      project_id, action, gate, feature_id: row.feature_id,
      identity: cases.identities[row.identity],
      seat: cases.seats[row.seat],
      plan: row.plan && { human_gates: cases.human_gates, ...row.plan, gate_state: cases.gate_states[state] },
    });
  }

  it.each(cases.seat_cases)('checks every action for $seat on $plan.plan_id', (row) => {
    for (const [action, code] of Object.entries(row.expect)) {
      const result = decision(row, action, action === 'approve_gate' ? 'pre_impl' : null, 'paused_on_pre_impl');
      expect(result.code).toBe(code);
      if (action === 'read_state') expect(result.redact_level).toBe(row.redact_level);
    }
  });

  it.each(cases.gate_cases)('checks $seat $action $gate $feature_id', (row) => {
    expect(decision(row, row.action, row.gate, row.gate_state).code).toBe(row.expect);
  });
});

describe('team callable boundary', () => {
  it.each(['operator', 'collaborator', 'reviewer', 'auditor', 'observer', 'approver'])('uses the current %s seat on buttons and drag', async (role) => {
    const req = request(role);
    for (const handler of [approveGate, kanbanMove, triggerDispatch]) {
      const allowed = ['operator','collaborator'].includes(role) || (role === 'approver' && handler === approveGate);
      req.deps.bridge.call.mockClear();
      if (allowed) {
        await handler(req);
        const [tool, args, scope] = req.deps.bridge.call.mock.calls[0];
        expect(scope).toMatchObject({ project_id, identity: { uid, verified: true } });
        expect(args).toEqual(handler === approveGate
          ? { confirm:true, plan:planId, gate:gateName, feature_id:featureId }
          : { confirm:true, plan:planId, feature:featureId });
        expect(tool).toBe(handler === approveGate ? 'approve_gate' : 'dispatch');
      } else {
        await expect(handler(req)).rejects.toMatchObject({ code:'permission-denied' });
        expect(req.deps.bridge.call).not.toHaveBeenCalled();
      }
    }
    await readDashboard(req);
    expect(req.deps.bridge.call).toHaveBeenLastCalledWith('state_snapshot',
      { plan: planId, redact_level: role === 'observer' ? 'public' : 'operator' }, expect.anything());
    req.seat.active = false;
    await expect(readDashboard(req)).rejects.toMatchObject({code:'permission-denied'});
  });

  it('cannot substitute ownership, gate, feature, project or a stale identity', async () => {
    const edits = [
      r => { r.plan.owner_uid = 'uid-b'; },
      r => { r.seat.role = 'approver'; r.seat.gates = [[planId, 'pre_impl']]; },
      r => { r.plan.plan_id = 'other'; },
      r => { r.data.featureId = 'F003'; },
      r => { delete r.data.featureId; },
      r => { r.data.project_id = 'other'; },
      r => { r.deps.repository.getSeat.mockResolvedValue(null); },
      r => { r.deps.resolveIdentity.mockResolvedValue({uid:'uid-b',verified:true}); },
      r => { r.deps.repository.getSeat.mockResolvedValueOnce(r.seat).mockResolvedValue(null); },
    ];
    for (const edit of edits) {
      const req = request('collaborator');
      edit(req);
      await expect(approveGate(req)).rejects.toThrow();
      expect(req.deps.bridge.call).not.toHaveBeenCalled();
    }
  });

  it('forwards a request-bound proof separately from untrusted tool arguments', async () => {
    const req = request('approver');
    const fetchImpl = vi.fn(async () => ({ok:true, json: async () => ({ result: { ok:true } })}));
    const issueProof = vi.fn(async () => 'fixture-reference');
    req.deps.bridge = createLazyMcpBridge({ configFactory: () => ({
      tunnelUrl: 'http://127.0.0.1', tunnelToken:'fixture', fetchImpl, issueProof, idFactory: () => 'one',
    }) });
    await approveGate(req);
    const payload = JSON.parse(fetchImpl.mock.calls[0][1].body);
    expect(payload.params._meta).toEqual({ project_id, proof:'fixture-reference' });
    delete payload.params._meta;
    expect(issueProof).toHaveBeenCalledWith({uid, verified:true}, project_id, payload);
    expect(payload.params.arguments).toEqual({plan: planId, gate: gateName, feature_id: featureId, confirm: true});
  });
});
