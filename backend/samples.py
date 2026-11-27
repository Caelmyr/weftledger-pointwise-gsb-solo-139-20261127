from collections import Counter
import math

from PIL import Image, ImageDraw

from .atlas import crop_roll_range, source_spans
from .calibration import read_scale
from .db import (
    check_revision, get_calibration, get_photo, identifier, list_defects, log_event, now,
    pack, unpack,
)
from .routeplanner import arrange_sampling_route, feasible_start_range, solve_route
from .values import ClientError, bounded_integer, bounded_number, choice, quantize, required_text


def sample_options(roll, data):
    lower = bounded_number(data.get('start_mm', 0), 'First sampling position', 0, roll['length_mm'])
    upper = bounded_number(data.get('end_mm', roll['length_mm']), 'Last sampling position', lower, roll['length_mm'])
    if upper <= lower:
        raise ClientError('Use an increasing roll interval for the sampling route.')
    width = bounded_number(data.get('sample_mm', 12), 'Length of a sample', 0.5, upper - lower)
    regular = bounded_integer(data.get('stations', 6), 'Regular sampling stations', 1, 32)
    extra = bounded_integer(data.get('defect_checks', 3), 'Defect reinspection spots', 0, 24)
    margin = bounded_number(data.get('margin_mm', 0), 'Keep-away from photo frame ends', 0, width * 2)
    mode_raw = data.get('mode', data.get('prefer', 'coverage'))
    if mode_raw in ('center', 'distance', 'aim', 'nearest', 'position'):
        mode_raw = 'center'
    elif mode_raw in ('edge', 'margin'):
        mode_raw = 'coverage'
    policy = choice(mode_raw, 'Sampling strategy', ('coverage', 'center'))
    scope = choice(data.get('capture', 'overview'), 'Photo group', ('overview', 'all'))
    lane = required_text(data.get('lane'), 'Cross-roll lane', 55, optional=True)
    return {
        'start_mm': lower, 'end_mm': upper, 'sample_mm': width, 'stations': regular,
        'defect_checks': extra, 'margin_mm': margin, 'mode': policy, 'capture': scope, 'lane': lane or None,
    }


def station_units(roll, options, defects):
    lower, upper = options['start_mm'], options['end_mm']
    length = upper - lower
    stations = options['stations']
    width = length / stations
    units = []
    for index in range(stations):
        left = lower + index * width
        right = lower + (index + 1) * width
        units.append({
            'type': 'regular', 'interval': [left, right], 'aim_mm': (left + right) / 2,
            'defect': None, 'station': index + 1,
        })
    severity_rank = {'critical': 0, 'major': 1, 'minor': 2}
    ordered = sorted(defects, key=lambda row: (severity_rank[row['severity']], row['roll_start'], row['id']))
    for record in ordered:
        if not (record['roll_start'] < upper and record['roll_end'] > lower):
            continue
        center = (record['roll_start'] + record['roll_end']) / 2
        units.append({
            'type': 'defect', 'interval': [lower, upper], 'aim_mm': min(upper, max(lower, center)),
            'defect': {'id': record['id'], 'photo_id': record['photo_id'], 'label': record['label'],
                       'severity': record['severity'], 'span_mm': [record['roll_start'], record['roll_end']]},
            'station': len(units) + 1,
        })
        if len(units) >= stations + options['defect_checks']:
            break
    return units


def cut_frame(span, unit, options):
    margin = options['margin_mm']
    sample = options['sample_mm']
    lower_bound = max(unit['interval'][0], span['start_mm'] + margin)
    upper_bound = min(unit['interval'][1], span['end_mm'] - margin)
    if upper_bound - lower_bound < sample:
        return None
    aim = unit['aim_mm']
    ideal_start = aim - sample / 2
    start = min(max(lower_bound, ideal_start), upper_bound - sample)
    stop = start + sample
    center = (start + stop) / 2
    pixels = sorted(
        [(value - span['origin_mm']) / (span['direction'] * span['scale']) for value in (start, stop)]
    )
    edge = min(start - span['start_mm'], span['end_mm'] - stop)
    visible_defect = False
    if unit['defect']:
        defect = unit['defect']
        visible_defect = min(stop, defect['span_mm'][1]) > max(start, defect['span_mm'][0])
        if not visible_defect:
            return None
    if options['mode'] == 'coverage':
        selection = (
            span['id'] == (unit['defect'] or {}).get('photo_id'),
            edge, abs(center - aim) * -1, -span['scale'],
        )
    else:
        selection = (
            -abs(center - aim), span['id'] == (unit['defect'] or {}).get('photo_id'),
            -span['scale'], edge,
        )
    return selection, {
        'photo_id': span['id'], 'photo_label': span['label'], 'lane': span['lane'],
        'center_mm': quantize(center, 4),
        'span_mm': [quantize(start, 4), quantize(stop, 4)],
        'sensor_y': [quantize(pixels[0], 4), quantize(pixels[1], 4)],
        'direction': span['direction'], 'crop_height_px': quantize(pixels[1] - pixels[0], 2),
        'distance_from_aim': quantize(abs(center - aim), 4),
        'margin_to_photo_edge_mm': quantize(edge, 4),
        'includes_defect': visible_defect,
        'ruler_revision': span['calibration_revision'],
    }


def build_sample_plan(db, roll, request, units=None, locked=None):
    options = sample_options(roll, request)
    lane = request.get('lane', options['lane'])
    spans = source_spans(db, roll, lane)
    capture = request.get('capture_override') or options['capture']
    calibrated = [
        span for span in spans if span['start_mm'] is not None
        and (capture == 'all' or span['capture'] == capture)
    ]
    if units is None:
        defects = list_defects(db, roll['id'], 'confirmed') if options['defect_checks'] else []
        units = station_units(roll, options, defects)

    # Keep the original per-photo ranking for alternatives and backwards-compatible
    # response fields.  The global solver owns the single route choice.
    independent = {}
    for unit in units:
        paths = []
        for span in calibrated:
            available = cut_frame(span, unit, options)
            if available:
                paths.append(available)
        paths.sort(key=lambda row: (row[0], row[1]['photo_id']), reverse=True)
        independent[str(unit['station'])] = paths

    solver_request = dict(request)
    solver_request.update({
        'sample_mm': options['sample_mm'],
        'margin_mm': options['margin_mm'],
        'mode': options['mode'],
        'stations': options['stations'],
    })
    route = solve_route(units, calibrated, solver_request, locked=locked)

    results = []
    for row in route['stations']:
        number = row['station']
        paths = independent[str(number)]
        old_payloads = [path[1] for path in paths]
        chosen = row.get('chosen')
        if chosen:
            alternatives = [
                payload for payload in old_payloads
                if payload['photo_id'] != chosen['photo_id']
            ][:3]
            # A shifted frame on the chosen photo can still have useful alternates
            # from the old independent ranking if no other photo exists.
            if not alternatives:
                alternatives = old_payloads[1:4]
            row['result'] = 'ready'
        else:
            alternatives = old_payloads[:3]
            # Preserve the established result token; richer routing detail is
            # available on assignment_state/warnings.
            row['result'] = 'no calibrated photo fits'
            row['assignment_state'] = (
                'constraints prevented assignment' if paths else 'no calibrated photo fits'
            )
        endpoint = row['interval']
        if chosen:
            row['photo_id'] = chosen.get('photo_id')
            row['photo_label'] = chosen.get('photo_label')
            row['span_mm'] = chosen.get('span_mm')
        results.append({
            **row,
            'window': [quantize(endpoint[0]), quantize(endpoint[1])],
            'aim_mm': quantize(row['aim_mm']),
            'chosen': chosen,
            'alternatives': alternatives,
            'available_views': len(paths),
        })

    counts = Counter(group['type'] for group in results if group['chosen'] is not None)
    missed = [row['station'] for row in results if row['chosen'] is None]
    photo_counts = route.get('photo_counts', {})
    return {
        'settings': options,
        'stations': results,
        'assignments': results,
        'groups': route['groups'],
        'comparison_groups': route['groups'],
        'photo_counts': photo_counts,
        'max_per_photo': route['max_per_photo'],
        'unique_interval_required': route['unique_interval_required'],
        'warnings': route['warnings'],
        'infeasible_reasons': route.get('infeasible_reasons', []),
        'summary': {
            'regular_covered': counts['regular'],
            'defects_covered': counts['defect'],
            'uncovered': len(missed),
            'uncovered_stations': missed,
            'calibrated_photos': len(calibrated),
            'placed': route['placed_count'],
            'assigned': route['placed_count'],
            'ready': route['placed_count'],
            'total': route['total_count'],
            'full_route': route['full'],
            'photo_counts': photo_counts,
        },
    }


def sample_plan(db, roll, request):
    return build_sample_plan(db, roll, request)


def plan_sampling_route(db=None, roll=None, request=None, **kwargs):
    """Plan against SQLite/roll records, or act as a pure planner alias."""
    if hasattr(db, 'transaction') and isinstance(roll, dict):
        return sample_plan(db, roll, request or {})
    if roll is None and isinstance(db, dict) and ('stations' in db or 'units' in db):
        payload = dict(db)
        stations = payload.pop('stations', None)
        if stations is None:
            stations = payload.pop('units', None)
        photos = payload.pop('photos', None)
        if photos is None:
            photos = payload.pop('spans', None)
        return arrange_sampling_route(stations, photos, payload, **kwargs)
    return arrange_sampling_route(db, roll, request, **kwargs)


# Pure planner aliases are convenient for focused regression tests.
arrange_route = arrange_sampling_route
solve_sampling_route = solve_route


def plan_route(*args, **kwargs):
    """Support both ``plan_route(db, roll, request)`` and pure planner calls."""
    if len(args) >= 2 and hasattr(args[0], 'transaction') and isinstance(args[1], dict):
        request = args[2] if len(args) >= 3 else kwargs
        return plan_sampling_route(args[0], args[1], request)
    return arrange_sampling_route(*args, **kwargs)


sample_route = sample_plan
sampling_route_plan = sample_plan


def _route_row(db, route_id, roll_id):
    row = db.execute(
        'SELECT * FROM sampling_routes WHERE id=? AND roll_id=?', (route_id, roll_id)
    ).fetchone()
    if row is None:
        raise ClientError('Could not find this sampling route.', 404)
    return dict(row)


def get_sampling_route(db, route_id, roll_id):
    row = _route_row(db, route_id, roll_id)
    return serialize_route(db, row)


def latest_sampling_route(db, roll_id):
    row = db.execute(
        '''SELECT * FROM sampling_routes WHERE roll_id=? AND status='active'
           ORDER BY created DESC,id DESC LIMIT 1''',
        (roll_id,),
    ).fetchone()
    return serialize_route(db, dict(row)) if row else None


def list_sampling_routes(db, roll_id):
    rows = db.execute(
        '''SELECT * FROM sampling_routes WHERE roll_id=?
           ORDER BY created DESC,id DESC LIMIT 50''',
        (roll_id,),
    ).fetchall()
    return [serialize_route(db, dict(row), include_stations=False) for row in rows]


def serialize_route(db, row, include_stations=True):
    result = dict(row)
    result['request'] = unpack(row['request'])
    result['plan'] = unpack(row['plan'])
    result.setdefault('kind', 'sampling-route')
    if not include_stations:
        result.pop('plan', None)
        result['summary'] = unpack(row['plan']).get('summary')
        return result

    station_rows = db.execute(
        'SELECT * FROM sampling_stations WHERE route_id=? ORDER BY station_index,id',
        (row['id'],),
    ).fetchall()
    stored = [dict(item) for item in station_rows]
    by_ref = {item['station_ref']: item for item in stored}
    stations = []
    for planned in result['plan'].get('stations', []):
        ref = str(planned.get('ref') or planned.get('station'))
        item = by_ref.get(ref)
        if item:
            assignment = unpack(item['assignment'])
            planned = {**planned, **assignment}
            planned['station_row_id'] = item['id']
            planned['status'] = item['status']
            planned['approved'] = bool(item['approved'])
            planned['verified'] = bool(item['approved'])
            planned['group_id'] = item['group_key'] or planned.get('group_id')
            planned['comparison_group'] = planned['group_id']
            planned['revision'] = item['revision']
        stations.append(planned)
    result['stations'] = stations
    result['assignments'] = stations
    result['route_id'] = row['id']
    for station in stations:
        chosen = station.get('chosen') or {}
        if chosen.get('photo_id'):
            station.setdefault('photo_id', chosen['photo_id'])
            station.setdefault('photo_label', chosen.get('photo_label'))
            station.setdefault('span_mm', chosen.get('span_mm'))
    result['approved_stations'] = [
        item['station_ref'] for item in stored if item['approved']
    ]
    result['pending_stations'] = [
        item['station_ref'] for item in stored if not item['approved']
    ]
    result['groups'] = result['plan'].get('groups', [])
    result['summary'] = result['plan'].get('summary', {})
    result['warnings'] = result['plan'].get('warnings', [])
    result['changed'] = True
    result['feasible'] = True
    return result


def create_sampling_route(db, roll, request):
    label = required_text(request.get('label'), 'Sampling route label', 100, optional=True) \
        or f"Route {now()}"
    plan = request.get('plan') if isinstance(request.get('plan'), dict) else sample_plan(db, roll, request)
    route_id = identifier()
    timestamp = now()
    route_request = plan.get('settings', request)
    if isinstance(request, dict):
        route_request = {**request, '_settings': plan.get('settings')}
    db.execute(
        '''INSERT INTO sampling_routes(id,roll_id,label,status,request,plan,message,created,updated)
           VALUES(?,?,?,'active',?,?,?,?,?)''',
        (route_id, roll['id'], label, pack(route_request), pack(plan),
         request.get('message', ''), timestamp, timestamp),
    )
    for index, station in enumerate(plan.get('stations', []), 1):
        ref = str(station.get('ref') or station.get('station') or index)
        station_id = identifier()
        assignment = {
            key: station.get(key)
            for key in ('station', 'type', 'interval', 'aim_mm', 'defect', 'window',
                        'result', 'chosen', 'alternatives', 'available_views',
                        'group_id', 'comparison_group')
        }
        db.execute(
            '''INSERT INTO sampling_stations
               (id,route_id,roll_id,station_index,station_ref,group_key,status,approved,
                assignment,created,updated)
               VALUES(?,?,?,?,?,?,'pending',0,?,?,?)''',
            (station_id, route_id, roll['id'], index, ref, station.get('group_id'),
             pack(assignment), timestamp, timestamp),
        )
    log_event(db, roll['id'], route_id, 'sampling-route-adopted',
              {'placed': plan.get('summary', {}).get('placed'),
               'total': plan.get('summary', {}).get('total')})
    return get_sampling_route(db, route_id, roll['id'])


def resolve_station_row(db, route_id, station_id):
    value = str(station_id)
    row = db.execute(
        '''SELECT * FROM sampling_stations
           WHERE route_id=? AND (id=? OR station_ref=? OR CAST(station_index AS TEXT)=?)
           ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END LIMIT 1''',
        (route_id, value, value, value, value),
    ).fetchone()
    if row is None:
        raise ClientError('Could not find that station in the sampling route.', 404)
    return dict(row)


def _check_sampling_revisions(route_row, station_row, request):
    if request.get('route_revision') is not None:
        check_revision(route_row, {'revision': request['route_revision']})
    if request.get('station_revision') is not None:
        check_revision(station_row, {'revision': request['station_revision']})
    revision = request.get('revision')
    if revision is not None and request.get('route_revision') is None \
            and request.get('station_revision') is None:
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise ClientError('An existing record revision is required.')
        if revision not in (route_row['revision'], station_row['revision']):
            raise ClientError('The sampling route changed. Reload it and try again.', 409)


def set_station_approval(db, roll, route_id, station_id, request):
    route = _route_row(db, route_id, roll['id'])
    row = resolve_station_row(db, route_id, station_id)
    _check_sampling_revisions(route, row, request)
    approved = request.get('approved', request.get('verified'))
    if approved is None and request.get('status') is not None:
        approved = request.get('status') in ('approved', 'verified', True, 1)
    if approved is None:
        approved = True
    if isinstance(approved, str):
        approved = approved.lower() in ('1', 'true', 'yes', 'approved', 'verified')
    if not isinstance(approved, bool):
        raise ClientError('Station approval must be true or false.')
    timestamp = now()
    db.execute(
        '''UPDATE sampling_stations
           SET status=?,approved=?,revision=revision+1,updated=? WHERE id=?''',
        ('approved' if approved else 'pending', int(approved), timestamp, row['id']),
    )
    db.execute(
        'UPDATE sampling_routes SET revision=revision+1,updated=? WHERE id=?',
        (timestamp, route_id),
    )
    log_event(db, roll['id'], row['id'],
              'sampling-station-approved' if approved else 'sampling-station-reopened',
              {'route_id': route_id, 'station': row['station_ref']})
    return get_sampling_route(db, route_id, roll['id'])


def _locked_from_route(route, approved_only=True, include_refs=None, exclude_group=None):
    include_refs = None if include_refs is None else {str(item) for item in include_refs}
    locked = []
    for station in route.get('stations', []):
        ref = str(station.get('ref') or station.get('station'))
        if include_refs is not None and ref not in include_refs:
            continue
        is_approved = bool(station.get('approved'))
        # Approved frames are always authoritative.  In the local replan attempt
        # only unapproved members of the affected group are omitted so they can
        # move together.
        if exclude_group and station.get('group_id') == exclude_group and not is_approved:
            continue
        if approved_only and not is_approved:
            continue
        chosen = station.get('chosen')
        if not chosen or not chosen.get('span_mm'):
            continue
        locked.append({
            'station': ref,
            'photo_id': chosen['photo_id'],
            'span_mm': chosen['span_mm'],
            'approved': is_approved,
            'group_id': station.get('group_id'),
        })
    return locked


def replace_route_photo(db, roll, route_id, station_id, request):
    row = _route_row(db, route_id, roll['id'])
    target_row = resolve_station_row(db, route_id, station_id)
    _check_sampling_revisions(row, target_row, request)
    if target_row['approved']:
        raise ClientError('That station is approved. Reopen it before changing its photograph.', 409)

    photo_id = request.get('photo_id') or request.get('id') or request.get('photo') \
        or request.get('alternative_id')
    photo = get_photo(db, required_text(photo_id, 'Replacement photo ID', 40), roll['id'])
    calibration_row = get_calibration(db, photo['id'])
    if calibration_row is None:
        raise ClientError('Calibrate the replacement photograph before assigning a frame.', 409)
    if request.get('center_mm', request.get('at_mm', request.get('roll_mm'))) is None:
        coordinate = request.get('coordinate') or request.get('point')
        y_value = request.get('sensor_y', request.get('y'))
        if y_value is None and isinstance(coordinate, (list, tuple)) and len(coordinate) == 2:
            y_value = coordinate[1]
        elif y_value is None and isinstance(coordinate, dict):
            y_value = coordinate.get('y') or coordinate.get('sensor_y')
        if y_value is not None:
            try:
                y_value = float(y_value)
            except (TypeError, ValueError):
                raise ClientError('Replacement coordinate Y must be numeric.') from None
            scale = read_scale(calibration_row, required=True)
            request['center_mm'] = (
                photo['origin_mm'] + photo['direction'] * y_value * scale.y_mm
            )

    route = serialize_route(db, row)
    target_ref = target_row['station_ref']
    target_state = next(item for item in route['stations']
                        if str(item.get('ref') or item.get('station')) == target_ref)
    group_id = target_row['group_key'] or target_state.get('group_id')
    previous_ready = sum(1 for item in route['stations'] if item.get('chosen'))
    units = route['plan'].get('stations', [])
    base_request = dict(route['request'])
    base_request.pop('locked', None)
    base_request.pop('plan', None)
    base_request.update({
        'capture_override': 'all',
        'photo_id': photo['id'],
        'station': target_ref,
        'forced_photo': {target_ref: photo['id']},
    })

    # First preserve every frame outside the affected comparison group.  This
    # makes the common one-/two-photo swap deterministic and avoids needless
    # movement of stations the user has not touched.
    local_locked = _locked_from_route(route, approved_only=False, exclude_group=group_id)
    approved_locked = _locked_from_route(route, approved_only=True)

    # A caller using the coordinate result from Find original photos may pin the
    # replacement frame centre/start.  It is not approval, but gives the reflow
    # solver an exact unlocked anchor around which group members can move.
    pin_span = None
    sample_mm = float(route['plan'].get('settings', {}).get('sample_mm', 12))
    margin_mm = float(route['plan'].get('settings', {}).get('margin_mm', 0))
    explicit_span = request.get('span_mm')
    if isinstance(explicit_span, list) and len(explicit_span) == 2:
        try:
            pin_span = [float(explicit_span[0]), float(explicit_span[1])]
        except (TypeError, ValueError):
            raise ClientError('Replacement span must contain two millimetre coordinates.') from None
    elif request.get('start_mm') is not None:
        start = bounded_number(request.get('start_mm'), 'Replacement frame start',
                               -1_000_000, roll['length_mm'] * 2)
        pin_span = [start, start + sample_mm]
    elif request.get('center_mm', request.get('at_mm', request.get('roll_mm'))) is not None:
        center = bounded_number(
            request.get('center_mm', request.get('at_mm', request.get('roll_mm'))),
            'Replacement frame centre', 0, roll['length_mm'],
        )
        pin_span = [center - sample_mm / 2, center + sample_mm / 2]

    pin = None
    local_pin_conflict = False
    if pin_span is not None:
        if abs((pin_span[1] - pin_span[0]) - sample_mm) > 1e-6:
            raise ClientError('Pinned replacement span must use the route sample length.')
        replacement_spans = source_spans(db, roll, route['plan'].get('settings', {}).get('lane'))
        replacement_span = next((item for item in replacement_spans if item['id'] == photo['id']), None)
        if replacement_span is None or replacement_span.get('start_mm') is None:
            raise ClientError('The replacement photograph is not calibrated for this route lane.', 409)
        bounds = feasible_start_range(replacement_span, target_state, sample_mm, margin_mm)
        pin_start = pin_span[0]
        if bounds is None or not bounds[0] - 1e-7 <= pin_start <= bounds[1] + 1e-7:
            raise ClientError('That coordinate does not leave a valid sample frame in the station window.', 409)
        for locked in approved_locked:
            if min(pin_span[1], locked['span_mm'][1]) > max(pin_span[0], locked['span_mm'][0]) + 1e-7:
                raise ClientError('The selected shot repeats an approved physical interval.', 409)
        for locked in local_locked:
            if min(pin_span[1], locked['span_mm'][1]) > max(pin_span[0], locked['span_mm'][0]) + 1e-7:
                local_pin_conflict = True
                break
        pin = {
            'station': target_ref, 'photo_id': photo['id'], 'span_mm': pin_span,
            'approved': False, 'pinned': True, 'group_id': group_id,
        }
        approved_locked.append(pin)
        if not local_pin_conflict:
            local_locked.append(pin)

    attempts = []
    if not local_pin_conflict:
        local_plan = build_sample_plan(db, roll, base_request, units=units, locked=local_locked)
        attempts.append(('local', local_plan))

    global_plan = build_sample_plan(db, roll, base_request, units=units, locked=approved_locked)
    attempts.append(('global', global_plan))

    chosen_plan = None
    scope = None
    for name, candidate in attempts:
        target = next((item for item in candidate['stations']
                       if str(item.get('ref') or item.get('station')) == target_ref), None)
        if (target and target.get('chosen') and candidate['summary']['placed'] >= previous_ready
                and not candidate.get('infeasible_reasons')):
            chosen_plan = candidate
            scope = name
            break

    if chosen_plan is None:
        reasons = []
        for _, candidate in attempts:
            reasons.extend(candidate.get('warnings', []))
        reason = request.get('failure_message') or (
            'The replacement cannot be arranged while keeping approved stations and avoiding '
            'repeated physical intervals. The original route was retained.'
        )
        if reasons:
            reason += ' ' + ' '.join(dict.fromkeys(reasons))
        error = ClientError(reason, 409)
        error.route = route
        error.response_payload = {
            'error': reason, 'reason': reason, 'feasible': False, 'changed': False,
            'route': route,
        }
        raise error

    timestamp = now()
    message = f'Replaced station {target_ref} photo and reflowed unapproved frames ({scope} scope).'
    db.execute(
        '''UPDATE sampling_routes
           SET request=?,plan=?,message=?,revision=revision+1,updated=? WHERE id=?''',
        (pack(base_request), pack(chosen_plan), message, timestamp, route_id),
    )
    existing = {
        item['station_ref']: dict(item)
        for item in db.execute('SELECT * FROM sampling_stations WHERE route_id=?', (route_id,)).fetchall()
    }
    for index, station in enumerate(chosen_plan['stations'], 1):
        ref = str(station.get('ref') or station.get('station') or index)
        old = existing.get(ref)
        if old and old['approved']:
            # Approved geometry was passed in as locked and must remain byte-for-byte
            # represented by the existing station row.
            continue
        assignment = {
            key: station.get(key)
            for key in ('station', 'type', 'interval', 'aim_mm', 'defect', 'window',
                        'result', 'chosen', 'alternatives', 'available_views',
                        'group_id', 'comparison_group')
        }
        if old:
            db.execute(
                '''UPDATE sampling_stations
                   SET station_index=?,group_key=?,assignment=?,revision=revision+1,updated=?
                   WHERE id=?''',
                (index, station.get('group_id'), pack(assignment), timestamp, old['id']),
            )
        else:
            db.execute(
                '''INSERT INTO sampling_stations
                   (id,route_id,roll_id,station_index,station_ref,group_key,status,approved,
                    assignment,created,updated)
                   VALUES(?,?,?,?,?,?,'pending',0,?,?,?)''',
                (identifier(), route_id, roll['id'], index, ref, station.get('group_id'),
                 pack(assignment), timestamp, timestamp),
            )
    log_event(db, roll['id'], route_id, 'sampling-route-replanned',
              {'station': target_ref, 'photo_id': photo['id'], 'scope': scope})
    result = get_sampling_route(db, route_id, roll['id'])
    result.update({'changed': True, 'feasible': True, 'reflow_scope': scope, 'message': message})
    return result


def sample_preview(store, db, roll, request):
    route = sample_plan(db, roll, request)
    stations = {row['station']: row for row in route['stations']}
    page_number = bounded_integer(request.get('page', 1), 'Sampling card page', 1, math.ceil(len(stations) / 12))
    selected = list(stations.values())[(page_number - 1) * 12:page_number * 12]
    paper = Image.new('RGB', (1120, 122 + 325 * math.ceil(len(selected) / 3)), '#eff0e8')
    draw = ImageDraw.Draw(paper)
    draw.rectangle([0, 0, 1120, 90], fill='#15372d')
    draw.text((24, 24), f'{roll["code"]} / Photo sampling route / {page_number}', fill='#f0f2df')
    first, last = route['settings']['start_mm'], route['settings']['end_mm']
    draw.text((24, 51), f'{first:g}–{last:g} mm · {route["settings"]["sample_mm"]:g} mm per station', fill='#d6e4d8')
    for index, stop in enumerate(selected):
        x, y = 18 + index % 3 * 367, 109 + (index // 3) * 325
        draw.rectangle([x, y, x + 340, y + 305], fill='#ffffff', outline='#c3cec1')
        draw.text((x + 12, y + 11), f'{stop["station"]:02d} {stop["type"].capitalize()} · target {stop["aim_mm"]:g} mm',
                  fill='#15372d')
        chosen = stop['chosen']
        if chosen is None:
            draw.text((x + 43, y + 131), 'No calibrated view fits this station', fill='#8a5238')
            continue
        photo = get_photo(db, chosen['photo_id'], roll['id'])
        ruler = get_calibration(db, photo['id'])
        scale = read_scale(ruler, required=True)
        actual = {
            'origin_mm': photo['origin_mm'], 'direction': photo['direction'], 'scale': scale.y_mm,
        }
        tile = crop_roll_range(store, photo, actual, *chosen['span_mm'], 'all')
        tile.thumbnail((315, 215), Image.Resampling.LANCZOS)
        paper.paste(tile, (x + (340 - tile.width) // 2, y + 66 + (215 - tile.height) // 2))
        draw.text((x + 12, y + 35), chosen['photo_label'][:47], fill='#3a6357')
        start, end = chosen['span_mm']
        draw.text((x + 12, y + 282), f'{start:g}–{end:g} mm · {chosen["crop_height_px"]:g} source px', fill='#15372d')
    return paper

# Stateful workflow aliases, defined after their implementations.
create_route = create_sampling_route
adopt_sampling_route = create_sampling_route
approve_sampling_station = set_station_approval
approve_station = set_station_approval
replace_station_photo = replace_route_photo
replan_station_photo = replace_route_photo
replan_route_photo = replace_route_photo
