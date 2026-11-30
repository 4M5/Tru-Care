'use strict';

/* TruCare frontend. Vanilla JS, no build step, no CDN dependencies. */

const S = {
  status: null,
  list: [],
  patients: [],
  search: '',
  sort: 'date-desc',
  filter: 'ALL',
  page: 'consult',
  openedFrom: null,
  current: null,
  view: 'start',
  recording: false,
  speaker: 'Doctor',
  startedAt: 0,
  audioPart: 0,
  audioChunks: [],       /* blobs collected during the current recording session */
  mediaRecorder: null,
  stream: null,
  recTimer: null,
  micPending: false,
  uploadChain: Promise.resolve(),
  lineChain: Promise.resolve(),
  lineTimer: null,
  recordPromise: null,
  busy: false,
  refreshTimer: null,
  toastTimer: null,
};

const ESCAPE_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

function esc(value) {
  return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, (ch) => ESCAPE_MAP[ch]);
}

function shortHash(hash) {
  if (!hash) return '—';
  return `${hash.slice(0, 10)}…${hash.slice(-6)}`;
}

function fmtShort(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' });
}

function fmtDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('en-IN', {
    day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

/* Times shown on the seal and signed screens are Indian Standard Time. */
function fmtIst(iso, withSeconds) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const options = {
    day: '2-digit', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Kolkata',
  };
  if (withSeconds) options.second = '2-digit';
  return `${d.toLocaleString('en-GB', options)} IST`;
}

function hashLabel(value) {
  return value ? shortHash(value) : 'Not available';
}

function historyCard() {
  const data = S.current;
  if (!data) return '';
  const items = data.history || [];
  if (!items.length) return '';
  const rows = items.map((h) => {
    const when = fmtIst(h.ended_at || h.started_at);
    const summary = h.summary || '';
    const text = summary
      ? `${summary.slice(0, 140)}${summary.length > 140 ? '…' : ''}`
      : 'No summary saved for this visit.';
    return `
      <li class="history-item">
        <div>
          <div class="history-when">${esc(when)}</div>
          <div class="history-meta">${badge(h.status)}<span>${esc(text)}</span></div>
        </div>
        <button type="button" class="btn btn-ghost btn-sm" data-open="${esc(h.id)}">Open visit</button>
      </li>`;
  }).join('');
  return `
    <section class="card history-card">
      <div class="card-head">
        <h3>Previous visits · ${esc(data.consult.patient)}${data.consult.file_no ? ` · File ${esc(data.consult.file_no)}` : ''}</h3>
        <span class="count">${items.length}</span>
      </div>
      <ul class="history-list">${rows}</ul>
    </section>`;
}

function toast(message, kind) {
  const box = document.getElementById('toast');
  if (!box) return;
  box.textContent = message;
  box.className = `toast${kind ? ` toast-${kind}` : ''}`;
  box.hidden = false;
  clearTimeout(S.toastTimer);
  S.toastTimer = setTimeout(() => { box.hidden = true; }, 7000);
}

async function api(path, { method = 'GET', body, headers = {} } = {}) {
  const init = { method, headers: { ...headers } };
  if (body !== undefined) {
    if (body instanceof FormData || body instanceof Blob) {
      init.body = body;
    } else {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    throw new Error('Could not reach the server. Check that it is running, then try again.');
  }
  if (!res.ok) {
    let detail = `Something went wrong (HTTP ${res.status}). Please try again.`;
    try {
      const data = await res.json();
      if (data && data.detail) detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
    } catch (err) { /* non-JSON error */ }
    throw new Error(detail);
  }
  if (res.status === 204) return null;
  const type = res.headers.get('content-type') || '';
  return type.includes('application/json') ? res.json() : res.text();
}

/* ------------------------------------------------------------------ badges */

function badge(status) {
  const map = {
    NOT_STARTED: ['idle', 'Not started'],
    RECORDING: ['rec', 'Recording'],
    IN_REVIEW: ['review', 'In review'],
    SIGNED: ['signed', 'Signed'],
  };
  const entry = map[status] || ['review', status || 'Unknown'];
  const dot = entry[0] === 'rec' ? '<span class="dot" aria-hidden="true"></span>' : '';
  return `<span class="badge badge-${entry[0]}">${dot}${esc(entry[1])}</span>`;
}

function chainPill(chain) {
  if (!chain) return '';
  return chain.intact
    ? '<span class="pill pill-ok">Transcript chain: intact</span>'
    : `<span class="pill pill-bad">Transcript chain: BROKEN at segment ${esc(chain.broken_at)}</span>`;
}

/* ------------------------------------------------------------- pages & lists */

const DOCTOR = 'Dr. Isaac';

const PAGES = [
  ['consult', 'Consult'],
  ['patients', 'Patients'],
];

const PATIENT_TABS = [
  ['ALL', 'All'],
  ['IN_REVIEW', 'In review'],
  ['SIGNED', 'Signed'],
];

const SORT_OPTIONS = [
  ['date-desc', 'Newest first'],
  ['date-asc', 'Oldest first'],
  ['name-asc', 'Name A–Z'],
  ['name-desc', 'Name Z–A'],
];

function consultMatches(c) {
  if (S.filter !== 'ALL' && c.status !== S.filter) return false;
  const query = S.search.trim().toLowerCase();
  if (!query) return true;
  return String(c.patient).toLowerCase().includes(query)
    || String(c.file_no || '').toLowerCase().includes(query);
}

function consultSorter(a, b) {
  if (S.sort === 'name-asc' || S.sort === 'name-desc') {
    const order = String(a.patient).localeCompare(String(b.patient), undefined, { sensitivity: 'base' });
    return S.sort === 'name-asc' ? order : -order;
  }
  const at = new Date(a.started_at).getTime() || 0;
  const bt = new Date(b.started_at).getTime() || 0;
  return S.sort === 'date-asc' ? at - bt : bt - at;
}

function initial(patient) {
  const letter = String(patient || '?').trim().charAt(0);
  return (letter || '?').toUpperCase();
}

function countText() {
  const query = S.search.trim();
  const shown = S.list.filter(consultMatches).length;
  if (!S.list.length) return '';
  const filterLabel = S.filter === 'ALL' ? '' : ` · ${(PATIENT_TABS.find(([value]) => value === S.filter) || ['', ''])[1].toLowerCase()}`;
  return `${shown} of ${S.list.length} patient${S.list.length === 1 ? '' : 's'}`
    + (query ? ` matching “${query}”` : '') + filterLabel;
}

function consultRow(c, activeId) {
  return `
    <li>
      <button type="button" class="consult-item${c.id === activeId ? ' active' : ''}" data-open="${esc(c.id)}">
        <span class="ci-avatar" aria-hidden="true">${esc(initial(c.patient))}</span>
        <span class="ci-body">
          <span class="ci-patient">${esc(c.patient)}</span>
          <span class="ci-meta">${c.file_no ? `File ${esc(c.file_no)} · ` : ''}${esc(c.doctor)} · ${esc(c.lang)}</span>
        </span>
        ${badge(c.status)}
        <span class="ci-date">${esc(fmtShort(c.started_at))}</span>
        <span class="ci-chev" aria-hidden="true">›</span>
      </button>
    </li>`;
}

function consultListHtml() {
  const items = S.list.filter(consultMatches).sort(consultSorter);
  if (!S.list.length) {
    return '<li class="empty-small">No patients yet. Start a consultation and it will appear here with its status.</li>';
  }
  if (!items.length) {
    return '<li class="empty-small">No patient matches this view. '
      + '<button type="button" class="link-btn" data-action="clear-filters">Clear search and filter</button></li>';
  }
  const activeId = S.current ? S.current.consult.id : null;
  return items.map((c) => consultRow(c, activeId)).join('');
}

function patientTabsHtml() {
  return PATIENT_TABS.map(([value, label]) => {
    const count = value === 'ALL' ? S.list.length : S.list.filter((c) => c.status === value).length;
    return `<button type="button" class="tab${S.filter === value ? ' active' : ''}" data-filter="${value}">`
      + `${esc(label)}<span class="tab-count">${count}</span></button>`;
  }).join('');
}

/* Records that still need the doctor: being recorded, or ended and waiting to
   be reviewed and signed. Signed records are history. */
function isPending(c) {
  return c.status === 'RECORDING' || c.status === 'IN_REVIEW';
}

function pendingHtml() {
  return S.list.filter(isPending).sort(consultSorter).map((c) => consultRow(c, null)).join('');
}

function renderNav() {
  const nav = document.getElementById('top-nav');
  if (!nav) return;
  if (S.view !== 'start') {
    nav.hidden = true;
    nav.innerHTML = '';
    return;
  }
  nav.hidden = false;
  nav.innerHTML = PAGES.map(([value, label]) =>
    `<button type="button" class="tab${S.page === value ? ' active' : ''}" data-page="${value}">${esc(label)}</button>`).join('');
}

function renderList() {
  renderNav();
  const tabs = document.getElementById('patient-tabs');
  if (tabs) tabs.innerHTML = patientTabsHtml();
  const list = document.getElementById('consult-list');
  if (list) list.innerHTML = consultListHtml();
  const count = document.getElementById('consult-count');
  if (count) count.textContent = countText();
  const pendingList = document.getElementById('pending-list');
  if (pendingList) pendingList.innerHTML = pendingHtml();
  const pendingCount = document.getElementById('pending-count');
  if (pendingCount) pendingCount.textContent = String(S.list.filter(isPending).length);
  const pendingSection = document.getElementById('pending-section');
  if (pendingSection) pendingSection.hidden = !S.list.filter(isPending).length;
}

/* ------------------------------------------------------------------ contents */

function notesBySeq(notes) {
  const map = {};
  (notes || []).forEach((n) => {
    if (n.seq === null || n.seq === undefined) return;
    (map[n.seq] = map[n.seq] || []).push(n);
  });
  return map;
}

function segmentHtml(seg, notes, mode) {
  const reviewed = seg.reviewed_text;
  if (mode === 'live') {
    /* While the visit is happening only who spoke and what was said matter.
       Seq numbers, hashes and confidence belong to the locked record. */
    return `
      <li class="seg">
        <div class="seg-top">
          <span class="seg-speaker">${esc(seg.speaker)}</span>
          <span class="seg-time">${Number(seg.t).toFixed(1)}s</span>
        </div>
        <p class="seg-text">${esc(reviewed || seg.text)}</p>
      </li>`;
  }
  let textHtml;
  if (mode === 'review' && reviewed) {
    textHtml = `<div class="seg-text seg-raw-review">${esc(seg.text)}</div>
      <div class="seg-text seg-reviewed">${esc(reviewed)}</div>`;
  } else {
    textHtml = `<div class="seg-text">${esc(reviewed || seg.text)}</div>`;
  }

  const noteList = notes.map((n) => `
    <div class="seg-note">
      <div><span class="note-tag">Why</span> ${esc(n.note)}</div>
      ${n.correction ? `<div class="note-fix"><span class="note-tag">Correction</span> ${esc(n.correction)}</div>` : ''}
      <div class="note-meta">${esc(fmtDate(n.created_at))} · correction note</div>
    </div>`).join('');

  const noteForm = mode === 'review' ? `
    <details class="note-details">
      <summary>${notes.length ? 'Add another correction' : 'Add correction'}</summary>
      <form class="note-form" data-form="note" data-seq="${seg.seq}">
        <label class="note-label" for="fix-${seg.seq}">Correction word / text (what was actually said)</label>
        <textarea id="fix-${seg.seq}" name="correction" rows="2" maxlength="4000" required></textarea>
        <label class="note-label" for="note-${seg.seq}">Reason (why transcription was wrong)</label>
        <textarea id="note-${seg.seq}" name="note" rows="2" maxlength="2000" required></textarea>
        <div class="row-right"><button class="btn btn-secondary btn-sm" type="submit">Save correction</button></div>
      </form>
    </details>` : '';

  const conf = seg.confidence !== null && seg.confidence !== undefined
    ? ` · confidence ${(Number(seg.confidence) * 100).toFixed(0)}%` : '';

  return `
    <li class="seg">
      <div class="seg-top">
        <span class="seg-seq">#${esc(seg.seq)}</span>
        <span class="seg-speaker">${esc(seg.speaker)}</span>
        <span class="seg-time">${Number(seg.t).toFixed(1)}s</span>
        <span class="hash-chip" title="Segment hash: ${esc(seg.hash)}">${esc(shortHash(seg.hash))}</span>
        <span class="muted">${esc(seg.lang)}${esc(conf)}</span>
      </div>
      ${textHtml}
      ${noteList ? `<div class="seg-notes">${noteList}</div>` : ''}
      <div class="seg-actions">${noteForm}</div>
    </li>`;
}

function transcriptRows(data, mode) {
  if (!data.segments.length) {
    return mode === 'live'
      ? '<li class="empty-state">Nothing transcribed yet.</li>'
      : '<li class="empty-state">No transcript lines were captured.</li>';
  }
  const grouped = notesBySeq(data.notes);
  return data.segments.map((seg) => segmentHtml(seg, grouped[seg.seq] || [], mode)).join('');
}

function providerLine() {
  return '<span class="tag">Transcription</span>Wispr Flow dictation or typed entry';
}

function audioPlayersHtml(c, preload) {
  const parts = Array.isArray(c.audio_parts) && c.audio_parts.length
    ? c.audio_parts
    : (c.has_audio ? [{ part: 1, url: `/api/consultations/${esc(c.id)}/audio` }] : []);
  if (!parts.length) return '<p class="muted">No audio was captured for this consultation.</p>';
  return parts.map((p) => {
    const label = parts.length > 1 ? `<div class="muted small">Recording part ${esc(p.part)}</div>` : '';
    return `${label}<audio controls preload="${preload}" src="${esc(p.url)}"></audio>`;
  }).join('');
}

function auditWhen(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return esc(iso);
  const date = d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' });
  const time = d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' });
  return `${esc(date)}<span class="audit-time">${esc(time)}</span>`;
}

function auditTable(rows) {
  if (!rows.length) return '<p class="muted">No audit events yet.</p>';
  return `
    <div class="audit-table-wrap">
      <table class="audit">
        <thead><tr><th scope="col">When</th><th scope="col">Event</th><th scope="col">Field</th><th scope="col">From</th><th scope="col">To</th></tr></thead>
        <tbody>${rows.map((a) => `
          <tr>
            <td class="when">${auditWhen(a.ts)}</td>
            <td>${esc(a.what)}</td>
            <td>${esc(a.field || '')}</td>
            <td class="mono">${esc((a.old || '').slice(0, 180))}</td>
            <td class="mono">${esc((a.new || '').slice(0, 180))}</td>
          </tr>`).join('')}
        </tbody>
      </table>
    </div>`;
}

function summaryFields(data) {
  return data.field_order.map((name) => {
    const entry = data.final_summary[name] || { value: '', evidence: [] };
    const evidence = entry.evidence || [];
    const evidenceHtml = evidence.length
      ? `<span>Evidence</span>${evidence.map((n) => `<span class="chip">segment ${esc(n)}</span>`).join('')}`
      : '<span class="muted">No supporting segment linked</span>';
    return `
      <div class="field">
        <label class="field-label" for="sum-${esc(name)}">${esc(data.field_labels[name] || name)}</label>
        <textarea id="sum-${esc(name)}" name="${esc(name)}" rows="7" maxlength="8000">${esc(entry.value)}</textarea>
        <div class="evidence">${evidenceHtml}</div>
      </div>`;
  }).join('');
}

function draftPanel(data) {
  const draft = data.draft;
  if (!draft) return '';
  const fields = draft.fields || {};
  const rows = data.field_order.map((name) => {
    const entry = fields[name] || {};
    const evidence = entry.evidence || [];
    return `
      <div class="draft-field">
        <div class="df-label">${esc(data.field_labels[name] || name)}</div>
        <div>${entry.value ? esc(entry.value) : '<span class="muted">Not captured</span>'}</div>
        ${evidence.length ? `<div class="evidence">${evidence.map((n) => `<span class="chip">segment ${esc(n)}</span>`).join('')}</div>` : ''}
      </div>`;
  }).join('');
  return `
    <details class="draft">
      <summary>Draft summary — stored separately from the final summary</summary>
      ${draft.note ? `<p class="notice notice-amber">${esc(draft.note)}</p>` : ''}
      <p class="muted small">Draft generated ${esc(fmtDate(draft.generated_at))}. Edit the fields above to make it the final summary — the draft is kept as-is.</p>
      ${rows}
    </details>`;
}

/* ------------------------------------------------------------------ screens */

/* Consult tab: starting a consultation is the primary action of the app, so
   it owns the page. Records still waiting on the doctor sit underneath. */
function consultView() {
  const pending = S.list.filter(isPending).length;
  return `
    <section class="view">
      <header class="page-head">
        <div>
          <p class="greeting">Hi <strong>${esc(DOCTOR)}</strong></p>
          <h1>Consultations</h1>
        </div>
      </header>

      <div class="consult-hero">
        <div class="hero-main">
          <h2>New consultation</h2>
          <form id="start-form" class="hero-form" novalidate>
            <input type="hidden" name="patient_id" id="start-patient-id" value="">
            <label class="field-label" for="file-no">File number</label>
            <input id="file-no" name="file_no" type="text" maxlength="40" autocomplete="off">
            <label class="field-label" for="patient" style="margin-top:12px">Patient name</label>
            <div class="hero-row">
              <input id="patient" name="patient" type="text" maxlength="120" autocomplete="off" required>
              <button id="start-submit" class="btn btn-primary" type="submit">Start consultation</button>
            </div>
          </form>
        </div>
      </div>

      <section class="pending" id="pending-section"${pending ? '' : ' hidden'}>
        <div class="section-head">
          <h2>Waiting for you <span class="count" id="pending-count">${pending}</span></h2>
          <button type="button" class="link-btn" data-page="patients">Open Patients</button>
        </div>
        <ul id="pending-list" class="consult-list pending-list">${pendingHtml()}</ul>
      </section>
    </section>`;
}

/* Patients tab: every record, newest first, with name search, name/date sort
   and the three status tabs. */
function patientsView() {
  const sortOptions = SORT_OPTIONS.map(([value, label]) =>
    `<option value="${value}"${S.sort === value ? ' selected' : ''}>${esc(label)}</option>`).join('');
  return `
    <section class="view">
      <header class="page-head">
        <div>
          <p class="greeting">Hi <strong>${esc(DOCTOR)}</strong></p>
          <h1>Patients</h1>
        </div>
        <button type="button" class="btn btn-primary" data-action="focus-new">
          <span aria-hidden="true">+</span> New consultation
        </button>
      </header>

      <div class="workspace">
        <div class="list-pane">
          <div class="list-tools">
            <div id="patient-tabs" class="tabs inline" role="group" aria-label="Filter patients by status">${patientTabsHtml()}</div>
            <label class="sr-only" for="consult-sort">Sort patients</label>
            <select id="consult-sort">${sortOptions}</select>
          </div>

          <label class="sr-only" for="patient-search">Search patients by name</label>
          <input id="patient-search" class="patient-search" type="search" value="${esc(S.search)}" placeholder="Search patient name…" autocomplete="off" spellcheck="false">

          <ul id="consult-list" class="consult-list">${consultListHtml()}</ul>
          <p id="consult-count" class="list-count" role="status">${esc(countText())}</p>
        </div>
      </div>
    </section>`;
}

function liveView() {
  const data = S.current;
  const c = data.consult;
  return `
    <section class="view">
      <header class="view-head row-between">
        <div>
          <p class="eyebrow">Live consultation</p>
          <h2>${esc(c.patient)}</h2>
          <p class="head-meta">${c.file_no ? `File ${esc(c.file_no)} · ` : ''}${esc(c.doctor)} · ${esc(c.lang)} · started ${esc(fmtDate(c.started_at))}</p>
        </div>
        <div class="head-badges">
          <span id="live-badge">${badge(c.status)}</span>
          <button type="button" class="btn btn-ghost btn-sm" data-action="exit">Exit</button>
        </div>
      </header>

      <div class="grid-live">
        <div>
          <section class="card" aria-labelledby="capture-title">
            <h3 id="capture-title">Capture</h3>
            <div class="rec-row">
              <button type="button" id="rec-toggle" class="rec-btn" aria-pressed="${S.recording}" aria-label="${S.recording ? 'Stop recording' : 'Start recording'}" data-action="toggle-recording">
                ${S.recording ? '<span class="rec-square" aria-hidden="true"></span>' : '<span class="rec-dot" aria-hidden="true"></span>'}
              </button>
              <div class="rec-meta">
                <strong id="rec-state">Not recording</strong>
                <p id="rec-hint">Ready to record audio.</p>
                <span class="rec-elapsed" id="rec-elapsed">00:00</span>
              </div>
            </div>

            <div id="mic-error" class="notice notice-red" role="alert" hidden></div>

            <div class="provider-line" id="provider-line">${providerLine()}</div>

            <div class="form-actions">
              <button type="button" class="btn btn-danger" data-action="end">End and lock record</button>
            </div>
          </section>
        </div>

        <section class="card" aria-labelledby="transcript-title">
          <div class="card-head">
            <h3 id="transcript-title">Live transcript</h3>
            <span class="count" id="seg-count">${data.segments.length} line${data.segments.length === 1 ? '' : 's'}</span>
          </div>
          <ol id="transcript" class="transcript transcript-live" aria-live="polite">${transcriptRows(data, 'live')}</ol>

          <form id="line-form" class="line-form" autocomplete="off">
            <label class="field-label" for="line-text">Wispr Flow dictation</label>
            <textarea id="line-text" name="text" rows="2" maxlength="4000" placeholder="Listening for Wispr Flow dictation…" required></textarea>
          </form>
        </section>
      </div>
    </section>`;
}

function reviewView() {
  const data = S.current;
  const c = data.consult;
  return `
    <section class="view">
      <header class="view-head row-between">
        <div>
          <p class="eyebrow">Review</p>
          <h2>${esc(c.patient)}</h2>
          <p class="head-meta">${c.file_no ? `File ${esc(c.file_no)} · ` : ''}${esc(c.doctor)} · ${esc(c.lang)} · ended ${esc(fmtDate(c.ended_at))}</p>
        </div>
        <div class="head-badges">
          ${badge(c.status)}${chainPill(data.chain)}
          <button type="button" class="btn btn-ghost btn-sm" data-action="exit">Exit</button>
        </div>
      </header>

      <div class="locked-banner">
        <span class="lock" aria-hidden="true">🔒</span>
        <div>
          <strong>Raw transcript locked.</strong>
        </div>
      </div>

      <div class="review-grid">
        <div class="stack">
          ${historyCard()}
          <section class="card">
            <h3>Audio and integrity</h3>
            ${audioPlayersHtml(c, 'metadata')}
            <dl class="kv" style="margin-top:12px">
              <dt>Audio SHA-256</dt><dd class="mono">${esc(c.audio_sha || '—')}</dd>
              <dt>Raw audio size</dt><dd>${Number(c.audio_bytes || 0).toLocaleString()} bytes</dd>
            </dl>
          </section>

          <section class="card" aria-labelledby="locked-transcript-title">
            <div class="card-head">
              <h3 id="locked-transcript-title">Locked transcript</h3>
              <span class="pill pill-ok">Locked</span>
            </div>
            <ol class="transcript" style="max-height:none">${transcriptRows(data, 'review')}</ol>
          </section>

          <section class="card">
            <h3>Audit trail</h3>
            ${auditTable(data.audit)}
          </section>

        </div>

        <div class="stack">
          <section class="card" aria-labelledby="summary-title">
            <div class="card-head">
              <div>
                <p class="eyebrow">Step 1</p>
                <h3 id="summary-title">Final summary</h3>
              </div>
              ${data.draft && data.draft.provider === 'gemini'
                ? `<span class="pill">AI draft · ${esc(data.draft.model || 'Gemini')}</span>`
                : '<span class="pill">Local draft</span>'}
            </div>
            ${data.draft && data.draft.note ? `<p class="notice notice-amber">${esc(data.draft.note)}</p>` : ''}
            <p class="muted small" style="margin-bottom:10px">
              <strong>AI &amp; Summary Disclaimer:</strong> ${data.draft && data.draft.provider === 'gemini'
                ? 'This draft was generated using Google Gemini AI from the consultation transcript. AI summaries are assistive only and may misinterpret speech, doses, or clinical context — always verify against the audio and transcript before saving or sealing.'
                : 'Summaries are assistive drafts only and may be incomplete or inaccurate — always verify against the recorded audio and transcript before saving or sealing.'}
            </p>
            <form id="summary-form">
              ${summaryFields(data)}
              <div class="form-actions">
                <button class="btn btn-primary" type="submit">Save summary</button>
              </div>
            </form>
            ${draftPanel(data)}
          </section>

        </div>
      </div>

      <section class="card">
        <div class="card-head">
          <div>
            <p class="eyebrow">Step 2</p>
            <h3>Seal and sign</h3>
          </div>
          <span class="pill">Final step</span>
        </div>
        <div class="form-actions">
          <button class="btn btn-primary" type="button" data-action="go-sign">Review, seal &amp; sign</button>
        </div>
      </section>
    </section>`;
}

/* The attestation screen: everything the doctor is about to seal, the
   declaration, and the signing options in one place. */
function signView() {
  const data = S.current;
  const c = data.consult;
  const hashes = c.hashes || {};
  const regNo = localStorage.getItem('trucare.regNo') || '';
  const hashRow = (label, value) => `
              <dt>${label}</dt>
              <dd class="mono sealed-hash${value ? '' : ' missing'}"${value ? ` title="${esc(value)}"` : ''}>${esc(hashLabel(value))}</dd>`;
  return `
    <section class="view">
      <header class="view-head row-between">
        <div>
          <p class="eyebrow">Seal &amp; sign</p>
          <h2>Review, Seal &amp; Digitally Sign Consultation Record</h2>
          <p class="head-meta">${esc(c.patient)}${c.file_no ? ` · File ${esc(c.file_no)}` : ''} · ${esc(c.doctor)} · ${esc(c.lang)}</p>
        </div>
        <div class="head-badges">
          ${badge(c.status)}${chainPill(data.chain)}
        </div>
      </header>

      <p class="page-sub">The consultation audio, transcript, and clinical summary have been locked and cryptographically hashed (SHA-256) for insurance verification.</p>

      <form id="sign-form" class="seal-grid" novalidate>
        <section class="card">
          <h3>Record details</h3>
          <dl class="kv">
            <dt>Patient name</dt><dd>${esc(c.patient)}</dd>
            <dt>Consultation date &amp; time</dt><dd>${esc(fmtIst(c.ended_at))}</dd>
          </dl>
          <div class="sealed">
            <div class="eyebrow">Sealed artifacts</div>
            <dl class="kv">
              ${hashRow('Audio', hashes.audio_sha)}
              ${hashRow('Transcript', hashes.transcript_sha)}
              ${hashRow('Clinical summary', hashes.summary_sha)}
              ${hashRow('Master bundle', c.record_hash)}
            </dl>
          </div>
          <div class="field" style="margin-top:16px">
            <span class="field-label">Attesting doctor</span>
            <p class="signer-name">${esc(c.doctor)}</p>
            <label class="field-label" for="reg-no" style="margin-top:12px">Registration number (NMC / State Medical Council)</label>
            <input id="reg-no" name="reg_no" type="text" maxlength="40" autocomplete="off" required value="${esc(regNo)}">
          </div>
        </section>

        <section class="card">
          <h3>Doctor attestation</h3>
          <p class="attest-text">I confirm that I have reviewed the clinical summary above and certify that it accurately reflects the recorded consultation. I authorize sealing and digitally signing this record under the Information Technology Act, 2000. Once signed, this record becomes permanently read-only.</p>
          <label class="attest-check">
            <input id="attest-check" type="checkbox" required>
            <span>I confirm the attestation above.</span>
          </label>

          <div class="sign-options">
            <button class="btn btn-primary btn-block" type="submit">Sign and seal record</button>
            <button class="btn btn-ghost btn-block" type="button" data-action="back-review">Go back to review</button>
          </div>
        </section>
      </form>
    </section>`;
}

function signedView() {
  const data = S.current;
  const c = data.consult;
  const summaryRows = data.field_order.map((name) => {
    const entry = data.final_summary[name] || { value: '', evidence: [] };
    const evidence = entry.evidence || [];
    return `
      <div class="draft-field">
        <div class="df-label">${esc(data.field_labels[name] || name)}</div>
        <div>${entry.value ? esc(entry.value) : '<span class="muted">Not captured</span>'}</div>
        ${evidence.length ? `<div class="evidence">${evidence.map((n) => `<span class="chip">segment ${esc(n)}</span>`).join('')}</div>` : ''}
      </div>`;
  }).join('');

  return `
    <section class="view">
      <header class="view-head row-between">
        <div>
          <p class="eyebrow">Signed &amp; locked</p>
          <h2>Record Digitally Signed &amp; Permanently Locked</h2>
          <p class="head-meta">${esc(c.signer || c.doctor)} · ${esc(c.patient)}${c.file_no ? ` · File ${esc(c.file_no)}` : ''} · signed ${esc(fmtIst(c.signed_at, true))}</p>
        </div>
        <div class="head-badges">
          ${badge(c.status)}${chainPill(data.chain)}
          <button type="button" class="btn btn-ghost btn-sm" data-action="exit">Exit</button>
        </div>
      </header>

      <p class="page-sub">This consultation record and its audio recording are now cryptographically sealed for insurance audit. Any alteration to the files will invalidate the signature.</p>

      <section class="card sealed-card">
        <dl class="kv">
          <dt>Signed by</dt><dd><strong>${esc(c.signer || '—')}</strong> (Reg. No: ${esc(c.reg_no || '—')})</dd>
          <dt>Patient</dt><dd>${esc(c.patient)}${c.file_no ? ` · File ${esc(c.file_no)}` : ''}</dd>
          <dt>Signature method</dt><dd>Attestation + typed name and registration number (no drawn signature), sealed into the record</dd>
          <dt>Timestamp</dt><dd>${esc(fmtIst(c.signed_at, true))}</dd>
          <dt>Master bundle hash (SHA-256)</dt><dd class="mono"${c.record_hash ? ` title="${esc(c.record_hash)}"` : ''}>${esc(hashLabel(c.record_hash))}</dd>
          <dt>Record status</dt><dd>Locked &amp; tamper-evident (read-only)</dd>
        </dl>
        <div class="form-actions">
          <a class="btn btn-primary" href="/api/consultations/${esc(c.id)}/bundle" download>Download Insurance Verification Bundle</a>
          <button type="button" class="btn btn-ghost" data-action="exit">Done</button>
        </div>
      </section>

      <div class="review-grid">
        <div class="stack">
          ${historyCard()}
          <section class="card">
            <div class="card-head"><h3>Seal</h3><span class="pill pill-ok">Verified signature</span></div>
            <div class="seal-box">
              <div class="eyebrow">Seal (SHA-256)</div>
              <code>${esc(c.seal)}</code>
            </div>
            <div class="sig">
              <div>
                <div class="eyebrow">Signed by</div>
                <strong>${esc(c.signer)}</strong>
                <div class="muted small">${esc(fmtDate(c.signed_at))}</div>
              </div>
            </div>
            <div class="form-actions">
              <a class="btn btn-primary" href="/api/consultations/${esc(c.id)}/report" target="_blank" rel="noopener">Open printable report</a>
              ${(Array.isArray(c.audio_parts) && c.audio_parts.length > 1)
                ? c.audio_parts.map((p) => `<a class="btn btn-ghost" href="${esc(p.url)}" download>Download audio (part ${esc(p.part)})</a>`).join('')
                : `<a class="btn btn-ghost" href="/api/consultations/${esc(c.id)}/audio" download>Download raw audio</a>`}
            </div>
          </section>

          <section class="card">
            <h3>Final summary</h3>
            <div class="fields">${summaryRows}</div>
          </section>

          <section class="card">
            <div class="card-head"><h3>Locked transcript</h3><span class="pill pill-ok">Locked</span></div>
            <ol class="transcript" style="max-height:none">${transcriptRows(data, 'signed')}</ol>
          </section>
        </div>

        <div class="stack">
          <section class="card">
            <h3>Integrity</h3>
            <dl class="kv">
              <dt>Chain status</dt><dd>${data.chain.intact ? 'Intact — every segment hash matches' : `BROKEN at segment ${esc(data.chain.broken_at)}`}</dd>
              <dt>Last segment hash</dt><dd class="mono">${esc(data.segments.length ? data.segments[data.segments.length - 1].hash : '—')}</dd>
              <dt>Audio SHA-256</dt><dd class="mono">${esc((c.hashes && c.hashes.audio_sha) || c.audio_sha || '—')}</dd>
              <dt>Transcript SHA-256</dt><dd class="mono">${esc((c.hashes && c.hashes.transcript_sha) || '—')}</dd>
              <dt>Summary SHA-256</dt><dd class="mono">${esc((c.hashes && c.hashes.summary_sha) || '—')}</dd>
              <dt>Record hash (the three combined)</dt><dd class="mono">${esc(c.record_hash || '—')}</dd>
              <dt>Record hash check</dt><dd>${c.record_hash_stored ? (c.record_hash_ok ? 'Matches the signed value' : 'DOES NOT MATCH the signed value') : 'Not stored on this record'}</dd>
              <dt>Raw audio</dt><dd>${Number(c.audio_bytes || 0).toLocaleString()} bytes retained</dd>
            </dl>
            ${audioPlayersHtml(c, 'none')}
          </section>

          <section class="card">
            <h3>Audit trail</h3>
            ${auditTable(data.audit)}
          </section>
        </div>
      </div>
    </section>`;
}

/* ------------------------------------------------------------------ render */

function renderView() {
  const main = document.getElementById('main');
  if (!main) return;
  renderNav();
  if (S.view === 'live' && S.current) main.innerHTML = liveView();
  else if (S.view === 'review' && S.current) main.innerHTML = reviewView();
  else if (S.view === 'sign' && S.current) main.innerHTML = signView();
  else if (S.view === 'signed' && S.current) main.innerHTML = signedView();
  else main.innerHTML = S.page === 'patients' ? patientsView() : consultView();

  if (S.view === 'live') {
    updateRecorderUi();
    const transcript = document.getElementById('transcript');
    if (transcript) transcript.scrollTop = transcript.scrollHeight;
  }
  window.scrollTo({ top: 0 });
  if (S.view === 'live') {
    focusLineBox();
  }
}

function updateRecorderUi() {
  const btn = document.getElementById('rec-toggle');
  if (!btn) return;
  btn.classList.toggle('recording', S.recording);
  btn.setAttribute('aria-pressed', String(S.recording));
  btn.setAttribute('aria-label', S.recording ? 'Stop recording' : 'Start recording');
  btn.innerHTML = S.recording
    ? '<span class="rec-square" aria-hidden="true"></span>'
    : '<span class="rec-dot" aria-hidden="true"></span>';

  const state = document.getElementById('rec-state');
  if (state) state.textContent = S.recording ? 'Recording — audio is being stored' : 'Not recording';
  const hint = document.getElementById('rec-hint');
  if (hint) {
    hint.textContent = S.recording
      ? 'Recording audio · ready for Wispr Flow dictation'
      : 'Ready to record audio.';
  }
}

function showMicError(message) {
  const box = document.getElementById('mic-error');
  if (!box) return;
  box.textContent = message;
  box.hidden = false;
}

function hideMicError() {
  const box = document.getElementById('mic-error');
  if (box) box.hidden = true;
}

/* ------------------------------------------------------------------ data load */

async function loadList() {
  try {
    const [list, patients] = await Promise.all([api('/api/consultations'), api('/api/patients')]);
    S.list = list.consultations || [];
    S.patients = patients.patients || [];
  } catch (err) {
    S.list = [];
    S.patients = S.patients || [];
  }
  renderList();
}

async function openConsult(id) {
  if (S.recording) {
    toast('Stop the recording before leaving this consultation.', 'error');
    return;
  }
  try {
    const data = await api(`/api/consultations/${id}`);
    S.current = data;
    S.openedFrom = S.page;
    S.view = { RECORDING: 'live', IN_REVIEW: 'review', SIGNED: 'signed' }[data.consult.status] || 'review';
    S.speaker = 'Doctor';
    S.audioPart = 0;
    renderList();
    renderView();
  } catch (err) {
    toast(err.message, 'error');
  }
}

/* Leaving a live visit closes its capture session. A record left in RECORDING
   would otherwise keep showing "Recording" in the waiting list long after the
   visit stopped, and could never be signed. So exiting stops the recorder and
   ends the visit into review; if the server refuses (no transcript line yet),
   the doctor stays here with the reason instead of leaving a stuck record. */
/* Appending to a patient's history: open a fresh consultation already linked
   to that patient identity, so the visit joins their earlier ones. */
function startFollowUp(patientId, patientName, fileNo) {
  S.current = null;
  S.view = 'start';
  S.page = 'consult';
  S.openedFrom = null;
  renderView();
  const fileInput = document.getElementById('file-no');
  const pinnedInput = document.getElementById('start-patient-id');
  const input = document.getElementById('patient');
  if (pinnedInput) pinnedInput.value = patientId || '';
  if (fileInput) fileInput.value = fileNo || '';
  if (input) {
    input.value = patientName;
    input.readOnly = !!patientId;
    input.focus();
    input.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }
}

function matchPatientByFileNo(value) {
  const key = String(value || '').trim().toLowerCase();
  if (!key) return null;
  return (S.patients || []).find((p) => String(p.file_no || '').trim().toLowerCase() === key) || null;
}

async function exitConsultation() {
  if (!S.current || S.busy) return;
  const id = S.current.consult.id;
  if (id && S.current.consult.status === 'RECORDING') {
    const close = window.confirm('Close this visit and move it to review? Recording stops and you sign it from there. Audio already stored stays on the server.');
    if (!close) return;
    S.busy = true;
    try {
      if (S.recording) await stopRecording();
      /* Flush any pending dictation before closing the visit. */
      clearTimeout(S.lineTimer);
      await S.lineChain;
      await flushLineBox(true);
      await S.uploadChain;
      await api(`/api/consultations/${id}/end`, { method: 'POST' });
      toast('Visit closed. It is waiting under In review.', 'ok');
    } catch (err) {
      toast(err.message, 'error');
      return;
    } finally {
      S.busy = false;
    }
  } else if (S.recording) {
    const stop = window.confirm('Stop recording and leave this consultation?');
    if (!stop) return;
    await stopRecording();
  }
  S.current = null;
  S.view = 'start';
  S.page = S.openedFrom || 'consult';
  S.openedFrom = null;
  renderView();
  await loadList();
  document.getElementById('main').focus();
}

/* ------------------------------------------------------------------ create */

/* Starting the form only opens a session in the browser. The record itself is
   written to the server once the visit produces something — the first audio
   chunk, the first dictated line or the first typed line — so an empty
   consultation never lands in "Past consultations" labelled Recording. */
function draftConsult(patient, patientId, fileNo) {
  return {
    consult: {
      id: null,
      patient,
      patient_id: patientId || null,
      file_no: fileNo || null,
      doctor: DOCTOR,
      lang: 'English',
      status: 'NOT_STARTED',
      consent_at: '',
      started_at: new Date().toISOString(),
      ended_at: null,
      audio_sha: null,
      seal: null,
      signer: null,
      signed_at: null,
      signature_image: null,
      has_audio: false,
      audio_bytes: 0,
    },
    segments: [],
    notes: [],
    audit: [],
    chain: { intact: true, broken_at: null, reason: null },
    draft: null,
    summary: null,
    final_summary: {},
    field_order: [],
    field_labels: {},
  };
}

function startSession(form) {
  if (S.busy) return;
  const fd = new FormData(form);
  const fileNo = String(fd.get('file_no') || '').trim();
  const pinnedId = String(fd.get('patient_id') || '').trim();
  const matchedByFile = fileNo ? matchPatientByFileNo(fileNo) : null;
  const pinned = !fileNo && pinnedId ? (S.patients || []).find((p) => p.id === pinnedId) : null;
  const existing = matchedByFile || pinned;
  const patient = existing ? existing.name : String(fd.get('patient') || '').trim();
  if (!patient) {
    toast('Enter the patient name to start.', 'error');
    return;
  }
  S.current = draftConsult(
    patient,
    existing ? existing.id : null,
    existing ? fileNo || existing.file_no || null : fileNo || null,
  );
  S.view = 'live';
  S.speaker = 'Doctor';
  S.audioPart = 0;
  renderView();
}

/* Create the server record once, on first real content. Callers that arrive at
   the same time share one request, so a speech line and an audio chunk cannot
   create two consultations. */
async function ensureRecord() {
  const session = S.current;
  if (!session) throw new Error('Start a consultation first.');
  if (session.consult.id) return session.consult.id;
  if (S.recordPromise) return S.recordPromise;
  const body = {
    patient: session.consult.patient,
    patient_id: session.consult.patient_id || null,
    file_no: session.consult.file_no || null,
    doctor: session.consult.doctor,
    lang: session.consult.lang,
  };
  S.recordPromise = api('/api/consultations', { method: 'POST', body })
    .then(async (data) => {
      if (S.current === session) {
        session.consult = data.consult;
        session.chain = data.chain;
        const liveBadge = document.getElementById('live-badge');
        if (liveBadge) liveBadge.innerHTML = badge(data.consult.status);
        await loadList();
      }
      return data.consult.id;
    })
    .finally(() => { S.recordPromise = null; });
  return S.recordPromise;
}

/* ------------------------------------------------------------------ audio */

function micSupported() {
  return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
}

function pickMime() {
  if (!window.MediaRecorder || typeof MediaRecorder.isTypeSupported !== 'function') return '';
  const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4'];
  return candidates.find((type) => MediaRecorder.isTypeSupported(type)) || '';
}

function elapsedSeconds() {
  return S.recording && S.startedAt ? (Date.now() - S.startedAt) / 1000 : 0;
}

function tickElapsed() {
  const box = document.getElementById('rec-elapsed');
  if (!box) return;
  const total = Math.floor(elapsedSeconds());
  const mins = String(Math.floor(total / 60)).padStart(2, '0');
  const secs = String(total % 60).padStart(2, '0');
  box.textContent = `${mins}:${secs}`;
}

/* Open the mic, but never wait forever. A prompt that is never answered (or
   is answered after we gave up) must not leave the record button dead or the
   mic held open. */
function openMicrophone(timeoutMs = 20000) {
  const request = navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true },
  });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      request.then((stream) => stream.getTracks().forEach((track) => track.stop())).catch(() => {});
      const err = new Error('The microphone permission prompt did not answer.');
      err.name = 'MicPromptTimeout';
      reject(err);
    }, timeoutMs);
    request.then(
      (stream) => { clearTimeout(timer); resolve(stream); },
      (err) => { clearTimeout(timer); reject(err); },
    );
  });
}

async function startRecording() {
  if (!S.current || S.micPending) return;
  S.micPending = true;
  hideMicError();
  try {
    if (!micSupported()) {
      showMicError('This browser cannot capture microphone audio. Open this page in Chrome or Edge, allow the microphone, then press record.');
      return;
    }
    const stream = await openMicrophone();
    S.stream = stream;
    const mime = pickMime();
    const recorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
    S.mediaRecorder = recorder;
    S.startedAt = Date.now();
    const existingParts = Array.isArray(S.current.consult.audio_parts)
      ? S.current.consult.audio_parts.length
      : (S.current.consult.has_audio ? 1 : 0);
    S.audioPart = Math.max(S.audioPart, existingParts) + 1;
    S.audioChunks = [];   /* fresh buffer for this recording session */

    /* Collect every data chunk into memory. The complete, contiguous blob
       is uploaded as one request when recording stops — this avoids any
       issues with partial WebM headers being split across HTTP requests. */
    recorder.ondataavailable = (event) => {
      if (event.data && event.data.size > 0) S.audioChunks.push(event.data);
    };
    recorder.onerror = () => {
      showMicError('The recorder hit an error. Stop and start the recording again — audio already stored is safe.');
    };
    /* timeslice=5000 keeps the browser flushing data periodically so we
       don't lose everything if the tab crashes; real upload happens on stop. */
    recorder.start(5000);
    S.recording = true;
    clearInterval(S.recTimer);
    S.recTimer = setInterval(tickElapsed, 500);
    tickElapsed();
    updateRecorderUi();
    focusLineBox({ scroll: true });
    toast('Recording audio. Dictation box is focused for Wispr Flow.', 'ok');
  } catch (err) {
    const reason = err && err.name === 'NotAllowedError'
      ? `Microphone permission is blocked for ${location.origin}. Open the browser's site settings for this address, set Microphone to Allow, reload, then press record.`
      : err && err.name === 'MicPromptTimeout'
        ? 'No answer to the microphone prompt after 20 seconds, so recording was not started. Allow the mic for this site and try again.'
        : err && err.name === 'NotFoundError'
          ? 'No microphone was found.'
          : `The microphone could not start${err && err.message ? ` (${err.message})` : ''}.`;
    showMicError(reason);
  } finally {
    S.micPending = false;
  }
}

async function stopRecording() {
  const recorder = S.mediaRecorder;
  const part = S.audioPart;
  S.recording = false;
  clearInterval(S.recTimer);
  S.recTimer = null;

  /* Stop the MediaRecorder and wait for the final ondataavailable to fire
     before we assemble the complete blob. */
  if (recorder && recorder.state !== 'inactive') {
    await new Promise((resolve) => {
      try {
        recorder.onstop = () => resolve();
        recorder.stop();
      } catch (err) {
        resolve();
      }
    });
  }
  if (S.stream) {
    S.stream.getTracks().forEach((track) => track.stop());
  }
  S.stream = null;
  S.mediaRecorder = null;
  updateRecorderUi();
  focusLineBox();

  /* Upload the complete, contiguous recording as one blob. This guarantees
     the WebM EBML header and all cluster data are in the correct order,
     regardless of how many timeslice chunks were collected. */
  const chunks = S.audioChunks.slice();
  S.audioChunks = [];
  if (chunks.length > 0 && S.current) {
    const mime = chunks[0].type || 'audio/webm';
    const blob = new Blob(chunks, { type: mime });
    S.uploadChain = S.uploadChain.then(async () => {
      const id = await ensureRecord();
      await api(`/api/consultations/${id}/audio?part=${part}`, { method: 'POST', body: blob });
    }).catch((err) => {
      showMicError(`Audio could not be stored: ${err.message}`);
    });
  }

  try {
    await S.uploadChain;
  } catch (err) { /* already surfaced above */ }
  focusLineBox();
}

/* ------------------------------------------------------------------ live updates */

function scheduleTranscriptRefresh() {
  clearTimeout(S.refreshTimer);
  S.refreshTimer = setTimeout(refreshTranscript, 600);
}

async function refreshTranscript() {
  if (!S.current || !S.current.consult.id || S.view !== 'live') return;
  const list = document.getElementById('transcript');
  if (!list) return;
  const active = document.activeElement;
  if (active && list.contains(active) && (active.tagName === 'TEXTAREA' || active.tagName === 'INPUT')) return;
  try {
    const data = await api(`/api/consultations/${S.current.consult.id}`);
    if (!S.current || data.consult.id !== S.current.consult.id) return;
    S.current = data;
    if (data.consult.status !== 'RECORDING') {
      renderView();
      await loadList();
      return;
    }
    const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    list.innerHTML = transcriptRows(data, 'live');
    if (atBottom) list.scrollTop = list.scrollHeight;
    const count = document.getElementById('seg-count');
    if (count) count.textContent = `${data.segments.length} line${data.segments.length === 1 ? '' : 's'}`;
  } catch (err) { /* transient network failure; next refresh retries */ }
}

/* Flush whatever is in the dictation box to the server as a new segment.
   Called by the auto-submit idle timer (silent=true) or the Ctrl+Enter
   shortcut (silent=false).  Does nothing when the box is empty. */
async function flushLineBox(silent = false) {
  if (!S.current) return;
  const box = document.getElementById('line-text');
  const text = box ? box.value.trim() : '';
  if (!text) return;
  const body = { text, speaker: S.speaker, lang: S.current.consult.lang };
  if (S.recording) body.t = elapsedSeconds();
  try {
    const id = await ensureRecord();
    await api(`/api/consultations/${id}/segments`, { method: 'POST', body });
    if (box) { box.value = ''; box.style.height = ''; }
    await refreshTranscript();
    if (!silent) await loadList();
    focusLineBox();
  } catch (err) {
    if (!silent) toast(err.message, 'error');
  }
}

async function saveNote(form) {
  if (!S.current) return;
  const seq = Number(form.dataset.seq);
  const fd = new FormData(form);
  const note = String(fd.get('note') || '').trim();
  const correction = String(fd.get('correction') || '').trim();
  if (!correction) {
    toast('Enter the correction word (what was actually said) before saving.', 'error');
    return;
  }
  if (!note) {
    toast('Say why the transcription was wrong before saving.', 'error');
    return;
  }
  try {
    await api(`/api/consultations/${S.current.consult.id}/notes`, {
      method: 'POST',
      body: correction ? { note, seq, correction } : { note, seq },
    });
    toast('Correction note saved. The original line is unchanged.', 'ok');
    S.current = await api(`/api/consultations/${S.current.consult.id}`);
    if (S.view === 'live') await refreshTranscript();
    else renderView();
    await loadList();
  } catch (err) {
    toast(err.message, 'error');
  }
}

function summaryDirty(form) {
  if (!S.current || !(form instanceof HTMLFormElement)) return false;
  const fd = new FormData(form);
  return (S.current.field_order || []).some((name) => {
    const current = String(fd.get(name) || '').replace(/\s+/g, ' ').trim();
    const saved = String(((S.current.final_summary || {})[name] || {}).value || '').replace(/\s+/g, ' ').trim();
    return current !== saved;
  });
}

async function saveSummary(form, { silent = false } = {}) {
  if (!S.current) return false;
  const fd = new FormData(form);
  const body = {};
  S.current.field_order.forEach((name) => { body[name] = String(fd.get(name) || ''); });
  try {
    S.current = await api(`/api/consultations/${S.current.consult.id}/summary`, {
      method: 'PUT',
      body,
    });
    if (!silent) {
      renderView();
      toast('Summary saved and written to the audit trail.', 'ok');
    }
    return true;
  } catch (err) {
    toast(err.message, 'error');
    return false;
  }
}

async function endConsultation() {
  if (!S.current || S.busy) return;
  if (!window.confirm('End and lock this record? The raw transcript becomes read-only; you will review and sign next.')) {
    return;
  }
  S.busy = true;
  try {
    if (S.recording) await stopRecording();
    /* Flush any unsaved dictation text before locking the record. */
    clearTimeout(S.lineTimer);
    await S.lineChain;
    await flushLineBox(true);
    await S.uploadChain;
    const id = S.current.consult.id;
    if (!id) {
      toast('Nothing has been recorded yet, so there is no visit to end.', 'error');
      return;
    }
    await api(`/api/consultations/${id}/end`, { method: 'POST' });
    S.current = await api(`/api/consultations/${id}`);
    S.view = 'review';
    renderList();
    renderView();
    await loadList();
    toast('Record locked. Review the transcript, then sign.', 'ok');
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    S.busy = false;
  }
}

/* ------------------------------------------------------------------ signature */

async function signRecord() {
  if (!S.current || S.busy) return;
  const name = String(S.current.consult.doctor || '').trim();
  if (!name) {
    toast('This record has no doctor name, so it cannot be signed.', 'error');
    return;
  }
  const regInput = document.getElementById('reg-no');
  const regNo = (regInput && regInput.value ? regInput.value : '').trim();
  if (!regNo) {
    toast('Enter your medical council registration number before signing.', 'error');
    if (regInput) regInput.focus();
    return;
  }
  const attest = document.getElementById('attest-check');
  if (attest && !attest.checked) {
    toast('Tick the attestation before signing.', 'error');
    attest.focus();
    return;
  }
  localStorage.setItem('trucare.regNo', regNo);
  if (!window.confirm('Sign and freeze this record? The seal covers the summary, transcript hash, audio hash and your attestation.')) {
    return;
  }
  S.busy = true;
  try {
    S.current = await api(`/api/consultations/${S.current.consult.id}/sign`, {
      method: 'POST',
      body: { signer: name, doctor_reg_no: regNo },
    });
    S.view = 'signed';
    renderList();
    renderView();
    await loadList();
    toast('Record signed and sealed. It is now read-only.', 'ok');
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    S.busy = false;
  }
}

/* ------------------------------------------------------------------ events */

async function onMainClick(event) {
  const open = event.target.closest('[data-open]');
  if (open) {
    await openConsult(open.dataset.open);
    return;
  }
  const pageLink = event.target.closest('[data-page]');
  if (pageLink) {
    S.page = pageLink.dataset.page;
    renderView();
    return;
  }
  const filterTab = event.target.closest('[data-filter]');
  if (filterTab) {
    S.filter = filterTab.dataset.filter;
    renderList();
    return;
  }
  const trigger = event.target.closest('[data-action]');
  if (!trigger) return;
  const action = trigger.dataset.action;
  if (action === 'toggle-recording') {
    if (S.recording) await stopRecording();
    else await startRecording();
  } else if (action === 'end') {
    await endConsultation();
  } else if (action === 'exit') {
    await exitConsultation();
  } else if (action === 'focus-new') {
    if (S.page !== 'consult') {
      S.page = 'consult';
      renderView();
    }
    const input = document.getElementById('patient');
    if (input) {
      input.focus();
      input.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
  } else if (action === 'clear-filters') {
    S.search = '';
    S.filter = 'ALL';
    const input = document.getElementById('patient-search');
    if (input) input.value = '';
    renderList();
  } else if (action === 'go-sign') {
    const summaryForm = document.getElementById('summary-form');
    if (summaryForm && summaryDirty(summaryForm)) {
      const ok = await saveSummary(summaryForm, { silent: true });
      if (!ok) return;
    }
    S.view = 'sign';
    renderView();
  } else if (action === 'follow-up') {
    startFollowUp(trigger.dataset.patientId || '', trigger.dataset.patient || '', trigger.dataset.fileNo || '');
  } else if (action === 'back-review') {
    S.view = 'review';
    renderView();
  }
}

async function onMainSubmit(event) {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  if (form.id === 'start-form') {
    event.preventDefault();
    startSession(form);
  } else if (form.id === 'line-form') {
    event.preventDefault();
    /* Ctrl+Enter handler now calls flushLineBox directly; this fallback
       handles any edge case where the form is submitted another way. */
    clearTimeout(S.lineTimer);
    S.lineChain = S.lineChain.then(() => flushLineBox(false));
  } else if (form.dataset.form === 'note') {
    event.preventDefault();
    await saveNote(form);
  } else if (form.id === 'summary-form') {
    event.preventDefault();
    await saveSummary(form);
  } else if (form.id === 'sign-form') {
    event.preventDefault();
    await signRecord();
  }
}

/* Keep the dictation box focused during a live consultation so an external
   dictation tool (e.g. Wispr Flow toggled via Caps Lock) always has a cursor. */
function focusLineBox({ scroll = false } = {}) {
  if (S.view !== 'live' || S.busy) return;
  const sel = window.getSelection();
  if (sel && sel.toString()) return;
  const box = document.getElementById('line-text');
  if (!box) return;
  if (document.activeElement !== box) {
    box.focus({ preventScroll: !scroll });
    const len = box.value.length;
    if (typeof box.setSelectionRange === 'function') {
      box.setSelectionRange(len, len);
    }
  }
  if (scroll) {
    box.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }
}

/* The hand-typed note can be a whole paragraph, so the box grows with the text
   instead of hiding it inside a single-line field. */
function autoGrowLineBox() {
  const box = document.getElementById('line-text');
  if (!box) return;
  box.style.height = 'auto';
  const limit = Math.round(window.innerHeight * 0.45);
  box.style.height = `${Math.min(box.scrollHeight, limit)}px`;
}

function syncFileNoLookup(value, focusPatientOnMiss) {
  const input = document.getElementById('patient');
  const pinnedInput = document.getElementById('start-patient-id');
  if (!input) return;
  const existing = matchPatientByFileNo(value);
  if (existing) {
    if (pinnedInput) pinnedInput.value = existing.id;
    input.value = existing.name;
    input.readOnly = true;
  } else {
    if (pinnedInput) pinnedInput.value = '';
    if (input.readOnly) input.value = '';
    input.readOnly = false;
    if (focusPatientOnMiss && document.activeElement !== input) input.focus();
  }
}

function onMainInput(event) {
  if (event.target.id === 'patient-search') {
    S.search = event.target.value;
    renderList();
  } else if (event.target.id === 'line-text') {
    autoGrowLineBox();
    /* Auto-submit after Wispr Flow finishes injecting (idle ≥ 800 ms). */
    if (S.recording) {
      clearTimeout(S.lineTimer);
      S.lineTimer = setTimeout(() => {
        S.lineChain = S.lineChain.then(() => flushLineBox(true));
      }, 800);
    }
  } else if (event.target.id === 'file-no') {
    syncFileNoLookup(event.target.value, false);
  }
}

function onMainChange(event) {
  if (event.target.id === 'consult-sort') {
    S.sort = event.target.value;
    renderList();
  } else if (event.target.id === 'file-no') {
    syncFileNoLookup(event.target.value, true);
  }
}

function wireEvents() {
  const nav = document.getElementById('top-nav');
  nav.addEventListener('click', (event) => {
    const tab = event.target.closest('[data-page]');
    if (!tab) return;
    S.page = tab.dataset.page;
    renderView();
  });
  const main = document.getElementById('main');
  main.addEventListener('click', (event) => {
    Promise.resolve(onMainClick(event)).finally(() => {
      if (S.view === 'live') setTimeout(() => focusLineBox(), 0);
    });
  });
  main.addEventListener('focusout', (event) => {
    if (S.view === 'live' && event.target && event.target.id === 'line-text') {
      setTimeout(() => focusLineBox(), 0);
    }
  });
  main.addEventListener('submit', onMainSubmit);
  main.addEventListener('input', onMainInput);
  main.addEventListener('change', onMainChange);
  main.addEventListener('keydown', (event) => {
    /* Block physical keyboard character entry in the dictation box while
       recording — Wispr Flow injects via OS / clipboard, not keydown, so
       this guard only blocks the physical keyboard, not dictation. Allow
       Ctrl/Meta combos (paste, select-all, etc.) and non-printable keys. */
    if (
      S.recording &&
      event.target.id === 'line-text' &&
      event.key.length === 1 &&
      !event.ctrlKey && !event.metaKey && !event.altKey
    ) {
      event.preventDefault();
      return;
    }
    if (event.target.id !== 'line-text' || event.key !== 'Enter' || !(event.ctrlKey || event.metaKey)) return;
    event.preventDefault();
    /* Ctrl+Enter manually flushes whatever Wispr Flow has typed so far. */
    clearTimeout(S.lineTimer);
    S.lineChain = S.lineChain.then(() => flushLineBox(false));
  });
  window.addEventListener('focus', () => {
    if (S.view === 'live') focusLineBox();
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && S.view === 'live') focusLineBox();
  });
  window.addEventListener('beforeunload', (event) => {
    if (S.recording) {
      event.preventDefault();
      event.returnValue = '';
    }
  });
}

async function init() {
  wireEvents();
  try {
    S.status = await api('/api/status');
  } catch (err) {
    toast('The server is not responding. Start TruCare, then reload this page.', 'error');
  }
  await loadList();
  renderView();
}

document.addEventListener('DOMContentLoaded', init);
