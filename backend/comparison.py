import math

import numpy as np
from scipy import ndimage
from PIL import Image

from .calibration import read_scale
from .media import crop_photo, grayscale
from .values import ClientError, bounded_integer, bounded_number, mask_runs, percentiles, quantize, region, robust_spread


def normalize_reference(before, after):
    a10, a50, a90 = np.percentile(before, [10, 50, 90])
    b10, b50, b90 = np.percentile(after, [10, 50, 90])
    if b90 - b10 < 0.015 or a90 - a10 < 0.015:
        gain = 1.0
    else:
        gain = float(np.clip((a90 - a10) / (b90 - b10), 0.5, 2))
    bias = a50 - gain * b50
    return gain, float(bias)


def read_pair(store, photo, other, request):
    if other is None:
        raise ClientError('Choose a second photograph showing this same fabric patch.')
    first = region(request.get('region'), photo['width'], photo['height'], minimum=18, maximum_area=2_400_000)
    second = region(request.get('second_region'), other['width'], other['height'], minimum=18, maximum_area=2_400_000)
    ratio = first.width / first.height / (second.width / second.height)
    if abs(ratio - 1) > 0.30:
        raise ClientError('The two sample boxes have different shapes. Select matching cloth corners.')
    size = (min(first.width, second.width, 900), min(first.height, second.height, 900))
    before_image = crop_photo(store, photo, first.payload()).resize(size, Image.Resampling.LANCZOS)
    after_image = crop_photo(store, other, second.payload()).resize(size, Image.Resampling.LANCZOS)
    return first, second, grayscale(before_image), grayscale(after_image)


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


def abrasion_residual(before, after, cutoff, radius):
    gray_before = ndimage.gaussian_filter(before, sigma=0.75)
    gray_after = ndimage.gaussian_filter(after, sigma=0.75)
    luma_difference = gray_after - gray_before
    texture_before = local_texture(gray_before, radius)
    texture_after = local_texture(gray_after, radius)
    difference = texture_after - texture_before
    gloss = np.abs(luma_difference)
    variation = max(0.011, 2.2 * robust_spread(difference))
    changed = (gloss >= cutoff) | (np.abs(difference) >= variation)
    changed = ndimage.binary_opening(changed, iterations=1)
    changed = ndimage.binary_closing(changed, iterations=1)
    return luma_difference, difference, changed, texture_before, texture_after, variation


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


def abrasion_bands(mask, texture, roi, count):
    step = max(1, math.ceil(mask.shape[0] / count))
    records = []
    for y in range(0, mask.shape[0], step):
        stop = min(mask.shape[0], y + step)
        changed = mask[y:stop]
        roughness = texture[y:stop]
        records.append({
            'y': quantize(roi.top + (y + stop - 1) / 2 * roi.height / mask.shape[0]),
            'fraction': quantize(changed.mean() * 100, 2),
            'texture_change': quantize(np.median(roughness)),
        })
    return records


def abrasion_check(store, photo, other, request, calibration):
    a, b, before, after = read_pair(store, photo, other, request)
    cutoff = bounded_number(request.get('minimum_change', 0.068), 'Brightness change', 0.01, 0.7)
    radius = bounded_integer(request.get('window_px', 9), 'Texture window', 3, 45)
    minimum = bounded_integer(request.get('cluster_px', 18), 'Minimum changed sample area', 2, before.size)
    gain, bias = patch_adjustment(store, photo, other, request)
    adjusted = np.clip(after * gain + bias, 0, 1)
    luma, texture, mask, t1, t2, variation = abrasion_residual(before, adjusted, cutoff, radius)
    records = changed_clusters(mask, luma, texture, a, b, minimum)
    bands = abrasion_bands(mask, texture, a, 20)
    counts = mask.sum(axis=1) >= 0.30 * mask.shape[1]
    scale = read_scale(calibration)
    original_area = a.area / before.size * np.count_nonzero(mask)
    physical_area = original_area * scale.x_mm * scale.y_mm if scale else None
    return {
        'headline': 'Before/after wear comparison',
        'metrics': {
            'Changed area (%)': quantize(mask.mean() * 100, 2),
            'Changed area (mm²)': quantize(physical_area, 2) if physical_area is not None else None,
            'Major swaths': len(mask_runs(counts)),
            'Median starting texture': quantize(np.median(t1)),
            'Median ending texture': quantize(np.median(t2)),
            'Listed change regions': len(records),
        },
        'brightness_percentiles': percentiles(luma.ravel()),
        'texture_percentiles': percentiles(texture.ravel()),
        'adjustment': {'gain': quantize(gain), 'offset': quantize(bias), 'texture_cutoff': quantize(variation)},
        'first_region': a.payload(),
        'second_region': b.payload(),
        'regions': records,
        'bands': bands,
        'warnings': ['Match physical patch corners and light direction for a useful wear reading.'],
        'overlays': [{'type': 'rect', 'rect': a.payload(), 'label': 'Wear sample'}] + [
            {'type': 'rect', 'rect': record['region_a'], 'label': f'Change {record["number"]}'} for record in records
        ],
        'series': [{'label': 'Changed area by row (%)', 'points': [
            {'x': band['y'], 'y': band['fraction']} for band in bands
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


def swatch_shrink(photo, other, request, calibration, other_calibration):
    from .values import item_list, point

    if other is None:
        raise ClientError('Choose the after-treatment swatch photo.')
    first_list = item_list(request.get('points'), 'Before corner points', 4, 4)
    second_list = item_list(request.get('second_points'), 'After corner points', 4, 4)
    first = [point(value, photo['width'], photo['height'], 'Before corner') for value in first_list]
    second = [point(value, other['width'], other['height'], 'After corner') for value in second_list]
    scale_a = read_scale(calibration, required=True)
    scale_b = read_scale(other_calibration, required=True)
    a, area_a = masked_dimensions(first, (scale_a.x_mm, scale_a.y_mm))
    b, area_b = masked_dimensions(second, (scale_b.x_mm, scale_b.y_mm))
    change = (b - a) / a * 100
    rows = [
        {'edge': index, 'before_mm': quantize(before), 'after_mm': quantize(after), 'change_pct': quantize(delta, 2)}
        for index, (before, after, delta) in enumerate(zip(a, b, change), 1)
    ]
    return {
        'headline': 'Fabric swatch after treatment',
        'metrics': {
            'Across-swatch change (%)': quantize(np.mean(change[[0, 2]]), 2),
            'Along-swatch change (%)': quantize(np.mean(change[[1, 3]]), 2),
            'Surface area change (%)': quantize((area_b - area_a) / area_a * 100, 2),
        },
        'before': first,
        'after': second,
        'sides': rows,
        'area_mm2': {'before': quantize(area_a), 'after': quantize(area_b)},
        'overlays': [{'type': 'line', 'points': first + first[:1], 'label': 'Before corners'}],
        'warnings': ['Start with the same corner in both photos and move round the edges in the same order.'],
    }
