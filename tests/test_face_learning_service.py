from types import SimpleNamespace

from yaic import face_learning_service as service


def args(tmp_path):
    root = tmp_path / 'runtime'
    root.mkdir()
    (root / 'faces').mkdir()
    (root / 'samples').mkdir()
    (root / 'canonical').mkdir()
    (root / 'feedback.sqlite').write_bytes(b'')
    compose = root / 'compose.yaml'
    compose.write_text('services:\n  yaic:\n    volumes:\n      - ./faces:/app/faces:ro\n')
    return SimpleNamespace(feedback_db=root/'feedback.sqlite', sample_root=root/'samples',
        canonical_gallery=root/'canonical', output_root=root/'versions',
        state_dir=root/'state', compose=compose, image='offline-image',
        service='yaic-compose.service', container='yaic-yaic-1', high=.70,
        low=.60, timezone='Europe/Moscow', min_free_bytes=2*1024**3)


def test_evaluator_command_is_offline_bounded_and_uses_live_thresholds(tmp_path):
    config = args(tmp_path)
    command = service._container_command(config, config.compose.parent/'faces')
    assert command[:4] == ['docker', 'run', '--rm', '--network']
    assert 'none' in command and '--read-only' in command
    assert command[command.index('--cpus')+1] == '2'
    assert command[command.index('--memory')+1] == '4g'
    assert command[command.index('--high')+1] == '0.7'
    assert command[command.index('--low')+1] == '0.6'
    assert command[command.index('--min-free-bytes')+1] == str(2*1024**3)
    assert '--keep-dir' in command


def test_noop_never_changes_compose_or_restarts_service(tmp_path, monkeypatch):
    config = args(tmp_path)
    original = config.compose.read_bytes()
    monkeypatch.setattr(service, '_probe', lambda _: {'embeddings': 37, 'identities': 4})
    monkeypatch.setattr(service, '_json_command', lambda _: {'status': 'no_op', 'reason': 'insufficient_data'})
    monkeypatch.setattr(service, 'promote_candidate', lambda *a, **k: (_ for _ in ()).throw(AssertionError('promoted')))
    assert service.run_weekly(config) == {'status': 'no_op', 'reason': 'insufficient_data'}
    assert config.compose.read_bytes() == original
    assert not (config.state_dir / 'active.json').exists()


def test_label_conflict_is_operator_attention_without_restart(tmp_path, monkeypatch):
    config = args(tmp_path)
    monkeypatch.setattr(service, '_probe', lambda _: {'embeddings': 37, 'identities': 4})
    monkeypatch.setattr(service, '_json_command', lambda _: {'status': 'attention', 'reason': 'active_label_conflict'})
    monkeypatch.setattr(service, 'promote_candidate', lambda *a, **k: (_ for _ in ()).throw(AssertionError('promoted')))
    assert service.run_weekly(config) == {'status': 'attention', 'reason': 'active_label_conflict'}
