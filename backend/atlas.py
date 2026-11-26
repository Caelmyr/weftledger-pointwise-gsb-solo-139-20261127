from collections import Counter

from .calibration import read_scale
from .cutroom import free_ranges, merge_ranges
from .db import get_calibration, get_photo, list_defects, list_photos
from .media import crop_photo
from .values import ClientError, bounded_number, choice, quantize
from PIL import Image, ImageDraw, ImageOps


def source_spans(db, roll, lane=None):
    results = []
    for photo in list_photos(db, roll['id']):
        if lane is not None and photo['lane'] != lane:
            continue
        calibration = get_calibration(db, photo['id'])
        scale = read_scale(calibration)
        entry = {
            'id': photo['id'], 'label': photo['label'], 'origin_mm': photo['origin_mm'],
            'direction': photo['direction'], 'lane': photo['lane'], 'capture': photo['capture'],
            'start_mm': None, 'end_mm': None, 'scale': scale.y_mm if scale else None,
            'calibration_revision': calibration['revision'] if calibration else None,
            'height': photo['height'], 'width': photo['width'],
        }
        if scale:
            span = scale.calibrated_span(photo, 0, photo['height'])
            lower, upper = max(0.0, span[0]), min(roll['length_mm'], span[1])
            if upper > lower:
                entry['start_mm'], entry['end_mm'] = lower, upper
        results.append(entry)
    return results


def coverage_blocks(spans, roll_length):
    cuts = {0.0: ([], []), roll_length: ([], [])}
    for item in spans:
        start = item['start_mm']
        end = item['end_mm']
        if start is None:
            continue
        cuts.setdefault(start, ([], []))[0].append(item['id'])
        cuts.setdefault(end, ([], []))[1].append(item['id'])
    active = set()
    cursor = 0.0
    covered = []
    for at, (opens, closes) in sorted(cuts.items()):
        if at > cursor:
            covered.append({'start_mm': cursor, 'end_mm': at, 'photos': sorted(active)})
        active.difference_update(closes)
        active.update(opens)
        cursor = at
    return covered


def roll_atlas(db, roll, lane=None):
    photos = source_spans(db, roll, lane)
    lanes = sorted({item['lane'] for item in list_photos(db, roll['id'])})
    spans = coverage_blocks(photos, roll['length_mm'])
    unique = multiple = unseen = 0.0
    for segment in spans:
        size = segment['end_mm'] - segment['start_mm']
        sources = len(segment['photos'])
        if sources > 1:
            multiple += size
        elif sources == 1:
            unique += size
        else:
            unseen += size
    defects = list_defects(db, roll['id'], 'confirmed')
    if lane is not None:
        known = {member['id'] for member in photos}
        defects = [row for row in defects if row['photo_id'] in known]
    severity = Counter(item['severity'] for item in defects)
    bands = sorted(
        ({'id': row['id'], 'start_mm': row['roll_start'], 'end_mm': row['roll_end']} for row in defects),
        key=lambda row: (row['start_mm'], row['end_mm']),
    )
    blocked = merge_ranges(bands, 0, roll['length_mm'])
    return {
        'length_mm': roll['length_mm'],
        'selected_lane': lane,
        'lanes': lanes,
        'photos': photos,
        'segments': spans,
        'confirmed_defects': defects,
        'defect_free_ranges': free_ranges(0, roll['length_mm'], blocked),
        'coverage': {
            'single_photo_mm': quantize(unique),
            'overlap_mm': quantize(multiple),
            'unseen_mm': quantize(unseen),
            'seen_pct': quantize((unique + multiple) / roll['length_mm'] * 100, 2),
            'confirmed_defects_by_severity': dict(severity),
        },
    }


def atlas_point(db, roll, value, lane=None):
    at = bounded_number(value, 'Roll coordinate', 0, roll['length_mm'])
    matches = []
    for entry in source_spans(db, roll, lane):
        if entry['start_mm'] is None or not entry['start_mm'] <= at < entry['end_mm']:
            continue
        y = (at - entry['origin_mm']) / (entry['direction'] * entry['scale'])
        if not 0 <= y < entry['height']:
            continue
        matches.append({
            'id': entry['id'],
            'label': entry['label'],
            'x': quantize((entry['width'] - 1) / 2, 3),
            'y': quantize(y, 3),
            'lane': entry['lane'],
            'direction': entry['direction'],
        })
    return {'at_mm': at, 'matches': matches}


def crop_roll_range(store, photo, entry, start, end, mode):
    top, bottom = sorted([
        int((start - entry['origin_mm']) / (entry['direction'] * entry['scale'])),
        int((end - entry['origin_mm']) / (entry['direction'] * entry['scale'])),
    ])
    bottom = min(photo['height'], max(top + 1, bottom + 1))
    top = max(0, top)
    if mode == 'center':
        left = photo['width'] // 4
        right = photo['width'] - left
    else:
        left, right = 0, photo['width']
    patch = crop_photo(store, photo, [left, top, right, bottom])
    if entry['direction'] < 0:
        patch = ImageOps.flip(patch)
    return patch


def contact_strip(store, db, roll, request):
    start = bounded_number(request.get('start_mm'), 'First roll position', 0, roll['length_mm'])
    end = bounded_number(request.get('end_mm'), 'Last roll position', start, roll['length_mm'])
    if end <= start:
        raise ClientError('Use a positive roll interval.')
    mode = choice(request.get('view', 'all'), 'Strip crop', ('all', 'center'))
    lane = request.get('lane') or None
    selected = []
    for span in source_spans(db, roll, lane):
        if span['start_mm'] is None:
            continue
        lower, upper = max(start, span['start_mm']), min(end, span['end_mm'])
        if upper > lower:
            selected.append((span, lower, upper))
    if not selected:
        raise ClientError('No calibrated photos cover this interval.', 404)
    if len(selected) > 12:
        raise ClientError('Narrow the contact strip to at most 12 photographs.')
    cards = []
    for span, lower, upper in selected:
        photo = get_photo(db, span['id'], roll['id'])
        tile = crop_roll_range(store, photo, span, lower, upper, mode)
        tile.thumbnail((390, 390), Image.Resampling.LANCZOS)
        cards.append((tile, span, lower, upper))
    paper = Image.new('RGB', (420 * min(3, len(cards)), 458 * ((len(cards) + 2) // 3)), '#f6f3eb')
    draw = ImageDraw.Draw(paper)
    for index, (tile, span, lower, upper) in enumerate(cards):
        x, y = (index % 3) * 420, (index // 3) * 458
        paper.paste(tile, (x + (420 - tile.width) // 2, y + 45))
        draw.text((x + 13, y + 13), f'{index + 1:02d}  {span["label"][:46]}', fill='#263631')
        draw.text((x + 13, y + 436), f'{lower:.2f}–{upper:.2f} mm  {span["lane"][:24]}', fill='#263631')
    return paper
