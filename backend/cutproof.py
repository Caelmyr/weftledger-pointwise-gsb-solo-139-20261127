import math

from PIL import Image, ImageDraw

from .atlas import crop_roll_range, source_spans
from .calibration import read_scale
from .cutroom import interval_intersection, pattern_window
from .db import get_calibration, get_photo, get_ticket
from .media import crop_photo
from .pattern import pattern_source
from .proof import centered_paste, say, wrapped
from .values import ClientError, bounded_number, choice, quantize


def evidence_placements(db, roll, ticket, source):
    spans = source_spans(db, roll, None)
    start, end = ticket['start_mm'], ticket['end_mm']
    views = []
    for span in spans:
        if span['start_mm'] is None:
            continue
        visible = interval_intersection(start, end, span['start_mm'], span['end_mm'])
        if not visible:
            continue
        a, b = visible
        pixels = sorted((value - span['origin_mm']) / (span['direction'] * span['scale']) for value in visible)
        views.append({
            'photo_id': span['id'],
            'label': span['label'],
            'span_mm': [quantize(a, 7), quantize(b, 7)],
            'px_along': [quantize(value, 3) for value in pixels],
            'coverage_pct': quantize((b - a) / (end - start) * 100, 3),
            'lane': span['lane'],
            'reversed': span['direction'] == -1,
            'ruler_revision': span['calibration_revision'],
            'designated_pattern': bool(source and span['id'] == source['source_photo']),
        })
    return sorted(views, key=lambda record: (
        not record['designated_pattern'], -record['coverage_pct'], record['label'], record['photo_id'],
    ))


def calculate_witness(db, roll, ticket_id):
    ticket = get_ticket(db, ticket_id, roll['id'])
    pattern = pattern_source(db, roll['id'], ticket['pattern_id']) if ticket['pattern_id'] else None
    source = pattern_window(pattern, ticket['start_mm'], ticket['end_mm'], ticket['margin_mm']) if pattern else None
    views = evidence_placements(db, roll, ticket, source)
    requested_length = ticket['demand_mm']
    margins = ticket['margin_mm']
    start = ticket['start_mm']
    end = ticket['end_mm']
    trim_total = max(0, end - start - requested_length)
    return {
        'cut': ticket,
        'required_piece_bounds_mm': [quantize(start + margins), quantize(start + margins + requested_length)],
        'actually_reserved_mm': quantize(end - start),
        'left_trim_mm': margins,
        'right_trim_mm': quantize(trim_total - margins),
        'optional_trim_mm': quantize(max(0, trim_total - 2 * margins)),
        'pattern_witness': source,
        'evidence_views': views,
        'whole_span_photo_count': sum(item['coverage_pct'] >= 99.999 for item in views),
    }


def draw_roll_ruler(draw, box, start, end, witness):
    left, top, right, bottom = box
    width = right - left
    span = end - start
    draw.rectangle(box, fill='#e5ddc8', outline='#567870', width=2)
    a, b = witness['required_piece_bounds_mm']
    piece_a = min(right, max(left, round(left + width * (a - start) / span)))
    piece_b = min(right, max(left, round(left + width * (b - start) / span)))
    draw.rectangle([piece_a, top, piece_b, bottom], fill='#b8d090', outline='#567870', width=2)
    steps = 6
    for index in range(steps + 1):
        x = round(left + index * width / steps)
        draw.line([(x, bottom + 3), (x, bottom + 13)], fill='#34544b')
        coordinate = start + index * span / steps
        say(draw, (min(right - 39, x - 8), bottom + 17), f'{coordinate:.1f}', 14)
    motif = witness['pattern_witness']
    if motif:
        at = motif['lead_motif_at_mm']
        if start <= at <= end:
            x = left + (at - start) / span * width
            draw.line([(x, top - 5), (x, bottom + 3)], fill='#b65f39', width=3)


def cut_image(store, db, roll, ticket_id, view='all'):
    view = choice(view, 'Cut witness view', ('all', 'pattern', 'first'))
    witness = calculate_witness(db, roll, ticket_id)
    ticket = witness['cut']
    selected = witness['evidence_views']
    if view == 'pattern':
        selected = [item for item in selected if item['designated_pattern']]
    elif view == 'first':
        selected = selected[:1]
    selected = selected[:6]
    paper_height = 385 + 345 * math.ceil(len(selected) / 3)
    paper = Image.new('RGB', (1140, paper_height), '#f7f5ec')
    draw = ImageDraw.Draw(paper)
    draw.rectangle([0, 0, 1140, 142], fill='#18352b')
    say(draw, (41, 27), 'Fabric cut witness', 36, '#f2f0e1')
    say(draw, (43, 83), f'{roll["code"]} · {ticket["label"]} · {ticket["state"].upper()}', 23, '#c7dbc5', 1040)
    draw_roll_ruler(draw, [55, 176, 1085, 222], ticket['start_mm'], ticket['end_mm'], witness)
    say(draw, (53, 272), f'{ticket["demand_mm"]:g} mm piece   /   {witness["actually_reserved_mm"]:g} mm reserved', 20)
    if ticket['note']:
        for index, line in enumerate(wrapped(draw, ticket['note'], 1014, 16, 2)):
            say(draw, (55, 307 + index * 21), line, 16)
    if not selected:
        say(draw, (54, 349), 'No calibrated source photograph in this view.', 16, '#9a5631')
        return paper
    for index, image in enumerate(selected):
        x, y = 32 + index % 3 * 365, 365 + index // 3 * 345
        box = [x, y, x + 346, y + 314]
        draw.rectangle(box, fill='#ffffff', outline='#a4b6ac', width=2)
        say(draw, (x + 13, y + 11), image['label'], 19, width=320)
        scale = read_scale(get_calibration(db, image['photo_id']), required=True)
        photo = get_photo(db, image['photo_id'], roll['id'])
        info = {'origin_mm': photo['origin_mm'], 'direction': photo['direction'], 'scale': scale.y_mm}
        preview = crop_roll_range(store, photo, info, *image['span_mm'], 'all')
        centered_paste(paper, preview, [x + 9, y + 49, x + 337, y + 264], 6)
        start, stop = image['span_mm']
        say(draw, (x + 13, y + 276), f'{start:.2f}–{stop:.2f} mm · {image["coverage_pct"]:g}% of ticket', 15)
        if image['designated_pattern']:
            say(draw, (x + 13, y + 296), 'Print repeat source', 13, '#5f6c36')
    return paper


def cut_read_at(store, db, roll, ticket_id, data):
    witness = calculate_witness(db, roll, ticket_id)
    ticket = witness['cut']
    edge = data.get('at_mm')
    at = bounded_number(edge, 'Position on this ticket', ticket['start_mm'], ticket['end_mm'])
    x_percent = bounded_number(data.get('across_pct', 50), 'Across-width position (%)', 0, 100)
    alternatives = []
    for view in witness['evidence_views']:
        lower, upper = view['span_mm']
        if not lower <= at <= upper:
            continue
        source = get_photo(db, view['photo_id'], roll['id'])
        scale = read_scale(get_calibration(db, source['id']), required=True)
        y = (at - source['origin_mm']) / (source['direction'] * scale.y_mm)
        if not 0 <= y <= source['height'] - 1:
            continue
        x = (source['width'] - 1) * x_percent / 100
        px, py = round(x), round(y)
        sample = crop_photo(store, source, [px, py, px + 1, py + 1])
        alternatives.append({
            'photo_id': source['id'], 'label': source['label'],
            'original_xy': [quantize(x), quantize(y)], 'sampled_rgb': list(sample.getpixel((0, 0))),
            'position_method': 'photo origin and stored ruler',
            'pattern_evidence': view['designated_pattern'],
        })
    a, b = witness['required_piece_bounds_mm']
    part = 'front trim' if at < a else 'end trim' if at > b else 'piece'
    return {'position_mm': at, 'across_pct': x_percent, 'section': part, 'photos': alternatives}
