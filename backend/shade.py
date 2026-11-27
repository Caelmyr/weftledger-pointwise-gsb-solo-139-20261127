import itertools
import math

import numpy as np

from .media import crop_photo, rgb_array
from .shadeplan import (
    MATCHED, PENDING, SEPARATE, check_candidate, freeze_adoption, plan_from_request,
    plan_shade_batches,
)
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


def legacy_group_shades(store, photo, other, request):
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


_NEW_MODE_KEYS = (
    'samples', 'readings', 'reference_eligibility', 'eligibility', 'standards',
    'reference_standards', 'distance_matrix', 'plan_only',
)
_PATCH_REFERENCE_KEYS = (
    'references', 'reference_regions', 'reference_region', 'reference_code',
    'cards', 'reference_cards', 'eligible_references',
)


def reference_batch_request(request):
    if request.get('reference_mode') or request.get('card_groups'):
        return True
    if any(key in request for key in _NEW_MODE_KEYS):
        return True
    patches = request.get('patches')
    return isinstance(patches, list) and any(
        isinstance(patch, dict) and any(key in patch for key in _PATCH_REFERENCE_KEYS)
        for patch in patches
    )


def _photo_for_patch(db, roll_id, patch, photo, other):
    photo_id = patch.get('photo_id') or patch.get('photoId')
    if photo_id:
        from .db import get_photo
        return get_photo(db, required_text(photo_id, 'Patch photograph ID', 40), roll_id)
    side = patch.get('photo', 'first')
    if side == 'second' and other is not None:
        return other
    if side == 'second' and other is None:
        raise ClientError('Choose the second photograph for this swatch.')
    return photo


def _measure_named_region(store, image, box, clipping, name, minimum=8):
    selection = region(box, image['width'], image['height'], name=name, minimum=minimum,
                       maximum_area=2_000_000)
    values = pixel_patch(store, image, selection, clipping)
    return values, selection.payload()


def _card_entries(patch):
    """Yield (code, box, card_photo_side/id hint, ticked) for every card box."""
    entries = []
    collection = patch.get('references', patch.get('reference_cards', patch.get('cards')))
    if isinstance(collection, dict):
        for code, box in collection.items():
            entries.append((code, box, None, True))
    elif isinstance(collection, list):
        for item in collection:
            if not isinstance(item, dict):
                continue
            code = item.get('code', item.get('reference_code', item.get('number', item.get('id'))))
            box = item.get('region', item.get('box', item.get('rect')))
            if code is None or box is None:
                continue
            ticked = item.get('ticked', item.get('checked', item.get('usable', item.get('eligible', True))))
            entries.append((code, box, item.get('photo_id'), ticked is not False))
    regions_map = patch.get('reference_regions')
    if isinstance(regions_map, dict):
        for code, box in regions_map.items():
            entries.append((code, box, None, True))
    if patch.get('reference_code') is not None and patch.get('reference_region') is not None:
        entries.append((patch['reference_code'], patch['reference_region'],
                        patch.get('reference_photo_id'), True))
    return entries


def observe_reference_patches(store, db, roll, photo, other, request):
    """Measure fabric boxes and ticked same-number card boxes from photos."""
    submitted = item_list(request.get('patches'), 'Shade swatches', 1, 16)
    clipping = bounded_number(request.get('clip_pct', 5), 'Luminance outlier percentage', 0, 30)
    observations = []
    measured_patches = []
    overlays = []
    photo_overlays = {}
    card_boxes = {}
    for index, submitted_patch in enumerate(submitted, 1):
        patch = mapping(submitted_patch, 'Shade swatch')
        image = _photo_for_patch(db, roll['id'], patch, photo, other) if db is not None else photo
        label = required_text(patch.get('label'), 'Swatch label', 70, optional=True) or f'Swatch {index}'
        values, rect = _measure_named_region(
            store, image, patch.get('region'), clipping, name=f'Swatch {index}',
        )
        values.update(label=label, photo_id=image['id'], rect=rect)
        measured_patches.append(values)
        shape = {'type': 'rect', 'rect': rect, 'label': label}
        overlays.append(shape)
        photo_overlays.setdefault(image['id'], []).append(shape)

        references = []
        eligible = []
        for code, box, card_photo_id, ticked in _card_entries(patch):
            if card_photo_id and db is not None:
                from .db import get_photo
                card_image = get_photo(db, required_text(card_photo_id, 'Card photograph ID', 40), roll['id'])
            else:
                card_image = image
            card_values, card_rect = _measure_named_region(
                store, card_image, box, clipping, name=f'Reference card {code}', minimum=6,
            )
            references.append({'code': code, 'lab': card_values['lab'], 'rgb': card_values['rgb'],
                               'photo_id': card_image['id'], 'region': card_rect})
            card_shape = {'type': 'rect', 'rect': card_rect, 'label': f'{label} · card {code}',
                          'reference_code': str(code)}
            overlays.append(card_shape)
            photo_overlays.setdefault(card_image['id'], []).append(card_shape)
            card_boxes[(index - 1, str(code))] = card_rect
            if ticked:
                eligible.append(code)
        explicit = patch.get('eligible_references', patch.get('eligible', patch.get('usable_references')))
        if explicit is not None:
            eligible = explicit if isinstance(explicit, list) else [explicit]
        observations.append({
            'id': patch.get('id', patch.get('sample_id')),
            'label': label,
            'lab': values['lab'],
            'rgb': values['rgb'],
            'references': references,
            'eligible_references': eligible,
            'photo_id': image['id'],
        })
    return observations, measured_patches, overlays, photo_overlays


def reference_group_shades(store, photo, other, request, db=None, roll=None):
    tolerance = bounded_number(request.get('tolerance', 2.0), 'Shade acceptance margin', 0.05, 80)
    if request.get('samples') is not None or request.get('readings') is not None:
        plan_request = dict(request)
        plan_request.setdefault('tolerance', tolerance)
        result = plan_from_request(plan_request)
        result['kind'] = 'shade-groups'
        return result
    submitted_patches = request.get('patches')
    data_only = (
        isinstance(submitted_patches, list) and submitted_patches
        and all(isinstance(patch, dict) and (patch.get('lab') is not None or patch.get('rgb') is not None)
                for patch in submitted_patches)
        and not request.get('measure_images')
    )
    if data_only:
        plan_request = dict(request)
        plan_request.setdefault('tolerance', tolerance)
        result = plan_from_request(plan_request)
        result['kind'] = 'shade-groups'
        result.setdefault('overlays', [
            {'type': 'rect', 'rect': patch['region'], 'label': patch.get('label', f'Swatch {i + 1}')}
            for i, patch in enumerate(submitted_patches) if isinstance(patch.get('region'), list)
        ])
        return result
    if db is None:
        with store.transaction() as txn:
            roll_row = roll or {'id': photo['roll_id']}
            observations, measured, overlays, photo_overlays = observe_reference_patches(
                store, txn, roll_row, photo, other, request,
            )
    else:
        observations, measured, overlays, photo_overlays = observe_reference_patches(
            store, db, roll or {'id': photo['roll_id']}, photo, other, request,
        )
    plan = plan_shade_batches(
        observations,
        tolerance=tolerance,
        standards=request.get('standards', request.get('reference_standards', request.get('card_standards'))),
        eligibility=request.get('reference_eligibility', request.get('eligibility')),
        distance_matrix=request.get('distance_matrix', request.get('matrix')),
        group_count=request.get('group_count', request.get('target_groups')),
    )
    # Ordinary single-photo shade readings stay available.
    standard_index = 0
    comparisons = compare_patches(measured, standard_index, tolerance, 'DE2000 on camera sRGB')
    pairwise = []
    for i, j in itertools.combinations(range(len(measured)), 2):
        measured_delta = float(delta_e2000(measured[i]['lab'], measured[j]['lab']))
        pairwise.append({'left': i + 1, 'right': j + 1, 'delta_e': quantize(measured_delta, 3),
                         'within': measured_delta <= tolerance})
    plan.update({
        'kind': 'shade-groups',
        'patches': measured,
        'comparisons': comparisons,
        'pairwise': pairwise,
        'overlays': overlays,
        'photo_overlays': photo_overlays,
        'metrics': {
            'Shade tolerance (ΔE00)': tolerance,
            'Shade group count': plan['group_count'],
            'Largest group': plan['largest_group'],
            'Tight-plan worst ΔE00': plan['worst_diameter'],
        },
        'warnings': [
            'Each group needs one ticked reference-card number photographed for every member.',
            'Corrected readings assume the same numbered card has one nominal colour.',
        ],
    })
    strategy = request.get('strategy', request.get('adopt_strategy'))
    adoption_requested = bool(
        request.get('adopt') or request.get('adopted') or request.get('action') == 'adopt'
        or request.get('adopt_strategy') or request.get('selected_plan') or request.get('chosen_plan')
        or (request.get('strategy') and request.get('save_as_adoption', False))
    )
    if adoption_requested:
        chosen = strategy or request.get('selected_plan') or request.get('chosen_plan') or 'shipping'
        if isinstance(chosen, dict):
            chosen = chosen.get('strategy', 'shipping')
        plan['adoption'] = freeze_adoption(plan, chosen)
        plan['adopted_strategy'] = plan['adoption']['strategy']
    return plan


def group_shades(store, photo, other, request, db=None, roll=None):
    if reference_batch_request(request):
        return reference_group_shades(store, photo, other, request, db=db, roll=roll)
    return legacy_group_shades(store, photo, other, request)


def candidate_from_request(store, db, roll, photo, other, request):
    """Build one incoming-sample reading for the admission check."""
    candidate = request.get('candidate', request.get('sample', request.get('swatch')))
    # A data-only candidate already carries measured Lab values.
    if isinstance(candidate, dict) and candidate.get('lab') is not None:
        return candidate
    if request.get('lab') is not None and not request.get('patches') and not request.get('region'):
        return {
            'label': request.get('label', 'Incoming sample'),
            'lab': request.get('lab'),
            'references': request.get('references', request.get('reference_readings')),
            'eligible_references': request.get('eligible_references', request.get('eligibility')),
        }
    patch = candidate if isinstance(candidate, dict) else None
    if patch is None or patch.get('region') is None:
        patches = request.get('patches')
        if isinstance(patches, list) and patches:
            patch = mapping(patches[-1], 'Incoming swatch')
        else:
            patch = {
                'region': request.get('region'),
                'photo_id': request.get('photo_id'),
                'label': request.get('label'),
                'references': request.get('references'),
                'reference_code': request.get('reference_code'),
                'reference_region': request.get('reference_region'),
            }
    clipping = bounded_number(request.get('clip_pct', 5), 'Luminance outlier percentage', 0, 30)
    image = _photo_for_patch(db, roll['id'], patch, photo, other)
    values, _ = _measure_named_region(store, image, patch.get('region', request.get('region')),
                                      clipping, name='Incoming swatch')
    references = list(patch.get('references', []) or [])
    if patch.get('reference_code') is not None and patch.get('reference_region') is not None:
        references.append({'code': patch['reference_code'], 'region': patch['reference_region'],
                           'photo_id': patch.get('reference_photo_id')})
    measured_references = []
    eligible = []
    for item in references:
        if not isinstance(item, dict) or item.get('code') is None:
            continue
        if item.get('lab') is not None:
            measured_references.append({'code': item['code'], 'lab': item['lab']})
            eligible.append(item['code'])
            continue
        card_image = image
        if item.get('photo_id'):
            from .db import get_photo
            card_image = get_photo(db, required_text(item['photo_id'], 'Card photograph ID', 40), roll['id'])
        card_values, _ = _measure_named_region(store, card_image, item.get('region'), clipping,
                                               name=f"Reference card {item['code']}", minimum=6)
        measured_references.append({'code': item['code'], 'lab': card_values['lab']})
        if item.get('ticked', item.get('checked', item.get('usable', True))) is not False:
            eligible.append(item['code'])
    explicit = patch.get('eligible_references', request.get('eligible_references'))
    if explicit is not None:
        eligible = explicit if isinstance(explicit, list) else [explicit]
    return {
        'label': patch.get('label', request.get('label', 'Incoming sample')),
        'lab': values['lab'],
        'rgb': values['rgb'],
        'references': measured_references,
        'eligible_references': eligible,
        'photo_id': image['id'],
        'rect': values['rect'],
    }


def adopted_shade_measurement(db, roll_id, adoption_id=None):
    from .db import get_measurement
    if adoption_id:
        entry = get_measurement(db, adoption_id, roll_id)
        if entry['kind'] != 'shade-groups':
            raise ClientError('The selected record is not a Shade groups adoption.', 409)
        if not (entry.get('result') or {}).get('adoption'):
            raise ClientError('That Shade groups reading was not adopted.', 409)
        return entry
    rows = db.execute(
        """SELECT id FROM measurements
           WHERE roll_id=? AND kind='shade-groups'
           ORDER BY created DESC, id DESC LIMIT 50""",
        (roll_id,),
    ).fetchall()
    for row in rows:
        entry = get_measurement(db, row['id'], roll_id)
        result = entry.get('result') or {}
        request_data = entry.get('request') or {}
        if result.get('adoption') or request_data.get('adopt') or request_data.get('adopted'):
            return entry
    return None


def shade_check_review(store, photo, other, request, db=None, roll=None):
    """Uniform-tool wrapper used by /analyze/shade-check aliases."""
    adoption_id = request.get('adoption_id', request.get('measurement_id'))
    close = False
    if db is None:
        db = store.connect()
        close = True
        db.execute('PRAGMA foreign_keys=ON')
    try:
        from .db import get_photo, get_roll
        roll_row = roll or get_roll(db, photo['roll_id'])
        entry = adopted_shade_measurement(db, roll_row['id'], adoption_id)
        if entry is None:
            raise ClientError('Adopt a Shade groups plan before checking the next sample.', 409)
        adoption = entry['result']['adoption']
        candidate = candidate_from_request(store, db, roll_row, photo, other, request)
        result = check_candidate(adoption, candidate, request.get('tolerance'))
        result['adoption_id'] = entry['id']
        result['adopted_strategy'] = adoption.get('strategy')
        if candidate.get('rect'):
            result['overlays'] = [{'type': 'rect', 'rect': candidate['rect'],
                                   'label': candidate.get('label', 'Incoming sample')}]
        return result
    finally:
        if close:
            db.close()

# Common alternative names for the reference-card planning/admission workflow.
plan_shade_groups = plan_shade_batches
plan_reference_groups = plan_shade_batches
adopt_shade_plan = freeze_adoption
adopt_shade_groups = freeze_adoption
adopt_groups = freeze_adoption
classify_incoming_sample = check_candidate
check_incoming_sample = check_candidate
check_next_sample = check_candidate
classify_sample = check_candidate
admit_sample = check_candidate
