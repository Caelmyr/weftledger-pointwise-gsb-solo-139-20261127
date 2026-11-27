"""Global placement solver for the Roll atlas sampling route.

The planner is intentionally pure: callers provide station dictionaries and
calibrated photo-span dictionaries.  That keeps the combinatorial rules easy to
exercise without Flask or SQLite.
"""
from __future__ import annotations

import math
from copy import deepcopy
from itertools import combinations

from .values import ClientError, bounded_integer

EPS = 1e-7
SEARCH_LIMIT = 60_000


def close_or_overlap(first, second, tolerance=EPS):
    """Return whether two physical sample intervals share positive length."""
    left = max(first[0], second[0])
    right = min(first[1], second[1])
    return right - left > tolerance


def intervals_conflict(start, stop, occupied, tolerance=EPS):
    return any(
        start < end[1] - tolerance and stop > end[0] + tolerance
        for end in occupied
    )


def quantize(value, places=4):
    return round(float(value), places)


def as_station_ref(value):
    if isinstance(value, bool):
        raise ClientError('Station reference is invalid.')
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_group_input(raw):
    """Accept lists, mappings, ``1,2;3,4`` text and dict-shaped groups."""
    if raw is None:
        return []
    if isinstance(raw, dict):
        result = []
        for key, value in raw.items():
            members = parse_group_input(value)
            flat = [station for group in members for station in group]
            if flat:
                result.append({'id': str(key), 'stations': flat})
        return result
    if isinstance(raw, str):
        chunks = [chunk for chunk in raw.replace('|', ';').split(';') if chunk.strip()]
        result = []
        for chunk in chunks:
            members = [part.strip() for part in chunk.replace(',', ' ').split()]
            if members:
                result.append(members)
        return result
    if isinstance(raw, (int, float)):
        return [[as_station_ref(raw)]]
    if not isinstance(raw, (list, tuple)):
        raise ClientError('Comparison groups must be a list of station numbers.')
    if not raw:
        return []
    # A one-dimensional list is one group.  Integers are not iterable below.
    if all(not isinstance(item, (list, tuple, dict)) for item in raw):
        return [[as_station_ref(item) for item in raw if as_station_ref(item)]]
    groups = []
    for index, item in enumerate(raw, 1):
        if isinstance(item, dict):
            members = item.get('stations') or item.get('station_ids') or item.get('members')
            parsed = parse_group_input(members)
            flat = [station for group in parsed for station in group]
            if flat:
                groups.append({'id': str(item.get('id') or item.get('group') or f'compare-{index}'),
                               'stations': flat})
        else:
            parsed = parse_group_input(item)
            flat = [station for group in parsed for station in group]
            if flat:
                groups.append(flat)
    return groups


def normalize_groups(request, station_refs):
    requested = []
    for key in ('comparison_groups', 'compare_groups', 'station_groups', 'groups', 'compare',
                'comparison', 'compare_group', 'selected_groups', 'group_assignments',
                'grouped_stations', 'compare_stations', 'comparison_stations',
                'shared_photo_stations', 'station_ids', 'selected_stations',
                'checked_stations', 'ticked_stations'):
        if key in request and request.get(key) not in (None, '', []):
            requested = parse_group_input(request.get(key))
            break

    group_of = {}
    groups = []
    known = {str(ref) for ref in station_refs}

    def add(members, group_id=None):
        refs = []
        seen = set()
        for member in members:
            ref = as_station_ref(member)
            if ref is None or ref in seen:
                continue
            seen.add(ref)
            if ref not in known:
                raise ClientError(f'Comparison group contains unknown station {ref}.')
            if ref in group_of:
                raise ClientError(f'Station {ref} cannot belong to two comparison groups.')
            refs.append(ref)
        if len(refs) < 2:
            # A one-station group has no comparison semantics.
            for ref in refs:
                group_of.pop(ref, None)
            return
        gid = str(group_id or f'compare-{len(groups) + 1}')
        groups.append({'id': gid, 'stations': refs})
        for ref in refs:
            group_of[ref] = gid

    for item in requested:
        if isinstance(item, dict):
            add(item['stations'], item.get('id'))
        else:
            add(item)

    # Station rows may also carry group names.
    for station in request.get('stations', []) if isinstance(request.get('stations'), list) else []:
        if not isinstance(station, dict):
            continue
        ref = as_station_ref(station.get('station') or station.get('station_id') or station.get('key'))
        gid = station.get('group') or station.get('group_id') or station.get('comparison_group')
        if ref and gid and ref in known and ref not in group_of:
            add([ref], gid)

    # Second pass collects singleton station-level labels into named groups.
    pending = {}
    for station in request.get('stations', []) if isinstance(request.get('stations'), list) else []:
        if not isinstance(station, dict):
            continue
        ref = as_station_ref(station.get('station') or station.get('station_id') or station.get('key'))
        gid = station.get('group') or station.get('group_id') or station.get('comparison_group')
        if ref and gid and ref in known and ref not in group_of:
            pending.setdefault(str(gid), []).append(ref)
    for gid, refs in pending.items():
        if len(refs) >= 2:
            add(refs, gid)
    return group_of, groups


def cap_from_request(data, station_count):
    for key in ('max_per_photo', 'per_photo', 'photo_cap', 'max_stations_per_photo',
                'per_photo_limit', 'photo_limit', 'stations_per_photo', 'max_stations',
                'station_cap', 'capacity', 'per_photo_stations', 'limit_per_photo',
                'photo_station_limit', 'maxPerPhoto', 'perPhoto', 'photoCap',
                'stationCap', 'maxStationsPerPhoto'):
        if data.get(key) not in (None, ''):
            return bounded_integer(data.get(key), 'Maximum stations per photo', 1, 96)
    # The number entered as the route size is a safe natural cap.  Callers who
    # want no explicit cap can pass a value at least as large as all stations.
    value = data.get('stations')
    if value not in (None, ''):
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            pass
    return max(1, station_count)


def photo_scale(photo):
    return float(
        photo.get('scale')
        or photo.get('y_mm')
        or photo.get('y_mm_per_px')
        or (photo.get('scale_model') or {}).get('y_mm_per_px')
        or 0.0
    )


def photo_edges(photo):
    if photo.get('photo_start_mm') is not None and photo.get('photo_end_mm') is not None:
        return float(photo['photo_start_mm']), float(photo['photo_end_mm'])
    scale = photo_scale(photo)
    if all(key in photo for key in ('origin_mm', 'direction', 'height')) and scale:
        end = float(photo['origin_mm']) + int(photo['direction']) * int(photo['height']) * scale
        low, high = sorted((float(photo['origin_mm']), end))
        return low, high
    return float(photo['start_mm']), float(photo['end_mm'])


def feasible_start_range(photo, station, sample_mm, margin_mm):
    """Inclusive range of legal frame *start* coordinates."""
    interval = station['interval']
    low = max(float(interval[0]), float(photo['start_mm']) + margin_mm)
    high = min(float(interval[1]), float(photo['end_mm']) - margin_mm) - sample_mm
    if high + EPS < low:
        return None

    defect = station.get('defect')
    if defect and defect.get('span_mm'):
        defect_start, defect_end = map(float, defect['span_mm'])
        # [start, start+w] must have positive overlap with the defect.
        low = max(low, defect_start - sample_mm)
        high = min(high, defect_end)
    if high + EPS < low:
        return None
    return low, high


def make_placement(photo, station, start, sample_mm, mode='coverage'):
    stop = start + sample_mm
    center = (start + stop) / 2
    low, high = feasible_start_range(photo, station, sample_mm, 0.0) or (start, start)
    # Re-check defect visibility strictly; touching at a boundary is not visible.
    defect = station.get('defect')
    visible_defect = False
    if defect and defect.get('span_mm'):
        ds, de = map(float, defect['span_mm'])
        visible_defect = min(stop, de) > max(start, ds) + EPS
        if not visible_defect:
            return None

    edge_low, edge_high = photo_edges(photo)
    edge_actual = min(start - edge_low, edge_high - stop)
    coverage_edge = min(start - float(photo['start_mm']), float(photo['end_mm']) - stop)
    distance = abs(center - float(station['aim_mm']))
    scale = photo_scale(photo)
    pixels = sorted(
        [(value - float(photo['origin_mm'])) / (int(photo['direction']) * scale)
         for value in (start, stop)]
    ) if scale else [0.0, 0.0]
    defect_photo = bool(defect and defect.get('photo_id') == photo['id'])

    if mode == 'center':
        selection = (-distance, defect_photo, -scale, coverage_edge)
    else:
        selection = (defect_photo, coverage_edge, -distance, -scale)

    payload = {
        'photo_id': photo['id'],
        'photo_label': photo.get('label', photo['id']),
        'lane': photo.get('lane'),
        'center_mm': quantize(center),
        'span_mm': [quantize(start), quantize(stop)],
        'sensor_y': [quantize(pixels[0]), quantize(pixels[1])],
        'direction': photo.get('direction'),
        'crop_height_px': quantize(pixels[1] - pixels[0], 2),
        'distance_from_aim': quantize(distance),
        'margin_to_photo_edge_mm': quantize(coverage_edge),
        'original_photo_edge_mm': quantize(edge_actual),
        'includes_defect': visible_defect,
        'ruler_revision': photo.get('calibration_revision'),
        'selection_key': selection,
    }
    return {'selection': selection, 'payload': payload,
            'start': start, 'stop': stop, 'distance': distance,
            'edge': edge_actual, 'coverage_edge': coverage_edge,
            'defect_photo': defect_photo, 'scale': scale}


def preferred_start(photo, station, sample_mm, margin_mm):
    bounds = feasible_start_range(photo, station, sample_mm, margin_mm)
    if bounds is None:
        return None
    low, high = bounds
    ideal = float(station['aim_mm']) - sample_mm / 2
    return min(max(low, ideal), high)


def free_segments(low, high, sample_mm, occupied):
    segments = [(low, high)]
    for b0, b1 in sorted(occupied):
        next_segments = []
        forbidden_left = b0 - sample_mm
        forbidden_right = b1
        for left, right in segments:
            if right < forbidden_left - EPS or left > forbidden_right + EPS:
                next_segments.append((left, right))
                continue
            if left <= forbidden_left + EPS:
                next_segments.append((left, min(right, forbidden_left)))
            if right >= forbidden_right - EPS:
                next_segments.append((max(left, forbidden_right), right))
        segments = [(a, b) for a, b in next_segments if b + EPS >= a]
    return segments


def objective_start(segment, photo, sample_mm, station, mode):
    low, high = segment
    ideal = float(station['aim_mm']) - sample_mm / 2
    preferred = min(max(low, ideal), high)
    if mode == 'center':
        return preferred
    edge_low, edge_high = photo_edges(photo)
    edge_center = (edge_low + edge_high - sample_mm) / 2
    return min(max(low, edge_center), high)


def candidate_starts(photo, station, sample_mm, margin_mm, occupied, mode):
    base = feasible_start_range(photo, station, sample_mm, margin_mm)
    if base is None:
        return []
    low, high = base
    segments = free_segments(low, high, sample_mm, occupied)
    starts = []
    preferred = preferred_start(photo, station, sample_mm, margin_mm)
    for seg in segments:
        a, b = seg
        anchors = [a, b, (a + b) / 2, objective_start(seg, photo, sample_mm, station, mode)]
        if preferred is not None and a - EPS <= preferred <= b + EPS:
            anchors.append(preferred)
        for value in anchors:
            value = min(max(a, value), b)
            stop = value + sample_mm
            if not intervals_conflict(value, stop, occupied):
                starts.append(value)
    # De-duplicate close anchors while retaining deterministic order.
    unique = []
    for value in starts:
        if all(abs(value - old) > 1e-6 for old in unique):
            unique.append(value)
    return unique


def placement_score(placements, mode):
    if not placements:
        return None
    distances = [item['distance'] for item in placements]
    edges = [item['edge'] for item in placements]
    coverage_edges = [item['coverage_edge'] for item in placements]
    defect_bonus = sum(1 for item in placements if item['defect_photo'])
    if mode == 'center':
        metric = (
            -sum(distances),
            -max(distances),
            min(edges),
            sum(edges),
            min(coverage_edges),
            defect_bonus,
        )
    else:
        metric = (
            sum(edges),
            min(edges),
            sum(coverage_edges),
            min(coverage_edges),
            -sum(distances),
            -max(distances),
            defect_bonus,
        )
    # Stable final tie-break by photo/station identities.
    stable = tuple(sorted((item['payload']['photo_id'], tuple(item['payload']['span_mm']))
                          for item in placements))
    return metric + (stable,)


def greedy_schedule(jobs, fixed_intervals, mode, policy='objective', order='station'):
    occupied = list(fixed_intervals)
    if order == 'aim':
        ordered = sorted(jobs, key=lambda job: (job['station']['aim_mm'], job['ref']))
    elif order == 'window':
        ordered = sorted(jobs, key=lambda job: (job['bounds'][1], job['bounds'][0], job['ref']))
    else:
        ordered = sorted(jobs, key=lambda job: (int(job['station'].get('station', 0)), job['ref']))
    placed = []
    for job in ordered:
        starts = candidate_starts(job['photo'], job['station'], job['sample_mm'],
                                 job['margin_mm'], occupied, mode)
        if not starts:
            return None
        if policy == 'early':
            start = min(starts)
        elif policy == 'late':
            start = max(starts)
        else:
            start = starts[0]
            if policy == 'best':
                options = [make_placement(job['photo'], job['station'], value,
                                          job['sample_mm'], mode) for value in starts]
                options = [item for item in options if item]
                best = max(options, key=lambda item: placement_score([item], mode)[:-1])
                start = best['start']
        placement = make_placement(job['photo'], job['station'], start, job['sample_mm'], mode)
        if placement is None:
            return None
        occupied.append((placement['start'], placement['stop']))
        placed.append({**job, 'placement': placement})
    return placed


def schedule_assignments(jobs, fixed_intervals, mode, optimize=True):
    """Find a good non-overlapping schedule for already-assigned stations."""
    if not jobs:
        return []
    if not optimize:
        for order in ('window', 'station', 'aim'):
            result = greedy_schedule(jobs, fixed_intervals, mode, 'early', order)
            if result is not None:
                return result
        return None

    attempts = []
    policies = ('objective', 'best', 'early', 'late') if len(jobs) <= 12 else ('best', 'early')
    orders = ('station', 'aim', 'window') if len(jobs) <= 12 else ('window', 'station')
    for order in orders:
        for policy in policies:
            result = greedy_schedule(jobs, fixed_intervals, mode, policy, order)
            if result is not None:
                attempts.append(result)
    if not attempts:
        return None
    best = max(attempts, key=lambda rows: placement_score([row['placement'] for row in rows], mode))

    # Small problems get an anchor-based DFS to avoid greedy ordering traps.
    if len(jobs) <= 8:
        dfs_best = _schedule_dfs(jobs, fixed_intervals, mode)
        if dfs_best is not None:
            best = max([best, dfs_best],
                       key=lambda rows: placement_score([row['placement'] for row in rows], mode))
    return best


def _schedule_dfs(jobs, fixed_intervals, mode):
    best = None
    best_score = None
    calls = 0

    def walk(remaining, occupied, placed):
        nonlocal best, best_score, calls
        calls += 1
        if calls > SEARCH_LIMIT:
            return
        if not remaining:
            score = placement_score([item['placement'] for item in placed], mode)
            if best_score is None or score > best_score:
                best_score = score
                best = list(placed)
            return

        generated = []
        for index, job in enumerate(remaining):
            starts = candidate_starts(job['photo'], job['station'], job['sample_mm'],
                                      job['margin_mm'], occupied, mode)
            generated.append((len(starts), index, starts, job))
        _, index, starts, job = min(generated, key=lambda item: (item[0], item[1]))
        if not starts:
            return
        # Try objectively better anchors first.
        options = []
        for start in starts[:10]:
            placement = make_placement(job['photo'], job['station'], start,
                                       job['sample_mm'], mode)
            if placement:
                options.append((placement_score([placement], mode)[:-1], start, placement))
        options.sort(key=lambda item: item[0], reverse=True)
        next_remaining = remaining[:index] + remaining[index + 1:]
        for _, start, placement in options[:8]:
            walk(next_remaining, occupied + [(placement['start'], placement['stop'])],
                 placed + [{**job, 'placement': placement}])

    walk(jobs, list(fixed_intervals), [])
    return best


def solve_route(units, photos, request=None, locked=None):
    """Solve grouped photo assignment and physical-interval placement.

    ``locked`` is a list of already-approved/preserved assignment dictionaries.
    Each has station ref, photo_id and raw/quantized span_mm.
    """
    request = dict(request or {})
    camel_aliases = {
        'comparisonGroups': 'comparison_groups',
        'compareGroups': 'compare_groups',
        'stationGroups': 'station_groups',
        'maxPerPhoto': 'max_per_photo',
        'sampleMm': 'sample_mm',
        'marginMm': 'margin_mm',
    }
    for camel, snake in camel_aliases.items():
        if snake not in request and camel in request:
            request[snake] = request[camel]
    refs = [as_station_ref(unit.get('station')) for unit in units]
    by_ref = {ref: unit for ref, unit in zip(refs, units)}
    mode = request.get('mode', request.get('prefer', 'coverage'))
    if mode in ('center', 'aim', 'distance', 'nearest', 'position'):
        mode = 'center'
    elif mode not in ('coverage', 'edge', 'margin'):
        mode = 'coverage'
    else:
        mode = 'coverage' if mode in ('edge', 'margin') else mode
    sample_mm = float(request['sample_mm'])
    margin_mm = float(request.get('margin_mm', 0.0))
    group_of, groups = normalize_groups(request, refs)
    cap = cap_from_request(request, len(units))
    enforce_unique = not bool(request.get('allow_overlap', request.get('allow_duplicate_intervals', False)))

    photo_by_id = {photo['id']: photo for photo in photos}
    locked = locked or request.get('locked') or []
    locked_by_ref = {}
    fixed_intervals = []
    photo_counts = {}
    for item in locked:
        ref = as_station_ref(item.get('station') or item.get('station_id') or item.get('ref'))
        pid = item.get('photo_id') or (item.get('chosen') or {}).get('photo_id')
        span = item.get('span_mm') or (item.get('chosen') or {}).get('span_mm')
        if ref not in by_ref or pid not in photo_by_id or not span or len(span) != 2:
            continue
        locked_by_ref[ref] = {'photo_id': pid, 'span_mm': [float(span[0]), float(span[1])],
                              'group_id': item.get('group_id') or group_of.get(ref),
                              'approved': bool(item.get('approved', True))}
        photo_counts[pid] = photo_counts.get(pid, 0) + 1
        if enforce_unique:
            fixed_intervals.append(tuple(map(float, span)))

    forced_photo = {}
    for key in ('forced_photo', 'force_photo', 'photo_override'):
        value = request.get(key)
        if isinstance(value, str):
            raw_stations = request.get('forced_stations', request.get('station_ids', []))
            if isinstance(raw_stations, (str, int)):
                raw_stations = [raw_stations]
            for ref in raw_stations or []:
                forced_photo[as_station_ref(ref)] = value
        elif isinstance(value, dict):
            forced_photo.update({as_station_ref(k): v for k, v in value.items()})
    for key in ('forced_photos', 'photo_overrides'):
        value = request.get(key)
        if isinstance(value, dict):
            forced_photo.update({as_station_ref(k): v for k, v in value.items()})
    if request.get('photo_id') and request.get('station') is not None:
        forced_photo[as_station_ref(request.get('station'))] = request['photo_id']
    raw_groups = request.get('groups')
    if isinstance(raw_groups, list):
        for item in raw_groups:
            if isinstance(item, dict) and item.get('photo_id'):
                members = item.get('stations') or item.get('station_ids') or []
                for ref in members:
                    forced_photo[as_station_ref(ref)] = item['photo_id']
    forced_photo = {ref: pid for ref, pid in forced_photo.items() if ref}

    # A replacement in a comparison group forces every unlocked member to the
    # same photo.  If an approved member already locks another photo, callers
    # receive an infeasible result and can retain the old route.
    infeasible_reasons = []
    for ref, pid in list(forced_photo.items()):
        gid = group_of.get(ref)
        if not gid:
            continue
        members = next(group['stations'] for group in groups if group['id'] == gid)
        locked_group_photos = {locked_by_ref[m]['photo_id'] for m in members if m in locked_by_ref}
        if locked_group_photos and pid not in locked_group_photos:
            other = next(iter(locked_group_photos))
            infeasible_reasons.append(
                f'Approved station(s) in comparison group {gid} lock photo {other}; '
                f'cannot move the group to {pid}.'
            )
        for member in members:
            if member not in locked_by_ref:
                forced_photo[member] = pid

    # Components are comparison groups or singleton stations.
    handled = set()
    components = []
    for group in groups:
        members = group['stations']
        for ref in members:
            handled.add(ref)
        variable_members = [ref for ref in members if ref not in locked_by_ref]
        if variable_members:
            locked_photos = {
                locked_by_ref[ref]['photo_id'] for ref in members if ref in locked_by_ref
            }
            fixed_photo = next(iter(locked_photos)) if len(locked_photos) == 1 else None
            if len(locked_photos) > 1:
                infeasible_reasons.append(
                    f'Approved/preserved stations in group {group["id"]} use different photos.'
                )
            components.append({
                'id': group['id'], 'refs': variable_members, 'all_refs': members,
                'group': True, 'fixed_photo': fixed_photo,
            })
    for ref in refs:
        if ref not in handled and ref not in locked_by_ref:
            components.append({'id': f'station-{ref}', 'refs': [ref], 'group': False})

    # Feasible photo domains per component.
    domains = []
    for component in components:
        options = []
        forced_here = [forced_photo.get(ref) for ref in component['refs'] if forced_photo.get(ref)]
        forced_pid = forced_here[0] if forced_here else component.get('fixed_photo')
        if forced_here:
            if any(pid != forced_pid for pid in forced_here):
                infeasible_reasons.append(f'Group {component["id"]} was forced to multiple photos.')
        for pid, photo in photo_by_id.items():
            if forced_pid and pid != forced_pid:
                continue
            feasible_jobs = []
            for ref in component['refs']:
                unit = by_ref[ref]
                bounds = feasible_start_range(photo, unit, sample_mm, margin_mm)
                if bounds is not None:
                    feasible_jobs.append({'ref': ref, 'station': unit, 'photo': photo,
                                          'sample_mm': sample_mm, 'margin_mm': margin_mm,
                                          'bounds': bounds})
            if not feasible_jobs:
                continue

            # Comparison groups may be partially placeable.  Enumerate small
            # subsets so "place as many as possible" can leave one bad station
            # uncovered without discarding the whole group.
            if component.get('group') and len(feasible_jobs) <= 8:
                subsets = []
                for size in range(len(feasible_jobs), 0, -1):
                    subsets.extend(combinations(feasible_jobs, size))
            else:
                subsets = [tuple(feasible_jobs)]
            for subset in subsets:
                subset_refs = [job['ref'] for job in subset]
                if photo_counts.get(pid, 0) + len(subset_refs) > cap:
                    continue
                options.append({
                    'photo_id': pid,
                    'jobs': list(subset),
                    'refs': subset_refs,
                })
        if forced_pid and not options:
            infeasible_reasons.append(
                f'No frame on photo {forced_pid} fits all stations in {component["id"]}.'
            )
        domains.append({'component': component, 'options': options})

    # Exact-ish assignment search for the small routes used on a workbench.
    best = {'count': -1, 'score': None, 'assignments': {}, 'scheduled': [], 'skipped': []}
    assignment_calls = 0

    def evaluate(assignment):
        jobs = []
        counts = dict(photo_counts)
        for component, option in assignment:
            if option is None:
                continue
            pid = option['photo_id']
            option_refs = option.get('refs') or [job['ref'] for job in option['jobs']]
            counts[pid] = counts.get(pid, 0) + len(option_refs)
            if counts[pid] > cap:
                return None
            jobs.extend(option['jobs'])
        if enforce_unique:
            scheduled = schedule_assignments(jobs, fixed_intervals, mode, optimize=len(jobs) <= 8)
        else:
            # Still avoid exact duplicates even if overlap is permitted.
            scheduled = schedule_assignments(jobs, [], mode, optimize=len(jobs) <= 8)
        if scheduled is None:
            return None
        placements = [row['placement'] for row in scheduled]
        count = len(locked_by_ref) + len(placements)
        score = placement_score(placements, mode)
        return {'count': count, 'score': score, 'scheduled': scheduled, 'counts': counts}

    # Heuristic first gives a lower bound for count pruning.
    heuristic_assignment = []
    heuristic_occupied = list(fixed_intervals)
    heuristic_counts = dict(photo_counts)
    for domain in sorted(domains, key=lambda item: (len(item['options']), -len(item['component']['refs']))):
        chosen = None
        for option in sorted(domain['options'], key=lambda opt: (-len(opt['jobs']), opt['photo_id'])):
            pid = option['photo_id']
            option_refs = option.get('refs') or [job['ref'] for job in option['jobs']]
            if heuristic_counts.get(pid, 0) + len(option_refs) > cap:
                continue
            trial = schedule_assignments(option['jobs'], heuristic_occupied, mode)
            if trial is not None:
                chosen = option
                heuristic_occupied.extend((row['placement']['start'], row['placement']['stop']) for row in trial)
                heuristic_counts[pid] = heuristic_counts.get(pid, 0) + len(option_refs)
                break
        heuristic_assignment.append((domain['component'], chosen))
    heuristic_result = evaluate(heuristic_assignment)
    if heuristic_result:
        best.update(heuristic_result)
        best['assignments'] = {component['id']: option for component, option in heuristic_assignment}

    ordered_domains = sorted(
        domains,
        key=lambda item: (
            0 if any(forced_photo.get(ref) for ref in item['component']['refs']) else 1,
            len(item['options']),
            -len(item['component']['refs']),
        ),
    )
    max_new = sum(len(domain['component']['refs']) for domain in domains)

    def search(index, assignment, assigned_count):
        nonlocal best, assignment_calls
        assignment_calls += 1
        if assignment_calls > 30_000:
            return
        if assigned_count + sum(len(d['component']['refs']) for d in ordered_domains[index:]) < best['count']:
            return
        if index == len(ordered_domains):
            result = evaluate(assignment)
            if result is None:
                return
            if result['count'] > best['count'] or (
                result['count'] == best['count'] and (
                    best['score'] is None or (result['score'] is not None and result['score'] > best['score'])
                )
            ):
                best.update(result)
                best['assignments'] = {component['id']: option for component, option in assignment}
            return

        domain = ordered_domains[index]
        # Assignments are explored before skipping so a full route is found early.
        for option in domain['options']:
            search(index + 1, assignment + [(domain['component'], option)],
                   assigned_count + len(domain['component']['refs']))
        search(index + 1, assignment + [(domain['component'], None)], assigned_count)

    combination_estimate = 1
    for domain in domains:
        combination_estimate *= max(1, len(domain['options']) + 1)
        if combination_estimate > 100_000:
            break
    run_exact_search = (
        not infeasible_reasons
        and len(components) <= 12
        and combination_estimate <= 30_000
    )
    if run_exact_search:
        search(0, [], len(locked_by_ref))

    final_jobs = []
    for option in best.get('assignments', {}).values():
        if option:
            final_jobs.extend(option.get('jobs', []))
    final_schedule = schedule_assignments(
        final_jobs, fixed_intervals if enforce_unique else [], mode, optimize=True,
    )
    if final_schedule is not None:
        best['scheduled'] = final_schedule

    placements_by_ref = {}
    for ref, locked in locked_by_ref.items():
        photo = photo_by_id[locked['photo_id']]
        start, stop = locked['span_mm']
        placement = make_placement(photo, by_ref[ref], start, sample_mm, mode)
        if placement is None:
            # Approved/locked geometry is authoritative even if a defect rule
            # or quantized boundary no longer scores as visible.
            center = (start + stop) / 2
            placement = {
                'start': start, 'stop': stop, 'distance': abs(center - by_ref[ref]['aim_mm']),
                'edge': min(start - photo_edges(photo)[0], photo_edges(photo)[1] - stop),
                'coverage_edge': min(start - photo['start_mm'], photo['end_mm'] - stop),
                'defect_photo': False, 'scale': photo.get('scale', 0),
                'payload': {
                    'photo_id': photo['id'], 'photo_label': photo.get('label', photo['id']),
                    'lane': photo.get('lane'), 'center_mm': quantize(center),
                    'span_mm': [quantize(start), quantize(stop)],
                    'distance_from_aim': quantize(abs(center - by_ref[ref]['aim_mm'])),
                    'margin_to_photo_edge_mm': quantize(min(start - photo['start_mm'], photo['end_mm'] - stop)),
                    'locked': True,
                },
                'selection': (),
            }
        placement['payload']['locked'] = True
        placements_by_ref[ref] = placement
    for row in best.get('scheduled', []):
        placements_by_ref[row['ref']] = row['placement']

    station_results = []
    for ref in refs:
        unit = by_ref[ref]
        placement = placements_by_ref.get(ref)
        gid = group_of.get(ref)
        result = {
            **deepcopy(unit),
            'ref': ref,
            'key': ref,
            'window': [quantize(unit['interval'][0]), quantize(unit['interval'][1])],
            'aim_mm': quantize(unit['aim_mm']),
            'group_id': gid,
            'comparison_group': gid,
            'approved': bool(ref in locked_by_ref and locked_by_ref[ref].get('approved', True)),
            'preserved': ref in locked_by_ref and not locked_by_ref[ref].get('approved', True),
            'locked': ref in locked_by_ref,
        }
        if placement:
            payload = dict(placement['payload'])
            result['photo_id'] = payload.get('photo_id')
            result['photo_label'] = payload.get('photo_label')
            result['span_mm'] = payload.get('span_mm')
            result.update({'result': 'ready', 'chosen': payload, 'assigned': True})
        else:
            result.update({'result': 'no calibrated photo fits', 'chosen': None, 'assigned': False})
        station_results.append(result)

    counts = {}
    for ref, placement in placements_by_ref.items():
        pid = placement['payload']['photo_id']
        counts[pid] = counts.get(pid, 0) + 1
    warnings = list(infeasible_reasons)
    if enforce_unique and best['count'] < len(refs):
        warnings.append('Could not place every station without repeating a physical interval.')
    if any(count > cap for count in counts.values()):
        warnings.append('A photograph exceeds the maximum station count.')
    return {
        'stations': station_results,
        'assignments': station_results,
        'groups': groups,
        'group_of': group_of,
        'photo_counts': counts,
        'max_per_photo': cap,
        'unique_interval_required': enforce_unique,
        'placed_count': len(placements_by_ref),
        'total_count': len(refs),
        'full': len(placements_by_ref) == len(refs),
        'feasible': not infeasible_reasons and all(
            ref in placements_by_ref for ref in forced_photo
        ),
        'warnings': warnings,
        'infeasible_reasons': infeasible_reasons,
        'search_calls': assignment_calls,
    }


def arrange_sampling_route(stations=None, photos=None, options=None, request=None,
                          spans=None, units=None, locked=None, **kwargs):
    """Forgiving keyword wrapper for callers/tests using domain synonyms."""
    if isinstance(stations, dict) and photos is None and units is None:
        payload = dict(stations)
        units = payload.pop('stations', payload.pop('units', None))
        photos = payload.pop('photos', payload.pop('spans', None))
        stations = units
        effective_request = payload
    else:
        effective_stations = units if units is not None else stations
        if effective_stations is None:
            raise ClientError('Sampling stations are required.')
        effective_photos = photos if photos is not None else spans
        if effective_photos is None:
            raise ClientError('Calibrated photo spans are required.')
        effective_request = dict(request or options or {})
        effective_request.update({key: value for key, value in kwargs.items() if value is not None})
        if locked is None:
            locked = effective_request.get('locked')
        return solve_route(effective_stations, effective_photos, effective_request, locked=locked)

    effective_request.update({key: value for key, value in kwargs.items() if value is not None})
    if locked is None:
        locked = effective_request.get('locked')
    return solve_route(stations, photos, effective_request, locked=locked)


# Domain-language aliases used by different layers/tests.
plan_route = arrange_sampling_route
arrange_route = arrange_sampling_route
build_route = arrange_sampling_route
optimize_route = arrange_sampling_route
assign_frames = arrange_sampling_route


# Additional domain-language aliases.
reflow_route = solve_route
replan_route_frames = solve_route
