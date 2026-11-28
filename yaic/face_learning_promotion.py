"""Host-side atomic Compose gallery mount switch with verified rollback."""

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path


_MOUNT = re.compile(r'^(\s*-\s*)(\S+)(:/app/faces:ro\s*)$', re.MULTILINE)


def gallery_mount(compose_path):
    text = Path(compose_path).read_text()
    matches = list(_MOUNT.finditer(text))
    if len(matches) != 1:
        raise ValueError('expected exactly one face gallery mount')
    return matches[0].group(2)


def _write_atomic(path, data, mode=0o600):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def promote_candidate(compose_path, candidate_dir, marker_path, *, snapshot,
                      current_snapshot, validate, restart, health):
    """Switch only after preflight; rollback mount and index on failed health."""
    compose_path, candidate_dir, marker_path = map(Path,
        (compose_path, candidate_dir, marker_path))
    if not candidate_dir.is_dir() or candidate_dir.is_symlink():
        raise ValueError('candidate gallery missing or unsafe')
    original = compose_path.read_bytes()
    matches = list(_MOUNT.finditer(original.decode()))
    if len(matches) != 1:
        raise ValueError('expected exactly one face gallery mount')
    previous = matches[0].group(2)
    candidate = str(candidate_dir.resolve())
    if current_snapshot() != snapshot:
        return 'stale'
    if previous == candidate:
        return 'already_active'
    marker_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = marker_path.parent / ('compose-before-' + uuid.uuid4().hex + '.yaml')
    _write_atomic(backup, original)
    proposed = _MOUNT.sub(lambda match: match.group(1) + candidate + match.group(3),
                          original.decode(), count=1).encode()
    try:
        _write_atomic(compose_path, proposed, compose_path.stat().st_mode & 0o777)
        validate()
        restart()
        if not health():
            raise RuntimeError('candidate health failed')
    except Exception as error:
        _write_atomic(compose_path, original, compose_path.stat().st_mode & 0o777)
        try:
            validate()
            restart()
            if not health():
                raise RuntimeError('rollback health failed')
        except Exception as rollback_error:
            raise RuntimeError('promotion and rollback failed') from rollback_error
        raise RuntimeError('candidate failed; rolled back') from error
    marker = {'active_gallery': candidate, 'previous_gallery': previous,
              'snapshot_sha256': snapshot, 'promoted_at': time.time(),
              'compose_backup': str(backup)}
    _write_atomic(marker_path, json.dumps(marker, sort_keys=True).encode())
    return 'promoted'
