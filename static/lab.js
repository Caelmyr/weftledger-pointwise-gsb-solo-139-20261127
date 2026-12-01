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

  const patchKinds = ['splice-patch', 'splice-patch-check'];

  function mode() {
    const type = tools[input.kind].draw;
    if (type === 'bow') return input.capture === 'sample' ? 'region' : 'point';
    return ['points','single','pairs'].includes(type) ? 'point' : 'region';
  }

  function relevantResult(photo) {
    if (!input.result || !photo) return [];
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
      if ((patch.photo || 'first') === input.side) shapes.push({
        type:'rect', rect:patch.region,
        label:input.kind === 'splice-patch-check' ? `Reflection ${index + 1}` : (patch.label || `Swatch ${index + 1}`),
      });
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
    if (input.kind === 'splice-patch') {
      const readings = app.data?.measurements.filter((entry) =>
        entry.kind === 'splice' && entry.photo_id === input.first) || [];
      return readings.length ? 'Saved splice reading chosen' : 'Choose a saved splice reading';
    }
    if (type === 'pairs') return `${input.pairs.length} matched pairs${input.pendingPair ? ' · choose the corresponding point on the second photo' : ''}`;
    if (type === 'patches') return input.kind === 'splice-patch-check'
      ? `${input.patches.length} reflection ${input.patches.length === 1 ? 'box' : 'boxes'} held pending`
      : `${input.patches.length} swatches selected`;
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
      if (input.patches.length >= 16) { notice('Use up to 16 swatches.', true); return; }
      input.patches.push({region:raw, photo:input.side});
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
    if (input.kind === 'splice-patch') {
      const readings = app.data.measurements.filter((entry) =>
        entry.kind === 'splice' && entry.photo_id === input.first);
      main += fields([select('measurement_id', 'Saved splice reading',
        input.values.measurement_id || readings[0]?.id || '',
        readings.length ? readings.map((entry) => [entry.id, entry.label]) : [['','No splice reading on this photo']],
        {full:true})]);
      const chosen = readings.find((entry) => entry.id === input.values.measurement_id) || readings[0];
      const widthList = input.values.widths_mm || '20,25,30,35,40,45,50,60';
      if (chosen) {
        const over = chosen.result.metrics?.['Over limit'];
        main += `<p class="mini-hint">Saved reading: ${esc(chosen.label)} · ${show(widthList)} mm stock · ` +
          `${over === null || over === undefined ? 'gap limit not set on the reading' : `${show(over)} band(s) over the stored limit`}</p>`;
      }
      main += fields([plain('label','Order label', input.values.label || 'Splice patch order', {full:true})]);
    }
    if (input.kind === 'splice-patch-check') {
      const orders = app.data.measurements.filter((entry) => entry.kind === 'splice-patch');
      main += fields([select('measurement_id', 'Adopted patch order',
        input.values.measurement_id || orders[0]?.id || '',
        orders.length ? orders.map((entry) => [entry.id, entry.label]) : [['','No saved patch order']],
        {full:true})]);
      const chosen = orders.find((entry) => entry.id === input.values.measurement_id) || orders[0];
      if (chosen?.result?.plans?.length) {
        const plans = chosen.result.plans;
        main += fields([select('plan', 'Order plan to verify', input.values.plan || chosen.result.selected_plan || '',
          plans.map((plan) => [plan.code,
            `${plan.code} · ${plan.pieces} strip${plan.pieces === 1 ? '' : 's'} · ${fmt(plan.area_mm2)} mm²`]), {full:true})]);
      }
      main += fields([plain('label','Trial lay label', input.values.label || 'Trial lay', {full:true})]);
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
    if (['ruler','defect','loupe', ...patchKinds].includes(input.kind)) {
      return fields(options, input.values);
    }
    options.push(plain('label','Inspection label','', {full:true}));
    return fields(options, input.values);
  }

  function renderForm() {
    const panel = el('toolForm');
    const tool = tools[input.kind];
    const primary = input.kind === 'ruler' ? 'Save ruler' : input.kind === 'defect' ? 'Mark defect'
      : input.kind === 'loupe' ? 'Read pixel'
      : input.kind === 'splice-patch' ? 'Order bands'
      : input.kind === 'splice-patch-check' ? 'Check trial lay' : 'Run inspection';
    const canSample = Boolean(app.demoPreset(input.kind));
    const disabled = input.first ? '' : 'disabled';
    panel.innerHTML = `<form id="inspectionForm">${optionLayout(tool)}${formSettings(tool)}
      <p class="mini-hint">${esc(tool.hint)}</p><p class="status-line" id="selectionStatus">${esc(status())}</p>
      <div class="actions">
       <button class="button primary" type="submit" ${disabled}>${primary}</button>
       ${input.kind === 'ruler' ? button('Add segment','ruler-segment') : ''}
       ${canSample ? button('Use sample marks','demo-capture') : ''}
      </div></form>`;
    const form = activeForm();
    form.onsubmit = act(() => executeTool(false));
    form.oninput = () => { input.values = collect(form); };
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
      }
    });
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
    input.patches = patches || [];
    input.values = values;
    render();
  }

  function requestData() {
    const form = activeForm();
    if (!form.reportValidity()) return null;
    input.values = collect(form);
    const data = {...input.values, ...input.extra, photo_id:input.first};
    if (input.kind === 'splice-patch' && !data.measurement_id) throw new Error('Save a splice gap reading on this photo first.');
    if (input.kind === 'splice-patch-check') {
      if (!data.measurement_id) throw new Error('Choose the adopted patch order to check.');
      if (input.patches.length) data.patches = input.patches.map((patch) => ({region:patch.region}));
      return data;
    }
    if (input.second && tools[input.kind].pair) data.other_id = input.second;
    if (input.regions['first-sample']) data.region = input.regions['first-sample'];
    if (input.regions['second-sample']) data.second_region = input.regions['second-sample'];
    if (input.regions['first-reference']) data.reference_region = input.regions['first-reference'];
    if (input.regions['second-reference']) data.second_reference = input.regions['second-reference'];
    if (input.points.first.length) data.points = input.points.first;
    if (input.points.second.length) data.second_points = input.points.second;
    if (input.pairs.length) data.pairs = input.pairs;
    if (input.patches.length) data.patches = input.patches;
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

  function additional(result) {
    if (input.kind === 'anomaly' && result.components?.length) {
      const nodes = result.components.slice(0, 6).map((item) => [
        show(item.candidate), show(item.area_px), show(item.contrast_p90),
        input.saved ? button('Review','register-candidate-' + item.candidate) : '',
      ]);
      return `<details open><summary>Contrast candidates</summary>${table(['#','Area (px²)','Contrast',''],nodes)}</details>`;
    }
    if (result.comparisons) {
      return `<details open><summary>Compared swatches</summary>${table(['Swatch','ΔE00','Read'], result.comparisons.map((item) =>
        [esc(item.label),show(item.delta_e),badge(item.verdict)]))}</details>`;
    }
    if (input.kind === 'splice-patch' && result.plans?.length) {
      const choices = result.plans.length > 1
        ? `<p class="mini-hint">More than one actual size is available. Choose one here, then order bands again to adopt it.</p>
          <div class="actions after">${result.plans.map((plan) =>
            button(`${plan.code} · ${plan.pieces} strip${plan.pieces === 1 ? '' : 's'} · ${fmt(plan.area_mm2)} mm²`,
              'pick-plan-' + plan.code, plan.code === result.selected_plan ? 'primary compact' : 'quiet compact')).join('')}</div>`
        : '';
      return `${choices}<details open><summary>Stock plans (each strip is one fixed-width run)</summary>${table(
        ['Plan','Strips','Original covered','Strips and placement'],
        result.plans.map((plan) => [
          `${plan.code}${plan.tradeoff ? ' · fewer pieces, more cover' : ''}${plan.cheapest_cover && result.plans.length > 1 ? ' · least cover' : ''}`,
          show(plan.pieces), `${fmt(plan.area_mm2)} mm²`,
          plan.strips.map((strip) => `${esc(strip.label)} ${fmt(strip.width_mm)}×${fmt(strip.length_mm)} mm · ` +
            `across ${fmt(strip.cross_span_mm[0])}–${fmt(strip.cross_span_mm[1])} · along ${fmt(strip.roll_span_mm[0])}–${fmt(strip.roll_span_mm[1])} mm`).join('<br>'),
        ]))}</details>`;
    }
    if (input.kind === 'splice-patch-check') {
      const strips = result.strips || [];
      return `<details open><summary>Return photograph reading</summary>${table(
        ['Strip','Expected','Marked across','Status'],
        strips.map((strip) => [
          esc(strip.label),
          `${fmt(strip.length_mm)} × ${fmt(strip.width_mm)} mm`,
          `${fmt(strip.coverage_pct)}%${strip.missing_runs.length ? ` · open ${strip.missing_runs.map((run) => `${fmt(run.from_mm)}–${fmt(run.to_mm)}`).join(', ')} mm` : ''}`,
          badge(strip.status),
        ]))}</details>
        ${result.errors?.length ? `<details open><summary>Open faults by strip</summary>${table(
          ['Strip','Fault','Where'], result.errors.map((item) => [esc(item.strip), esc(item.kind), esc(item.note)]))}</details>` : ''}
        ${result.pending?.length ? `<details open><summary>Pending: marked reflections</summary>${table(
          ['Strip','From','To','Note'], result.pending.map((item) => [
            esc(item.strip), fmt(item.from_mm), fmt(item.to_mm), esc(item.note || 'Marked reflection'),
          ]))}</details>` : ''}`;
    }
    return '';
  }

  function resultActions() {
    if (input.kind === 'loupe') return '';
    if (!input.saved) return button('Save inspection','save','primary compact');
    const id = input.saved.id;
    const base = app.path(`/measurement/${id}`);
    const variable = mapKinds.includes(input.kind) || input.kind === 'registration'
      ? button('Open evidence view','extra-image','secondary compact') : '';
    const recorded = (app.data.patch_lays || []).some((lay) =>
      lay.check_measurement === id && lay.plan === input.result?.plan);
    const confirmLay = input.kind === 'splice-patch-check' && input.result?.confirmed && !recorded
      ? button('Confirm trial lay','confirm-lay','primary compact') : '';
    const notes = recorded
      ? `<p class="mini-hint">A confirmed trial lay is recorded for this plan and return photo.</p>` : '';
    return notes + confirmLay + variable + link('Figure PNG',base + '/figure.png') + link('CSV',base + '/export.csv')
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
      if (kind === 'confirm-lay') return confirmLay();
      if (kind.startsWith('pick-plan-')) return pickPlan(kind.slice(10));
      if (kind === 'extra-image') return extraImage();
      if (kind === 'lookup') return lookupDialog();
      if (kind === 'delete-measure') return deleteDialog();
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

  async function pickPlan(code) {
    input.extra.plan = code;
    await executeTool(false);
    notice(`Plan ${code} shown. Save inspection to keep this choice with its real sizes and placement.`);
  }

  function confirmLay() {
    const result = input.result;
    const entry = input.saved;
    if (!entry) throw new Error('Save the trial lay check first.');
    const panel = modal('Confirm trial lay', `<p class="mini-text">Plan ${esc(result.plan)} · ` +
      `${result.strips.length} strip${result.strips.length === 1 ? '' : 's'} · ` +
      `${esc(result.original_photo_label)} → ${esc(result.return_photo_label)}</p>
      <form id="confirmLayForm">${fields([plain('label','Trial lay label', `${result.plan} trial lay`, {full:true})])}
      <div class="actions after"><button class="button primary" type="submit">Record confirmed trial lay</button></div></form>`);
    panel.querySelector('form').onsubmit = act(async (event) => {
      event.preventDefault();
      const data = collect(event.currentTarget);
      await api(app.path('/patch-lays'), 'POST', {
        label: data.label, measurement_id: entry.id, plan: result.plan,
      });
      panel.closest('dialog').close();
      await app.refresh(false);
      notice('Confirmed trial lay recorded with the original seam, adopted strips and return photo.');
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
    input.patches = data.patches || [];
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
      node.addEventListener('click', () => focus(node.dataset.photo));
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
