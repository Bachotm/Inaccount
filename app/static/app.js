// Търсене на фирма по ЕИК. Употреба:
// eikLookup({eik: '#p_eik', button: '#eik_btn', status: '#eik_status', endpoint: '/api/lookup',
//            fields: {name: '#p_name', vat_no: '#p_vat_no', mol: '#p_mol', city: '#p_city', address: '#p_address', email: '#p_email'},
//            onPartner: (data) => {...}})
function eikLookup(opt) {
  const q = s => document.querySelector(s);
  const eik = q(opt.eik), btn = opt.button && q(opt.button), status = opt.status && q(opt.status);
  if (!eik) return;
  let last = '';
  // ЕИК-ът, чиито данни са в полетата в момента (при редакция — този от документа)
  let filledFor = eik.value.replace(/\D/g, '');
  const say = (t, cls) => { if (status) { status.textContent = t; status.className = 'eik-status ' + (cls || ''); } };

  async function run(force) {
    const v = eik.value.replace(/\D/g, '');
    if (!(v.length === 9 || v.length === 13)) { if (force) say('ЕИК трябва да е 9 или 13 цифри', 'bad'); return; }
    if (v === last && !force) return;
    last = v;
    say('Търсене…');
    try {
      const url = opt.endpoint + (opt.endpoint.includes('?') ? '&' : '?') + 'eik=' + v + (force ? '&remote=1' : '');
      const r = await fetch(url, { headers: { 'Accept': 'application/json' } });
      const d = await r.json();
      if (!d.ok) { say(d.error || 'Не е намерена', 'bad'); return; }
      // друга фирма: всички полета идват от регистъра, а липсващите се изчистват
      // (иначе ДДС №, адресът или email-ът на предишния клиент остават във формата)
      const other = v !== filledFor;
      for (const [k, sel] of Object.entries(opt.fields)) {
        const el = q(sel);
        if (!el) continue;
        if (other) el.value = d[k] || '';
        else if (d[k] && (force || !el.value.trim() || k === 'name')) el.value = d[k];
      }
      filledFor = v;
      if (d.partner_id && opt.onPartner) opt.onPartner(d);
      else if (other && opt.onOther) opt.onOther(d);
      say('✓ ' + (d.source || '') + (d.vat_no ? ' · ' + d.vat_no : ''), 'ok');
    } catch (e) { say('Няма връзка с регистъра', 'bad'); }
  }
  eik.addEventListener('change', () => run(false));
  eik.addEventListener('blur', () => run(false));
  if (btn) btn.addEventListener('click', e => { e.preventDefault(); run(true); });
}

function copyText(sel, btn) {
  const el = document.querySelector(sel);
  navigator.clipboard.writeText(el.value || el.textContent).then(() => {
    const t = btn.textContent; btn.textContent = 'Копирано ✓'; setTimeout(() => btn.textContent = t, 1500);
  });
}

// Дати във формат дд.мм.гггг, независимо от езика на браузъра.
// Оригиналното <input type="date"> остава (то се изпраща като ГГГГ-ММ-ДД), а над него стои текстово поле;
// бутонът 📅 отваря календара на браузъра.
(function () {
  const pad = n => String(n).padStart(2, '0');
  const toBg = iso => { const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || ''); return m ? `${m[3]}.${m[2]}.${m[1]}` : ''; };
  function toIso(txt) {
    const t = (txt || '').trim();
    if (!t) return '';
    let m = /^(\d{1,2})[.\/\-\s](\d{1,2})[.\/\-\s](\d{2}|\d{4})$/.exec(t) || /^(\d{2})(\d{2})(\d{4})$/.exec(t);
    if (!m) { const iso = /^(\d{4})-(\d{2})-(\d{2})$/.exec(t); return iso ? t : null; }
    let [_, d, mo, y] = m; if (y.length === 2) y = '20' + y;
    const dt = new Date(+y, +mo - 1, +d);
    if (dt.getFullYear() !== +y || dt.getMonth() !== +mo - 1 || dt.getDate() !== +d) return null;
    return `${y}-${pad(mo)}-${pad(d)}`;
  }
  function enhance(inp) {
    if (inp.dataset.bgdate) return;
    inp.dataset.bgdate = '1';
    const wrap = document.createElement('span'); wrap.className = 'bgdate';
    inp.parentNode.insertBefore(wrap, inp);
    const txt = document.createElement('input');
    txt.type = 'text'; txt.inputMode = 'numeric'; txt.placeholder = 'дд.мм.гггг'; txt.autocomplete = 'off';
    txt.value = toBg(inp.value); txt.disabled = inp.disabled;
    if (inp.required) { txt.required = true; inp.required = false; }  // валидацията е на видимото поле
    const btn = document.createElement('button'); btn.type = 'button'; btn.className = 'btn bgdate-btn'; btn.textContent = '📅';
    btn.title = 'Календар'; btn.tabIndex = -1;
    wrap.append(txt, btn, inp);
    inp.classList.add('bgdate-native'); inp.tabIndex = -1;
    const sync = () => { txt.value = toBg(inp.value); txt.setCustomValidity(''); };
    inp.addEventListener('change', sync); inp.addEventListener('input', sync);
    txt.addEventListener('change', () => {
      const iso = toIso(txt.value);
      if (iso === null) { txt.setCustomValidity('Невалидна дата — въведете дд.мм.гггг'); txt.reportValidity(); return; }
      txt.setCustomValidity(''); inp.value = iso; txt.value = toBg(iso);
      inp.dispatchEvent(new Event('change', { bubbles: true }));
    });
    btn.addEventListener('click', () => { try { inp.showPicker(); } catch (e) { inp.focus(); } });
    // ако скрипт смени стойността директно (напр. дата на фактура при кредитно известие)
    const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
    Object.defineProperty(inp, 'value', { get() { return desc.get.call(this); }, set(v) { desc.set.call(this, v); sync(); } });
  }
  const run = () => document.querySelectorAll('input[type=date]').forEach(enhance);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run); else run();
})();

// Число от полето: „1 234,50“, „1.234,50“ и „1,234.50“ -> 1234.5 (както db.norm_num на сървъра)
function normNum(v) {
  let s = String(v ?? '').replace(/\s/g, '');
  const c = s.lastIndexOf(','), d = s.lastIndexOf('.');
  if (c >= 0 && d >= 0) s = d > c ? s.replace(/,/g, '') : s.replace(/\./g, '').replace(',', '.');
  else if (s.split(',').length > 2 || s.split('.').length > 2) s = s.replace(/[.,]/g, '');
  return s.replace(',', '.');
}
function parseNum(v) { const n = parseFloat(normNum(v)); return isNaN(n) ? 0 : n; }

document.addEventListener('DOMContentLoaded', () => {
  // Етикети на клетките за телефон: таблиците стават на карти, а заглавният ред е скрит (вж. style.css)
  document.querySelectorAll('table.list').forEach(t => {
    const label = () => {
      const th = [...t.querySelectorAll('thead th')].map(h => h.textContent.trim());
      t.querySelectorAll('tbody tr').forEach(tr => {
        let i = 0;
        [...tr.children].forEach(td => {
          const l = td.colSpan > 1 ? '' : th[i] || '';
          if (td.dataset.l !== l) td.dataset.l = l;
          td.classList.toggle('void', !td.textContent.trim() && !td.querySelector('input,select,button,img,a'));
          td.classList.toggle('full', td.colSpan > 1);
          i += td.colSpan;
        });
      });
    };
    label(); new MutationObserver(label).observe(t, { childList: true, subtree: true });
  });
  const on = document.querySelector('header nav a.on');
  if (on) on.parentNode.scrollLeft = on.offsetLeft - on.parentNode.offsetLeft - 40;

  // Невалидно число -> съобщение на самото поле
  document.addEventListener('input', e => {
    const el = e.target;
    if (el.matches && el.matches('input[inputmode=decimal]'))
      el.setCustomValidity(/^([+-]?(\d+(\.\d*)?|\.\d+))?$/.test(normNum(el.value)) ? '' : 'Въведете число, напр. 1234,50');
  });

  // Незаписани промени: питане преди напускане на формата
  let dirty = false;
  document.querySelectorAll('form').forEach(f => {
    if (f.method !== 'post' || !(f.querySelector('#lines, #xlines') || f.id === 'settingsform')) return;
    f.addEventListener('input', () => { dirty = true; });
    f.addEventListener('click', e => { if (e.target.closest('[data-del], [data-up], [data-dn]')) dirty = true; });
  });
  window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });

  document.addEventListener('submit', e => {
    const f = e.target;
    if (e.defaultPrevented || f.method !== 'post') return;
    if (f.dataset.sent) { e.preventDefault(); return; }  // второ натискане, докато първото се записва
    const tot = f.querySelector('#totals .grand span:last-child');
    if (tot && parseNum(tot.textContent) <= 0 && !confirm(`Общата сума е ${tot.textContent}. Да се запише ли така?`)) { e.preventDefault(); return; }
    f.dataset.sent = '1'; setTimeout(() => delete f.dataset.sent, 8000);
    dirty = false;
  });
  window.addEventListener('pageshow', () => document.querySelectorAll('form[data-sent]').forEach(f => delete f.dataset.sent));
});

// ---------- търсене при избор (контрагент, фактура, стока/услуга) ----------
const foldTxt = s => String(s ?? '').toLocaleLowerCase('bg').replace(/[„“"'«»]/g, '');
const matchAll = (hay, q) => { const h = foldTxt(hay); return foldTxt(q).split(/\s+/).filter(Boolean).every(w => h.includes(w)); };
function searchItems(items, q, max = 40) {
  const s = foldTxt(q).trim();
  const rank = i => foldTxt(i.code) === s ? 0 : foldTxt(i.name).startsWith(s) ? 1 : 2;
  return items.filter(i => matchAll(`${i.code || ''} ${i.name}`, q)).sort((a, b) => rank(a) - rank(b)).slice(0, max);
}
const Combo = (() => {
  let box, owner = null, rows = [], sel = -1, onPick = null;
  const place = () => {
    if (!owner) return;
    const r = owner.getBoundingClientRect(), W = document.documentElement.clientWidth;
    const w = Math.min(Math.max(r.width, 340), W - 16);
    box.style.width = w + 'px'; box.style.left = Math.max(8, Math.min(r.left, W - w - 8)) + scrollX + 'px'; box.style.top = r.bottom + scrollY + 4 + 'px';
  };
  const close = () => { if (box) box.hidden = true; owner = null; rows = []; };
  const draw = () => [...box.children].forEach((el, i) => { el.classList.toggle('sel', i === sel); if (i === sel) el.scrollIntoView({ block: 'nearest' }); });
  function open(input, list, pick, empty) {
    if (!box) {
      box = document.createElement('div'); box.className = 'cat-res combo'; document.body.appendChild(box);
      // mousedown е преди blur на полето; при докосване с превъртане на списъка click не идва
      box.addEventListener('mousedown', e => e.preventDefault());
      box.addEventListener('click', e => { const el = e.target.closest('.cat-item'); if (el) choose(+el.dataset.i); });
      addEventListener('resize', place);
    }
    owner = input; rows = list; onPick = pick; sel = input.value.trim() && list.length ? 0 : -1; box.textContent = '';
    if (!list.length) {
      if (!empty) { close(); return; }
      const d = document.createElement('div'); d.className = 'muted'; d.style.padding = '10px'; d.textContent = empty; box.append(d);
    }
    list.forEach((r, i) => {
      const el = document.createElement('div'); el.className = 'cat-item'; el.dataset.i = i;
      const m = document.createElement('div'); m.className = 'ci-main'; m.textContent = r.title;
      if (r.sub) { const s = document.createElement('div'); s.className = 'ci-name'; s.textContent = r.sub; m.append(s); }
      el.append(m);
      if (r.right) { const p = document.createElement('div'); p.className = 'ci-price'; p.textContent = r.right; el.append(p); }
      box.append(el);
    });
    box.hidden = false; place(); draw();
  }
  function choose(i) { const r = rows[i], f = onPick; close(); if (r) f(r); }
  function key(e) {
    if (owner !== e.target || box.hidden) return;
    if (e.key === 'ArrowDown') { sel = Math.min(sel + 1, rows.length - 1); draw(); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { sel = Math.max(sel - 1, 0); draw(); e.preventDefault(); }
    else if (e.key === 'Enter' && sel >= 0) { e.preventDefault(); choose(sel); }
    else if (e.key === 'Escape') close();
  }
  document.addEventListener('keydown', key);
  return { open, close, isOpen: i => owner === i };
})();

// <select data-search="подсказка"> -> поле за търсене; самият select остава скрит и пази стойността
function searchSelect(sel) {
  const inp = document.createElement('input');
  inp.type = 'text'; inp.autocomplete = 'off'; inp.placeholder = '🔍 ' + sel.dataset.search; inp.className = 'search-sel';
  sel.before(inp); sel.hidden = true;
  const label = () => { const o = sel.selectedOptions[0]; return o && o.value ? o.textContent.trim() : ''; };
  const sync = () => { inp.value = label(); };
  const show = q => Combo.open(inp, [...sel.options].filter(o => o.value && matchAll(o.textContent, q)).slice(0, 60).map(o => {
    const [t, ...rest] = o.textContent.trim().split(' · '); return { title: t, sub: rest.join(' · '), v: o.value };
  }), r => { sel.value = r.v; sync(); sel.dispatchEvent(new Event('change', { bubbles: true })); inp.blur(); }, 'Няма намерени.');
  inp.addEventListener('focus', () => { inp.select(); show(''); });
  inp.addEventListener('click', () => { if (!Combo.isOpen(inp)) { inp.select(); show(''); } });
  inp.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });  // да не запише формата
  inp.addEventListener('input', () => show(inp.value));
  inp.addEventListener('blur', () => {
    Combo.close();
    if (!inp.value.trim() && sel.value) { sel.value = ''; sel.dispatchEvent(new Event('change', { bubbles: true })); }
    sync();
  });
  const desc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
  Object.defineProperty(sel, 'value', { get() { return desc.get.call(this); }, set(v) { desc.set.call(this, v); if (document.activeElement !== inp) sync(); } });
  sync();
}
document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('select[data-search]').forEach(searchSelect));

// <input data-items>: предлага от „Стоки и услуги“ (ITEMS на страницата); свободният текст остава позволен
(() => {
  const show = el => {
    if (typeof ITEMS === 'undefined' || !ITEMS.length) return;
    const st = typeof STOCK === 'undefined' ? {} : STOCK;
    Combo.open(el, searchItems(ITEMS, el.value).map(i => ({
      title: i.name, sub: [i.code, i.unit, i.id in st ? 'наличност ' + st[i.id].toLocaleString('bg-BG') : ''].filter(Boolean).join(' · '),
      right: parseNum(i.price) ? parseNum(i.price).toLocaleString('bg-BG', { minimumFractionDigits: 2, maximumFractionDigits: 4 }) : '', it: i })),
    r => {
      el.value = r.it.name;
      el.dispatchEvent(new CustomEvent('itempick', { detail: r.it }));
      el.dispatchEvent(new Event('input', { bubbles: true })); Combo.close(); el.dispatchEvent(new Event('change', { bubbles: true }));
      const q = el.closest('tr') && el.closest('tr').querySelector('[name$=_qty]'); if (q) { q.focus(); q.select(); }
    });
  };
  const showP = el => Combo.open(el, (typeof PARTNERS === 'undefined' ? [] : PARTNERS).filter(p => matchAll(`${p.name} ${p.eik || ''} ${p.city || ''}`, el.value)).slice(0, 40)
    .map(p => ({ title: p.name, sub: [p.eik, p.city].filter(Boolean).join(' · ') })),
  r => { el.value = r.title; el.dispatchEvent(new Event('change', { bubbles: true })); });
  const is = e => e.target.matches && e.target.matches('input[data-items], input[data-partners]');
  const open = el => 'partners' in el.dataset ? showP(el) : show(el);
  document.addEventListener('focusin', e => { if (is(e)) open(e.target); });
  document.addEventListener('input', e => { if (is(e) && e.isTrusted) open(e.target); });
  document.addEventListener('focusout', e => { if (is(e)) Combo.close(); });
})();
