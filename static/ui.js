export const el = (id) => document.getElementById(id);
export const esc = (value) => String(value ?? '').replace(/[&<>"']/g,
  (mark) => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[mark]));
export const fmt = (value) => value === null || value === undefined ? '—' :
  typeof value === 'number' ? Number(value.toFixed(4)).toLocaleString('en-US', {maximumFractionDigits: 4}) :
    Array.isArray(value) ? value.map(fmt).join(' · ') : String(value);

let noticeTimer;
export function notice(message, isError = false) {
  const bag = el('notice');
  bag.textContent = message;
  bag.classList.toggle('error', isError);
  bag.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { bag.hidden = true; }, isError ? 7200 : 3200);
}
export function act(work) {
  return async (event) => {
    if (event) event.preventDefault();
    const button = event?.currentTarget;
    if (button?.tagName === 'BUTTON') button.disabled = true;
    try { await work(event); }
    catch (error) { notice(error.message, true); }
    finally { if (button?.tagName === 'BUTTON') button.disabled = false; }
  };
}
export async function api(path, method = 'GET', body, output = 'json') {
  const options = {method};
  if (body instanceof FormData) options.body = body;
  else if (body !== undefined) {
    options.body = JSON.stringify(body);
    options.headers = {'Content-Type': 'application/json'};
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    let detail;
    let payload;
    try { payload = await response.json(); detail = payload.error; } catch {}
    const error = new Error(detail || `Request failed (${response.status})`);
    error.status = response.status;
    error.details = payload;
    throw error;
  }
  if (output === 'blob') return response.blob();
  if (response.status !== 204) return response.json();
}
export function button(label, code, style = 'quiet compact') {
  return `<button type="button" class="button ${style}" data-action="${esc(code)}">${esc(label)}</button>`;
}
export function link(label, url, style = 'quiet compact') {
  return `<a class="button ${style}" href="${esc(url)}" target="_blank" rel="noopener">${esc(label)}</a>`;
}
export function labelFor(value) {
  return String(value).replaceAll('-', ' ').replace(/^./, (letter) => letter.toUpperCase());
}

export function number(name, label, value, options = {}) {
  return {name, label, value, type:'number', ...options};
}
export function plain(name, label, value = '', options = {}) {
  return {name, label, value, type:'text', ...options};
}
export function select(name, label, value, items, opts = {}) {
  return {name, label, value, items, type:'select', ...opts};
}
export function flag(name, label, value = false) {
  return {name, label, value, type:'checkbox'};
}
export function longText(name, label, value = '') {
  return {name, label, value, type:'textarea', full:true};
}
export function filename(name, label) {
  return {name, label, type:'file', full:true, required:true};
}
function descriptor(field, submittedValue) {
  const value = submittedValue ?? field.value ?? '';
  const attributes = `name="${esc(field.name)}"${field.required ? ' required' : ''}`;
  if (field.type === 'select') {
    const entries = field.items.map((item) => Array.isArray(item) ? item : [item, labelFor(item)]);
    return `<select ${attributes}>${entries.map(([id, label]) => `<option value="${esc(id)}" ${String(id) === String(value) ? 'selected' : ''}>${esc(label)}</option>`).join('')}</select>`;
  }
  if (field.type === 'checkbox') return `<input type="checkbox" ${attributes}${value ? ' checked' : ''}>`;
  if (field.type === 'textarea') return `<textarea ${attributes}>${esc(value)}</textarea>`;
  if (field.type === 'file') return `<input type="file" ${attributes} accept="image/jpeg,image/png,image/webp,image/tiff">`;
  const min = field.min !== undefined ? ` min="${field.min}"` : '';
  const max = field.max !== undefined ? ` max="${field.max}"` : '';
  const step = field.type === 'number' ? ` step="${field.step ?? 'any'}"` : '';
  return `<input type="${field.type}" value="${esc(value)}" ${attributes}${min}${max}${step} ${field.readonly ? 'readonly' : ''}>`;
}
export function fields(items, values = {}) {
  return `<div class="field-grid">${items.map((field) => {
    const layout = field.type === 'checkbox' ? 'inline check-label' : '';
    return `<label class="input-group ${layout} ${field.full ? 'full' : ''}">${field.type === 'checkbox' ? '' : esc(field.label)}
      ${descriptor(field, values[field.name])}${field.type === 'checkbox' ? esc(field.label) : ''}</label>`;
  }).join('')}</div>`;
}
export function collect(form) {
  return Object.fromEntries(Array.from(form.elements).flatMap((input) => {
    if (!input.name || input.disabled) return [];
    if (input.type === 'checkbox') return [[input.name, input.checked]];
    if (input.type === 'file') return [];
    if (input.type === 'number') return input.value === '' ? [] : [[input.name, input.valueAsNumber]];
    return [[input.name, input.value]];
  }));
}
export function metricCards(data, layout = 'metrics') {
  return `<div class="${layout}">${Object.entries(data || {}).map(([name, value]) => `<div class="metric"><span>${esc(name)}</span><b>${esc(fmt(value))}</b></div>`).join('')}</div>`;
}
export function table(headings, rows, emptyText = 'No records yet.') {
  if (!rows.length) return `<p class="empty">${esc(emptyText)}</p>`;
  return `<div class="table-wrap"><table class="record-table"><thead><tr>${headings.map((text) => `<th>${esc(text)}</th>`).join('')}</tr></thead><tbody>${rows.map((row) => `<tr>${row.map((value) => `<td>${value}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
export const show = (value) => esc(fmt(value));
export const spanMm = (lower, upper) => `${fmt(lower)}–${fmt(upper)} mm`;
export const badge = (value) => `<span class="pill ${esc(value)}">${esc(labelFor(value))}</span>`;
export function actions(element, work) {
  element.querySelectorAll('[data-action]').forEach((node) => {
    node.addEventListener('click', act((event) => work(node.dataset.action, node, event)));
  });
}
export function download(blob, name) {
  const address = URL.createObjectURL(blob);
  const item = document.createElement('a');
  item.href = address;
  item.download = name;
  item.click();
  setTimeout(() => URL.revokeObjectURL(address), 1000);
}
export function revealBlob(img, blob) {
  const current = img.src;
  if (current.startsWith('blob:')) URL.revokeObjectURL(current);
  img.src = URL.createObjectURL(blob);
  img.hidden = false;
}
export function modal(title, inner) {
  el('dialogContent').innerHTML = `<div class="modal-header"><h3>${esc(title)}</h3><button class="button compact quiet" type="button" id="modalClose">Close</button></div>${inner}`;
  el('modalClose').onclick = closeModal;
  if (!el('dialog').open) el('dialog').showModal();
  return el('dialogContent');
}
export function closeModal() { if (el('dialog').open) el('dialog').close(); }
export function formDialog(title, inputFields, initial, submit, actionLabel = 'Save', choices = []) {
  const panel = modal(title, `<form id="modalForm">${fields(inputFields, initial)}
    <div class="actions after"><button class="button primary" type="submit">${esc(actionLabel)}</button>
    ${choices.map(([label, name, style]) => button(label, name, style)).join('')}</div></form>`);
  const form = panel.querySelector('form');
  form.onsubmit = act(async () => submit(collect(form), form));
  return panel;
}
