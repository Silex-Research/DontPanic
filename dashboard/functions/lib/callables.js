// Dashboard actions. The caller supplies a plan and intent. Authentication,
// assignments and the bridge are server dependencies.
import { requireOperator, AuthError, authorize } from './auth.js';
import { resolveKanbanMove, ColumnMappingError } from './column-mapping.js';
import { McpBridgeError } from './mcp-bridge.js';

export class CallableError extends Error {
  constructor(code, message, details = null) {
    super(message);
    this.name = 'CallableError';
    this.code = code;
    this.details = details;
  }
}

function asNonEmptyString(value, field) {
  if (typeof value !== 'string' || value.length === 0) {
    throw new CallableError('invalid-argument', `${field} must be a non-empty string`);
  }
  return value;
}

function wrapMcpCall(toolCall) {
  return (async () => {
    try {
      return await toolCall();
    } catch (err) {
      if (err instanceof McpBridgeError) {
        throw new CallableError('mcp-bridge-failure', err.message, {
          bridgeCode: err.code,
          ...(err.details || {}),
        });
      }
      throw err;
    }
  })();
}

async function invoke(request, tool, args) {
  const { deps, context } = request;
  const { bridge } = deps;
  try {
    if (!context?.auth?.uid) throw new AuthError('unauthenticated', 'sign-in required');
    // Existing operator-only installations have no team repository. Never
    // downgrade a scoped call or fall back to a role claim on lookup failure.
    if (deps.operatorUids && !('repository' in deps) && !('resolveIdentity' in deps) &&
        !('project_id' in deps) && request.data?.project_id == null &&
        request.data?.projectId == null && tool !== 'state_snapshot') {
      requireOperator(context, deps.operatorUids);
      if (!deps.operatorUids.has(context.auth.uid)) {
        throw new AuthError('permission-denied', 'Operator assignment required');
      }
      return wrapMcpCall(() => bridge.call(tool, args));
    }
    if (tool === 'state_snapshot') {
      const scope = await authorize(request, 'read_state', args);
      const projection = { ...args, redact_level: scope.redact_level };
      return wrapMcpCall(() => bridge.call(tool, projection, scope));
    }
    const scope = await authorize(request, tool, args);
    return wrapMcpCall(() => bridge.call(tool, args, scope));
  } catch (err) {
    if (err instanceof AuthError) throw new CallableError(err.code, err.message);
    throw err;
  }
}

export async function readDashboard(request) {
  const id = request.data?.planId;
  return invoke(request, 'state_snapshot', id == null ? {} : {plan: asNonEmptyString(id, 'planId')});
}

function feature(data) {
  const value = data.featureId ?? data.feature_id;
  if (data.featureId != null && data.feature_id != null && data.featureId !== data.feature_id) {
    throw new CallableError('invalid-argument', 'conflicting feature ids');
  }
  return value == null ? null : asNonEmptyString(value, 'featureId');
}

export async function kanbanMove({ data, context, deps }) {
  const planId = asNonEmptyString(data && data.planId, 'planId');
  const newColumn = asNonEmptyString(data && data.newColumn, 'newColumn');
  const currentColumn = asNonEmptyString(
    data && data.currentColumn,
    'currentColumn',
  );
  const featureId = feature(data);

  let resolved;
  try {
    resolved = resolveKanbanMove({ planId, currentColumn, newColumn, featureId });
  } catch (err) {
    if (err instanceof ColumnMappingError) {
      throw new CallableError(err.code, err.message, err.details);
    }
    throw err;
  }
  const mcpResult = await invoke({ data, context, deps }, resolved.tool, resolved.arguments);
  return {
    tool: resolved.tool,
    plan: planId,
    column: newColumn,
    result: mcpResult,
  };
}

export async function approveGate({ data, context, deps }) {
  const planId = asNonEmptyString(data && data.planId, 'planId');
  const gateName = asNonEmptyString(data && data.gateName, 'gateName');

  const featureId = feature(data);
  const mcpResult = await invoke({ data, context, deps }, 'approve_gate', {
    plan: planId, gate: gateName, confirm: true,
    ...(featureId ? { feature_id: featureId } : {}),
  });
  return {
    tool: 'approve_gate',
    plan: planId,
    gate: gateName,
    result: mcpResult,
  };
}

export async function triggerDispatch({ data, context, deps }) {
  const planId = asNonEmptyString(data && data.planId, 'planId');
  const featureId = asNonEmptyString(feature(data), 'featureId');
  const mcpResult = await invoke({ data, context, deps }, 'dispatch', {
    plan: planId, feature: featureId, confirm: true,
  });
  return {
    tool: 'dispatch',
    plan: planId,
    feature: featureId,
    result: mcpResult,
  };
}
