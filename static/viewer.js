import {el, esc, fmt} from './ui.js';

const tones = ['#e3ee91', '#f2c681', '#f394a7', '#a0e5e7', '#dfc2f2', '#fff3d3'];

export function photoViewer(onCapture) {
  const canvas = el('photoCanvas');
  const wrap = el('canvasWrap');
  const context = canvas.getContext('2d');
  let image, original, draft, selection, mouseDown, current;
  let visible = true;
  let transform = {};
  let overlays = [];
  let pullMode = 'region';

  function coordinate(event) {
    if (!image || !image.complete || !transform.zoom) return null;
    const box = canvas.getBoundingClientRect();
    const x = (event.clientX - box.left - transform.left) / transform.zoom;
    const y = (event.clientY - box.top - transform.top) / transform.zoom;
    return [
      Math.round(Math.max(0, Math.min(original.width - 1, x)) * 10) / 10,
      Math.round(Math.max(0, Math.min(original.height - 1, y)) * 10) / 10,
    ];
  }

  function drawMark(mark, color, label = true) {
    const {left, top, zoom} = transform;
    const xy = ([x, y]) => [x * zoom + left, y * zoom + top];
    context.strokeStyle = color;
    context.fillStyle = color;
    context.lineWidth = 1.5;
    context.setLineDash(mark.dashed ? [5, 4] : []);
    context.font = '10px ui-monospace, monospace';
    let origin;
    if (mark.type === 'rect') {
      const [a, b, c, d] = mark.rect;
      origin = xy([a, b]);
      const edge = xy([c, d]);
      context.strokeRect(origin[0], origin[1], edge[0] - origin[0], edge[1] - origin[1]);
    } else if (mark.type === 'point') {
      origin = xy(mark.point);
      context.beginPath();
      context.arc(origin[0], origin[1], 4, 0, Math.PI * 2);
      context.stroke();
    } else if (mark.type === 'line') {
      origin = xy(mark.points[0]);
      context.beginPath();
      context.moveTo(...origin);
      mark.points.slice(1).forEach((position) => context.lineTo(...xy(position)));
      context.stroke();
    } else if (mark.type === 'polygon') {
      origin = xy(mark.points[0]);
      context.beginPath();
      context.moveTo(...origin);
      mark.points.slice(1).forEach((position) => context.lineTo(...xy(position)));
      context.closePath();
      context.stroke();
    }
    context.setLineDash([]);
    if (origin && mark.label && label) {
      context.strokeStyle = '#182c23';
      context.lineWidth = 2.5;
      const baseline = Math.max(top + 11, origin[1] - 4);
      context.strokeText(mark.label, origin[0] + 3, baseline);
      context.fillText(mark.label, origin[0] + 3, baseline);
    }
  }

  function render() {
    const dims = canvas.getBoundingClientRect();
    if (dims.width <= 0 || dims.height <= 0) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(dims.width * ratio);
    canvas.height = Math.round(dims.height * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    if (!image?.complete || !image?.naturalWidth || !original) return;
    const zoom = Math.min((dims.width - 18) / original.width, (dims.height - 17) / original.height);
    const wide = original.width * zoom, high = original.height * zoom;
    const left = (dims.width - wide) / 2, top = (dims.height - high) / 2;
    transform = {zoom, left, top};
    context.imageSmoothingEnabled = true;
    context.drawImage(image, left, top, wide, high);
    if (visible) {
      context.save();
      context.rect(left, top, wide, high);
      context.clip();
      overlays.forEach((mark, index) => drawMark(mark, tones[index % tones.length], index < 32));
      (selection || []).forEach((mark) => drawMark(mark, '#f8f5d0'));
      if (draft) drawMark({type:'rect', rect:draft}, '#fff2c5');
      context.restore();
    }
  }

  function rectangle(a, b) {
    return [
      Math.floor(Math.min(a[0], b[0])), Math.floor(Math.min(a[1], b[1])),
      Math.min(original.width, Math.ceil(Math.max(a[0], b[0]) + 1)),
      Math.min(original.height, Math.ceil(Math.max(a[1], b[1]) + 1)),
    ];
  }

  canvas.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    mouseDown = coordinate(event);
    if (mouseDown) {
      canvas.setPointerCapture(event.pointerId);
      current = mouseDown;
    }
  });
  canvas.addEventListener('pointermove', (event) => {
    const coords = coordinate(event);
    if (!coords) return;
    el('coord').textContent = `X ${coords[0].toFixed(1)}   Y ${coords[1].toFixed(1)}`;
    if (mouseDown && pullMode === 'region') {
      current = coords;
      draft = rectangle(mouseDown, coords);
      render();
    }
  });
  canvas.addEventListener('pointerup', (event) => {
    if (!mouseDown) return;
    const release = coordinate(event) || current;
    const distance = Math.hypot(mouseDown[0] - release[0], mouseDown[1] - release[1]);
    const captured = pullMode === 'region' ? rectangle(mouseDown, release) : release;
    mouseDown = null;
    draft = null;
    if (pullMode !== 'region' || distance > 3) onCapture(captured, pullMode);
    render();
  });
  canvas.addEventListener('pointercancel', () => {
    mouseDown = null;
    draft = null;
    render();
  });
  new ResizeObserver(render).observe(wrap);

  return {
    place(photo) {
      if (photo?.id === original?.id) { render(); return; }
      original = photo;
      transform = {};
      el('emptyImage').hidden = Boolean(photo);
      if (!photo) { image = null; render(); return; }
      const next = new Image();
      image = next;
      next.onload = render;
      next.onerror = () => {
        if (image !== next) return;
        el('emptyImage').textContent = 'The original photograph could not be opened.';
        el('emptyImage').hidden = false;
      };
      next.src = `/api/photos/${photo.id}/image`;
    },
    setMarks(user, result) { selection = user; overlays = result; render(); },
    setMode(mode) { pullMode = mode; },
    toggle() { visible = !visible; render(); return visible; },
    render,
  };
}

export function renderChart(element, result) {
  const valid = (result?.series || []).filter((record) => record.points.some((point) => typeof point.y === 'number'));
  if (!valid.length) { element.innerHTML = ''; return; }
  element.innerHTML = `<div class="section-heading"><h3>${esc(valid.map((item) => item.label).join(' / '))}</h3><span class="mini-text">Source profile</span></div><canvas class="profile-chart" aria-label="Measured profile chart"></canvas>`;
  const canvas = element.querySelector('canvas');
  const body = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(body.width * ratio);
  canvas.height = Math.round(body.height * ratio);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  const measurements = valid.flatMap((record) => record.points.filter((item) => typeof item.y === 'number'));
  const xs = measurements.map((item) => item.x), ys = measurements.map((item) => item.y);
  const x1 = Math.min(...xs), x2 = Math.max(...xs);
  let y1 = Math.min(...ys), y2 = Math.max(...ys);
  if (y1 === y2) { y1 -= .1; y2 += .1; }
  const w = body.width - 64, h = body.height - 30;
  const left = 48, top = 12;
  ctx.font = '10px system-ui';
  ctx.fillStyle = '#647767';
  ctx.strokeStyle = '#e0e6db';
  for (let index = 0; index <= 4; index++) {
    const y = top + h * index / 4;
    ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(left + w, y); ctx.stroke();
    ctx.fillText(fmt((y2 - (y2 - y1) * index / 4).toFixed(2)), 2, y + 3);
  }
  ctx.fillText(fmt(x1), left, top + h + 14);
  ctx.fillText(fmt(x2), Math.max(left, left + w - 30), top + h + 14);
  const colors = ['#3b7757', '#b47452', '#695b98'];
  valid.forEach((record, index) => {
    ctx.strokeStyle = colors[index % colors.length];
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    let previous;
    for (const {x, y} of record.points) {
      if (y === null) { previous = null; continue; }
      const atX = left + (x - x1) * w / (x2 - x1 || 1);
      const atY = top + (y2 - y) * h / (y2 - y1);
      if (previous) ctx.lineTo(atX, atY);
      else { ctx.moveTo(atX, atY); ctx.lineTo(atX + .7, atY); }
      previous = true;
    }
    ctx.stroke();
  });
}
