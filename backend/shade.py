import itertools
import math

import numpy as np

from .media import crop_photo, rgb_array
from .values import ClientError, bounded_number, choice, item_list, mapping, percentiles, quantize, region, required_text

XYZ = np.array([
    [0.4124564, 0.3575761, 0.1804375],
    [0.2126729, 0.7151522, 0.0721750],
    [0.0193339, 0.1191920, 0.9503041],
])
WHITE = np.array([0.95047, 1.00000, 1.08883])


def linear_rgb(samples):
    return np.where(samples <= 0.04045, samples / 12.92, ((samples + 0.055) / 1.055) ** 2.4)


def rgb_lab(samples):
    converted = (linear_rgb(samples) @ XYZ.T) / WHITE
    transformed = np.where(converted > (6 / 29) ** 3, np.cbrt(converted), converted / (3 * (6 / 29) ** 2) + 4 / 29)
    x, y, z = np.moveaxis(transformed, -1, 0)
    return np.stack((116 * y - 16, 500 * (x - y), 200 * (y - z)), axis=-1)


def delta_e2000(first, second):
    l1, a1, b1 = np.asarray(first)
    l2, a2, b2 = np.asarray(second)
    c1, c2 = np.hypot(a1, b1), np.hypot(a2, b2)
    mean_c = (c1 + c2) / 2
    correction = (1 - np.sqrt(mean_c ** 7 / (mean_c ** 7 + 25 ** 7))) / 2
    new_a1, new_a2 = (1 + correction) * a1, (1 + correction) * a2
    new_c1, new_c2 = np.hypot(new_a1, b1), np.hypot(new_a2, b2)
    h1 = np.mod(np.degrees(np.arctan2(b1, new_a1)), 360)
    h2 = np.mod(np.degrees(np.arctan2(b2, new_a2)), 360)
    hue_distance = h2 - h1
    hue_distance = np.where(hue_distance > 180, hue_distance - 360, hue_distance)
    hue_distance = np.where(hue_distance < -180, hue_distance + 360, hue_distance)
    hue_defined = new_c1 * new_c2 > 0
    hue_distance = np.where(hue_defined, hue_distance, 0)
    dl = l2 - l1
    dc = new_c2 - new_c1
    dh = 2 * np.sqrt(new_c1 * new_c2) * np.sin(np.radians(hue_distance / 2))
    mean_l, mean_c = (l1 + l2) / 2, (new_c1 + new_c2) / 2
    raw_hue = (h1 + h2) / 2
    corrected_hue = np.where(h1 + h2 < 360, raw_hue + 180, raw_hue - 180)
    mean_h = np.where(np.abs(h1 - h2) > 180, corrected_hue, raw_hue)
    mean_h = np.where(hue_defined, mean_h, h1 + h2)
    param = (
        1 - 0.17 * np.cos(np.radians(mean_h - 30)) + 0.24 * np.cos(np.radians(2 * mean_h))
        + 0.32 * np.cos(np.radians(3 * mean_h + 6)) - 0.20 * np.cos(np.radians(4 * mean_h - 63))
    )
    sl = 1 + 0.015 * (mean_l - 50) ** 2 / np.sqrt(20 + (mean_l - 50) ** 2)
    sc = 1 + 0.045 * mean_c
    sh = 1 + 0.015 * mean_c * param
    delta = 30 * np.exp(-((mean_h - 275) / 25) ** 2)
    rt = -2 * np.sqrt(mean_c ** 7 / (mean_c ** 7 + 25 ** 7)) * np.sin(np.radians(2 * delta))
    return np.sqrt(np.maximum(0, (dl / sl) ** 2 + (dc / sc) ** 2 + (dh / sh) ** 2 + rt * (dc / sc) * (dh / sh)))


def pixel_patch(store, photo, selection, clipping):
    photo_crop = rgb_array(crop_photo(store, photo, selection.payload()))
    step = max(1, math.ceil(math.sqrt(selection.area / 70000)))
    samples = photo_crop[::step, ::step].reshape(-1, 3)
    intensity = samples @ np.array([0.2126, 0.7152, 0.0722])
    lower, upper = np.percentile(intensity, [clipping, 100 - clipping])
    included = samples[(intensity >= lower) & (intensity <= upper)]
    lab = rgb_lab(included)
    center = np.median(lab, axis=0)
    rgb = np.quantile(included, 0.5, axis=0)
    n = min(len(lab), 10000)
    if n:
        distance = delta_e2000(lab[:n].T, center)
    else:
        distance = []
    return {
        'rect': selection.payload(),
        'sample_count': len(lab),
        'rgb': [int(round(value * 255)) for value in rgb],
        'hex': '#' + ''.join(f'{int(round(value * 255)):02x}' for value in rgb),
        'lab': [quantize(value) for value in center],
        'lightness_range': percentiles(lab[:, 0]),
        'variation': percentiles(distance, (50, 90, 99)),
        'clipping_pct': clipping,
        'camera_clipped_pct': quantize(np.mean((samples < 0.006).any(axis=1) | (samples > 0.994).any(axis=1)) * 100, 2),
    }


def compare_patches(patches, standard, tolerance, lab_source):
    reference = patches[standard]
    result = []
    for index, patch in enumerate(patches):
        measured = float(delta_e2000(np.array(patch['lab']), np.array(reference['lab'])))
        growth = patch['lab'][0] - reference['lab'][0]
        difference = [quantize(recent - base, 4) for recent, base in zip(patch['lab'], reference['lab'])]
        result.append({
            'sample': index + 1,
            'label': patch['label'],
            'photo_id': patch['photo_id'],
            'reference': standard + 1,
            'metric': lab_source,
            'delta_e': quantize(measured, 3),
            'delta_lab': difference,
            'lightness': 'lighter' if growth > 0.15 else 'darker' if growth < -0.15 else 'similar',
            'verdict': 'reference' if index == standard else 'within' if measured <= tolerance else 'outside',
        })
    return result


def shade_review(store, photo, other, request):
    allowed = [photo, other] if other is not None else [photo]
    submitted = item_list(request.get('patches'), 'Shade swatches', 2, 16)
    tolerance = bounded_number(request.get('tolerance', 2.0), 'Shade acceptance margin', 0.05, 80)
    clipping = bounded_number(request.get('clip_pct', 5), 'Luminance outlier percentage', 0, 30)
    index_ref = request.get('reference_sample', 1)
    if isinstance(index_ref, bool) or not isinstance(index_ref, int) or not 1 <= index_ref <= len(submitted):
        raise ClientError('Choose the reference swatch number.')
    patches = []
    for index, submitted_patch in enumerate(submitted, 1):
        patch = mapping(submitted_patch, 'Shade swatch')
        side = choice(patch.get('photo', 'first'), 'Swatch photograph', ('first', 'second') if other else ('first',))
        image = allowed[side == 'second']
        selection = region(patch.get('region'), image['width'], image['height'],
                           name=f'Swatch {index}', minimum=8, maximum_area=800000)
        values = pixel_patch(store, image, selection, clipping)
        label = required_text(patch.get('label'), 'Swatch label', 70, optional=True)
        values.update(label=label or f'Swatch {index}', photo_id=image['id'], source=side)
        patches.append(values)
    records = compare_patches(patches, index_ref - 1, tolerance, 'DE2000 on camera sRGB')
    worst = max(records, key=lambda row: row['delta_e'])
    pairwise = []
    for i, j in itertools.combinations(range(len(patches)), 2):
        first, second = patches[i], patches[j]
        measured = float(delta_e2000(first['lab'], second['lab']))
        pairwise.append({
            'left': i + 1, 'right': j + 1, 'delta_e': quantize(measured, 3),
            'within': measured <= tolerance,
        })
    overlays = [
        {'type': 'rect', 'rect': patch['rect'], 'label': patch['label']} for patch in patches if patch['source'] == 'first'
    ]
    messages = []
    if other:
        messages.append('Compare paired images only when camera settings and lighting were matched.')
    if any(patch['camera_clipped_pct'] > 20 for patch in patches):
        messages.append('A swatch has substantial near-black or near-white channel clipping.')
    return {
        'headline': 'Photographic shade comparison',
        'metrics': {
            'Reference': patches[index_ref - 1]['label'],
            'Highest difference (ΔE00)': worst['delta_e'],
            'Outside tolerance': sum(row['verdict'] == 'outside' for row in records),
            'Shade tolerance (ΔE00)': tolerance,
        },
        'patches': patches,
        'comparisons': records,
        'pairwise': pairwise,
        'warnings': messages,
        'overlays': overlays,
        'series': [{'label': 'Distance from the reference swatch', 'points': [
            {'x': row['sample'], 'y': row['delta_e']} for row in records
        ]}],
    }


def group_shades(store, photo, other, request):
    review = shade_review(store, photo, other, request)
    patches = review['patches']
    tolerance = review['metrics']['Shade tolerance (ΔE00)']
    matrix = np.zeros((len(patches), len(patches)))
    for pair in review['pairwise']:
        i = pair['left'] - 1
        j = pair['right'] - 1
        matrix[i, j] = matrix[j, i] = pair['delta_e']
    groups = [[index] for index in range(len(patches))]
    while len(groups) > 1:
        choices = []
        for a, b in itertools.combinations(range(len(groups)), 2):
            tightest = max(matrix[i, j] for i in groups[a] for j in groups[b])
            if tightest <= tolerance:
                choices.append((tightest, -len(groups[a]) - len(groups[b]), a, b))
        if not choices:
            break
        _, _, a, b = min(choices)
        groups[a] = sorted(groups[a] + groups.pop(b))
    members = []
    for group in groups:
        distances = matrix[np.ix_(group, group)]
        seed = group[int(np.argmin(distances.sum(axis=1)))]
        members.append({
            'reference': patches[seed]['label'],
            'members': [patches[index]['label'] for index in group],
            'swatches': [index + 1 for index in group],
            'diameter': quantize(np.max(distances), 3),
        })
    review['headline'] = 'Compatible shade groups'
    review['groups'] = members
    review['metrics'].update({'Shade group count': len(members), 'Largest group': max(map(len, groups))})
    return review
