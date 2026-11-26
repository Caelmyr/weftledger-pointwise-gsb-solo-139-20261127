import math

import numpy as np
from PIL import Image, ImageDraw
from scipy import signal

from .calibration import read_scale
from .media import crop_photo, grayscale
from .values import ClientError, Region, bounded_integer, bounded_number, choice, item_list, mapping, point, quantize


def control_points(request, photo, other):
    controls = item_list(request.get('pairs'), 'Matched photo points', 1, 24)
    matches = []
    for index, value in enumerate(controls, 1):
        value = mapping(value, f'Match {index}')
        first = point(value.get('first'), photo['width'], photo['height'], f'Match {index} in first photo')
        second = point(value.get('second'), other['width'], other['height'], f'Match {index} in second photo')
        matches.append((first, second))
    return matches


def consensus_translation(controls, tolerance):
    offsets = np.array([np.subtract(a, b) for a, b in controls])
    gaps = np.linalg.norm(offsets[None, :, :] - offsets[:, None, :], axis=2)
    results = []
    for index, row in enumerate(gaps):
        passing = row <= tolerance
        center = np.median(offsets[passing], axis=0)
        refined = np.linalg.norm(offsets - center, axis=1)
        support = refined <= tolerance
        residual = float(np.median(refined[support]))
        results.append((int(np.count_nonzero(support)), -residual, -index, center, support, refined))
    count, _, _, offset, support, distances = max(results, key=lambda result: result[:3])
    if count == 0:
        raise ClientError('No translated match fits these points.')
    return offset, support, distances


def pair_overlap(width, height, second_width, second_height, dx, dy):
    first_canvas = Region(0, 0, width, height)
    second_canvas = Region(dx, dy, dx + second_width, dy + second_height)
    common = first_canvas.intersect(second_canvas)
    combined = Region(min(0, dx), min(0, dy), max(width, dx + second_width), max(height, dy + second_height))
    return common, combined


def fft_normalized(first, second, margin_x, margin_y, center_x, center_y):
    if first.size < 300 or second.size < 300:
        return None
    if second.shape[0] < first.shape[0] or second.shape[1] < first.shape[1]:
        return None
    centered = first - np.mean(first)
    norm = float(np.sqrt(np.sum(centered * centered)))
    if norm < 0.01:
        return None
    raw = signal.fftconvolve(second, centered[::-1, ::-1], mode='valid')

    def integrals(values):
        grid = np.pad(np.cumsum(np.cumsum(values, axis=0), axis=1), ((1, 0), (1, 0)))
        h, w = first.shape
        return grid[h:, w:] - grid[:-h, w:] - grid[h:, :-w] + grid[:-h, :-w]

    second = second.astype(np.float64, copy=False)
    summed = integrals(second)
    square = integrals(np.square(second))
    local_norm = norm * np.sqrt(np.maximum(0.0, square - summed ** 2 / first.size))
    out = np.divide(raw, local_norm, out=np.full(raw.shape, -1.0), where=local_norm > 1e-8)
    yy, xx = np.indices(out.shape)
    allowed = (np.abs(xx - center_x) <= margin_x) & (np.abs(yy - center_y) <= margin_y)
    if not allowed.any():
        return None
    selected = np.where(allowed, out, -1.1)
    row, column = np.unravel_index(np.argmax(selected), selected.shape)
    score = float(np.clip(selected[row, column], -1, 1))
    distance = np.hypot(xx - column, yy - row)
    alternative = selected[allowed & (distance >= 4)]
    return (int(column), int(row), score, max(alternative, default=-1.0))


def refine_translation(store, photo, other, dx, dy, window):
    common, _ = pair_overlap(photo['width'], photo['height'], other['width'], other['height'], dx, dy)
    if common is None or min(common.width, common.height) < 34:
        return None
    max_side = min(340, common.width, common.height)
    if max_side < 34:
        return None
    center_x, center_y = [int(value) for value in common.center]
    half = max_side // 2
    left = max(common.left, center_x - half)
    right = min(common.right, center_x + half)
    top = max(common.top, center_y - half)
    bottom = min(common.bottom, center_y + half)
    search_left = max(0, left - dx - window)
    search_right = min(other['width'], right - dx + window)
    search_top = max(0, top - dy - window)
    search_bottom = min(other['height'], bottom - dy + window)
    first = grayscale(crop_photo(store, photo, [left, top, right, bottom]))
    second = grayscale(crop_photo(store, other, [search_left, search_top, search_right, search_bottom]))
    proposed_x, proposed_y = left - dx - search_left, top - dy - search_top
    reading = fft_normalized(first, second, window, window, proposed_x, proposed_y)
    if reading is None:
        return None
    x, y, confidence, other_score = reading
    return {
        'dx': left - x - search_left,
        'dy': top - y - search_top,
        'agreement': quantize(confidence),
        'alternative': quantize(other_score),
        'template': [left, top, right, bottom],
    }


def registration(store, photo, other, request, calibration, other_calibration):
    if other is None:
        raise ClientError('Choose a second roll photo to align.')
    tolerance = bounded_number(request.get('tolerance', 5.0), 'Point agreement', 0.5, 45)
    refine = bounded_integer(request.get('refine_px', 0), 'Refine search distance', 0, 45)
    matches = control_points(request, photo, other)
    offset, _, _ = consensus_translation(matches, tolerance)
    dx, dy = (int(round(value)) for value in offset)
    refinement = refine_translation(store, photo, other, dx, dy, refine) if refine else None
    moved = False
    if refinement and refinement['agreement'] >= 0.48 and refinement['agreement'] >= refinement['alternative'] + 0.027:
        proposed = np.array([refinement['dx'], refinement['dy']])
        point_offsets = np.array([np.subtract(a, b) for a, b in matches])
        retained = np.linalg.norm(point_offsets - [dx, dy], axis=1) <= tolerance
        changed = np.linalg.norm(point_offsets - proposed, axis=1) <= tolerance
        if np.all(changed[retained]):
            dx, dy = proposed.tolist()
            moved = True
    common, canvas = pair_overlap(photo['width'], photo['height'], other['width'], other['height'], dx, dy)
    accepted = []
    for a, b in matches:
        distance = math.hypot(a[0] - (b[0] + dx), a[1] - (b[1] + dy))
        accepted.append({'first': list(a), 'second': list(b), 'error_px': quantize(distance), 'supported': distance <= tolerance})
    coverage = common.area / min(photo['width'] * photo['height'], other['width'] * other['height']) if common else 0
    scale_a, scale_b = read_scale(calibration), read_scale(other_calibration)
    warnings = []
    if not common:
        warnings.append('The placed photos do not overlap.')
    if not scale_a or not scale_b:
        warnings.append('This view is in photo pixels.')
    elif abs(scale_a.y_mm - scale_b.y_mm) / scale_a.y_mm > 0.06:
        warnings.append('Rulers differ by more than 6%. Translation assumes equal capture magnification.')
    if refinement and not moved:
        warnings.append('Image refinement was ambiguous or disagreed with control points.')
    placements = [
        {'photo_id': photo['id'], 'extent': [0, 0, photo['width'], photo['height']], 'dx': 0, 'dy': 0},
        {'photo_id': other['id'], 'extent': [dx, dy, dx + other['width'], dy + other['height']], 'dx': dx, 'dy': dy},
    ]
    overlays = [
        {'type': 'point', 'point': match['first'], 'label': f'Pair {index}'}
        for index, match in enumerate(accepted, 1)
    ]
    if common:
        overlays.append({'type': 'rect', 'rect': common.payload(), 'label': 'Shared photo area'})
    return {
        'headline': 'Registered roll photos',
        'metrics': {
            'Second photo X offset': dx,
            'Second photo Y offset': dy,
            'Supported pairs': sum(match['supported'] for match in accepted),
            'Pairs entered': len(accepted),
            'Overlap of smaller photo (%)': quantize(coverage * 100, 1),
        },
        'translation': [dx, dy],
        'common': common.payload() if common else None,
        'canvas': canvas.payload(),
        'placements': placements,
        'pairs': accepted,
        'refinement': refinement,
        'warnings': warnings,
        'overlays': overlays,
    }


def colour_at(store, photo, coordinate):
    x, y = coordinate
    source = crop_photo(store, photo, [x, y, x + 1, y + 1])
    return list(source.getpixel((0, 0)))


def source_points(store, photos, registration_result, coordinates):
    candidate = item_list(coordinates, 'Placed photo coordinate', 2, 2)
    canvas = registration_result['canvas']
    x = bounded_integer(candidate[0], 'View X', canvas[0], canvas[2] - 1)
    y = bounded_integer(candidate[1], 'View Y', canvas[1], canvas[3] - 1)
    readouts = []
    for photo, placement in zip(photos, registration_result['placements']):
        source_x = x - placement['dx']
        source_y = y - placement['dy']
        if (0 <= source_x < photo['width']) and (0 <= source_y < photo['height']):
            readouts.append({
                'photo_id': photo['id'],
                'label': photo['label'],
                'source_pixel': [source_x, source_y],
                'rgb': colour_at(store, photo, (source_x, source_y)),
            })
    return {'coordinate': [x, y], 'source_count': len(readouts), 'sources': readouts}


def placement_image(store, photos, registration_result, mode='overlap'):
    mode = choice(mode, 'Registered image display', ('overlap', 'split', 'first', 'second'))
    canvas = registration_result['canvas']
    placements = registration_result['placements']
    width, height = canvas[2] - canvas[0], canvas[3] - canvas[1]
    shrink = min(1, 1550 / width, 1100 / height)
    result = Image.new('RGB', (max(1, math.ceil(width * shrink)), max(1, math.ceil(height * shrink))), '#172323')
    images = []
    for photo, position in zip(photos, placements):
        area = [0, 0, photo['width'], photo['height']]
        layer = crop_photo(store, photo, area)
        size = (max(1, int(photo['width'] * shrink)), max(1, int(photo['height'] * shrink)))
        layer = layer.resize(size, Image.Resampling.LANCZOS)
        x = round((position['dx'] - canvas[0]) * shrink)
        y = round((position['dy'] - canvas[1]) * shrink)
        images.append((layer, x, y))
    result.paste(images[0][0], images[0][1:])
    first_layer = result.copy()
    result.paste(images[1][0], images[1][1:])
    common = registration_result['common']
    if mode == 'first':
        return first_layer
    if mode == 'second':
        result = Image.new('RGB', result.size, '#172323')
        result.paste(images[1][0], images[1][1:])
        return result
    if common:
        bounds = [
            round((value - canvas[index % 2]) * shrink) for index, value in enumerate(common)
        ]
        if bounds[0] < bounds[2] and bounds[1] < bounds[3]:
            from_first = first_layer.crop(bounds)
            from_second = result.crop(bounds)
            if mode == 'split':
                middle = from_first.width // 2
                before = from_first.crop([0, 0, middle, from_first.height])
                from_second.paste(before, (0, 0))
                result.paste(from_second, bounds[:2])
            else:
                result.paste(Image.blend(from_first, from_second, 0.5), bounds[:2])
            draw = ImageDraw.Draw(result)
            draw.rectangle(bounds, outline='#cce577', width=2)
    return result
