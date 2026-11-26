import hashlib
import io
import os
import re
import tempfile
import warnings

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from .db import get_photo, identifier, log_event, now, photo_dependencies, check_revision
from .values import bounded_integer, bounded_number, choice, required_text, ClientError

MAX_BYTES = 18 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_SIDE = 6500
CAPTURES = ('overview', 'detail', 'reference', 'before', 'after', 'transmitted')
ASSET_ID = re.compile(r'^[a-f0-9]{64}$')
SUPPORTED = ('JPEG', 'PNG', 'TIFF', 'WEBP')


def photo_fields(request, roll):
    return {
        'label': required_text(request.get('label'), 'Photo label', 100),
        'origin_mm': bounded_number(request.get('origin_mm'), 'Photo origin', 0, roll['length_mm']),
        'direction': bounded_integer(
            request.get('direction', 1), 'Roll direction', -1, 1
        ),
        'lane': required_text(request.get('lane'), 'Cross-roll lane', 50, optional=True),
        'capture': choice(request.get('capture', 'overview'), 'Capture type', CAPTURES),
        'note': required_text(request.get('note'), 'Photo note', 1000, optional=True),
    }


def decode_image(stream):
    raw = stream.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise ClientError('Upload a photo between 1 byte and 18 MiB.')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in SUPPORTED:
                    raise ClientError('Use a JPEG, PNG, TIFF or WebP photograph.')
                if (
                    image.width * image.height > MAX_PIXELS
                    or max(image.size) > MAX_SIDE
                    or min(image.size) < 24
                ):
                    raise ClientError('Use at most 16 megapixels and sides between 24 and 6500 pixels.')
                if getattr(image, 'n_frames', 1) > 1:
                    raise ClientError('Export a single image from this multi-page file.')
                oriented = ImageOps.exif_transpose(image)
                if oriented.mode in ('RGBA', 'LA') or 'transparency' in oriented.info:
                    rgba = oriented.convert('RGBA')
                    background = Image.new('RGBA', oriented.size, 'white')
                    result = Image.alpha_composite(background, rgba).convert('RGB')
                else:
                    result = oriented.convert('RGB')
                result.info.clear()
                return result
    except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning,
            OSError, SyntaxError, ValueError) as error:
        raise ClientError('The uploaded photograph could not be decoded.') from error


def asset_hash(image):
    digest = hashlib.sha256()
    digest.update(f'{image.width}x{image.height}:rgb\0'.encode())
    digest.update(image.tobytes())
    return digest.hexdigest()


def asset_path(store, digest, thumbnail=False):
    if not isinstance(digest, str) or not ASSET_ID.fullmatch(digest):
        raise ClientError('Invalid photograph asset.', 404)
    extension = '.preview.jpg' if thumbnail else '.png'
    return store.assets / (digest + extension)


def save_atomic(image, path, format_name, **options):
    if path.exists():
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='image-', delete=False) as target:
        temporary = target.name
        try:
            image.save(target, format=format_name, **options)
            target.flush()
            os.fsync(target.fileno())
        except BaseException:
            os.unlink(temporary)
            raise
    try:
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_assets(store, image):
    digest = asset_hash(image)
    save_atomic(image, asset_path(store, digest), 'PNG', compress_level=3)
    thumbnail = image.copy()
    thumbnail.thumbnail((1060, 760), Image.Resampling.LANCZOS)
    save_atomic(thumbnail, asset_path(store, digest, thumbnail=True), 'JPEG', quality=85)
    return digest


def normalized_name(filename):
    name = filename.replace('\\', '/').split('/')[-1]
    name = ''.join(character for character in name if character.isprintable())
    return name[:160] or 'textile-photo'


def add_photo(db, store, roll, request, photo, filename):
    values = photo_fields(request, roll)
    if values['direction'] == 0:
        raise ClientError('Roll direction must be increasing or decreasing.')
    count = db.execute('SELECT COUNT(*) FROM photos WHERE roll_id=?', (roll['id'],)).fetchone()[0]
    if count >= 120:
        raise ClientError('A roll can have up to 120 active photographs.', 409)
    digest = write_assets(store, photo)
    photo_id = identifier()
    values.update({
        'id': photo_id,
        'roll_id': roll['id'],
        'filename': normalized_name(filename),
        'content_hash': digest,
        'width': photo.width,
        'height': photo.height,
        'created': now(),
    })
    db.execute(
        '''INSERT INTO photos(id,roll_id,label,filename,content_hash,width,height,origin_mm,
                direction,lane,capture,note,created)
           VALUES(:id,:roll_id,:label,:filename,:content_hash,:width,:height,:origin_mm,
                :direction,:lane,:capture,:note,:created)''',
        values,
    )
    log_event(db, roll['id'], photo_id, 'photo-imported', {
        'label': values['label'], 'origin_mm': values['origin_mm'],
        'capture': values['capture'], 'content_hash': digest,
    })
    return get_photo(db, photo_id, roll['id'])


def edit_photo(db, roll, photo_id, request):
    photo = get_photo(db, photo_id, roll['id'])
    check_revision(photo, request)
    values = photo_fields(request, roll)
    if values['direction'] == 0:
        raise ClientError('Roll direction must be increasing or decreasing.')
    moved = photo['origin_mm'] != values['origin_mm'] or photo['direction'] != values['direction']
    if moved:
        dependencies = photo_dependencies(db, photo_id)
        if dependencies['defects'] or dependencies['measurements']:
            raise ClientError('This photograph has saved roll coordinates. Import a new placement to relocate it.', 409)
    db.execute(
        '''UPDATE photos SET label=:label,origin_mm=:origin_mm,direction=:direction,lane=:lane,
              capture=:capture,note=:note,revision=revision+1 WHERE id=:id''',
        dict(values, id=photo_id),
    )
    log_event(db, roll['id'], photo_id, 'photo-updated', {'label': values['label'], 'moved': moved})
    return get_photo(db, photo_id, roll['id'])


def delete_photo(db, roll, photo_id, request):
    photo = get_photo(db, photo_id, roll['id'])
    check_revision(photo, request)
    dependencies = photo_dependencies(db, photo_id)
    if any(dependencies.values()):
        raise ClientError('This photograph is referenced by inspection records or a saved proof.', 409)
    db.execute('DELETE FROM photos WHERE id=?', (photo['id'],))
    log_event(db, roll['id'], photo_id, 'photo-removed', {'label': photo['label']})


def open_photo(store, photo, thumbnail=False):
    path = asset_path(store, photo['content_hash'], thumbnail)
    try:
        with Image.open(path) as stored:
            return stored.convert('RGB')
    except (FileNotFoundError, OSError) as error:
        raise ClientError('The stored photograph is unavailable.', 410) from error


def crop_photo(store, photo, box):
    path = asset_path(store, photo['content_hash'])
    try:
        with Image.open(path) as stored:
            return stored.crop(box).convert('RGB')
    except (FileNotFoundError, OSError) as error:
        raise ClientError('The stored photograph is unavailable.', 410) from error


def rgb_array(image):
    return np.asarray(image, dtype=np.float32) / 255.0


def grayscale(image):
    rgb = rgb_array(image)
    return rgb[..., 0] * 0.2126 + rgb[..., 1] * 0.7152 + rgb[..., 2] * 0.0722


def image_bytes(image, kind='PNG'):
    output = io.BytesIO()
    image.save(output, format=kind)
    output.seek(0)
    return output
