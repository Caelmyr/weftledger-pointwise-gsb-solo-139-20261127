import {
  act, actions, api, badge, button, collect, el, esc, fields, fmt, link, metricCards, modal, notice,
  number, plain, select, show, table,
} from './ui.js';
import {groups, tools} from './tools.js';
import {photoViewer, renderChart} from './viewer.js';

const mapKinds = ['surface', 'lighting', 'rectify'];
const lookupKinds = ['rectify', 'bow', 'profile'];

export function connectLab(app) {
  const input = {
    category: 'Measure', kind: 'density', first: null, second: null, side: 'first', capture: 'sample',
    points: {first:[], second:[]}, regions: {}, patches: [], pairs: [], pendingPair: null,
    ruler: [], values: {}, result: null, saved: null, range: '', point: null, endpoints: [],
    extra: {}, calibrations: {}, revision: 0,
    refCodes: ['1'], cardTarget: null, adoption: null, checkResult: null,
  };

  const viewer = photoViewer((raw, mode) => handleDraw(raw, mode));

  function current() {
    return app.data?.photos.find((photo) => photo.id === (input.side === 'second' ? input.second : input.first));
  }

  function activeForm() { return el('inspectionForm'); }

  function invalidate() {
    input.result = null;
    input.saved = null;
    input.revision++;
  }

  function resetMarks() {
    input.points = {first:[], second:[]};
    input.regions = {};
    input.patches = [];
    input.pairs = [];
    input.pendingPair = null;
    input.cardTarget = null;
    input.checkResult = null;
    input.ruler = [];
    input.point = null;
    input.endpoints = [];
    input.extra = {};
    input.capture = 'sample';
    invalidate();
  }

  function focus(photo, keep = false) {
    input.first = photo;
    input.side = 'first';
    if (input.second === photo) input.second = null;
    if (!keep) resetMarks();
    render();
  }

  function selectTool(kind, keepPhoto = true) {
    if (!tools[kind]) return;
    const [category] = Object.entries(groups).find(([, entries]) => entries.includes(kind));
    input.category = category;
    input.kind = kind;
    input.side = 'first';
    input.values = {};
    resetMarks();
    if (keepPhoto) render();
  }

  function mode() {
    const type = tools[input.kind].draw;
    if (type === 'bow') return input.capture === 'sample' ? 'region' : 'point';
    return ['points','single','pairs'].includes(type) ? 'point' : 'region';
  }

  function relevantResult(photo) {
    if (!input.result || !photo) return [];
    if (input.result.photo_overlays && input.result.photo_overlays[photo.id]) {
      return input.result.photo_overlays[photo.id];
    }
    const sources = input.result.source || [];
    if (sources.length && sources[0].photo_id !== photo.id) return [];
    return input.result.overlays || [];
  }

  function displayMarks() {
    const photo = current();
    viewer.place(photo);
    viewer.setMode(mode());
    if (!photo) { viewer.setMarks([], []); return; }
    const shapes = [];
    for (const [key, value] of Object.entries(input.regions)) {
      if (!key.startsWith(input.side + '-')) continue;
      if (!(key.endsWith('sample') && input.result && input.side === 'first'))
        shapes.push({type:'rect', rect:value, label:key.endsWith('reference') ? 'Reference' : 'Selection'});
    }
    for (const [index, patch] of input.patches.entries()) {
      const side = patch.photo || 'first';
      const sidePhotoId = side === 'second' ? input.second : input.first;
      const belongs = patch.photo_id ? patch.photo_id === photo.id : sidePhotoId === photo.id && side === input.side;
      if (!belongs) continue;
      shapes.push({type:'rect', rect:patch.region, label:patch.label || `Swatch ${index + 1}`});
      for (const [code, cardRect] of Object.entries(patch.cards || {})) {
        shapes.push({type:'rect', rect:cardRect, label:`R${code}`});
      }
    }
    const points = input.points[input.side];
    shapes.push(...points.map((point, index) => ({type:'point', point, label:String(index + 1)})));
    if (points.length > 1) shapes.push({type:'line', points});
    shapes.push(...input.endpoints.map((point, index) => ({type:'point', point, label:index === 0 ? 'Left anchor' : 'Right anchor'})));
    if (input.point) shapes.push({type:'point', point:input.point, label:'Original pixel'});
    input.pairs.forEach((pair, index) => {
      if (pair[input.side]) shapes.push({type:'point', point:pair[input.side], label:`Pair ${index + 1}`});
    });
    if (input.side === 'first' && input.pendingPair) shapes.push({type:'point', point:input.pendingPair, label:'Pair start'});
    for (const segment of input.ruler) {
      shapes.push({type:'line', points:[segment.first,segment.second], label:`${segment.length_mm} mm`});
    }
    viewer.setMarks(shapes, relevantResult(photo));
  }

  function status() {
    const type = tools[input.kind].draw;
    if (type === 'pairs') return `${input.pairs.length} matched pairs${input.pendingPair ? ' · choose the corresponding point on the second photo' : ''}`;
    if (type === 'patches') {
      if (input.cardTarget) {
        const targetPatch = input.patches[input.cardTarget.patchIndex];
        return `Draw the card box for reference ${input.cardTarget.code} on “${targetPatch?.label || 'swatch ' + (input.cardTarget.patchIndex + 1)}”.`;
      }
      return `${input.patches.length} swatches selected · drag a box, or arm a reference-card box below`;
    }
    if (type === 'points') return `${input.points.first.length} marked points${tools[input.kind].pair ? ' / ' + input.points.second.length + ' paired points' : ''}${input.ruler.length ? ' · ' + input.ruler.length + ' ruler segments' : ''}`;
    if (type === 'single') return input.point ? `Original ${input.point.map(fmt).join(', ')} px` : 'No point selected';
    const count = Object.keys(input.regions).length;
    if (!count) return input.kind === 'defect' ? 'No defect box selected' : 'No selection · whole photo';
    return `${count} sample ${count === 1 ? 'box' : 'boxes'} marked`;
  }

  function handleDraw(raw, modeValue) {
    const tool = tools[input.kind];
    if (!activeForm()) return;
    invalidate();
    if (tool.draw === 'single') {
      input.point = raw;
      executeTool(false).catch((error) => notice(error.message, true));
    } else if (tool.draw === 'pairs') {
      if (input.side === 'first') {
        input.pendingPair = raw;
        if (input.second) input.side = 'second';
      } else if (input.pendingPair) {
        input.pairs.push({first:input.pendingPair, second:raw});
        input.pendingPair = null;
        input.side = 'first';
      } else notice('Mark this pair on the first photo before marking the second.', true);
    } else if (tool.draw === 'patches') {
      if (input.cardTarget) {
        const target = input.patches[input.cardTarget.patchIndex];
        if (target) {
          target.cards = target.cards || {};
          target.ticks = target.ticks || {};
          target.cards[input.cardTarget.code] = raw;
          target.ticks[input.cardTarget.code] = true;
        }
        input.cardTarget = null;
      } else {
        if (input.patches.length >= 16) { notice('Use up to 16 swatches.', true); return; }
        input.patches.push({
          region:raw, photo:input.side, photo_id:current()?.id || input.first,
          cards:{}, ticks:{},
        });
      }
    } else if (tool.draw === 'bow' && modeValue === 'point') {
      if (input.endpoints.length >= 2) input.endpoints = [];
      input.endpoints.push(raw);
    } else if (modeValue === 'point') {
      const list = input.points[input.side];
      if (list.length >= (input.kind === 'ruler' ? 2 : 24)) list.pop();
      list.push(raw);
    } else {
      input.regions[input.side + '-' + input.capture] = raw;
    }
    input.values = collect(activeForm());
    render();
  }

  function rolePhoto(side) {
    const id = side === 'first' ? input.first : input.second;
    return app.data?.photos.find((photo) => photo.id === id);
  }

  function optionLayout(tool) {
    let main = '';
    if (tool.pair) {
      const secondCandidates = app.data.photos.filter((photo) => photo.id !== input.first);
      main += fields([select('other_id', 'Second photograph', input.second || '',
        [['','Choose photograph'], ...secondCandidates.map((photo) => [photo.id,photo.label])], {full:true})]);
      main += `<div class="capture-toggles actions after">
        ${button('First photo','side-first','quiet compact ' + (input.side === 'first' ? 'active' : ''))}
        ${button('Second photo','side-second','quiet compact ' + (input.side === 'second' ? 'active' : ''))}
        </div>`;
    }
    if (input.kind === 'abrasion' || input.kind === 'bow') {
      const label = input.kind === 'abrasion' ? 'Untreated reference' : 'Thread endpoints';
      const capture = input.kind === 'abrasion' ? 'reference' : 'endpoints';
      main += `<div class="capture-toggles">
        ${button('Sample box','capture-sample','quiet compact ' + (input.capture === 'sample' ? 'active' : ''))}
        ${button(label,'capture-' + capture,'quiet compact ' + (input.capture === capture ? 'active' : ''))}
      </div>`;
    }
    return main;
  }

  function formSettings(tool) {
    const options = [...(tool.fields || [])];
    if (!['ruler','defect','loupe'].includes(input.kind)) {
      options.push(plain('label','Inspection label','', {full:true}));
    }
    return fields(options, input.values);
  }

  function referenceEditor() {
    if (input.kind !== 'shade-groups' && input.kind !== 'shade') return '';
    const codes = input.refCodes || [];
    const codeManager = `<div class="ref-code-row">
        ${codes.map((code, codeIndex) => `<span class="ref-code-chip">Card #${esc(code)}
          <button type="button" class="chip-x" data-remove-code="${codeIndex}" aria-label="Remove reference ${esc(code)}">×</button></span>`).join('')}
        <input type="text" id="newRefCode" class="ref-code-input" placeholder="Card no." aria-label="Reference card number to add">
        ${button('Add card no.', 'add-ref-code', 'quiet compact')}
      </div>`;
    const rows = input.patches.map((patch, patchIndex) => {
      const photo = app.data?.photos.find((item) => item.id === (patch.photo_id || input.first));
      const cells = codes.map((code) => {
        const hasBox = Array.isArray(patch.cards?.[code]);
        const ticked = patch.ticks?.[code] !== false && hasBox;
        const armed = input.cardTarget?.patchIndex === patchIndex && String(input.cardTarget.code) === String(code);
        return `<div class="ref-card-cell ${armed ? 'armed' : ''}">
          <label class="ref-tick" title="This card is clear and usable for this swatch">
            <input type="checkbox" data-tick-patch="${patchIndex}" data-tick-code="${esc(code)}" ${ticked ? 'checked' : ''} ${hasBox ? '' : 'disabled'}> Use #${esc(code)}
          </label>
          <button type="button" class="button compact ${armed ? 'primary' : hasBox ? 'secondary' : 'quiet'}"
            data-card-patch="${patchIndex}" data-card-code="${esc(code)}">
            ${armed ? 'Draw on photo…' : hasBox ? `Re-box #${esc(code)} ✓` : `Box #${esc(code)}`}
          </button>
          ${hasBox ? button('×', `clear-card-${patchIndex}-${code}`, 'quiet compact') : ''}
        </div>`;
      }).join('');
      return `<div class="ref-patch-row">
        <div class="ref-patch-head">
          <input type="text" data-patch-label="${patchIndex}" value="${esc(patch.label || '')}" placeholder="Swatch ${patchIndex + 1}" aria-label="Swatch label">
          <span class="mini-text">${esc(photo?.label || 'Current photo')}</span>
          ${button('Show photo', `view-patch-${patchIndex}`, 'quiet compact')}
        </div>
        <div class="ref-card-grid">${cells || '<span class="mini-text">Add a card number to tick usable references.</span>'}</div>
      </div>`;
    }).join('');
    return `<div class="reference-editor">
      <div class="section-heading"><h3>Reference-card evidence</h3></div>
      <p class="mini-hint">Add the printed card numbers, box each same-number card in that swatch’s own photo, and tick the cards that came out clear enough to use.</p>
      ${codeManager}
      <div id="adoptedBanner" class="adopted-banner"></div>
      ${rows || '<p class="mini-text">Draw a swatch box on the photo to begin.</p>'}
    </div>`;
  }

  function renderForm() {
    const panel = el('toolForm');
    const tool = tools[input.kind];
    const primary = input.kind === 'ruler' ? 'Save ruler' : input.kind === 'defect' ? 'Mark defect' : input.kind === 'loupe' ? 'Read pixel' : 'Run inspection';
    const canSample = Boolean(app.demoPreset(input.kind));
    const disabled = input.first ? '' : 'disabled';
    const checkButton = (input.kind === 'shade' || input.kind === 'shade-groups')
      ? button('Check next swatch vs adopted groups', 'check-incoming', 'secondary compact') : '';
    panel.innerHTML = `<form id="inspectionForm">${optionLayout(tool)}${formSettings(tool)}
      ${referenceEditor()}
      <p class="mini-hint">${esc(tool.hint)}</p><p class="status-line" id="selectionStatus">${esc(status())}</p>
      <div class="actions">
       <button class="button primary" type="submit" ${disabled}>${primary}</button>
       ${checkButton}
       ${input.kind === 'ruler' ? button('Add segment','ruler-segment') : ''}
       ${canSample ? button('Use sample marks','demo-capture') : ''}
      </div></form>`;
    const form = activeForm();
    form.onsubmit = act(() => executeTool(false));
    form.oninput = () => { input.values = collect(form); };
    wireReferenceEditor(form);
    paintAdoptionBanner();
    if (form.elements.other_id) form.elements.other_id.onchange = () => {
      input.values = collect(form);
      input.second = input.values.other_id || null;
      input.points.second = [];
      delete input.regions['second-sample'];
      delete input.regions['second-reference'];
      delete input.extra.second_region;
      delete input.extra.second_reference;
      input.patches = input.patches.filter((patch) => patch.photo !== 'second');
      input.pairs = [];
      input.pendingPair = null;
      if (!input.second) input.side = 'first';
      invalidate();
      render();
    };
    actions(form, (kind) => {
      input.values = collect(form);
      if (kind === 'side-first' || kind === 'side-second') {
        if (kind === 'side-second' && !input.second) throw new Error('Choose a second photograph first.');
        input.side = kind.slice(5);
        render();
      } else if (kind.startsWith('capture-')) {
        input.capture = kind.slice(8);
        render();
      } else if (kind === 'ruler-segment') {
        addRuler();
        render();
      } else if (kind === 'demo-capture') {
        demoMarks();
      } else if (kind === 'check-incoming') {
        checkIncoming().catch((error) => notice(error.message, true));
      } else if (kind === 'add-ref-code') {
        const field = el('newRefCode');
        const code = String(field?.value || '').trim();
        if (!code) throw new Error('Enter the printed reference-card number.');
        input.refCodes = input.refCodes || [];
        if (!input.refCodes.includes(code)) input.refCodes.push(code);
        render();
      } else if (kind.startsWith('clear-card-')) {
        const rest = kind.slice('clear-card-'.length);
        const dash = rest.indexOf('-');
        const patchIndex = Number(rest.slice(0, dash));
        const code = rest.slice(dash + 1);
        const patch = input.patches[patchIndex];
        if (patch) { delete patch.cards?.[code]; delete patch.ticks?.[code]; }
        render();
      } else if (kind.startsWith('view-patch-')) {
        const patch = input.patches[Number(kind.slice('view-patch-'.length))];
        if (patch?.photo_id) { input.first = patch.photo_id; input.side = 'first'; render(); }
      }
    });
  }

  function wireReferenceEditor(form) {
    if (input.kind !== 'shade-groups' && input.kind !== 'shade') return;
    form.querySelectorAll('[data-remove-code]').forEach((node) => {
      node.onclick = () => {
        const index = Number(node.dataset.removeCode);
        const removed = input.refCodes[index];
        input.refCodes.splice(index, 1);
        for (const patch of input.patches) {
          delete patch.cards?.[removed];
          delete patch.ticks?.[removed];
        }
        render();
      };
    });
    form.querySelectorAll('[data-card-patch]').forEach((node) => {
      node.onclick = () => {
        const patchIndex = Number(node.dataset.cardPatch);
        const code = node.dataset.cardCode;
        const patch = input.patches[patchIndex];
        if (!patch) return;
        input.cardTarget = {patchIndex, code};
        if (patch.photo_id && patch.photo_id !== input.first) {
          input.first = patch.photo_id;
          input.side = 'first';
        }
        notice(`Drag the box for reference card #${code} on this photo.`);
        render();
      };
    });
    form.querySelectorAll('[data-tick-patch]').forEach((node) => {
      node.onchange = () => {
        const patch = input.patches[Number(node.dataset.tickPatch)];
        if (!patch) return;
        patch.ticks = patch.ticks || {};
        patch.ticks[node.dataset.tickCode] = node.checked;
      };
    });
    form.querySelectorAll('[data-patch-label]').forEach((node) => {
      node.oninput = () => {
        const patch = input.patches[Number(node.dataset.patchLabel)];
        if (patch) patch.label = node.value;
      };
    });
  }

  function paintAdoptionBanner() {
    const host = el('adoptedBanner');
    if (!host) return;
    const adoption = input.adoption;
    if (!adoption) {
      host.innerHTML = '<p class="mini-text">No adopted Shade groups plan on this roll yet.</p>';
      return;
    }
    const groups = adoption.groups || [];
    host.innerHTML = `<p class="status-line"><b>Adopted ${esc(adoption.strategy || '')} plan</b>
      · ΔE limit ${show(adoption.tolerance)} · ${groups.length} group(s)</p>
      <div class="adopted-groups">${groups.map((group) =>
        `<span class="adopted-chip">G${esc(group.index)} · card #${esc(group.reference_code)} · ${(group.members || []).length} swatch(es) · worst ${show(group.diameter)}</span>`).join('')}</div>
      ${input.kind === 'shade' ? '<p class="mini-hint">Draw the incoming swatch (and its adopted-number card), then “Check next swatch vs adopted groups”.</p>' : ''}`;
  }

  let adoptionSerial = 0;
  async function refreshAdoptionBanner() {
    if (!app.data || !['shade', 'shade-groups'].includes(input.kind)) return;
    const serial = ++adoptionSerial;
    try {
      const data = await api(app.path('/shade-groups/adopted'));
      if (serial !== adoptionSerial) return;
      input.adoption = data.adoption ? {...data.adoption, id:data.id} : null;
      paintAdoptionBanner();
    } catch { /* adoption is optional */ }
  }

  async function adoptCurrent(strategy) {
    const data = requestData();
    if (!data) return;
    const adopted = await api(app.path('/shade-groups/adopt'), 'POST', {...data, strategy});
    input.adoption = adopted.adoption ? {...adopted.adoption, id:adopted.id} : adopted;
    paintAdoptionBanner();
    await app.refresh(false);
    notice(`Adopted the ${strategy} Shade groups plan.`);
  }

  async function checkIncoming() {
    if (!input.patches.length) throw new Error('Draw the incoming swatch box first.');
    if (!input.adoption) {
      try {
        const current = await api(app.path('/shade-groups/adopted'));
        input.adoption = current.adoption ? {...current.adoption, id:current.id} : null;
      } catch { /* handle below */ }
    }
    if (!input.adoption) throw new Error('Adopt a Shade groups plan before checking the next swatch.');
    const full = requestData();
    const patch = input.patches[input.patches.length - 1];
    const codes = input.refCodes || [];
    const references = codes
      .filter((code) => Array.isArray(patch.cards?.[code]) && patch.ticks?.[code] !== false)
      .map((code) => ({code, region:patch.cards[code], photo_id:patch.photo_id || input.first}));
    const body = {
      adoption_id: input.adoption.id,
      tolerance: full.tolerance,
      photo_id: patch.photo_id || input.first,
      candidate: {
        label: patch.label || 'Incoming sample',
        region: patch.region,
        photo_id: patch.photo_id || input.first,
        references,
        eligible_references: references.map((item) => item.code),
      },
    };
    const result = await api(app.path('/shade-groups/check'), 'POST', body);
    input.checkResult = result;
    input.result = result;
    input.saved = null;
    renderResult();
    notice(`Incoming swatch: ${result.status}.`);
  }

  function addRuler(strict = true) {
    const data = input.values;
    const [first, second] = input.points.first;
    if (!first || !second) {
      if (strict) throw new Error('Mark both ends of the ruler.');
      return;
    }
    if (!data.length_mm || data.length_mm <= 0) throw new Error('Enter the known ruler length.');
    input.ruler.push({first, second, length_mm:data.length_mm});
    input.points.first = [];
  }

  function demoMarks() {
    const sample = app.demoPreset(input.kind);
    if (!sample) return;
    resetMarks();
    const {photo, second, region, second_region, reference_region, second_reference, points,
      second_points, left_point, right_point, pairs, patches, ...values} = sample;
    input.first = photo;
    input.second = second || null;
    input.side = 'first';
    for (const [key, rect] of [
      ['first-sample',region], ['second-sample',second_region], ['first-reference',reference_region],
      ['second-reference',second_reference],
    ]) if (rect) input.regions[key] = rect;
    input.points = {first:points || [], second:second_points || []};
    input.endpoints = left_point && right_point ? [left_point, right_point] : [];
    input.pairs = pairs || [];
    input.patches = (patches || []).map((patch) => ({cards:{}, ticks:{}, ...patch}));
    input.values = values;
    render();
  }

  function requestData() {
    const form = activeForm();
    if (!form.reportValidity()) return null;
    input.values = collect(form);
    const data = {...input.values, ...input.extra, photo_id:input.first};
    if (input.second && tools[input.kind].pair) data.other_id = input.second;
    if (input.regions['first-sample']) data.region = input.regions['first-sample'];
    if (input.regions['second-sample']) data.second_region = input.regions['second-sample'];
    if (input.regions['first-reference']) data.reference_region = input.regions['first-reference'];
    if (input.regions['second-reference']) data.second_reference = input.regions['second-reference'];
    if (input.points.first.length) data.points = input.points.first;
    if (input.points.second.length) data.second_points = input.points.second;
    if (input.pairs.length) data.pairs = input.pairs;
    if (input.patches.length) {
      data.patches = input.patches.map((patch, index) => {
        const codes = input.refCodes || [];
        const boxed = codes.filter((code) => Array.isArray(patch.cards?.[code]));
        const ticked = boxed.filter((code) => patch.ticks?.[code] !== false);
        const payload = {
          region: patch.region,
          photo: patch.photo || 'first',
          photo_id: patch.photo_id || input.first,
          label: patch.label || `Swatch ${index + 1}`,
        };
        // Only send card evidence when the user actually boxed a card, so an
        // ordinary Shade groups run keeps the legacy pairwise grouping.
        if (boxed.length) {
          payload.references = boxed.map((code) => ({
            code, region: patch.cards[code], photo: patch.photo || 'first',
            photo_id: patch.photo_id || input.first,
          }));
          payload.eligible_references = ticked;
        }
        return payload;
      });
    }
    if (input.endpoints.length === 2) [data.left_point,data.right_point] = input.endpoints;
    if (input.point) data.point = input.point;
    return data;
  }

  async function executeTool(save) {
    const data = requestData();
    if (!data) return;
    if (input.kind === 'ruler') {
      addRuler(false);
      if (!input.ruler.length) throw new Error('Mark a ruler segment before saving.');
      const current = await api(`/api/photos/${input.first}`);
      await api(`/api/photos/${input.first}/calibration`, 'PUT', {
        anchors:input.ruler, revision:current.calibration?.revision ?? 0, label:data.label,
      });
      input.ruler = [];
      invalidate();
      await app.refresh(false);
      notice('Original photograph ruler saved.');
      return;
    }
    if (input.kind === 'defect') {
      if (!data.region) throw new Error('Draw the defect box on the photograph.');
      const newDefect = await api(app.path('/defects'), 'POST', data);
      await app.refresh(false);
      notice(`Defect “${newDefect.label}” added to the register.`);
      return;
    }
    const token = ++input.revision;
    const currentKind = input.kind;
    if (currentKind === 'loupe') {
      if (!input.point) throw new Error('Click a point in the original image.');
      const point = await api(`/api/photos/${input.first}/point`, 'POST', data);
      if (token !== input.revision) return;
      const [x,y] = input.point;
      input.result = {
        headline:'Original pixel',
        metrics:{'Source X':x,'Source Y':y,'RGB':point.rgb,'Roll position (mm)':point.roll_mm,'Median neighborhood':point.take_median_rgb},
        loupe:`/api/photos/${input.first}/loupe.png?x=${x}&y=${y}&radius=${data.radius_px}&view=${data.view}&grid=1`,
      };
      renderResult();
      return;
    }
    const fetched = await api(app.path(`/${save ? 'measurements' : 'analyze'}/${currentKind}`), 'POST', data);
    if (token !== input.revision) return;
    input.result = save ? fetched.result : fetched;
    input.saved = save ? fetched : null;
    if (save) { await app.refresh(false); notice('Inspection and source positions saved.'); }
    render();
  }

  function shadePlanBlock(result) {
    if (input.kind !== 'shade-groups' || !result.plans) return '';
    const plans = Array.isArray(result.plans) ? result.plans : (result.plan_options || []);
    const cards = plans.map((plan) => {
      const title = plan.strategy === 'tight' ? 'Tight worst-difference version' : 'One big shippable group';
      const groups = (plan.groups || []).map((group) => `<li>
          <b>G${esc(group.index)}</b> · card #${esc(group.reference_code ?? '—')} ·
          ${(group.members || []).map((name) => esc(name)).join(', ')}
          <span class="mini-text">worst ΔE ${show(group.diameter)}</span></li>`).join('');
      return `<article class="plan-card ${esc(plan.strategy)}">
        <header><h4>${esc(title)}</h4>
          <span class="pill">${esc(plan.group_count)} groups · largest ${esc(plan.largest_group)} · worst ${show(plan.worst_diameter)}</span>
        </header>
        <ul class="plan-groups">${groups}</ul>
        <div class="actions">${button(`Adopt ${plan.strategy} plan`, `adopt-${plan.strategy}`, 'primary compact')}</div>
      </article>`;
    }).join('');
    return `<details open class="shade-plans"><summary>Reference-evidenced plans (same group count)</summary>
      <div class="plan-grid">${cards}</div>
      <p class="mini-hint">A group only joins swatches sharing one ticked, photographed card number, with every corrected pairwise ΔE00 inside the limit.</p>
    </details>`;
  }

  function shadeCheckBlock(result) {
    if (!result.groups || result.approved_groups_changed === undefined) return '';
    const bilingual = result.status === 'pending' ? 'Pending · 待定 — passes every adopted group'
      : result.status === 'separate' ? 'Separate · 单列 — passes no adopted group'
      : `Matched — fits group ${(result.passing_groups || []).join(', ')}`;
    const rows = result.groups.map((group) => [
      `G${esc(group.index)} · #${esc(group.reference_code ?? '—')}`,
      group.eligible_reference === false ? badge('no card evidence')
        : `${show(group.worst_delta_e)} / ${show(result.limit)}`,
      badge(group.passed ? 'within' : 'outside'),
      (group.member_checks || []).map((check) =>
        `<span class="mini-text">${esc(check.member)} ${show(check.delta_e)}${check.within ? ' ✓' : ' ✗'}</span>`).join('<br>'),
    ]);
    return `<div class="shade-check-result">
      <h4 class="status-${esc(result.status)}">${esc(bilingual)}</h4>
      <p class="mini-hint">${esc(result.message || '')} Approved batches were not modified.</p>
      ${table(['Adopted group', 'Worst ΔE vs all samples', 'Verdict', 'Member checks'], rows)}
    </div>`;
  }

  function shadeLegacyGroups(result) {
    if (!Array.isArray(result.groups) || !result.groups.length || result.plans) return '';
    const rows = result.groups.map((group) => [
      esc(group.reference ?? ''),
      (group.members || []).map((name) => esc(name)).join(', '),
      (group.swatches || []).map((n) => `#${n}`).join(' '),
      show(group.diameter),
    ]);
    return `<details open class="shade-plans"><summary>Compatible shade groups</summary>
      ${table(['Reference', 'Members', 'Swatches', 'Diameter'], rows)}</details>`;
  }

  function additional(result) {
    if (input.kind === 'anomaly' && result.components?.length) {
      const nodes = result.components.slice(0, 6).map((item) => [
        show(item.candidate), show(item.area_px), show(item.contrast_p90),
        input.saved ? button('Review','register-candidate-' + item.candidate) : '',
      ]);
      return `<details open><summary>Contrast candidates</summary>${table(['#','Area (px²)','Contrast',''],nodes)}</details>`;
    }
    if (result.approved_groups_changed === false) return shadeCheckBlock(result);
    if (input.kind === 'shade-groups') {
      return shadePlanBlock(result) + shadeLegacyGroups(result) + shadeComparisons(result);
    }
    return shadeComparisons(result);
  }

  function shadeComparisons(result) {
    if (result.comparisons) {
      return `<details open><summary>Compared swatches</summary>${table(['Swatch','ΔE00','Read'], result.comparisons.map((item) =>
        [esc(item.label),show(item.delta_e),badge(item.verdict)]))}</details>`;
    }
    return '';
  }

  function resultActions() {
    if (input.kind === 'loupe') return '';
    if (input.result?.approved_groups_changed === false) {
      return button('Open Shade groups', 'goto-shade-groups', 'secondary compact')
        + button('Re-check', 'recheck-incoming', 'primary compact');
    }
    if (!input.saved) return button('Save inspection','save','primary compact');
    const id = input.saved.id;
    const base = app.path(`/measurement/${id}`);
    const variable = mapKinds.includes(input.kind) || input.kind === 'registration'
      ? button('Open evidence view','extra-image','secondary compact') : '';
    return variable + link('Figure PNG',base + '/figure.png') + link('CSV',base + '/export.csv')
      + (lookupKinds.includes(input.kind) ? button('Read a position','lookup') : '')
      + button('Delete saved','delete-measure','danger compact');
  }

  function renderResult() {
    const panel = el('resultBox');
    if (!input.result) {
      panel.innerHTML = '';
      renderChart(el('chartBox'), null);
      return;
    }
    const result = input.result;
    panel.innerHTML = `<div>
      <h3>${esc(result.headline || tools[input.kind].name)}</h3>
      ${metricCards(result.metrics)}
      ${result.warnings?.length ? `<ul class="tool-warnings">${result.warnings.map((item) => `<li>${esc(item)}</li>`).join('')}</ul>` : ''}
      ${additional(result)}
      ${result.loupe ? `<img class="fit-image" alt="Native-pixel loupe" src="${esc(result.loupe)}">` : ''}
      <div class="actions after">${resultActions()}</div></div>`;
    renderChart(el('chartBox'), result);
    actions(panel, (kind) => {
      if (kind === 'save') return executeTool(true);
      if (kind === 'extra-image') return extraImage();
      if (kind === 'lookup') return lookupDialog();
      if (kind === 'delete-measure') return deleteDialog();
      if (kind === 'goto-shade-groups') return selectTool('shade-groups');
      if (kind === 'recheck-incoming') return checkIncoming();
      if (kind === 'adopt-shipping' || kind === 'adopt-tight') {
        return adoptCurrent(kind.slice('adopt-'.length));
      }
      if (kind.startsWith('register-candidate-')) return candidateDialog(Number(kind.slice(19)));
    });
  }

  function extraImage() {
    const id = input.saved.id;
    const base = app.path(input.kind === 'registration' ? `/registration/${id}/preview` : `/measurement/${id}/map.png`);
    const canClick = ['registration','rectify'].includes(input.kind);
    const kind = input.kind;
    const evidence = input.result;
    const title = kind === 'registration' ? 'Registered photo overlap' : evidence.headline;
    let choice;
    if (kind === 'registration') choice = select('view','View','overlap',['overlap','split','first','second'],{full:true});
    if (kind === 'surface') choice = select('view','Tile value','count',['count','contrast','pill'],{full:true});
    if (kind === 'rectify') choice = select('view','Sampling','linear',['nearest','linear','cubic'],{full:true});
    const panel = modal(title, `<form>${choice ? fields([choice]) : ''}</form>
       <img class="fit-image" id="evidenceMap" src="${base}" alt="Inspection image">
       <div id="mapReadout"></div>`);
    const picture = el('evidenceMap');
    panel.querySelector('select')?.addEventListener('change', (event) => {
      const parameter = kind === 'registration' ? 'mode' : kind === 'surface' ? 'style' : 'sampler';
      picture.src = base + '?' + parameter + '=' + event.target.value;
    });
    if (canClick) picture.addEventListener('click', act(async (event) => {
      const {left,top,width,height} = picture.getBoundingClientRect();
      const x = (event.clientX - left) / width, y = (event.clientY - top) / height;
      let address, point;
      if (kind === 'registration') {
        const [a,b,c,d] = evidence.canvas;
        point = [a + Math.min(c-a-1, Math.floor(x*(c-a))), b + Math.min(d-b-1, Math.floor(y*(d-b)))];
        address = app.path(`/registration/${id}/point`);
      } else {
        point = [Math.min(evidence.size[0]-1, x*evidence.size[0]), Math.min(evidence.size[1]-1, y*evidence.size[1])];
        address = app.path(`/measurement/${id}/lookup`);
      }
      const data = await api(address,'POST',{point});
      el('mapReadout').innerHTML = `<pre class="pretty">${esc(JSON.stringify(data,null,2))}</pre>`;
    }));
  }

  function lookupDialog() {
    const id = input.saved.id;
    const choices = input.kind === 'rectify' ? [number('x','Rectified X',0,{min:0}),number('y','Rectified Y',0,{min:0})]
      : input.kind === 'bow' ? [number('x','Original X',0,{min:0})] : [number('position_px','Distance along profile (px)',0,{min:0})];
    const panel = modal('Read the source position', `<form>${fields(choices)}<button class="button primary" type="submit">Read position</button></form><pre class="pretty" id="lookupResult"></pre>`);
    panel.querySelector('form').onsubmit = act(async (event) => {
      const data = collect(event.currentTarget);
      if (input.kind === 'rectify') data.point = [data.x,data.y];
      const result = await api(app.path(`/measurement/${id}/lookup`),'POST',data);
      el('lookupResult').textContent = JSON.stringify(result,null,2);
    });
  }

  function deleteDialog() {
    const entry = input.saved;
    const panel = modal('Delete saved inspection', `<p class="mini-text">${esc(entry.label)}</p>${button('Delete inspection','confirm','danger')}`);
    actions(panel, async () => {
      await api(app.path(`/measurement/${entry.id}`),'DELETE',{revision:entry.revision});
      panel.closest('dialog').close();
      invalidate();
      await app.refresh(false);
      notice('Saved inspection deleted.');
    });
  }

  function candidateDialog(index) {
    const entry = input.saved;
    const box = input.result.components[index - 1];
    if (!box) throw new Error('This candidate is no longer visible.');
    const controls = tools.defect.fields;
    const panel = modal('Register a contrast candidate', `<form>${fields(controls,{label:`Contrast candidate ${index}`})}
      <button class="button primary" type="submit">Mark defect</button></form>`);
    panel.querySelector('form').onsubmit = act(async (event) => {
      await api(app.path('/defects'),'POST',{
        ...collect(event.currentTarget), photo_id:input.first, measurement_id:entry.id, candidate:index,
      });
      panel.closest('dialog').close();
      await app.refresh(false);
      notice('Contrast candidate marked for review.');
    });
  }

  function openSaved(entry) {
    selectTool(entry.kind, false);
    const data = entry.request;
    input.first = entry.photo_id;
    input.second = entry.other_id;
    input.values = data;
    input.result = entry.result;
    input.saved = entry;
    input.regions = {};
    if (data.region) input.regions['first-sample'] = data.region;
    if (data.second_region) input.regions['second-sample'] = data.second_region;
    input.points = {first:data.points || [], second:data.second_points || []};
    input.pairs = data.pairs || [];
    input.patches = (data.patches || []).map((patch) => ({cards:{}, ticks:{}, ...patch}));
    const restoredCodes = new Set(input.refCodes || []);
    for (const patch of input.patches) {
      for (const ref of patch.references || []) {
        if (ref.code !== undefined) {
          restoredCodes.add(String(ref.code));
          if (Array.isArray(ref.region) && !patch.cards?.[ref.code]) {
            patch.cards = patch.cards || {};
            patch.cards[ref.code] = ref.region;
            patch.ticks = patch.ticks || {};
            patch.ticks[ref.code] = true;
          }
        }
      }
      for (const code of patch.eligible_references || []) restoredCodes.add(String(code));
    }
    if (restoredCodes.size) input.refCodes = Array.from(restoredCodes);
    input.adoption = entry.result?.adoption ? {...entry.result.adoption, id:entry.id} : null;
    render();
  }

  function renderSaved() {
    const records = app.data.measurements.filter((entry) => entry.photo_id === input.first);
    el('savedCount').textContent = records.length ? `${records.length} on this photo` : '';
    el('savedReadings').innerHTML = records.length
      ? records.map((entry) => `<button type="button" data-reading="${entry.id}" class="saved-reading ${entry.id === input.saved?.id ? 'active' : ''}">${esc(entry.label)}</button>`).join('')
      : '<p class="mini-text">Saved measurements will appear beside their original photo.</p>';
    el('savedReadings').querySelectorAll('[data-reading]').forEach((node) => {
      node.onclick = () => openSaved(records.find((entry) => entry.id === node.dataset.reading));
    });
  }

  function render() {
    if (!app.data) return;
    if (!rolePhoto('first')) {
      input.first = app.data.photos[0]?.id || null;
      input.side = 'first';
      resetMarks();
    }
    const photos = app.data.photos;
    const photo = current();
    el('photoCount').textContent = photos.length ? `(${photos.length})` : '';
    el('photoList').innerHTML = photos.map((item) => `<button type="button" class="photo-item ${item.id === input.first ? 'active' : ''} ${item.id === input.second ? 'second' : ''}" data-photo="${item.id}">
        <img src="/api/photos/${item.id}/image?preview=1" alt="">
        <span><b>${esc(item.label)}</b><small>${esc(fmt(item.origin_mm))} mm · ${esc(item.lane || item.capture)}</small></span></button>`).join('') ||
      '<p class="mini-text">No photos on this roll.</p>';
    el('photoList').querySelectorAll('[data-photo]').forEach((node) => {
      node.addEventListener('click', () => {
        // Shade batches collect one swatch per original photo, so switching
        // photographs must keep the boxes already drawn on the other photos.
        const keepMarks = ['shade', 'shade-groups'].includes(input.kind);
        focus(node.dataset.photo, keepMarks);
      });
    });
    el('photoName').textContent = photo?.label || 'Choose a photograph';
    el('photoTag').textContent = input.side === 'second' ? 'Second photograph' : 'Original photograph';
    el('viewerFoot').textContent = photo ? `${photo.width} × ${photo.height} original px · ${photo.capture}` : 'Original pixels';
    el('scaleStatus').textContent = photo?.calibration_revision ? `Photo ruler v${photo.calibration_revision}` : 'No ruler saved';
    el('photoDetails').hidden = !photo;
    el('photoDetails').onclick = act(() => app.photoDialog(photo));
    el('toolCategories').innerHTML = Object.keys(groups).map((category) => `<button type="button" data-group="${esc(category)}" class="${category === input.category ? 'active' : ''}">${esc(category)}</button>`).join('');
    el('toolCategories').querySelectorAll('[data-group]').forEach((node) => {
      node.onclick = () => selectTool(groups[node.dataset.group][0]);
    });
    el('toolPicker').innerHTML = groups[input.category].map((kind) =>
      `<option value="${kind}" ${kind === input.kind ? 'selected' : ''}>${esc(tools[kind].name)}</option>`).join('');
    el('toolPicker').onchange = (event) => selectTool(event.target.value);
    renderForm();
    renderSaved();
    displayMarks();
    renderResult();
    refreshAdoptionBanner();
  }

  el('clearMarks')?.addEventListener('click', () => { resetMarks(); render(); });
  el('resetDraw').onclick = () => { resetMarks(); render(); };
  el('fitView').onclick = viewer.render;
  el('toggleOverlay').onclick = (event) => {
    const enabled = viewer.toggle();
    event.currentTarget.classList.toggle('active', enabled);
    event.currentTarget.setAttribute('aria-pressed', String(enabled));
  };

  return {
    render, focus, selectTool, demoMarks,
    jump(photo, point) {
      input.first = photo;
      selectTool('loupe', false);
      input.point = point;
      render();
      if (point) executeTool(false).catch((error) => notice(error.message, true));
    },
    reset() {
      input.first = input.second = null;
      input.side = 'first';
      input.values = {};
      resetMarks();
    },
  };
}
