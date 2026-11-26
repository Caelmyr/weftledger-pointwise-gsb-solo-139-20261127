import math

import numpy as np
from scipy import ndimage

from .calibration import read_scale
from .media import crop_photo, grayscale
from .signal import smooth
from .values import bounded_integer, bounded_number, mask_runs, percentiles, quantize, region, robust_spread


def one_column(profile, minimum_gap, maximum_gap, target, tolerance):
    profile = smooth(profile, 3)
    background = float(np.percentile(profile, 75))
    spread = robust_spread(profile)
    cutoff = background - max(tolerance, 2.0 * spread)
    dark = profile < cutoff
    pairs = []
    for start, end in mask_runs(dark):
        gap = end - start
        if start < 2 or end > len(profile) - 2 or not minimum_gap <= gap <= maximum_gap:
            continue
        inner_samples = profile[start:end]
        a_side = profile[max(0, start - 8):start]
        b_side = profile[end:min(len(profile), end + 8)]
        delta_a = float(np.median(a_side) - np.median(inner_samples))
        delta_b = float(np.median(b_side) - np.median(inner_samples))
        center = (start + end - 1) / 2
        if min(delta_a, delta_b) < tolerance * 0.7:
            continue
        score = min(delta_a, delta_b) * 1.4 - abs(center - target) / len(profile) * 0.22
        pairs.append((score, start, end, delta_a, delta_b))
    return sorted(pairs, reverse=True)


def provisional_columns(gray, roi, bins, minimum_gap, maximum_gap, target, contrast):
    period = max(1, math.ceil(roi.width / bins))
    readings = []
    for left in range(0, roi.width, period):
        right = min(left + period, roi.width)
        signal = np.median(gray[:, left:right], axis=1)
        candidates = one_column(signal, minimum_gap, maximum_gap, target, contrast)
        readings.append({
            'bin': [left + roi.left, right + roi.left],
            'x': (left + right - 1) / 2 + roi.left,
            'candidates': candidates,
        })
    return readings


def join_score(first, second, jump):
    if first is None or second is None:
        return 0.08 if first is not second else 0
    top = abs(first[1] - second[1])
    bottom = abs(first[2] - second[2])
    if max(top, bottom) > jump:
        return math.inf
    return (top + bottom) * 0.1 / jump


def select_splice(readings, jump):
    layers = []
    previous_candidates = [None]
    previous_cost = np.zeros(1)
    for record in readings:
        current = [None] + record['candidates'][:7]
        cost = []
        back = []
        for candidate in current:
            transition = [
                before + join_score(earlier, candidate, jump)
                for earlier, before in zip(previous_candidates, previous_cost)
            ]
            best = int(np.argmin(transition))
            back.append(best)
            cost.append(transition[best] + (0.03 if candidate is None else -candidate[0]))
        previous_candidates = current
        previous_cost = cost
        layers.append((current, back))
    active = int(np.argmin(previous_cost))
    out = []
    for layer, links in reversed(layers):
        out.append(layer[active])
        active = links[active]
    return out[::-1]


def adjacent_allowance(gray, start, end, x_start, x_stop, target_span):
    before_start = max(0, start - target_span)
    after_end = min(gray.shape[0], end + target_span)
    before = gray[before_start:start, x_start:x_stop]
    after = gray[end:after_end, x_start:x_stop]
    if min(before.shape[0], after.shape[0]) < 2:
        return {'before_px': None, 'after_px': None, 'contrast_step': None, 'edge_noise': None}
    focus_a = ndimage.sobel(before, axis=0)
    focus_b = ndimage.sobel(after, axis=0)
    return {
        'before_px': start - before_start,
        'after_px': after_end - end,
        'contrast_step': quantize(float(np.median(after) - np.median(before))),
        'edge_noise': quantize((np.abs(focus_a).mean() + np.abs(focus_b).mean()) / 2),
    }


def gap_bins(readings, selection, roi, photo, scale, gray, allowance_window):
    final = []
    for row, candidate in zip(readings, selection):
        converted = {
            'x': row['x'],
            'bin': row['bin'],
            'candidate_count': len(row['candidates']),
            'top': None,
            'bottom': None,
            'gap_px': None,
            'gap_mm': None,
        }
        if candidate is not None:
            _, start, stop, delta_a, delta_b = candidate
            converted.update(top=roi.top + start, bottom=roi.top + stop, gap_px=stop - start)
            converted['flank_contrasts'] = [quantize(delta_a), quantize(delta_b)]
            converted['roll_span_mm'] = scale.calibrated_span(photo, roi.top + start, roi.top + stop) if scale else None
            converted['gap_mm'] = quantize((stop - start) * scale.y_mm) if scale else None
            converted.update(adjacent_allowance(
                gray, start, stop, row['bin'][0] - roi.left, row['bin'][1] - roi.left, allowance_window
            ))
        final.append(converted)
    return final


def splice_overlays(bins):
    overlays = []
    found = [item['top'] is not None for item in bins]
    for first, end in mask_runs(found):
        for flank in ['top', 'bottom']:
            coords = [[row['x'], row[flank]] for row in bins[first:end]]
            if len(coords) > 1:
                overlays.append({'type': 'line', 'points': coords, 'label': f'Splice {flank}'})
            else:
                overlays.append({'type': 'point', 'point': coords[0], 'label': f'Splice {flank}'})
    return overlays


def splice_check(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'], minimum=28, maximum_area=2_800_000)
    bins = bounded_integer(request.get('bands', 24), 'Columns', 4, 100)
    target = bounded_number(request.get('target_px', roi.center[1]), 'Expected splice Y', roi.top, roi.bottom - 1)
    minimum = bounded_integer(request.get('min_gap_px', 3), 'Minimum gap', 2, roi.height // 2)
    maximum = bounded_integer(request.get('max_gap_px', min(44, roi.height - 4)), 'Maximum gap', minimum + 1, roi.height - 3)
    contrast = bounded_number(request.get('contrast', 0.095), 'Expected contrast', 0.025, 0.9)
    maximum_mm = bounded_number(request.get('limit_mm', 0), 'Maximum accepted gap (mm)', 0, 100)
    jump = bounded_integer(request.get('max_jump_px', 15), 'Maximum splice rise', 2, roi.height)
    allowance = bounded_integer(request.get('allowance_px', 14), 'Flank inspection length', 2, roi.height)
    gray = grayscale(crop_photo(store, photo, roi.payload()))
    scale = read_scale(calibration)
    measures = provisional_columns(gray, roi, bins, minimum, maximum, target - roi.top, contrast)
    picked = select_splice(measures, jump)
    result = gap_bins(measures, picked, roi, photo, scale, gray, allowance)
    bounded = [entry for entry in result if entry['gap_px'] is not None]
    max_gap = max((entry['gap_px'] for entry in bounded), default=None)
    max_mm = max((entry['gap_mm'] for entry in bounded), default=None) if scale else None
    over_limit = sum(entry['gap_mm'] > maximum_mm for entry in bounded) if scale and maximum_mm else None
    groups = mask_runs([item['gap_px'] is not None for item in result])
    warnings = []
    if len(bounded) != len(result):
        warnings.append('Unclear columns are left open in the gap chart.')
    if not scale:
        warnings.append('Gap width is in pixels until the photograph is calibrated.')
    if over_limit:
        warnings.append('One or more visible gap measurements are above your limit.')
    return {
        'headline': 'Splice gap and flanks',
        'metrics': {
            'Measured columns': len(bounded),
            'Missing columns': len(result) - len(bounded),
            'Evidence runs': len(groups),
            'Widest gap (px)': max_gap,
            'Widest gap (mm)': max_mm,
            'Over limit': over_limit,
        },
        'region': roi.payload(),
        'columns': result,
        'width_percentiles_px': percentiles([row['gap_px'] for row in bounded]),
        'evidence_runs': [
            {'left_px': result[a]['bin'][0], 'right_px': result[b - 1]['bin'][1], 'columns': b - a}
            for a, b in groups
        ],
        'warnings': warnings,
        'overlays': [{'type': 'rect', 'rect': roi.payload(), 'label': 'Splice window'}] + splice_overlays(result),
        'series': [{'label': 'Gap width', 'points': [
            {'x': row['x'], 'y': row['gap_mm'] if scale else row['gap_px']} for row in result
        ]}],
    }
