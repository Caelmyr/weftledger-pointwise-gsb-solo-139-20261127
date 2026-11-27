import math

import numpy as np
from scipy import ndimage

from .calibration import read_scale
from .correspondence import (
    aligned_arrays, build_plans, load_correspondence, validate_payload, work_to_original,
)
from .media import crop_photo, grayscale
from .values import ClientError, bounded_integer, bounded_number, choice, item_list, mapping, mask_runs, percentiles, point, quantize, region

def normalize_reference(before, after):
    a10, a50, a90 = np.percentile(before, [10, 50, 90])
    b10, b50, b90 = np.percentile(after, [10, 50, 90])
    if b90 - b10 < 0.015 or a90 - a10 < 0.015:
        gain = 1.0
    else:
        gain = float(np.clip((a90 - a10) / (b90 - b10), 0.5, 2))
    bias = a50 - gain * b50
    return gain, float(bias)


def patch_adjustment(store, photo, other, request):
    reference_a = request.get('reference_region')
    reference_b = request.get('second_reference')
    if (reference_a is None) != (reference_b is None):
        raise ClientError('Draw both untreated reference boxes or leave both blank.')
    if reference_a is None:
        return 1.0, 0.0
    before = region(reference_a, photo['width'], photo['height'], name='Untreated first area',
                    minimum=8, maximum_area=350000)
    after = region(reference_b, other['width'], other['height'], name='Untreated second area',
                   minimum=8, maximum_area=350000)
    return normalize_reference(
        grayscale(crop_photo(store, photo, before.payload())), grayscale(crop_photo(store, other, after.payload()))
    )


def local_texture(gray, radius):
    mean = ndimage.uniform_filter(gray, size=radius, mode='reflect')
    square_mean = ndimage.uniform_filter(gray ** 2, size=radius, mode='reflect')
    return np.sqrt(np.maximum(0.0, square_mean - mean ** 2))


def abrasion_residual(before, after, cutoff, radius, mask=None):
    gray_before = ndimage.gaussian_filter(before, sigma=0.75)
    gray_after = ndimage.gaussian_filter(after, sigma=0.75)
    luma_difference = gray_after - gray_before
    texture_before = local_texture(gray_before, radius)
    texture_after = local_texture(gray_after, radius)
    difference = texture_after - texture_before
    gloss = np.abs(luma_difference)
    variation = max(0.011, 2.2 * robust_spread(difference[mask] if mask is not None else difference))
    changed = (gloss >= cutoff) | (np.abs(difference) >= variation)
    if mask is not None:
        changed &= mask
    changed = ndimage.binary_opening(changed, iterations=1)
    changed = ndimage.binary_closing(changed, iterations=1)
    if mask is not None:
        changed &= mask
    return luma_difference, difference, changed, texture_before, texture_after, variation


def robust_spread(values, center=None):
    if center is None:
        center = np.median(values)
    return float(1.4826 * np.median(np.abs(values - center)))


def fit_original(roi, sample_rect, shape):
    height, width = shape
    a, b, c, d = sample_rect
    step_x, step_y = roi.width / width, roi.height / height
    return [
        roi.left + math.floor(a * step_x),
        roi.top + math.floor(b * step_y),
        min(roi.right, roi.left + math.ceil(c * step_x)),
        min(roi.bottom, roi.top + math.ceil(d * step_y)),
    ]


def changed_clusters(mask, luma, texture, roi_a, roi_b, minimum):
    objects, count = ndimage.label(mask)
    sizes = np.bincount(objects.ravel(), minlength=count + 1)
    intervals = ndimage.find_objects(objects)
    records = []
    order = sorted(np.flatnonzero(sizes >= minimum), key=lambda label: -sizes[label])
    for label in order:
        if label <= 0 or len(records) >= 45:
            continue
        yy, xx = intervals[label - 1]
        hits = objects[yy, xx] == label
        box = [xx.start, yy.start, xx.stop, yy.stop]
        record = {
            'number': len(records) + 1,
            'region_a': fit_original(roi_a, box, mask.shape),
            'region_b': fit_original(roi_b, box, mask.shape),
            'area_samples': int(hits.sum()),
            'lightness_shift': quantize(np.median(luma[yy, xx][hits])),
            'texture_shift': quantize(np.median(texture[yy, xx][hits])),
        }
        records.append(record)
    return records


def abrasion_bands(mask, texture, roi, count, evidence=None):
    step = max(1, math.ceil(mask.shape[0] / count))
    records = []
    for y in range(0, mask.shape[0], step):
        stop = min(mask.shape[0], y + step)
        changed = mask[y:stop]
        roughness = texture[y:stop]
        band_evidence = evidence[y:stop] if evidence is not None else np.ones_like(changed)
        evidenced_pixels = max(1, int(band_evidence.sum()))
        records.append({
            'y': quantize(roi.top + (y + stop - 1) / 2 * roi.height / mask.shape[0]),
            'fraction': quantize(changed.sum() / evidenced_pixels * 100, 2),
            'texture_change': quantize(np.median(roughness[band_evidence]) if band_evidence.any()
                                       else np.median(roughness)),
        })
    return records


def work_point_to_original(point, roi, work_w, work_h):
    return [
        quantize(roi.left + point[0] * roi.width / work_w, 2),
        quantize(roi.top + point[1] * roi.height / work_h, 2),
    ]


def cell_overlays(plan, roi_a, roi_b, work_w, work_h, side):
    """Grid outlines for one photo; blank cells are dashed and labelled."""
    overlays = []
    for cell in plan['cells']:
        label = f"Cell {cell['gx'] + 1}-{cell['gy'] + 1}"
        if side == 'first' or not cell['evidenced']:
            rect = work_to_original(cell['cell_a'], roi_a, work_w, work_h)
            overlays.append({'type': 'rect', 'rect': rect, 'side': 'first',
                             'label': label + ('' if cell['evidenced'] else ' · no evidence'),
                             'dashed': not cell['evidenced']})
        else:
            overlays.append({
                'type': 'polygon',
                'points': [work_point_to_original(point, roi_b, work_w, work_h)
                           for point in cell['quad_b']],
                'side': 'second',
                'label': label,
            })
    return overlays


def evaluate_plan(store, photo, other, request, first, second, plan, calibration):
    work_w, work_h = plan['work_size']
    before_image = crop_photo(store, photo, first.payload()).resize((work_w, work_h))
    after_image = crop_photo(store, other, second.payload()).resize((work_w, work_h))
    before = grayscale(before_image)
    after_raw = grayscale(after_image)
    gain, bias = patch_adjustment(store, photo, other, request)
    adjusted = np.clip(after_raw * gain + bias, 0, 1)
    aligned, mask = aligned_arrays(before, adjusted, plan)
    cutoff = bounded_number(request.get('minimum_change', 0.068), 'Brightness change', 0.01, 0.7)
    radius = bounded_integer(request.get('window_px', 9), 'Texture window', 3, 45)
    luma, texture, changed, t1, t2, variation = abrasion_residual(before, aligned, cutoff, radius, mask)
    minimum = bounded_integer(request.get('cluster_px', 18), 'Minimum changed sample area', 2, before.size)
    records = changed_clusters(changed, luma, texture, first, second, minimum)
    bands = abrasion_bands(changed, texture, first, 20, evidence=mask)
    counts = changed.sum(axis=1) >= 0.30 * np.maximum(1, mask.sum(axis=1))
    scale = read_scale(calibration)
    evidenced_pixels = int(mask.sum())
    changed_pixels = int(changed.sum())
    area_factor = first.area / before.size
    original_area = area_factor * changed_pixels
    physical_area = original_area * scale.x_mm * scale.y_mm if scale else None
    summary = {
        'evidenced_cells': plan['evidenced_cells'],
        'total_cells': plan['total_cells'],
        'evidenced_area_pct': quantize(plan['evidenced_fraction'] * 100, 2),
        'median_match': plan.get('median_score'),
        'changed_pct_of_evidence': quantize(changed_pixels / max(1, evidenced_pixels) * 100, 2),
        'changed_pct_of_box': quantize(changed_pixels / before.size * 100, 2),
        'changed_mm2': quantize(physical_area, 2) if physical_area is not None else None,
        'major_swaths': len(mask_runs(counts)),
    }
    payload = {
        'summary': summary,
        'metrics': {
            'Changed area within evidence (%)': summary['changed_pct_of_evidence'],
            'Changed area of full box (%)': summary['changed_pct_of_box'],
            'Changed area (mm²)': summary['changed_mm2'],
            'Evidenced cloth area (%)': summary['evidenced_area_pct'],
            'Evidenced grid cells': f"{plan['evidenced_cells']} / {plan['total_cells']}",
            'Median texture match': plan.get('median_score'),
            'Major swaths': summary['major_swaths'],
        },
        'brightness_percentiles': percentiles(luma[mask].ravel()) if evidenced_pixels else [],
        'texture_percentiles': percentiles(texture[mask].ravel()) if evidenced_pixels else [],
        'adjustment': {'gain': quantize(gain), 'offset': quantize(bias), 'texture_cutoff': quantize(variation)},
        'regions': records,
        'bands': bands,
        'overlays': cell_overlays(plan, first, second, work_w, work_h, 'first')
        + cell_overlays(plan, first, second, work_w, work_h, 'second'),
    }
    return payload


def abrasion_check(store, photo, other, request, calibration):
    first, second, plans, adopted = load_correspondence(store, photo, other, request)
    evaluations = {
        policy: evaluate_plan(store, photo, other, request, first, second, plan, calibration)
        for policy, plan in plans.items()
    }
    if adopted is None:
        chosen_policy = 'area'
        chosen_plan = plans['area']
    else:
        chosen_policy = adopted['policy']
        chosen_plan = adopted
    selected = evaluations[chosen_policy] if chosen_policy in evaluations \
        else evaluate_plan(store, photo, other, request, first, second, adopted, calibration)
    warnings = [
        'Only evidenced grid cells are compared; blank cells held no trustworthy same-cloth match.',
        'Match physical patch corners and light direction for a useful wear reading.',
    ]
    if chosen_plan['evidenced_cells'] == 0:
        warnings.append('No cell could be matched to the same cloth. Tighten the sample boxes or coarsen the grid.')
    return {
        'headline': 'Before/after wear comparison',
        'metrics': selected['metrics'],
        'brightness_percentiles': selected['brightness_percentiles'],
        'texture_percentiles': selected['texture_percentiles'],
        'adjustment': selected['adjustment'],
        'first_region': first.payload(),
        'second_region': second.payload(),
        'regions': selected['regions'],
        'bands': selected['bands'],
        'warnings': warnings,
        'plans': [
            {
                'policy': policy,
                'label': 'Preserve measured area' if policy == 'area' else 'Firm texture lock',
                'plan': plans[policy],
                'summary': evaluations[policy]['summary'],
                'metrics': evaluations[policy]['metrics'],
                'overlays': evaluations[policy]['overlays'],
            }
            for policy in ('area', 'firm')
        ],
        'adopted_policy': chosen_policy,
        'adopted_plan': chosen_plan,
        'overlays': selected['overlays'],
        'series': [{'label': 'Changed area by row (%)', 'points': [
            {'x': band['y'], 'y': band['fraction']} for band in selected['bands']
        ]}],
    }


def masked_dimensions(points, scales):
    a = np.asarray(points, dtype=np.float64)
    deltas = np.roll(a, -1, axis=0) - a
    sides = np.linalg.norm(deltas * np.array(scales), axis=1)
    anchors = a * np.array(scales)
    rolled = np.roll(anchors, -1, axis=0)
    area = 0.5 * abs(float(np.sum(anchors[:, 0] * rolled[:, 1] - rolled[:, 0] * anchors[:, 1])))
    turn = deltas[:, 0] * np.roll(deltas[:, 1], -1) - deltas[:, 1] * np.roll(deltas[:, 0], -1)
    if not (np.all(turn > 0) or np.all(turn < 0)) or area < 1:
        raise ClientError('Choose four corners in order around each fabric swatch.')
    return sides, area


def corner_shrinkage(photo, other, request, scale_a, scale_b):
    first_list = item_list(request.get('points'), 'Before corner points', 4, 4)
    second_list = item_list(request.get('second_points'), 'After corner points', 4, 4)
    first = [point(value, photo['width'], photo['height'], 'Before corner') for value in first_list]
    second = [point(value, other['width'], other['height'], 'After corner') for value in second_list]
    a, area_a = masked_dimensions(first, (scale_a.x_mm, scale_a.y_mm))
    b, area_b = masked_dimensions(second, (scale_b.x_mm, scale_b.y_mm))
    change = (b - a) / a * 100
    rows = [
        {'edge': index, 'before_mm': quantize(before), 'after_mm': quantize(after), 'change_pct': quantize(delta, 2)}
        for index, (before, after, delta) in enumerate(zip(a, b, change), 1)
    ]
    return {
        'method': 'corners',
        'metrics': {
            'Across-swatch change (%)': quantize(np.mean(change[[0, 2]]), 2),
            'Along-swatch change (%)': quantize(np.mean(change[[1, 3]]), 2),
            'Surface area change (%)': quantize((area_b - area_a) / area_a * 100, 2),
        },
        'before': first,
        'after': second,
        'sides': rows,
        'area_mm2': {'before': quantize(area_a), 'after': quantize(area_b)},
        'lines': [],
        'directions': [],
        'overlays': [{'type': 'line', 'points': first + first[:1], 'label': 'Before corners'}],
        'warnings': ['Start with the same corner in both photos and move round the edges in the same order.'],
    }


def point_in_cells(u, v, cols, rows, evidenced):
    gx = min(cols - 1, max(0, int(math.floor(u * cols))))
    gy = min(rows - 1, max(0, int(math.floor(v * rows))))
    return (gx, gy) in evidenced


def line_evidence(u_axis, fixed, samples, cols, rows, evidenced):
    """A complete measured line only counts if every sample lies in an
    evidenced cell. Broken evidence is reported, never summed into a line."""
    complete = all(
        point_in_cells(u if u_axis else fixed, fixed if u_axis else u, cols, rows, evidenced)
        for u in samples
    )
    covered = sum(
        point_in_cells(u if u_axis else fixed, fixed if u_axis else u, cols, rows, evidenced)
        for u in samples
    )
    return complete, covered / len(samples)


def evidence_line_shrinkage(calibration, other_calibration, first, second, plan):
    scale_a = read_scale(calibration, required=True)
    scale_b = read_scale(other_calibration, required=True)
    cols, rows = plan['grid']
    work_w, work_h = plan['work_size']
    evidenced = {(cell['gx'], cell['gy']) for cell in plan['cells'] if cell['evidenced']}
    step_x_b, step_y_b = second.width / work_w, second.height / work_h
    samples = np.linspace(0, 1, max(48, cols * 16))
    fractions = (0.0, 0.5, 1.0)
    lines = []
    for direction, u_axis in (('width', True), ('length', False)):
        for index, fixed in enumerate(fractions):
            complete, coverage = line_evidence(u_axis, fixed, samples, cols, rows, evidenced)
            record = {
                'direction': direction,
                'position': ('end', 'middle', 'end')[index],
                'fraction': fixed,
                'u_axis': u_axis,
                'evidence_complete': complete,
                'evidence_coverage_pct': quantize(coverage * 100, 2),
                'before_mm': None,
                'after_mm': None,
                'change_pct': None,
            }
            if complete:
                before_points, after_points = [], []
                for u in samples:
                    uu, vv = (u, fixed) if u_axis else (fixed, u)
                    ax = first.left + uu * first.width
                    ay = first.top + vv * first.height
                    bx_work, by_work = cloth_point(plan, uu, vv)
                    bx = second.left + bx_work * step_x_b
                    by = second.top + by_work * step_y_b
                    before_points.append((ax, ay))
                    after_points.append((bx, by))
                before_mm = polyline_mm(before_points, scale_a)
                after_mm = polyline_mm(after_points, scale_b)
                record['before_mm'] = quantize(before_mm)
                record['after_mm'] = quantize(after_mm)
                record['change_pct'] = quantize((after_mm - before_mm) / before_mm * 100, 2)
            lines.append(record)
    directions = []
    for direction in ('width', 'length'):
        group = [line for line in lines if line['direction'] == direction]
        complete = [line for line in group if line['evidence_complete']]
        broken = [line for line in group if not line['evidence_complete']]
        entry = {
            'direction': direction,
            'complete_lines': len(complete),
            'change_pct': quantize(float(np.mean([line['change_pct'] for line in complete])), 2)
            if complete else None,
            'broken_evidence_lines': [f"{line['position']} ({line['evidence_coverage_pct']}% evidenced)"
                                      for line in broken],
        }
        directions.append(entry)
    overlays = evidence_overlays(plan, first, second, work_w, work_h, lines)
    warnings = [
        'Shrinkage uses only complete width/length lines whose every point lies in an evidenced cell.',
        'Broken evidence is listed per direction; short segments are never joined to stand in for a full line.',
    ]
    if any(entry['change_pct'] is None for entry in directions):
        warnings.append('At least one direction has no fully evidenced line, so no shrinkage is reported for it.')
    metrics = {}
    for entry in directions:
        label = 'Across width' if entry['direction'] == 'width' else 'Along length'
        metrics[f'{label} change (%)'] = entry['change_pct']
        metrics[f'{label} complete lines'] = f"{entry['complete_lines']} / 3"
    return {
        'method': 'evidence-lines',
        'metrics': metrics,
        'directions': directions,
        'lines': lines,
        'sides': [],
        'area_mm2': None,
        'overlays': overlays,
        'warnings': warnings,
    }


def cloth_point(plan, u, v):
    """Map normalized cloth coordinates through the evidenced cell quads."""
    cols, rows = plan['grid']
    gx = min(cols - 1, max(0, int(math.floor(u * cols))))
    gy = min(rows - 1, max(0, int(math.floor(v * rows))))
    cell = next(item for item in plan['cells'] if item['gx'] == gx and item['gy'] == gy)
    if not cell['evidenced']:
        return None
    local_u = u * cols - gx
    local_v = v * rows - gy
    quad = np.asarray(cell['quad_b'], dtype=np.float64)
    top = quad[0] + (quad[1] - quad[0]) * local_u
    bottom = quad[3] + (quad[2] - quad[3]) * local_u
    point_b = top + (bottom - top) * local_v
    return float(point_b[0]), float(point_b[1])


def polyline_mm(points, scale):
    total = 0.0
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        total += math.hypot((x2 - x1) * scale.x_mm, (y2 - y1) * scale.y_mm)
    return total


def evidence_overlays(plan, first, second, work_w, work_h, lines):
    overlays = (cell_overlays(plan, first, second, work_w, work_h, 'first')
                + cell_overlays(plan, first, second, work_w, work_h, 'second'))
    samples = np.linspace(0, 1, 40)
    for line in lines:
        fixed = line['fraction']
        u_axis = line['u_axis']
        points_a, points_b = [], []
        for u in samples:
            uu, vv = (u, fixed) if u_axis else (fixed, u)
            points_a.append([first.left + uu * first.width, first.top + vv * first.height])
            mapped = cloth_point(plan, uu, vv)
            if mapped:
                points_b.append(work_point_to_original(mapped, second, work_w, work_h))
        label = f"{line['direction']} {line['position']}" + ('' if line['evidence_complete'] else ' · broken')
        overlays.append({'type': 'line', 'points': points_a, 'side': 'first', 'label': label,
                         'dashed': not line['evidence_complete']})
        if points_b:
            overlays.append({'type': 'line', 'points': points_b, 'side': 'second', 'label': label,
                             'dashed': not line['evidence_complete']})
    return overlays


def swatch_shrink(store, photo, other, request, calibration, other_calibration):
    if other is None:
        raise ClientError('Choose the after-treatment swatch photo.')
    method = choice(request.get('method', 'evidence-lines'), 'Shrinkage method',
                    ('evidence-lines', 'corners'))
    if method == 'corners':
        result = corner_shrinkage(photo, other, request,
                                  read_scale(calibration, required=True),
                                  read_scale(other_calibration, required=True))
    else:
        embedded = request.get('correspondence')
        if not request.get('region') or not request.get('second_region'):
            raise ClientError('Draw the two sample boxes for evidence-line shrinkage.')
        first, second, plans = build_plans(store, photo, other, request)
        if embedded is not None:
            policy = mapping(embedded, 'Correspondence plan').get('policy', 'firm')
            if policy not in plans:
                raise ClientError('Choose the area-preserving or firm-match trial layout.')
            plan = validate_payload(embedded, *plans[policy]['work_size'])
        else:
            policy = choice(request.get('policy', 'firm'), 'Correspondence layout', ('area', 'firm'))
            plan = plans[policy]
        result = evidence_line_shrinkage(calibration, other_calibration, first, second, plan)
        result['correspondence'] = {
            'policy': plan['policy'],
            'grid': plan['grid'],
            'cells': plan['cells'],
            'work_size': plan['work_size'],
            'evidenced_cells': plan['evidenced_cells'],
            'total_cells': plan['total_cells'],
            'evidenced_fraction': plan['evidenced_fraction'],
        }
    result['headline'] = 'Fabric swatch after treatment'
    result['method'] = method
    result['first_region'] = request.get('region')
    result['second_region'] = request.get('second_region')
    return result
