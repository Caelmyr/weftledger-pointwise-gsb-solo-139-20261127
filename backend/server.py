from functools import wraps
from io import BytesIO
import os
from pathlib import Path
import sqlite3

from flask import Flask, Response, jsonify, request, send_file
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from .atlas import atlas_point, contact_strip, roll_atlas
from .bow import bow_reading_at, bow_review
from .calibration import physical_points, save_calibration
from .comparison import abrasion_check, swatch_shrink
from .cutroom import create_ticket, issue_sheet, propose_cuts, revise_ticket, stock_summary, transition_ticket
from .cutproof import calculate_witness, cut_image, cut_read_at
from .db import (
    Database, add_roll, delete_measurement, get_calibration, get_defect, get_measurement,
    get_photo, get_proof, get_roll, history_since, list_defects, list_measurements,
    list_photos, list_proofs, list_tickets, roll_listing, set_roll_archived, update_roll,
    save_measurement,
)
from .defects import anomaly_scan, defect_crop, defect_state, nearby_defects, register_defect
from .edges import usable_width
from .illumination import inspection_light, lighting_preview
from .loupe import loupe_image, photo_point
from .media import (
    MAX_BYTES, add_photo, asset_path, decode_image, delete_photo, edit_photo, image_bytes,
)
from .overlay import analysis_csv, annotated_figure
from .pattern import print_compare, print_repeat
from .profile import construct_profile, lookup_profile
from .proof import create_proof, pdf_content, proof_index, render_page, section_counts
from .quality import quality_csv, quality_report
from .rectification import rectify_image, rectify_point, swatch_perspective
from .registration import placement_image, registration, source_points
from .samples import (
    create_sampling_route, get_sampling_route, latest_sampling_route, list_sampling_routes,
    replace_route_photo, sample_plan, sample_preview, set_station_approval,
)
from .shade import group_shades, shade_review
from .splice import splice_check
from .surface import surface_map, surface_scan
from .values import ClientError, bounded_integer, bounded_number, mapping, required_text
from .weave import skew_map, weave_density

ROOT = Path(__file__).resolve().parent.parent


TOOLS = {
    'density': ('Weave density', False, lambda ctx: weave_density(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'skew': ('Skew map', False, lambda ctx: skew_map(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'width': ('Usable width', False, lambda ctx: usable_width(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'splice': ('Splice gap', False, lambda ctx: splice_check(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'anomaly': ('Contrast defects', False, lambda ctx: anomaly_scan(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'pattern': ('Print repeat', False, lambda ctx: print_repeat(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'trace': ('Point trace', False, lambda ctx: physical_points(ctx.photo, ctx.request, ctx.scale)),
    'shade': ('Shade comparison', 'optional', lambda ctx: shade_review(ctx.store, ctx.photo, ctx.other, ctx.request)),
    'shade-groups': ('Shade groups', 'optional', lambda ctx: group_shades(ctx.store, ctx.photo, ctx.other, ctx.request)),
    'registration': ('Align photos', True, lambda ctx: registration(
        ctx.store, ctx.photo, ctx.other, ctx.request, ctx.scale, ctx.other_scale
    )),
    'abrasion': ('Wear comparison', True, lambda ctx: abrasion_check(
        ctx.store, ctx.photo, ctx.other, ctx.request, ctx.scale
    )),
    'shrink': ('Swatch shrinkage', True, lambda ctx: swatch_shrink(
        ctx.photo, ctx.other, ctx.request, ctx.scale, ctx.other_scale
    )),
    'surface': ('Surface fibres', False, lambda ctx: surface_scan(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'bow': ('Weft bow', False, lambda ctx: bow_review(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'lighting': ('Lighting check', False, lambda ctx: inspection_light(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'rectify': ('Rectify swatch', False, lambda ctx: swatch_perspective(ctx.photo, ctx.request, ctx.scale)),
    'profile': ('Image profile', False, lambda ctx: construct_profile(ctx.store, ctx.photo, ctx.request, ctx.scale)),
    'motif-match': ('Find print motif', True, lambda ctx: print_compare(ctx.store, ctx.photo, ctx.other, ctx.request)),
}


class Inspection:
    def __init__(self, store, db, roll, kind, data):
        if kind not in TOOLS:
            raise ClientError('Choose an available inspection tool.', 404)
        self.store = store
        self.roll = roll
        self.kind = kind
        self.request = data
        self.photo = get_photo(db, required_text(data.get('photo_id'), 'Photograph ID', 40), roll['id'])
        second = data.get('other_id') if TOOLS[kind][1] else None
        self.other = get_photo(db, required_text(second, 'Second photo ID', 40), roll['id']) if second else None
        if self.other and self.photo['id'] == self.other['id']:
            raise ClientError('Select two different photos for a paired inspection.')
        if TOOLS[kind][1] is True and self.other is None:
            raise ClientError('Choose the second photo for this inspection.')
        self.scale = get_calibration(db, self.photo['id'])
        self.other_scale = get_calibration(db, self.other['id']) if self.other else None

    def calculate(self):
        result = TOOLS[self.kind][2](self)
        result['kind'] = self.kind
        result['source'] = [{
            'photo_id': self.photo['id'],
            'label': self.photo['label'],
            'asset': self.photo['content_hash'],
            'revision': self.photo['revision'],
            'ruler_revision': self.scale['revision'] if self.scale else None,
        }]
        if self.other:
            result['source'].append({
                'photo_id': self.other['id'],
                'label': self.other['label'],
                'asset': self.other['content_hash'],
                'revision': self.other['revision'],
                'ruler_revision': self.other_scale['revision'] if self.other_scale else None,
            })
        return result

    def require_unchanged(self, db):
        for photo, calibration in [(self.photo, self.scale), (self.other, self.other_scale)]:
            if not photo:
                continue
            current = get_photo(db, photo['id'], self.roll['id'])
            if current['revision'] != photo['revision']:
                raise ClientError('The source photo changed. Preview the reading again.', 409)
            ruler = get_calibration(db, photo['id'])
            current_revision = ruler['revision'] if ruler else None
            previous_revision = calibration['revision'] if calibration else None
            if current_revision != previous_revision:
                raise ClientError('The ruler changed. Preview the reading again.', 409)


def read_object():
    data = request.get_json(silent=True)
    if data is None and not request.data:
        return {}
    return mapping(data, 'JSON request')


def app_data_root():
    return os.getenv('WEFTLEDGER_DATA') or str(ROOT / '.weftledger')


def transaction_endpoint(store, write=False):
    def decorate(function):
        @wraps(function)
        def handler(*args, **kwargs):
            with store.transaction(write) as db:
                return function(db, *args, **kwargs)
        return handler
    return decorate


def download_bytes(contents, mimetype, label, inline=False):
    filename = ''.join(c if c.isascii() and (c.isalnum() or c in '-_.') else '-' for c in label)[:90]
    if not filename:
        filename = 'weftledger-export'
    return send_file(contents, mimetype=mimetype, as_attachment=not inline, download_name=filename)


def csv_response(value, name):
    return download_bytes(BytesIO(('\ufeff' + value).encode()), 'text/csv; charset=utf-8', name)


def register_errors(app):
    @app.errorhandler(ClientError)
    def client_error(error):
        payload = getattr(error, 'response_payload', None) or {'error': str(error)}
        return jsonify(payload), error.status

    @app.errorhandler(BadRequest)
    def malformed_request(_error):
        return jsonify({'error': 'Send a valid form or JSON request.'}), 400

    @app.errorhandler(415)
    def unsupported_body(_error):
        return jsonify({'error': 'Select an image file or send a JSON request.'}), 415

    @app.errorhandler(RequestEntityTooLarge)
    def over_limit(_error):
        return jsonify({'error': 'This upload is larger than 18 MiB.'}), 413

    @app.errorhandler(sqlite3.OperationalError)
    def unavailable(error):
        if 'locked' in str(error).lower():
            return jsonify({'error': 'The roll is busy. Retry after the other update completes.'}), 503
        app.logger.exception('Database query failed')
        return jsonify({'error': 'Could not access inspection data.'}), 500

    @app.after_request
    def prevent_mime_guessing(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers.setdefault('Cache-Control', 'no-store')
        return response


def catalog_routes(app, store):
    @app.get('/api/rolls')
    @transaction_endpoint(store)
    def list_rolls(db):
        return jsonify(roll_listing(db, request.args.get('q', ''), request.args.get('archived') == '1'))

    @app.post('/api/rolls')
    @transaction_endpoint(store, write=True)
    def roll_create(db):
        return jsonify(add_roll(db, read_object())), 201

    @app.get('/api/rolls/<roll_id>')
    @transaction_endpoint(store)
    def roll_info(db, roll_id):
        return jsonify(get_roll(db, roll_id))

    @app.put('/api/rolls/<roll_id>')
    @transaction_endpoint(store, write=True)
    def roll_edit(db, roll_id):
        return jsonify(update_roll(db, roll_id, read_object()))

    @app.post('/api/rolls/<roll_id>/archive')
    @transaction_endpoint(store, write=True)
    def roll_archive(db, roll_id):
        return jsonify(set_roll_archived(db, roll_id, read_object()))

    @app.get('/api/rolls/<roll_id>/activity')
    @transaction_endpoint(store)
    def roll_events(db, roll_id):
        get_roll(db, roll_id)
        raw = request.args.get('after')
        cursor = bounded_integer(raw, 'Event sequence', 0, 2 ** 53 - 1) if raw is not None else None
        return jsonify(history_since(db, roll_id, cursor))

    @app.get('/api/rolls/<roll_id>/dashboard')
    @transaction_endpoint(store)
    def roll_dashboard(db, roll_id):
        roll = get_roll(db, roll_id)
        return jsonify({
            'roll': roll,
            'photos': list_photos(db, roll_id),
            'measurements': list_measurements(db, roll_id),
            'defects': list_defects(db, roll_id),
            'tickets': list_tickets(db, roll_id),
            'proofs': list_proofs(db, roll_id),
        })


def photo_routes(app, store):
    @app.get('/api/rolls/<roll_id>/photos')
    @transaction_endpoint(store)
    def roll_photos(db, roll_id):
        get_roll(db, roll_id)
        return jsonify(list_photos(db, roll_id))

    @app.post('/api/rolls/<roll_id>/photos')
    def photo_upload(roll_id):
        uploaded = request.files.get('image')
        if uploaded is None:
            raise ClientError('Choose a photo file to upload.')
        photo = decode_image(uploaded.stream)
        with store.transaction(write=True) as db:
            roll = get_roll(db, roll_id, editable=True)
            result = add_photo(db, store, roll, request.form, photo, uploaded.filename)
        return jsonify(result), 201

    @app.get('/api/photos/<photo_id>')
    @transaction_endpoint(store)
    def photo_info(db, photo_id):
        photo = get_photo(db, photo_id)
        return jsonify({'photo': photo, 'calibration': get_calibration(db, photo_id)})

    @app.put('/api/rolls/<roll_id>/photos/<photo_id>')
    @transaction_endpoint(store, write=True)
    def photo_edit(db, roll_id, photo_id):
        roll = get_roll(db, roll_id, editable=True)
        return jsonify(edit_photo(db, roll, photo_id, read_object()))

    @app.delete('/api/rolls/<roll_id>/photos/<photo_id>')
    @transaction_endpoint(store, write=True)
    def photo_delete(db, roll_id, photo_id):
        roll = get_roll(db, roll_id, editable=True)
        delete_photo(db, roll, photo_id, read_object())
        return Response(status=204)

    @app.get('/api/photos/<photo_id>/image')
    @transaction_endpoint(store)
    def photo_image(db, photo_id):
        photo = get_photo(db, photo_id)
        thumb = request.args.get('preview') == '1'
        stored = asset_path(store, photo['content_hash'], thumb)
        if not stored.exists():
            raise ClientError('The photo file is missing.', 410)
        response = send_file(stored, mimetype='image/jpeg' if thumb else 'image/png', conditional=True, max_age=86400)
        response.headers['Cache-Control'] = 'private, max-age=86400, immutable'
        return response

    @app.post('/api/photos/<photo_id>/point')
    @transaction_endpoint(store)
    def source_pixel(db, photo_id):
        source = get_photo(db, photo_id)
        scale = get_calibration(db, photo_id)
        return jsonify(photo_point(store, source, scale, read_object()))

    @app.get('/api/photos/<photo_id>/loupe.png')
    @transaction_endpoint(store)
    def source_loupe(db, photo_id):
        source = get_photo(db, photo_id)
        picture = loupe_image(store, source, request.args)
        return download_bytes(image_bytes(picture), 'image/png', 'source-loupe.png', inline=True)

    @app.put('/api/photos/<photo_id>/calibration')
    @transaction_endpoint(store, write=True)
    def set_scale(db, photo_id):
        photo = get_photo(db, photo_id)
        get_roll(db, photo['roll_id'], editable=True)
        return jsonify(save_calibration(db, photo, read_object()))


def inspection_routes(app, store):
    @app.get('/api/tools')
    def tools():
        return jsonify([
            {'kind': kind, 'label': label, 'pair': paired}
            for kind, (label, paired, _) in TOOLS.items()
        ])

    @app.post('/api/rolls/<roll_id>/analyze/<kind>')
    def preview_measurement(roll_id, kind):
        data = read_object()
        with store.transaction() as db:
            roll = get_roll(db, roll_id)
            ctx = Inspection(store, db, roll, kind, data)
        return jsonify(ctx.calculate())

    @app.post('/api/rolls/<roll_id>/measurements/<kind>')
    def create_measurement(roll_id, kind):
        data = read_object()
        with store.transaction() as db:
            roll = get_roll(db, roll_id, editable=True)
            ctx = Inspection(store, db, roll, kind, data)
        result = ctx.calculate()
        with store.transaction(write=True) as db:
            get_roll(db, roll_id, editable=True)
            ctx.require_unchanged(db)
            stored = save_measurement(db, roll, ctx.photo, ctx.other, kind, data, result)
        return jsonify(stored), 201

    @app.get('/api/rolls/<roll_id>/measurements')
    @transaction_endpoint(store)
    def measurements(db, roll_id):
        get_roll(db, roll_id)
        return jsonify(list_measurements(db, roll_id, request.args.get('kind'), request.args.get('photo')))

    @app.get('/api/rolls/<roll_id>/measurement/<entry_id>')
    @transaction_endpoint(store)
    def measurement(db, roll_id, entry_id):
        return jsonify(get_measurement(db, entry_id, roll_id))

    @app.delete('/api/rolls/<roll_id>/measurement/<entry_id>')
    @transaction_endpoint(store, write=True)
    def remove_measurement(db, roll_id, entry_id):
        get_roll(db, roll_id, editable=True)
        delete_measurement(db, roll_id, entry_id, read_object())
        return Response(status=204)

    @app.get('/api/rolls/<roll_id>/measurement/<entry_id>/export.csv')
    @transaction_endpoint(store)
    def export_settled_reading(db, roll_id, entry_id):
        entry = get_measurement(db, entry_id, roll_id)
        return csv_response(analysis_csv(entry), f'{entry["label"]}.csv')

    @app.get('/api/rolls/<roll_id>/measurement/<entry_id>/figure.png')
    @transaction_endpoint(store)
    def annotated_reading(db, roll_id, entry_id):
        entry = get_measurement(db, entry_id, roll_id)
        photo = get_photo(db, entry['photo_id'], roll_id)
        result = annotated_figure(
            store, photo, entry, request.args.get('crop', 'sample'), request.args.get('labels', '1'),
            request.args.get('max_size', 1400),
        )
        return download_bytes(image_bytes(result), 'image/png', 'inspection-figure.png', inline=True)

    @app.get('/api/rolls/<roll_id>/measurement/<entry_id>/map.png')
    @transaction_endpoint(store)
    def measurement_map(db, roll_id, entry_id):
        entry = get_measurement(db, entry_id, roll_id)
        photo = get_photo(db, entry['photo_id'], roll_id)
        if entry['kind'] == 'surface':
            picture = image_bytes(surface_map(store, photo, entry['result'], request.args.get('style', 'count')))
        elif entry['kind'] == 'lighting':
            picture = image_bytes(lighting_preview(store, photo, entry['result']))
        elif entry['kind'] == 'rectify':
            picture = rectify_image(store, photo, entry['result'], request.args.get('sampler', 'linear'),
                                    request.args.get('grid', '0'))
        else:
            raise ClientError('This reading has no specialized map.', 404)
        return download_bytes(picture, 'image/png', 'inspection-map.png', inline=True)

    @app.post('/api/rolls/<roll_id>/measurement/<entry_id>/lookup')
    @transaction_endpoint(store)
    def reading_lookup(db, roll_id, entry_id):
        entry = get_measurement(db, entry_id, roll_id)
        photo = get_photo(db, entry['photo_id'], roll_id)
        data = read_object()
        if entry['kind'] == 'rectify':
            value = rectify_point(store, photo, entry['result'], data)
        elif entry['kind'] == 'bow':
            value = bow_reading_at(photo, data, entry['result'])
        elif entry['kind'] == 'profile':
            value = lookup_profile(store, photo, entry['result'], data)
        else:
            raise ClientError('This reading has no point lookup.', 404)
        return jsonify(value)

    @app.get('/api/rolls/<roll_id>/registration/<entry_id>/preview')
    @transaction_endpoint(store)
    def aligned_image(db, roll_id, entry_id):
        entry = get_measurement(db, entry_id, roll_id, 'registration')
        photos = [get_photo(db, value, roll_id) for value in [entry['photo_id'], entry['other_id']]]
        rendered = placement_image(store, photos, entry['result'], request.args.get('mode', 'overlap'))
        return download_bytes(image_bytes(rendered), 'image/png', 'registered-view.png', inline=True)

    @app.post('/api/rolls/<roll_id>/registration/<entry_id>/point')
    @transaction_endpoint(store)
    def alignment_point(db, roll_id, entry_id):
        entry = get_measurement(db, entry_id, roll_id, 'registration')
        photos = [get_photo(db, value, roll_id) for value in [entry['photo_id'], entry['other_id']]]
        return jsonify(source_points(store, photos, entry['result'], read_object().get('point')))


def defect_routes(app, store):
    @app.get('/api/rolls/<roll_id>/defects')
    @transaction_endpoint(store)
    def defects(db, roll_id):
        get_roll(db, roll_id)
        return jsonify(list_defects(db, roll_id, request.args.get('state')))

    @app.post('/api/rolls/<roll_id>/defects')
    @transaction_endpoint(store, write=True)
    def defect_create(db, roll_id):
        roll = get_roll(db, roll_id, editable=True)
        data = read_object()
        photo = get_photo(db, required_text(data.get('photo_id'), 'Defect photo ID', 40), roll_id)
        result = register_defect(db, roll, photo, data, get_calibration(db, photo['id']))
        return jsonify(result), 201

    @app.put('/api/rolls/<roll_id>/defects/<defect_id>')
    @transaction_endpoint(store, write=True)
    def defect_review(db, roll_id, defect_id):
        roll = get_roll(db, roll_id, editable=True)
        return jsonify(defect_state(db, roll, defect_id, read_object()))

    @app.get('/api/rolls/<roll_id>/defects/<defect_id>/image')
    @transaction_endpoint(store)
    def defect_image(db, roll_id, defect_id):
        defect = get_defect(db, defect_id, roll_id)
        photo = get_photo(db, defect['photo_id'], roll_id)
        picture = defect_crop(store, photo, defect)
        return download_bytes(image_bytes(picture), 'image/png', 'defect-crop.png', inline=True)

    @app.post('/api/rolls/<roll_id>/nearby-defects')
    @transaction_endpoint(store)
    def local_defects(db, roll_id):
        roll = get_roll(db, roll_id)
        data = read_object()
        photo = get_photo(db, required_text(data.get('photo_id'), 'Photograph ID', 40), roll_id)
        return jsonify(nearby_defects(db, roll, photo, data, get_calibration(db, photo['id'])))


def stock_routes(app, store):
    @app.get('/api/rolls/<roll_id>/stock')
    @transaction_endpoint(store)
    def stock_status(db, roll_id):
        return jsonify(stock_summary(db, get_roll(db, roll_id)))

    @app.post('/api/rolls/<roll_id>/cuts/suggest')
    @transaction_endpoint(store)
    def cut_suggest(db, roll_id):
        return jsonify(propose_cuts(db, get_roll(db, roll_id), read_object()))

    @app.post('/api/rolls/<roll_id>/cuts')
    @transaction_endpoint(store, write=True)
    def cut_create(db, roll_id):
        return jsonify(create_ticket(db, get_roll(db, roll_id, editable=True), read_object())), 201

    @app.put('/api/rolls/<roll_id>/cuts/<cut_id>')
    @transaction_endpoint(store, write=True)
    def cut_edit(db, roll_id, cut_id):
        roll = get_roll(db, roll_id, editable=True)
        return jsonify(revise_ticket(db, roll, cut_id, read_object()))

    @app.post('/api/rolls/<roll_id>/cuts/<cut_id>/action')
    @transaction_endpoint(store, write=True)
    def cut_action(db, roll_id, cut_id):
        roll = get_roll(db, roll_id, editable=True)
        return jsonify(transition_ticket(db, roll, cut_id, read_object()))

    @app.get('/api/rolls/<roll_id>/cuts/<cut_id>/witness')
    @transaction_endpoint(store)
    def cut_witness(db, roll_id, cut_id):
        return jsonify(calculate_witness(db, get_roll(db, roll_id), cut_id))

    @app.get('/api/rolls/<roll_id>/cuts/<cut_id>/witness.png')
    @transaction_endpoint(store)
    def cut_witness_image(db, roll_id, cut_id):
        roll = get_roll(db, roll_id)
        picture = cut_image(store, db, roll, cut_id, request.args.get('view', 'all'))
        return download_bytes(image_bytes(picture), 'image/png', 'cut-witness.png', inline=True)

    @app.post('/api/rolls/<roll_id>/cuts/<cut_id>/point')
    @transaction_endpoint(store)
    def cut_witness_point(db, roll_id, cut_id):
        roll = get_roll(db, roll_id)
        return jsonify(cut_read_at(store, db, roll, cut_id, read_object()))

    @app.get('/api/rolls/<roll_id>/cuts/issued.csv')
    @transaction_endpoint(store)
    def export_cuts(db, roll_id):
        roll = get_roll(db, roll_id)
        return csv_response(issue_sheet(db, roll), f'{roll["code"]}-issued-cuts.csv')


def evidence_routes(app, store):
    @app.post('/api/rolls/<roll_id>/sampling')
    @transaction_endpoint(store)
    def inspect_sampling(db, roll_id):
        return jsonify(sample_plan(db, get_roll(db, roll_id), read_object()))

    @app.post('/api/rolls/<roll_id>/sampling/plan')
    @app.post('/api/rolls/<roll_id>/sampling/preview')
    @app.post('/api/rolls/<roll_id>/sampling/route/plan')
    @app.post('/api/rolls/<roll_id>/sampling/route/preview')
    @app.post('/api/rolls/<roll_id>/sampling/routes/plan')
    @transaction_endpoint(store)
    def inspect_sampling_plan(db, roll_id):
        return jsonify(sample_plan(db, get_roll(db, roll_id), read_object()))

    @app.get('/api/rolls/<roll_id>/sampling/route')
    @transaction_endpoint(store)
    def active_sampling_route(db, roll_id):
        get_roll(db, roll_id)
        route = latest_sampling_route(db, roll_id)
        return jsonify(route or {'route': None, 'stations': []})

    @app.post('/api/rolls/<roll_id>/sampling/route')
    @app.post('/api/rolls/<roll_id>/sampling/route/adopt')
    @transaction_endpoint(store, write=True)
    def adopt_sampling_route_singular(db, roll_id):
        roll = get_roll(db, roll_id, editable=True)
        route = create_sampling_route(db, roll, read_object())
        return jsonify(route), 201

    @app.post('/api/rolls/<roll_id>/sampling/adopt')
    @transaction_endpoint(store, write=True)
    def adopt_sampling_route_alias(db, roll_id):
        roll = get_roll(db, roll_id, editable=True)
        route = create_sampling_route(db, roll, read_object())
        return jsonify(route), 201

    @app.get('/api/rolls/<roll_id>/sampling/routes')
    @app.get('/api/rolls/<roll_id>/sampling/plans')
    @transaction_endpoint(store)
    def sampling_routes(db, roll_id):
        get_roll(db, roll_id)
        return jsonify(list_sampling_routes(db, roll_id))

    @app.post('/api/rolls/<roll_id>/sampling/routes')
    @app.post('/api/rolls/<roll_id>/sampling/plans')
    @transaction_endpoint(store, write=True)
    def create_sampling_route_endpoint(db, roll_id):
        roll = get_roll(db, roll_id, editable=True)
        route = create_sampling_route(db, roll, read_object())
        return jsonify(route), 201

    @app.get('/api/rolls/<roll_id>/sampling/routes/<route_id>')
    @app.get('/api/rolls/<roll_id>/sampling/plans/<route_id>')
    @transaction_endpoint(store)
    def read_sampling_route(db, roll_id, route_id):
        get_roll(db, roll_id)
        return jsonify(get_sampling_route(db, route_id, roll_id))

    @app.get('/api/rolls/<roll_id>/sampling/route/<route_id>')
    @transaction_endpoint(store)
    def read_sampling_route_singular(db, roll_id, route_id):
        get_roll(db, roll_id)
        return jsonify(get_sampling_route(db, route_id, roll_id))

    def _approval_response(db, roll_id, route_id, station_id, data):
        roll = get_roll(db, roll_id, editable=True)
        return set_station_approval(db, roll, route_id, station_id, data)

    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/approve')
    @app.put('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/approve')
    @transaction_endpoint(store, write=True)
    def approve_sampling_station(db, roll_id, route_id, station_id):
        return jsonify(_approval_response(db, roll_id, route_id, station_id, read_object()))

    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/verify')
    @transaction_endpoint(store, write=True)
    def verify_sampling_station(db, roll_id, route_id, station_id):
        data = read_object()
        return jsonify(_approval_response(db, roll_id, route_id, station_id,
                                         {**data, 'approved': True}))

    @app.patch('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>')
    @app.put('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>')
    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/edit')
    @transaction_endpoint(store, write=True)
    def edit_sampling_station(db, roll_id, route_id, station_id):
        data = read_object()
        if data.get('photo_id') or data.get('alternative_id') or data.get('photo'):
            return jsonify(_replace_response(db, roll_id, route_id, station_id, data))
        if 'approved' in data or 'status' in data:
            if 'approved' not in data and data.get('status'):
                data = {**data, 'approved': data.get('status') == 'approved'}
            return jsonify(_approval_response(db, roll_id, route_id, station_id, data))
        return jsonify(get_sampling_route(db, route_id, roll_id))

    @app.put('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/approval')
    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/approval')
    @transaction_endpoint(store, write=True)
    def approval_sampling_station_state(db, roll_id, route_id, station_id):
        return jsonify(_approval_response(db, roll_id, route_id, station_id, read_object()))

    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/approve')
    @transaction_endpoint(store, write=True)
    def approve_sampling_route_body(db, roll_id, route_id):
        data = read_object()
        station_id = required_text(data.get('station_id') or data.get('station'), 'Station ID', 60)
        return jsonify(_approval_response(db, roll_id, route_id, station_id, data))

    def _replace_response(db, roll_id, route_id, station_id, data):
        roll = get_roll(db, roll_id, editable=True)
        return replace_route_photo(db, roll, route_id, station_id, data)

    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/replace-photo')
    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/replace')
    @transaction_endpoint(store, write=True)
    def replace_sampling_photo(db, roll_id, route_id, station_id):
        return jsonify(_replace_response(db, roll_id, route_id, station_id, read_object()))

    @app.put('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/photo')
    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/stations/<station_id>/photo')
    @transaction_endpoint(store, write=True)
    def put_sampling_photo(db, roll_id, route_id, station_id):
        return jsonify(_replace_response(db, roll_id, route_id, station_id, read_object()))

    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/replace')
    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/replan')
    @transaction_endpoint(store, write=True)
    def replace_sampling_photo_route_body(db, roll_id, route_id):
        data = read_object()
        station_id = required_text(
            data.get('station_id') or data.get('station') or data.get('station_ref'),
            'Station ID', 60,
        )
        return jsonify(_replace_response(db, roll_id, route_id, station_id, data))

    @app.post('/api/rolls/<roll_id>/sampling/routes/<route_id>/action')
    @transaction_endpoint(store, write=True)
    def sampling_route_action(db, roll_id, route_id):
        data = read_object()
        action = data.get('action') or data.get('type')
        station_id = required_text(
            data.get('station_id') or data.get('station') or data.get('station_ref'),
            'Station ID', 60,
        )
        if action in ('approve', 'approval', 'set-approval'):
            return jsonify(_approval_response(db, roll_id, route_id, station_id, data))
        if action in ('replace-photo', 'replace_photo', 'photo', 'replan'):
            return jsonify(_replace_response(db, roll_id, route_id, station_id, data))
        raise ClientError('Unknown sampling route action.')

    @app.post('/api/rolls/<roll_id>/sampling/stations/<station_id>/approve')
    @transaction_endpoint(store, write=True)
    def approve_sampling_station_without_route(db, roll_id, station_id):
        row = db.execute(
            '''SELECT route_id FROM sampling_stations
               WHERE roll_id=? AND (id=? OR station_ref=?) LIMIT 1''',
            (roll_id, station_id, station_id),
        ).fetchone()
        if row is None:
            raise ClientError('Could not find that sampling station.', 404)
        return jsonify(_approval_response(db, roll_id, row['route_id'], station_id, read_object()))

    @app.post('/api/rolls/<roll_id>/sampling/stations/<station_id>/replace-photo')
    @transaction_endpoint(store, write=True)
    def replace_sampling_station_without_route(db, roll_id, station_id):
        row = db.execute(
            '''SELECT route_id FROM sampling_stations
               WHERE roll_id=? AND (id=? OR station_ref=?) LIMIT 1''',
            (roll_id, station_id, station_id),
        ).fetchone()
        if row is None:
            raise ClientError('Could not find that sampling station.', 404)
        return jsonify(_replace_response(db, roll_id, row['route_id'], station_id, read_object()))

    @app.post('/api/rolls/<roll_id>/sampling/stations/<station_id>/verify')
    @transaction_endpoint(store, write=True)
    def verify_sampling_station_without_route(db, roll_id, station_id):
        row = db.execute(
            '''SELECT route_id FROM sampling_stations
               WHERE roll_id=? AND (id=? OR station_ref=?) LIMIT 1''',
            (roll_id, station_id, station_id),
        ).fetchone()
        if row is None:
            raise ClientError('Could not find that sampling station.', 404)
        data = read_object()
        return jsonify(_approval_response(db, roll_id, row['route_id'], station_id,
                                         {**data, 'approved': True}))

    @app.post('/api/rolls/<roll_id>/sampling/approve')
    @app.post('/api/rolls/<roll_id>/sampling/verify')
    @transaction_endpoint(store, write=True)
    def approve_latest_sampling_station(db, roll_id):
        data = read_object()
        route_id = data.get('route_id') or data.get('routeId')
        if not route_id:
            route = latest_sampling_route(db, roll_id)
            if not route:
                raise ClientError('Adopt a sampling route before approving stations.', 404)
            route_id = route['id']
        station_id = required_text(
            data.get('station_id') or data.get('stationId') or data.get('station'),
            'Station ID', 60,
        )
        return jsonify(_approval_response(db, roll_id, route_id, station_id, data))

    @app.post('/api/rolls/<roll_id>/sampling/replace')
    @app.post('/api/rolls/<roll_id>/sampling/replan')
    @transaction_endpoint(store, write=True)
    def replace_latest_sampling_station(db, roll_id):
        data = read_object()
        route_id = data.get('route_id') or data.get('routeId')
        if not route_id:
            route = latest_sampling_route(db, roll_id)
            if not route:
                raise ClientError('Adopt a sampling route before replacing a photograph.', 404)
            route_id = route['id']
        station_id = required_text(
            data.get('station_id') or data.get('stationId') or data.get('station'),
            'Station ID', 60,
        )
        return jsonify(_replace_response(db, roll_id, route_id, station_id, data))

    @app.post('/api/rolls/<roll_id>/sampling/page.png')
    @transaction_endpoint(store)
    def export_sampling(db, roll_id):
        roll = get_roll(db, roll_id)
        picture = sample_preview(store, db, roll, read_object())
        return download_bytes(image_bytes(picture), 'image/png', 'sampling-sheet.png')

    @app.post('/api/rolls/<roll_id>/quality')
    @transaction_endpoint(store)
    def inspect_lot(db, roll_id):
        return jsonify(quality_report(db, get_roll(db, roll_id), read_object()))

    @app.post('/api/rolls/<roll_id>/quality.csv')
    @transaction_endpoint(store)
    def export_lot(db, roll_id):
        roll = get_roll(db, roll_id)
        return csv_response(quality_csv(quality_report(db, roll, read_object())), f'{roll["code"]}-grade.csv')

    @app.get('/api/rolls/<roll_id>/atlas')
    @transaction_endpoint(store)
    def atlas(db, roll_id):
        roll = get_roll(db, roll_id)
        return jsonify(roll_atlas(db, roll, request.args.get('lane') or None))

    @app.post('/api/rolls/<roll_id>/atlas/point')
    @transaction_endpoint(store)
    def atlas_read(db, roll_id):
        roll = get_roll(db, roll_id)
        data = read_object()
        return jsonify(atlas_point(db, roll, data.get('at_mm'), data.get('lane') or None))

    @app.post('/api/rolls/<roll_id>/atlas/strip')
    @transaction_endpoint(store)
    def atlas_export(db, roll_id):
        roll = get_roll(db, roll_id)
        picture = contact_strip(store, db, roll, read_object())
        return download_bytes(image_bytes(picture), 'image/png', f'{roll["code"]}-strip.png')

    @app.post('/api/rolls/<roll_id>/proofs')
    @transaction_endpoint(store, write=True)
    def proof_create(db, roll_id):
        proof = create_proof(db, get_roll(db, roll_id, editable=True), read_object())
        return jsonify({'id': proof['id'], 'label': proof['label'], 'counts': section_counts(proof['snapshot'])}), 201

    @app.get('/api/rolls/<roll_id>/proofs/<proof_id>')
    @transaction_endpoint(store)
    def proof_info(db, roll_id, proof_id):
        proof = get_proof(db, proof_id, roll_id)
        return jsonify({'id': proof_id, 'label': proof['label'], 'counts': section_counts(proof['snapshot'])})

    @app.get('/api/rolls/<roll_id>/proofs/<proof_id>/page/<int:number>')
    @transaction_endpoint(store)
    def proof_preview(db, roll_id, proof_id, number):
        proof = get_proof(db, proof_id, roll_id)
        page = render_page(store, proof['snapshot'], number)
        return download_bytes(image_bytes(page), 'image/png', f'inspection-page-{number}.png', inline=True)

    @app.get('/api/rolls/<roll_id>/proofs/<proof_id>/proof.pdf')
    @transaction_endpoint(store)
    def proof_pdf(db, roll_id, proof_id):
        proof = get_proof(db, proof_id, roll_id)
        return download_bytes(pdf_content(store, proof['snapshot']), 'application/pdf', f'{proof["label"]}.pdf')

    @app.get('/api/rolls/<roll_id>/proofs/<proof_id>/index.csv')
    @transaction_endpoint(store)
    def proof_csv(db, roll_id, proof_id):
        proof = get_proof(db, proof_id, roll_id)
        return csv_response(proof_index(proof['snapshot']), f'{proof["label"]}-index.csv')


def application(data_root=None):
    store = Database(data_root or app_data_root())
    app = Flask(__name__, static_folder=str(ROOT / 'static'), static_url_path='/static')
    app.config['MAX_CONTENT_LENGTH'] = MAX_BYTES + 512 * 1024
    app.json.sort_keys = False
    register_errors(app)
    catalog_routes(app, store)
    photo_routes(app, store)
    inspection_routes(app, store)
    defect_routes(app, store)
    stock_routes(app, store)
    evidence_routes(app, store)

    @app.get('/')
    def index():
        return app.send_static_file('index.html')

    @app.get('/demo/<path:name>')
    def demo_asset(name):
        if name not in {'demo.json', 'roll-a.png', 'roll-b.png', 'twill.png', 'wear-before.png', 'wear-after.png'}:
            raise ClientError('No such demonstration asset.', 404)
        return send_file(ROOT / 'demo' / name)

    @app.get('/api/health')
    def health():
        return jsonify({'service': 'weftledger', 'storage': store.status()}), 200 if store.status() else 503

    return app


def main():
    app = application()
    host = os.getenv('WEFTLEDGER_HOST', '127.0.0.1')
    port = int(os.getenv('WEFTLEDGER_PORT', '8142'))
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == '__main__':
    main()
