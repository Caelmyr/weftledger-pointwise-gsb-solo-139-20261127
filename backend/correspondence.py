"""Evidence-backed cell correspondence between two photographs of one swatch.

The rubbing photographs can shift slightly between exposures, so comparing the
same four sample corners pixel-for-pixel can mistake a displaced weave line for
wear.  This module divides the two existing sample boxes into a small grid and
matches each first-photo cell to the *same piece of cloth* in the second photo
with normalized cross correlation.

A cell is kept only when the match is strong, locally unique (a nearby
alternative covering different cloth is rejected so a repeated weave cannot
stand in), topologically consistent with its neighbours and non-overlapping.
Cells without enough photographic evidence stay blank.  Neighbouring kept
cells share their photographed corner points; nothing is flipped or borrowed
from another stretch of cloth.
"""
import math

import numpy as np
from PIL import Image
from scipy import ndimage, signal

from .media import crop_photo, grayscale
from .rectification import projective_transform
from .values import ClientError, bounded_integer, bounded_number, item_list, mapping, quantize, region

WORK_LIMIT = 760
MIN_CELL_PX = 26
# Band-pass scales: suppress the fine periodic weave (which repeats and gives
# ambiguous matches) while keeping the larger landmarks that identify a place.
BAND_NEAR = 4.0
BAND_FAR = 22.0

# (minimum correlation, minimum lead over the best alternative) per policy.
POLICIES = {
    'area': (0.50, 0.09),
    'firm': (0.62, 0.14),
}


def cloth_band(gray):
    """Low-frequency cloth signature used for locating the same patch."""
    return ndimage.gaussian_filter(gray, BAND_NEAR) - ndimage.gaussian_filter(gray, BAND_FAR)


def working_pair(store, photo, other, first, second):
    ratio = first.width / first.height / (second.width / second.height)
    if abs(ratio - 1) > 0.30:
        raise ClientError('The two sample boxes have different shapes. Select matching cloth corners.')
    work_w = min(first.width, second.width, WORK_LIMIT)
    work_h = min(first.height, second.height, WORK_LIMIT)
    size = (work_w, work_h)
    before = grayscale(crop_photo(store, photo, first.payload()).resize(size))
    after = grayscale(crop_photo(store, other, second.payload()).resize(size))
    return before, after


def normalized_correlation(first, second):
    """Full normalized cross correlation of ``first`` over ``second``."""
    centered = first - np.mean(first)
    norm = float(np.sqrt(np.sum(centered * centered)))
    if norm < 1e-9:
        return None
    raw = signal.fftconvolve(second, centered[::-1, ::-1], mode='valid')
    h, w = first.shape

    def integrals(values):
        grid = np.pad(np.cumsum(np.cumsum(values, axis=0), axis=1), ((1, 0), (1, 0)))
        return grid[h:, w:] - grid[:-h, w:] - grid[h:, :-w] + grid[:-h, :-w]

    second64 = second.astype(np.float64, copy=False)
    summed = integrals(second64)
    square = integrals(second64 * second64)
    local_norm = norm * np.sqrt(np.maximum(0.0, square - summed ** 2 / first.size))
    return np.divide(raw, local_norm, out=np.full(raw.shape, -1.0), where=local_norm > 1e-8)


def best_alternative(score_map, row, column, cell_h, cell_w):
    """Strongest correlation on genuinely different cloth (non-overlapping).

    Overlap is judged against half a cell: a match a full weave repeat away
    still overlaps a whole-cell box geometrically, but it is different cloth
    and must count as the competing alternative.
    """
    yy, xx = np.indices(score_map.shape)
    apart = (np.abs(xx - column) >= cell_w // 2) | (np.abs(yy - row) >= cell_h // 2)
    if not apart.any():
        return -1.0
    return float(np.max(score_map[apart]))


def cell_candidates(before, after, cols, rows, search_fraction):
    h, w = before.shape
    cell_w, cell_h = w // cols, h // rows
    margin_x = max(4, int(round(w * search_fraction)))
    margin_y = max(4, int(round(h * search_fraction)))
    candidates = []
    # Shrinkage between exposures makes the same cloth a slightly different
    # size; scan a small scale range so the match need not be equal-sized.
    scales = (1.0, 0.97, 1.03, 0.94, 1.06)
    for gy in range(rows):
        for gx in range(cols):
            left, top = gx * cell_w, gy * cell_h
            right = w if gx == cols - 1 else (gx + 1) * cell_w
            bottom = h if gy == rows - 1 else (gy + 1) * cell_h
            base_template = before[top:bottom, left:right]
            best = None
            for scale_value in scales:
                tw = max(MIN_CELL_PX, int(round((right - left) * scale_value)))
                th = max(MIN_CELL_PX, int(round((bottom - top) * scale_value)))
                if tw >= after.shape[1] or th >= after.shape[0]:
                    continue
                template = np.asarray(Image.fromarray(base_template).resize((tw, th), Image.Resampling.BILINEAR))
                scores = normalized_correlation(template, after)
                if scores is None:
                    continue
                allowed_x = (np.arange(scores.shape[1]) - left)
                allowed_y = (np.arange(scores.shape[0]) - top)
                allowed = (np.abs(allowed_x)[None, :] <= margin_x) & (np.abs(allowed_y)[:, None] <= margin_y)
                if not allowed.any():
                    continue
                chosen = np.where(allowed, scores, -1.1)
                match_row, match_col = np.unravel_index(np.argmax(chosen), chosen.shape)
                score = float(chosen[match_row, match_col])
                if best is None or score > best['score']:
                    alternative = best_alternative(scores, match_row, match_col, th, tw)
                    fit_left = min(int(match_col), after.shape[1] - tw)
                    fit_top = min(int(match_row), after.shape[0] - th)
                    best = {
                        'score': score,
                        'alternative': alternative,
                        'lead': score - alternative,
                        'match_b': [fit_left, fit_top, fit_left + tw, fit_top + th],
                        'template_scale': scale_value,
                    }
            if best is None:
                continue
            candidates.append({'gx': gx, 'gy': gy, 'cell_a': [left, top, right, bottom], **best})
    return candidates


def oriented(quad):
    """Clockwise convex quadrilateral with usable area."""
    points = np.asarray(quad, dtype=np.float64)
    edges = np.roll(points, -1, axis=0) - points
    cross = edges[:, 0] * np.roll(edges[:, 1], -1) - edges[:, 1] * np.roll(edges[:, 0], -1)
    area = abs(float(np.sum(points[:, 0] * np.roll(points[:, 1], -1)
                            - points[:, 1] * np.roll(points[:, 0], -1)))) / 2
    return bool(np.all(cross > 0)) and area >= 16.0


def enforce_topology(accepted):
    """Drop cells until the shared junction grid is globally monotonic.

    Grid rows must keep increasing X (and never move up), grid columns must
    keep increasing Y (and never move left).  A flipped photograph or a match
    borrowed from another stretch of cloth violates this even when its local
    correlation looks strong, so the weakest implicated cell is removed.
    """
    accepted = list(accepted)
    while len(accepted) > 1:
        estimates = {}
        for candidate in accepted:
            left, top, right, bottom = candidate['match_b']
            for key, (x, y) in zip(((candidate['gx'], candidate['gy']),
                                    (candidate['gx'] + 1, candidate['gy']),
                                    (candidate['gx'] + 1, candidate['gy'] + 1),
                                    (candidate['gx'], candidate['gy'] + 1)),
                                   ((left, top), (right, top), (right, bottom), (left, bottom))):
                estimates.setdefault(key, []).append((x, y))
        points = {key: np.median(values, axis=0) for key, values in estimates.items()}
        cell_keys = {(c['gx'], c['gy']) for c in accepted}
        offending = set()
        keys = set(points)
        for (gx, gy), point in points.items():
            right = (gx + 1, gy)
            below = (gx, gy + 1)
            if right in keys and (point[0] >= points[right][0] - 0.5 or point[1] > points[right][1] + 0.5):
                offending.update(cell_keys & {(gx - 1, gy), (gx, gy)})
            if below in keys and (point[1] >= points[below][1] - 0.5 or point[0] > points[below][0] + 0.5):
                offending.update(cell_keys & {(gx, gy - 1), (gx, gy)})
        if not offending:
            return accepted
        weakest = min((c for c in accepted if (c['gx'], c['gy']) in offending),
                      key=lambda item: item['score'])
        weakest['reject'] = 'grid topology inconsistent with neighbours'
        accepted.remove(weakest)
    return accepted


def grid_plan(before, after, cols, rows, policy):
    """Return accepted cells and shared junction points for one policy."""
    threshold, margin = POLICIES[policy]
    band_before, band_after = cloth_band(before), cloth_band(after)
    candidates = cell_candidates(band_before, band_after, cols, rows, 0.55)
    qualified = [c for c in candidates if c['score'] >= threshold and c['lead'] >= margin]
    # Greedy by strongest evidence; geometry is checked against accepted cells.
    qualified.sort(key=lambda item: (-item['score'], item['gy'], item['gx']))
    accepted = []
    occupied = np.zeros(after.shape, dtype=bool)
    for candidate in qualified:
        left, top, right, bottom = candidate['match_b']
        if left < 0 or top < 0 or right > after.shape[1] or bottom > after.shape[0]:
            continue
        quad = [[left, top], [right, top], [right, bottom], [left, bottom]]
        if not oriented(quad):
            candidate['reject'] = 'flipped or degenerate'
            continue
        if occupied[top:bottom, left:right].any():
            candidate['reject'] = 'overlaps another evidenced cell'
            continue
        accepted.append(candidate)
        occupied[top:bottom, left:right] = True
    accepted = enforce_topology(accepted)

    # Shared photographed junctions: each grid corner is the median estimate of
    # every kept cell touching it, so neighbouring cells use the same point.
    junction = {}
    for candidate in accepted:
        left, top, right, bottom = candidate['match_b']
        corners = [(left, top), (right, top), (right, bottom), (left, bottom)]
        for corner, (x, y) in zip(((candidate['gx'], candidate['gy']),
                                   (candidate['gx'] + 1, candidate['gy']),
                                   (candidate['gx'] + 1, candidate['gy'] + 1),
                                   (candidate['gx'], candidate['gy'] + 1)), corners):
            junction.setdefault(corner, []).append((x, y))
    points = {key: [float(np.median([p[0] for p in values])),
                    float(np.median([p[1] for p in values]))]
              for key, values in junction.items()}

    cells = []
    kept = {(c['gx'], c['gy']) for c in accepted}
    rejected = {(c['gx'], c['gy']): c.get('reject', 'insufficient photographic evidence')
                for c in candidates if (c['gx'], c['gy']) not in kept}
    for gy in range(rows):
        for gx in range(cols):
            entry = {'gx': gx, 'gy': gy, 'evidenced': (gx, gy) in kept}
            if entry['evidenced']:
                source = next(c for c in accepted if c['gx'] == gx and c['gy'] == gy)
                entry.update({
                    'cell_a': source['cell_a'],
                    'quad_b': [points[(gx, gy)], points[(gx + 1, gy)],
                               points[(gx + 1, gy + 1)], points[(gx, gy + 1)]],
                    'score': quantize(source['score']),
                    'alternative': quantize(source['alternative']),
                    'lead': quantize(source['lead']),
                })
            else:
                left, top = gx * (before.shape[1] // cols), gy * (before.shape[0] // rows)
                right = before.shape[1] if gx == cols - 1 else (gx + 1) * (before.shape[1] // cols)
                bottom = before.shape[0] if gy == rows - 1 else (gy + 1) * (before.shape[0] // rows)
                entry['cell_a'] = [left, top, right, bottom]
                entry['reason'] = rejected.get((gx, gy), 'insufficient photographic evidence')
            cells.append(entry)
    junctions = [
        {'gx': gx, 'gy': gy, 'point_b': [quantize(x, 3), quantize(y, 3)]}
        for (gx, gy), (x, y) in sorted(points.items())
    ]
    scores = [c['score'] for c in accepted]
    return {
        'policy': policy,
        'grid': [cols, rows],
        'work_size': [before.shape[1], before.shape[0]],
        'cells': cells,
        'junctions': junctions,
        'evidenced_cells': len(accepted),
        'total_cells': cols * rows,
        'evidenced_fraction': quantize(len(accepted) / (cols * rows), 4),
        'median_score': quantize(float(np.median(scores)), 4) if scores else None,
        'minimum_score': quantize(float(min(scores)), 4) if scores else None,
        'threshold': threshold,
        'alternative_margin': margin,
    }


def build_plans(store, photo, other, request):
    first = region(request.get('region'), photo['width'], photo['height'],
                   name='First sample box', minimum=18, maximum_area=2_400_000)
    second = region(request.get('second_region'), other['width'], other['height'],
                    name='Second sample box', minimum=18, maximum_area=2_400_000)
    cols = bounded_integer(request.get('grid_cols', 4), 'Grid columns', 2, 12)
    rows = bounded_integer(request.get('grid_rows', 4), 'Grid rows', 2, 12)
    before, after = working_pair(store, photo, other, first, second)
    if min(before.shape) // max(cols, rows) < MIN_CELL_PX:
        raise ClientError(f'Each grid cell must cover at least {MIN_CELL_PX} px. Use a coarser grid.')
    plans = {policy: grid_plan(before, after, cols, rows, policy) for policy in POLICIES}
    return first, second, plans


def validate_payload(payload, work_w, work_h):
    """Validate an adopted grid plan echoed back from the client."""
    payload = mapping(payload, 'Correspondence plan')
    grid = item_list(payload.get('grid'), 'Correspondence grid', 2, 2)
    cols = bounded_integer(grid[0], 'Grid columns', 2, 12)
    rows = bounded_integer(grid[1], 'Grid rows', 2, 12)
    stated = payload.get('work_size')
    if stated is not None:
        stated_size = item_list(stated, 'Correspondence work size', 2, 2)
        if int(stated_size[0]) != work_w or int(stated_size[1]) != work_h:
            raise ClientError('The correspondence work size no longer matches these sample boxes.')
    raw_cells = item_list(payload.get('cells'), 'Correspondence cells', cols * rows, cols * rows)
    cells = []
    for index, raw in enumerate(raw_cells):
        entry = mapping(raw, f'Cell {index + 1}')
        gx = bounded_integer(entry.get('gx'), 'Cell column', 0, cols - 1)
        gy = bounded_integer(entry.get('gy'), 'Cell row', 0, rows - 1)
        if gx != index % cols or gy != index // cols:
            raise ClientError('Correspondence cells arrived out of grid order.')
        cell_a = region(entry.get('cell_a'), work_w, work_h, name=f'Cell {index + 1}', minimum=4)
        record = {'gx': gx, 'gy': gy, 'evidenced': bool(entry.get('evidenced')),
                  'cell_a': cell_a.payload()}
        if record['evidenced']:
            quad = item_list(entry.get('quad_b'), f'Cell {index + 1} corners', 4, 4)
            points = []
            for corner in quad:
                pair = item_list(corner, f'Cell {index + 1} corner', 2, 2)
                bounded_number(pair[0], 'Matched corner X', -0.5, work_w)
                bounded_number(pair[1], 'Matched corner Y', -0.5, work_h)
                points.append([pair[0], pair[1]])
            if not oriented(points):
                raise ClientError(f'Cell {index + 1} is flipped or degenerate.')
            for corner_x, corner_y in points:
                if not (-0.5 <= corner_x <= work_w and -0.5 <= corner_y <= work_h):
                    raise ClientError(f'Cell {index + 1} leaves the second sample box.')
            record['quad_b'] = points
            record['score'] = entry.get('score')
        cells.append(record)
    # No two evidenced cells may claim the same second-photo pixels. Cells on
    # the same grid share edges and junction points, which is allowed; only an
    # overlap of one quad's interior with another quad is rejected.
    def interior_intersects(one, another):
        ax = sorted(point[0] for point in one)
        ay = sorted(point[1] for point in one)
        bx = sorted(point[0] for point in another)
        by = sorted(point[1] for point in another)
        return (min(ax[2], bx[2]) > max(ax[1], bx[1]) + 0.5
                and min(ay[2], by[2]) > max(ay[1], by[1]) + 0.5)

    quads = [record['quad_b'] for record in cells if record['evidenced']]
    for index, quad in enumerate(quads):
        for other in quads[index + 1:]:
            if interior_intersects(quad, other):
                raise ClientError('Correspondence plan overlaps itself in the second photograph.')
    return {
        'policy': payload.get('policy', 'adopted'),
        'grid': [cols, rows],
        'work_size': [work_w, work_h],
        'cells': cells,
        'evidenced_cells': sum(c['evidenced'] for c in cells),
        'total_cells': cols * rows,
        'evidenced_fraction': quantize(sum(c['evidenced'] for c in cells) / (cols * rows), 4),
    }


def load_correspondence(store, photo, other, request):
    """Resolve the adopted plan, or build the two trial plans."""
    first, second, plans = build_plans(store, photo, other, request)
    chosen = request.get('correspondence')
    if chosen is None:
        return first, second, plans, None
    policy = mapping(chosen, 'Correspondence plan').get('policy', 'area')
    if policy not in POLICIES:
        raise ClientError('Choose the area-preserving or firm-match trial layout.')
    work_w, work_h = plans[policy]['work_size']
    return first, second, plans, validate_payload(chosen, work_w, work_h)


def work_to_original(rect, roi, work_w, work_h):
    step_x, step_y = roi.width / work_w, roi.height / work_h
    return [
        roi.left + math.floor(rect[0] * step_x),
        roi.top + math.floor(rect[1] * step_y),
        min(roi.right, roi.left + math.ceil(rect[2] * step_x)),
        min(roi.bottom, roi.top + math.ceil(rect[3] * step_y)),
    ]


def warp_cell(after, cell):
    """Warp the matched second-photo cell onto the first cell's pixel grid."""
    left, top, right, bottom = cell['cell_a']
    target = np.array([[left, top], [right - 1, top], [right - 1, bottom - 1], [left, bottom - 1]],
                      dtype=np.float64)
    source = np.asarray(cell['quad_b'], dtype=np.float64).copy()
    source[:, 0] -= 0.5
    source[:, 1] -= 0.5
    target[:, 0] += 0.5
    target[:, 1] += 0.5
    matrix = projective_transform(target, source)
    yy, xx = np.mgrid[top:bottom, left:right].astype(np.float64)
    z = matrix[2, 0] * xx + matrix[2, 1] * yy + matrix[2, 2]
    map_x = (matrix[0, 0] * xx + matrix[0, 1] * yy + matrix[0, 2]) / z
    map_y = (matrix[1, 0] * xx + matrix[1, 1] * yy + matrix[1, 2]) / z
    return ndimage.map_coordinates(after, [map_y, map_x], order=1, mode='nearest')


def aligned_arrays(before, after, plan):
    """Cell-wise aligned second image and the evidenced-pixel mask."""
    aligned = np.zeros_like(after)
    mask = np.zeros(before.shape, dtype=bool)
    for cell in plan['cells']:
        if not cell['evidenced']:
            continue
        left, top, right, bottom = cell['cell_a']
        aligned[top:bottom, left:right] = warp_cell(after, cell)
        mask[top:bottom, left:right] = True
    return aligned, mask
