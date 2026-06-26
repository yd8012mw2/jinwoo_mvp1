/**
 * pixel-office/adapter/index.js
 * Entry point for the Pixel Office visualization server.
 */

import Fastify from 'fastify';
import fastifyWebsocket from '@fastify/websocket';
import { createSSEClient } from './sse_client.js';
import { mapEvent } from './event_mapper.js';
import { fetchAgents, fetchRecentNotes, fetchSections } from './rest_poller.js';

// ── Configuration ──────────────────────────────────────────────────────────────

const ORCHESTRATOR_URL    = process.env.ORCHESTRATOR_URL    || 'http://orchestrator:8080';
const PORT                = parseInt(process.env.PIXEL_OFFICE_PORT    || '9090', 10);
const MSG_QUEUE_DRAIN_MS  = parseInt(process.env.MSG_QUEUE_DRAIN_MS   || '1500', 10);
const MSG_QUEUE_FAST_MS   = parseInt(process.env.MSG_QUEUE_FAST_DRAIN_MS || '300', 10);
const MSG_QUEUE_MAX_DEPTH = parseInt(process.env.MSG_QUEUE_MAX_DEPTH   || '50',   10);

// ── In-memory state ────────────────────────────────────────────────────────────

/** agentRegistry: Map<agentId, {level, scopeId, state, lastMessage, queueDepth, sectionId}> */
const agentRegistry = new Map();

/** Per-agent message queues: Map<agentId, Array<{type, message, severity, ts}>> */
const messageQueues = new Map();

/** Connected WebSocket clients */
const wsClients = new Set();

/** Recent activity log (last 50 items) */
const activityLog = [];
const MAX_ACTIVITY = 50;

// ── Agent registry helpers ─────────────────────────────────────────────────────

function getOrCreateAgent(agentId) {
  if (!agentRegistry.has(agentId)) {
    agentRegistry.set(agentId, {
      agentId,
      level: null,
      scopeId: null,
      sectionId: null,
      state: 'IDLE',
      lastMessage: '',
      queueDepth: 0,
      updatedAt: Date.now(),
    });
  }
  return agentRegistry.get(agentId);
}

function updateAgent(agentId, updates) {
  const agent = getOrCreateAgent(agentId);
  Object.assign(agent, updates, { updatedAt: Date.now() });
}

function pushToQueue(agentId, item) {
  if (!messageQueues.has(agentId)) {
    messageQueues.set(agentId, []);
  }
  const queue = messageQueues.get(agentId);
  if (queue.length >= MSG_QUEUE_MAX_DEPTH) {
    queue.shift(); // evict oldest
  }
  queue.push({ ...item, ts: Date.now() });
  updateAgent(agentId, { queueDepth: queue.length });
}

function processQueues() {
  for (const [agentId, queue] of messageQueues.entries()) {
    if (!queue.length) continue;

    const drainMs = queue.length > 10 ? MSG_QUEUE_FAST_MS : MSG_QUEUE_DRAIN_MS;
    const item = queue.shift();
    updateAgent(agentId, {
      lastMessage: item.message || '',
      state: item.state || 'SPEAKING',
      queueDepth: queue.length,
    });

    broadcastWS({ type: 'agent_update', agent: agentRegistry.get(agentId) });

    // Reset to IDLE after drain interval if queue is empty
    if (!queue.length) {
      setTimeout(() => {
        const ag = agentRegistry.get(agentId);
        if (ag && ag.state === 'SPEAKING') {
          updateAgent(agentId, { state: 'IDLE', lastMessage: '' });
          broadcastWS({ type: 'agent_update', agent: agentRegistry.get(agentId) });
        }
      }, drainMs);
    }
  }
}

// Run queue processor every MSG_QUEUE_DRAIN_MS ms
setInterval(processQueues, Math.min(MSG_QUEUE_DRAIN_MS, 500));

// ── Activity log helper ────────────────────────────────────────────────────────

function logActivity(entry) {
  activityLog.unshift({ ...entry, ts: Date.now() });
  if (activityLog.length > MAX_ACTIVITY) activityLog.pop();
}

// ── WebSocket broadcast ────────────────────────────────────────────────────────

function broadcastWS(message) {
  const data = JSON.stringify(message);
  for (const client of wsClients) {
    try {
      client.send(data);
    } catch {}
  }
}

// ── SSE event processing ───────────────────────────────────────────────────────

function handleEvent(eventType, eventData) {
  // Also check raw event for dispatch/callback operator messages
  handleSSEDispatch(eventType, eventData);

  const update = mapEvent(eventType, eventData);
  if (!update) return;

  const { agentId, state } = update;
  if (!agentId) return;

  if (update.type === 'state') {
    updateAgent(agentId, { state });
    broadcastWS({ type: 'agent_update', agent: agentRegistry.get(agentId) });
    logActivity({ kind: 'state', agentId, state });
  } else if (update.type === 'speak' || update.type === 'alert') {
    pushToQueue(agentId, update);
    if (update.type === 'alert') {
      logActivity({ kind: 'alert', agentId, severity: update.severity, message: update.message });
      broadcastWS({ type: 'alert', agentId, severity: update.severity, message: update.message });
    } else {
      logActivity({ kind: 'note', agentId, message: update.message });
    }
  } else if (update.type === 'wait') {
    updateAgent(agentId, { state: 'WAITING' });
    broadcastWS({ type: 'agent_update', agent: agentRegistry.get(agentId) });
    broadcastWS({ type: 'permission_wait', agentId, permissionId: update.permissionId, toolType: update.toolType });
    logActivity({ kind: 'permission', agentId, toolType: update.toolType });
  } else if (update.type === 'resolve') {
    updateAgent(agentId, { state: 'IDLE' });
    broadcastWS({ type: 'agent_update', agent: agentRegistry.get(agentId) });
    logActivity({ kind: 'resolve', agentId, approved: update.approved });
  } else if (update.type === 'dispatch') {
    broadcastWS({ type: 'dispatch', from: update.from, to: update.to, direction: update.direction });
    logActivity({ kind: 'dispatch', from: update.from, to: update.to, direction: update.direction });
  }
}

// ── Dispatch detection from SSE events ────────────────────────────────────────

function handleSSEDispatch(eventType, eventData) {
  // Detect operator_message events with dispatch:/callback: prefixed operator_id
  if (eventType !== 'agent.state_changed') return;
  try {
    const payload = typeof eventData === 'string' ? JSON.parse(eventData) : eventData;
    const jobType = payload.job_type || payload.jobType;
    if (jobType !== 'operator_message') return;
    const operatorId = payload.operator_id || payload.operatorId || '';
    if (operatorId.startsWith('dispatch:')) {
      const parts = operatorId.slice('dispatch:'.length).split(':');
      // format: dispatch:<fromAgentId>:<toAgentId>
      const [from, to] = parts.length >= 2 ? parts : [payload.agent_id || '', parts[0]];
      if (from && to) {
        broadcastWS({ type: 'dispatch', from, to, direction: 'down' });
        logActivity({ kind: 'dispatch', from, to, direction: 'down' });
      }
    } else if (operatorId.startsWith('callback:')) {
      const parts = operatorId.slice('callback:'.length).split(':');
      const [from, to] = parts.length >= 2 ? parts : [payload.agent_id || '', parts[0]];
      if (from && to) {
        broadcastWS({ type: 'dispatch', from, to, direction: 'up' });
        logActivity({ kind: 'dispatch', from, to, direction: 'up' });
      }
    }
  } catch (_) {}
}

// ── Preload from REST API ──────────────────────────────────────────────────────

async function preload() {
  console.log('[PixelOffice] Preloading agents and notes...');
  try {
    const [agents, notes, sections] = await Promise.all([
      fetchAgents(ORCHESTRATOR_URL),
      fetchRecentNotes(ORCHESTRATOR_URL, 20),
      fetchSections(ORCHESTRATOR_URL),
    ]);

    agents.forEach(a => {
      const agent = getOrCreateAgent(a.agent_id);
      agent.level    = a.level;
      agent.scopeId  = a.scope_id;
      agent.sectionId = a.level === 1 ? null : a.scope_id;
      agent.model    = a.model;
    });

    // Inject recent notes as initial queue items
    notes.slice(0, 10).forEach(note => {
      const agentId = 'l1-' + note.asset_id;
      if (agentRegistry.has(agentId)) {
        pushToQueue(agentId, {
          type: 'speak',
          message: (note.content || '').slice(0, 80),
          severity: note.severity || 'info',
          state: 'SPEAKING',
        });
      }
    });

    console.log('[PixelOffice] Loaded ' + agents.length + ' agents, ' + notes.length + ' notes, ' + sections.length + ' sections');
  } catch (err) {
    console.warn('[PixelOffice] Preload error (orchestrator may not be ready yet):', err.message);
  }
}

// ── HTML templates (using string concatenation to avoid nested template literal issues) ──

function getOfficeHTML() {
  const script = [
    'const canvas = document.getElementById("office-canvas");',
    'const ctx = canvas.getContext("2d");',
    'let agents = {};',
    'let hoveredAgent = null;',
    'let tickerMessages = ["SOC Pixel Office — Live"];',
    '// arrows: [{from, to, direction, createdAt, fromX, fromY, toX, toY}]',
    'let arrows = [];',
    '',
    'function resize() {',
    '  canvas.width = window.innerWidth;',
    '  canvas.height = window.innerHeight;',
    '}',
    'window.addEventListener("resize", resize);',
    'resize();',
    '',
    'const STATE_COLORS = {',
    '  IDLE:"#1e3a5f", PATROL:"#0d2b40", READING:"#1a2040", SPEAKING:"#1a3520",',
    '  ACTIVE:"#1a2540", ALERT:"#3d1010", WAITING:"#2d2000", default:"#1e2d4a"',
    '};',
    'const STATE_DOT_COLORS = {',
    '  IDLE:"#3b82f6", PATROL:"#06b6d4", READING:"#8b5cf6", SPEAKING:"#10b981",',
    '  ACTIVE:"#f59e0b", ALERT:"#ef4444", WAITING:"#f59e0b", default:"#475569"',
    '};',
    '',
    '// ── Layout computation ──────────────────────────────────────────────────────',
    '// Layout rules:',
    '//   L3 (level===3): single director, top center of canvas',
    '//   L2 (level===2): top-left corner of its section group box',
    '//   L1 (level===1 or unclassified): circular dots inside section box grid',
    '//   summarization (agentId contains "summar"): bottom-right outside all boxes',
    '',
    'function computeLayout() {',
    '  const list = Object.values(agents);',
    '  const inspW = hasInspector() ? 300 : 0;',
    '  const W = canvas.width - inspW;',
    '  const H = canvas.height - 28; // leave room for ticker',
    '',
    '  // Separate agents by role',
    '  const l3agents = list.filter(function(a){ return a.level === 3 || a.level === "3"; });',
    '  const summarAgents = list.filter(function(a){',
    '    return (a.agentId||"").toLowerCase().indexOf("summar") !== -1;',
    '  });',
    '  const summarIds = new Set(summarAgents.map(function(a){ return a.agentId; }));',
    '  const l3Ids = new Set(l3agents.map(function(a){ return a.agentId; }));',
    '',
    '  // Position L3 director: top center',
    '  const L3_Y = 70;',
    '  if (l3agents.length === 1) {',
    '    l3agents[0]._x = W / 2;',
    '    l3agents[0]._y = L3_Y;',
    '    l3agents[0]._role = "l3";',
    '  } else {',
    '    l3agents.forEach(function(a, i) {',
    '      a._x = W / 2 + (i - (l3agents.length-1)/2) * 80;',
    '      a._y = L3_Y;',
    '      a._role = "l3";',
    '    });',
    '  }',
    '',
    '  // Position summarization agent: bottom-right outside all section boxes',
    '  summarAgents.forEach(function(a, i) {',
    '    a._x = W - 50 - i * 60;',
    '    a._y = H - 40;',
    '    a._role = "summar";',
    '  });',
    '',
    '  // Build section groups from L2 and L1 agents',
    '  // Each section keyed by sectionId or scopeId',
    '  const sectionMap = {}; // sid -> {l2: agent|null, l1s: [agents]}',
    '  list.forEach(function(a) {',
    '    if (l3Ids.has(a.agentId) || summarIds.has(a.agentId)) return;',
    '    const sid = a.sectionId || a.scopeId || "global";',
    '    if (!sectionMap[sid]) sectionMap[sid] = { l2: null, l1s: [] };',
    '    const lv = parseInt(a.level, 10);',
    '    if (lv === 2) {',
    '      sectionMap[sid].l2 = a;',
    '    } else {',
    '      sectionMap[sid].l1s.push(a);',
    '    }',
    '  });',
    '',
    '  const sectionKeys = Object.keys(sectionMap);',
    '  if (sectionKeys.length === 0) return;',
    '',
    '  // Layout section boxes below the L3 row',
    '  const BOX_MARGIN = 16;    // gap between boxes',
    '  const BOX_PAD = 28;       // inner padding inside box',
    '  const L1_SPACING = 56;    // grid spacing for L1 dots',
    '  const L1_COLS = 4;        // max L1 columns per box',
    '  const BOX_TOP = L3_Y + 70; // start of sections area',
    '  const LABEL_H = 20;        // height of section label',
    '',
    '  // Compute natural box size for each section',
    '  sectionKeys.forEach(function(sid) {',
    '    const sec = sectionMap[sid];',
    '    const n = sec.l1s.length;',
    '    const gridCols = Math.min(n || 1, L1_COLS);',
    '    const gridRows = Math.ceil((n || 1) / gridCols);',
    '    sec._gridCols = gridCols;',
    '    sec._gridRows = gridRows;',
    '    // Box width: L2 diamond (40px) + gap + grid',
    '    sec._innerW = 40 + BOX_PAD + gridCols * L1_SPACING + BOX_PAD;',
    '    sec._innerH = LABEL_H + Math.max(40, gridRows * L1_SPACING) + BOX_PAD * 2;',
    '  });',
    '',
    '  // Arrange boxes in rows that fit within W',
    '  const AVAILABLE_W = W - BOX_MARGIN * 2;',
    '  let curX = BOX_MARGIN;',
    '  let curY = BOX_TOP;',
    '  let rowMaxH = 0;',
    '',
    '  sectionKeys.forEach(function(sid) {',
    '    const sec = sectionMap[sid];',
    '    const bw = sec._innerW;',
    '    const bh = sec._innerH;',
    '    if (curX + bw > AVAILABLE_W + BOX_MARGIN && curX > BOX_MARGIN) {',
    '      curX = BOX_MARGIN;',
    '      curY += rowMaxH + BOX_MARGIN;',
    '      rowMaxH = 0;',
    '    }',
    '    sec._boxX = curX;',
    '    sec._boxY = curY;',
    '    sec._boxW = bw;',
    '    sec._boxH = bh;',
    '    curX += bw + BOX_MARGIN;',
    '    rowMaxH = Math.max(rowMaxH, bh);',
    '',
    '    // Position L2 at top-left corner of box (overlapping the border)',
    '    if (sec.l2) {',
    '      sec.l2._x = sec._boxX + 24;',
    '      sec.l2._y = sec._boxY + LABEL_H + 24;',
    '      sec.l2._role = "l2";',
    '      sec.l2._sectionId = sid;',
    '    }',
    '',
    '    // Position L1s in a grid inside the box (to the right of L2)',
    '    const gridOriginX = sec._boxX + 40 + BOX_PAD + L1_SPACING / 2;',
    '    const gridOriginY = sec._boxY + LABEL_H + BOX_PAD + L1_SPACING / 2;',
    '    sec.l1s.forEach(function(a, i) {',
    '      const col = i % sec._gridCols;',
    '      const row = Math.floor(i / sec._gridCols);',
    '      a._x = gridOriginX + col * L1_SPACING;',
    '      a._y = gridOriginY + row * L1_SPACING;',
    '      a._role = "l1";',
    '      a._sectionId = sid;',
    '    });',
    '  });',
    '',
    '  // Store section layout for drawing boxes',
    '  canvas._sectionMap = sectionMap;',
    '}',
    '',
    'function hasInspector() { return document.getElementById("inspector").classList.contains("show"); }',
    '',
    '// ── Diamond shape helper ─────────────────────────────────────────────────────',
    'function drawDiamond(ctx, x, y, size, fillColor, strokeColor, lineWidth, shadowBlur) {',
    '  ctx.shadowColor = strokeColor;',
    '  ctx.shadowBlur = shadowBlur || 6;',
    '  ctx.beginPath();',
    '  ctx.moveTo(x, y - size);',
    '  ctx.lineTo(x + size, y);',
    '  ctx.lineTo(x, y + size);',
    '  ctx.lineTo(x - size, y);',
    '  ctx.closePath();',
    '  ctx.fillStyle = fillColor;',
    '  ctx.fill();',
    '  ctx.strokeStyle = strokeColor;',
    '  ctx.lineWidth = lineWidth || 1.5;',
    '  ctx.stroke();',
    '  ctx.shadowBlur = 0;',
    '}',
    '',
    '// ── Arrow / dispatch animation ───────────────────────────────────────────────',
    'function drawArrows(now) {',
    '  arrows = arrows.filter(function(ar) { return now - ar.createdAt < 3000; });',
    '  arrows.forEach(function(ar) {',
    '    const age = now - ar.createdAt;',
    '    const alpha = Math.max(0, 1 - age / 3000);',
    '    const isDown = ar.direction === "down";',
    '    const color = isDown ? "#06b6d4" : "#f59e0b"; // cyan down, amber up',
    '',
    '    const x1 = ar.fromX; const y1 = ar.fromY;',
    '    const x2 = ar.toX; const y2 = ar.toY;',
    '    if (x1 === undefined || x2 === undefined) return;',
    '',
    '    ctx.save();',
    '    ctx.globalAlpha = alpha;',
    '    ctx.strokeStyle = color;',
    '    ctx.lineWidth = 1.5;',
    '    if (isDown) ctx.setLineDash([6, 4]); else ctx.setLineDash([]);',
    '    ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();',
    '    ctx.setLineDash([]);',
    '',
    '    // Arrowhead at destination',
    '    const angle = Math.atan2(y2 - y1, x2 - x1);',
    '    const AH = 8;',
    '    ctx.fillStyle = color;',
    '    ctx.beginPath();',
    '    ctx.moveTo(x2, y2);',
    '    ctx.lineTo(x2 - AH * Math.cos(angle - 0.4), y2 - AH * Math.sin(angle - 0.4));',
    '    ctx.lineTo(x2 - AH * Math.cos(angle + 0.4), y2 - AH * Math.sin(angle + 0.4));',
    '    ctx.closePath(); ctx.fill();',
    '',
    '    // Traveling dot along the line',
    '    const t = (age % 800) / 800;',
    '    const dotX = x1 + (x2 - x1) * t;',
    '    const dotY = y1 + (y2 - y1) * t;',
    '    ctx.shadowColor = color; ctx.shadowBlur = 8;',
    '    ctx.beginPath(); ctx.arc(dotX, dotY, 4, 0, Math.PI * 2);',
    '    ctx.fillStyle = color; ctx.fill();',
    '    ctx.shadowBlur = 0;',
    '    ctx.restore();',
    '  });',
    '}',
    '',
    '// ── Main draw loop ───────────────────────────────────────────────────────────',
    'let frameCount = 0;',
    '',
    'function draw() {',
    '  requestAnimationFrame(draw);',
    '  frameCount++;',
    '  const now = Date.now();',
    '  ctx.clearRect(0, 0, canvas.width, canvas.height);',
    '',
    '  // Grid background',
    '  ctx.strokeStyle = "#0d1525";',
    '  ctx.lineWidth = 1;',
    '  for (let x = 0; x < canvas.width; x += 40) {',
    '    ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, canvas.height); ctx.stroke();',
    '  }',
    '  for (let y = 0; y < canvas.height; y += 40) {',
    '    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(canvas.width, y); ctx.stroke();',
    '  }',
    '',
    '  computeLayout();',
    '  const list = Object.values(agents);',
    '  const sectionMap = canvas._sectionMap || {};',
    '',
    '  // Draw section group boxes',
    '  Object.entries(sectionMap).forEach(function(entry) {',
    '    const sid = entry[0]; const sec = entry[1];',
    '    if (sec._boxX === undefined) return;',
    '    const bx = sec._boxX; const by = sec._boxY;',
    '    const bw = sec._boxW; const bh = sec._boxH;',
    '    // Box fill',
    '    ctx.fillStyle = "rgba(14,20,40,0.7)";',
    '    ctx.beginPath(); ctx.roundRect(bx, by, bw, bh, 8); ctx.fill();',
    '    // Box border',
    '    ctx.strokeStyle = "#1e3a5f";',
    '    ctx.lineWidth = 1.5;',
    '    ctx.setLineDash([]);',
    '    ctx.beginPath(); ctx.roundRect(bx, by, bw, bh, 8); ctx.stroke();',
    '    // Section label at top of box',
    '    ctx.fillStyle = "#2a4a6a";',
    '    ctx.font = "bold 10px Courier New";',
    '    ctx.textAlign = "left";',
    '    ctx.fillText(sid.toUpperCase(), bx + 12, by + 14);',
    '  });',
    '',
    '  // Draw dispatch arrows (behind agents)',
    '  // Update arrow positions from current agent coords',
    '  arrows.forEach(function(ar) {',
    '    const fa = agents[ar.from]; const ta = agents[ar.to];',
    '    if (fa) { ar.fromX = fa._x; ar.fromY = fa._y; }',
    '    if (ta) { ar.toX = ta._x; ar.toY = ta._y; }',
    '  });',
    '  drawArrows(now);',
    '',
    '  // Draw agents',
    '  list.forEach(function(a) {',
    '    const x = a._x || 60; const y = a._y || 60;',
    '    const state = a.state || "IDLE";',
    '    const isAlert = state === "ALERT";',
    '    const isWaiting = state === "WAITING";',
    '    const pulse = isAlert ? (Math.sin(frameCount * 0.15) + 1) * 0.5 : 1;',
    '    const role = a._role || "l1";',
    '',
    '    if (role === "l3") {',
    '      // L3 Director: large gold diamond, top center',
    '      const dotColor = isAlert ? "#ef4444" : "#f59e0b";',
    '      const bgColor = isAlert ? "#3d1010" : "#2a1a00";',
    '      const sz = 22 + (isAlert ? pulse * 3 : 0);',
    '      drawDiamond(ctx, x, y, sz, bgColor, dotColor, isAlert ? 2 * pulse : 2, isAlert ? 18 * pulse : 10);',
    '      // Inner highlight',
    '      drawDiamond(ctx, x, y, sz * 0.5, "rgba(245,158,11,0.15)", dotColor, 0.5, 0);',
    '      ctx.fillStyle = dotColor; ctx.font = "bold 10px Courier New"; ctx.textAlign = "center";',
    '      ctx.fillText("L3", x, y + 4);',
    '      ctx.fillStyle = "#94a3b8"; ctx.font = "8px Courier New";',
    '      ctx.fillText(truncLabel(a.agentId || ""), x, y + sz + 14);',
    '      if (a.lastMessage && (state === "SPEAKING" || state === "ALERT")) {',
    '        drawBubble(ctx, x, y - sz - 10, a.lastMessage, state);',
    '      }',
    '    } else if (role === "l2") {',
    '      // L2 Supervisor: medium blue diamond at top-left of section box',
    '      const dotColor = isAlert ? "#ef4444" : "#3b82f6";',
    '      const bgColor = isAlert ? "#3d1010" : "#0f1e3a";',
    '      const sz = 16 + (isAlert ? pulse * 2 : 0);',
    '      drawDiamond(ctx, x, y, sz, bgColor, dotColor, isAlert ? 2 * pulse : 1.5, isAlert ? 14 * pulse : 6);',
    '      ctx.fillStyle = dotColor; ctx.font = "bold 9px Courier New"; ctx.textAlign = "center";',
    '      ctx.fillText("L2", x, y + 3);',
    '      ctx.fillStyle = "#475569"; ctx.font = "7px Courier New";',
    '      ctx.fillText(truncLabel(a.agentId || ""), x, y + sz + 12);',
    '      if (isWaiting) { ctx.fillStyle = "#f59e0b"; ctx.font = "12px sans-serif"; ctx.textAlign = "center"; ctx.fillText("?", x, y - sz - 4); }',
    '      if (a.lastMessage && (state === "SPEAKING" || state === "ALERT")) {',
    '        drawBubble(ctx, x, y - sz - 8, a.lastMessage, state);',
    '      }',
    '    } else if (role === "summar") {',
    '      // Summarization agent: small purple diamond, bottom-right',
    '      const dotColor = "#a855f7";',
    '      const bgColor = "#1a0a2e";',
    '      const sz = 12;',
    '      drawDiamond(ctx, x, y, sz, bgColor, dotColor, 1.5, 8);',
    '      ctx.fillStyle = dotColor; ctx.font = "bold 8px Courier New"; ctx.textAlign = "center";',
    '      ctx.fillText("SUM", x, y + 3);',
    '      ctx.fillStyle = "#475569"; ctx.font = "7px Courier New";',
    '      ctx.fillText(truncLabel(a.agentId || ""), x, y + sz + 10);',
    '    } else {',
    '      // L1 Analyst: circle dot inside section box, green',
    '      const dotColor = STATE_DOT_COLORS[state] || "#10b981";',
    '      const bgColor = STATE_COLORS[state] || STATE_COLORS.default;',
    '      const radius = 14 + (isAlert ? pulse * 2 : 0);',
    '      ctx.shadowColor = dotColor;',
    '      ctx.shadowBlur = isAlert ? 14 * pulse : (hoveredAgent === a.agentId ? 10 : 3);',
    '      ctx.beginPath(); ctx.arc(x, y, radius, 0, Math.PI * 2);',
    '      ctx.fillStyle = bgColor; ctx.fill();',
    '      ctx.strokeStyle = dotColor; ctx.lineWidth = isAlert ? 1.5 * pulse : 1; ctx.stroke();',
    '      ctx.shadowBlur = 0;',
    '      // Status dot',
    '      ctx.beginPath(); ctx.arc(x + 10, y - 10, 4, 0, Math.PI * 2);',
    '      ctx.fillStyle = dotColor; ctx.fill();',
    '      ctx.fillStyle = dotColor; ctx.font = "bold 8px Courier New"; ctx.textAlign = "center";',
    '      ctx.fillText("L1", x, y + 3);',
    '      ctx.fillStyle = "#475569"; ctx.font = "7px Courier New";',
    '      ctx.fillText(truncLabel(a.agentId || ""), x, y + radius + 9);',
    '      if (isWaiting) { ctx.fillStyle = "#f59e0b"; ctx.font = "12px sans-serif"; ctx.textAlign = "center"; ctx.fillText("?", x, y - radius - 4); }',
    '      if (a.lastMessage && (state === "SPEAKING" || state === "ALERT")) {',
    '        drawBubble(ctx, x, y - radius - 8, a.lastMessage, state);',
    '      }',
    '    }',
    '  });',
    '',
    '  // Stats',
    '  const active  = list.filter(function(a){ return a.state !== "IDLE"; }).length;',
    '  const alerts  = list.filter(function(a){ return a.state === "ALERT"; }).length;',
    '  const waiting = list.filter(function(a){ return a.state === "WAITING"; }).length;',
    '  document.getElementById("stat-active").textContent  = active;',
    '  document.getElementById("stat-alerts").textContent  = alerts;',
    '  document.getElementById("stat-waiting").textContent = waiting;',
    '}',
    '',
    '// ── Speech bubble ────────────────────────────────────────────────────────────',
    'function drawBubble(ctx, x, y, text, state) {',
    '  const maxW = 160;',
    '  ctx.font = "9px Courier New";',
    '  const words = text.split(" ");',
    '  let lines = []; let cur = "";',
    '  words.forEach(function(w) {',
    '    const test = cur ? cur + " " + w : w;',
    '    if (ctx.measureText(test).width > maxW - 12) { if (cur) lines.push(cur); cur = w; }',
    '    else { cur = test; }',
    '  });',
    '  if (cur) lines.push(cur);',
    '  lines = lines.slice(0, 3);',
    '  const bw = maxW; const bh = lines.length * 12 + 10;',
    '  const bx = x - bw / 2; const by = y - bh - 8;',
    '  ctx.fillStyle = state === "ALERT" ? "#2d0a0a" : "#0f1629";',
    '  ctx.strokeStyle = state === "ALERT" ? "#ef4444" : "#1e3a5f";',
    '  ctx.lineWidth = 1;',
    '  ctx.beginPath(); ctx.roundRect(bx, by, bw, bh, 4); ctx.fill(); ctx.stroke();',
    '  ctx.beginPath(); ctx.moveTo(x - 5, by + bh); ctx.lineTo(x + 5, by + bh); ctx.lineTo(x, by + bh + 6);',
    '  ctx.closePath(); ctx.fillStyle = state === "ALERT" ? "#2d0a0a" : "#0f1629"; ctx.fill();',
    '  ctx.fillStyle = state === "ALERT" ? "#f87171" : "#94a3b8"; ctx.textAlign = "left";',
    '  lines.forEach(function(line, i) { ctx.fillText(line, bx + 6, by + 12 + i * 12); });',
    '}',
    '',
    'function truncLabel(id) { return id.length > 14 ? id.slice(0, 14) : id; }',
    '',
    '// ── Interaction ──────────────────────────────────────────────────────────────',
    'canvas.addEventListener("click", function(e) {',
    '  const list = Object.values(agents);',
    '  for (const a of list) {',
    '    const dx = e.clientX - (a._x || 0); const dy = e.clientY - (a._y || 0);',
    '    const role = a._role || "l1";',
    '    const hitR = role === "l3" ? 24 : role === "l2" ? 18 : 16;',
    '    if (Math.sqrt(dx * dx + dy * dy) < hitR) { openInspector(a); return; }',
    '  }',
    '  closeInspector();',
    '});',
    '',
    'canvas.addEventListener("mousemove", function(e) {',
    '  const list = Object.values(agents);',
    '  hoveredAgent = null;',
    '  for (const a of list) {',
    '    const dx = e.clientX - (a._x || 0); const dy = e.clientY - (a._y || 0);',
    '    const role = a._role || "l1";',
    '    const hitR = role === "l3" ? 24 : role === "l2" ? 18 : 16;',
    '    if (Math.sqrt(dx * dx + dy * dy) < hitR) { hoveredAgent = a.agentId; canvas.style.cursor = "pointer"; return; }',
    '  }',
    '  canvas.style.cursor = "default";',
    '});',
    '',
    'function openInspector(agent) {',
    '  document.getElementById("inspector").classList.add("show");',
    '  document.getElementById("insp-title").textContent = agent.agentId;',
    '  document.getElementById("insp-body").innerHTML =',
    '    \'<div class="insp-row">Level: <strong>L\' + (agent.level || "?") + "</strong></div>" +',
    '    \'<div class="insp-row">Scope: <strong>\' + (agent.scopeId || "—") + "</strong></div>" +',
    '    \'<div class="insp-row">Section: <strong>\' + (agent._sectionId || agent.sectionId || "—") + "</strong></div>" +',
    '    \'<div class="insp-row">State: <strong>\' + (agent.state || "IDLE") + "</strong></div>" +',
    '    \'<div class="insp-row">Model: <strong>\' + (agent.model || "—") + "</strong></div>" +',
    '    \'<div class="insp-row">Queue: <strong>\' + (agent.queueDepth || 0) + " messages</strong></div>" +',
    '    \'<div class="insp-row" style="margin-top:0.75rem;">Last message:</div>\' +',
    '    \'<div class="insp-row" style="background:#0a0e1a;padding:0.4rem;border-radius:3px;margin-top:0.25rem;">\' + (agent.lastMessage || "(none)") + "</div>";',
    '}',
    '',
    'window.closeInspector = function() { document.getElementById("inspector").classList.remove("show"); };',
    '',
    '// ── WebSocket ─────────────────────────────────────────────────────────────────',
    'let ws;',
    'function connectWS() {',
    '  const proto = location.protocol === "https:" ? "wss:" : "ws:";',
    '  ws = new WebSocket(proto + "//" + location.host + "/ws");',
    '  ws.onopen = function() { console.log("[WS] Connected"); };',
    '  ws.onmessage = function(e) {',
    '    try {',
    '      const msg = JSON.parse(e.data);',
    '      if (msg.type === "full_state") {',
    '        agents = {};',
    '        Object.values(msg.agents).forEach(function(a) { agents[a.agentId] = a; });',
    '      } else if (msg.type === "agent_update") {',
    '        agents[msg.agent.agentId] = msg.agent;',
    '      } else if (msg.type === "alert") {',
    '        pushTicker("ALERT [" + msg.severity + "] " + msg.agentId + ": " + msg.message);',
    '      } else if (msg.type === "dispatch") {',
    '        // Add dispatch arrow animation',
    '        const fa = agents[msg.from]; const ta = agents[msg.to];',
    '        arrows.push({',
    '          from: msg.from,',
    '          to: msg.to,',
    '          direction: msg.direction,',
    '          createdAt: Date.now(),',
    '          fromX: fa ? fa._x : undefined,',
    '          fromY: fa ? fa._y : undefined,',
    '          toX: ta ? ta._x : undefined,',
    '          toY: ta ? ta._y : undefined,',
    '        });',
    '        if (arrows.length > 20) arrows.shift();',
    '        const dir = msg.direction === "down" ? "DISPATCH" : "CALLBACK";',
    '        pushTicker(dir + " " + msg.from + " -> " + msg.to);',
    '      }',
    '    } catch(err) {}',
    '  };',
    '  ws.onclose = function() { setTimeout(connectWS, 2000); };',
    '}',
    '',
    'function pushTicker(msg) {',
    '  tickerMessages.unshift(msg);',
    '  if (tickerMessages.length > 10) tickerMessages.pop();',
    '  document.getElementById("ticker-inner").textContent = tickerMessages.join(" >> ");',
    '}',
    '',
    'connectWS();',
    'draw();',
  ].join('\n');

  return '<!DOCTYPE html>\n' +
    '<html lang="en">\n' +
    '<head>\n' +
    '<meta charset="UTF-8"/>\n' +
    '<meta name="viewport" content="width=device-width,initial-scale=1.0"/>\n' +
    '<title>AI SOC - Office View</title>\n' +
    '<style>\n' +
    '* { box-sizing: border-box; margin: 0; padding: 0; }\n' +
    'body { background: #050810; color: #c8d8e8; font-family: "Courier New", monospace; overflow: hidden; }\n' +
    '#canvas-wrap { position: relative; width: 100vw; height: 100vh; }\n' +
    'canvas { display: block; }\n' +
    '#inspector { position:fixed; right:0; top:0; bottom:0; width:300px; background:rgba(10,14,26,0.95); border-left:1px solid #1e2d4a; padding:1rem; overflow-y:auto; display:none; z-index:10; }\n' +
    '#inspector.show { display:block; }\n' +
    '#inspector h2 { font-size:0.9rem; color:#06b6d4; margin-bottom:1rem; }\n' +
    '.insp-row { font-size:0.75rem; color:#94a3b8; margin-bottom:0.4rem; }\n' +
    '.insp-row strong { color:#e2e8f0; }\n' +
    '.close-btn { background:none; border:1px solid #1e2d4a; color:#94a3b8; padding:0.25rem 0.5rem; cursor:pointer; font-size:0.7rem; margin-bottom:0.75rem; }\n' +
    '#ticker { position:fixed; bottom:0; left:0; right:0; height:28px; background:rgba(10,14,26,0.9); border-top:1px solid #1e2d4a; overflow:hidden; display:flex; align-items:center; }\n' +
    '#ticker-inner { white-space:nowrap; animation:scroll-left 40s linear infinite; font-size:0.7rem; color:#475569; }\n' +
    '@keyframes scroll-left { from{transform:translateX(100vw);}to{transform:translateX(-100%);} }\n' +
    '#stats-overlay { position:fixed; top:8px; left:8px; background:rgba(10,14,26,0.8); border:1px solid #1e2d4a; padding:0.4rem 0.6rem; font-size:0.7rem; color:#475569; border-radius:4px; }\n' +
    '</style>\n' +
    '</head>\n' +
    '<body>\n' +
    '<div id="canvas-wrap"><canvas id="office-canvas"></canvas></div>\n' +
    '<div id="stats-overlay">\n' +
    '  <div>Active: <span id="stat-active">0</span></div>\n' +
    '  <div>Alerts: <span id="stat-alerts">0</span></div>\n' +
    '  <div>Waiting: <span id="stat-waiting">0</span></div>\n' +
    '</div>\n' +
    '<div id="inspector">\n' +
    '  <button class="close-btn" onclick="closeInspector()">x Close</button>\n' +
    '  <h2 id="insp-title">Agent Inspector</h2>\n' +
    '  <div id="insp-body"></div>\n' +
    '</div>\n' +
    '<div id="ticker"><div id="ticker-inner">SOC Pixel Office — Live</div></div>\n' +
    '<script>\n' +
    script + '\n' +
    '</script>\n' +
    '</body>\n' +
    '</html>';
}

function getChatHTML() {
  const script = [
    'const feed = document.getElementById("feed");',
    'const SEV_COLORS = { info:"#3b82f6", low:"#10b981", medium:"#f59e0b", high:"#f97316", critical:"#ef4444" };',
    '',
    'function addMsg(cls, meta, text) {',
    '  const div = document.createElement("div");',
    '  div.className = "msg msg-"+cls;',
    '  div.innerHTML = \'<div class="msg-meta">\'+meta+\'</div><div class="msg-text">\'+text+"</div>";',
    '  feed.appendChild(div);',
    '  if (feed.children.length > 200) feed.firstChild.remove();',
    '  feed.scrollTop = feed.scrollHeight;',
    '}',
    '',
    'let ws;',
    'function connectWS() {',
    '  const proto = location.protocol === "https:" ? "wss:" : "ws:";',
    '  ws = new WebSocket(proto+"//"+location.host+"/ws");',
    '  ws.onopen = function() { addMsg("system","System","Connected to SOC event stream"); };',
    '  ws.onmessage = function(e) {',
    '    try {',
    '      const msg = JSON.parse(e.data);',
    '      const ts = new Date().toLocaleTimeString();',
    '      if (msg.type === "agent_update") {',
    '        const a = msg.agent;',
    '        if (a.lastMessage && a.state !== "IDLE") {',
    '          addMsg("speak", ts+" | "+a.agentId+" ["+a.state+"]", a.lastMessage);',
    '        }',
    '      } else if (msg.type === "alert") {',
    '        const color = SEV_COLORS[msg.severity] || "#ef4444";',
    '        addMsg(msg.severity||"high",',
    '          ts+" | "+msg.agentId+" [ALERT]",',
    '          \'<span style="font-weight:bold;color:\'+color+\'">[\'+msg.severity+\']</span> \'+msg.message);',
    '      } else if (msg.type === "permission_wait") {',
    '        addMsg("medium", ts+" | "+msg.agentId+" [WAITING]", "Permission required: "+msg.toolType);',
    '      }',
    '    } catch(err) {}',
    '  };',
    '  ws.onclose = function() { setTimeout(connectWS, 2000); };',
    '}',
    'connectWS();',
  ].join('\n');

  return '<!DOCTYPE html>\n' +
    '<html lang="en">\n' +
    '<head>\n' +
    '<meta charset="UTF-8"/>\n' +
    '<meta name="viewport" content="width=device-width,initial-scale=1.0"/>\n' +
    '<title>AI SOC - Chat Feed</title>\n' +
    '<style>\n' +
    '* { box-sizing:border-box; margin:0; padding:0; }\n' +
    'body { background:#050810; color:#c8d8e8; font-family:"Courier New",monospace; height:100vh; display:flex; flex-direction:column; }\n' +
    'header { background:#0a0e1a; border-bottom:1px solid #1e2d4a; padding:0.5rem 1rem; font-size:0.8rem; color:#475569; flex-shrink:0; }\n' +
    '#feed { flex:1; overflow-y:auto; padding:0.75rem; }\n' +
    '.msg { padding:0.5rem 0.75rem; margin-bottom:0.4rem; border-radius:4px; border-left:3px solid; font-size:0.8rem; animation:fade-in 0.2s ease; }\n' +
    '@keyframes fade-in { from{opacity:0;transform:translateY(4px);}to{opacity:1;transform:translateY(0);} }\n' +
    '.msg-info     { background:#0a1220; border-color:#3b82f6; }\n' +
    '.msg-low      { background:#0a1a12; border-color:#10b981; }\n' +
    '.msg-medium   { background:#1a1200; border-color:#f59e0b; }\n' +
    '.msg-high     { background:#1a0a00; border-color:#f97316; }\n' +
    '.msg-critical { background:#1a0505; border-color:#ef4444; }\n' +
    '.msg-speak    { background:#0a1428; border-color:#06b6d4; }\n' +
    '.msg-system   { background:#0f0f0f; border-color:#1e2d4a; color:#475569; }\n' +
    '.msg-meta { font-size:0.65rem; color:#475569; margin-bottom:0.2rem; }\n' +
    '.msg-text { font-size:0.75rem; line-height:1.4; }\n' +
    '</style>\n' +
    '</head>\n' +
    '<body>\n' +
    '<header>AI SOC Chat Feed — Live Activity Stream</header>\n' +
    '<div id="feed"></div>\n' +
    '<script>\n' +
    script + '\n' +
    '</script>\n' +
    '</body>\n' +
    '</html>';
}

function getProjectorHTML() {
  const script = [
    'const canvas = document.getElementById("proj-canvas");',
    'const ctx = canvas.getContext("2d");',
    'let agents = {};',
    'const alertLog = [];',
    'const tickerItems = ["AI SOC Projector View — Live"];',
    '',
    'function resize() {',
    '  const panel = document.getElementById("canvas-panel");',
    '  canvas.width = panel.clientWidth * 2;',
    '  canvas.height = panel.clientHeight * 2;',
    '}',
    'window.addEventListener("resize", resize);',
    'resize();',
    '',
    'const STATE_DOT_COLORS = {',
    '  IDLE:"#3b82f6", PATROL:"#06b6d4", READING:"#8b5cf6",',
    '  SPEAKING:"#10b981", ACTIVE:"#f59e0b", ALERT:"#ef4444", WAITING:"#f59e0b", default:"#475569"',
    '};',
    '',
    'function computeLayout() {',
    '  const list = Object.values(agents);',
    '  const W = canvas.width; const H = canvas.height;',
    '  const cols = Math.max(1, Math.ceil(Math.sqrt(list.length)));',
    '  list.forEach(function(a, i) {',
    '    const col = i % cols; const row = Math.floor(i / cols);',
    '    const cellW = W / cols;',
    '    a._x = col * cellW + cellW / 2;',
    '    a._y = 60 + row * 70;',
    '  });',
    '}',
    '',
    'let frame = 0;',
    'function draw() {',
    '  requestAnimationFrame(draw);',
    '  frame++;',
    '  ctx.clearRect(0,0,canvas.width,canvas.height);',
    '  ctx.fillStyle="#050810"; ctx.fillRect(0,0,canvas.width,canvas.height);',
    '  ctx.strokeStyle="#0d1525"; ctx.lineWidth=1;',
    '  for(let x=0;x<canvas.width;x+=50){ctx.beginPath();ctx.moveTo(x,0);ctx.lineTo(x,canvas.height);ctx.stroke();}',
    '  for(let y=0;y<canvas.height;y+=50){ctx.beginPath();ctx.moveTo(0,y);ctx.lineTo(canvas.width,y);ctx.stroke();}',
    '  computeLayout();',
    '  Object.values(agents).forEach(function(a) {',
    '    const x=a._x||50; const y=a._y||50;',
    '    const state=a.state||"IDLE";',
    '    const color=STATE_DOT_COLORS[state]||STATE_DOT_COLORS.default;',
    '    const isAlert=state==="ALERT";',
    '    const pulse=isAlert?(Math.sin(frame*0.12)+1)*0.5:0;',
    '    ctx.shadowColor=color;',
    '    ctx.shadowBlur=isAlert?20*(0.5+pulse*0.5):6;',
    '    ctx.beginPath(); ctx.arc(x,y,22+(isAlert?pulse*4:0),0,Math.PI*2);',
    '    ctx.fillStyle="#0a1020"; ctx.fill();',
    '    ctx.strokeStyle=color; ctx.lineWidth=isAlert?2+pulse*2:1.5; ctx.stroke();',
    '    ctx.shadowBlur=0;',
    '    ctx.fillStyle=color; ctx.font="bold 12px Courier New"; ctx.textAlign="center";',
    '    ctx.fillText("L"+(a.level||"?"),x,y+5);',
    '    ctx.fillStyle="#1e2d4a"; ctx.font="9px Courier New";',
    '    ctx.fillText((a.agentId||"").slice(0,10),x,y+30);',
    '  });',
    '  const list=Object.values(agents);',
    '  document.getElementById("s-total").textContent   = list.length;',
    '  document.getElementById("s-active").textContent  = list.filter(function(a){return a.state!=="IDLE";}).length;',
    '  document.getElementById("s-alerts").textContent  = list.filter(function(a){return a.state==="ALERT";}).length;',
    '  document.getElementById("s-waiting").textContent = list.filter(function(a){return a.state==="WAITING";}).length;',
    '}',
    '',
    'function addAlert(agentId, severity, message) {',
    '  alertLog.unshift({agentId,severity,message,ts:Date.now()});',
    '  if(alertLog.length>20)alertLog.pop();',
    '  const list = document.getElementById("alerts-list");',
    '  list.innerHTML = alertLog.map(function(a) {',
    '    return \'<div class="alert-item alert-\'+(a.severity||"info")+\'">\'+',
    '      \'<div style="font-size:0.6rem;color:#475569">\'+new Date(a.ts).toLocaleTimeString()+\' \'+a.agentId+"</div>"+',
    '      "<div>"+(a.message||"")+"</div></div>";',
    '  }).join("");',
    '  tickerItems.unshift("ALERT "+agentId+": "+message);',
    '  if(tickerItems.length>8)tickerItems.pop();',
    '  document.getElementById("ticker-inner").textContent = tickerItems.join(" >> ");',
    '}',
    '',
    'let ws;',
    'function connectWS() {',
    '  const proto=location.protocol==="https:"?"wss:":"ws:";',
    '  ws=new WebSocket(proto+"//"+location.host+"/ws");',
    '  ws.onopen=function(){console.log("[WS] Connected");};',
    '  ws.onmessage=function(e){',
    '    try{',
    '      const msg=JSON.parse(e.data);',
    '      if(msg.type==="full_state"){',
    '        agents={};',
    '        Object.values(msg.agents).forEach(function(a){agents[a.agentId]=a;});',
    '      } else if(msg.type==="agent_update"){',
    '        agents[msg.agent.agentId]=msg.agent;',
    '      } else if(msg.type==="alert"){',
    '        addAlert(msg.agentId, msg.severity, msg.message);',
    '      }',
    '    }catch(err){}',
    '  };',
    '  ws.onclose=function(){setTimeout(connectWS,2000);};',
    '}',
    'connectWS();',
    'draw();',
  ].join('\n');

  return '<!DOCTYPE html>\n' +
    '<html lang="en">\n' +
    '<head>\n' +
    '<meta charset="UTF-8"/>\n' +
    '<meta name="viewport" content="width=device-width,initial-scale=1.0"/>\n' +
    '<title>AI SOC - Projector View</title>\n' +
    '<style>\n' +
    '* { box-sizing:border-box; margin:0; padding:0; }\n' +
    'body { background:#050810; color:#c8d8e8; font-family:"Courier New",monospace; height:100vh; display:flex; flex-direction:column; overflow:hidden; }\n' +
    '#main { display:flex; flex:1; overflow:hidden; }\n' +
    '#canvas-panel { flex:1; position:relative; background:#080c18; }\n' +
    'canvas { display:block; width:100%; height:100%; }\n' +
    '#stats-panel { width:300px; background:#0a0e1a; border-left:1px solid #1e2d4a; display:flex; flex-direction:column; overflow:hidden; }\n' +
    '.stat-block { padding:0.75rem; border-bottom:1px solid #1e2d4a; }\n' +
    '.stat-num { font-size:2rem; font-weight:bold; color:#06b6d4; line-height:1; }\n' +
    '.stat-label { font-size:0.65rem; color:#475569; text-transform:uppercase; margin-top:0.2rem; }\n' +
    '#alerts-list { flex:1; overflow-y:auto; padding:0.5rem; }\n' +
    '.alert-item { font-size:0.7rem; padding:0.3rem 0.4rem; margin-bottom:0.3rem; border-left:2px solid; border-radius:2px; }\n' +
    '.alert-critical { background:#1a0505; border-color:#ef4444; }\n' +
    '.alert-high     { background:#1a0a00; border-color:#f97316; }\n' +
    '.alert-medium   { background:#1a1200; border-color:#f59e0b; }\n' +
    '.alert-info     { background:#0a1220; border-color:#3b82f6; }\n' +
    '.section-header { font-size:0.65rem; color:#475569; padding:0.3rem 0.5rem; border-bottom:1px solid #1e2d4a; text-transform:uppercase; letter-spacing:0.06em; }\n' +
    '#ticker { height:28px; background:#0a0e1a; border-top:1px solid #1e2d4a; overflow:hidden; display:flex; align-items:center; flex-shrink:0; }\n' +
    '#ticker-inner { white-space:nowrap; animation:scroll 50s linear infinite; font-size:0.65rem; color:#1e3a5f; padding-left:100%; }\n' +
    '@keyframes scroll { to{transform:translateX(-100%);} }\n' +
    '</style>\n' +
    '</head>\n' +
    '<body>\n' +
    '<div id="main">\n' +
    '  <div id="canvas-panel"><canvas id="proj-canvas"></canvas></div>\n' +
    '  <div id="stats-panel">\n' +
    '    <div class="section-header">Live Stats</div>\n' +
    '    <div style="display:grid;grid-template-columns:1fr 1fr;">\n' +
    '      <div class="stat-block"><div class="stat-num" id="s-active">0</div><div class="stat-label">Active Agents</div></div>\n' +
    '      <div class="stat-block"><div class="stat-num" id="s-alerts" style="color:#ef4444">0</div><div class="stat-label">Open Alerts</div></div>\n' +
    '      <div class="stat-block"><div class="stat-num" id="s-waiting" style="color:#f59e0b">0</div><div class="stat-label">Awaiting Approval</div></div>\n' +
    '      <div class="stat-block"><div class="stat-num" id="s-total">0</div><div class="stat-label">Total Agents</div></div>\n' +
    '    </div>\n' +
    '    <div class="section-header">Recent Alerts</div>\n' +
    '    <div id="alerts-list"></div>\n' +
    '  </div>\n' +
    '</div>\n' +
    '<div id="ticker"><div id="ticker-inner">AI SOC Projector View</div></div>\n' +
    '<script>\n' +
    script + '\n' +
    '</script>\n' +
    '</body>\n' +
    '</html>';
}

// ── Fastify server setup ───────────────────────────────────────────────────────

const fastify = Fastify({ logger: { level: 'warn' } });
await fastify.register(fastifyWebsocket);

// WebSocket endpoint
fastify.get('/ws', { websocket: true }, (connection) => {
  const { socket } = connection;
  wsClients.add(socket);

  // Send current full state on connect
  socket.send(JSON.stringify({
    type: 'full_state',
    agents: Object.fromEntries(agentRegistry),
  }));

  socket.on('close', () => {
    wsClients.delete(socket);
  });

  socket.on('error', () => {
    wsClients.delete(socket);
  });
});

// HTML views
fastify.get('/', async (req, reply) => {
  reply.type('text/html').send(getOfficeHTML());
});

fastify.get('/chat', async (req, reply) => {
  reply.type('text/html').send(getChatHTML());
});

fastify.get('/projector', async (req, reply) => {
  reply.type('text/html').send(getProjectorHTML());
});

// API endpoint: agent registry as JSON
fastify.get('/api/agents', async (req, reply) => {
  return Object.fromEntries(agentRegistry);
});

// Health check
fastify.get('/health', async () => ({ status: 'ok' }));

// ── Start server ───────────────────────────────────────────────────────────────

// Preload initial state from orchestrator
await preload();

// Connect to SSE stream
const sseClient = createSSEClient(ORCHESTRATOR_URL + '/api/events', handleEvent);
sseClient.connect();

// Start Fastify
await fastify.listen({ port: PORT, host: '0.0.0.0' });
console.log('[PixelOffice] Server running on port ' + PORT);
console.log('[PixelOffice] Office View:    http://localhost:' + PORT + '/');
console.log('[PixelOffice] Chat Feed:      http://localhost:' + PORT + '/chat');
console.log('[PixelOffice] Projector View: http://localhost:' + PORT + '/projector');
