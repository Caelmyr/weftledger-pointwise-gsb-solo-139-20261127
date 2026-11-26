from collections import Counter
import math

from PIL import Image, ImageDraw

from .atlas import crop_roll_range, source_spans
from .calibration import read_scale
from .db import get_calibration, get_photo, list_defects
from .values import ClientError, bounded_integer, bounded_number, choice, quantize, required_text


def sample_options(roll, data):
    lower = bounded_number(data.get('start_mm', 0), 'First sampling position', 0, roll['length_mm'])
    upper = bounded_number(data.get('end_mm', roll['length_mm']), 'Last sampling position', lower, roll['length_mm'])
    if upper <= lower:
        raise ClientError('Use an increasing roll interval for the sampling route.')
    width = bounded_number(data.get('sample_mm', 12), 'Length of a sample', 0.5, upper - lower)
    regular = bounded_integer(data.get('stations', 6), 'Regular sampling stations', 1, 32)
    extra = bounded_integer(data.get('defect_checks', 3), 'Defect reinspection spots', 0, 24)
    margin = bounded_number(data.get('margin_mm', 0), 'Keep-away from photo frame ends', 0, width * 2)
    policy = choice(data.get('mode', 'coverage'), 'Sampling strategy', ('coverage', 'center'))
    scope = choice(data.get('capture', 'overview'), 'Photo group', ('overview', 'all'))
    lane = required_text(data.get('lane'), 'Cross-roll lane', 55, optional=True)
    return {
        'start_mm': lower, 'end_mm': upper, 'sample_mm': width, 'stations': regular,
        'defect_checks': extra, 'margin_mm': margin, 'mode': policy, 'capture': scope, 'lane': lane or None,
    }


def station_units(roll, options, defects):
    lower, upper = options['start_mm'], options['end_mm']
    length = upper - lower
    stations = options['stations']
    width = length / stations
    units = []
    for index in range(stations):
        left = lower + index * width
        right = lower + (index + 1) * width
        units.append({
            'type': 'regular', 'interval': [left, right], 'aim_mm': (left + right) / 2,
            'defect': None, 'station': index + 1,
        })
    severity_rank = {'critical': 0, 'major': 1, 'minor': 2}
    ordered = sorted(defects, key=lambda row: (severity_rank[row['severity']], row['roll_start'], row['id']))
    for record in ordered:
        if not (record['roll_start'] < upper and record['roll_end'] > lower):
            continue
        center = (record['roll_start'] + record['roll_end']) / 2
        units.append({
            'type': 'defect', 'interval': [lower, upper], 'aim_mm': min(upper, max(lower, center)),
            'defect': {'id': record['id'], 'photo_id': record['photo_id'], 'label': record['label'],
                       'severity': record['severity'], 'span_mm': [record['roll_start'], record['roll_end']]},
            'station': len(units) + 1,
        })
        if len(units) >= stations + options['defect_checks']:
            break
    return units


def cut_frame(span, unit, options):
    margin = options['margin_mm']
    sample = options['sample_mm']
    lower_bound = max(unit['interval'][0], span['start_mm'] + margin)
    upper_bound = min(unit['interval'][1], span['end_mm'] - margin)
    if upper_bound - lower_bound < sample:
        return None
    aim = unit['aim_mm']
    ideal_start = aim - sample / 2
    start = min(max(lower_bound, ideal_start), upper_bound - sample)
    stop = start + sample
    center = (start + stop) / 2
    pixels = sorted(
        [(value - span['origin_mm']) / (span['direction'] * span['scale']) for value in (start, stop)]
    )
    edge = min(start - span['start_mm'], span['end_mm'] - stop)
    visible_defect = False
    if unit['defect']:
        defect = unit['defect']
        visible_defect = min(stop, defect['span_mm'][1]) > max(start, defect['span_mm'][0])
        if not visible_defect:
            return None
    if options['mode'] == 'coverage':
        selection = (
            span['id'] == (unit['defect'] or {}).get('photo_id'),
            edge, abs(center - aim) * -1, -span['scale'],
        )
    else:
        selection = (
            -abs(center - aim), span['id'] == (unit['defect'] or {}).get('photo_id'),
            -span['scale'], edge,
        )
    return selection, {
        'photo_id': span['id'], 'photo_label': span['label'], 'lane': span['lane'],
        'center_mm': quantize(center, 4),
        'span_mm': [quantize(start, 4), quantize(stop, 4)],
        'sensor_y': [quantize(pixels[0], 4), quantize(pixels[1], 4)],
        'direction': span['direction'], 'crop_height_px': quantize(pixels[1] - pixels[0], 2),
        'distance_from_aim': quantize(abs(center - aim), 4),
        'margin_to_photo_edge_mm': quantize(edge, 4),
        'includes_defect': visible_defect,
        'ruler_revision': span['calibration_revision'],
    }


def sample_plan(db, roll, request):
    options = sample_options(roll, request)
    spans = source_spans(db, roll, options['lane'])
    calibrated = [
        span for span in spans if span['start_mm'] is not None
        and (options['capture'] == 'all' or span['capture'] == options['capture'])
    ]
    defects = list_defects(db, roll['id'], 'confirmed') if options['defect_checks'] else []
    units = station_units(roll, options, defects)
    results = []
    for unit in units:
        paths = []
        for span in calibrated:
            available = cut_frame(span, unit, options)
            if available:
                paths.append(available)
        paths.sort(key=lambda row: (row[0], row[1]['photo_id']), reverse=True)
        found = [path[1] for path in paths[:4]]
        endpoint = unit['interval']
        results.append({
            **unit,
            'window': [quantize(endpoint[0]), quantize(endpoint[1])],
            'aim_mm': quantize(unit['aim_mm']),
            'result': 'ready' if found else 'no calibrated photo fits',
            'chosen': found[0] if found else None,
            'alternatives': found[1:],
            'available_views': len(paths),
        })
    counts = Counter(group['type'] for group in results if group['result'] == 'ready')
    missed = [row['station'] for row in results if row['chosen'] is None]
    return {
        'settings': options,
        'stations': results,
        'summary': {
            'regular_covered': counts['regular'],
            'defects_covered': counts['defect'],
            'uncovered': len(missed),
            'uncovered_stations': missed,
            'calibrated_photos': len(calibrated),
        },
    }


def sample_preview(store, db, roll, request):
    route = sample_plan(db, roll, request)
    stations = {row['station']: row for row in route['stations']}
    page_number = bounded_integer(request.get('page', 1), 'Sampling card page', 1, math.ceil(len(stations) / 12))
    selected = list(stations.values())[(page_number - 1) * 12:page_number * 12]
    paper = Image.new('RGB', (1120, 122 + 325 * math.ceil(len(selected) / 3)), '#eff0e8')
    draw = ImageDraw.Draw(paper)
    draw.rectangle([0, 0, 1120, 90], fill='#15372d')
    draw.text((24, 24), f'{roll["code"]} / Photo sampling route / {page_number}', fill='#f0f2df')
    first, last = route['settings']['start_mm'], route['settings']['end_mm']
    draw.text((24, 51), f'{first:g}–{last:g} mm · {route["settings"]["sample_mm"]:g} mm per station', fill='#d6e4d8')
    for index, stop in enumerate(selected):
        x, y = 18 + index % 3 * 367, 109 + (index // 3) * 325
        draw.rectangle([x, y, x + 340, y + 305], fill='#ffffff', outline='#c3cec1')
        draw.text((x + 12, y + 11), f'{stop["station"]:02d} {stop["type"].capitalize()} · target {stop["aim_mm"]:g} mm',
                  fill='#15372d')
        chosen = stop['chosen']
        if chosen is None:
            draw.text((x + 43, y + 131), 'No calibrated view fits this station', fill='#8a5238')
            continue
        photo = get_photo(db, chosen['photo_id'], roll['id'])
        ruler = get_calibration(db, photo['id'])
        scale = read_scale(ruler, required=True)
        actual = {
            'origin_mm': photo['origin_mm'], 'direction': photo['direction'], 'scale': scale.y_mm,
        }
        tile = crop_roll_range(store, photo, actual, *chosen['span_mm'], 'all')
        tile.thumbnail((315, 215), Image.Resampling.LANCZOS)
        paper.paste(tile, (x + (340 - tile.width) // 2, y + 66 + (215 - tile.height) // 2))
        draw.text((x + 12, y + 35), chosen['photo_label'][:47], fill='#3a6357')
        start, end = chosen['span_mm']
        draw.text((x + 12, y + 282), f'{start:g}–{end:g} mm · {chosen["crop_height_px"]:g} source px', fill='#15372d')
    return paper
