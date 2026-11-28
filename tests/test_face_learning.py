"""Offline evaluator safety gates and repeatable snapshots."""
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np

from yaic.face_learning import _bucket, evaluate, snapshot_sha256


class FakeEmbedder:
    def __init__(self, vectors):
        self.vectors = vectors

    def get(self, data, *, quality):
        value = self.vectors.get(data)
        if value is None:
            return None
        array = np.asarray(value, dtype=np.float32)
        return array / np.linalg.norm(array)


def vector(x=0, y=0, extra=None, amount=0):
    result = [0.0] * 100
    result[0], result[1] = x, y
    if extra is not None:
        result[extra] = amount
    return result


def add_sample(conn, root, vectors, day, kind, index, embedding):
    content = f"{day}-{kind}-{index}".encode()
    vectors[content] = embedding
    key = hashlib.sha256(content).hexdigest()
    directory = root / key
    directory.mkdir()
    (directory / "image.jpg").write_bytes(content)
    timestamp = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() + 36000
    (directory / "result.json").write_text(json.dumps({"event_key": key, "image_file": "image.jpg",
                                                       "image_sha256": hashlib.sha256(content).hexdigest(),
                                                       "received_at": timestamp}))
    conn.execute("INSERT INTO labels VALUES(?,?,?,?,?,?,1)",
                 (key, kind, "alice" if kind == "known" else None, None, 1, timestamp))
    return key


def make_case(tmp_path, *, unknown_close=False):
    db = tmp_path / "feedback.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE labels(event_key TEXT PRIMARY KEY,truth_kind TEXT,true_identity TEXT,"
                 "predicted_identity TEXT,reviewer_id INTEGER,reviewed_at REAL,sample_saved INTEGER)")
    samples = tmp_path / "samples"
    samples.mkdir()
    faces = tmp_path / "faces"
    (faces / "alice").mkdir(parents=True)
    (faces / "alice" / "original.jpg").write_bytes(b"ref")
    vectors = {b"ref": vector(1)}
    days = {part: [] for part in ("candidate", "calibration", "validation")}
    date = datetime(2026, 1, 1)
    while any(len(items) < 2 for items in days.values()):
        day = date.date().isoformat()
        part = _bucket(day)
        if len(days[part]) < 2:
            days[part].append(day)
        date += timedelta(days=1)
    counter = 0
    for part, part_days in days.items():
        for day_index, day in enumerate(part_days):
            count = 1 if part == "candidate" else 5
            for i in range(count):
                known = vector(.7, .714, 2 + day_index, .2) if part == "candidate" else vector(.5, .75, 2 + counter, .433)
                add_sample(conn, samples, vectors, day, "known", i, known)
                unknown = vector(extra=50 + counter, amount=1)
                if unknown_close and part == "validation" and day_index == 1 and i == 0:
                    unknown = vector(.5, .75, 40, .433)
                add_sample(conn, samples, vectors, day, "unknown", i, unknown)
                counter += 1
    conn.commit()
    conn.close()
    return db, samples, faces, tmp_path / "output", FakeEmbedder(vectors), days


def run(args, **kwargs):
    return evaluate(*args[:4], embedder=args[4], min_free_bytes=0, **kwargs)


def test_candidate_improves_held_out_known_without_false_accepts(tmp_path):
    args = make_case(tmp_path)
    report = run(args)
    assert report["status"] == "candidate"
    assert report["validation"]["baseline"]["false_rejects"] == 10
    assert report["validation"]["candidate"]["false_rejects"] == 0
    assert report["validation"]["candidate"]["false_accepts"] == 0
    assert report["partition"]["validation"] == {"known": 10, "unknown": 10, "days": 2}
    assert (args[2] / "alice" / "original.jpg").read_bytes() == b"ref"
    assert len(list((args[2] / "alice").iterdir())) == 1
    assert len(list((next(args[3].iterdir()) / "faces" / "alice").iterdir())) == 3
    assert report["snapshot_sha256"] == snapshot_sha256(args[0], args[1], args[2], args[2])


def test_insufficient_held_out_labels_is_no_op(tmp_path):
    args = make_case(tmp_path)
    conn = sqlite3.connect(args[0])
    day = args[5]["validation"][0]
    start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()
    conn.execute("DELETE FROM labels WHERE reviewed_at >= ? AND reviewed_at < ? AND truth_kind='unknown'", (start, start + 86400))
    conn.commit()
    conn.close()
    assert run(args)["reason"] == "insufficient_held_out_data"


def test_empty_labels_short_circuit_before_model_work(tmp_path):
    args = make_case(tmp_path)
    conn = sqlite3.connect(args[0])
    conn.execute('DELETE FROM labels')
    conn.commit()
    conn.close()
    class ExplodingEmbedder:
        def get(self, *args, **kwargs):
            raise AssertionError('model must not run')
    report = evaluate(*args[:4], embedder=ExplodingEmbedder(), min_free_bytes=0)
    assert report['status'] == 'no_op'
    assert report['reason'] == 'insufficient_held_out_data'


def test_corrected_active_learned_reference_requests_attention(tmp_path):
    args = make_case(tmp_path)
    conn = sqlite3.connect(args[0])
    key = conn.execute("SELECT event_key FROM labels WHERE truth_kind='known' LIMIT 1").fetchone()[0]
    conn.execute('UPDATE labels SET truth_kind="unknown",true_identity=NULL WHERE event_key=?', (key,))
    conn.commit()
    conn.close()
    (args[2] / 'alice' / f'learned-{key}.jpg').write_bytes(b'ref')
    report = run(args)
    assert report['status'] == 'attention'
    assert report['reason'] == 'active_label_conflict'
    assert report['active_conflicts'] == 1


def test_unknown_false_accept_blocks_candidate(tmp_path):
    args = make_case(tmp_path, unknown_close=True)
    report = run(args)
    assert report["status"] == "no_op"
    assert report["reason"] == "false_accept_regression"


def test_tampered_sample_is_excluded(tmp_path):
    args = make_case(tmp_path)
    target = f"{args[5]['validation'][0]}-known-0".encode()
    sample = next(path for path in args[1].iterdir() if (path / "image.jpg").read_bytes() == target)
    (sample / "image.jpg").write_bytes(b"tampered")
    report = run(args)
    assert report["status"] == "no_op"
    assert report["input"]["invalid"] == 1


def test_gray_zone_blocks_candidate(tmp_path):
    args = make_case(tmp_path)
    args[4].vectors[f"{args[5]['validation'][0]}-known-0".encode()] = vector(.8, .6)
    assert run(args)["reason"] == "gray_zone_unmeasured"


def test_correction_excludes_old_learned_reference(tmp_path):
    args = make_case(tmp_path)
    canonical = tmp_path / "canonical"
    (canonical / "alice").mkdir(parents=True)
    (canonical / "alice" / "original.jpg").write_bytes(b"ref")
    old_key = hashlib.sha256(f"{args[5]['candidate'][0]}-known-0".encode()).hexdigest()
    (args[2] / "alice" / f"learned-{old_key}.jpg").write_bytes(b"old-learned")
    args[4].vectors[b"old-learned"] = vector(extra=99, amount=1)
    before = snapshot_sha256(args[0], args[1], args[2], canonical)
    conn = sqlite3.connect(args[0])
    conn.execute("UPDATE labels SET truth_kind='unknown',true_identity=NULL WHERE event_key=?", (old_key,))
    conn.commit()
    conn.close()
    assert snapshot_sha256(args[0], args[1], args[2], canonical) != before
    report = run(args, canonical_faces_dir=canonical)
    assert report["status"] == "attention"
    assert report["reason"] == "active_label_conflict"
    assert report["candidate_dir"] is None


def test_active_learned_requires_canonical_directory(tmp_path):
    args = make_case(tmp_path)
    (args[2] / "alice" / "learned-prior.jpg").write_bytes(b"prior")
    args[4].vectors[b"prior"] = vector(.7, .714, 2, .2)
    assert run(args)["reason"] == "active_label_conflict"


def test_new_train_day_keeps_existing_held_out_roles(tmp_path):
    args = make_case(tmp_path)
    first = run(args)
    assert first["status"] == "candidate"
    day = datetime(2026, 2, 1)
    while _bucket(day.date().isoformat()) != "candidate":
        day += timedelta(days=1)
    conn = sqlite3.connect(args[0])
    add_sample(conn, args[1], args[4].vectors, day.date().isoformat(), "known", 0, vector(.7, .714, 20, .2))
    conn.commit()
    conn.close()
    second = run(args)
    assert second["partition"]["validation"] == first["partition"]["validation"]
    assert second["partition"]["candidate"]["known"] == first["partition"]["candidate"]["known"] + 1


def test_unusable_original_not_copied(tmp_path):
    args = make_case(tmp_path)
    (args[2] / "alice" / "unusable.jpg").write_bytes(b"no-face")
    report = run(args)
    assert report["status"] == "candidate"
    assert report["gallery"]["canonical_skipped"] == 1
    assert not (next(args[3].iterdir()) / "faces" / "alice" / "unusable.jpg").exists()
    assert (args[2] / "alice" / "unusable.jpg").exists()


def test_noop_reports_pruned_without_deleting_kept_candidate(tmp_path):
    args = make_case(tmp_path)
    first = run(args)
    candidate = first["candidate_dir"]
    conn = sqlite3.connect(args[0])
    conn.execute("DELETE FROM labels WHERE truth_kind='unknown'")
    conn.commit()
    conn.close()
    for _ in range(18):
        assert run(args, keep_dirs=(candidate,))["status"] == "no_op"
    assert len(list(args[3].iterdir())) <= 16
    assert (next(path for path in args[3].iterdir() if str(path / "faces") == candidate) / "faces").is_dir()


def test_registry_identity_without_canonical_folder_can_be_candidate(tmp_path):
    args = make_case(tmp_path)
    conn = sqlite3.connect(args[0])
    conn.execute("CREATE TABLE identities(name TEXT PRIMARY KEY,name_key TEXT UNIQUE)")
    conn.execute("INSERT INTO identities VALUES('bob','bob')")
    conn.execute("UPDATE labels SET true_identity='bob' WHERE truth_kind='known'")
    conn.commit()
    conn.close()
    report = run(args)
    assert report["status"] == "candidate"
    assert report["registered_new_identities"] == 1
    assert report["validation"]["candidate"]["false_rejects"] == 0
    candidate = next(args[3].iterdir()) / "faces"
    assert len(list((candidate / "bob").iterdir())) == 2
    assert not (args[2] / "bob").exists()


def test_unregistered_identity_cannot_create_folder(tmp_path):
    args = make_case(tmp_path)
    conn = sqlite3.connect(args[0])
    conn.execute("UPDATE labels SET true_identity='bob' WHERE truth_kind='known'")
    conn.commit()
    conn.close()
    report = run(args)
    assert report["status"] == "no_op"
    assert report["candidate_dir"] is None


def test_registry_change_invalidates_snapshot(tmp_path):
    args = make_case(tmp_path)
    before = snapshot_sha256(args[0], args[1], args[2], args[2])
    conn = sqlite3.connect(args[0])
    conn.execute("CREATE TABLE identities(name TEXT PRIMARY KEY,name_key TEXT UNIQUE)")
    conn.execute("INSERT INTO identities VALUES('bob','bob')")
    conn.commit()
    conn.close()
    assert snapshot_sha256(args[0], args[1], args[2], args[2]) != before


def test_pending_new_identity_does_not_block_existing_improvement(tmp_path):
    args = make_case(tmp_path)
    conn = sqlite3.connect(args[0])
    conn.execute("CREATE TABLE identities(name TEXT PRIMARY KEY,name_key TEXT UNIQUE)")
    conn.execute("INSERT INTO identities VALUES('bob','bob')")
    selected = [args[5]["candidate"][0]] + args[5]["calibration"] + args[5]["validation"]
    for index, day in enumerate(selected):
        content = f"{day}-known-0".encode()
        key = hashlib.sha256(content).hexdigest()
        conn.execute("UPDATE labels SET true_identity='bob' WHERE event_key=?", (key,))
        args[4].vectors[content] = vector(extra=80 + index, amount=1)
    conn.commit()
    conn.close()
    report = run(args)
    assert report["status"] == "candidate"
    assert report["pending_new_identities"] == 1
    assert report["registered_new_identities"] == 0
    candidate = next(args[3].iterdir()) / "faces"
    assert (candidate / "alice").is_dir()
    assert not (candidate / "bob").exists()
