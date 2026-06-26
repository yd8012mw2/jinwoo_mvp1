/**
 * AI SOC Web UI — app.js
 * Vanilla JS ES module. Complete, no stubs.
 */

// ── Utilities ──────────────────────────────────────────────────────────────────

function el(id) { return document.getElementById(id); }

function escHtml(str) {
  if (str == null) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function debounce(fn, ms) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

function formatTs(ts) {
  if (!ts) return '—';
  try {
    const d = new Date(ts);
    if (isNaN(d)) return String(ts);
    return d.toLocaleString(undefined, {
      month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
  } catch { return String(ts); }
}

function timeAgo(ts) {
  if (!ts) return '';
  const diff = Math.floor((Date.now() - new Date(ts).getTime()) / 1000);
  if (diff < 60)  return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  return `${Math.floor(diff / 3600)}h ago`;
}

function sevBadge(sev) {
  const s = (sev || 'info').toLowerCase();
  return `<span class="sev sev-${s}">${escHtml(s)}</span>`;
}

function lvlBadge(level) {
  const l = String(level || '').toLowerCase();
  if (l === 'summarization' || l === 'sum') return `<span class="lvl-badge lvl-sum">SUM</span>`;
  const n = parseInt(l.replace('l', ''), 10);
  if (n === 1) return `<span class="lvl-badge lvl-l1">L1</span>`;
  if (n === 2) return `<span class="lvl-badge lvl-l2">L2</span>`;
  if (n === 3) return `<span class="lvl-badge lvl-l3">L3</span>`;
  return `<span class="lvl-badge lvl-l1">${escHtml(l.toUpperCase())}</span>`;
}

function toolBadge(toolType) {
  const t = (toolType || '').toLowerCase();
  let cls = 'tool-badge';
  let icon = '⚙';
  if (t === 'bash') { cls += ' tool-bash'; icon = '>_'; }
  else if (t === 'write') { cls += ' tool-write'; icon = '✎'; }
  else if (t === 'edit')  { cls += ' tool-edit';  icon = '✏'; }
  else if (t.includes('directory') || t === 'external_directory') { cls += ' tool-dir'; icon = '⬡'; }
  return `<span class="${cls}">${icon} ${escHtml(toolType)}</span>`;
}

function showToast(msg, type = 'info', duration = 3800) {
  const c = el('toast-container');
  const t = document.createElement('div');
  t.className = `toast ${type}`;
  t.textContent = msg;
  c.appendChild(t);
  setTimeout(() => {
    t.style.transition = 'opacity 0.3s';
    t.style.opacity = '0';
    setTimeout(() => t.remove(), 350);
  }, duration);
}

function flashAlertBar(msg) {
  const bar = el('alert-bar');
  bar.textContent = `⚠ ALERT — ${msg} — (click to dismiss)`;
  bar.classList.add('show');
  bar.onclick = () => bar.classList.remove('show');
}

// ── Tab navigation ─────────────────────────────────────────────────────────────

const TAB_LOADERS = {
  approvals: () => loadApprovals(),
  messaging: () => loadAgentTree(),
  notes:     () => { loadNotes(); loadAssetsForFilter(); },
  prompts:   () => loadPromptScopes(),
  audit:     () => loadAudit(),
  settings:  () => loadSettings(),
};

document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    const tab = btn.dataset.tab;
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    el(`tab-${tab}`).classList.add('active');
    if (TAB_LOADERS[tab]) TAB_LOADERS[tab]();
  });
});

// ── SSE Client ─────────────────────────────────────────────────────────────────

let _sse = null;
let _sseBackoff = 1000;

function connectSSE() {
  if (_sse) { try { _sse.close(); } catch {} }

  _sse = new EventSource('/api/events');

  _sse.onopen = () => {
    _sseBackoff = 1000;
    setConnStatus(true);
  };

  _sse.onerror = () => {
    setConnStatus(false);
    try { _sse.close(); } catch {}
    setTimeout(connectSSE, _sseBackoff);
    _sseBackoff = Math.min(_sseBackoff * 2, 30000);
  };

  const handlers = {
    'permission.new':        onPermissionNew,
    'permission.resolved':   onPermissionResolved,
    'agent.state_changed':   onAgentStateChanged,
    'agent.note_written':    onNoteWritten,
    'agent.alert':           onAgentAlert,
    'agent.summary_updated': onSummaryUpdated,
    'agent.message':         onAgentMessage,
    'connected':             () => {},
    'ping':                  () => {},
  };

  Object.entries(handlers).forEach(([event, handler]) => {
    _sse.addEventListener(event, e => {
      try { handler(JSON.parse(e.data)); }
      catch (err) { console.warn('SSE parse error for', event, err); }
    });
  });
}

function setConnStatus(connected) {
  const dot   = el('conn-dot');
  const label = el('conn-label');
  if (connected) {
    dot.className   = 'connected';
    label.textContent = 'Connected';
    label.style.color = 'var(--green)';
  } else {
    dot.className   = 'disconnected';
    label.textContent = 'Disconnected';
    label.style.color = 'var(--red)';
  }
}

// ── SSE event handlers ─────────────────────────────────────────────────────────

function onPermissionNew(data) {
  showToast(`New permission request from ${data.agent_id}: ${data.tool_type}`, 'warn');
  // Small delay so the DB write completes before we reload
  setTimeout(() => loadApprovals(), 300);
}

function onPermissionResolved(data) {
  const card = document.querySelector(`[data-perm-id="${data.id}"]`);
  if (card) {
    card.classList.add('fading');
    setTimeout(() => { card.remove(); checkEmptyApprovals(); updatePendingBadge(); }, 350);
  } else {
    updatePendingBadge();
  }
}

function onAgentStateChanged() {
  refreshHeaderCounts();
}

function onNoteWritten(data) {
  if (el('tab-notes').classList.contains('active')) {
    prependNote(data);
  }
  showToast(`Note written by ${data.agent_id || 'agent'} [${(data.severity || 'info').toUpperCase()}]`, 'info', 3000);
}

function onAgentAlert(data) {
  const msg = `[${(data.severity || '').toUpperCase()}] ${data.agent_id}: ${(data.content || '').slice(0, 100)}`;
  showToast(msg, 'error', 7000);
  flashAlertBar(msg);
  if (el('tab-notes').classList.contains('active')) {
    prependNote(data);
  }
}

function onSummaryUpdated(data) {
  showToast(`Summary updated: L${data.level} ${data.scope_id}`, 'info', 2500);
}

function onAgentMessage(data) {
  // Only show if the message is for the currently selected agent
  if (_selectedAgentId && data.agent_id === _selectedAgentId) {
    appendMsgBubble({
      sender: data.agent_id,
      text: data.response || '(no response)',
      ts: new Date().toISOString(),
      isAgent: true,
    });
  }
}

// ── Header / Badge counts ──────────────────────────────────────────────────────

async function refreshHeaderCounts() {
  try {
    const [agentsRes, jobsRes] = await Promise.all([
      fetch('/api/agents'),
      fetch('/api/jobs?status=RUNNING'),
    ]);
    const agents = await agentsRes.json();
    const jobs   = await jobsRes.json();
    el('agents-count').textContent = Array.isArray(agents) ? agents.length : 0;
    el('jobs-count').textContent   = Array.isArray(jobs)   ? jobs.length   : 0;
  } catch {}
}

function updatePendingBadge(count) {
  if (count === undefined) {
    count = document.querySelectorAll('[data-perm-id]').length;
  }
  const badge  = el('tab-count-approvals');
  const header = el('pending-badge');
  badge.textContent = count;
  badge.classList.toggle('show', count > 0);
  el('pending-count').textContent = count;
  header.style.display = count > 0 ? 'inline-flex' : 'none';
}

// ── Auto-approve toggle ────────────────────────────────────────────────────────

async function loadAutoApprove() {
  try {
    const res  = await fetch('/api/settings');
    if (!res.ok) return;
    const data = await res.json();
    const val  = data['auto_approve_write_tools'];
    const on   = val === 'true' || val === true;
    el('auto-approve-toggle').checked = on;
    el('auto-approve-notice').classList.toggle('show', on);
  } catch {}
}

el('auto-approve-toggle').addEventListener('change', async e => {
  const value = e.target.checked ? 'true' : 'false';
  try {
    const res = await fetch('/api/settings/auto_approve_write_tools', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value }),
    });
    if (!res.ok) throw new Error();
    el('auto-approve-notice').classList.toggle('show', e.target.checked);
    showToast(`Auto-approve writes: ${e.target.checked ? 'ON' : 'OFF'}`, e.target.checked ? 'warn' : 'success');
  } catch {
    showToast('Failed to update setting', 'error');
    e.target.checked = !e.target.checked;
  }
});

// ── Approvals Tab ──────────────────────────────────────────────────────────────

async function loadApprovals() {
  try {
    const res  = await fetch('/api/permissions?status=PENDING');
    if (!res.ok) return;
    const perms = await res.json();
    renderApprovals(Array.isArray(perms) ? perms : []);
  } catch (err) {
    console.error('loadApprovals:', err);
  }
}

function renderApprovals(perms) {
  const list = el('approvals-list');

  if (!perms.length) {
    list.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">✓</div>
        <div class="empty-msg">No pending permission requests — agents are running autonomously</div>
      </div>`;
    updatePendingBadge(0);
    return;
  }

  // Sort oldest first — operator should approve in chronological order
  // to avoid accidentally approving the wrong action
  perms.sort((a, b) => new Date(a.created_at) - new Date(b.created_at));

  list.innerHTML = '';
  perms.forEach(p => list.appendChild(buildApprovalCard(p)));
  updatePendingBadge(perms.length);
}

function buildApprovalCard(p) {
  const isExec = (p.tool_type || '').toLowerCase() === 'bash'
              || (p.category  || '').toUpperCase().includes('EXEC');

  const card = document.createElement('div');
  card.className = `apv-card${isExec ? ' exec' : ''}`;
  card.dataset.permId = p.id;

  const patterns = Array.isArray(p.patterns)
    ? p.patterns.join(', ')
    : (p.patterns || '(none)');

  // LLM-generated one-line summary of what the command does
  const summary = p.summary || p.command_preview || '';
  // Agent's stated reasoning before the tool call
  const reasoning = p.agent_reasoning || p.reason || p.agent_reason || '';

  card.innerHTML = `
    <div class="apv-top">
      <div class="apv-badges">
        ${lvlBadge(p.agent_level || p.level || '')}
        ${toolBadge(p.tool_type)}
        <span style="font-size:0.8rem;color:var(--text-secondary);">
          <code style="color:var(--cyan);">${escHtml(p.agent_id)}</code>
          ${p.asset_name ? `<span style="color:var(--text-muted);">· ${escHtml(p.asset_name)}</span>` : ''}
        </span>
      </div>
      <span class="apv-time">${timeAgo(p.created_at)}</span>
    </div>
    ${summary ? `<div class="apv-summary" style="color:var(--green);font-size:0.9rem;margin:6px 0 4px;font-weight:500;">💡 ${escHtml(summary)}</div>` : ''}
    <div class="apv-command">${escHtml(patterns)}</div>
    ${reasoning ? `<div class="apv-reason"><strong>에이전트 판단 근거:</strong> ${escHtml(reasoning)}</div>` : ''}
    <div class="apv-actions">
      <button class="btn btn-approve btn-sm" data-action="approve" data-id="${escHtml(p.id)}">
        ✓ Approve
      </button>
      <button class="btn btn-reject btn-sm" data-action="show-reject" data-id="${escHtml(p.id)}">
        ✗ Reject
      </button>
      <div class="reject-expand" id="reject-expand-${escHtml(p.id)}">
        <textarea placeholder="Reason for rejection (optional)…" id="reject-reason-${escHtml(p.id)}" rows="2"></textarea>
        <button class="btn btn-reject btn-sm" style="align-self:flex-end;"
          data-action="confirm-reject" data-id="${escHtml(p.id)}">
          Confirm Reject
        </button>
      </div>
    </div>
  `;

  card.addEventListener('click', e => {
    const btn    = e.target.closest('[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;
    const id     = btn.dataset.id;
    if (action === 'approve')      { handleApprove(id); }
    if (action === 'show-reject')  { toggleRejectExpand(id); }
    if (action === 'confirm-reject') { handleReject(id); }
  });

  return card;
}

function toggleRejectExpand(permId) {
  const div = el(`reject-expand-${permId}`);
  if (div) div.classList.toggle('open');
}

async function handleApprove(permId) {
  const card = document.querySelector(`[data-perm-id="${permId}"]`);
  if (!card) return;
  try {
    const res = await fetch(`/api/permissions/${permId}/respond`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ response: 'approve', operator_id: 'operator' }),
    });
    if (!res.ok) throw new Error(await res.text());
    card.classList.add('flash-approve');
    setTimeout(() => {
      card.classList.add('fading');
      setTimeout(() => { card.remove(); checkEmptyApprovals(); updatePendingBadge(); }, 350);
    }, 500);
    showToast('Permission approved', 'success');
  } catch (err) {
    showToast(`Failed to approve: ${err.message}`, 'error');
  }
}

async function handleReject(permId) {
  const card   = document.querySelector(`[data-perm-id="${permId}"]`);
  const reason = el(`reject-reason-${permId}`)?.value || '';
  if (!card) return;
  try {
    const res = await fetch(`/api/permissions/${permId}/respond`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ response: 'reject', operator_id: 'operator', rejection_reason: reason }),
    });
    if (!res.ok) throw new Error(await res.text());
    card.classList.add('flash-reject');
    setTimeout(() => {
      card.classList.add('fading');
      setTimeout(() => { card.remove(); checkEmptyApprovals(); updatePendingBadge(); }, 350);
    }, 500);
    showToast('Permission rejected', 'info');
  } catch (err) {
    showToast(`Failed to reject: ${err.message}`, 'error');
  }
}

function checkEmptyApprovals() {
  const list = el('approvals-list');
  if (!list.querySelector('[data-perm-id]')) {
    list.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">✓</div>
        <div class="empty-msg">No pending permission requests — agents are running autonomously</div>
      </div>`;
  }
}

// ── Messaging Tab ──────────────────────────────────────────────────────────────

let _selectedAgentId = null;
let _agents = [];
let _messageHistory = {}; // agentId → array of bubbles data
let _pendingJobId = null;
let _pollTimer = null;

async function loadAgentTree() {
  try {
    const [agentsRes, sectionsRes] = await Promise.all([
      fetch('/api/agents'),
      fetch('/api/sections'),
    ]);
    _agents = await agentsRes.json();
    const sections = await sectionsRes.json();
    renderAgentTree(_agents, sections);
  } catch {
    el('agent-tree').innerHTML = `<div style="padding:0.75rem;font-size:0.78rem;color:var(--red);">Failed to load agents</div>`;
  }
}

function renderAgentTree(agents, sections) {
  const tree = el('agent-tree');
  if (!agents.length) {
    tree.innerHTML = `<div style="padding:0.75rem;font-size:0.78rem;color:var(--text-muted);">No agents registered</div>`;
    return;
  }

  // Group by level
  const byLevel = { sum: [], 3: [], 2: {}, 1: {} };

  agents.forEach(a => {
    const lvl = String(a.level || '').toLowerCase();
    if (lvl === 'summarization' || lvl === 'sum') { byLevel.sum.push(a); return; }
    const n = parseInt(a.level, 10);
    if (n === 3) { byLevel[3].push(a); return; }
    if (n === 2) { (byLevel[2][a.scope_id] = byLevel[2][a.scope_id] || []).push(a); return; }
    if (n === 1) { (byLevel[1][a.scope_id] = byLevel[1][a.scope_id] || []).push(a); return; }
  });

  const sectionMap = {};
  sections.forEach(s => { sectionMap[s.id] = s.name; });

  const html = [];

  if (byLevel[3].length) {
    html.push(`<div class="msg-group-label">${lvlBadge(3)} Global</div>`);
    byLevel[3].forEach(a => html.push(agentItem(a)));
  }

  Object.entries(byLevel[2]).forEach(([scopeId, list]) => {
    const name = sectionMap[scopeId] || scopeId;
    html.push(`<div class="msg-group-label">${lvlBadge(2)} ${escHtml(name)}</div>`);
    list.forEach(a => html.push(agentItem(a)));
  });

  Object.entries(byLevel[1]).forEach(([scopeId, list]) => {
    html.push(`<div class="msg-group-label">${lvlBadge(1)} ${escHtml(scopeId)}</div>`);
    list.forEach(a => html.push(agentItem(a)));
  });

  if (byLevel.sum.length) {
    html.push(`<div class="msg-group-label">${lvlBadge('sum')} Summarization</div>`);
    byLevel.sum.forEach(a => html.push(agentItem(a)));
  }

  tree.innerHTML = html.join('');

  tree.querySelectorAll('.msg-agent-item').forEach(item => {
    item.addEventListener('click', () => selectAgent(item.dataset.agentId));
  });
}

function agentItem(a) {
  const short = a.agent_id.length > 22 ? a.agent_id.slice(0, 20) + '…' : a.agent_id;
  return `<div class="msg-agent-item" data-agent-id="${escHtml(a.agent_id)}" title="${escHtml(a.agent_id)}">
    <span style="font-size:0.72rem;opacity:0.6;">${lvlBadge(a.level)}</span>
    ${escHtml(short)}
  </div>`;
}

function selectAgent(agentId) {
  _selectedAgentId = agentId;

  document.querySelectorAll('.msg-agent-item').forEach(i => {
    i.classList.toggle('active', i.dataset.agentId === agentId);
  });

  el('msg-selected-agent').textContent = `Agent: ${agentId}`;
  el('msg-send-btn').disabled = false;

  // Restore history
  const history = el('msg-history');
  history.innerHTML = '';
  const msgs = _messageHistory[agentId] || [];
  if (!msgs.length) {
    history.innerHTML = `<div class="empty-state"><div class="empty-icon">💬</div><div class="empty-msg">No messages yet with ${escHtml(agentId)}</div></div>`;
  } else {
    msgs.forEach(m => appendMsgBubble(m, false));
  }
}

el('msg-send-btn').addEventListener('click', sendMessage);

el('msg-textarea').addEventListener('keydown', e => {
  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) sendMessage();
});

async function sendMessage() {
  const agentId = _selectedAgentId;
  const message = el('msg-textarea').value.trim();

  if (!agentId) { showToast('Select an agent first', 'warn'); return; }
  if (!message) { showToast('Enter a message', 'warn'); return; }
  if (_pendingJobId) { showToast('Waiting for previous response…', 'warn'); return; }

  const msgData = { sender: 'You (Operator)', text: message, ts: new Date().toISOString(), isAgent: false };
  appendMsgBubble(msgData);
  el('msg-textarea').value = '';

  el('msg-send-btn').disabled = true;
  el('msg-waiting').style.display = 'flex';

  try {
    const res = await fetch('/api/messages', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target_agent_id: agentId, message, operator_id: 'operator' }),
    });
    if (!res.ok) throw new Error(await res.text());
    const { job_id } = await res.json();
    _pendingJobId = job_id;
    showToast(`Message queued (job: ${job_id.slice(0, 8)}…)`, 'success', 2500);
    startPolling(job_id, agentId);
  } catch (err) {
    el('msg-send-btn').disabled = false;
    el('msg-waiting').style.display = 'none';
    _pendingJobId = null;
    showToast(`Failed to send message: ${err.message}`, 'error');
  }
}

function startPolling(jobId, agentId) {
  let attempts = 0;
  if (_pollTimer) clearInterval(_pollTimer);

  _pollTimer = setInterval(async () => {
    attempts++;
    if (attempts > 90) {
      clearInterval(_pollTimer);
      _pollTimer = null;
      _pendingJobId = null;
      el('msg-send-btn').disabled = !_selectedAgentId;
      el('msg-waiting').style.display = 'none';
      showToast('Agent response timed out', 'error');
      return;
    }

    try {
      const res = await fetch(`/api/messages/${jobId}`);
      if (!res.ok) return;
      const job = await res.json();

      if (job.status === 'COMPLETED') {
        clearInterval(_pollTimer);
        _pollTimer = null;
        _pendingJobId = null;
        el('msg-send-btn').disabled = !_selectedAgentId;
        el('msg-waiting').style.display = 'none';

        if (job.agent_response) {
          appendMsgBubble({
            sender: agentId,
            text: job.agent_response,
            ts: job.completed_at || new Date().toISOString(),
            isAgent: true,
            model: job.model,
            tokens: job.tokens_used,
            toolCalls: job.tool_calls,
          });
        }
      } else if (job.status === 'FAILED') {
        clearInterval(_pollTimer);
        _pollTimer = null;
        _pendingJobId = null;
        el('msg-send-btn').disabled = !_selectedAgentId;
        el('msg-waiting').style.display = 'none';
        showToast(`Agent job failed: ${job.error || 'unknown error'}`, 'error');
      }
    } catch { /* retry */ }
  }, 2000);
}

function appendMsgBubble(data, store = true) {
  const history = el('msg-history');
  const empty   = history.querySelector('.empty-state');
  if (empty) empty.remove();

  if (store && _selectedAgentId) {
    if (!_messageHistory[_selectedAgentId]) _messageHistory[_selectedAgentId] = [];
    _messageHistory[_selectedAgentId].push(data);
  }

  const div = document.createElement('div');
  div.className = `msg-bubble${data.isAgent ? '' : ' operator'}`;

  let meta = `<div class="bubble-meta">${escHtml(data.sender)} · ${formatTs(data.ts)}</div>`;
  let body = `<div class="bubble-body">${escHtml(data.text)}</div>`;

  let details = '';
  if (data.isAgent) {
    const parts = [];
    if (data.model) parts.push(`model: ${escHtml(data.model)}`);
    if (data.tokens) parts.push(`${data.tokens} tokens`);
    if (parts.length) details += `<div class="bubble-meta-detail">${parts.join(' · ')}</div>`;

    if (data.toolCalls && data.toolCalls.length) {
      const uid = `tc-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
      details += `
        <span class="tool-calls-toggle" data-uid="${uid}">▶ ${data.toolCalls.length} tool call(s)</span>
        <div class="tool-calls-list" id="${uid}">
          ${data.toolCalls.map(tc => `${escHtml(tc.name || tc.type || 'tool')}: ${escHtml(JSON.stringify(tc.input || tc.params || {}).slice(0, 200))}`).join('<br>')}
        </div>`;
    }
  }

  div.innerHTML = meta + body + details;

  div.addEventListener('click', e => {
    const toggle = e.target.closest('.tool-calls-toggle');
    if (!toggle) return;
    const uid   = toggle.dataset.uid;
    const list  = el(uid);
    if (!list) return;
    const open  = list.classList.toggle('open');
    toggle.textContent = `${open ? '▼' : '▶'} ${(data.toolCalls || []).length} tool call(s)`;
  });

  history.appendChild(div);
  history.scrollTop = history.scrollHeight;
}

// ── Notes & Summaries Tab ──────────────────────────────────────────────────────

let _notesSev = '';
let _notesAsset = '';
let _assets = [];
let _sections = [];
let _sumLevel = 3;

async function loadAssetsForFilter() {
  if (_assets.length) return; // already loaded
  try {
    const [ar, sr] = await Promise.all([fetch('/api/assets'), fetch('/api/sections')]);
    _assets   = await ar.json();
    _sections = await sr.json();

    const sel = el('notes-asset-filter');
    sel.innerHTML = '<option value="">All Assets</option>';
    _assets.forEach(a => {
      const o = document.createElement('option');
      o.value = a.id;
      o.textContent = `${a.name} (${a.id})`;
      sel.appendChild(o);
    });
  } catch {}
}

async function loadNotes() {
  let url = `/api/notes?limit=50`;
  if (_notesSev)   url += `&severity=${encodeURIComponent(_notesSev)}`;
  if (_notesAsset) url += `&asset_id=${encodeURIComponent(_notesAsset)}`;

  try {
    const res   = await fetch(url);
    const notes = await res.json();
    renderNotes(Array.isArray(notes) ? notes : []);
  } catch {}
}

function renderNotes(notes) {
  const list = el('notes-list');
  if (!notes.length) {
    list.innerHTML = `<div class="empty-state"><div class="empty-icon">📋</div><div class="empty-msg">No notes found</div></div>`;
    return;
  }
  list.innerHTML = notes.map(n => buildNoteCardHtml(n)).join('');
  list.querySelectorAll('.note-expand').forEach(btn => {
    btn.addEventListener('click', () => {
      const body = btn.previousElementSibling;
      if (!body) return;
      const collapsed = body.classList.toggle('collapsed');
      btn.textContent = collapsed ? 'Expand' : 'Collapse';
    });
  });
}

function buildNoteCardHtml(n) {
  const sev = (n.severity || 'info').toLowerCase();
  const lines = (n.content || '').split('\n');
  const preview = lines.slice(0, 3).join('\n');
  const hasMore = lines.length > 3;
  const assetLabel = n.asset_id ? `<span class="note-asset">${escHtml(n.asset_id)}</span>` : '';
  return `
    <div class="note-card sev-${escHtml(sev)}">
      <div class="note-header">
        ${sevBadge(sev)}
        ${assetLabel}
        <span class="note-time">${formatTs(n.created_at)}</span>
      </div>
      <div class="note-body${hasMore ? ' collapsed' : ''}">${escHtml(n.content)}</div>
      ${hasMore ? `<span class="note-expand">Expand</span>` : ''}
    </div>`;
}

function prependNote(data) {
  const list = el('notes-list');
  const empty = list.querySelector('.empty-state');
  if (empty) empty.remove();

  const temp = document.createElement('div');
  temp.innerHTML = buildNoteCardHtml(data);
  const card = temp.firstElementChild;
  if (!card) return;
  card.classList.add('new-note');
  list.insertBefore(card, list.firstChild);

  card.querySelectorAll('.note-expand').forEach(btn => {
    btn.addEventListener('click', () => {
      const body = btn.previousElementSibling;
      if (!body) return;
      const collapsed = body.classList.toggle('collapsed');
      btn.textContent = collapsed ? 'Expand' : 'Collapse';
    });
  });
}

// Severity filter buttons
el('tab-notes').querySelectorAll('.sev-filter-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    el('tab-notes').querySelectorAll('.sev-filter-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    _notesSev = btn.dataset.sev;
    loadNotes();
  });
});

el('notes-asset-filter').addEventListener('change', e => {
  _notesAsset = e.target.value;
  loadNotes();
});

// Summary tabs
el('sum-tabs').querySelectorAll('.sum-tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    el('sum-tabs').querySelectorAll('.sum-tab-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    _sumLevel = parseInt(btn.dataset.sumLevel, 10);
    updateSumScopeSelector();
  });
});

async function updateSumScopeSelector() {
  const row    = el('sum-scope-row');
  const sel    = el('sum-scope-select');

  if (_sumLevel === 3) {
    row.style.display = 'none';
    loadSummary('global');
    return;
  }

  row.style.display = 'flex';
  sel.innerHTML = '<option value="">Select scope…</option>';

  const items = _sumLevel === 2 ? _sections : _assets;
  items.forEach(item => {
    const o = document.createElement('option');
    o.value = item.id;
    o.textContent = item.name || item.id;
    sel.appendChild(o);
  });
}

el('sum-load-btn').addEventListener('click', () => {
  const scopeId = el('sum-scope-select').value;
  if (!scopeId) { showToast('Select a scope', 'warn'); return; }
  loadSummary(scopeId);
});

async function loadSummary(scopeId) {
  const body = el('summary-body');
  body.textContent = 'Loading…';
  let url = `/api/summaries?level=${_sumLevel}`;
  if (scopeId) url += `&scope_id=${encodeURIComponent(scopeId)}`;

  try {
    const res  = await fetch(url);
    const data = await res.json();
    const list = Array.isArray(data) ? data : [];
    if (!list.length) {
      body.textContent = '(No summary found for this scope)';
    } else {
      body.textContent = list[0].content || '(empty)';
    }
  } catch {
    body.textContent = 'Error loading summary.';
  }
}

// ── Preserved Prompts Tab ──────────────────────────────────────────────────────

let _promptScope     = 'global';
let _promptLevel     = 3;
let _promptOriginal  = '';

async function loadPromptScopes() {
  try {
    const [ar, sr] = await Promise.all([fetch('/api/assets'), fetch('/api/sections')]);
    if (!_assets.length)   _assets   = await ar.json();
    if (!_sections.length) _sections = await sr.json();
  } catch {}
  renderScopeButtons();
  loadCurrentPrompt();
}

function renderScopeButtons() {
  const row = el('scope-selector-row');
  row.innerHTML = `
    <button class="scope-btn active" data-scope-type="global" data-scope-id="global">Global (L3)</button>
    <button class="scope-btn" data-scope-type="section">Section (L2)</button>
    <button class="scope-btn" data-scope-type="asset">Asset (L1)</button>
  `;

  row.querySelectorAll('.scope-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      row.querySelectorAll('.scope-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const type = btn.dataset.scopeType;
      handleScopeTypeChange(type);
    });
  });
}

function handleScopeTypeChange(type) {
  const subRow = el('scope-sub-row');
  const subSel = el('scope-sub-select');

  if (type === 'global') {
    subRow.style.display = 'none';
    _promptScope = 'global';
    _promptLevel = 3;
    loadCurrentPrompt();
    return;
  }

  subRow.style.display = 'flex';
  subSel.innerHTML = '<option value="">— select —</option>';

  const items = type === 'section' ? _sections : _assets;
  items.forEach(item => {
    const o = document.createElement('option');
    o.value = item.id;
    o.textContent = `${item.name || item.id} (${item.id})`;
    subSel.appendChild(o);
  });

  _promptScope = '';
  _promptLevel = type === 'section' ? 2 : 1;
  el('prompt-content').value = '';
  el('prompt-char-count').textContent = '0 / 4000 chars';
  el('prompt-saved-info').textContent = '';
  el('prompt-save-btn').disabled = true;
}

el('scope-sub-select').addEventListener('change', e => {
  _promptScope = e.target.value;
  if (_promptScope) loadCurrentPrompt();
});

async function loadCurrentPrompt() {
  if (!_promptScope) return;
  el('prompt-save-btn').disabled = true;
  try {
    const res  = await fetch(`/api/preserved-prompts/${encodeURIComponent(_promptScope)}`);
    if (!res.ok) {
      el('prompt-content').value = '';
      _promptOriginal = '';
      updatePromptCharCount();
      el('prompt-saved-info').textContent = '';
      el('prompt-save-btn').disabled = false;
      return;
    }
    const data = await res.json();
    const content = data.content || '';
    el('prompt-content').value = content;
    _promptOriginal = content;
    updatePromptCharCount();
    if (data.updated_at) {
      el('prompt-saved-info').textContent =
        `Saved ${formatTs(data.updated_at)}` +
        (data.updated_by ? ` by ${data.updated_by}` : '');
    } else {
      el('prompt-saved-info').textContent = '';
    }
    el('prompt-save-btn').disabled = true; // unchanged
  } catch {
    showToast('Failed to load prompt', 'error');
  }
}

el('prompt-reload-btn').addEventListener('click', loadCurrentPrompt);

el('prompt-content').addEventListener('input', () => {
  updatePromptCharCount();
  const current = el('prompt-content').value;
  el('prompt-save-btn').disabled = (current === _promptOriginal) || (current.length > 4000);
});

function updatePromptCharCount() {
  const len = el('prompt-content').value.length;
  const cc  = el('prompt-char-count');
  cc.textContent = `${len.toLocaleString()} / 4000 chars`;
  cc.className = 'char-count' + (len > 4000 ? ' over' : len > 3500 ? ' warn' : '');
}

el('prompt-save-btn').addEventListener('click', async () => {
  if (!_promptScope) { showToast('Select a scope first', 'warn'); return; }
  const content = el('prompt-content').value;
  if (content.length > 4000) { showToast('Exceeds 4000 character limit', 'error'); return; }

  el('prompt-save-btn').disabled = true;
  try {
    const res = await fetch(`/api/preserved-prompts/${encodeURIComponent(_promptScope)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content, level: _promptLevel, updated_by: 'operator' }),
    });
    if (!res.ok) throw new Error(await res.text());
    _promptOriginal = content;
    const now = new Date().toISOString();
    el('prompt-saved-info').textContent = `Saved ${formatTs(now)} by operator`;
    showToast('Instructions saved', 'success');
  } catch (err) {
    showToast(`Failed to save: ${err.message}`, 'error');
    el('prompt-save-btn').disabled = false;
  }
});

// ── Audit Log Tab ──────────────────────────────────────────────────────────────

let _auditRefreshTimer = null;

async function loadAudit() {
  try {
    const [auditRes, permsRes] = await Promise.all([
      fetch('/api/audit?limit=100'),
      fetch('/api/permissions?status='),
    ]);

    const auditRows = auditRes.ok ? await auditRes.json() : [];
    const permRows  = permsRes.ok ? await permsRes.json() : [];

    // Merge: perm rows have status APPROVED/REJECTED/PENDING, audit rows have action_type
    const combined = [
      ...auditRows.map(r => ({
        ts:       r.created_at,
        agent:    r.agent_id,
        type:     r.action_type,
        details:  r.details || '—',
        status:   '—',
        isAudit:  true,
      })),
      ...permRows.map(r => ({
        ts:       r.created_at,
        agent:    r.agent_id,
        type:     `perm:${r.tool_type}`,
        details:  Array.isArray(r.patterns) ? r.patterns.join(', ') : (r.patterns || '—'),
        status:   r.status || 'PENDING',
        isPerm:   true,
      })),
    ];

    // Sort newest first
    combined.sort((a, b) => new Date(b.ts) - new Date(a.ts));

    const tbody = el('audit-tbody');
    const empty = el('audit-empty');

    if (!combined.length) {
      tbody.innerHTML = '';
      empty.style.display = 'flex';
      return;
    }

    empty.style.display = 'none';
    tbody.innerHTML = combined.map(r => `
      <tr>
        <td style="white-space:nowrap;">${formatTs(r.ts)}</td>
        <td><code style="font-size:0.75rem;color:var(--cyan);">${escHtml(r.agent || '—')}</code></td>
        <td><code style="font-size:0.75rem;">${escHtml(r.type)}</code></td>
        <td class="truncate">${escHtml(r.details)}</td>
        <td>${r.status === '—' ? '—' : `<span class="status-badge status-${escHtml(r.status)}">${escHtml(r.status)}</span>`}</td>
      </tr>
    `).join('');

    // Schedule auto-refresh
    if (_auditRefreshTimer) clearTimeout(_auditRefreshTimer);
    _auditRefreshTimer = setTimeout(() => {
      if (el('tab-audit').classList.contains('active')) loadAudit();
    }, 30000);

    el('audit-refresh-label').textContent = `Refreshed ${formatTs(new Date().toISOString())} · auto-refresh 30s`;
  } catch (err) {
    console.error('loadAudit:', err);
  }
}

// ── Settings Tab ───────────────────────────────────────────────────────────────

async function loadSettings() {
  try {
    const [settingsRes, agentsRes, jobsRes] = await Promise.all([
      fetch('/api/settings'),
      fetch('/api/agents'),
      fetch('/api/jobs'),
    ]);

    const settings = settingsRes.ok ? await settingsRes.json() : {};
    const agents   = agentsRes.ok   ? await agentsRes.json()   : [];
    const jobs     = jobsRes.ok     ? await jobsRes.json()     : [];

    // Worker stats
    const today    = new Date().toDateString();
    const running  = jobs.filter(j => j.status === 'RUNNING').length;
    const pending  = jobs.filter(j => j.status === 'PENDING').length;
    const completed = jobs.filter(j => {
      if (j.status !== 'COMPLETED') return false;
      try { return new Date(j.completed_at).toDateString() === today; }
      catch { return false; }
    }).length;

    el('stat-running').textContent   = running;
    el('stat-pending').textContent   = pending;
    el('stat-completed').textContent = completed;

    // Settings grid
    const grid = el('settings-grid');
    const entries = Object.entries(settings);
    if (!entries.length) {
      grid.innerHTML = '<div style="color:var(--text-muted);font-size:0.8rem;">No settings found</div>';
    } else {
      grid.innerHTML = entries.map(([key, value]) => {
        const safeKey = escHtml(key);
        const isBool  = value === 'true' || value === 'false';
        if (isBool) {
          const checked = value === 'true' ? 'checked' : '';
          return `<div class="settings-item">
            <div class="settings-key">${safeKey}</div>
            <label class="toggle-label">
              <div class="toggle-switch">
                <input type="checkbox" ${checked} data-setting-key="${safeKey}" />
                <span class="toggle-slider"></span>
              </div>
              <span>${value}</span>
            </label>
          </div>`;
        }
        return `<div class="settings-item">
          <div class="settings-key">${safeKey}</div>
          <div style="display:flex;gap:0.4rem;">
            <input type="text" value="${escHtml(value)}" data-setting-input="${safeKey}" />
            <button class="btn btn-secondary btn-sm" data-setting-save="${safeKey}">Save</button>
          </div>
        </div>`;
      }).join('');

      // Bind bool toggles
      grid.querySelectorAll('[data-setting-key]').forEach(inp => {
        inp.addEventListener('change', async e => {
          const key = e.target.dataset.settingKey;
          const val = e.target.checked ? 'true' : 'false';
          await saveSettingValue(key, val);
          e.target.nextElementSibling.textContent = val;
          if (key === 'auto_approve_write_tools') {
            el('auto-approve-toggle').checked = e.target.checked;
            el('auto-approve-notice').classList.toggle('show', e.target.checked);
          }
        });
      });

      // Bind save buttons
      grid.querySelectorAll('[data-setting-save]').forEach(btn => {
        btn.addEventListener('click', async () => {
          const key = btn.dataset.settingSave;
          const inp = grid.querySelector(`[data-setting-input="${key}"]`);
          if (inp) await saveSettingValue(key, inp.value);
        });
      });
    }

    // Agents table
    const tbody = el('agents-tbody');
    if (!agents.length) {
      tbody.innerHTML = `<tr><td colspan="5" style="color:var(--text-muted);text-align:center;">No agents</td></tr>`;
    } else {
      tbody.innerHTML = agents.map(a => `
        <tr>
          <td><code style="color:var(--cyan);font-size:0.75rem;">${escHtml(a.agent_id)}</code></td>
          <td>${lvlBadge(a.level)}</td>
          <td><code style="font-size:0.75rem;">${escHtml(a.scope_id)}</code></td>
          <td><code style="font-size:0.75rem;">${escHtml(a.model || '—')}</code></td>
          <td style="white-space:nowrap;">${formatTs(a.last_used)}</td>
        </tr>
      `).join('');
    }
  } catch (err) {
    console.error('loadSettings:', err);
  }
}

async function saveSettingValue(key, value) {
  try {
    const res = await fetch(`/api/settings/${encodeURIComponent(key)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value }),
    });
    if (!res.ok) throw new Error(await res.text());
    showToast(`Setting '${key}' saved`, 'success', 2500);
  } catch (err) {
    showToast(`Failed to save '${key}': ${err.message}`, 'error');
  }
}

// ── Init ───────────────────────────────────────────────────────────────────────

async function init() {
  connectSSE();

  await Promise.all([
    loadAutoApprove(),
    loadApprovals(),
    refreshHeaderCounts(),
  ]);

  // Recurring refresh
  setInterval(loadApprovals,       20000);
  setInterval(refreshHeaderCounts, 15000);
}

init();
