function element(tag, text) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  return node;
}

function label(row) {
  return [row.plan_id, row.gate, row.feature_id].filter(Boolean).join(' · ');
}

export function renderTeamBoard(root, { view, status, message, isPending, approve }) {
  const panel = element('section');
  panel.className = 'team-board';
  panel.setAttribute('aria-label', 'Team');
  const notice = element('p', [status, message].filter(Boolean).join(' · '));
  notice.setAttribute('role', 'status');
  panel.append(element('h2', 'Team'), notice);
  root.replaceChildren(panel);
  if (!view) return;

  const people = view.presence.join(', ');
  panel.append(element('p', [view.count + ' online', people].filter(Boolean).join(' · ')));
  const columns = element('div');
  panel.append(columns);
  function list(title, rows, render, empty) {
    const section = element('section');
    section.append(element('h3', title));
    if (!rows.length) section.append(element('p', empty));
    for (const row of rows) {
      const item = element('article');
      render(item, row);
      section.append(item);
    }
    columns.append(section);
  }
  list('Shared approvals', view.gates, (item, row) => {
    item.append(element('strong', label(row)), element('p', row.reason), element('time', row.paused_at));
    if (row.canApprove) {
      const button = element('button', isPending(row) ? 'Submitting…' : 'Approve');
      button.type = 'button';
      button.disabled = isPending(row);
      button.setAttribute('aria-label', 'Approve ' + label(row));
      button.addEventListener('click', () => approve(row));
      item.append(button);
    }
  }, 'No pending approvals.');
  list('Decision history', view.decisions, (item, row) => {
    const action = { resume_all: 'Resumed', acknowledge: 'Acknowledged' }[row.action] || 'Approved';
    item.append(element('strong', row.title || action + ' · ' + label(row)));
    const details = row.title ? [row.plan_id, row.decision_id] : [];
    item.append(element('p', [...details, row.by, row.ts].filter(Boolean).join(' · ')));
    if (row.body) item.append(element('p', row.body));
  }, 'No decisions recorded.');
  if (view.evidence_refs.length) {
    list('Evidence', view.evidence_refs, (item, row) => {
      item.append(element('strong', label(row)), element('p', row.uri));
    });
  }
}
