import { renderTeamBoard } from '../components/team-board.js';
import { watchTeam } from './team-presence.js';

// Team data stays in one replaceable view. It never enters the static
// loaders, unscoped legacy page caches, localStorage or a write queue.
export function attachTeamBoard({ jarvis, projectId, root, connect }) {
  const style = document.createElement('link');
  style.rel = 'stylesheet';
  style.href = new URL('../components/team-board.css', import.meta.url).href;
  document.head.append(style);
  let pending = new Set();
  let message = '';
  function draw(view, status) {
    renderTeamBoard(root, {
      view, status, message, isPending: row => pending.has(approvalKey(row)),
      approve: row => approve(view, row),
    });
  }
  function update(view, status) {
    jarvis.state.team = view;
    if (!view) {
      pending = new Set();
      message = '';
    }
    draw(view, status);
    jarvis.setSyncStatus?.(view ? 'online' : 'idle', status);
  }
  async function approve(view, row) {
    if (jarvis.state.team !== view || !row.canApprove || !view.gates.includes(row)) return;
    const { plan_id, gate, feature_id } = row;
    const key = approvalKey(row);
    const current = pending;
    if (current.has(key)) return;
    current.add(key);
    message = '';
    draw(view, 'Online');
    let accepted = false;
    try {
      accepted = await connection.approveGate({
        project_id: projectId, plan_id, gate, feature_id, revision: view.revision,
      });
    } catch { /* never render transport details */ }
    current.delete(key);
    if (pending !== current || !jarvis.state.team) return;
    message = accepted ? 'Approval submitted.' : 'Could not approve. Check the current queue.';
    draw(jarvis.state.team, 'Online');
  }
  const connection = watchTeam({ projectId, connect, update });
  return {
    attached: true,
    reconnect: connection.reconnect,
    disconnect: connection.disconnect,
    detach() {
      connection.detach();
      style.remove();
      root.replaceChildren();
    },
  };
}

function approvalKey({ plan_id, gate, feature_id }) {
  return JSON.stringify([plan_id, gate, feature_id]);
}
