"""Private archive and transactional MQTT identity review receipts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path

from .config import Config

REVIEW_TOPIC = "yaic/+/identity/review"
_KEY = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_MAX_COMMAND_BYTES = 4096
_MAX_RECEIPTS = 100_000
_MAX_RETIRED_LABELS = 2048
_PROVENANCE_GRACE = 24 * 60 * 60
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}


def review_topic(source: str) -> str:
    return f"yaic/{source}/identity/review"


def review_source(topic: str) -> str | None:
    match = re.fullmatch(r"yaic/([^/+#\x00]+)/identity/review", topic)
    return match[1] if match and match[1].strip() == match[1] else None


def _identity(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = " ".join(unicodedata.normalize("NFC", value).split())
    if (not name or len(name) > 64 or name.startswith(".") or name.endswith(".")
            or "/" in name or "\\" in name
            or any(unicodedata.category(char).startswith("C") for char in name)
            or len(name.encode("utf-8")) > 128):
        return None
    return name


def _write(path: Path, data: bytes) -> None:
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class IdentityReview:
    def __init__(self, config: Config) -> None:
        self.root = Path(config.identity_review_dir)
        self.samples = self.root / "samples"
        self.database = self.root / "feedback.sqlite3"
        self.faces = Path(config.faces_dir)
        self.sources = frozenset(config.identity_review_sources)
        if any(review_source(review_topic(source)) != source for source in self.sources):
            raise ValueError("identity review sources must be exact source names")
        self.subscriptions = tuple(review_topic(source) for source in sorted(self.sources)) or (REVIEW_TOPIC,)
        self.max_bytes = config.identity_review_max_bytes
        self.max_samples = config.identity_review_max_samples
        self.max_frame_bytes = config.identity_review_max_frame_bytes
        self.min_free_bytes = config.identity_review_min_free_bytes
        self.ttl = config.identity_review_ttl_seconds
        self.ack_topic = config.identity_review_ack_topic
        if not self.ack_topic or any(c in self.ack_topic for c in "+#\x00"):
            raise ValueError("identity review acknowledgment topic must be an exact MQTT topic")
        if min(self.max_bytes, self.max_samples, self.max_frame_bytes, self.ttl) <= 0 or self.min_free_bytes < 0:
            raise ValueError("invalid identity review storage limits")
        for directory in (self.root, self.samples):
            if directory.is_symlink():
                raise ValueError("identity review directory cannot be a symlink")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory.chmod(0o700)
        if self.database.is_symlink():
            raise ValueError("identity review database cannot be a symlink")
        with closing(sqlite3.connect(self.database)) as db:
            self.database.chmod(0o600)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS samples (
                    event_key TEXT PRIMARY KEY, source TEXT NOT NULL,
                    received_at REAL NOT NULL, size INTEGER NOT NULL,
                    predicted_identity TEXT, revision INTEGER NOT NULL DEFAULT 0,
                    image_sha256 TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS labels (
                    event_key TEXT PRIMARY KEY, truth_kind TEXT NOT NULL,
                    true_identity TEXT, predicted_identity TEXT,
                    reviewer_id INTEGER, reviewed_at REAL NOT NULL,
                    sample_saved INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS identities (
                    name TEXT PRIMARY KEY, name_key TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS retired_review_labels (
                    event_key TEXT PRIMARY KEY, true_identity TEXT NOT NULL,
                    image_sha256 TEXT NOT NULL, retained_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS receipts (
                    feedback_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL, received_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS receipts_by_time ON receipts(received_at);
            """)
        with self._transaction() as db:
            now = time.time()
            self._prune(db, now)
            self._prune_provenance(db, now)
            known = {key for (key,) in db.execute("SELECT event_key FROM samples")}
            for path in self.samples.iterdir():
                if (_KEY.fullmatch(path.name.removesuffix(".writing")) and path.name not in known
                        and not path.is_symlink() and path.is_dir()):
                    shutil.rmtree(path)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.database, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _prune(self, db: sqlite3.Connection, now: float) -> bool:
        cutoff = now - self.ttl
        db.execute("DELETE FROM receipts WHERE received_at <= ?", (cutoff,))
        expired = db.execute("SELECT event_key FROM samples WHERE received_at <= ?", (cutoff,)).fetchall()
        if expired:
            db.execute("""
                INSERT INTO retired_review_labels(event_key, true_identity, image_sha256, retained_at)
                SELECT samples.event_key, labels.true_identity, samples.image_sha256, ?
                FROM samples JOIN labels USING(event_key)
                WHERE samples.received_at <= ? AND labels.truth_kind = 'known'
            """, (now, cutoff))
            db.executemany("DELETE FROM labels WHERE event_key = ?", expired)
            db.executemany("DELETE FROM samples WHERE event_key = ?", expired)
            db.execute("DELETE FROM identities WHERE NOT EXISTS "
                       "(SELECT 1 FROM labels WHERE true_identity = identities.name)")
            for (key,) in expired:
                path = self.samples / key
                if path.exists():
                    shutil.rmtree(path)
        return bool(expired)

    def _prune_provenance(self, db: sqlite3.Connection, now: float) -> None:
        retired = db.execute(
            "SELECT event_key FROM retired_review_labels ORDER BY retained_at DESC, event_key",
        ).fetchall()
        if not retired:
            return
        active = {
            path.stem.removeprefix("learned-")
            for path in self.faces.glob("*/learned-*")
            if path.suffix.lower() in _IMAGE_EXTENSIONS
            and not path.is_symlink() and path.is_file()
        }
        kept_active = [row for row in retired if row[0] in active]
        inactive = [row for row in retired if row[0] not in active]
        db.executemany("UPDATE retired_review_labels SET retained_at = ? WHERE event_key = ?",
                       ((now, key) for (key,) in kept_active))
        db.execute("DELETE FROM retired_review_labels WHERE retained_at <= ?", (now - _PROVENANCE_GRACE,))
        # Prefer the currently mounted gallery, then recently retired labels.
        excess = (kept_active + inactive)[_MAX_RETIRED_LABELS:]
        db.executemany("DELETE FROM retired_review_labels WHERE event_key = ?", excess)

    def prune(self) -> None:
        with self._transaction() as db:
            now = time.time()
            self._prune(db, now)
            self._prune_provenance(db, now)

    def supports_source(self, source: str) -> bool:
        return not self.sources or source in self.sources

    def archive(self, key: str, source: str, image: bytes, result: dict) -> bool:
        if (not self.supports_source(source) or not image or len(image) > self.max_frame_bytes
                or review_source(review_topic(source)) is None):
            return False
        if image.startswith(b"\xff\xd8\xff"):
            filename = "image.jpg"
        elif image.startswith(b"\x89PNG\r\n\x1a\n"):
            filename = "image.png"
        else:
            return False
        now = time.time()
        image_sha256 = hashlib.sha256(image).hexdigest()
        manifest = json.dumps({
            "event_key": key, "image_file": filename, "received_at": now,
            "image_sha256": image_sha256,
        }, separators=(",", ":")).encode()
        size = len(image) + len(manifest)
        person = result.get("person")
        predicted = _identity(person.get("identity")) if isinstance(person, dict) else None
        target = self.samples / key
        staging = self.samples / (key + ".writing")
        try:
            with self._transaction() as db:
                if self._prune(db, now):
                    self._prune_provenance(db, now)
                used_samples, used_bytes = db.execute("SELECT count(*), coalesce(sum(size), 0) FROM samples").fetchone()
                if (used_samples >= self.max_samples or used_bytes + size > self.max_bytes
                        or shutil.disk_usage(self.samples).free < size + self.min_free_bytes):
                    return False
                staging.mkdir(mode=0o700)
                _write(staging / filename, image)
                _write(staging / "result.json", manifest)
                _sync_directory(staging)
                staging.rename(target)
                _sync_directory(self.samples)
                db.execute("INSERT INTO samples(event_key, source, received_at, size, predicted_identity, image_sha256) "
                           "VALUES(?, ?, ?, ?, ?, ?)", (key, source, now, size, predicted, image_sha256))
        except (OSError, sqlite3.Error):
            shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(target, ignore_errors=True)
            raise
        return True

    def apply(self, source: str, payload: bytes, *,
              response_topic: str | None = None, correlation_data: bytes | None = None) -> dict | None:
        if not self.supports_source(source) or len(payload) > _MAX_COMMAND_BYTES:
            return None
        try:
            command = json.loads(payload)
        except (ValueError, RecursionError):
            return None
        if not isinstance(command, dict):
            return None
        if response_topic is not None or correlation_data is not None:
            if response_topic != self.ack_topic or not isinstance(correlation_data, bytes) or len(correlation_data) > 128:
                return None
            try:
                native_id = correlation_data.decode("utf-8")
            except UnicodeError:
                return None
            if (command.get("ack_to", response_topic) != response_topic
                    or command.get("feedback_id", native_id) != native_id):
                return None
            command.update(ack_to=response_topic, feedback_id=native_id)
        if command.get("ack_to") != self.ack_topic:
            return None
        feedback_id, key, revision = (command.get(field) for field in ("feedback_id", "sample_id", "revision"))
        if not isinstance(feedback_id, str) or not _ID.fullmatch(feedback_id):
            return None
        if not isinstance(key, str) or not _ID.fullmatch(key) or type(revision) is not int:
            return None
        ack = {"feedback_id": feedback_id, "sample_id": key, "revision": revision}
        label = command.get("label")
        kind = label.get("kind") if isinstance(label, dict) else None
        identity = _identity(label.get("name")) if kind == "known" else None
        valid_label = ((kind == "known" and identity is not None)
                       or (kind in ("unknown", "unusable") and "name" not in label))
        fingerprint = hashlib.sha256(json.dumps(
            [source, key, revision, label], sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        now = time.time()
        with self._transaction() as db:
            db.execute("DELETE FROM receipts WHERE received_at <= ?", (now - self.ttl,))
            cached = db.execute("SELECT fingerprint, status FROM receipts WHERE feedback_id = ?", (feedback_id,)).fetchone()
            if cached:
                return {**ack, "status": cached[1] if fingerprint == cached[0] else "invalid"}
            if db.execute("SELECT count(*) FROM receipts").fetchone()[0] >= _MAX_RECEIPTS:
                raise RuntimeError("identity review receipt limit reached")
            status = "invalid"
            if valid_label and _KEY.fullmatch(key) and 1 <= revision <= 2**63 - 1:
                status = self._apply_label(db, source, key, revision, kind, identity, now)
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (feedback_id, fingerprint, status, now))
        return {**ack, "status": status}

    def _apply_label(self, db, source, key, revision, kind, identity, now):
        sample = db.execute("SELECT source, revision, predicted_identity, received_at "
                            "FROM samples WHERE event_key = ?", (key,)).fetchone()
        if sample is None:
            return "sample_expired"
        stored_source, current_revision, predicted, received_at = sample
        if stored_source != source:
            return "invalid"
        directory = self.samples / key
        if (received_at <= now - self.ttl or not (directory / "result.json").is_file()
                or not any((directory / filename).is_file() for filename in ("image.jpg", "image.png"))):
            return "sample_expired"
        if revision <= current_revision:
            return "stale"
        if identity:
            name_key = identity.casefold()
            db.execute("INSERT OR IGNORE INTO identities VALUES (?, ?)", (identity, name_key))
            identity = db.execute("SELECT name FROM identities WHERE name_key = ?", (name_key,)).fetchone()[0]
        db.execute("INSERT INTO labels VALUES (?, ?, ?, ?, NULL, ?, 1) "
                   "ON CONFLICT(event_key) DO UPDATE SET truth_kind=excluded.truth_kind, "
                   "true_identity=excluded.true_identity, reviewed_at=excluded.reviewed_at",
                   (key, kind, identity, predicted, now))
        db.execute("UPDATE samples SET revision = ? WHERE event_key = ?", (revision, key))
        if identity or current_revision:
            db.execute("DELETE FROM identities WHERE NOT EXISTS "
                       "(SELECT 1 FROM labels WHERE true_identity = identities.name)")
        return "applied"
