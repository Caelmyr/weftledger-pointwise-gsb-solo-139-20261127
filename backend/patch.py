import math

import numpy as np
from scipy import ndimage

from .calibration import read_scale
from .db import get_measurement, get_photo
from .media import crop_photo, grayscale
from .values import (
    ClientError, bounded_number, choice, item_list, mapping, mask_runs, quantize, region, required_text,
)

STANDARD_WIDTHS = '20,25,30,35,40,45,50,60'
MAX_PIECES = 2
EPSILON = 1e-7
MARKERS = {
    'lime': (0.84, 0.95, 0.53),
    'orange': (0.96, 0.64, 0.24),
    'magenta': (0.94, 0.31, 0.63),
    'cyan': (0.22, 0.84, 0.90),
    'yellow': (1.00, 0.88, 0.30),
    'pink': (1.00, 0.45, 0.70),
}


def band_catalogue(request):
    raw = request.get('widths_mm', STANDARD_WIDTHS)
    if isinstance(raw, str):
        parts = raw.replace(';', ',').split(',')
    elif isinstance(raw, list):
        parts = raw
    else:
        raise ClientError('Stock band widths must be a list of millimetres.')
    values = [
        bounded_number(part, 'Stock band width', 2, 2000)
        for part in parts if str(part).strip()
    ]
    catalogue = sorted({quantize(value) for value in values})
    if not catalogue:
        raise ClientError('Enter at least one stock band width.')
    if len(catalogue) > 12:
        raise ClientError('Use at most twelve stock band widths.')
    return catalogue


def smallest_band(required_mm, catalogue):
    for width in catalogue:
        if width + EPSILON >= required_mm:
            return width
    return None


def measured_columns(splice_result, y_mm):
    columns = []
    for entry in splice_result.get('columns', []):
        if entry.get('top') is None or entry.get('bottom') is None:
            columns.append({
                'bin': list(entry['bin']), 'x': entry.get('x'),
                'top': None, 'bottom': None, 'gap_mm': None,
            })
            continue
        gap = entry.get('gap_mm')
        if gap is None:
            gap = (entry['bottom'] - entry['top']) * y_mm
        columns.append({
            'bin': list(entry['bin']), 'x': entry.get('x'),
            'top': float(entry['top']), 'bottom': float(entry['bottom']),
            'gap_mm': float(gap),
        })
    return columns


def cloth_bounds(store, photo, manual=None):
    if manual:
        left, right = sorted(manual)
        if right - left >= 8:
            return [quantize(left, 2), quantize(right, 2)]
        raise ClientError('The cloth edge columns must be at least eight pixels apart.')
    gray = grayscale(crop_photo(store, photo, [0, 0, photo['width'], photo['height']]))
    profile = np.median(gray, axis=0)
    low, high = np.percentile(profile, 2), np.percentile(profile, 98)
    if high - low < 0.05:
        return None
    cloth = profile > (low + high) / 2
    runs = [run for run in mask_runs(cloth) if run[1] - run[0] >= photo['width'] // 5]
    if not runs:
        return None
    left, right = max(runs, key=lambda run: run[1] - run[0])
    return [int(left), int(right)]


def build_strip(columns, first_index, last_index, catalogue, allowance, scale, photo, bounds, sequence):
    span = columns[first_index:last_index + 1]
    if not span or any(item['top'] is None for item in span):
        return None
    min_top = min(item['top'] for item in span)
    max_bottom = max(item['bottom'] for item in span)
    required_mm = (max_bottom - min_top) * scale.y_mm + 2 * allowance
    width_mm = smallest_band(required_mm, catalogue)
    if width_mm is None:
        return None
    allowance_px = allowance / scale.y_mm
    width_px = width_mm / scale.y_mm
    low = max_bottom + allowance_px - width_px
    high = min_top - allowance_px
    if low > high + 1e-6:
        return None
    top_px = (low + high) / 2
    bottom_px = top_px + width_px
    left_px = span[0]['bin'][0]
    right_px = span[-1]['bin'][1]
    length_mm = (right_px - left_px) * scale.x_mm
    cloth_left, cloth_right = bounds
    checks = []
    for item in span:
        required_top = item['top'] - allowance_px
        required_bottom = item['bottom'] + allowance_px
        checks.append({
            'band': first_index + len(checks) + 1,
            'bin': list(item['bin']),
            'gap_mm': quantize(item['gap_mm'], 3),
            'required_top_px': quantize(required_top, 2),
            'required_bottom_px': quantize(required_bottom, 2),
            'required_roll_mm': [
                quantize(value) for value in sorted((
                    scale.roll_y(photo, required_top), scale.roll_y(photo, required_bottom),
                ))
            ],
            'cross_start_mm': quantize((item['bin'][0] - cloth_left) * scale.x_mm, 3),
            'cross_end_mm': quantize((item['bin'][1] - cloth_left) * scale.x_mm, 3),
            'top_allowance_mm': quantize((required_top - top_px) * scale.y_mm, 3),
            'bottom_allowance_mm': quantize((bottom_px - required_bottom) * scale.y_mm, 3),
        })
    return {
        'strip': sequence,
        'label': f'S{sequence}',
        'left_px': quantize(left_px, 2),
        'right_px': quantize(right_px, 2),
        'top_px': quantize(top_px, 2),
        'bottom_px': quantize(bottom_px, 2),
        'width_mm': quantize(width_mm, 3),
        'length_mm': quantize(length_mm, 3),
        'area_mm2': quantize(length_mm * width_mm, 2),
        'required_width_mm': quantize(required_mm, 3),
        'max_gap_mm': quantize(max(item['gap_mm'] for item in span), 3),
        'roll_span_mm': scale.calibrated_span(photo, top_px, bottom_px),
        'cross_span_mm': [
            quantize((left_px - cloth_left) * scale.x_mm, 3),
            quantize((right_px - cloth_left) * scale.x_mm, 3),
        ],
        'cloth_bounds_px': [cloth_left, cloth_right],
        'bands': [index + 1 for index in range(first_index, last_index + 1)],
        'band_checks': checks,
        'min_top_allowance_mm': quantize(min(item['top_allowance_mm'] for item in checks), 3),
        'min_bottom_allowance_mm': quantize(min(item['bottom_allowance_mm'] for item in checks), 3),
        'photo_edge_warning': bool(top_px < 0 or bottom_px > photo['height']),
    }


def read_order_source(db, photo, request, scale):
    if not request.get('measurement_id'):
        raise ClientError('Save a splice gap reading on this photograph first, then choose it.')
    measurement_id = required_text(request.get('measurement_id'), 'Saved splice reading', 40)
    measurement = get_measurement(db, measurement_id, photo['roll_id'], 'splice')
    if measurement['photo_id'] != photo['id']:
        raise ClientError('The saved splice reading belongs to another photograph.', 409)
    if scale is None:
        raise ClientError('Calibrate this photograph before ordering patch bands.', 409)
    saved_limit = measurement['request'].get('limit_mm') or 0
    limit_mm = bounded_number(
        request.get('limit_mm') if request.get('limit_mm') not in (None, '') else saved_limit,
        'Maximum gap (mm)', 0, 100,
    )
    if not limit_mm:
        raise ClientError('Enter the gap limit that makes these bands need a patch.')
    return measurement, limit_mm


def candidate_plans(columns, targets, runs, catalogue, allowance, scale, photo, bounds):
    target_runs = []
    for run in runs:
        inside = [index for index in run if index in targets]
        if inside:
            target_runs.append(inside)
    warnings = []
    if not targets:
        return [], ['No measured band is wider than the gap limit, so no patch band is required.']
    if len(target_runs) > MAX_PIECES:
        warnings.append(
            f'Over-limit bands sit in {len(target_runs)} separate measured runs; at most {MAX_PIECES} '
            'strips can be laid without crossing an unread band.'
        )
        return [], warnings
    combinations = [[]]
    for inside in target_runs:
        local = [[(0, len(inside) - 1)]]
        for cut in range(1, len(inside)):
            local.insert(0, [(0, cut - 1), (cut, len(inside) - 1)])
        combinations = [prefix + [pick] for prefix in combinations for pick in local]
    plans = []
    signatures = set()
    for groups in combinations:
        if sum(len(group) for group in groups) > MAX_PIECES:
            continue
        strips = []
        feasible = True
        for inside, group in zip(target_runs, groups):
            for first, last in group:
                strip = build_strip(
                    columns, inside[first], inside[last], catalogue, allowance,
                    scale, photo, bounds, len(strips) + 1,
                )
                if strip is None:
                    feasible = False
                    break
                strip['target_bands'] = [item + 1 for item in inside[first:last + 1]]
                strips.append(strip)
            if not feasible:
                break
        if not feasible or not strips:
            continue
        strips.sort(key=lambda item: (item['left_px'], item['top_px'], item['width_mm']))
        for number, strip in enumerate(strips, 1):
            strip['strip'] = number
            strip['label'] = f'S{number}'
        signature = tuple(
            (round(strip['left_px']), round(strip['right_px']), round(strip['top_px']), strip['width_mm'])
            for strip in strips
        )
        if signature in signatures:
            continue
        signatures.add(signature)
        notes = []
        for left, right in zip(strips, strips[1:]):
            if abs(left['right_px'] - right['left_px']) < 0.01:
                notes.append(
                    f'{left["label"]} and {right["label"]} meet at a band boundary; a trial photo may '
                    'show one continuous mark there.'
                )
        for strip in strips:
            if strip['photo_edge_warning']:
                notes.append(
                    f'{strip["label"]} reaches the edge of this photograph; confirm the adjacent view.'
                )
        plans.append({
            'pieces': len(strips),
            'area_mm2': quantize(sum(strip['area_mm2'] for strip in strips), 2),
            'strips': strips,
            'warnings': notes,
        })

    def direction(plan):
        return (
            plan['pieces'],
            tuple(sorted(
                (strip['left_px'], strip['right_px'], strip['top_px'], strip['width_mm'])
                for strip in plan['strips']
            )),
        )

    unique = []
    seen = set()
    for plan in sorted(plans, key=lambda item: (item['pieces'], item['area_mm2'], direction(item))):
        key = direction(plan)
        if key in seen:
            continue
        seen.add(key)
        plan['code'] = f'S{len(unique) + 1}'
        unique.append(plan)
    cheapest_area = min(plan['area_mm2'] for plan in unique) if unique else None
    frontier = []
    for plan in unique:
        dominated = any(
            other['pieces'] <= plan['pieces']
            and other['area_mm2'] <= plan['area_mm2'] + 1e-6
            and (other['pieces'] < plan['pieces'] or other['area_mm2'] < plan['area_mm2'] - 1e-6)
            for other in unique
        )
        plan['tradeoff'] = bool(
            cheapest_area is not None
            and plan['pieces'] < max(item['pieces'] for item in unique)
            and plan['area_mm2'] > cheapest_area + 1e-6
        )
        plan['cheapest_cover'] = bool(cheapest_area is not None and plan['area_mm2'] <= cheapest_area + 1e-6)
        if not dominated:
            frontier.append(plan)
    if not unique:
        warnings.append('No stock band width covers every over-limit band within two strips.')
    return frontier, warnings


def patch_order(store, db, photo, request, calibration):
    scale = read_scale(calibration, required=True)
    measurement, limit_mm = read_order_source(db, photo, request, scale)
    allowance = bounded_number(request.get('allowance_mm', 10), 'Band allowance each side', 0.5, 60)
    catalogue = band_catalogue(request)
    manual = request.get('cloth_edges_px')
    if manual is not None:
        manual = item_list(manual, 'Cloth edge columns', 2, 2)
        manual = [bounded_number(manual[0], 'Left cloth edge', 0, photo['width']),
                  bounded_number(manual[1], 'Right cloth edge', 0, photo['width'])]
    bounds = cloth_bounds(store, photo, manual)
    if bounds is None:
        bounds = [0, photo['width']]
    columns = measured_columns(measurement['result'], scale.y_mm)
    if not columns:
        raise ClientError('The saved splice reading has no measured columns.')
    measured = [item['top'] is not None for item in columns]
    runs = [list(range(a, b)) for a, b in mask_runs(measured)]
    targets = [
        index for index, item in enumerate(columns)
        if item['top'] is not None and item['gap_mm'] > limit_mm + EPSILON
    ]
    missing = [
        {'band': index + 1, 'bin': list(item['bin'])}
        for index, item in enumerate(columns) if item['top'] is None
    ]
    target_rows = [
        {
            'band': index + 1, 'bin': list(columns[index]['bin']), 'x': columns[index]['x'],
            'gap_mm': quantize(columns[index]['gap_mm'], 3),
            'span_mm': scale.calibrated_span(photo, columns[index]['top'], columns[index]['bottom']),
        }
        for index in targets
    ]
    plans, warnings = candidate_plans(
        columns, set(targets), runs, catalogue, allowance, scale, photo, bounds,
    )
    if missing:
        warnings.insert(0, 'Unread bands ' + ', '.join(str(item['band']) for item in missing)
                        + ' have no seam edge on both sides; no plan crosses them.')
    for plan in plans:
        if len(plans) > 1 and plan['pieces'] < max(item['pieces'] for item in plans):
            plan['tradeoff'] = True
    selected = None
    if plans:
        wanted = request.get('plan')
        selected = next((plan for plan in plans if plan['code'] == wanted), plans[0])
    overlays = [{'type': 'rect', 'rect': measurement['result'].get('region'), 'label': 'Splice window'}]
    for row in target_rows:
        column = columns[row['band'] - 1]
        overlays.append({
            'type': 'rect',
            'rect': [column['bin'][0], column['top'], column['bin'][1], column['bottom']],
            'label': f'Gap {row["band"]}',
        })
    if selected:
        for strip in selected['strips']:
            overlays.append({
                'type': 'rect',
                'rect': [strip['left_px'], strip['top_px'], strip['right_px'], strip['bottom_px']],
                'label': f'{strip["label"]} {strip["width_mm"]:g} mm',
            })
    metrics = {
        'Gap limit (mm)': quantize(limit_mm, 3),
        'Allowance each side (mm)': quantize(allowance, 3),
        'Measured bands': sum(measured),
        'Unread bands': len(missing),
        'Over-limit bands': len(targets),
        'Stock widths (mm)': ', '.join(f'{value:g}' for value in catalogue),
        'Candidate plans': len(plans),
    }
    if selected:
        metrics.update({
            'Adopted plan': selected['code'],
            'Strips to lay': selected['pieces'],
            'Covered original area (mm²)': selected['area_mm2'],
        })
    return {
        'headline': 'Splice patch band order',
        'order_source': {
            'measurement_id': measurement['id'],
            'label': measurement['label'],
            'photo_id': photo['id'],
            'region': measurement['result'].get('region'),
        },
        'region': measurement['result'].get('region'),
        'limit_mm': quantize(limit_mm, 3),
        'allowance_mm': quantize(allowance, 3),
        'widths_mm': catalogue,
        'cloth_bounds_px': bounds,
        'targets': target_rows,
        'missing_bands': missing,
        'plans': plans,
        'selected_plan': selected['code'] if selected else None,
        'selected_strips': selected['strips'] if selected else [],
        'metrics': metrics,
        'warnings': warnings,
        'overlays': overlays,
        'series': [],
    }


def strip_roll_windows(strip):
    return sorted(float(value) for value in strip['roll_span_mm'])


def occlusion_mask(shape, patches, width, height):
    mask = np.zeros(shape, dtype=bool)
    listed = []
    for index, item in enumerate(patches, 1):
        box = region(mapping(item, 'Occlusion area').get('region'), width, height,
                     name=f'Occlusion {index}', minimum=2)
        mask[box.top:box.bottom, box.left:box.right] = True
        listed.append({'rect': box.payload(), 'label': f'Reflection {index}'})
    return mask, listed


def marker_mask(image, marker, tolerance):
    rgb = np.asarray(image, dtype=np.float32) / 255.0
    reference = np.array(MARKERS[marker], dtype=np.float32)
    distance = np.sqrt(np.sum((rgb - reference) ** 2, axis=2))
    mask = distance <= tolerance
    if not mask.any():
        return mask
    mask = ndimage.binary_closing(mask, structure=np.ones((3, 3), dtype=bool), iterations=1)
    return mask


def marker_bands(mask, scale, photo, bounds, min_area_mm2=6.0):
    labels, count = ndimage.label(mask, structure=np.ones((3, 3), dtype=np.int8))
    found = []
    minimum = max(4, int(min_area_mm2 / max(scale.x_mm * scale.y_mm, 1e-6)))
    for index in range(1, count + 1):
        part = labels == index
        area = int(np.count_nonzero(part))
        if area < minimum:
            continue
        rows = np.flatnonzero(part.any(axis=1))
        cols = np.flatnonzero(part.any(axis=0))
        top, bottom = int(rows[0]), int(rows[-1]) + 1
        found.append({
            'component': len(found) + 1,
            'rect': [int(cols[0]), top, int(cols[-1]) + 1, bottom],
            'area_px': area,
            'area_mm2': quantize(area * scale.x_mm * scale.y_mm, 2),
            'cross_span_mm': quantize((cols[-1] + 1 - cols[0]) * scale.x_mm, 3),
            'cross_start_mm': quantize((cols[0] - bounds[0]) * scale.x_mm, 3),
            'roll_span_mm': [
                quantize(value) for value in sorted((scale.roll_y(photo, top), scale.roll_y(photo, bottom)))
            ],
        })
    return found, labels


def check_strip(mask, occlusions, labels, strip, scale, photo, bounds, hole_mm):
    roll_a, roll_b = strip_roll_windows(strip)
    y_a = (roll_a - photo['origin_mm']) / (photo['direction'] * scale.y_mm)
    y_b = (roll_b - photo['origin_mm']) / (photo['direction'] * scale.y_mm)
    top, bottom = sorted((y_a, y_b))
    left = bounds[0] + strip['cross_span_mm'][0] / scale.x_mm
    right = bounds[0] + strip['cross_span_mm'][1] / scale.x_mm
    box = [int(math.floor(left)), int(math.floor(top)), int(math.ceil(right)), int(math.ceil(bottom))]
    box[0], box[1] = max(0, box[0]), max(0, box[1])
    box[2] = min(photo['width'], max(box[0] + 1, box[2]))
    box[3] = min(photo['height'], max(box[1] + 1, box[3]))
    inside = np.zeros_like(mask)
    inside[box[1]:box[3], box[0]:box[2]] = True
    assessable = inside & ~occlusions
    assessable_count = int(np.count_nonzero(assessable))
    covered = int(np.count_nonzero(inside & mask & ~occlusions))
    hole_px = hole_mm / scale.x_mm
    marked_columns = np.zeros(photo['width'], dtype=bool)
    marked_columns[box[0]:box[2]] = (mask & assessable).any(axis=0)[box[0]:box[2]]
    open_columns = np.zeros(photo['width'], dtype=bool)
    open_columns[box[0]:box[2]] = (assessable & ~mask).any(axis=0)[box[0]:box[2]]
    states = []
    for column in range(box[0], box[2]):
        if marked_columns[column]:
            states.append((column, 'marked'))
        elif open_columns[column]:
            states.append((column, 'missing'))
        else:
            states.append((column, 'pending'))
    missing_runs, pending_runs = [], []

    def collect(run_list, start, stop):
        if run_list and run_list[-1][1] == start:
            run_list[-1] = (run_list[-1][0], stop)
        else:
            run_list.append((start, stop))

    for column, state in states:
        if state == 'marked':
            continue
        target = pending_runs if state == 'pending' else missing_runs
        collect(target, column, column + 1)
    missing_runs = [run for run in missing_runs if run[1] - run[0] > hole_px]

    def spans(runs):
        return [{
            'from_mm': quantize((start - box[0]) * scale.x_mm, 2),
            'to_mm': quantize((stop - box[0]) * scale.x_mm, 2),
            'length_mm': quantize((stop - start) * scale.x_mm, 2),
        } for start, stop in runs]

    band_errors, band_pending = [], []
    for check in strip.get('band_checks', []):
        x1 = bounds[0] + check['cross_start_mm'] / scale.x_mm
        x2 = bounds[0] + check['cross_end_mm'] / scale.x_mm
        y1 = (check['required_roll_mm'][0] - photo['origin_mm']) / (photo['direction'] * scale.y_mm)
        y2 = (check['required_roll_mm'][1] - photo['origin_mm']) / (photo['direction'] * scale.y_mm)
        y1, y2 = sorted((y1, y2))
        xs = [max(0, int(math.floor(x1))), min(photo['width'], int(math.ceil(x2)))]
        ys = [max(0, int(math.floor(y1))), min(photo['height'], int(math.ceil(y2)))]
        if xs[1] <= xs[0] or ys[1] <= ys[0]:
            band_errors.append({
                'band': check['band'], 'bin': check['bin'],
                'note': 'This band seam and allowance fall outside the return photograph.',
            })
            continue
        window = np.zeros_like(mask)
        window[ys[0]:ys[1], xs[0]:xs[1]] = True
        assess = window & ~occlusions
        if not assess.any():
            band_pending.append({
                'band': check['band'], 'bin': check['bin'],
                'roll_mm': check['required_roll_mm'], 'note': 'Marked reflection covers this band window',
            })
            continue
        columns = np.unique(np.nonzero(mask & assess)[1])
        assessable_columns = np.unique(np.nonzero(assess)[1])
        ratio = 0.0 if not len(columns) else (columns[-1] + 1 - columns[0]) / max(1, len(assessable_columns))
        covered_width = columns[-1] + 1 - columns[0] if len(columns) else 0
        broken = max(0, assessable_columns[-1] + 1 - assessable_columns[0] - covered_width) if assessable_count else 0
        if ratio < 0.8 or broken > hole_px:
            band_errors.append({
                'band': check['band'], 'bin': check['bin'],
                'coverage_pct': quantize(ratio * 100, 1),
                'roll_mm': check['required_roll_mm'],
                'cross_mm': [check['cross_start_mm'], check['cross_end_mm']],
                'note': 'No continuous marker across this band seam and both allowances',
            })
    marker_length = None
    if covered:
        columns = np.flatnonzero((inside & mask & ~occlusions).any(axis=0))
        marker_length = quantize((columns[-1] + 1 - columns[0]) * scale.x_mm, 2)
    total = np.bincount(labels.ravel())
    strip_labels = np.unique(labels[inside & mask])
    shared = []
    attributable = np.zeros_like(mask)
    for value in strip_labels:
        if not value:
            continue
        inside_count = int(np.count_nonzero(labels[box[1]:box[3], box[0]:box[2]] == value))
        share = inside_count / max(1, int(total[value]))
        if share >= 0.8:
            attributable |= labels == value
        else:
            shared.append({'component': int(value), 'share_in_strip_pct': quantize(share * 100, 1)})
    independent_columns = np.unique(np.nonzero(attributable & inside & ~occlusions)[1])
    independent_ratio = 0.0
    if assessable_count:
        inspect = np.zeros_like(mask)
        inspect[box[1]:box[3], box[0]:box[2]] = True
        usable = np.unique(np.nonzero(inspect & ~occlusions)[1])
        independent_ratio = len(np.intersect1d(independent_columns, usable)) / max(1, len(usable))
    independent = independent_ratio >= 0.9
    status = 'complete'
    if band_errors or missing_runs:
        status = 'incomplete'
    elif pending_runs or band_pending or not independent:
        status = 'pending'
    return {
        'label': strip['label'],
        'expected_rect': box,
        'expected_roll_span_mm': strip['roll_span_mm'],
        'expected_cross_span_mm': strip['cross_span_mm'],
        'width_mm': strip['width_mm'],
        'length_mm': strip['length_mm'],
        'coverage_pct': quantize(covered / assessable_count * 100, 1) if assessable_count else 0.0,
        'independent_pct': quantize(independent_ratio * 100, 1),
        'independent': independent,
        'shared_marks': shared,
        'marker_length_mm': marker_length,
        'missing_runs': spans(missing_runs),
        'pending_runs': spans(pending_runs),
        'band_errors': band_errors,
        'band_pending': band_pending,
        'status': status,
    }


def patch_check(store, db, photo, request, calibration):
    scale = read_scale(calibration, required=True)
    order_id = required_text(request.get('measurement_id'), 'Adopted patch order', 40)
    order = get_measurement(db, order_id, photo['roll_id'], 'splice-patch')
    original = get_photo(db, order['photo_id'], photo['roll_id'])
    plan_code = request.get('plan') or order['result'].get('selected_plan')
    plan = next((item for item in order['result'].get('plans', []) if item['code'] == plan_code), None)
    if plan is None:
        raise ClientError('The adopted patch order has no stock plan to check.', 409)
    marker = choice(request.get('marker', 'lime'), 'Marker colour', tuple(MARKERS))
    tolerance = bounded_number(request.get('marker_tolerance', 0.22), 'Marker colour tolerance', 0.05, 0.6)
    hole_mm = bounded_number(request.get('hole_mm', 2), 'Largest allowed marker break', 0.1, 40)
    patches = item_list(request.get('patches', []), 'Occlusion areas', 0, 12)
    manual = request.get('cloth_edges_px')
    if manual is not None:
        manual = [bounded_number(manual[0], 'Left cloth edge', 0, photo['width']),
                  bounded_number(manual[1], 'Right cloth edge', 0, photo['width'])]
    else:
        manual = None
    bounds = cloth_bounds(store, photo, manual)
    if bounds is None:
        raise ClientError('Frame the full cloth width, or enter the left and right cloth edge columns.')
    image = crop_photo(store, photo, [0, 0, photo['width'], photo['height']])
    mask = marker_mask(image, marker, tolerance)
    occlusions, listed = occlusion_mask(mask.shape, patches, photo['width'], photo['height'])
    evidence = mask & ~occlusions
    labels, _ = ndimage.label(evidence, structure=np.ones((3, 3), dtype=np.int8))
    detections, _ = marker_bands(evidence, scale, photo, bounds)
    strips = []
    for strip in plan['strips']:
        strips.append(check_strip(
            evidence, occlusions, labels, strip, scale, photo, bounds, hole_mm,
        ))
    errors = [
        {
            'strip': row['label'], 'kind': 'gap',
            'from_mm': run['from_mm'], 'to_mm': run['to_mm'], 'length_mm': run['length_mm'],
            'note': f'{row["label"]} has no marker band between {run["from_mm"]:g} and '
                    f'{run["to_mm"]:g} mm from its start.',
        }
        for row in strips for run in row['missing_runs']
    ]
    errors.extend(
        {
            'strip': row['label'], 'kind': 'band', 'band': band['band'], 'bin': band['bin'],
            'note': band.get(
                'note',
                f'{row["label"]} does not cover band {band["band"]} through the seam and both allowances.',
            ),
        }
        for row in strips for band in row['band_errors']
    )
    pending = [
        {'strip': row['label'], **item} for row in strips
        for item in (row['pending_runs'] + row['band_pending'])
    ]
    expected_boxes = [row['expected_rect'] for row in strips]
    extra = []
    for detection in detections:
        x1, y1, x2, y2 = detection['rect']
        center = ((x1 + x2) / 2, (y1 + y2) / 2)
        if not any(box[0] <= center[0] <= box[2] and box[1] <= center[1] <= box[3] for box in expected_boxes):
            extra.append(detection)
    confirmed = bool(strips) and all(
        row['status'] == 'complete' and row['coverage_pct'] >= 97 and row['independent']
        for row in strips
    )
    boxes = expected_boxes + [item['rect'] for item in detections]
    if boxes:
        crop = [
            max(0, min(box[0] for box in boxes) - 24),
            max(0, min(box[1] for box in boxes) - 32),
            min(photo['width'], max(box[2] for box in boxes) + 24),
            min(photo['height'], max(box[3] for box in boxes) + 24),
        ]
    else:
        crop = [0, 0, photo['width'], photo['height']]
    overlays = []
    for row in strips:
        overlays.append({'type': 'rect', 'rect': row['expected_rect'], 'label': f'{row["label"]} expected'})
        x1, y1, x2, y2 = row['expected_rect']
        for run in row['missing_runs']:
            left = x1 + run['from_mm'] / scale.x_mm
            right = x1 + run['to_mm'] / scale.x_mm
            overlays.append({
                'type': 'rect', 'rect': [left, y1, right, y2],
                'label': f'{row["label"]} open {run["from_mm"]:g}–{run["to_mm"]:g} mm',
            })
    for detection in detections:
        overlays.append({'type': 'rect', 'rect': detection['rect'], 'label': f'Mark {detection["component"]}'})
    for item in listed:
        overlays.append({'type': 'rect', 'rect': item['rect'], 'label': item['label']})
    warnings = []
    if pending:
        warnings.append('Marked reflections or occlusions are listed as pending, not as cloth or patch evidence.')
    if extra:
        warnings.append(f'{len(extra)} marker band(s) fall outside the adopted order.')
    if not detections:
        warnings.append('No marker band of the chosen colour was found on this return photograph.')
    if not confirmed:
        warnings.append('Trial lay is not confirmed until every adopted strip has continuous marker evidence.')
    metrics = {
        'Adopted plan': plan_code,
        'Ordered strips': len(strips),
        'Detected marker bands': len(detections),
        'Complete strips': sum(row['status'] == 'complete' for row in strips),
        'Open holes': len(errors),
        'Pending occlusion': len(pending),
        'Trial lay confirmed': 'Yes' if confirmed else 'No',
    }
    return {
        'headline': 'Patch trial lay check',
        'order_measurement_id': order_id,
        'order_label': order['label'],
        'plan': plan_code,
        'original_photo_id': original['id'],
        'original_photo_label': original['label'],
        'return_photo_id': photo['id'],
        'return_photo_label': photo['label'],
        'marker': marker,
        'marker_tolerance': quantize(tolerance, 3),
        'hole_mm': quantize(hole_mm, 3),
        'cloth_bounds_px': bounds,
        'region': crop,
        'strips': strips,
        'detected_bands': detections,
        'errors': errors,
        'pending': pending,
        'occlusions': listed,
        'extra_marks': extra,
        'confirmed': confirmed,
        'metrics': metrics,
        'warnings': warnings,
        'overlays': overlays,
        'series': [],
        'sources': [
            {'photo_id': photo['id'], 'label': photo['label'], 'role': 'return photograph'},
            {'photo_id': original['id'], 'label': original['label'], 'role': 'original seam photograph'},
        ],
    }
