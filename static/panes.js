import {
  act, actions, api, badge, button, closeModal, collect, download, el, esc, fields, fmt, formDialog, link,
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
    defectFilter: 'all', atlasTab: 'coverage', atlasLane: '', atlasData: null, stock: null, activeProof: null,
    setSelection: [], setTolerance: 2, matchPlan: null, matchBusy: false,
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

  function setEligibleTickets() {
    const validPatterns = new Set(app.data.measurements
      .filter((item) => item.kind === 'pattern' && item.result?.axis === 'along'
        && item.result.phase_mm !== null && item.result.period_mm)
      .map((item) => item.id));
    return app.data.tickets.filter((ticket) =>
      ticket.state === 'draft' && ticket.pattern_id && validPatterns.has(ticket.pattern_id));
  }

  function pruneSetSelection(eligible) {
    const ids = new Set(eligible.map((ticket) => ticket.id));
    view.setSelection = view.setSelection.filter((id) => ids.has(id)).slice(0, 4);
  }

  function renderSetPickList(eligible) {
    const host = el('setPickList');
    if (!host) return;
    if (!eligible.length) {
      host.innerHTML = '<p class="empty">No draft ticket with a saved along-roll print repeat is available.</p>';
      return;
    }
    host.innerHTML = eligible.map((ticket) => {
      const order = view.setSelection.indexOf(ticket.id);
      const needed = ticket.demand_mm + 2 * ticket.margin_mm;
      return `<div class="set-pick-row${order >= 0 ? ' picked' : ''}">
        <label><input type="checkbox" data-set-check="${ticket.id}" ${order >= 0 ? 'checked' : ''}
          aria-label="Select ${esc(ticket.label)}">
        <span class="set-order">${order >= 0 ? order + 1 : '–'}</span>
        <span class="set-pick-text"><strong>${esc(ticket.label)}</strong>
          <span class="mini-text">${esc(spanMm(ticket.start_mm, ticket.end_mm))} · needs ${show(needed)} mm</span></span>
        </label>
        <span class="set-order-actions">
          ${order > 0 ? button('↑', 'set-up-' + ticket.id, 'quiet compact') : ''}
          ${order >= 0 && order < view.setSelection.length - 1 ? button('↓', 'set-down-' + ticket.id, 'quiet compact') : ''}
        </span>
      </div>`;
    }).join('');
    host.querySelectorAll('[data-set-check]').forEach((box) => {
      box.onchange = () => {
        const id = box.dataset.setCheck;
        if (box.checked) {
          if (!view.setSelection.includes(id)) view.setSelection.push(id);
          if (view.setSelection.length > 4) view.setSelection.shift();
        } else {
          view.setSelection = view.setSelection.filter((value) => value !== id);
        }
        renderSetPickList(eligible);
      };
    });
    actions(host, (action) => {
      if (action.startsWith('set-up-')) {
        const id = action.slice(7);
        const index = view.setSelection.indexOf(id);
        if (index > 0) [view.setSelection[index - 1], view.setSelection[index]] = [view.setSelection[index], view.setSelection[index - 1]];
        renderSetPickList(eligible);
      }
      if (action.startsWith('set-down-')) {
        const id = action.slice(9);
        const index = view.setSelection.indexOf(id);
        if (index >= 0 && index < view.setSelection.length - 1) {
          [view.setSelection[index + 1], view.setSelection[index]] = [view.setSelection[index], view.setSelection[index + 1]];
        }
        renderSetPickList(eligible);
      }
    });
  }

  function matchSetCard() {
    return `<article class="work-card match-set-card" id="matchSetCard">
      <h3>Continuous pattern set · trial arrangement</h3>
      <p class="mini-text">Tick 2–4 draft tickets that already reference a saved original-photo print repeat, in seam order.
        Ticket starts/ends are finding windows; finished length and both margins stay as ticketed.
        Picks share one knife cut per seam and avoid blocked cloth. Trial arrangement never edits tickets.</p>
      <div class="set-pick-list" id="setPickList"></div>
      <form id="matchSetForm">
        ${fields([
          number('tolerance_mm', 'Max flower-position difference per seam (mm)', view.setTolerance, {min: 0, step: 'any'}),
        ])}
        <div class="actions after">
          <button class="button primary" type="submit">Trial arrangement</button>
          ${button('Clear ticks', 'set-clear', 'quiet compact')}
        </div>
      </form>
    </article>`;
  }

  function planPlacementsTable(plan) {
    return table(['#', 'Ticket', 'Actual pick span', 'Finished piece', 'Lead / tail free (mm)'],
      plan.placements.map((item) => [
        item.order + 1,
        esc(item.label),
        esc(spanMm(item.start_mm, item.end_mm)),
        esc(spanMm(item.piece_start_mm, item.piece_end_mm)),
        `${show(item.lead_remnant_mm)} / ${show(item.tail_remnant_mm)}`,
      ]));
  }

  function planSeamsTable(plan, tolerance) {
    return table(['Seam', 'Knife cut (mm)', 'Flower diff (mm)', 'Limit (mm)', 'Match'],
      plan.seams.map((seam, index) => {
        const good = seam.difference_mm <= tolerance + 1e-7;
        return [
          `${index + 1} · ${esc(seam.left_source_label || 'left photo')} / ${esc(seam.right_source_label || 'right photo')}`,
          show(seam.cut_mm),
          `<strong>${show(seam.difference_mm)}</strong>`,
          show(tolerance),
          `<span class="set-seam-${good ? 'ok' : 'bad'}">${good ? 'Within tolerance' : 'Flower gap too large'}</span>`,
        ];
      }));
  }

  function planGangTrack(plan) {
    const windows = plan.placements.map((item) => item.window_mm);
    const lo = Math.min(...windows.map((pair) => pair[0]));
    const hi = Math.max(...windows.map((pair) => pair[1]));
    const span = Math.max(hi - lo, 1e-6);
    const pct = (value) => ((value - lo) / span) * 100;
    const ticks = [lo, ...plan.seam_cuts_mm, hi];
    return `<div class="gang-track" role="img" aria-label="To-scale trial positions on the roll millimetre scale">
      ${plan.placements.map((item) => {
        const w = item.window_mm;
        return `<span class="gang-window" title="Finding window ${spanMm(...w)}"
          style="left:${pct(w[0])}%;width:${Math.max(0, pct(w[1]) - pct(w[0]))}%"></span>`;
      }).join('')}
      ${plan.placements.map((item, index) => `<span class="gang-pick" title="${esc(item.label)} ${spanMm(item.start_mm, item.end_mm)}"
          style="left:${pct(item.start_mm)}%;width:${Math.max(0.4, pct(item.end_mm) - pct(item.start_mm))}%">${index + 1}</span>`).join('')}
    </div>
    <div class="gang-ticks">${[...new Set(ticks.map((value) => value.toFixed(2)))].map((text) => {
      const mm = Number(text);
      const at = pct(mm);
      const align = at <= 1 ? 'translateX(0)' : at >= 99 ? 'translateX(-100%)' : 'translateX(-50%)';
      return `<span style="left:${at}%;transform:${align}">${show(mm)}</span>`;
    }).join('')}</div>`;
  }

  function versionCard(plan, tolerance, heading, actionName, actionLabel, hint) {
    if (!plan) return '';
    return `<div class="set-version">
      <div class="section-heading"><h4>${heading}</h4>
        <button class="button primary compact" type="button" data-action="${actionName}">${actionLabel}</button></div>
      <p class="mini-text">${hint}</p>
      ${planGangTrack(plan)}
      ${metricCards({
        'Gang start (mm)': plan.base_start_mm,
        'Worst seam diff (mm)': plan.max_seam_error_mm,
        'Longest clean remnant (mm)': plan.longest_remnant_mm,
        'Total window remnant (mm)': plan.remnant_mm,
      })}
      ${planPlacementsTable(plan)}
      ${planSeamsTable(plan, tolerance)}
    </div>`;
  }

  function renderMatchResult() {
    const host = el('matchPlanResult');
    if (!host) return;
    const result = view.matchPlan;
    if (!result) { host.innerHTML = ''; return; }
    const tolerance = result.tolerance_mm ?? view.setTolerance;

    if (result.status === 'no-material') {
      host.innerHTML = `<article class="work-card"><div class="set-diagnosis material">
        <h3>Some ticket cannot find clear material</h3>
        <p class="status-line">${esc(result.reason)}</p>
        ${table(['Ticket', 'Finding window', 'Needs (mm)', 'Longest free (mm)', 'Material'],
          result.members.map((member) => [
            esc(member.label), esc(spanMm(...member.window_mm)), show(member.wanted_mm),
            show(member.longest_free_mm),
            `<span class="set-seam-${member.material_available ? 'ok' : 'bad'}">${member.material_available ? 'Available' : 'No clear run'}</span>`,
          ]))}
      </div></article>`;
      return;
    }

    if (result.status === 'seam-mismatch') {
      const best = result.versions?.seam || result.best;
      host.innerHTML = `<article class="work-card"><div class="set-diagnosis pattern">
        <h3>Flower positions do not meet at a seam</h3>
        <p class="status-line">${esc(result.reason)}</p>
        ${best ? versionCard(best, tolerance, 'Closest seam version (still over tolerance)', 'adopt-seam-disabled', 'Adopt closest version',
          'No version can be adopted until the seam difference is within the limit.') : '<p class="empty">No gang position fits the windows and blocked cloth.</p>'}
      </div></article>`;
      const disabled = host.querySelector('[data-action="adopt-seam-disabled"]');
      if (disabled) disabled.disabled = true;
      return;
    }

    const seam = result.versions?.seam;
    const remnant = result.versions?.remnant;
    host.innerHTML = `<article class="work-card"><div class="set-diagnosis ready">
      <h3>Complete set · choose a version to adopt</h3>
      <p class="status-line">${result.complete_count} valid arrangement(s). Trial has not changed any ticket.</p>
      <div class="set-versions-grid">
      ${versionCard(seam, tolerance, 'Seam-first version', 'adopt-seam', 'Adopt seam-best version', 'Minimises the worst seam flower difference, then preserves remnant.')}
      ${versionCard(remnant, tolerance, 'Remnant-first version', 'adopt-remnant', 'Adopt remnant-best version', 'Maximises the longest continuous clean remnant inside the finding windows.')}
      </div>
    </div></article>`;
    actions(host, (action) => {
      if (action === 'adopt-seam') return adoptMatchPlan('seam');
      if (action === 'adopt-remnant') return adoptMatchPlan('remnant');
    });
  }

  async function runMatchPlan() {
    const ids = view.setSelection.slice(0, 4);
    if (ids.length < 2) {
      notice('Tick at least two draft tickets in seam order.', true);
      return;
    }
    const form = el('matchSetForm');
    const asked = form ? collect(form) : {};
    view.setTolerance = Number.isFinite(asked.tolerance_mm) ? asked.tolerance_mm : 2;
    view.matchPlan = await api(app.path('/cuts/match-plan'), 'POST', {
      ticket_ids: ids, tolerance_mm: view.setTolerance,
    });
    renderMatchResult();
  }

  async function adoptMatchPlan(choice) {
    const ids = view.setSelection.slice(0, 4);
    const made = await api(app.path('/cut-sets'), 'POST', {
      ticket_ids: ids, tolerance_mm: view.setTolerance, choose: choice,
    });
    view.matchPlan = null;
    view.setSelection = [];
    closeModal();
    await app.refresh();
    notice(`Pattern set adopted (${made.members.length} tickets). Issue from any member to issue the whole set.`);
  }

  function setMembershipMap() {
    const map = new Map();
    for (const set of app.data.cut_sets || []) {
      set.members.forEach((member) => map.set(member.ticket_id, set));
    }
    return map;
  }

  function matchSetsCard(membership) {
    const sets = app.data.cut_sets || [];
    if (!sets.length) return '';
    return `<article class="work-card"><h3>Adopted pattern sets</h3>
      <p class="mini-text">An adopted set issues together from any member, at the stored actual pick positions. A conflict on one pick holds the whole set.</p>
      <div class="stack">${sets.map((set) => {
        const live = new Map(app.data.tickets.map((ticket) => [ticket.id, ticket]));
        return `<div class="set-record ${esc(set.state)}">
          <div class="section-heading"><h4>${esc(set.label)}</h4>${badge(set.state)}</div>
          <p class="mini-text">${esc(set.ticket_ids.length)} pieces · tolerance ${show(set.tolerance_mm)} mm · ${esc(set.strategy || '')} version</p>
          ${table(['Seam', 'Ticket', 'Actual pick', 'State', ''], set.members.map((member) => {
            const ticket = live.get(member.ticket_id);
            const revision = ticket?.revision ?? member.revision;
            const state = ticket?.state || set.state;
            return [
              member.seam_order + 1,
              esc(member.label),
              esc(spanMm(member.pick_start_mm, member.pick_end_mm)),
              badge(state),
              (state === 'draft' || state === 'held')
                ? button('Issue whole set', 'setissue-' + member.ticket_id, 'primary compact')
                : '',
            ];
          }))}
        </div>`;
      }).join('')}</div>
    </article>`;
  }

  async function issueSetFromRow(ticketId) {
    const ticket = app.data.tickets.find((item) => item.id === ticketId);
    if (!ticket) throw new Error('Ticket is no longer available.');
    const result = await api(app.path(`/cuts/${ticketId}/action`), 'POST', {
      action: 'issue', revision: ticket.revision,
    });
    await app.refresh();
    const count = result.set_issued?.length || 0;
    notice(count > 1 ? `Whole pattern set issued: ${count} tickets at adopted pick positions.` : 'Cut ticket issued.');
  }

  async function cuts() {
    const host = el('cuts');
    if (!app.data) return;
    const rollId = app.data.roll.id;
    const stock = await api(app.path('/stock'));
    if (app.tab !== 'cuts' || app.data.roll.id !== rollId) return;
    view.stock = stock;
    const roll = app.data.roll;
    const eligibleSets = setEligibleTickets();
    pruneSetSelection(eligibleSets);
    const membership = setMembershipMap();
    host.innerHTML = heading('Cut room','Choose a roll interval, then hold or issue the material.',
       button('New cut ticket','new-ticket','primary') + link('Issued cuts CSV',app.path('/cuts/issued.csv'),'quiet')) +
       `<div class="pane-layout">
       <div class="stack">
        ${matchSetCard()}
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
       <div class="stack">
       <article class="work-card"><h3>Cut tickets</h3>
       ${table(['Cut','Roll interval','Piece / trim','State',''],stock.tickets.map((cut)=>{
         const set = membership.get(cut.id);
         const setBadge = set ? `<br><span class="pill ready">Pattern set ${set.members.find((m)=>m.ticket_id===cut.id)?.seam_order + 1}/${set.ticket_ids.length} · ${esc(set.state)}</span>` : '';
         return [
         `<strong>${esc(cut.label)}</strong>${cut.pattern_label ? `<br><span class="mini-text">${esc(cut.pattern_label)}</span>` : ''}${setBadge}`,
         esc(spanMm(cut.start_mm,cut.end_mm)),`${show(cut.demand_mm)} / ${show(cut.margin_mm)} mm`,
         badge(cut.state),
         button('Ticket','ticket-'+cut.id) + (cut.state === 'draft' || cut.state === 'held' ? button('Issue','action-issue-'+cut.id) : ''),
       ];}),'No cut tickets have been created.')}</article>
       ${matchSetsCard(membership)}
       </div></div>
       <section id="matchPlanResult" class="match-result-wide" aria-live="polite"></section>`;
    renderSetPickList(eligibleSets);
    const matchForm = el('matchSetForm');
    if (matchForm) matchForm.onsubmit = act(runMatchPlan);
    renderMatchResult();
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
      if (action === 'set-clear') { view.setSelection = []; view.matchPlan = null; return cuts(); }
      if (action.startsWith('setissue-')) return issueSetFromRow(action.slice(9));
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
      const result = await api(app.path(`/cuts/${id}/action`),'POST',{action,revision:ticket.revision});
      closeModal();
      await app.refresh();
      if (action === 'issue' && result?.set_issued?.length > 1) {
        notice(`Whole pattern set issued: ${result.set_issued.length} tickets at adopted pick positions.`);
      } else {
        notice('Cut ticket updated.');
      }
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
    if (app.tab !== 'atlas' || app.data.roll.id !== rollId) return;
    view.atlasData = result;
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
       ${formFrame('atlasPoint',[number('at_mm','Roll position (mm)',0,{full:true,min:0,max:result.length_mm})],'Find original photos')}<div id="atlasPointResult"></div>
       </article>
       <article class="work-card"><h3>Make a contact strip</h3>
       ${formFrame('stripExport',[
        number('start_mm','Start (mm)',0,{min:0}),number('end_mm','End (mm)',result.length_mm,{min:0}),
        select('view','Crop width','all',[['all','Whole photo width'],['center','Centre half']],{full:true}),
       ],'Preview strip',button('Download PNG','strip-download'))}
       <img id="stripImage" alt="Calibrated photo contact strip" class="fit-image" hidden></article>
      </div></div>`;
    el('laneFilter').onchange = act(async (event)=>{ view.atlasLane=event.target.value; await atlas(); });
    const pointForm = el('atlasPoint');
    const runPoint = async () => {
      const reading = await api(app.path('/atlas/point'),'POST',{...collect(pointForm),lane:view.atlasLane});
      const transformed = reading.matches.map((item)=>({photo_id:item.id,coordinate:[item.x,item.y],label:item.label}));
      el('atlasPointResult').innerHTML = readMap(transformed);
      actions(el('atlasPointResult'),(action)=>openSourceFrom(transformed,action.slice(5)));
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

  function atlasSampling() {
    const host = el('atlasDetail');
    const result = view.atlasData;
    host.innerHTML = `<div class="pane-layout"><article class="work-card"><h3>Choose sample stations</h3>
     ${formFrame('sampling',[
      number('start_mm','From (mm)',0,{min:0}),number('end_mm','To (mm)',result.length_mm,{min:0}),
      number('sample_mm','Sample length (mm)',12,{min:.5}),number('stations','Regular stations',6,{min:1}),
      number('defect_checks','Defect checks',3,{min:0}),number('margin_mm','Photo-edge margin (mm)',0,{min:0}),
      select('capture','Photo type','overview',[['overview','Overview only'],['all','All captures']]),
      select('mode','Prefer','coverage',[['coverage','More source margin'],['center','Closer to planned marker']]),
     ],'Make sampling route',button('Download sample sheet','sample-sheet'))}
    </article><article class="work-card"><h3>Sample stations</h3><div id="samplingResult" class="mini-text">Build a route to see the original photo, sensor range and any missing stations.</div></article></div>`;
    const form = el('sampling');
    form.onsubmit = act(async () => {
      const plan = await api(app.path('/sampling'),'POST',collect(form));
      el('samplingResult').innerHTML = `${metricCards({'Regular views':plan.summary.regular_covered,'Defect views':plan.summary.defects_covered,
        'No source':plan.summary.uncovered,'Calibrated photos':plan.summary.calibrated_photos})}
      ${table(['Station','Target','Original view','Actual span','Alternates'],plan.stations.map((station)=>[
        `${station.station} ${esc(station.type)}`,`${show(station.aim_mm)} mm`,station.chosen ? esc(station.chosen.photo_label) : badge(station.result),
        station.chosen ? esc(spanMm(...station.chosen.span_mm)) : '—',show(station.alternatives.length),
      ]))}`;
    });
    actions(form,async () => {
      const file = await api(app.path('/sampling/page.png'),'POST',collect(form),'blob');
      download(file,'sampling-stations.png');
    });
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
      view.atlasLane = ''; view.atlasTab = 'coverage'; view.defectFilter = 'all';
      view.setSelection = []; view.matchPlan = null;
    },
  };
}
