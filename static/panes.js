import {
  act, actions, api, badge, button, closeModal, collect, download, el, esc, fields, flag, fmt, formDialog, link,
  longText, metricCards, modal, notice, number, plain, revealBlob, select, show, spanMm, table,
} from './ui.js';

function heading(title, prompt, buttons = '') {
  return `<header class="pane-heading"><div><h2>${esc(title)}</h2><p class="lede">${esc(prompt)}</p></div>
    <div class="actions">${buttons}</div></header>`;
}
function formFrame(id, input, primary, other = '') {
  return `<form id="${id}">${fields(input)}<div class="actions after">
    <button class="button primary" type="submit">${primary}</button>${other}</div></form>`;
}
function putJson(id, value) { el(id).textContent = JSON.stringify(value,null,2); }
function rowAction(name, id) { return button(name,id); }
function readMap(actionsOut) {
  if (!actionsOut.length) return '<p class="empty">No original photo covers this coordinate.</p>';
  return table(['Photo','Original X/Y','Source'],
    actionsOut.map((row) => [esc(row.label), esc(row.coordinate.map(fmt).join(' / ')), button('Open photo','open-' + row.photo_id)]));
}

export function connectPanes(app) {
  const view = {
    defectFilter:'all', atlasTab:'coverage', atlasLane:'', atlasData:null, stock:null,
    activeProof:null, samplingPlan:null, samplingRoute:null, samplingError:'',
    replacementStation:'',
  };

  function defects() {
    const host = el('defects');
    const filtered = app.data.defects.filter((item) => view.defectFilter === 'all' || item.state === view.defectFilter);
    host.innerHTML = heading('Defect register','Confirm photo marks before they block material in the Cut room.',
      button('Mark from photo','mark','primary')) + `<div class="pane-layout reverse">
      <article class="work-card">
      <div class="section-heading"><h3>Recorded defects</h3><select id="defectFilter" aria-label="Filter defect state">
      ${['all','new','confirmed','dismissed'].map((state) => `<option value="${state}" ${view.defectFilter===state?'selected':''}>${state[0].toUpperCase()+state.slice(1)}</option>`).join('')}
      </select></div>
      ${table(['Defect','Original source','Roll position','Severity','State',''], filtered.map((defect) => [
        `<strong>${esc(defect.label)}</strong><br><span class="mini-text">${esc(defect.category)}</span>`,
        esc(defect.photo_label), esc(spanMm(defect.roll_start,defect.roll_end)), badge(defect.severity),
        badge(defect.state), button('Inspect','check-' + defect.id),
      ]), 'No defects in this view.')}</article>
      <div class="stack">
        <article class="work-card"><h3>Defect states</h3>${metricCards({
          'Marked':app.data.defects.filter((item)=>item.state==='new').length,
          'Confirmed':app.data.defects.filter((item)=>item.state==='confirmed').length,
          'Dismissed':app.data.defects.filter((item)=>item.state==='dismissed').length,
        })}</article>
        <article class="work-card"><h3>Find defects near a photo point</h3>
          ${formFrame('nearbyForm', [
            select('photo_id','Source photograph',app.data.photos[0]?.id || '',app.data.photos.map((photo)=>[photo.id,photo.label]),{full:true}),
            number('x','Original X',0,{min:0}),number('y','Original Y',0,{min:0}),
            number('distance_mm','Search radius (mm)',35,{min:.01}),
          ],'Find records')}
          <div id="nearbyList"></div></article>
      </div></div>`;
    el('defectFilter').onchange = (event) => { view.defectFilter = event.target.value; defects(); };
    el('nearbyForm').onsubmit = act(async (event) => {
      const data = collect(event.currentTarget);
      const found = await api(app.path('/nearby-defects'),'POST',{
        photo_id:data.photo_id, point:[data.x,data.y], distance_mm:data.distance_mm,
      });
      const target = el('nearbyList');
      target.innerHTML = `<p class="status-line">At ${show(found.position_mm)} mm</p>${table(['Defect','Distance',''],found.matches.map((row)=>
        [esc(row.label), show(row.distance_mm), button('Inspect','check-' + row.id)]),'No nearby records.')}`;
      actions(target,(action)=>defectDialog(action.slice(6)));
    });
    actions(host, (action) => {
      if (action === 'mark') { app.open('lab'); app.lab.selectTool('defect'); }
      if (action.startsWith('check-')) return defectDialog(action.slice(6));
    });
  }

  function defectDialog(id) {
    const defect = app.data.defects.find((row) => row.id === id);
    if (!defect) throw new Error('Defect record is no longer available.');
    const panel = modal(defect.label, `<p class="status-line">${esc(defect.photo_label)} · ${esc(spanMm(defect.roll_start,defect.roll_end))}</p>
      <img class="fit-image" alt="Original defect crop" src="${app.path(`/defects/${id}/image`)}">
      ${formFrame('reviewDefect',[
        select('state','Defect state',defect.state,['new','confirmed','dismissed']),
        select('severity','Defect severity',defect.severity,['minor','major','critical']),
        select('category','Category',defect.category,['mark','missing-thread','foreign-fibre','stain','tear','hole','other']),
        plain('label','Label',defect.label,{required:true}),longText('note','Review note',defect.note),
      ],'Save review',button('Show original','original','quiet'))}`);
    el('reviewDefect').onsubmit = act(async (event) => {
      await api(app.path(`/defects/${id}`),'PUT',{...collect(event.currentTarget),revision:defect.revision});
      closeModal();
      await app.refresh();
      notice('Defect review saved.');
    });
    actions(panel, () => {
      closeModal();
      const [x,y] = defect.rect;
      app.open('lab');
      app.lab.jump(defect.photo_id,[x,y]);
    });
  }

  function patternChoices() {
    return [['','Plain cut'],...app.data.measurements.filter((item) =>
      item.kind === 'pattern' && item.result.axis === 'along' && item.result.phase_mm !== null)
      .map((item) => [item.id, item.label])];
  }

  function stockTrack(free, length) {
    const sorted = [];
    let previous = 0;
    for (const segment of free) {
      if (previous < segment.start_mm) sorted.push([previous,segment.start_mm,'blocked']);
      sorted.push([segment.start_mm,segment.end_mm,'open']);
      previous = segment.end_mm;
    }
    if (previous < length) sorted.push([previous,length,'blocked']);
    return `<div class="position-track" aria-label="Stock availability">${sorted.map(([a,b,state]) =>
       `<button type="button" class="${state}" title="${esc(spanMm(a,b))}" style="width:${(b-a)/length*100}%" data-range="${a}|${b}"></button>`).join('')}</div>
       <div class="legend-row"><span><i style="background:#b7cb9d"></i>Available</span><span><i style="background:#cc8b66"></i>Reserved or confirmed defect</span></div>`;
  }

  async function cuts() {
    const host = el('cuts');
    if (!app.data) return;
    const rollId = app.data.roll.id;
    const stock = await api(app.path('/stock'));
    if (app.tab !== 'cuts' || app.data.roll.id !== rollId) return;
    view.stock = stock;
    const roll = app.data.roll;
    host.innerHTML = heading('Cut room','Choose a roll interval, then hold or issue the material.',
       button('New cut ticket','new-ticket','primary') + link('Issued cuts CSV',app.path('/cuts/issued.csv'),'quiet')) +
       `<div class="pane-layout">
       <div class="stack">
        <article class="work-card"><h3>Suggest a cut</h3>
         ${formFrame('cutSearch',[
           number('demand_mm','Piece length (mm)',50,{min:.5}), number('margin_mm','Trim per end (mm)',4,{min:0}),
           number('start_mm','Search from (mm)',0,{min:0}),number('end_mm','Search to (mm)',roll.length_mm,{min:0}),
           number('clearance_mm','Defect clearance (mm)',0,{min:0}),
           select('order','Suggestion order','front',[['front','Roll order'],['shortest-remnant','Less unused length']]),
           select('pattern_id','Saved print repeat','',patternChoices(),{full:true}),
         ],'Find available cuts')}
         <div id="cutSuggestions"></div>
        </article>
        <article class="work-card"><h3>Stock available</h3>${stockTrack(stock.free,roll.length_mm)}
        ${metricCards({'Available (mm)':stock.available_mm,'Longest continuous (mm)':stock.longest_available_mm,
           'Held tickets':stock.held_count,'Issued length (mm)':stock.used_mm})}
        </article>
       </div>
       <article class="work-card"><h3>Cut tickets</h3>
       ${table(['Cut','Roll interval','Piece / trim','State',''],stock.tickets.map((cut)=>[
         `<strong>${esc(cut.label)}</strong>${cut.pattern_label ? `<br><span class="mini-text">${esc(cut.pattern_label)}</span>` : ''}`,
         esc(spanMm(cut.start_mm,cut.end_mm)),`${show(cut.demand_mm)} / ${show(cut.margin_mm)} mm`,
         badge(cut.state),
         button('Ticket','ticket-'+cut.id) + (cut.state === 'draft' || cut.state === 'held' ? button('Issue','action-issue-'+cut.id) : ''),
       ]),'No cut tickets have been created.')}</article></div>`;
    el('cutSearch').onsubmit = act(cutSearch);
    host.querySelectorAll('[data-range]').forEach((control) => {
      control.onclick = () => {
        const [a,b] = control.dataset.range.split('|').map(Number);
        el('cutSearch').elements.start_mm.value = a;
        el('cutSearch').elements.end_mm.value = b;
      };
    });
    actions(host,(action)=>{
      if (action === 'new-ticket') return editTicket();
      if (action.startsWith('ticket-')) return ticketDialog(action.slice(7));
      if (action.startsWith('action-issue-')) return ticketDialog(action.slice(13),true);
    });
  }

  async function cutSearch(event) {
    const asked = collect(event.currentTarget);
    const result = await api(app.path('/cuts/suggest'),'POST',asked);
    const box = el('cutSuggestions');
    box.innerHTML = `<p class="status-line">${result.suggestions.length} suggestions${result.capped?' · result cap reached':''}</p>
      ${table(['Stock interval','Leading loss',''],result.suggestions.map((item,index)=>[
        esc(spanMm(item.start_mm,item.end_mm)),`${show(item.lead_loss_mm)} mm`,button('Draft','draft-' + index),
      ]),'No suitable interval is available.')}`;
    actions(box,(action) => {
      const item = result.suggestions[Number(action.slice(6))];
      const {start_mm,end_mm} = item;
      return editTicket(null,{...asked,start_mm,end_mm});
    });
  }

  function editTicket(record, prefill = {}) {
    const roll = app.data.roll;
    const renderControls = [
      plain('label','Cut label','',{full:true,required:true}),
      number('demand_mm','Piece length (mm)',50,{min:.5}),number('margin_mm','Trim per end (mm)',4,{min:0}),
      number('start_mm','Start on roll (mm)',0,{min:0}),number('end_mm','End on roll (mm)',58,{min:0,max:roll.length_mm}),
      select('pattern_id','Print evidence','',patternChoices(),{full:true}),longText('note','Cut notes'),
    ];
    formDialog(record?'Edit a draft cut':'New cut ticket',renderControls,record || prefill,async (data)=>{
      await api(app.path(record ? `/cuts/${record.id}` : '/cuts'),record?'PUT':'POST',
        record ? {...data,revision:record.revision} : data);
      closeModal();
      await app.refresh();
      notice('Cut ticket saved.');
    },'Save draft');
  }

  async function ticketDialog(id, issue = false) {
    const witness = await api(app.path(`/cuts/${id}/witness`));
    const ticket = witness.cut;
    const options = [];
    if (ticket.state === 'draft') options.push(['Edit draft','edit'],['Hold material','hold'],['Issue material','issue'],['Void ticket','void']);
    if (ticket.state === 'held') options.push(['Release hold','release'],['Issue material','issue'],['Void ticket','void']);
    const panel = modal(ticket.label, `
      <p class="status-line">${esc(spanMm(ticket.start_mm,ticket.end_mm))} · ${badge(ticket.state)}</p>
      ${issue ? '<p class="mini-hint">Review the interval before issuing this cut. Issued material is removed from available stock.</p>' : ''}
      ${metricCards({'Piece starts (mm)':witness.required_piece_bounds_mm[0],'Piece ends (mm)':witness.required_piece_bounds_mm[1],
         'Optional trim (mm)':witness.optional_trim_mm,'Complete source views':witness.whole_span_photo_count})}
      <div class="actions after">${options.map(([text,action])=>button(text,action,action==='issue'?'primary compact':'quiet compact')).join('')}
        ${link('Witness image',app.path(`/cuts/${id}/witness.png`))}</div>
      ${table(['Photo','Visible interval','Coverage'],witness.evidence_views.slice(0,10).map((item) => [
        esc(item.label),esc(spanMm(...item.span_mm)),`${show(item.coverage_pct)}%`,
      ]),'No calibrated view on this cut.')}
      <details><summary>Read a source pixel on this cut</summary>
      ${formFrame('cutPoint',[
        number('at_mm','Roll position (mm)',ticket.start_mm,{min:ticket.start_mm,max:ticket.end_mm}),
        number('across_pct','Across photograph (%)',50,{min:0,max:100}),
      ],'Read witness source')}<pre class="pretty" id="cutPointResult"></pre></details>`);
    panel.querySelector('form').onsubmit = act(async (event) => {
      const spot = await api(app.path(`/cuts/${id}/point`),'POST',collect(event.currentTarget));
      putJson('cutPointResult',spot);
    });
    actions(panel, async (action) => {
      if (action === 'edit') return editTicket(ticket);
      await api(app.path(`/cuts/${id}/action`),'POST',{action,revision:ticket.revision});
      closeModal();
      await app.refresh();
      notice('Cut ticket updated.');
    });
  }

  function atlasTrack(atlas) {
    return `<div class="position-track" aria-label="Photo coverage">${atlas.segments.map((segment)=>{
      const state = segment.photos.length > 1 ? 'overlap' : segment.photos.length ? 'seen' : 'unseen';
      const at = (segment.start_mm + segment.end_mm)/2;
      return `<button type="button" class="${state}" data-at="${at}" title="${esc(spanMm(segment.start_mm,segment.end_mm))} · ${segment.photos.length} photos"
        style="width:${(segment.end_mm-segment.start_mm)/atlas.length_mm*100}%"></button>`;
    }).join('')}</div><div class="legend-row">
      <span><i style="background:#96b282"></i>One photograph</span>
      <span><i style="background:#496c54"></i>Overlap</span>
      <span><i style="background:#e5e8dc"></i>Unseen</span>
    </div>`;
  }

  async function atlas() {
    const host = el('atlas');
    if (!app.data) return;
    const rollId = app.data.roll.id;
    const result = await api(app.path('/atlas') + (view.atlasLane ? '?lane=' + encodeURIComponent(view.atlasLane) : ''));
    let activeRoute = null;
    try {
      activeRoute = await api(app.path('/sampling/route'));
      if (!activeRoute.id) activeRoute = null;
    } catch { activeRoute = null; }
    if (app.tab !== 'atlas' || app.data.roll.id !== rollId) return;
    view.atlasData = result;
    view.samplingRoute = activeRoute;
    host.innerHTML = heading('Roll atlas','Travel along the physical roll and check which original photos contain the evidence.') +
      `<div class="capture-toggles" id="atlasModes">${[['coverage','Photo coverage'],['sample','Sampling route'],['grade','Lot grading']].map(([id,name])=>
      button(name,'tab-'+id,'secondary ' + (view.atlasTab === id ? 'active' : ''))).join('')}</div><div id="atlasDetail"></div>`;
    actions(el('atlasModes'),(action)=>{ view.atlasTab = action.slice(4); atlasDetail(); });
    atlasDetail();
  }

  function openSourceFrom(pointRows, id) {
    const row = pointRows.find((item) => item.photo_id === id);
    if (!row) return;
    app.open('lab');
    app.lab.jump(id,row.coordinate);
  }

  function atlasDetail() {
    for (const node of el('atlasModes').querySelectorAll('[data-action]'))
      node.classList.toggle('active',node.dataset.action === 'tab-' + view.atlasTab);
    if (view.atlasTab === 'coverage') return atlasCoverage();
    if (view.atlasTab === 'sample') return atlasSampling();
    return atlasGrade();
  }

  function atlasCoverage() {
    const result = view.atlasData;
    const {coverage} = result;
    const host = el('atlasDetail');
    host.innerHTML = `<div class="pane-layout reverse">
      <div class="stack">
       <article class="work-card"><div class="section-heading"><h3>Photographed intervals</h3>
        <select id="laneFilter" aria-label="Lane filter"><option value="">All lanes</option>
        ${result.lanes.filter(Boolean).map((lane)=>`<option ${lane===view.atlasLane?'selected':''} value="${esc(lane)}">${esc(lane)}</option>`).join('')}</select></div>
       ${atlasTrack(result)}${metricCards({'Photo coverage':coverage.seen_pct + '%','Single view (mm)':coverage.single_photo_mm,
          'Overlapping views (mm)':coverage.overlap_mm,'Unseen (mm)':coverage.unseen_mm})}</article>
       <article class="work-card"><h3>Original photo spans</h3>
        ${table(['Photo','Lane','Physical span','Origin'],result.photos.map((photo)=>[
         esc(photo.label),esc(photo.lane || '—'),photo.start_mm === null ? 'No ruler' : esc(spanMm(photo.start_mm,photo.end_mm)),
         `${show(photo.origin_mm)} mm${photo.direction<0?' · reverse':''}`,
        ]))}</article>
      </div>
      <div class="stack">
       <article class="work-card"><h3>Read a roll coordinate</h3>
       ${formFrame('atlasPoint',[number('at_mm','Roll position (mm)',0,{full:true,min:0,max:result.length_mm})],'Find original photos')}
       <label class="input-group full" for="atlasPointStation">Send a found photo to an unapproved station
         <select id="atlasPointStation" aria-label="Unapproved station to replace"></select>
       </label>
       <div id="atlasPointResult"></div>
       </article>
       <article class="work-card"><h3>Make a contact strip</h3>
       ${formFrame('stripExport',[
        number('start_mm','Start (mm)',0,{min:0}),number('end_mm','End (mm)',result.length_mm,{min:0}),
        select('view','Crop width','all',[['all','Whole photo width'],['center','Centre half']],{full:true}),
       ],'Preview strip',button('Download PNG','strip-download'))}
       <img id="stripImage" alt="Calibrated photo contact strip" class="fit-image" hidden></article>
      </div></div>`;
    el('laneFilter').onchange = act(async (event)=>{ view.atlasLane=event.target.value; await atlas(); });
    renderPointReplacementOptions();
    const pointForm = el('atlasPoint');
    const runPoint = async () => {
      const reading = await api(app.path('/atlas/point'),'POST',{...collect(pointForm),lane:view.atlasLane});
      const transformed = reading.matches.map((item)=>({photo_id:item.id,coordinate:[item.x,item.y],label:item.label}));
      el('atlasPointResult').innerHTML = transformed.length ? table(
        ['Photo','Original X/Y','Source','Replace station'],
        transformed.map((row) => [
          esc(row.label), esc(row.coordinate.map(fmt).join(' / ')),
          button('Open photo','open-' + row.photo_id),
          button('Use this shot','use-' + row.photo_id,'secondary compact'),
        ]),
      ) : '<p class="empty">No original photo covers this coordinate.</p>';
      actions(el('atlasPointResult'), async (action) => {
        if (action.startsWith('open-')) return openSourceFrom(transformed, action.slice(5));
        if (action.startsWith('use-')) {
          const select = el('atlasPointStation');
          const option = select.selectedOptions[0];
          const routeId = option?.dataset.route || view.samplingRoute?.id;
          const stationRowId = select.value;
          if (!routeId || !stationRowId) throw new Error('Adopt a route and choose an unapproved station first.');
          const photoId = action.slice('use-'.length);
          await replaceSamplingPhoto(routeId, stationRowId, photoId);
          view.atlasTab = 'sample';
          atlasDetail();
        }
      });
    };
    pointForm.onsubmit = act(runPoint);
    host.querySelectorAll('[data-at]').forEach((node)=>{ node.onclick = act(async () => {
      pointForm.elements.at_mm.value = Number(node.dataset.at).toFixed(4);
      await runPoint();
    }); });
    const strip = el('stripExport');
    const renderStrip = async (save) => {
      const file = await api(app.path('/atlas/strip'),'POST',{...collect(strip),lane:view.atlasLane},'blob');
      if (save) download(file,'roll-contact-strip.png');
      else revealBlob(el('stripImage'),file);
    };
    strip.onsubmit = act(()=>renderStrip(false));
    actions(strip,()=>renderStrip(true));
  }

  function parseGroupText(text) {
    return String(text || '').split(';').map((chunk) =>
      chunk.split(',').map((item) => Number(item.trim())).filter(Number.isInteger)).filter((group) => group.length > 1);
  }

  function samplingRequestBody(form, extra = {}) {
    const data = collect(form);
    const groups = parseGroupText(data.comparison_groups);
    if (extra.groups) groups.push(...extra.groups);
    const maxInput = form.elements?.max_per_photo;
    const maxPerPhoto = maxInput?.dataset.touched
      ? Number(data.max_per_photo || data.stations)
      : Number(data.stations);
    return {
      ...data,
      stations: Number(data.stations),
      max_per_photo: maxPerPhoto,
      defect_checks: Number(data.defect_checks || 0),
      groups,
      comparison_groups: groups,
      unique_intervals: data.unique_intervals !== false,
      ...extra,
    };
  }

  function samplingPlanTable(plan) {
    if (!plan?.stations?.length) return '<p class="empty">Build a route to see stations.</p>';
    return `<div class="table-wrap"><table class="record-table sampling-plan-table">
      <thead><tr><th>Compare</th><th>Station</th><th>Target</th><th>Original view</th><th>Actual span</th><th>Group</th><th>Alternates</th></tr></thead>
      <tbody>${plan.stations.map((station) => `
        <tr data-station="${esc(station.station)}">
          <td><input type="checkbox" class="compare-check" value="${esc(station.station)}"
             ${station.group_id ? 'checked' : ''}
             aria-label="Include station ${esc(station.station)} in comparison group"></td>
          <td><strong>${esc(station.station)}</strong> ${esc(station.type)}</td>
          <td>${show(station.aim_mm)} mm</td>
          <td>${station.chosen ? esc(station.chosen.photo_label) : badge(station.result)}</td>
          <td>${station.chosen ? esc(spanMm(...station.chosen.span_mm)) : '—'}</td>
          <td>${station.group_id ? `<span class="pill">${esc(station.group_id)}</span>` : '—'}</td>
          <td>${show(station.alternatives?.length || 0)}</td>
        </tr>`).join('')}</tbody></table></div>`;
  }

  function renderSamplingPlan(plan) {
    const host = el('samplingResult');
    if (!host) return;
    view.samplingPlan = plan;
    host.innerHTML = `${metricCards({
      Placed: `${plan.summary.placed ?? plan.summary.regular_covered}/${plan.summary.total ?? ''}`,
      'Regular views': plan.summary.regular_covered,
      'Defect views': plan.summary.defects_covered,
      'No source': plan.summary.uncovered,
      'Calibrated photos': plan.summary.calibrated_photos,
    })}
    ${(plan.warnings || []).length ? `<p class="status-line warning">${plan.warnings.map(esc).join('<br>')}</p>` : ''}
    <div class="actions">
      ${button('Group checked & replan', 'group-checked', 'secondary')}
      ${button('Adopt route', 'adopt-route', 'primary')}
    </div>
    ${samplingPlanTable(plan)}`;
    actions(host, async (action) => {
      const form = el('sampling');
      if (action === 'group-checked') {
        const checked = Array.from(host.querySelectorAll('.compare-check:checked'))
          .map((input) => Number(input.value)).filter(Number.isInteger);
        if (checked.length < 2) {
          notice('Tick at least two stations to compare under one photograph.', true);
          return;
        }
        const groups = parseGroupText(form.elements.comparison_groups?.value);
        groups.push(checked);
        if (form.elements.comparison_groups)
          form.elements.comparison_groups.value = groups.map((group) => group.join(',')).join('; ');
        const next = await api(app.path('/sampling/plan'), 'POST', samplingRequestBody(form));
        renderSamplingPlan(next);
      }
      if (action === 'adopt-route') {
        const checked = Array.from(host.querySelectorAll('.compare-check:checked'))
          .map((input) => Number(input.value)).filter(Number.isInteger);
        const requestBody = samplingRequestBody(form);
        if (checked.length >= 2) {
          const checkedSet = new Set(checked);
          const alreadyGrouped = requestBody.groups.some((group) =>
            group.length === checked.length && group.every((station) => checkedSet.has(station)));
          if (!alreadyGrouped) {
            requestBody.groups = requestBody.groups.filter(
              (group) => !group.some((station) => checkedSet.has(station)));
            requestBody.groups.push(checked);
          }
          requestBody.comparison_groups = requestBody.groups;
        }
        const route = await api(app.path('/sampling/routes'), 'POST', requestBody);
        view.samplingRoute = route;
        await renderActiveSamplingRoute();
        notice('Sampling route adopted. Verify each station before approval.');
      }
    });
  }

  function photoChoices(selected) {
    const photos = (view.atlasData?.photos || app.data?.photos || []).filter((photo) => photo.start_mm !== null);
    return photos.map((photo) =>
      `<option value="${esc(photo.id)}" ${photo.id === selected ? 'selected' : ''}>${esc(photo.label)}</option>`).join('');
  }

  async function renderActiveSamplingRoute() {
    const host = el('activeSamplingRoute');
    if (!host) return;
    if (!view.samplingRoute?.id) {
      host.innerHTML = '';
      return;
    }
    const route = view.samplingRoute;
    host.innerHTML = `<article class="work-card adopted-route" data-route-id="${esc(route.id)}">
      <div class="section-heading"><h3>Adopted route</h3>
        <span class="pill">${esc(route.approved_stations?.length || 0)} approved</span></div>
      <p class="mini-text">${esc(route.label || route.id)} · Revision ${esc(route.revision)}${route.message ? ' · ' + esc(route.message) : ''}</p>
      ${view.samplingError ? `<p class="status-line error" role="alert">${esc(view.samplingError)}</p>` : ''}
      ${(route.warnings || []).length ? `<p class="status-line warning">${route.warnings.map(esc).join('<br>')}</p>` : ''}
      <div class="table-wrap"><table class="record-table route-table">
        <thead><tr><th>Approved</th><th>Station</th><th>Photo / frame</th><th>Comparison</th><th>Replace photo</th><th></th></tr></thead>
        <tbody>${route.stations.map((station) => {
          const sid = station.station_row_id || station.id;
          const chosen = station.chosen;
          return `<tr data-station-row="${esc(sid)}" data-station-ref="${esc(station.station)}">
            <td><input type="checkbox" class="approve-check" data-station-id="${esc(sid)}"
              aria-label="Approve station ${esc(station.station)}" ${station.approved ? 'checked' : ''}></td>
            <td><strong>${esc(station.station)}</strong> ${esc(station.type)}<br>
              <span class="mini-text">target ${show(station.aim_mm)} mm</span></td>
            <td>${chosen ? `${esc(chosen.photo_label)}<br><span class="mini-text">${esc(spanMm(...chosen.span_mm))}</span>` : badge(station.result)}</td>
            <td>${station.group_id ? esc(station.group_id) : '—'}</td>
            <td><select class="replacement-photo" name="photo_id" aria-label="Replacement photo for station ${esc(station.station)}"
                ${station.approved ? 'disabled' : ''}>${photoChoices(chosen?.photo_id)}</select></td>
            <td><div class="actions compact">${station.approved
              ? button('Reopen', `unapprove-${sid}`, 'quiet compact')
              : button('Approve', `approve-${sid}`, 'primary compact') +
                button('Replace & reflow', `replace-${sid}`, 'secondary compact')}</div></td>
          </tr>`;
        }).join('')}</tbody></table></div>
      <p class="mini-text">Tip: you can also use <strong>Find original photos</strong> in Photo coverage and send a match to an unapproved station.</p>
    </article>`;

    host.querySelectorAll('.approve-check').forEach((checkbox) => {
      checkbox.onchange = act(async () => {
        const sid = checkbox.dataset.stationId;
        view.samplingError = '';
        view.samplingRoute = await api(
          app.path(`/sampling/routes/${route.id}/stations/${sid}/approval`),
          checkbox.checked ? 'POST' : 'PUT',
          {approved: checkbox.checked, revision: route.revision},
        );
        await renderActiveSamplingRoute();
        notice(checkbox.checked ? 'Station approved and locked.' : 'Station reopened.');
      });
    });
    actions(host, async (action, node) => {
      if (action.startsWith('approve-')) {
        const sid = action.slice('approve-'.length);
        view.samplingError = '';
        view.samplingRoute = await api(
          app.path(`/sampling/routes/${route.id}/stations/${sid}/approval`), 'POST',
          {approved: true, revision: route.revision},
        );
        await renderActiveSamplingRoute();
        notice('Station approved and locked.');
      }
      if (action.startsWith('unapprove-')) {
        const sid = action.slice('unapprove-'.length);
        view.samplingError = '';
        view.samplingRoute = await api(
          app.path(`/sampling/routes/${route.id}/stations/${sid}/approval`), 'PUT',
          {approved: false, revision: route.revision},
        );
        await renderActiveSamplingRoute();
      }
      if (action.startsWith('replace-')) {
        const sid = action.slice('replace-'.length);
        const row = node.closest('tr');
        const photoId = row.querySelector('.replacement-photo').value;
        await replaceSamplingPhoto(route.id, sid, photoId);
      }
    });
  }

  async function replaceSamplingPhoto(routeId, stationId, photoId) {
    view.samplingError = '';
    try {
      const route = await api(
        app.path(`/sampling/routes/${routeId}/stations/${stationId}/replace-photo`),
        'POST', {photo_id: photoId, revision: view.samplingRoute?.revision},
      );
      view.samplingRoute = route;
      view.samplingError = '';
      await renderActiveSamplingRoute();
      if (el('atlasPointStation')) renderPointReplacementOptions();
      notice(route.message || 'Photograph replaced and unapproved frames reflowed.');
      return route;
    } catch (error) {
      view.samplingError = error.message;
      if (error.details?.route) view.samplingRoute = error.details.route;
      await renderActiveSamplingRoute();
      throw error;
    }
  }

  function renderPointReplacementOptions() {
    const select = el('atlasPointStation');
    if (!select) return;
    const route = view.samplingRoute;
    const options = ['<option value="">Choose unapproved station…</option>'];
    if (route?.id) {
      for (const station of route.stations.filter((item) => !item.approved && item.station_row_id)) {
        options.push(`<option value="${esc(station.station_row_id)}" data-route="${esc(route.id)}">Station ${esc(station.station)}${station.group_id ? ' · ' + esc(station.group_id) : ''}</option>`);
      }
    }
    select.innerHTML = options.join('');
  }

  function atlasSampling() {
    const host = el('atlasDetail');
    const result = view.atlasData;
    host.innerHTML = `<div class="pane-layout"><article class="work-card"><h3>Choose sample stations</h3>
     ${formFrame('sampling',[
      number('start_mm','From (mm)',0,{min:0}),number('end_mm','To (mm)',result.length_mm,{min:0}),
      number('sample_mm','Sample length (mm)',12,{min:.5}),number('stations','Regular stations',6,{min:1}),
      number('max_per_photo','Max stations / photo',6,{min:1,max:96}),
      number('defect_checks','Defect checks',3,{min:0}),number('margin_mm','Photo-edge margin (mm)',0,{min:0}),
      plain('comparison_groups','Comparison groups','',{full:true,placeholder:'e.g. 1,2; 4,5 — or tick rows after planning'}),
      flag('unique_intervals','Do not repeat one physical interval',true),
      select('capture','Photo type','overview',[['overview','Overview only'],['all','All captures']]),
      select('mode','Prefer','coverage',[['coverage','More source margin'],['center','Closer to planned marker']]),
     ],'Make sampling route',button('Download sample sheet','sample-sheet'))}
    </article><div class="stack"><div id="activeSamplingRoute"></div>
    <article class="work-card"><h3>Sample stations</h3><div id="samplingResult" class="mini-text">Build a route to arrange overlapping photos, comparison groups, capacity and non-repeating frames.</div></article>
    </div></div>`;
    const form = el('sampling');
    form.elements.stations?.addEventListener('change', () => {
      if (form.elements.max_per_photo && (!form.elements.max_per_photo.dataset.touched))
        form.elements.max_per_photo.value = form.elements.stations.value;
    });
    form.elements.max_per_photo?.addEventListener('input', (event) => { event.target.dataset.touched = '1'; });
    form.onsubmit = act(async () => {
      const plan = await api(app.path('/sampling/plan'),'POST',samplingRequestBody(form));
      renderSamplingPlan(plan);
    });
    actions(form,async () => {
      const file = await api(app.path('/sampling/page.png'),'POST',samplingRequestBody(form),'blob');
      download(file,'sampling-stations.png');
    });
    renderActiveSamplingRoute();
    if (view.samplingPlan) renderSamplingPlan(view.samplingPlan);
  }

  function atlasGrade() {
    const host = el('atlasDetail');
    host.innerHTML = `<div class="pane-layout"><article class="work-card"><h3>Grade inspected cloth</h3>
     ${formFrame('grading',[
      select('scope','Roll scope','roll',[['roll','Current roll'],['colourway','Same mill, fabric and colourway']]),
      select('capture_filter','Evidence scope','overview',[['overview','Overview only'],['all','All calibrated views']]),
      number('max_points','Max. points / 100 m²',40,{min:0}),
      number('min_coverage_pct','Min. photo coverage (%)',25,{min:1}),
      number('min_width_mm','Min. measured width (mm)',0,{min:0}),
      number('band_mm','Grading band (mm)',300,{min:20}),
     ],'Grade observed rolls',button('Download CSV','grade-download'))}
    </article><article class="work-card"><h3>Grade sheet</h3><div id="gradingResult" class="mini-text">Grades use only the covered physical length and saved review marks.</div></article></div>`;
    const form = el('grading');
    form.onsubmit = act(async () => {
      const report = await api(app.path('/quality'),'POST',collect(form));
      el('gradingResult').innerHTML = `${metricCards({'Rolls':report.summary.roll_count,'Observed area (m²)':report.summary.observed_area_m2,
        'Credited points':report.summary.credited_points,'Points / 100 m²':report.summary.combined_points_per_100_m2})}
      ${table(['Roll','Coverage','Defects','Width','Disposition'],report.results.map((result)=>[
        esc(result.roll.code),`${show(result.coverage.percent)}%`,show(result.defects.credited_points),
        show(result.width.minimum_mm),badge(result.disposition.state) +
          `<br><span class="mini-text">${esc([...result.disposition.failed_rules,...result.disposition.review_items].join(' '))}</span>`,
      ]))}`;
    });
    actions(form,async () => {
      const file = await api(app.path('/quality.csv'),'POST',collect(form),'blob');
      download(file,'roll-grades.csv');
    });
  }

  function selectable(rows, type, selected = false) {
    if (!rows.length) return '<p class="empty">No eligible records.</p>';
    return `<div class="checklist">${rows.map((row)=>`<label><input type="checkbox" name="${type}" value="${row.id}" ${selected?'checked':''}>
      <span>${esc(row.label)}</span></label>`).join('')}</div>`;
  }

  function proof() {
    const host = el('proof');
    const data = app.data;
    host.innerHTML = heading('Paper proofs','Bind photographs, saved readings and material decisions into a printable record.') +
    `<div class="pane-layout">
     <article class="work-card"><h3>Compose a proof</h3>
       <form id="proofForm">${fields([plain('label','Proof title','',{required:true,full:true}),longText('note','Inspection note')])}
       <details open><summary>Source photos</summary>${selectable(data.photos,'photos')}</details>
       <details open><summary>Saved readings</summary>${selectable(data.measurements,'measurements')}</details>
       <details><summary>Defects</summary>${selectable(data.defects,'defects')}</details>
       <details><summary>Cut tickets</summary>${selectable(data.tickets,'tickets')}</details>
       <div class="actions after"><button class="button primary" type="submit">Save paper proof</button></div>
       </form>
     </article>
     <div class="stack">
       <article class="work-card"><h3>Saved proofs</h3>
       ${table(['Proof','Created',''],data.proofs.map((item)=>[
         `<strong>${esc(item.label)}</strong>`,esc(new Date(item.created).toLocaleString()),
         button('Preview','proof-' + item.id)+link('Download PDF',app.path(`/proofs/${item.id}/proof.pdf`)),
       ]),'No paper proofs have been saved.')}</article>
       <article class="work-card" id="proofPreview" hidden></article>
     </div></div>`;
    actions(host,(action)=>proofPreview(action.slice(6)));
    el('proofForm').onsubmit = act(async (event) => {
      const contents = new FormData(event.currentTarget);
      const body = {label:contents.get('label'),note:contents.get('note')};
      for (const name of ['photos','measurements','defects','tickets']) body[name]=contents.getAll(name);
      const made = await api(app.path('/proofs'),'POST',body);
      await app.refresh();
      await proofPreview(made.id);
      notice('Paper proof saved from selected records.');
    });
  }

  async function proofPreview(id, active = 1) {
    const address = app.path(`/proofs/${id}`);
    const entry = await api(address);
    const host = el('proofPreview');
    if (!host) return;
    host.hidden = false;
    host.innerHTML = `<div class="section-heading"><h3>${esc(entry.label)}</h3>
       <select id="proofPage" aria-label="Proof page">${Array.from({length:entry.counts.pages},(_,i)=>
         `<option value="${i+1}" ${active===i+1?'selected':''}>Page ${i+1} of ${entry.counts.pages}</option>`).join('')}</select></div>
       <div class="actions">${link('PDF',address + '/proof.pdf')}${link('Evidence index CSV',address + '/index.csv')}</div>
       <img alt="Paper proof page ${active}" id="proofImage" class="fit-image" src="${address}/page/${active}">`;
    el('proofPage').onchange = (event)=>{
      const number = event.target.value;
      const image = el('proofImage');
      image.src = address + '/page/' + number;
      image.alt = 'Paper proof page ' + number;
    };
  }

  return {
    render() {
      if (app.tab === 'defects') return defects();
      if (app.tab === 'cuts') return cuts();
      if (app.tab === 'atlas') return atlas();
      if (app.tab === 'proof') return proof();
    },
    reset() {
      view.atlasLane = '';
      view.atlasTab = 'coverage';
      view.defectFilter = 'all';
      view.samplingPlan = null;
      view.samplingRoute = null;
      view.samplingError = '';
      view.replacementStation = '';
    },
  };
}
