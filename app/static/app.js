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
