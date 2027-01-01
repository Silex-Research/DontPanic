// Standalone operator configuration. Team sessions use authorize below.
export const ROLE_OPERATOR = 'operator';
export const ROLE_OBSERVER = 'observer';

export class AuthError extends Error {
  constructor(code, message) {
    super(message);
    this.name = 'AuthError';
    this.code = code;
  }
}

export function parseOperatorAllowlist(raw) {
  if (!raw) return new Set();
  return new Set(
    String(raw)
      .split(/[;,\s]+/)
      .map((s) => s.trim())
      .filter((s) => s.length > 0),
  );
}

export function resolveRole({ authContext, operatorUids }) {
  if (!authContext || !authContext.uid) {
    throw new AuthError('unauthenticated', 'sign-in required');
  }
  if (operatorUids && operatorUids.has(authContext.uid)) return ROLE_OPERATOR;
  if (authContext.token && authContext.token.dontpanic_role === ROLE_OPERATOR) {
    return ROLE_OPERATOR;
  }
  return ROLE_OBSERVER;
}

export function requireOperator(context, operatorUids) {
  const role = resolveRole({
    authContext: context && context.auth,
    operatorUids,
  });
  if (role !== ROLE_OPERATOR) {
    throw new AuthError(
      'permission-denied',
      'Operator role required for state-changing actions',
    );
  }
  return role;
}

// T2a preflight for dashboard actions. The local MCP independently reloads the
// plan, verifies the person and enforces seat_policy.decide before any write.
function gateDecision(action, plan, gate, feature) {
  if (gate === 'breaker:global_circuit_breaker') return 'gate_not_clearable';
  const state = plan.gate_state ?? {};
  const declared = (plan.human_gates ?? []).includes(gate);
  const stages = ['pre_impl', 'pre_merge'];
  const pending = state.pending_stage == null
    ? (state.pause_gates ?? []).filter(name => stages.includes(name))
    : [state.pending_stage];
  if (action === 'resume') {
    if (gate.startsWith('pre_resume_after_child:')) return 'gate_not_clearable';
    const active = [...(state.active_breakers ?? []), ...(state.active_defers ?? [])];
    if (!declared && !active.includes(gate)) return 'gate_not_pending';
    const cleared = state.cleared_gates ?? [];
    if (stages.includes(gate) && (!pending.includes(gate) ||
        (Array.isArray(cleared) ? cleared.includes(gate) : cleared[gate]))) return 'gate_not_pending';
  } else if (!declared && !/^(breaker|defer|pre_resume_after_child):/.test(gate) && gate !== plan.drift_gate) {
    return 'gate_not_pending';
  }
  if (stages.includes(gate) && (pending.length || gate === 'pre_merge') && !pending.includes(gate)) {
    return 'gate_not_pending';
  }
  if (gate === 'pre_merge') {
    const features = new Set(state.pending_stage_features?.pre_merge ?? []);
    if (state.pending_feature_id && state.pending_stage === gate) features.add(state.pending_feature_id);
    if (feature ? !features.has(feature) : features.size > 1) return 'feature_not_approvable';
  }
  return 'allowed';
}

export function decide({ identity, seat, project_id, plan, action, gate, feature_id }) {
  const result = (code, redact_level = null) => ({ code, redact_level });
  if (!identity?.uid || identity.verified !== true) return result('unverified_identity');
  if (!seat || seat.uid !== identity.uid || seat.project_id !== project_id) return result('no_seat');
  if (seat.active !== true) return result('seat_revoked');
  const { role } = seat;
  if (!['operator','collaborator','reviewer','approver','auditor','observer'].includes(role)) {
    return result('unknown_role');
  }
  if (!['read_state','read_evidence','approve_gate','dispatch','resume','edit_plan','edit_plan_via_pr'].includes(action)) {
    return result('unknown_action');
  }
  if (role === 'collaborator' && action === 'edit_plan') return result('pull_request_required');
  const canRead = action === 'read_state' || (action === 'read_evidence' && role !== 'observer');
  const canAct = role === 'operator' || role === 'collaborator' ||
    (role === 'approver' && action === 'approve_gate');
  if (!canRead && !canAct) return result('role_not_permitted');
  if (plan ? plan.project_id !== project_id : action !== 'read_state') return result('plan_not_in_project');
  if (action === 'read_state') return result('allowed', role === 'observer' ? 'public' : 'operator');
  if (role === 'collaborator' && !canRead && action !== 'edit_plan_via_pr' && plan.owner_uid !== identity.uid) {
    return result('not_plan_owner');
  }
  if (action === 'approve_gate' || (action === 'resume' && gate != null)) {
    if (!gate) return result('gate_required');
    if (role === 'approver' && !seat.gates?.some(([id, name]) => id === plan.plan_id && name === gate)) {
      return result('gate_not_assigned');
    }
    return result(gateDecision(action, plan, gate, feature_id));
  }
  return result('allowed');
}

// Reconnects and mutations always resolve current authority. The Auth context
// supplies a subject to match, never a role or a plan owner.
export async function authorize({ context, deps, data = {} }, action, args) {
  const { repository, project_id, resolveIdentity } = deps;
  const deny = () => { throw new AuthError('permission-denied', 'Seat does not permit this action'); };
  if (!context?.auth?.uid) throw new AuthError('unauthenticated', 'sign-in required');
  if (!project_id || !repository || !resolveIdentity ||
      (data.project_id !== undefined && data.project_id !== project_id) ||
      (data.projectId !== undefined && data.projectId !== project_id)) deny();
  async function assignment() {
    const identity = await resolveIdentity(context.auth);
    if (identity?.verified !== true || identity.uid !== context.auth.uid) deny();
    const seat = await repository.getSeat(project_id, identity.uid);
    return { identity, seat, project_id };
  }

  // Check access before fetching private plan data. Resolve the seat again
  // after the asynchronous plan lookup, immediately before forwarding.
  const initial = await assignment();
  if (decide({ ...initial, action: 'read_state' }).code !== 'allowed') deny();
  const plan = args.plan ? await repository.getPlan(project_id, args.plan) : null;
  if (args.plan && plan?.plan_id !== args.plan) deny();
  const current = args.plan ? await assignment() : initial;
  const gate = args.gate === 'drift' ? plan?.drift_gate : args.gate;
  const decision = decide({
    ...current, plan, action, gate, feature_id: args.feature_id ?? args.feature,
  });
  if (decision.code !== 'allowed') deny();
  return { identity: current.identity, project_id, redact_level: decision.redact_level };
}
