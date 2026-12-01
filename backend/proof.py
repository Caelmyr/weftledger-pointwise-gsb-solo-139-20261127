import csv
from io import BytesIO, StringIO
from datetime import datetime, timezone
from collections import Counter, defaultdict
import math

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .cutroom import safe_csv
from .db import (
    get_defect, get_measurement, get_patch_lay, get_photo, get_proof, get_ticket, identifier,
    log_event, now, pack,
)
from .media import crop_photo, open_photo
from .values import ClientError, bounded_integer, item_list, required_text

PAPER = {
    'cream': '#f8f5ed', 'white': '#ffffff', 'ink': '#132a26',
    'muted': '#405c54', 'rule': '#a7b7ad', 'green': '#dce8d4', 'ochre': '#e4aa6d',
}
CANVAS = (1240, 1754)
PAPER_SCALE = 150
FONTS = {}


def font(size):
    if size not in FONTS:
        FONTS[size] = ImageFont.load_default(size)
    return FONTS[size]


def fit_text(draw, text, width, size):
    candidate = str(text).replace('\r', ' ').replace('\n', ' ')
    style = font(size)
    if draw.textlength(candidate, font=style) <= width:
        return candidate
    lo, hi = 0, len(candidate)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(candidate[:mid] + '…', font=style) <= width:
            lo = mid
        else:
            hi = mid - 1
    return candidate[:lo] + '…'


def say(draw, xy, text, size=19, fill=None, width=None):
    if width is not None:
        text = fit_text(draw, text, width, size)
    draw.text(xy, str(text), fill=fill or PAPER['ink'], font=font(size))


def wrapped(draw, words, width, font_size, lines):
    output = []
    selected = ''
    style = font(font_size)
    for word in str(words).split():
        proposal = f'{selected} {word}'.strip()
        if draw.textlength(proposal, font=style) <= width:
            selected = proposal
        else:
            if selected:
                output.append(selected)
            selected = word
    if selected:
        output.append(selected)
    if len(output) > lines:
        output = output[:lines]
        output[-1] = fit_text(draw, output[-1] + '…', width, font_size)
    return output


def selected_ids(request, key, maximum):
    values = item_list(request.get(key, []), key.replace('_', ' ').capitalize(), 0, maximum)
    return list(dict.fromkeys(required_text(value, 'Record ID', 40) for value in values))


def proof_snapshot(db, roll, request):
    label = required_text(request.get('label'), 'Proof label', 100)
    note = required_text(request.get('note'), 'Proof note', 1600, optional=True)
    measurements = [
        get_measurement(db, value, roll['id']) for value in selected_ids(request, 'measurements', 28)
    ]
    lays = [get_patch_lay(db, value, roll['id']) for value in selected_ids(request, 'patch_lays', 28)]
    defects = [get_defect(db, value, roll['id']) for value in selected_ids(request, 'defects', 28)]
    tickets = [get_ticket(db, value, roll['id']) for value in selected_ids(request, 'tickets', 40)]
    photos = selected_ids(request, 'photos', 24)
    for measure in measurements:
        photos.extend(value for value in (measure['photo_id'], measure['other_id']) if value)
    for lay in lays:
        photos.extend([lay['photo_id'], lay['detail'].get('order_photo_id')])
    for defect in defects:
        photos.append(defect['photo_id'])
    photos = [get_photo(db, value, roll['id']) for value in dict.fromkeys(value for value in photos if value)]
    if len(photos) > 28:
        raise ClientError('Select evidence from no more than 28 source photos.')
    if not (measurements or defects or photos or tickets or lays):
        raise ClientError('Select at least one photo, reading, defect or cut ticket for the proof.')
    photo_refs = {
        value['id']: {'number': index, 'label': value['label'], 'content_hash': value['content_hash']}
        for index, value in enumerate(photos, 1)
    }
    for item in measurements:
        item['photo_number'] = photo_refs[item['photo_id']]['number']
        item['other_number'] = photo_refs[item['other_id']]['number'] if item['other_id'] else None
    for item in defects:
        item['photo_number'] = photo_refs[item['photo_id']]['number']
    for item in lays:
        item['photo_number'] = photo_refs[item['photo_id']]['number']
        item['order_photo_number'] = photo_refs[item['detail']['order_photo_id']]['number']
    snapshots = []
    for photo in photos:
        saved = dict(photo)
        saved['number'] = photo_refs[photo['id']]['number']
        snapshots.append(saved)
    return {
        'label': label,
        'note': note,
        'roll': roll,
        'photos': snapshots,
        'measurements': measurements,
        'defects': defects,
        'tickets': tickets,
        'patch_lays': lays,
        'saved_at': now(),
    }


def create_proof(db, roll, request):
    snapshot = proof_snapshot(db, roll, request)
    proof_id = identifier()
    db.execute(
        'INSERT INTO proofs(id,roll_id,label,snapshot,created) VALUES(?,?,?,?,?)',
        (proof_id, roll['id'], snapshot['label'], pack(snapshot), snapshot['saved_at']),
    )
    log_event(db, roll['id'], proof_id, 'proof-saved', {
        'label': snapshot['label'], 'photo_count': len(snapshot['photos']),
        'measurement_count': len(snapshot['measurements']),
        'patch_lay_count': len(snapshot['patch_lays']),
    })
    return get_proof(db, proof_id, roll['id'])


def centered_paste(page, image, box, pad=0):
    left, top, right, bottom = box
    w, h = right - left - pad * 2, bottom - top - pad * 2
    image = ImageOps.contain(image, (w, h), Image.Resampling.LANCZOS)
    x = left + pad + (w - image.width) // 2
    y = top + pad + (h - image.height) // 2
    page.paste(image, (x, y))
    return x, y, image.width, image.height


def grid_position(index, box_height, columns=2, margin=66, top=225, gap=30):
    width = (CANVAS[0] - 2 * margin - (columns - 1) * gap) // columns
    x = margin + (index % columns) * (width + gap)
    y = top + (index // columns) * (box_height + gap)
    return x, y, x + width, y + box_height


def base_page(snapshot, name, number, count):
    face = Image.new('RGB', CANVAS, PAPER['cream'])
    draw = ImageDraw.Draw(face)
    draw.rectangle([0, 0, CANVAS[0], 202], fill=PAPER['ink'])
    say(draw, (68, 53), name, 38, '#ffffff', 1100)
    say(draw, (70, 112), snapshot['label'], 24, '#dce8d4', 1090)
    say(draw, (70, 151), f'ROLL {snapshot["roll"]["code"]}', 20, '#c3d3c6', 1090)
    draw.line([66, 1665, 1174, 1665], fill=PAPER['rule'], width=2)
    ts = datetime.fromtimestamp(snapshot['saved_at'] / 1000, tz=timezone.utc)
    say(draw, (68, 1686), ts.strftime('Controlled photo record · %d %b %Y · %H:%M UTC'), 18)
    say(draw, (1074, 1686), f'{number} / {count}', 18)
    return face


def summary_page(snapshot, page):
    draw = ImageDraw.Draw(page)
    roll = snapshot['roll']
    info = [
        ('Fabric', roll['fabric']),
        ('Colourway', roll['color'] or '—'),
        ('Mill', roll['mill'] or '—'),
        ('Roll length', f'{roll["length_mm"]:g} mm'),
        ('Nominal width', f'{roll["width_mm"]:g} mm'),
    ]
    start_y = 252
    for label, value in info:
        say(draw, (70, start_y), label, 21, PAPER['muted'])
        say(draw, (325, start_y), value, 25, width=810)
        draw.line([70, start_y + 43, 1167, start_y + 43], fill=PAPER['rule'])
        start_y += 65
    for label, contents in (('Roll notes', roll['notes']), ('Inspection notes', snapshot['note'])):
        if not contents:
            continue
        say(draw, (70, start_y + 30), label, 26)
        start_y += 77
        for line in wrapped(draw, contents, 1040, 21, 6):
            say(draw, (73, start_y), line, 21)
            start_y += 31
    sections = [
        ('Source photographs', len(snapshot['photos'])),
        ('Saved measurements', len(snapshot['measurements'])),
        ('Patch trial lays', len(snapshot.get('patch_lays', []))),
        ('Defect records', len(snapshot['defects'])),
        ('Cut tickets', len(snapshot['tickets'])),
    ]
    start_y = max(900, start_y + 44)
    for label, count in sections:
        draw.rectangle([66, start_y, 1174, start_y + 61], fill=PAPER['green'])
        say(draw, (86, start_y + 15), label, 22)
        say(draw, (1090, start_y + 14), count, 24)
        start_y += 72
    return page


def photo_card(store, page, box, photo):
    draw = ImageDraw.Draw(page)
    x, y, r, b = box
    draw.rectangle(box, fill=PAPER['white'], outline=PAPER['rule'], width=2)
    say(draw, (x + 14, y + 12), f'P{photo["number"]:02d}  {photo["label"]}', 22, width=r - x - 25)
    say(draw, (x + 15, y + 43), f'{photo["origin_mm"]:g} mm · {photo["lane"] or "Unlabelled lane"} · {photo["capture"]}', 15,
        fill=PAPER['muted'], width=r - x - 25)
    thumbnail = open_photo(store, photo, thumbnail=True)
    centered_paste(page, thumbnail, [x + 12, y + 69, r - 12, b - 45])
    identity = f'{photo["width"]} × {photo["height"]} px · {photo["content_hash"][:12]}'
    say(draw, (x + 15, b - 35), identity, 16, width=r - x - 30)
    if photo['direction'] < 0:
        say(draw, (r - 180, b - 35), 'Reverse capture', 16, PAPER['muted'])


def short_metric(value):
    if value is None:
        return '—'
    if isinstance(value, list):
        return ', '.join(str(item) for item in value)
    if isinstance(value, float):
        return f'{value:.6g}'
    return str(value)


def measurement_page(page, records):
    draw = ImageDraw.Draw(page)
    for index, reading in enumerate(records):
        box = grid_position(index, 435)
        x, y, r, b = box
        draw.rectangle(box, fill=PAPER['white'], outline=PAPER['rule'], width=2)
        say(draw, (x + 17, y + 15), reading['label'], 23, width=r - x - 34)
        identity = f'P{reading["photo_number"]:02d}'
        if reading['other_number']:
            identity += f' + P{reading["other_number"]:02d}'
        say(draw, (x + 17, y + 51), f'{reading["kind"]}  ·  {identity}', 17, PAPER['muted'], r - x - 34)
        metrics = reading['result'].get('metrics', {})
        for line, (label, value) in enumerate(list(metrics.items())[:9]):
            position = y + 93 + line * 28
            say(draw, (x + 17, position), label, 16, PAPER['muted'], r - x - 170)
            say(draw, (r - 147, position), short_metric(value), 16, width=130)
        warnings = reading['result'].get('warnings', [])
        if warnings:
            for line, message in enumerate(wrapped(draw, warnings[0], r - x - 35, 14, 2)):
                say(draw, (x + 17, b - 51 + line * 18), message, 14, PAPER['muted'])
    return page


def defect_page(store, page, records, photos):
    draw = ImageDraw.Draw(page)
    for index, defect in enumerate(records):
        x, y, r, b = grid_position(index, 435)
        draw.rectangle([x, y, r, b], fill=PAPER['white'], outline=PAPER['rule'], width=2)
        say(draw, (x + 15, y + 13), defect['label'], 23, width=r - x - 30)
        say(draw, (x + 15, y + 49), f'P{defect["photo_number"]:02d}  ·  {defect["severity"]}  ·  {defect["state"]}',
            17, PAPER['muted'], r - x - 30)
        photo = photos[defect['photo_id']]
        a, c, e, g = defect['rect']
        padding = max(3, math.ceil(max(e - a, g - c) * 0.2))
        left, top = max(0, a - padding), max(0, c - padding)
        right, bottom = min(photo['width'], e + padding), min(photo['height'], g + padding)
        crop = crop_photo(store, photo, [left, top, right, bottom])
        dx, dy, width, height = centered_paste(page, crop, [x + 12, y + 81, r - 12, b - 85])
        sx, sy = width / crop.width, height / crop.height
        draw.rectangle([dx + (a - left) * sx, dy + (c - top) * sy, dx + (e - left) * sx, dy + (g - top) * sy],
                       outline=PAPER['ochre'], width=3)
        say(draw, (x + 15, b - 64), f'{defect["roll_start"]:g}–{defect["roll_end"]:g} mm', 17)
        say(draw, (x + 15, b - 37), defect['note'] or defect['category'], 16, PAPER['muted'], r - x - 30)
    return page


def patch_lay_page(store, page, records, photos):
    draw = ImageDraw.Draw(page)
    for index, lay in enumerate(records):
        x, y, r, b = grid_position(index, 435)
        detail = lay['detail']
        draw.rectangle([x, y, r, b], fill=PAPER['white'], outline=PAPER['rule'], width=2)
        say(draw, (x + 15, y + 13), lay['label'], 23, width=r - x - 30)
        say(draw, (x + 15, y + 47),
            f'Plan {lay["plan"]} · seam P{lay["order_photo_number"]:02d} · return P{lay["photo_number"]:02d}',
            16, PAPER['muted'], r - x - 30)
        strips = detail.get('strips', [])
        for line, strip in enumerate(strips[:2]):
            say(draw, (x + 15, y + 73 + line * 22),
                f'{strip["label"]} {strip["width_mm"]:g} x {strip["length_mm"]:g} mm', 15)
        photo = photos[lay['photo_id']]
        crop = detail.get('crop')
        if crop:
            a, c, e, g = crop
            a, c = max(0, a), max(0, c)
            e, g = min(photo['width'], e), min(photo['height'], g)
            if e > a and g > c:
                inset = crop_photo(store, photo, [a, c, e, g])
                dx, dy, width, height = centered_paste(page, inset, [x + 12, y + 131, r - 12, b - 92])
                sx, sy = width / (e - a), height / (g - c)
                for strip in detail.get('return_rects', [])[:2]:
                    rx, ry, rr, rb = strip
                    draw.rectangle([
                        dx + (rx - a) * sx, dy + (ry - c) * sy,
                        dx + (rr - a) * sx, dy + (rb - c) * sy,
                    ], outline=PAPER['ochre'], width=2)
        say(draw, (x + 15, b - 64),
            f'{len(strips)} strip, {detail.get("area_mm2", 0):g} mm2 against the seam', 15)
        say(draw, (x + 15, b - 38),
            f'Continuous marker {detail.get("coverage_pct", 0):g}% - confirmed', 15, PAPER['muted'], r - x - 30)
    return page


def cut_page(page, tickets):
    draw = ImageDraw.Draw(page)
    columns = [
        (68, 360, 'Cut label'), (456, 150, 'Position (mm)'),
        (640, 112, 'Piece (mm)'), (784, 140, 'Trim per end'), (966, 178, 'Status'),
    ]
    for x, maximum, name in columns:
        say(draw, (x, 250), name, 20, PAPER['muted'], maximum)
    for index, row in enumerate(tickets):
        y = 305 + index * 49
        if index % 2 == 0:
            draw.rectangle([64, y - 4, 1176, y + 39], fill=PAPER['green'])
        cells = [row['label'], f'{row["start_mm"]:g}–{row["end_mm"]:g}', row['demand_mm'], row['margin_mm'], row['state']]
        for (x, maximum, _), value in zip(columns, cells):
            say(draw, (x, y + 5), short_metric(value), 18, width=maximum)
    return page


def proof_pages(store, snapshot):
    records = {
        'Roll photographs': snapshot['photos'],
        'Measurement register': snapshot['measurements'],
        'Patch trial lays': snapshot.get('patch_lays', []),
        'Defect evidence': snapshot['defects'],
        'Cut register': snapshot['tickets'],
    }
    by_photo = {photo['id']: photo for photo in snapshot['photos']}
    layout = [('Inspection cover', [])]
    for kind, items in records.items():
        stride = 26 if kind == 'Cut register' else 6
        for index in range(0, len(items), stride):
            layout.append((kind, items[index:index + stride]))
    for index, (label, content) in enumerate(layout, 1):
        page = base_page(snapshot, label, index, len(layout))
        if label == 'Inspection cover':
            summary_page(snapshot, page)
        elif label == 'Roll photographs':
            for j, photo in enumerate(content):
                photo_card(store, page, grid_position(j, 435), photo)
        elif label == 'Measurement register':
            measurement_page(page, content)
        elif label == 'Patch trial lays':
            patch_lay_page(store, page, content, by_photo)
        elif label == 'Defect evidence':
            defect_page(store, page, content, by_photo)
        else:
            cut_page(page, content)
        yield page


def section_counts(snapshot):
    keys = ('photos', 'measurements', 'patch_lays', 'defects', 'tickets')
    counts = {name: len(snapshot.get(name, [])) for name in keys}
    states = Counter(record['state'] for record in snapshot['defects'])
    counts['defect_states'] = dict(states)
    sizes = {'photos': 6, 'measurements': 6, 'patch_lays': 6, 'defects': 6, 'tickets': 26}
    counts['pages'] = 1 + sum(math.ceil(counts[key] / value) for key, value in sizes.items())
    photos = defaultdict(list)
    for record in snapshot['measurements']:
        photos[record['photo_id']].append(record['label'])
    counts['readings_by_photo'] = dict(photos)
    counts['patch_lays_by_plan'] = {
        lay['plan']: lay['label'] for lay in snapshot.get('patch_lays', [])
    }
    return counts


def render_page(store, snapshot, page_number):
    pages = section_counts(snapshot)['pages']
    page_number = bounded_integer(page_number, 'Page number', 1, pages)
    for index, page in enumerate(proof_pages(store, snapshot), 1):
        if index == page_number:
            return page
    raise ClientError('Proof page could not be rendered.', 500)


def pdf_content(store, snapshot):
    output = BytesIO()
    pages = iter(proof_pages(store, snapshot))
    cover = next(pages)
    cover.save(output, format='PDF', save_all=True, append_images=list(pages), resolution=PAPER_SCALE,
               title=snapshot['label'], author='WeftLedger')
    output.seek(0)
    return output


def proof_index(snapshot):
    output = StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['Record type', 'ID', 'Label', 'Source photograph', 'Second photograph', 'Value'])
    for photo in snapshot['photos']:
        writer.writerow(['Photo', photo['id'], safe_csv(photo['label']), photo['number'], '', photo['content_hash']])
    for measure in snapshot['measurements']:
        for name, val in measure['result'].get('metrics', {}).items():
            writer.writerow(['Reading', measure['id'], safe_csv(measure['label']), measure['photo_number'],
                             measure['other_number'], safe_csv(f'{name} = {short_metric(val)}')])
    for defect in snapshot['defects']:
        writer.writerow(['Defect', defect['id'], safe_csv(defect['label']), defect['photo_number'],
                         '', safe_csv(f'{defect["roll_start"]:g}–{defect["roll_end"]:g} mm')])
    for lay in snapshot.get('patch_lays', []):
        detail = lay['detail']
        strips = ', '.join(
            f'{strip["label"]} {strip["width_mm"]:g}×{strip["length_mm"]:g} mm '
            f'[{strip["left_px"]:g}–{strip["right_px"]:g} px across, {strip["roll_span_mm"][0]:g}–'
            f'{strip["roll_span_mm"][1]:g} mm along]'
            for strip in detail.get('strips', [])
        )
        writer.writerow([
            'Patch lay', lay['id'], safe_csv(lay['label']), lay['order_photo_number'],
            lay['photo_number'], safe_csv(f'plan {lay["plan"]}: {strips}; {detail.get("coverage_pct", 0):g}% continuous marker'),
        ])
    for cut in snapshot['tickets']:
        writer.writerow(['Cut', cut['id'], safe_csv(cut['label']), '', '',
                         safe_csv(f'{cut["start_mm"]:g}–{cut["end_mm"]:g} mm ({cut["state"]})')])
    return output.getvalue()
