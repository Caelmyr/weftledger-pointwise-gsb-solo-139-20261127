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
    get_photo, get_proof, get_roll, get_shade_adoption, history_since, latest_shade_adoption,
    list_defects, list_measurements, list_photos, list_proofs, list_tickets, roll_listing,
    save_shade_adoption, set_roll_archived, update_roll,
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
from .samples import sample_plan, sample_preview
from .shade import (
    adopted_shade_measurement, candidate_from_request, group_shades, shade_check_review, shade_review,
)
from .shadeplan import check_candidate, freeze_adoption, plan_from_request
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
    'shade-check': ('Shade admission check', 'optional', lambda ctx: shade_check_review(ctx.store, ctx.photo, ctx.other, ctx.request, roll=ctx.roll)),
    'shade-match': ('Shade admission check', 'optional', lambda ctx: shade_check_review(ctx.store, ctx.photo, ctx.other, ctx.request, roll=ctx.roll)),
    'shade-admit': ('Shade admission check', 'optional', lambda ctx: shade_check_review(ctx.store, ctx.photo, ctx.other, ctx.request, roll=ctx.roll)),
    'shade-admission': ('Shade admission check', 'optional', lambda ctx: shade_check_review(ctx.store, ctx.photo, ctx.other, ctx.request, roll=ctx.roll)),
    'shade-incoming': ('Incoming shade check', 'optional', lambda ctx: shade_check_review(ctx.store, ctx.photo, ctx.other, ctx.request, roll=ctx.roll)),
    'shade-recheck': ('Shade recheck', 'optional', lambda ctx: shade_check_review(ctx.store, ctx.photo, ctx.other, ctx.request, roll=ctx.roll)),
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


PURE_SHADE_KINDS = {
    'shade-groups', 'shade-check', 'shade-match', 'shade-admit',
    'shade-admission', 'shade-incoming', 'shade-recheck',
}


def _pure_shade_payload(data):
    return any(data.get(key) is not None for key in ('samples', 'readings', 'distance_matrix', 'lab')) \
        or (isinstance(data.get('candidate'), dict) and data['candidate'].get('lab') is not None)


class Inspection:
    def __init__(self, store, db, roll, kind, data):
        if kind not in TOOLS:
            raise ClientError('Choose an available inspection tool.', 404)
        self.store = store
        self.roll = roll
        self.kind = kind
        self.request = data
        photo_id = data.get('photo_id')
        if not photo_id and kind in PURE_SHADE_KINDS and _pure_shade_payload(data):
            self.photo = None
        else:
            self.photo = get_photo(db, required_text(photo_id, 'Photograph ID', 40), roll['id'])
        second = data.get('other_id') if TOOLS[kind][1] else None
        self.other = get_photo(db, required_text(second, 'Second photo ID', 40), roll['id']) if second else None
        if self.other and self.photo and self.photo['id'] == self.other['id']:
            raise ClientError('Select two different photos for a paired inspection.')
        if TOOLS[kind][1] is True and self.other is None:
            raise ClientError('Choose the second photo for this inspection.')
        self.scale = get_calibration(db, self.photo['id']) if self.photo else None
        self.other_scale = get_calibration(db, self.other['id']) if self.other else None

    def calculate(self):
        result = TOOLS[self.kind][2](self)
        result['kind'] = self.kind
        result['source'] = []
        if self.photo:
            result['source'].append({
                'photo_id': self.photo['id'],
                'label': self.photo['label'],
                'asset': self.photo['content_hash'],
                'revision': self.photo['revision'],
                'ruler_revision': self.scale['revision'] if self.scale else None,
            })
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
    return mapping(request.get_json(), 'JSON request')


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
        return jsonify({'error': str(error)}), error.status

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


def shade_batch_routes(app, store):
    def anchor_photo(db, roll_id, data):
        photo_id = data.get('photo_id')
        if photo_id:
            return get_photo(db, required_text(photo_id, 'Photograph ID', 40), roll_id), (
                get_photo(db, data['other_id'], roll_id) if data.get('other_id') else None)
        photos = list_photos(db, roll_id)
        if not photos:
            return None, None
        return get_photo(db, photos[0]['id'], roll_id), None

    def compute_plan(db, roll, data):
        if data.get('samples') is not None or data.get('readings') is not None or data.get('distance_matrix') is not None:
            result = plan_from_request(data)
            result['kind'] = 'shade-groups'
            return result, None, None
        photo, other = anchor_photo(db, roll['id'], data)
        if photo is None:
            raise ClientError('Provide Lab readings or import a photograph with swatch boxes.', 400)
        if data.get('photo_id'):
            ctx = Inspection(store, db, roll, 'shade-groups', data)
            photo, other = ctx.photo, ctx.other
        return group_shades(store, photo, other, data, db=db, roll=roll), photo, other

    def resolve_adoption(db, roll_id, adoption_id=None):
        record = get_shade_adoption(db, adoption_id, roll_id) if adoption_id else latest_shade_adoption(db, roll_id)
        if record is not None:
            return record['adoption'], record['id']
        entry = adopted_shade_measurement(db, roll_id, adoption_id)
        if entry is not None:
            return entry['result']['adoption'], entry['id']
        return None, None

    @app.post('/api/rolls/<roll_id>/shade-groups/plan')
    @transaction_endpoint(store)
    def shade_group_plan(db, roll_id):
        roll = get_roll(db, roll_id)
        data = read_object()
        result, _, _ = compute_plan(db, roll, data)
        return jsonify(result)

    @app.post('/api/rolls/<roll_id>/shade-groups/adopt')
    @transaction_endpoint(store, write=True)
    def shade_group_adopt(db, roll_id):
        roll = get_roll(db, roll_id, editable=True)
        data = read_object()
        source_id = data.get('measurement_id', data.get('source_id'))
        measurement_id = None
        photo = other = None
        if isinstance(data.get('adoption'), dict) and data['adoption'].get('groups'):
            adoption = data['adoption']
            adoption.setdefault('tolerance', data.get('tolerance', 2.0))
            result = data.get('plan') if isinstance(data.get('plan'), dict) else {'adoption': adoption}
            result['adoption'] = adoption
        elif isinstance(data.get('plan'), dict) and data['plan'].get('groups'):
            result = dict(data['plan'])
            result.setdefault('tolerance', data.get('tolerance', result.get('tolerance', 2.0)))
            if data.get('reference_targets') is not None:
                result['reference_targets'] = data['reference_targets']
            adoption = freeze_adoption(result, data.get('strategy', result.get('strategy', 'shipping')))
            result['adoption'] = adoption
        elif data.get('groups') and (data.get('reference_targets') is not None or data.get('targets') is not None
                                     or data.get('plan_shape')):
            result = data
            adoption = freeze_adoption(result, data.get('strategy', data.get('adopt_strategy', 'shipping')))
            result['adoption'] = adoption
        elif source_id and not data.get('samples'):
            entry = get_measurement(db, source_id, roll_id, 'shade-groups')
            result = entry['result']
            strategy = data.get('strategy', data.get('adopt_strategy'))
            if strategy is None and result.get('adoption'):
                strategy = result['adoption'].get('strategy')
            adoption = freeze_adoption(result, strategy or data.get('plan') or 'shipping')
            photo = get_photo(db, entry['photo_id'], roll_id)
            other = get_photo(db, entry['other_id'], roll_id) if entry['other_id'] else None
        else:
            result, photo, other = compute_plan(db, roll, data)
            chosen_plan = data.get('plan') if isinstance(data.get('plan'), str) else None
            strategy = data.get('strategy', data.get('adopt_strategy', chosen_plan or 'shipping'))
            adoption = freeze_adoption(result, strategy)
        result['adoption'] = adoption
        result['adopted_strategy'] = adoption['strategy']
        request_data = {**data, 'adopt': True, 'adopted': True, 'strategy': adoption['strategy']}
        if photo is not None:
            stored = save_measurement(db, roll, photo, other, 'shade-groups', request_data, result)
            measurement_id = stored['id']
        record = save_shade_adoption(
            db, roll_id, adoption['strategy'], adoption['tolerance'], result, adoption, measurement_id,
        )
        payload = {
            **adoption,
            'id': record['id'],
            'adoption_id': record['id'],
            'measurement_id': measurement_id,
            'plan': result,
            'adoption': adoption,
            'created': record['created'],
        }
        return jsonify(payload), 201

    @app.get('/api/rolls/<roll_id>/shade-groups/adopted')
    @transaction_endpoint(store)
    def shade_group_adopted(db, roll_id):
        get_roll(db, roll_id)
        adoption_id = request.args.get('adoption_id') or request.args.get('measurement_id')
        adoption, record_id = resolve_adoption(db, roll_id, adoption_id)
        if adoption is None:
            return jsonify({'adoption': None, 'adopted': None, 'adoption_id': None,
                            'measurement_id': None, 'id': None, 'groups': []})
        return jsonify({'adoption': adoption, 'adopted': adoption, 'adoption_id': record_id,
                        'measurement_id': record_id, 'id': record_id, 'groups': adoption.get('groups', [])})

    @app.post('/api/rolls/<roll_id>/shade-groups/check')
    @transaction_endpoint(store)
    def shade_group_check(db, roll_id):
        roll = get_roll(db, roll_id)
        data = read_object()
        adoption, record_id = resolve_adoption(
            db, roll_id, data.get('adoption_id', data.get('measurement_id')),
        )
        if adoption is None:
            raise ClientError('Adopt a Shade groups plan before checking the next sample.', 409)
        tolerance = data.get('tolerance', adoption.get('tolerance'))
        candidate_obj = data.get('candidate') if isinstance(data.get('candidate'), dict) else None
        image_request = bool(data.get('region') or data.get('patches')
                             or (candidate_obj and candidate_obj.get('region')))
        if data.get('lab') is not None or (candidate_obj and candidate_obj.get('lab') is not None) \
                or not image_request:
            candidate = candidate_obj if candidate_obj is not None else data
            result = check_candidate(adoption, candidate, tolerance)
        else:
            photo, other = anchor_photo(db, roll_id, data)
            if photo is None:
                raise ClientError('Provide Lab readings or a photographed incoming swatch.', 400)
            if data.get('other_id'):
                other = get_photo(db, data['other_id'], roll_id)
            candidate = candidate_from_request(store, db, roll, photo, other, data)
            result = check_candidate(adoption, candidate, tolerance)
            if candidate.get('rect'):
                result['overlays'] = [{'type': 'rect', 'rect': candidate['rect'],
                                       'label': candidate.get('label', 'Incoming sample')}]
        result['adoption_id'] = record_id
        result['measurement_id'] = record_id
        return jsonify(result)

    # Short alias spellings of the same workflow.
    @app.post('/api/rolls/<roll_id>/shade-groups')
    @transaction_endpoint(store, write=True)
    def shade_groups_collection_post(db, roll_id):
        data = read_object()
        if data.get('adopt') or data.get('adopted') or data.get('action') == 'adopt' \
                or data.get('adopt_strategy') or data.get('save_as_adoption'):
            return shade_group_adopt.__wrapped__(db, roll_id)
        return shade_group_plan.__wrapped__(db, roll_id)

    app.add_url_rule('/api/rolls/<roll_id>/shade-groups', endpoint='shade_groups_collection_get',
                     view_func=shade_group_adopted, methods=['GET'])
    app.add_url_rule('/api/rolls/<roll_id>/shade/adopt', endpoint='shade_adopt_alias',
                     view_func=shade_group_adopt, methods=['POST'])
    app.add_url_rule('/api/rolls/<roll_id>/shade/check', endpoint='shade_check_alias',
                     view_func=shade_group_check, methods=['POST'])
    app.add_url_rule('/api/rolls/<roll_id>/shade/adopted', endpoint='shade_adopted_alias',
                     view_func=shade_group_adopted, methods=['GET'])
    app.add_url_rule('/api/rolls/<roll_id>/shade-groups/adoption', endpoint='shade_adoption_alias_post',
                     view_func=shade_group_adopt, methods=['POST'])
    app.add_url_rule('/api/rolls/<roll_id>/shade-groups/adoption', endpoint='shade_adoption_alias_get',
                     view_func=shade_group_adopted, methods=['GET'])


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
    shade_batch_routes(app, store)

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
