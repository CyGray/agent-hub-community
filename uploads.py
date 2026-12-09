"""Image attachment storage for Hub conversations.

A photo picked on a phone is written into its project's own
``./assets/upload/`` directory, so it lives and dies with the project and the
agent can read_file it when its workspace happens to include it. The Hub
serves it back for the composer preview and hands the vision sub-agent the
same file.

Everything a client supplies here is untrusted: the project must exist, the
bytes must really be one of the supported image formats, and a filename never
escapes the upload directory.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

UPLOAD_DIR_NAME = 'assets/upload'
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
FILENAME_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,140}$')
SLUG_PATTERN = re.compile(r'[^a-z0-9]+')

# Magic bytes decide the format, never the client's declared MIME type or the
# file extension: an uploaded ".png" that is really an HTML document must not
# be stored and served back to a browser.
MAGIC_SUFFIXES = {
    b'\x89PNG\r\n\x1a\n': '.png',
    b'\xff\xd8\xff': '.jpg',
    b'GIF87a': '.gif',
    b'GIF89a': '.gif',
    b'BM': '.bmp',
    b'II*\x00': '.tiff',
    b'MM\x00*': '.tiff',
}
SUFFIX_MIME = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.bmp': 'image/bmp',
    '.tiff': 'image/tiff',
}
UPLOAD_DIR_SUFFIX = SUFFIX_MIME


def upload_dir(project_path: str | Path) -> Path:
    return Path(project_path) / UPLOAD_DIR_NAME


def sniff_suffix(data: bytes) -> str | None:
    """Return the real image suffix for these bytes, or None if it is not one."""
    for magic, suffix in MAGIC_SUFFIXES.items():
        if data.startswith(magic):
            return suffix
    # WebP is a RIFF container that names its own format at byte 8.
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return '.webp'
    return None


def slug(name: str) -> str:
    """A short, safe stem derived from the client's filename."""
    stem = Path(str(name or '')).stem.lower()
    cleaned = SLUG_PATTERN.sub('-', stem).strip('-')
    return cleaned[:40].strip('-') or 'image'


def relative_name(filename: str) -> str:
    return f'{UPLOAD_DIR_NAME}/{filename}'


def url_for(project_id: str, filename: str) -> str:
    return f'/api/uploads/{project_id}/{filename}'


def store(project_path: str | Path, project_id: str, name: str, data: bytes) -> dict:
    """Write one validated image into the project and describe the result."""
    if not data:
        raise ValueError('The image is empty')
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError('The image is larger than 8 MB')
    suffix = sniff_suffix(data)
    if not suffix:
        raise ValueError('Only PNG, JPEG, GIF, WebP, BMP and TIFF images are supported')

    directory = upload_dir(project_path)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    filename = f'{stamp}-{secrets.token_hex(3)}-{slug(name)}{suffix}'
    target = directory / filename
    # Written through a private temp sibling so a partly-written upload is
    # never visible to the vision sub-agent that runs next.
    temporary = target.with_name('.' + filename + '.tmp')
    temporary.write_bytes(data)
    temporary.chmod(0o600)
    temporary.replace(target)
    return {
        'name': filename,
        'path': relative_name(filename),
        'url': url_for(project_id, filename),
        'mime': SUFFIX_MIME[suffix],
        'bytes': len(data),
    }


def resolve(project_path: str | Path, filename: str) -> Path | None:
    """Resolve a stored upload, or None if the name is unsafe or missing.

    The name is matched against a strict pattern and the resolved path is then
    confirmed to sit inside the upload directory, so neither ``..`` nor a
    symlink can walk out of the project.
    """
    if not isinstance(filename, str) or not FILENAME_PATTERN.fullmatch(filename):
        return None
    directory = upload_dir(project_path).resolve()
    candidate = directory / filename
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if resolved.parent != directory or not resolved.is_file():
        return None
    if resolved.suffix.lower() not in SUFFIX_MIME:
        return None
    return resolved


def mime_for(filename: str) -> str:
    return SUFFIX_MIME.get(Path(filename).suffix.lower(), 'application/octet-stream')
