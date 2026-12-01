import {
  act, actions, api, button, closeModal, el, esc, filename, fmt, formDialog, longText, modal, notice,
  number, plain, select, table,
} from './ui.js';
import {connectLab} from './lab.js';
import {connectPanes} from './panes.js';

const app = {
  list: [], data: null, tab: 'lab', id: null, demo: null,
  rollCounter: 0,
  path(suffix) { return `/api/rolls/${this.id}${suffix}`; },
  demoPreset(kind) {
    if (!this.demo || this.data?.roll.code !== this.demo.roll.code) return null;
    const preset = this.demo.preset_by_tool[kind];
    if (!preset) return null;
    const find = (index) => this.data.photos.find((photo) => photo.label === this.demo.photos[index]?.label)?.id;
    const photo = find(preset.photo), second = find(preset.second);
    if (!photo || (preset.second !== undefined && !second)) return null;
    return {...preset, photo, second};
  },
};

app.lab = connectLab(app);
app.panes = connectPanes(app);

function showShell() {
  const exists = Boolean(app.data);
  el('primaryNav').hidden = !exists;
  el('workspace').hidden = !exists;
  el('landing').hidden = exists;
  if (!exists) return;
  const roll = app.data.roll;
  el('rollPicker').innerHTML = app.list.map((item)=>
    `<option value="${item.id}" ${item.id===roll.id?'selected':''}>${esc(item.code)}${item.archived?' · archived':''}</option>`).join('');
  el('rollTitle').textContent = roll.fabric;
  el('rollCode').textContent = roll.code;
  el('rollSubtitle').textContent = [roll.mill, roll.color, `${fmt(roll.length_mm)} mm long`, `${fmt(roll.width_mm)} mm nominal width`, roll.archived ? 'Archived' : ''].filter(Boolean).join(' · ');
  const entries = [
    [app.data.photos.length, 'Source photos'],
    [app.data.measurements.length, 'Measurements'],
    [app.data.defects.filter((item)=>item.state==='confirmed').length, 'Confirmed marks'],
    [(app.data.patch_lays || []).length, 'Patch trial lays'],
    [app.data.tickets.filter((item)=>item.state==='issued').length, 'Issued cuts'],
  ];
  el('rollStats').innerHTML = entries.map(([amount,kind]) => `<div class="roll-stat"><b>${esc(amount)}</b><span>${esc(kind)}</span></div>`).join('');
}

app.refresh = async function refresh(showPane = true) {
  const id = app.id;
  const serial = ++app.rollCounter;
  const [data,list] = await Promise.all([
    id ? api(app.path('/dashboard')) : null,
    api('/api/rolls?archived=1'),
  ]);
  if (app.rollCounter !== serial) return;
  app.data = data;
  app.list = list;
  showShell();
  if (showPane) await app.open(app.tab);
  else if (app.tab === 'lab' && app.data) app.lab.render();
};

app.open = async function open(tab) {
  if (!app.data) return;
  if (!['lab','defects','cuts','atlas','proof'].includes(tab)) tab = 'lab';
  app.tab = tab;
  for (const element of el('workspace').querySelectorAll('.tab-content')) element.hidden = element.id !== tab;
  for (const button of el('primaryNav').querySelectorAll('[data-tab]')) {
    const active = button.dataset.tab === tab;
    button.classList.toggle('active',active);
    if (active) button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
  }
  if (tab === 'lab') app.lab.render();
  else await app.panes.render();
};

async function setRoll(id, tab = 'lab') {
  if (id !== app.id) {
    app.lab.reset();
    app.panes.reset();
  }
  app.id = id;
  app.tab = tab;
  if (id) localStorage.setItem('weftledger.roll', id);
  await app.refresh();
}

function rollFields() {
  return [
    plain('code','Roll code','',{required:true}),
    plain('mill','Mill or supplier'),
    plain('fabric','Fabric description','',{required:true,full:true}),
    plain('color','Colourway','',{full:true}),
    number('length_mm','Length (mm)',1000,{min:10}),
    number('width_mm','Nominal width (mm)',700,{min:10}),
    longText('notes','Roll notes'),
  ];
}

function rollDialog(existing = null) {
  const title = existing ? 'Roll details' : 'Create a fabric roll';
  const choices = existing ? [[existing.archived ? 'Reopen roll' : 'Archive roll','archive','quiet']] : [];
  const panel = formDialog(title,rollFields(),existing || {},async (data) => {
    const updated = await api(existing ? app.path('') : '/api/rolls',existing ? 'PUT' : 'POST',
      existing ? {...data,revision:existing.revision} : data);
    closeModal();
    await setRoll(updated.id, existing ? app.tab : 'lab');
    notice(existing ? 'Roll details saved.' : 'Fabric roll added.');
  },existing ? 'Save roll' : 'Create roll',choices);
  actions(panel,async () => {
    await api(app.path('/archive'),'POST',{archived:!existing.archived,revision:existing.revision});
    closeModal();
    await app.refresh();
    notice(existing.archived ? 'Roll reopened.' : 'Roll archived.');
  });
}

function photoFields(upload) {
  const original = [
    plain('label','Photo label','',{required:true,full:true}),
    number('origin_mm','Roll position at top (mm)',0,{min:0,max:app.data.roll.length_mm}),
    select('direction','Along-roll direction',1,[[1,'Increases down photo'],[-1,'Decreases down photo']]),
    plain('lane','Cross-roll lane','Face'),
    select('capture','Capture type','overview',['overview','detail','reference','before','after','transmitted']),
    longText('note','Photo note'),
  ];
  return upload ? [filename('image','Photograph'),...original] : original;
}

app.photoDialog = async function photoDialog(existing = null) {
  const title = existing ? 'Original photo details' : 'Import an original photograph';
  const choices = existing ? [['Inspect ruler','ruler','secondary'],['Remove photo','delete','danger']] : [];
  const panel = formDialog(title,photoFields(!existing),existing || {},async (data,form) => {
    let item;
    if (existing) {
      item = await api(app.path(`/photos/${existing.id}`),'PUT',{...data,revision:existing.revision});
    } else {
      const payload = new FormData(form);
      item = await api(app.path('/photos'),'POST',payload);
    }
    closeModal();
    await app.refresh();
    app.lab.focus(item.id);
    notice(existing ? 'Photo details saved.' : 'Original photograph imported.');
  },existing ? 'Save photo details' : 'Import photo',choices);
  if (existing) {
    const item = await api(`/api/photos/${existing.id}`);
    const ruler = item.calibration;
    const end = document.createElement('div');
    end.innerHTML = `<p class="mini-text">Original ${existing.width} × ${existing.height} px · ${esc(existing.filename)}</p>
      <p class="inline-code">${esc(existing.content_hash)}</p>
      ${ruler ? table(['Mode','X mm/px','Y mm/px','Ruler revision'],[[ruler.model.mode,fmt(ruler.model.x_mm_per_px),fmt(ruler.model.y_mm_per_px),ruler.revision]]) : '<p class="mini-text">No photo ruler saved.</p>'}`;
    if (panel.querySelector('#modalForm')) panel.append(end);
    actions(panel,(action) => {
      if (action === 'ruler') { closeModal(); app.lab.focus(existing.id); app.lab.selectTool('ruler'); }
      else if (action === 'delete') confirmPhotoRemoval(existing);
    });
  }
};

function confirmPhotoRemoval(existing) {
  const panel = modal('Remove original photograph', `<p class="mini-text">${esc(existing.label)}. The photo must have no saved inspection references.</p>
   ${button('Remove this photo','remove','danger')}`);
  actions(panel,async () => {
    await api(app.path(`/photos/${existing.id}`),'DELETE',{revision:existing.revision});
    closeModal();
    await app.refresh();
    notice('Photograph removed from this roll.');
  });
}

async function demoData() {
  if (!app.demo) app.demo = await api('/demo/demo.json');
  return app.demo;
}

async function installDemo() {
  const demo = await demoData();
  let existing = (await api('/api/rolls?archived=1')).find((roll)=>roll.code===demo.roll.code);
  if (!existing) {
    existing = await api('/api/rolls','POST',demo.roll);
  }
  let photos = await api(`/api/rolls/${existing.id}/photos`);
  if (!existing.archived) {
    for (const photo of demo.photos) {
      let item = photos.find((row)=>row.label===photo.label);
      if (!item) {
        const upload = new FormData();
        const file = await api('/demo/' + photo.file,'GET',undefined,'blob');
        upload.set('image',file,photo.file);
        for (const key of ['label','origin_mm','lane','capture']) upload.set(key,photo[key]);
        upload.set('direction','1');
        upload.set('note','Synthetic demonstration image');
        item = await api(`/api/rolls/${existing.id}/photos`,'POST',upload);
      }
      const info = await api(`/api/photos/${item.id}`);
      if (!info.calibration) await api(`/api/photos/${item.id}/calibration`,'PUT',{
        label:'Synthetic scale', anchors:photo.ruler, revision:0,
      });
    }
  }
  await setRoll(existing.id);
  app.lab.selectTool('pattern');
  app.lab.demoMarks();
  notice('Synthetic specimen opened. Original photos and rulers are stored locally.');
}

el('newRoll').onclick = act(()=>rollDialog());
el('landingNew').onclick = act(()=>rollDialog());
el('editRoll').onclick = act(()=>rollDialog(app.data.roll));
el('addPhoto').onclick = act(()=>app.photoDialog());
el('startDemo').onclick = act(installDemo);
el('demoAgain').onclick = act(installDemo);
el('rollPicker').onchange = act((event)=>setRoll(event.target.value,app.tab));
el('primaryNav').querySelectorAll('[data-tab]').forEach((item)=>{
  item.onclick = act(()=>app.open(item.dataset.tab));
});

async function startup() {
  const health = await api('/api/health');
  el('readySignal').hidden = !health.storage;
  const list = await api('/api/rolls?archived=1');
  const previous = localStorage.getItem('weftledger.roll');
  if (list.some((row)=>row.code==='WL-028 SAMPLE')) await demoData();
  if (list.length) {
    const selected = list.find((item)=>item.id===previous) || list.find((item)=>!item.archived) || list[0];
    await setRoll(selected.id);
  } else {
    app.list = [];
    showShell();
  }
}
startup().catch((error)=>{ showShell(); notice(error.message,true); });
