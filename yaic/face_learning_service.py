"""Host-side weekly evaluator runner and guarded YAIC gallery promotion."""

import argparse
import fcntl
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .face_learning_promotion import gallery_mount, promote_candidate


def _run(command, *, timeout=1200, cwd=None):
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('face learning command failed')
    return result.stdout


def _mount(source, target, readonly=True):
    return ['--mount', f'type=bind,source={Path(source).resolve()},target={target}' +
            (',readonly' if readonly else '')]


def _container_command(args, active, *, snapshot_only=False, keep=()):
    command = ['docker', 'run', '--rm', '--network', 'none', '--read-only',
               '--tmpfs', '/tmp', '--pids-limit', '256', '--cpus', '2',
               '--memory', '4g', '--memory-swap', '4g']
    command += _mount(Path(args.feedback_db).parent, '/feedback-data')
    command += _mount(args.sample_root, '/samples')
    command += _mount(active, '/active')
    command += _mount(args.canonical_gallery, '/canonical')
    if not snapshot_only:
        command += _mount(args.output_root, '/output', readonly=False)
    command += [args.image, 'python', '-m', 'yaic.face_learning',
                '--feedback-db', '/feedback-data/' + Path(args.feedback_db).name,
                '--sample-root', '/samples', '--faces-dir', '/active',
                '--canonical-faces-dir', '/canonical',
                '--high', str(args.high), '--low', str(args.low),
                '--local-timezone', args.timezone]
    if snapshot_only:
        command.append('--snapshot-only')
    else:
        command += ['--output-root', '/output', '--min-free-bytes', str(args.min_free_bytes),
                    '--max-output-bytes', str(1024 * 1024 * 1024),
                    '--keep-dir', '/output/.prune-unpromoted']
        for path in keep:
            try:
                relative = Path(path).resolve().relative_to(Path(args.output_root).resolve())
            except ValueError:
                continue
            command += ['--keep-dir', str(Path('/output') / relative)]
    return command


def _json_command(command):
    lines = _run(command).strip().splitlines()
    if not lines:
        raise RuntimeError('face learning returned no report')
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError as error:
        raise RuntimeError('face learning returned an invalid report') from error


def _probe(args):
    code = ('import json,os,urllib.request,chromadb; '
            'a=json.load(urllib.request.urlopen("http://127.0.0.1:8080/faces/status",timeout=3)); '
            'c=chromadb.HttpClient(host=os.environ["CHROMA_HOST"],port=int(os.getenv("CHROMA_PORT","8000"))).get_collection("faces"); '
            'print(json.dumps({"identities":a["indexed"],"embeddings":c.count()}))')
    try:
        return json.loads(_run(['docker', 'exec', args.container, 'python', '-c', code], timeout=10))
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        return None


def _healthy(args, expected_embeddings, started_after, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if subprocess.run(['systemctl', 'is-active', '--quiet', args.service],
                              timeout=5).returncode == 0:
                started = _run(['docker', 'inspect', args.container,
                    '--format', '{{.State.StartedAt}}'], timeout=5).strip()
                timestamp = datetime.fromisoformat(started.replace('Z', '+00:00')).timestamp()
                probe = _probe(args)
                log_result = subprocess.run(['docker', 'logs', '--since', started, args.container],
                                            capture_output=True, text=True, timeout=5)
                logs = log_result.stdout + log_result.stderr
                if (timestamp >= started_after and probe is not None and
                        probe['embeddings'] == expected_embeddings and
                        probe['identities'] > 0 and 'MQTT connected' in logs):
                    return True
        except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
            pass
        time.sleep(3)
    return False


def _gallery_count(path):
    return sum(file.is_file() and file.suffix.lower() in {'.jpg', '.jpeg', '.png'}
               for file in Path(path).glob('*/*'))


def run_weekly(args):
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(args.state_dir / '.weekly.lock', 'a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        source = gallery_mount(args.compose)
        active = (args.compose.parent / source).resolve() if not Path(source).is_absolute() else Path(source).resolve()
        before = _probe(args)
        if before is None:
            raise RuntimeError('YAIC face index is unavailable before evaluation')
        marker = args.state_dir / 'active.json'
        keep = [active]
        if marker.is_file():
            previous = json.loads(marker.read_text()).get('previous_gallery')
            if previous:
                keep.append((args.compose.parent / previous).resolve() if not Path(previous).is_absolute()
                            else Path(previous).resolve())
        report = _json_command(_container_command(args, active, keep=keep))
        if report.get('status') == 'attention':
            return {'status': 'attention', 'reason': report.get('reason', 'operator_review_required')}
        if report.get('status') != 'candidate':
            return {'status': 'no_op', 'reason': report.get('reason', 'unknown')}
        candidate_text = report.get('candidate_dir')
        if not isinstance(candidate_text, str):
            raise RuntimeError('candidate report missing path')
        candidate = args.output_root / Path(candidate_text).relative_to('/output')
        if not candidate.is_dir():
            raise RuntimeError('candidate gallery missing')
        snapshot = _json_command(_container_command(args, active, snapshot_only=True)).get('snapshot_sha256')
        if snapshot != report.get('snapshot_sha256'):
            return {'status': 'no_op', 'reason': 'stale_snapshot'}
        candidate_count = _gallery_count(candidate)
        if candidate_count <= 0:
            raise RuntimeError('candidate gallery empty')
        started = [0]
        def restart():
            started[0] = time.time()
            _run(['systemctl', 'restart', args.service], timeout=60)
        def health():
            expected = (candidate_count if gallery_mount(args.compose) == str(candidate.resolve())
                        else before['embeddings'])
            return _healthy(args, expected, started[0])
        result = promote_candidate(args.compose, candidate, marker,
            snapshot=report['snapshot_sha256'], current_snapshot=lambda: _json_command(
                _container_command(args, active, snapshot_only=True)).get('snapshot_sha256'),
            validate=lambda: _run(['docker', 'compose', '-f', str(args.compose), 'config', '--quiet'],
                                  timeout=15, cwd=args.compose.parent),
            restart=restart, health=health)
        return {'status': result, 'reason': report.get('reason')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('feedback-db', 'sample-root', 'canonical-gallery', 'output-root',
                 'state-dir', 'compose'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--image', required=True)
    parser.add_argument('--service', required=True)
    parser.add_argument('--container', required=True)
    parser.add_argument('--high', type=float, required=True)
    parser.add_argument('--low', type=float, required=True)
    parser.add_argument('--timezone', default='Europe/Moscow')
    parser.add_argument('--min-free-bytes', type=int, default=2 * 1024 * 1024 * 1024)
    args = parser.parse_args()
    result = run_weekly(args)
    print(json.dumps(result, sort_keys=True))
    if result.get('status') == 'attention':
        raise SystemExit(2)


if __name__ == '__main__':
    main()
