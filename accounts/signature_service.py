import base64
import hashlib
import io
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from .models import SignaturesModel


class SignatureError(Exception):
    pass


@dataclass
class NormalizedSignature:
    binary_data: bytes
    content_type: str
    file_name: str
    width: int
    height: int
    byte_size: int
    sha256: str
    source: str


def _normalize_to_png(raw_bytes, *, source, file_name):
    try:
        with Image.open(io.BytesIO(raw_bytes)) as image:
            image.load()
            if image.mode not in ('RGBA', 'LA', 'L', 'RGB'):
                image = image.convert('RGBA')
            elif image.mode == 'P':
                image = image.convert('RGBA')

            width, height = image.size
            output = io.BytesIO()
            image.save(output, format='PNG', optimize=True)
            png_bytes = output.getvalue()
    except UnidentifiedImageError as exc:
        raise SignatureError("Invalid signature image format.") from exc

    checksum = hashlib.sha256(png_bytes).hexdigest()
    resolved_name = file_name or f"signature_{source}.png"

    return NormalizedSignature(
        binary_data=png_bytes,
        content_type='image/png',
        file_name=resolved_name,
        width=width,
        height=height,
        byte_size=len(png_bytes),
        sha256=checksum,
        source=source,
    )


def normalize_canvas_data_url(signature_image_data):
    if not signature_image_data or ',' not in signature_image_data:
        raise SignatureError("Invalid signature image data.")

    _, encoded = signature_image_data.split(',', 1)
    try:
        raw_bytes = base64.b64decode(encoded)
    except Exception as exc:
        raise SignatureError("Unable to decode the drawn signature.") from exc

    return _normalize_to_png(
        raw_bytes,
        source=SignaturesModel.SOURCE_DRAW,
        file_name='signature_drawn.png',
    )


def normalize_uploaded_png(uploaded_file):
    if uploaded_file.size > 2 * 1024 * 1024:
        raise SignatureError("File too large. Maximum size is 2 MB.")

    if not uploaded_file.name.lower().endswith('.png'):
        raise SignatureError("Invalid file type. Please upload a PNG file.")

    raw_bytes = uploaded_file.read()
    return _normalize_to_png(
        raw_bytes,
        source=SignaturesModel.SOURCE_UPLOAD,
        file_name=uploaded_file.name,
    )


def save_user_signature(user, normalized_signature):
    signature = SignaturesModel.objects.filter(userId=user).first()
    if not signature:
        signature = SignaturesModel(userId=user)

    signature.signatureData = normalized_signature.binary_data
    signature.content_type = normalized_signature.content_type
    signature.file_name = normalized_signature.file_name
    signature.sha256 = normalized_signature.sha256
    signature.source = normalized_signature.source
    signature.width = normalized_signature.width
    signature.height = normalized_signature.height
    signature.byte_size = normalized_signature.byte_size
    signature.save()
    return signature


def get_user_signature(user_id):
    return SignaturesModel.objects.filter(userId_id=user_id).first()
