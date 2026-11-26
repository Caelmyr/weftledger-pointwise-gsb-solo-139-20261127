from collections import Counter
from datetime import datetime, timezone
from io import StringIO
import csv
import math

from .atlas import coverage_blocks, source_spans
from .cutroom import safe_csv
from .db import active_warp_member_map, get_calibration, get_measurement, get_roll, list_defects, list_measurements, list_warp_groups
from .values import ClientError, bounded_integer, bounded_number, choice, item_list, quantize, required_text
from .warpmerge import WARP_CATEGORY


def defect_rating(record, policy, dimension=None):
    if dimension is None:
        dimension = float(record['roll_end'] - record['roll_start'])
    if record['category'] in ('hole', 'tear'):
        points = 2 if dimension <= policy['hole_small_mm'] else 4
    elif dimension <= policy['small_defect_mm']:
        points = 1
    elif dimension <= policy['medium_defect_mm']:
        points = 2
    elif dimension <= policy['large_defect_mm']:
        points = 3
    else:
        points = 4
    if record['severity'] == 'critical':
        points = max(points, policy['critical_floor'])
    return points


def quality_settings(request):
    small = bounded_number(request.get('small_defect_mm', 75), 'Small defect limit', 0.5, 10000)
    medium = bounded_number(request.get('medium_defect_mm', 150), 'Medium defect limit', small, 10000)
    large = bounded_number(request.get('large_defect_mm', 230), 'Large defect limit', medium, 10000)
    return {
        'max_points_per_100_m2': bounded_number(request.get('max_points', 40), 'Points per 100 m² limit', 0, 50000),
        'min_coverage_pct': bounded_number(request.get('min_coverage_pct', 25), 'Minimum photo coverage', 1, 100),
        'min_width_mm': bounded_number(request.get('min_width_mm', 0), 'Minimum measured width', 0, 10000),
        'hole_small_mm': bounded_number(request.get('hole_small_mm', 25), 'Small hole limit', 0.5, 1000),
        'small_defect_mm': small, 'medium_defect_mm': medium, 'large_defect_mm': large,
        'critical_floor': bounded_integer(request.get('critical_floor', 4), 'Critical defect score', 1, 4),
        'band_mm': bounded_number(request.get('band_mm', 1000), 'Grading band length', 20, 10000),
        'band_cap': bounded_integer(request.get('band_cap', 4), 'Maximum points per grading band', 1, 30),
        'capture_filter': choice(request.get('capture_filter', 'overview'), 'Evidence scope', ('overview', 'all')),
    }


def grade_coverage(db, roll, policy):
    entries = source_spans(db, roll)
    if policy['capture_filter'] == 'overview':
        entries = [item for item in entries if item['capture'] == 'overview']
    windows = coverage_blocks(entries, roll['length_mm'])
    covered = [group for group in windows if group['photos']]
    length = sum(group['end_mm'] - group['start_mm'] for group in covered)
    double = sum(
        group['end_mm'] - group['start_mm'] for group in covered if len(group['photos']) > 1
    )
    return {
        'nominal_mm': roll['length_mm'],
        'observed_mm': quantize(length, 5),
        'overlap_mm': quantize(double, 5),
        'without_photo_mm': quantize(roll['length_mm'] - length, 5),
        'percent': quantize(length / roll['length_mm'] * 100, 4),
        'sources': [item['id'] for item in entries if item['start_mm'] is not None],
        'unscaled_count': sum(item['scale'] is None for item in entries),
        'windows': covered,
    }


def grade_defects(db, roll, policy, coverage):
    marked = list_defects(db, roll['id'], 'confirmed')
    bin_size = policy['band_mm']
    band_cap = policy['band_cap']
    photo_support = set(coverage['sources'])
    warp_member_map = active_warp_member_map(db, roll['id'])
    warp_groups = {group['id']: group for group in list_warp_groups(db, roll['id'])}
    rows, outside = [], []
    bins = {}
    counts = Counter()
    grouped_defects = set(warp_member_map)

    def add_row(row, band):
        if row['photo_id'] not in photo_support:
            outside.append(row)
            return
        rows.append(row)
        counts[row['severity']] += 1
        bins.setdefault(band, []).append(row)

    for defect in marked:
        if defect['id'] in grouped_defects:
            continue
        band = min(
            math.ceil(roll['length_mm'] / bin_size) - 1,
            math.floor((defect['roll_start'] + defect['roll_end']) / (2 * bin_size)),
        )
        row = {
            'id': defect['id'], 'photo_id': defect['photo_id'],
            'label': defect['label'], 'severity': defect['severity'],
            'category': defect['category'], 'position_mm': [defect['roll_start'], defect['roll_end']],
            'points': defect_rating(defect, policy), 'band': band + 1, 'warp_group': None,
        }
        add_row(row, band)

    warp_rows = []
    defect_by_id = {row['id']: row for row in marked}
    severity_rank = {'minor': 0, 'major': 1, 'critical': 2}
    for group in warp_groups.values():
        member_records = []
        for member in group['members']:
            defect = defect_by_id.get(member['defect_id'])
            if defect is not None:
                member_records.append((member, defect))
        member_photos = {defect['photo_id'] for _, defect in member_records}
        representative_member = next(
            member for member, _ in member_records if member['defect_id'] == group['representative_defect']
        )
        representative_defect = defect_by_id[representative_member['defect_id']]
        # One physical broken warp is scored a single time on the union of the
        # trace lengths actually photographed; unphotographed gaps add nothing.
        observed_length = float(group['observed_length_mm'])
        severity = max((defect['severity'] for _, defect in member_records),
                       key=lambda value: severity_rank[value])
        synthetic = {'severity': severity, 'category': WARP_CATEGORY}
        points = defect_rating(synthetic, policy, dimension=observed_length)
        band = min(
            math.ceil(roll['length_mm'] / bin_size) - 1,
            math.floor((group['observed_start'] + group['observed_end']) / (2 * bin_size)),
        )
        row = {
            'id': group['id'], 'roll_id': roll['id'],
            'photo_id': representative_defect['photo_id'],
            'label': group['label'], 'severity': severity,
            'category': WARP_CATEGORY,
            'position_mm': [group['observed_start'], group['observed_end']],
            'points': points, 'band': band + 1, 'warp_group': group['id'],
            'observed_length_mm': group['observed_length_mm'],
            'member_count': group['member_count'],
            'member_defects': [member['defect_id'] for member, _ in member_records],
            'in_scope_photos': sorted(member_photos & photo_support),
            'policy': group['policy'],
        }
        warp_rows.append(row)
        if member_photos & photo_support:
            add_row(row, band)

    band_data = []
    for band, relevant in sorted(bins.items()):
        raw_points = sum(member['points'] for member in relevant)
        band_data.append({
            'band': band + 1,
            'start_mm': quantize(band * bin_size),
            'end_mm': quantize(min(roll['length_mm'], (band + 1) * bin_size)),
            'raw_points': raw_points,
            'applied_points': min(raw_points, band_cap),
            'defects': [member['id'] for member in relevant],
        })
    return {
        'credited_points': sum(group['applied_points'] for group in band_data),
        'unapplied_points': sum(group['raw_points'] - group['applied_points'] for group in band_data),
        'counts': dict(counts),
        'included': rows,
        'outside_scope': outside,
        'warp_groups': warp_rows,
        'bands': band_data,
    }


def width_evidence(db, roll, photo_refs):
    usable = []
    skipped = []
    inspected = list_measurements(db, roll['id'], 'width')
    seen = set()
    for item in inspected:
        if item['photo_id'] not in photo_refs or item['photo_id'] in seen:
            continue
        sources = item['result']['source']
        calibration = get_calibration(db, item['photo_id'])
        missing = item['result']['grade'].get('minimum_mm') is None
        if not calibration or missing or sources[0]['ruler_revision'] != calibration['revision']:
            skipped.append({'id': item['id'], 'label': item['label'], 'reason': 'no current calibrated width'})
            continue
        data = item['result']['grade']
        usable.append({
            'id': item['id'], 'label': item['label'], 'photo_id': item['photo_id'],
            'minimum_mm': data['minimum_mm'], 'median_mm': data['median_mm'],
            'supported': item['result']['metrics']['Supported bands'],
        })
        seen.add(item['photo_id'])
    critical = min(usable, key=lambda item: item['minimum_mm'], default=None)
    return {
        'measurements': usable,
        'skipped': skipped,
        'minimum_mm': critical['minimum_mm'] if critical else None,
        'limiting_measurement': critical['id'] if critical else None,
    }


def disposition(coverage, defect_total, score, width, policy):
    failed = []
    partial = []
    if coverage['percent'] < policy['min_coverage_pct']:
        partial.append('Photo coverage below the requested minimum.')
    if score is None:
        partial.append('No calibrated photo area in the selected scope.')
    elif score > policy['max_points_per_100_m2']:
        failed.append('Grading points exceed the limit for the observed area.')
    if policy['min_width_mm']:
        if width['minimum_mm'] is None:
            partial.append('A current width measurement is required.')
        elif width['minimum_mm'] < policy['min_width_mm']:
            failed.append('At least one saved minimum width is below the requested limit.')
    if defect_total['outside_scope']:
        partial.append('Confirmed defects outside the selected photo scope are listed separately.')
    verdict = 'hold' if failed else 'review' if partial else 'meets limits'
    return {'state': verdict, 'failed_rules': failed, 'review_items': partial}


def grade_roll(db, roll, policy):
    coverage = grade_coverage(db, roll, policy)
    defect_total = grade_defects(db, roll, policy, coverage)
    width = width_evidence(db, roll, set(coverage['sources']))
    observed_area = coverage['observed_mm'] * roll['width_mm'] / 1_000_000
    score = (
        quantize(defect_total['credited_points'] / observed_area * 100, 4)
        if observed_area > 0 else None
    )
    verdict = disposition(coverage, defect_total, score, width, policy)
    return {
        'roll': {'id': roll['id'], 'code': roll['code'], 'color': roll['color'], 'fabric': roll['fabric']},
        'declared_width_mm': roll['width_mm'],
        'observed_area_m2': quantize(observed_area, 6),
        'coverage': coverage,
        'defects': defect_total,
        'width': width,
        'points_per_100_m2': score,
        'disposition': verdict,
    }


def lot_sources(db, anchor, request):
    submitted = request.get('roll_ids', [])
    explicit = item_list(submitted, 'Selected rolls', 0, 20)
    if explicit:
        ids = list(dict.fromkeys([anchor['id'], *explicit]))
        return [get_roll(db, required_text(item, 'Roll ID', 40)) for item in ids]
    match = choice(request.get('scope', 'roll'), 'Lot grouping', ('roll', 'colourway'))
    if match == 'roll' or not anchor['color']:
        return [anchor]
    query = db.execute(
        '''SELECT * FROM rolls
           WHERE (NOT archived OR id=?) AND lower(mill)=lower(?) AND lower(fabric)=lower(?)
           AND lower(color)=lower(?) ORDER BY code COLLATE NOCASE LIMIT 21''',
        (anchor['id'], anchor['mill'], anchor['fabric'], anchor['color']),
    )
    rows = [dict(row) for row in query]
    if len(rows) > 20:
        raise ClientError('Select up to 20 rolls for the grading sheet.')
    return rows


def quality_report(db, anchor, request):
    policy = quality_settings(request)
    rolls = lot_sources(db, anchor, request)
    results = [grade_roll(db, roll, policy) for roll in rolls]
    states = Counter(record['disposition']['state'] for record in results)
    combined = sum(item['defects']['credited_points'] for item in results)
    area = sum(item['observed_area_m2'] for item in results)
    grades = [item for item in results if item['points_per_100_m2'] is not None]
    worst = max(grades, key=lambda item: item['points_per_100_m2'], default=None)
    return {
        'policy': policy,
        'results': results,
        'summary': {
            'roll_count': len(results),
            'observed_area_m2': quantize(area, 5),
            'credited_points': combined,
            'combined_points_per_100_m2': quantize(combined / area * 100, 3) if area else None,
            'dispositions': dict(states),
            'highest_score_roll': worst['roll']['code'] if worst else None,
        },
    }


def quality_csv(report):
    contents = StringIO(newline='')
    writer = csv.writer(contents)
    writer.writerow(['Generated UTC', datetime.now(timezone.utc).isoformat(timespec='seconds')])
    writer.writerow(['Roll', 'Fabric', 'Colourway', 'Photo coverage %', 'Observed area m2', 'Defect points',
                     'Points / 100 m2', 'Measured minimum width mm', 'Disposition', 'Notes'])
    for result in report['results']:
        rolled = result['roll']
        actions = result['disposition']['failed_rules'] + result['disposition']['review_items']
        writer.writerow([
            safe_csv(rolled['code']), safe_csv(rolled['fabric']), safe_csv(rolled['color']),
            result['coverage']['percent'], result['observed_area_m2'],
            result['defects']['credited_points'], result['points_per_100_m2'], result['width']['minimum_mm'],
            result['disposition']['state'], ' '.join(actions),
        ])
    warp_groups = [group for result in report['results'] for group in result['defects']['warp_groups']]
    if warp_groups:
        writer.writerow([])
        writer.writerow(['Merged broken-warp groups (each physical warp scored once)'])
        writer.writerow(['Roll', 'Group', 'Policy', 'Members', 'Observed non-overlap mm',
                         'Position mm', 'Points', 'Member defect IDs'])
        roll_codes = {result['roll']['id']: result['roll']['code'] for result in report['results']}
        for group in warp_groups:
            writer.writerow([
                safe_csv(roll_codes.get(group.get('roll_id'), '')), safe_csv(group['label']),
                group['policy'], group['member_count'], group['observed_length_mm'],
                f'{group["position_mm"][0]:g}-{group["position_mm"][1]:g}',
                group['points'], ';'.join(group['member_defects']),
            ])
    writer.writerow([])
    for key, item in report['policy'].items():
        writer.writerow([key, item])
    return contents.getvalue()
