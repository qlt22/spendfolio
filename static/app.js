// Page swaps without reloads, and the transaction editor: every change saves in the background, in order, and can be undone.
const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const row = id => document.getElementById('t' + id), rows = () => $$('#list tbody tr[data-id]');
const parse = async url => new DOMParser().parseFromString(await (await fetch(url)).text(), 'text/html');
const eur = c => (c < 0 ? '−' : '') + (Math.abs(c) / 100).toFixed(2).replace('.', ',').replace(/\B(?=(\d{3})+(?!\d))/g, '.') + ' €';
const EXCLUDED = new Set(['reimbursement', 'internal_transfer', 'card_payment', 'investment', 'verification']);
let cur = null, queue = Promise.resolve(), pending = 0, undos = [], latest = 0, toastTimer, filterTimer, syncPoll;

function toast(text, canUndo) {
  const t = $('#toast');
  $('span', t).textContent = text;
  $('button', t).hidden = !canUndo;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), canUndo ? 6000 : 3000);
}

// --- navigation ---
async function go(url, push = true, keep = false) {
  const id = ++latest;
  await queue;  // let saves land first, so the next page shows them
  const doc = await parse(url);
  if (id !== latest) return;
  const swap = () => {
    $('main').replaceWith($('main', doc));
    $('header').replaceWith($('header', doc));
    if (push) history.pushState(null, '', url);
    if (!keep) scrollTo(0, 0);
    start();
  };
  document.startViewTransition ? document.startViewTransition(swap) : swap();
}

async function reload(url = location.href) {  // refresh only the list, so focus and the editor stay put
  const id = ++latest;
  await queue;
  const doc = await parse(url);
  if (id !== latest || !$('#list')) return;
  for (const s of ['#list', '.toolbar .tabs']) $(s).replaceWith($(s, doc));
  history.replaceState(null, '', url);
  select(row(cur) || rows()[0], false);
}

async function more(a) {
  a.textContent = 'Loading…';
  const doc = await parse(a.href), next = $('#more', doc), add = $$('#list tbody tr', doc);
  if (add[0]?.dataset.day === rows().at(-1)?.dataset.date) add.shift();  // same day continues: no second heading
  $('#list tbody').append(...add);
  next ? a.replaceWith(next) : a.remove();
}

// --- editor ---
function start() {
  cur = null;
  if ($('#inspector')) select(location.hash && $(location.hash) || rows()[0]);
  if ($('#sync-all')?.dataset.running) pollSync();
}

function setSyncUI(running) {
  const btn = $('#sync-all');
  if (!btn) return;
  btn.classList.toggle('spinning', running);
  btn.dataset.running = running ? '1' : '';
  const label = btn.querySelector('span:last-child');
  if (label) label.textContent = running ? 'Syncing…' : 'Sync';
}

function pollSync() {
  clearInterval(syncPoll);
  setSyncUI(true);
  syncPoll = setInterval(async () => {
    try {
      const s = await (await fetch('/sync-status')).json();
      if (s.running) return;
      clearInterval(syncPoll);
      setSyncUI(false);
      $('#badge').textContent = s.unchecked;
      $('#badge').hidden = !s.unchecked;
      if (s.error && s.summary) toast(`${s.summary} (${s.error})`);
      else if (s.error) toast(s.error);
      else if (s.needs_login?.length && !s.summary.startsWith('Needs login:')) toast(`${s.summary} · Re-login: ${s.needs_login.join(', ')}`);
      else if (s.summary) toast(s.summary);
      go(location.href, false);
    } catch {
      clearInterval(syncPoll);
      setSyncUI(false);
    }
  }, 1500);
}

async function triggerSyncAll() {
  setSyncUI(true);
  try {
    await post('/accounts/sync-all', null, { Accept: 'application/json' });
    pollSync();
  } catch {
    setSyncUI(false);
    toast('Sync failed to start');
  }
}

function select(tr, scroll = true) {
  $('tr.sel')?.classList.remove('sel');
  cur = tr?.dataset.id ?? null;
  tr?.classList.add('sel');
  if (scroll) tr?.scrollIntoView({ block: 'nearest' });
  if ($('#cat') && document.activeElement !== $('#cat')) { $('#cat').value = ''; filterCats(); }
  paint();
}

const parseEuro = s => {
  const clean = (s || '').trim().replace('€', '').trim();
  const n = Number(clean.includes(',') ? clean.replace(/\./g, '').replace(',', '.') : clean);
  return Number.isFinite(n) ? n : 0;
};

function updateCategoryVisibility(d) {
  const amt = +d.amount, isOut = amt < 0, isIn = amt > 0;
  const shareVal = parseEuro(document.activeElement === $('#share') ? $('#share').value : d.share);
  const showCat = ((isOut || isIn) && !d.kind) || d.kind === 'refund' || (d.kind === 'reimbursable' && (shareVal > 0 || !!d.category));
  const scope = isIn && !d.kind ? 'income' : 'spend';
  $('#cat-section').hidden = !showCat;
  $('#cat-section').dataset.scope = scope;
  $('#cat-title').textContent = d.kind === 'refund' ? 'Refund for category' : scope === 'income' ? 'Income category' : 'Category';
  $('#share-hint').hidden = shareVal > 0;
  filterCats();
}

function paint() {
  const box = $('#inspector'), tr = row(cur);
  if (!box) return;
  box.classList.toggle('has', !!tr);
  if (!tr) return box.classList.remove('open');
  const d = tr.dataset, amt = +d.amount, dir = amt > 0 ? 'in' : amt < 0 ? 'out' : 'zero';
  for (const [id, v] of [['name', d.name], ['meta', d.meta], ['money', d.money], ['counts', d.counts], ['purpose', d.purpose]]) $('#i-' + id).textContent = v;
  $('#i-money').classList.toggle('in', amt > 0);
  $('#add-own').hidden = !d.name || d.name === '(no name)';
  $('#regular').textContent = amt > 0 ? 'Income' : 'Spending';
  let idx = 1;
  $$('#kinds button').forEach(b => {
    const bd = b.dataset.dir;
    const show = bd === 'both' || bd === dir || b.dataset.kind === d.kind;
    b.hidden = !show;
    if (show) $('kbd', b).textContent = idx++;
    b.setAttribute('aria-pressed', b.dataset.kind === d.kind);
  });
  $$('#cats button').forEach(b => b.setAttribute('aria-pressed', b.dataset.cat === d.category));
  $('#share-box').hidden = d.kind !== 'reimbursable';
  if (document.activeElement !== $('#share')) $('#share').value = d.share;
  updateCategoryVisibility(d);
  $('#next span').textContent = d.auto ? 'Looks right, next' : 'Next';
}

function updateSummary(dSpend, dIncome) {
  const el = $('#summary');
  if (!el || (!dSpend && !dIncome)) return;
  const spend = Number(el.dataset.spend) + dSpend, income = Number(el.dataset.income) + dIncome, net = income - spend;
  el.dataset.spend = spend;
  el.dataset.income = income;
  const sEl = $('#sum-spend'), iEl = $('#sum-income'), nEl = $('#sum-net');
  if (sEl) {
    sEl.hidden = !spend;
    sEl.previousElementSibling.hidden = !spend;
    if (spend) sEl.innerHTML = `Spent <b>${eur(spend)}</b>`;
  }
  if (iEl) {
    iEl.hidden = !income;
    iEl.previousElementSibling.hidden = !income;
    if (income) iEl.innerHTML = `Income <b class="in">${eur(income)}</b>`;
  }
  if (nEl) {
    const showNet = !!(spend && income);
    nEl.hidden = !showNet;
    nEl.previousElementSibling.hidden = !showNet;
    if (showNet) nEl.innerHTML = `Net <b class="${net >= 0 ? 'in' : 'neg'}">${net > 0 ? '+' : ''}${eur(net)}</b>`;
  }
}

function apply(d) {
  $('#badge').textContent = d.unchecked;
  $('#badge').hidden = !d.unchecked;
  if (d.reload) { reload(); return; }
  const t = document.createElement('template');
  t.innerHTML = d.rows;
  let dSpend = 0, dIncome = 0, dAuto = 0, missing = false;
  for (const tr of t.content.querySelectorAll('tr')) {
    const old = row(tr.dataset.id);
    if (old) {
      dSpend += Number(tr.dataset.spend) - Number(old.dataset.spend);
      dIncome += Number(tr.dataset.income) - Number(old.dataset.income);
      dAuto += (tr.querySelector('[data-confirm]') ? 1 : 0) - (old.querySelector('[data-confirm]') ? 1 : 0);
      tr.classList.toggle('sel', tr.dataset.id === cur);
      old.replaceWith(tr);
    } else {
      missing = true;
    }
  }
  const btn = $('#confirm-all');
  if (btn) {
    const nextCount = Math.min(d.unchecked, Math.max(0, Number(btn.dataset.count ?? d.unchecked) + dAuto));
    btn.dataset.count = nextCount;
    btn.hidden = !nextCount;
    btn.textContent = `Confirm all (${nextCount})`;
  }
  const rEl = $('#sum-reimb');
  if (rEl && 'reimb_has' in d) {
    rEl.hidden = !d.reimb_has;
    $('#reimb-sep').hidden = !d.reimb_has;
    if (d.reimb_has) $('b', rEl).textContent = eur(d.reimb_owed);
  }
  updateSummary(dSpend, dIncome);
  if (missing) { reload(); return; }
  paint();
}

function fail(err) {
  toast(err.message === '400' ? 'Not saved: my share must be between 0 and the amount.' : 'That change was not saved. Showing the last saved state.');
  reload();
}

function enqueue(job) {  // one save at a time, in the order they were made
  pending++;
  queue = queue.then(job).catch(fail).finally(() => pending--);
}

const post = async (url, body, headers) => {
  const r = await fetch(url, { method: 'POST', body, headers });
  if (!r.ok) throw new Error(r.status);
  return r.json();
};

function send(url, body, note) {
  enqueue(async () => {
    const d = await post(url, body);
    undos.push(d.undo);
    apply(d);
    toast(d.also ? `${note}, plus ${d.also} more from this merchant` : note, true);
  });
}

function confirmAll() {
  enqueue(async () => {
    const d = await post('/confirm-all' + location.search);
    if (!d.confirmed) return;
    undos.push(d.undo);
    $('#badge').textContent = d.unchecked;
    $('#badge').hidden = !d.unchecked;
    toast(`Confirmed ${d.confirmed} transaction${d.confirmed === 1 ? '' : 's'}`, true);
    reload();
  });
}

function addOwnName() {
  const tr = row(cur);
  if (!tr || !tr.dataset.name || tr.dataset.name === '(no name)') return;
  enqueue(async () => {
    const d = await post('/own-name/quick', new URLSearchParams({ name: tr.dataset.name, tx_id: cur }));
    $('#badge').textContent = d.unchecked;
    $('#badge').hidden = !d.unchecked;
    toast(`Added "${d.added}" to own names${d.labeled ? ` · ${d.labeled} transfer(s) labeled` : ''}`);
    reload();
  });
}

function undo() {
  enqueue(async () => {
    const u = undos.pop();
    if (!u) return toast('Nothing to undo');
    apply(await post('/restore', JSON.stringify(u), { 'Content-Type': 'application/json' }));
    toast('Undone');
  });
}

function save(fields, note) {
  const tr = row(cur);
  if (!tr) return;
  const next = { ...fields, auto: '' };
  if ('kind' in fields && (EXCLUDED.has(fields.kind) || +tr.dataset.amount === 0 || (fields.kind !== tr.dataset.kind && +tr.dataset.amount > 0))) next.category = '';
  Object.assign(tr.dataset, next);
  paint();
  send(`/label/${cur}`, new URLSearchParams(fields), note);
}

function setKind(b) {
  const kind = b.dataset.kind;
  if (kind === row(cur)?.dataset.kind) return;
  save({ kind }, `Count as: ${$('span', b).textContent.trim()}`);
  if (kind === 'reimbursable') { $('#share').focus(); $('#share').select(); }
}

function setCat(category) {
  if (category === row(cur)?.dataset.category) category = '';  // picking the current category again clears it
  const scope = $('#cat-section')?.dataset.scope || 'spend';
  if (category && !$$('#cats button').some(b => b.dataset.cat === category && b.dataset.scope === scope)) {
    const b = document.createElement('button');
    b.type = 'button'; b.dataset.cat = b.textContent = category; b.dataset.scope = scope;
    $('#cats').append(b);
  }
  $('#cat').value = '';
  $('#cat').blur();
  filterCats();
  save({ category }, category ? `Category: ${category}` : 'Category cleared');
}

function filterCats() {
  const q = $('#cat').value.trim().toLowerCase(), scope = $('#cat-section')?.dataset.scope || 'spend';
  $$('#cats button').forEach(b => b.hidden = (b.dataset.scope && b.dataset.scope !== scope) || !b.dataset.cat.toLowerCase().includes(q));
}

function move(n) {
  const all = rows(), next = all[all.indexOf(row(cur)) + n];
  if (next) select(next); else if (n > 0) $('#more')?.click();
}

function confirmNext() {
  const tr = row(cur);
  if (tr?.dataset.auto) { tr.dataset.auto = ''; send(`/confirm/${cur}`, null, 'Confirmed'); }
  move(1);
}

// --- events ---
document.addEventListener('mousedown', e => {  // keep keyboard shortcuts working after a click
  if (e.target.closest('#list button, #inspector button')) e.preventDefault();
});

document.addEventListener('click', async e => {
  const t = e.target, a = t.closest('a[href^="/"]');
  if (a && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
    e.preventDefault();
    return a.id === 'more' ? more(a) : go(a.href, true, 'keep' in a.dataset);
  }
  if (t.closest('#toast button')) { $('#toast').classList.remove('show'); return undo(); }
  if (t.closest('#close')) return $('#inspector').classList.remove('open');
  if (t.closest('#next')) return confirmNext();
  if (t.closest('#confirm-all')) return confirmAll();
  if (t.closest('#add-own')) return addOwnName();
  if (t.closest('#sync-all')) return triggerSyncAll();
  if (t.closest('#autolabel')) {
    await queue;
    const r = await fetch('/autolabel', { method: 'POST' });
    return r.ok ? go(r.url) : toast('Auto-categorize failed');
  }
  const kind = t.closest('#kinds button'), cat = t.closest('#cats button');
  if (kind) return setKind(kind);
  if (cat) return setCat(cat.dataset.cat);
  const tr = t.closest('#list tbody tr[data-id]');
  if (!tr) return;
  select(tr, false);
  $('#inspector').classList.add('open');
  if (t.closest('[data-confirm]')) confirmNext();
  else if (t.closest('.tag-cell') && !$('#cat-section').hidden) $('#cat').focus();
});

document.addEventListener('input', e => {
  if (e.target.id === 'cat') return filterCats();
  if (e.target.id === 'share') {
    const tr = row(cur);
    if (tr) updateCategoryVisibility(tr.dataset);
    return;
  }
  const f = e.target.closest('#filters');
  if (!f) return;
  clearTimeout(filterTimer);
  const query = new URLSearchParams([...new FormData(f)].filter(([, v]) => v));
  filterTimer = setTimeout(() => reload(`/transactions?${query}`), e.target.type === 'search' ? 150 : 0);
});

document.addEventListener('submit', e => {
  if (e.target.id === 'filters') return e.preventDefault();
  if (e.target.dataset.acct && !confirm(`Delete account '${e.target.dataset.acct}' and all of its transactions?`)) e.preventDefault();
});

document.addEventListener('change', e => {
  if (e.target.id !== 'share') return;
  const tr = row(cur);
  if (tr && e.target.value.trim() !== tr.dataset.share) save({ share: e.target.value }, 'My share saved');
});

document.addEventListener('keydown', e => {
  if (!$('#inspector')) return;
  const el = e.target, key = e.key;
  if (el.id === 'cat' && key === 'Enter') {
    e.preventDefault();
    const text = el.value.trim(), shown = $$('#cats button').filter(b => !b.hidden);
    const exact = shown.find(b => b.dataset.cat.toLowerCase() === text.toLowerCase());
    if (text) setCat(exact ? exact.dataset.cat : shown.length ? shown[0].dataset.cat : text);
    return;
  }
  if (el.id === 'share' && key === 'Enter') return el.blur();
  if (key === 'Escape') { el.blur?.(); return $('#inspector').classList.remove('open'); }
  if (el.matches('input, select, textarea') || e.altKey) return;
  if ((e.ctrlKey || e.metaKey) && key.toLowerCase() !== 'z') return;
  if (key === 'Enter' && el.closest('a, button')) return;
  const kinds = $$('#kinds button').filter(b => !b.hidden);
  const act = { ArrowDown: () => move(1), j: () => move(1), ArrowUp: () => move(-1), k: () => move(-1), Enter: confirmNext,
    c: () => { if (!$('#cat-section').hidden) $('#cat').focus(); }, '/': () => $('#search').focus(), z: undo, Z: undo }[key];
  if (act) { e.preventDefault(); act(); }
  else if (kinds[key - 1] && row(cur)) setKind(kinds[key - 1]);
});

for (const type of ['mouseover', 'focusin']) document.addEventListener(type, e => {
  const el = e.target.closest?.('[data-tip]'), tip = $('#tip');
  tip.classList.toggle('show', !!el);
  if (!el) return;
  const r = el.getBoundingClientRect(), plot = el.closest('.plot').getBoundingClientRect(), y = parseFloat(el.style.getPropertyValue('--y')) || 0;
  tip.textContent = el.dataset.tip;
  tip.style.left = Math.min(Math.max(r.left + r.width / 2, 100), innerWidth - 100) + 'px';
  tip.style.top = Math.max(plot.bottom - plot.height * y / 100 - 14, 136) + 'px';
});
addEventListener('scroll', () => $('#tip').classList.remove('show'), { passive: true });
addEventListener('popstate', () => go(location.href, false));
addEventListener('beforeunload', e => { if (pending) e.preventDefault(); });
start();
