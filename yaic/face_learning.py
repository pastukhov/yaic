"""Offline, conservative candidate-gallery evaluation. Never touches ChromaDB."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import numpy as np


_KEY = re.compile(r"[0-9a-f]{64}\Z")
_EXTS = {".jpg", ".jpeg", ".png"}


@dataclass(frozen=True)
class Sample:
    key: str
    day: str
    kind: str
    identity: str | None
    image: Path
    embedding: np.ndarray


class Embedder:
    """Use the same buffalo_l InsightFace embedding as FaceRecognizer."""

    def __init__(self) -> None:
        from insightface.app import FaceAnalysis

        self.model = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
        self.model.prepare(ctx_id=-1)

    def get(self, data: bytes, *, quality: bool) -> np.ndarray | None:
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return None
        faces = self.model.get(image)
        if not faces or (quality and len(faces) != 1):
            return None
        face = max(faces, key=lambda f: max(0, f.bbox[2] - f.bbox[0]) * max(0, f.bbox[3] - f.bbox[1]))
        if quality:
            x1, y1, x2, y2 = [int(v) for v in face.bbox[:4]]
            if min(x2 - x1, y2 - y1) < 50:
                return None
            crop = image[max(0, y1):min(image.shape[0], y2), max(0, x1):min(image.shape[1], x2)]
            if crop.size == 0:
                return None
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            if not 35 <= gray.mean() <= 220 or cv2.Laplacian(gray, cv2.CV_64F).var() < 30:
                return None
        emb = np.asarray(face.embedding, dtype=np.float32)
        norm = np.linalg.norm(emb)
        return emb / norm if norm > 0 else None


def _safe_identity(name: str) -> bool:
    return bool(name and name not in {".", ".."} and "/" not in name and "\\" not in name and "\x00" not in name)


def _bucket(day: str) -> str:
    """A day keeps the same role in every weekly run."""
    return ("candidate", "calibration", "validation")[int.from_bytes(hashlib.sha256(day.encode()).digest()[:4], "big") % 3]


def _registry_names(db: Path) -> set[str]:
    """Only explicit, durable human-approved identities may create new folders."""
    with sqlite3.connect(f"file:{Path(db).resolve()}?mode=ro", uri=True) as conn:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities'").fetchone()
        if not present:
            return set()
        return {name for (name,) in conn.execute("SELECT name FROM identities") if _safe_identity(name)}


def _read_samples(db: Path, root: Path, embedder: Embedder, max_samples: int, max_bytes: int,
                  zone: ZoneInfo) -> tuple[list[Sample], dict[str, int], str]:
    counts = {"labels": 0, "invalid": 0, "unusable": 0, "quality_rejected": 0}
    samples = []
    total = 0
    digest = hashlib.sha256()
    conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT event_key,truth_kind,true_identity,predicted_identity,reviewer_id,reviewed_at,sample_saved FROM labels WHERE sample_saved=1 ORDER BY event_key LIMIT ?", (max_samples + 1,)).fetchall()
    finally:
        conn.close()
    if len(rows) > max_samples:
        raise ValueError("sample limit exceeded")
    for key, kind, identity, predicted, reviewer, reviewed, saved in rows:
        counts["labels"] += 1
        digest.update(json.dumps([key, kind, identity, predicted, reviewer, reviewed, saved], ensure_ascii=False).encode())
        if kind == "unusable":
            counts["unusable"] += 1
            continue
        if not isinstance(key, str) or not _KEY.fullmatch(key) or kind not in {"known", "unknown"} or (kind == "known" and not isinstance(identity, str)):
            counts["invalid"] += 1
            continue
        directory = root / key
        manifest = directory / "result.json"
        if directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            counts["invalid"] += 1
            continue
        try:
            data = manifest.read_bytes()
            info = json.loads(data)
            filename = info.get("image_file")
            image = directory / filename if filename in {"image.jpg", "image.png"} else None
            if info.get("event_key") != key or image is None or image.is_symlink() or not image.is_file():
                raise ValueError("sample metadata mismatch")
            content = image.read_bytes()
            digest.update(hashlib.sha256(data).digest())
            digest.update(hashlib.sha256(content).digest())
            total += len(data) + len(content)
            if total > max_bytes:
                raise ValueError("sample byte limit exceeded")
            if hashlib.sha256(content).hexdigest() != info.get("image_sha256"):
                raise ValueError("sample hash mismatch")
            day = datetime.fromtimestamp(float(info["received_at"]), tz=zone).date().isoformat()
        except (OSError, ValueError, TypeError, KeyError, OverflowError, json.JSONDecodeError):
            counts["invalid"] += 1
            continue
        embedding = embedder.get(content, quality=True)
        if embedding is None:
            counts["quality_rejected"] += 1
            continue
        samples.append(Sample(key, day, kind, identity if kind == "known" else None, image, embedding))
    return samples, counts, digest.hexdigest()


def _gallery(root: Path, embedder: Embedder, max_images: int, max_bytes: int) -> tuple[list[tuple[str, np.ndarray]], list[Path], int, str, int, int]:
    references, paths, size = [], [], 0
    digest = hashlib.sha256()
    skipped = learned = 0
    if not root.is_dir() or root.is_symlink():
        raise ValueError("active gallery must be a real directory")
    for identity_dir in sorted(root.iterdir()):
        if identity_dir.is_symlink() or not identity_dir.is_dir() or not _safe_identity(identity_dir.name):
            raise ValueError("unsafe gallery entry")
        for path in sorted(identity_dir.iterdir()):
            if path.is_symlink() or not path.is_file():
                raise ValueError("unsafe gallery file")
            if path.suffix.lower() not in _EXTS:
                continue
            paths.append(path)
            if len(paths) > max_images:
                raise ValueError("gallery image limit exceeded")
            data = path.read_bytes()
            digest.update(str(path.relative_to(root)).encode())
            digest.update(hashlib.sha256(data).digest())
            size += len(data)
            if size > max_bytes:
                raise ValueError("gallery byte limit exceeded")
            embedding = embedder.get(data, quality=False)
            if embedding is not None:
                references.append((identity_dir.name, embedding))
            else:
                skipped += 1
            if path.name.startswith("learned-"):
                learned += 1
    return references, paths, size, digest.hexdigest(), skipped, learned


def _retired_provenance(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retired_review_labels'",
    ).fetchone()
    if not present:
        return []
    return conn.execute(
        "SELECT event_key, true_identity, image_sha256 FROM retired_review_labels ORDER BY event_key",
    ).fetchall()


def snapshot_sha256(db: Path, sample_root: Path, active_faces_dir: Path,
                    canonical_faces_dir: Path) -> str:
    """Cheap pre-promotion recheck of labels, sample files, and both galleries."""
    digest = hashlib.sha256()
    conn = sqlite3.connect(f"file:{Path(db).resolve()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT event_key,truth_kind,true_identity,predicted_identity,reviewer_id,reviewed_at,sample_saved FROM labels ORDER BY event_key").fetchall()
        has_registry = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities'").fetchone()
        identities = conn.execute("SELECT name,name_key FROM identities ORDER BY name").fetchall() if has_registry else []
        retired = _retired_provenance(conn)
    finally:
        conn.close()
    digest.update(json.dumps(identities, ensure_ascii=False, separators=(",", ":")).encode())
    if retired:
        digest.update(json.dumps(retired, ensure_ascii=False, separators=(",", ":")).encode())
    for row in rows:
        digest.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
        key = row[0]
        if row[-1] and isinstance(key, str) and _KEY.fullmatch(key):
            directory = Path(sample_root) / key
            if directory.is_symlink():
                raise ValueError("unsafe sample directory")
            manifest = directory / "result.json"
            if not manifest.is_file() or manifest.is_symlink():
                digest.update(b"missing-manifest")
                continue
            data = manifest.read_bytes()
            digest.update(hashlib.sha256(data).digest())
            try:
                filename = json.loads(data).get("image_file")
            except (ValueError, TypeError):
                filename = None
            if filename in {"image.jpg", "image.png"}:
                image = directory / filename
                digest.update(hashlib.sha256(image.read_bytes()).digest() if image.is_file() and not image.is_symlink() else b"missing-image")
    for role, root in (("active", Path(active_faces_dir)), ("canonical", Path(canonical_faces_dir))):
        if root.is_symlink() or not root.is_dir():
            raise ValueError("unsafe gallery directory")
        digest.update(role.encode())
        for path in sorted(root.glob("*/*")):
            if path.is_symlink() or not path.is_file():
                raise ValueError("unsafe gallery file")
            if path.suffix.lower() in _EXTS:
                digest.update(str(path.relative_to(root)).encode())
                digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _active_label_conflicts(db: Path, faces_dir: Path) -> int:
    with sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True) as conn:
        labels = {key: (kind, identity, saved) for key, kind, identity, saved in
                  conn.execute("SELECT event_key,truth_kind,true_identity,sample_saved FROM labels")}
        retired = {key: (identity, digest) for key, identity, digest in _retired_provenance(conn)}
    conflicts = 0
    for path in faces_dir.glob("*/learned-*"):
        if path.suffix.lower() not in _EXTS:
            continue
        key = path.stem.removeprefix("learned-")
        if not _KEY.fullmatch(key) or path.is_symlink() or not path.is_file():
            conflicts += 1
        elif key in labels:
            conflicts += labels[key] != ("known", path.parent.name, 1)
        elif key in retired:
            identity, digest = retired[key]
            conflicts += identity != path.parent.name or hashlib.sha256(path.read_bytes()).hexdigest() != digest
        else:
            conflicts += 1
    return conflicts


def _version_bytes(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file() and not path.is_symlink())


def _prune_versions(root: Path, *, required: int, max_bytes: int,
                    keep_dirs: tuple[Path, ...] | None) -> bool:
    versions = sorted(path for path in root.iterdir() if path.is_dir())
    kept = {Path(path).resolve().parent if Path(path).name == "faces" else Path(path).resolve()
            for path in (keep_dirs or ())}
    for path in versions:
        if path.resolve() in kept or not (path / "report.json").is_file():
            continue
        if (path / "faces").exists() and keep_dirs is None:
            continue
        if len(versions) < 16 and sum(_version_bytes(v) for v in versions) + required <= max_bytes:
            break
        shutil.rmtree(path)
        versions.remove(path)
    return len(versions) < 16 and sum(_version_bytes(v) for v in versions) + required <= max_bytes


def _score(samples: list[Sample], refs: list[tuple[str, np.ndarray]], high: float, low: float) -> dict[str, int]:
    result = {"known": 0, "unknown": 0, "false_rejects": 0, "false_accepts": 0, "gray_zone": 0}
    for sample in samples:
        result[sample.kind] += 1
        if refs:
            name, similarity = max(((name, float(np.dot(sample.embedding, emb))) for name, emb in refs), key=lambda pair: pair[1])
        else:
            name, similarity = None, -1.0
        if low <= similarity < high:
            result["gray_zone"] += 1
            continue
        predicted = name if similarity >= high else None
        if sample.kind == "known" and predicted != sample.identity:
            result["false_rejects"] += 1
        if predicted is not None and (sample.kind == "unknown" or predicted != sample.identity):
            result["false_accepts"] += 1
    return result


def evaluate(db: Path, sample_root: Path, faces_dir: Path, output_root: Path, *, high: float = 0.85, low: float = 0.60,
             max_samples: int = 1000, max_sample_bytes: int = 128 * 1024 * 1024,
             max_gallery_images: int = 500, max_gallery_bytes: int = 128 * 1024 * 1024,
             min_free_bytes: int = 512 * 1024 * 1024, embedder: Embedder | None = None,
             canonical_faces_dir: Path | None = None, local_timezone: str = "Europe/Moscow",
             min_known: int = 10, min_unknown: int = 10,
             max_output_bytes: int = 1024 * 1024 * 1024,
             keep_dirs: tuple[Path, ...] | None = None) -> dict:
    """Write a bounded private report; return candidate path only after all gates pass."""
    if not 0 <= low < high <= 1:
        raise ValueError("invalid production thresholds")
    if min_free_bytes < 0 or max_output_bytes <= 0 or min_known < 1 or min_unknown < 1:
        raise ValueError("invalid evaluation limits")
    db, sample_root, faces_dir, output_root = map(Path, (db, sample_root, faces_dir, output_root))
    canonical_faces_dir = Path(canonical_faces_dir) if canonical_faces_dir else faces_dir
    zone = ZoneInfo(local_timezone)
    if (output_root.is_symlink() or output_root.resolve() == faces_dir.resolve()
            or output_root.resolve().is_relative_to(faces_dir.resolve())
            or faces_dir.resolve().is_relative_to(output_root.resolve())
            or output_root.resolve() == canonical_faces_dir.resolve()
            or output_root.resolve().is_relative_to(canonical_faces_dir.resolve())
            or canonical_faces_dir.resolve().is_relative_to(output_root.resolve())):
        raise ValueError("output must be separate from active gallery")
    output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(output_root, 0o700)
    if keep_dirs is not None:
        for path in keep_dirs:
            if not Path(path).resolve().is_relative_to(output_root.resolve()):
                raise ValueError("keep-dir must be inside output-root")
    if not _prune_versions(output_root, required=max_gallery_bytes, max_bytes=max_output_bytes, keep_dirs=keep_dirs):
        raise ValueError("output version or byte limit exceeded; archive old versions first")
    run = output_root / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:12])
    run.mkdir(mode=0o700)
    report = {"schema_version": 1, "status": "no_op", "reason": "insufficient_data",
              "candidate_dir": None, "report_path": str(run / "report.json")}
    try:
        report["snapshot_sha256"] = snapshot_sha256(db, sample_root, faces_dir, canonical_faces_dir)
        conflicts = _active_label_conflicts(db, faces_dir)
        if conflicts:
            report.update(status="attention", reason="active_label_conflict",
                          active_conflicts=conflicts)
            return report
        with sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True) as conn:
            available = dict(conn.execute(
                "SELECT truth_kind,count(*) FROM labels WHERE sample_saved=1 GROUP BY truth_kind"))
        report["available_labels"] = {kind: int(available.get(kind, 0)) for kind in ("known", "unknown")}
        if (available.get("known", 0) < 2 * min_known + 1 or
                available.get("unknown", 0) < 2 * min_unknown + 1):
            report["reason"] = "insufficient_held_out_data"
            return report
        model = embedder or Embedder()
        samples, counts, _ = _read_samples(db, sample_root, model, max_samples, max_sample_bytes, zone)
        report["input"] = counts
        refs, active_paths, _, _, active_skipped, active_learned = _gallery(faces_dir, model, max_gallery_images, max_gallery_bytes)
        canonical_refs, originals, _, _, canonical_skipped, canonical_learned = _gallery(canonical_faces_dir, model, max_gallery_images, max_gallery_bytes)
        report["gallery"] = {"active_images": len(active_paths), "active_embedded": len(refs),
                             "active_learned": active_learned, "active_skipped": active_skipped,
                             "canonical_images": len(originals), "canonical_skipped": canonical_skipped}
        if canonical_learned or (active_learned and canonical_faces_dir.resolve() == faces_dir.resolve()):
            report["reason"] = "canonical_originals_required"
            return report
        if not refs or not canonical_refs:
            return report
        partition = {name: [s for s in samples if _bucket(s.day) == name]
                     for name in ("candidate", "calibration", "validation")}
        # Exclude any sample matching an existing reference or another day.
        all_samples = sum(partition.values(), [])
        duplicates = set()
        for i, sample in enumerate(all_samples):
            if any(float(np.dot(sample.embedding, emb)) >= 0.995 for _, emb in canonical_refs):
                duplicates.add(sample.key)
            if _bucket(sample.day) != "candidate" and any(float(np.dot(sample.embedding, emb)) >= 0.995 for _, emb in refs):
                duplicates.add(sample.key)
            for other in all_samples[i + 1:]:
                if sample.key != other.key and float(np.dot(sample.embedding, other.embedding)) >= 0.995:
                    duplicates.update((sample.key, other.key))
        partition = {name: [s for s in items if s.key not in duplicates] for name, items in partition.items()}
        report["partition"] = {name: {"known": sum(s.kind == "known" for s in items), "unknown": sum(s.kind == "unknown" for s in items), "days": len({s.day for s in items})} for name, items in partition.items()}
        report["duplicates_excluded"] = len(duplicates)
        if any(not {s.kind for s in items} == {"known", "unknown"} for items in partition.values()):
            return report
        active_names = {name for name, _ in refs}
        for part in ("calibration", "validation"):
            items = partition[part]
            if (sum(s.kind == "known" for s in items) < min_known
                    or sum(s.kind == "unknown" for s in items) < min_unknown
                    or len({s.day for s in items}) < 2
                    or (len(active_names) > 1 and len({s.identity for s in items if s.kind == "known"}) < 2)):
                report["reason"] = "insufficient_held_out_data"
                return report
        registered = _registry_names(db)
        additions = [s for s in partition["candidate"] if s.kind == "known" and _safe_identity(s.identity or "")
                     and ((canonical_faces_dir / str(s.identity)).is_dir() or s.identity in registered)]
        new_names = {s.identity for s in additions
                     if not (canonical_faces_dir / str(s.identity)).is_dir()}
        pending = set()
        for identity in new_names:
            for part in ("calibration", "validation"):
                confirmed = [s for s in partition[part] if s.kind == "known" and s.identity == identity]
                if len(confirmed) < 3 or len({s.day for s in confirmed}) < 2:
                    pending.add(identity)
                    break
        additions = [s for s in additions if s.identity not in pending]
        report["pending_new_identities"] = len(pending)
        report["registered_new_identities"] = len({s.identity for s in additions
                                                    if not (canonical_faces_dir / str(s.identity)).is_dir()})
        usable_originals = [p for p in originals if any(name == p.parent.name for name, emb in canonical_refs)]
        # Keep only original photos that the production detector can index.
        usable_originals = [p for p in usable_originals if model.get(p.read_bytes(), quality=False) is not None]
        original_bytes = sum(p.stat().st_size for p in usable_originals)
        report["gallery"]["canonical_copied"] = len(usable_originals)
        if not additions or len(usable_originals) + len(additions) > max_gallery_images:
            return report
        added_bytes = sum(s.image.stat().st_size for s in additions)
        if original_bytes + added_bytes > max_gallery_bytes or shutil.disk_usage(output_root).free < original_bytes + added_bytes + min_free_bytes:
            report["reason"] = "storage_limit"
            return report
        if not _prune_versions(output_root, required=original_bytes + added_bytes,
                               max_bytes=max_output_bytes, keep_dirs=keep_dirs):
            report["reason"] = "output_budget"
            return report
        proposed = canonical_refs + [(s.identity, s.embedding) for s in additions]
        for part in ("calibration", "validation"):
            baseline = _score(partition[part], refs, high, low)
            candidate = _score(partition[part], proposed, high, low)
            report[part] = {"baseline": baseline, "candidate": candidate}
            if baseline["gray_zone"] or candidate["gray_zone"]:
                report["reason"] = "gray_zone_unmeasured"
                return report
            if candidate["false_accepts"] > baseline["false_accepts"]:
                report["reason"] = "false_accept_regression"
                return report
            if candidate["false_rejects"] > baseline["false_rejects"]:
                report["reason"] = "false_reject_regression"
                return report
        if report["validation"]["candidate"]["false_rejects"] >= report["validation"]["baseline"]["false_rejects"]:
            report["reason"] = "no_validation_improvement"
            return report
        staging = run / ".building"
        staging.mkdir(mode=0o700)
        try:
            for original in usable_originals:
                dest = staging / original.parent.name
                dest.mkdir(mode=0o700, exist_ok=True)
                shutil.copy2(original, dest / original.name)
            for sample in additions:
                dest = staging / str(sample.identity)
                dest.mkdir(mode=0o700, exist_ok=True)
                shutil.copy2(sample.image, dest / f"learned-{sample.key}{sample.image.suffix.lower()}")
            candidate_dir = run / "faces"
            staging.rename(candidate_dir)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        report.update(status="candidate", reason="validated", candidate_dir=str(candidate_dir))
        return report
    finally:
        (run / "report.json").write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
        os.chmod(run / "report.json", 0o600)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("feedback-db", "sample-root", "faces-dir"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--canonical-faces-dir", type=Path)
    parser.add_argument("--local-timezone", default="Europe/Moscow")
    parser.add_argument("--snapshot-only", action="store_true")
    parser.add_argument("--min-free-bytes", type=int, default=512 * 1024 * 1024)
    parser.add_argument("--max-output-bytes", type=int, default=1024 * 1024 * 1024)
    parser.add_argument("--keep-dir", type=Path, action="append")
    parser.add_argument("--high", type=float, default=0.85)
    parser.add_argument("--low", type=float, default=0.60)
    args = parser.parse_args()
    canonical = args.canonical_faces_dir or args.faces_dir
    if args.snapshot_only:
        result = {"snapshot_sha256": snapshot_sha256(args.feedback_db, args.sample_root, args.faces_dir, canonical)}
    else:
        if args.output_root is None:
            parser.error("--output-root is required unless --snapshot-only is set")
        result = evaluate(args.feedback_db, args.sample_root, args.faces_dir, args.output_root,
                          canonical_faces_dir=canonical, local_timezone=args.local_timezone,
                          high=args.high, low=args.low, min_free_bytes=args.min_free_bytes,
                          max_output_bytes=args.max_output_bytes,
                          keep_dirs=tuple(args.keep_dir) if args.keep_dir else None)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
