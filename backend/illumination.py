import math

import numpy as np
from PIL import Image, ImageDraw

from .calibration import read_scale
from .media import crop_photo, rgb_array
from .values import bounded_integer, bounded_number, percentiles, quantize, region, robust_spread


def mesh_axis(count):
    raw = np.linspace(-1, 1, count)
    return [float(value) for value in raw]


def reference_tiles(rgb, divisions, low, high):
    y_edges = np.rint(np.linspace(0, rgb.shape[0], divisions + 1)).astype(int)
    x_edges = np.rint(np.linspace(0, rgb.shape[1], divisions + 1)).astype(int)
    cells = []
    coords = mesh_axis(divisions)
    values = []
    for row, (top, end_y) in enumerate(zip(y_edges, y_edges[1:])):
        for col, (left, end_x) in enumerate(zip(x_edges, x_edges[1:])):
            tile = rgb[top:end_y, left:end_x]
            luminance = tile @ np.array([0.2126, 0.7152, 0.0722])
            clipped = (luminance <= low) | (luminance >= high)
            count = int(np.count_nonzero(~clipped))
            sample = tile[~clipped]
            accepted = count >= max(4, clipped.size * 0.55)
            if not accepted:
                median = None
                span = None
                color = None
            else:
                median = np.median(luminance[~clipped])
                span = np.percentile(luminance[~clipped], [20, 80])
                color = np.median(sample, axis=0)
                values.append((row, col, median, count))
            cells.append({
                'r': row, 'c': col, 'coord': [coords[col], coords[row]],
                'supported': accepted, 'samples': count, 'clip_pct': quantize(clipped.mean() * 100, 2),
                'rect': [int(left), int(top), int(end_x), int(end_y)],
                'luminance': quantize(median, 6) if median is not None else None,
                'channel_median': [quantize(channel, 5) for channel in color] if color is not None else None,
                'within_tile_span': [quantize(value) for value in span] if span is not None else None,
            })
    return cells, values


def surface_terms(x, y, degree):
    terms = [np.ones_like(x), x, y]
    if degree == 2:
        terms.extend([x * x, x * y, y * y])
    return np.stack(terms, axis=-1)


def spatial_fit(values, count, degree):
    minimum = 6 if degree == 2 else 3
    if len(values) < minimum:
        return None
    records = np.asarray(values, dtype=float)
    ys, xs = (records[:, index] / (count - 1) * 2 - 1 for index in (0, 1))
    features = surface_terms(xs, ys, degree)
    target = records[:, 2]
    weights = np.sqrt(records[:, 3])
    fit = None
    for _ in range(4):
        fit, _, rank, _ = np.linalg.lstsq(features * weights[:, None], target * weights, rcond=None)
        if rank < features.shape[1]:
            return None
        diff = target - features @ fit
        cutoff = max(0.008, robust_spread(diff) * 2.8)
        weights = np.sqrt(records[:, 3] / np.clip(np.abs(diff) / cutoff, 1, 20))
    residual = target - features @ fit
    return fit, residual


def corner_falloff(parameters, degree):
    xs = np.array([-1, 1, -1, 1, 0])
    ys = np.array([-1, -1, 1, 1, 0])
    edges = surface_terms(xs, ys, degree) @ parameters
    center = max(edges[-1], 0.025)
    return {
        'top_left': quantize((edges[0] / center - 1) * 100, 2),
        'top_right': quantize((edges[1] / center - 1) * 100, 2),
        'bottom_left': quantize((edges[2] / center - 1) * 100, 2),
        'bottom_right': quantize((edges[3] / center - 1) * 100, 2),
    }


def summarize_uniformity(grid, values, cutoff, minimum):
    active = [item for item in grid if item['supported']]
    data = [item['luminance'] for item in active]
    colored = [item['channel_median'] for item in active]
    if not data:
        return {'median': None, 'tiles_outside': None, 'neutral_cast': None, 'supported': 0, 'contrast_pct': None}
    center = np.median(data)
    spread = np.ptp(data) / max(center, 0.01) * 100
    rgb_center = np.median(colored, axis=0)
    for item in active:
        item['contrast_pct'] = quantize((item['luminance'] - center) / max(center, 0.01) * 100, 2)
        item['outlier'] = abs(item['contrast_pct']) > cutoff
    return {
        'median': quantize(center),
        'contrast_pct': quantize(spread, 2),
        'tiles_outside': sum(item['outlier'] for item in active),
        'neutral_cast': [quantize(component - rgb_center.mean(), 4) for component in rgb_center],
        'supported': len(values),
        'enough_evidence': len(values) >= minimum,
    }


def inspection_light(store, photo, request, calibration):
    roi = region(request.get('region'), photo['width'], photo['height'], 'Reference card region',
                 minimum=32, maximum_area=3_000_000)
    divisions = bounded_integer(request.get('divisions', 6), 'Tiles per side', 3, 13)
    tolerance = bounded_number(request.get('tolerance_pct', 12), 'Local allowable light departure', 0.2, 100)
    low = bounded_number(request.get('black_level', 0.04), 'Shadow clipping threshold', 0, 0.40)
    high = bounded_number(request.get('white_level', 0.96), 'Highlight clipping threshold', 0.60, 1)
    degree = bounded_integer(request.get('order', 2), 'Lighting model order', 1, 2)
    sample = rgb_array(crop_photo(store, photo, roi.payload()))
    grid, values = reference_tiles(sample, divisions, low, high)
    shape = spatial_fit(values, divisions, degree)
    score = summarize_uniformity(grid, values, tolerance, math.ceil(divisions ** 2 * 0.60))
    warnings = ['Choose a plain matte neutral card under the current photo setup.']
    if not score.get('enough_evidence'):
        warnings.append('Fewer than 60% of the tiles had enough unclipped pixels.')
    coefficients = shape[0] if shape else None
    if coefficients is not None:
        residual = percentiles(np.abs(shape[1]), (50, 90, 100))
        model = {'terms': [quantize(value, 8) for value in coefficients], 'residual': residual,
                 'falloff_pct': corner_falloff(coefficients, degree)}
    else:
        model = None
    bad = []
    for cell in grid:
        a, b, c, d = cell['rect']
        box = [a + roi.left, b + roi.top, c + roi.left, d + roi.top]
        cell['rect'] = box
        if coefficients is not None:
            x, y = cell['coord']
            value = surface_terms(np.array(x), np.array(y), degree) @ coefficients
            cell['model_luminance'] = quantize(value, 5)
        if cell.get('outlier') or not cell['supported']:
            label = f'{cell.get("contrast_pct", 0):+.1f}%' if cell['supported'] else 'Clipped'
            bad.append({'type': 'rect', 'rect': box, 'label': label})
    scale = read_scale(calibration)
    return {
        'headline': 'Reference-card lighting check',
        'metrics': {
            'Supported tiles': score['supported'],
            'Outside local departure': score['tiles_outside'],
            'Total light variation (%)': score['contrast_pct'],
            'Luminance midpoint': score['median'],
            'Mean card chroma shift': score['neutral_cast'],
            'Fit residual P90': model['residual'][1] if model else None,
        },
        'region': roi.payload(),
        'scale_model': model,
        'tiles': grid,
        'clipping_limits': [low, high],
        'tolerance_pct': tolerance,
        'sample_area_mm2': quantize(roi.area * scale.x_mm * scale.y_mm) if scale else None,
        'warnings': warnings,
        'overlays': [{'type': 'rect', 'rect': roi.payload(), 'label': 'Reference-card area'}] + bad,
    }


def lighting_preview(store, photo, reading):
    a, b, c, d = reading['region']
    original = crop_photo(store, photo, [a, b, c, d])
    original.thumbnail((960, 870), Image.Resampling.LANCZOS)
    layer = Image.new('RGBA', original.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    sx, sy = original.width / (c - a), original.height / (d - b)
    for cell in reading['tiles']:
        left, top, right, bottom = cell['rect']
        box = ((left - a) * sx, (top - b) * sy, (right - a) * sx, (bottom - b) * sy)
        value = cell.get('contrast_pct')
        if value is None:
            rgba = (57, 58, 61, 110)
        else:
            tint = min(165, round(abs(value) * 5))
            rgba = (225, 115, 65, tint) if value > 0 else (59, 110, 171, tint)
        draw.rectangle(box, fill=rgba, outline='#b6c7b8')
        if box[2] - box[0] > 47 and box[3] - box[1] > 30:
            label = f'{value:+g}%' if value is not None else 'clip'
            draw.text((box[0] + 4, box[1] + 4), label, fill='#ffffff', stroke_width=1, stroke_fill='#19372f')
    return Image.alpha_composite(original.convert('RGBA'), layer).convert('RGB')
