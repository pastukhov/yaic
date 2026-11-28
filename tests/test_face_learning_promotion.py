from pathlib import Path

import pytest

from yaic.face_learning_promotion import gallery_mount, promote_candidate


def compose(tmp_path):
    path = tmp_path / 'compose.yaml'
    path.write_text('services:\n  yaic:\n    image: unchanged\n    volumes:\n      - ./faces:/app/faces:ro\n    networks:\n      default: {}\n')
    (tmp_path / 'faces').mkdir()
    candidate = tmp_path / 'versions' / 'v1' / 'faces'
    candidate.mkdir(parents=True)
    (candidate / 'Alice').mkdir()
    (candidate / 'Alice' / 'one.jpg').write_bytes(b'image')
    return path, candidate


def test_promotion_switches_only_gallery_mount_after_health(tmp_path):
    path, candidate = compose(tmp_path)
    calls = []
    marker = tmp_path / 'state' / 'active.json'
    result = promote_candidate(path, candidate, marker, snapshot='same',
        current_snapshot=lambda: 'same', validate=lambda: calls.append('validate'),
        restart=lambda: calls.append('restart'), health=lambda: calls.append('health') or True)
    assert result == 'promoted'
    assert gallery_mount(path) == str(candidate)
    assert 'image: unchanged' in path.read_text()
    assert calls == ['validate', 'restart', 'health']
    assert marker.is_file()


def test_stale_snapshot_never_switches(tmp_path):
    path, candidate = compose(tmp_path)
    before = path.read_text()
    result = promote_candidate(path, candidate, tmp_path / 'state' / 'active.json',
        snapshot='old', current_snapshot=lambda: 'new',
        validate=lambda: None, restart=lambda: pytest.fail('restarted'),
        health=lambda: pytest.fail('health checked'))
    assert result == 'stale'
    assert path.read_text() == before


def test_failed_health_rolls_back_mount_and_restarts_old_index(tmp_path):
    path, candidate = compose(tmp_path)
    before = path.read_text()
    calls = []
    def health():
        calls.append('health')
        return len([call for call in calls if call == 'health']) > 1
    with pytest.raises(RuntimeError, match='rolled back'):
        promote_candidate(path, candidate, tmp_path / 'state' / 'active.json',
            snapshot='same', current_snapshot=lambda: 'same',
            validate=lambda: calls.append('validate'),
            restart=lambda: calls.append('restart'), health=health)
    assert path.read_text() == before
    assert calls == ['validate', 'restart', 'health', 'validate', 'restart', 'health']
    assert not (tmp_path / 'state' / 'active.json').exists()
