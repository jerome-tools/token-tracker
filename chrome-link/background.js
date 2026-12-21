// Token Tracker Link: reads your own claude.ai usage data and hands it to the tracker on
// localhost. Only numbers, times, models and run titles are sent; no cookies, prompts or chat content.
const BASE = 'http://localhost:8765';
const CCR = { credentials: 'include', headers: { 'anthropic-version': '2023-06-01', 'anthropic-beta': 'ccr-byoc-2025-07-29' } };

async function activeOrg() {
  try {
    const c = await chrome.cookies.get({ url: 'https://claude.ai', name: 'lastActiveOrg' });
    if (c && c.value) return c.value;
  } catch (e) {}
  const r = await fetch('https://claude.ai/api/organizations', { credentials: 'include' });
  if (!r.ok) throw new Error('not signed in to claude.ai (' + r.status + ')');
  const orgs = await r.json();
  const o = orgs.find(x => (x.capabilities || []).includes('chat')) || orgs[0];
  return o && o.uuid;
}

function report(where, e) {
  console.warn('Token Tracker Link (' + where + '):', e && (e.message || e));
  fetch(BASE + '/api/linklog', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ at: Date.now() / 1000, where, error: String((e && (e.message || e)) || e).slice(0, 300) }) }).catch(() => {});
}

const post = (path, body) => fetch(BASE + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

// ---- plan usage (weekly limit, split by product): every minute ----
async function sync() {
  try {
    const org = await activeOrg();
    if (!org) return;
    const r = await fetch(`https://claude.ai/api/organizations/${org}/usage`, { credentials: 'include' });
    if (!r.ok) throw new Error('usage request failed (' + r.status + ')');
    const u = await r.json();
    const keep = ['five_hour', 'seven_day', 'seven_day_breakdown', 'limits', 'extra_usage', 'spend', 'weekly_scoped_shares'];
    const usage = Object.fromEntries(keep.map(k => [k, u[k] ?? null]));
    await post('/api/plan', { at: Date.now() / 1000, org, usage });
  } catch (e) {
    report('plan', e);
  }
}

// ---- Cowork runs (routines and Cowork chats in the cloud): every 5 minutes ----
const KEEP_DAYS = 35, MAX_EVENT_FETCHES = 600;

function runFromResult(s, results) {
  // a session's result events carry its running total cost and tokens per model
  const best = results.reduce((a, r) => (!a || (r.total_cost_usd || 0) >= (a.total_cost_usd || 0)) ? r : a, null);
  const run = { id: s.id, title: s.title || '', trigger: s.trigger_id || null, created: Date.parse(s.created_at) / 1000,
    last: Date.parse(s.last_event_at || s.updated_at || s.created_at) / 1000, lastKey: s.last_event_at || s.updated_at,
    cost: 0, model: (s.external_metadata && s.external_metadata.last_served_model) || null, in: 0, out: 0, cr: 0, cw: 0,
    turns: 0, results: results.length };
  if (best) {
    run.cost = best.total_cost_usd || 0;
    run.turns = best.num_turns || 0;
    let top = 0;
    for (const [m, u] of Object.entries(best.modelUsage || {})) {
      run.in += u.inputTokens || 0; run.out += u.outputTokens || 0;
      run.cr += u.cacheReadInputTokens || 0; run.cw += u.cacheCreationInputTokens || 0;
      if ((u.costUSD || 0) >= top) { top = u.costUSD || 0; run.model = m; }
    }
  }
  return run;
}

async function listCoworkSessions(known, onlyTriggers) {
  const cutoff = Date.now() - KEEP_DAYS * 86400e3;
  const out = [];
  let cur = null;
  for (let page = 0; page < 30; page++) {
    const q = 'tags=cowork-remote&limit=200' + (onlyTriggers ? '&only_trigger_sessions=true' : '') + (cur ? '&cursor=' + encodeURIComponent(cur) : '');
    const r = await fetch('https://claude.ai/v1/code/sessions?' + q, CCR);
    if (!r.ok) throw new Error('cowork sessions request failed (' + r.status + '): ' + (await r.text()).slice(0, 150));
    const j = await r.json();
    const data = j.data || [];
    let fresh = 0;
    for (const s of data) {
      if (Date.parse(s.created_at) < cutoff) continue;
      out.push(s);
      const k = known[s.id];
      if (!k || k.lastKey !== (s.last_event_at || s.updated_at)) fresh++;
    }
    cur = j.next_cursor;
    const oldest = data.length ? Date.parse(data[data.length - 1].created_at) : 0;
    if (!cur || oldest < cutoff || (fresh === 0 && Object.keys(known).length)) break;
  }
  return out;
}

async function syncCowork() {
  try {
    const store = await chrome.storage.local.get('cowork');
    const known = (store.cowork && store.cowork.runs) || {};
    const sessions = [...await listCoworkSessions(known, true), ...await listCoworkSessions(known, false)];
    const seen = new Set();
    const todo = [];
    for (const s of sessions) {
      if (seen.has(s.id)) continue;
      seen.add(s.id);
      const key = s.last_event_at || s.updated_at;
      if (known[s.id] && known[s.id].lastKey === key) continue;
      if (s.worker_status === 'running') continue;           // still working: count it when it's done
      todo.push(s);
    }
    const save = async () => {
      await chrome.storage.local.set({ cowork: { at: Date.now() / 1000, runs: known } });
      await post('/api/cowork', { at: Date.now() / 1000, runs: Object.values(known) });
    };
    // Chrome stops background work after a few minutes, so read 6 at a time and save every batch
    for (let i = 0; i < Math.min(todo.length, MAX_EVENT_FETCHES); i += 6) {
      await Promise.all(todo.slice(i, i + 6).map(async s => {
        const r = await fetch(`https://claude.ai/v1/code/sessions/${s.id}/events?limit=100`, CCR);
        if (!r.ok) return;
        const ev = (await r.json()).data || [];
        known[s.id] = runFromResult(s, ev.filter(e => e.event_type === 'result').map(e => e.payload || {}));
      }));
      if (i % 30 === 0) await save();
    }
    const cutoff = Date.now() / 1000 - KEEP_DAYS * 86400;
    for (const id of Object.keys(known)) if (known[id].created < cutoff) delete known[id];
    await chrome.storage.local.set({ cowork: { at: Date.now() / 1000, runs: known } });
    await post('/api/cowork', { at: Date.now() / 1000, runs: Object.values(known) });
  } catch (e) {
    report('cowork', e);
  }
}

// ---- claude.ai chats: every 10 minutes. Sends only sizes and times per message, never the text ----
const MAX_CHAT_FETCHES = 40;

function chatTurns(messages) {
  // tokens ≈ characters / 4; each reply re-reads the whole chat so far
  let ctx = 0;
  const turns = [];
  for (const m of messages) {
    let text = m.text || '';
    if (!text && Array.isArray(m.content)) text = m.content.map(b => (b && (b.text || (b.input ? JSON.stringify(b.input) : '') || (b.content ? JSON.stringify(b.content) : ''))) || '').join('');
    const att = (m.attachments || []).reduce((a, x) => a + ((x.extracted_content || '').length), 0);
    const tok = (text.length + att) / 4 + (m.files || []).length * 1500;
    if (m.sender === 'assistant') turns.push([Date.parse(m.created_at) / 1000, Math.round(ctx), Math.round(tok)]);
    ctx += tok;
  }
  return turns;
}

async function syncChats() {
  try {
    const org = await activeOrg();
    if (!org) return;
    const store = await chrome.storage.local.get('chats');
    const known = (store.chats && store.chats.convs) || {};
    const r = await fetch(`https://claude.ai/api/organizations/${org}/chat_conversations?limit=200`, { credentials: 'include' });
    if (!r.ok) throw new Error('chat list request failed (' + r.status + ')');
    const list = await r.json();
    const cutoff = Date.now() - KEEP_DAYS * 86400e3;
    let fetches = 0;
    for (const c of list) {
      if (Date.parse(c.updated_at) < cutoff) continue;
      if (known[c.uuid] && known[c.uuid].updated === c.updated_at) continue;
      if (fetches++ >= MAX_CHAT_FETCHES) break;
      const d = await (await fetch(`https://claude.ai/api/organizations/${org}/chat_conversations/${c.uuid}?tree=True&rendering_mode=messages`, { credentials: 'include' })).json();
      known[c.uuid] = { id: c.uuid, title: c.name || '(untitled chat)', project: (c.project && c.project.name) || null,
        model: c.model || null, created: Date.parse(c.created_at) / 1000, updated: c.updated_at, turns: chatTurns(d.chat_messages || []) };
    }
    for (const id of Object.keys(known)) if (Date.parse(known[id].updated) < cutoff) delete known[id];
    await chrome.storage.local.set({ chats: { at: Date.now() / 1000, convs: known } });
    await post('/api/chats', { at: Date.now() / 1000, chats: Object.values(known) });
  } catch (e) {
    report('chats', e);
  }
}

chrome.alarms.get('sync', a => { if (!a) chrome.alarms.create('sync', { periodInMinutes: 1 }); });
chrome.alarms.get('cowork', a => { if (!a) chrome.alarms.create('cowork', { periodInMinutes: 5 }); });
chrome.alarms.get('chats', a => { if (!a) chrome.alarms.create('chats', { periodInMinutes: 10 }); });
chrome.alarms.onAlarm.addListener(a => {
  if (a.name === 'sync') sync();
  if (a.name === 'cowork') syncCowork();
  if (a.name === 'chats') syncChats();
});
const all = () => { sync(); syncCowork(); syncChats(); };
chrome.runtime.onStartup.addListener(all);
chrome.runtime.onInstalled.addListener(all);
