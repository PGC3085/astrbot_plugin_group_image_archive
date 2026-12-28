"""SQLite-backed image archive store with daily subfolders and two-stage deduplication."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    from .config import ArchiveConfig
    from .dedup import ImageFingerprint, compute_fingerprint, is_perceptual_match
except ImportError:  # pragma: no cover - offline flat import
    from config import ArchiveConfig  # type: ignore[import-not-found]
    from dedup import ImageFingerprint, compute_fingerprint, is_perceptual_match  # type: ignore[import-not-found]


_SAFE_TOKEN_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_IMAGE_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".heic", ".heif"}
)


def _sanitize_token(value: str, *, fallback: str = "unknown", max_len: int = 32) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", str(value or "").strip()).strip("_")
    if not cleaned:
        return fallback
    return cleaned[:max_len]


@dataclass(frozen=True)
class ImageMetadata:
    """Contextual metadata for a captured group image."""

    group_id: str
    platform: str = ""
    sender_id: str = ""
    sender_name: str = ""
    message_id: str = ""
    source: str = "message"
    timestamp: float | None = None


@dataclass(frozen=True)
class SaveResult:
    """Outcome of attempting to archive one image."""

    status: str  # "saved" | "duplicate_exact" | "duplicate_perceptual" | "skipped_filter"
    saved_path: Path | None = None
    original_path: Path | None = None
    reason: str = ""
    dhash_distance: int | None = None
    phash_distance: int | None = None
    fingerprint: ImageFingerprint | None = None


@dataclass(frozen=True)
class ArchiveStats:
    """Aggregate statistics from the SQLite archive index."""

    total_saved: int
    today_saved: int
    today_date: str
    total_duplicate_hits: int
    exact_duplicate_hits: int
    perceptual_duplicate_hits: int
    total_bytes: int
    storage_dir: Path


@dataclass(frozen=True)
class DedupScanReport:
    """Summary returned by scanning an existing directory for duplicates."""

    scanned_files: int
    newly_indexed: int
    duplicate_files: list[tuple[Path, Path, str]]
    removed_or_moved: int
    applied: bool


@dataclass
class _PerceptualEntry:
    image_id: int
    sha256: str
    dhash: int
    phash: int
    width: int
    height: int
    is_animated: bool
    frame_count: int
    date_dir: str
    group_id: str
    rel_path: str


class ImageArchiveStore:
    """Thread-safe SQLite index and daily-subfolder filesystem store."""

    def __init__(self, config: ArchiveConfig) -> None:
        self.config = config
        self._tz = config.resolve_zoneinfo()
        self._lock = threading.RLock()
        self.config.storage_dir.mkdir(parents=True, exist_ok=True)
        self.config.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.config.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._perceptual_cache: list[_PerceptualEntry] = []
        self._reload_perceptual_cache()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS archived_images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sha256 TEXT NOT NULL,
                    dhash_hex TEXT,
                    phash_hex TEXT,
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    ext TEXT NOT NULL DEFAULT '.jpg',
                    is_animated INTEGER NOT NULL DEFAULT 0,
                    frame_count INTEGER NOT NULL DEFAULT 1,
                    date_dir TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    group_id TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'message',
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_archived_images_sha256
                    ON archived_images(sha256);
                CREATE INDEX IF NOT EXISTS idx_archived_images_date_dir
                    ON archived_images(date_dir);
                CREATE INDEX IF NOT EXISTS idx_archived_images_group_id
                    ON archived_images(group_id);

                CREATE TABLE IF NOT EXISTS duplicate_hits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_image_id INTEGER NOT NULL,
                    match_type TEXT NOT NULL,
                    dhash_distance INTEGER,
                    phash_distance INTEGER,
                    group_id TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL DEFAULT '',
                    message_id TEXT NOT NULL DEFAULT '',
                    seen_at TEXT NOT NULL,
                    FOREIGN KEY(original_image_id) REFERENCES archived_images(id)
                );

                CREATE INDEX IF NOT EXISTS idx_duplicate_hits_match_type
                    ON duplicate_hits(match_type);
                """
            )
            self._conn.commit()

    def _reload_perceptual_cache(self) -> None:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, sha256, dhash_hex, phash_hex, width, height,
                       is_animated, frame_count, date_dir, group_id, rel_path
                FROM archived_images
                WHERE dhash_hex IS NOT NULL AND phash_hex IS NOT NULL
                """
            ).fetchall()
            cache: list[_PerceptualEntry] = []
            for row in rows:
                try:
                    dhash = int(row["dhash_hex"], 16)
                    phash = int(row["phash_hex"], 16)
                except (TypeError, ValueError):
                    continue
                cache.append(
                    _PerceptualEntry(
                        image_id=int(row["id"]),
                        sha256=str(row["sha256"]),
                        dhash=dhash,
                        phash=phash,
                        width=int(row["width"]),
                        height=int(row["height"]),
                        is_animated=bool(row["is_animated"]),
                        frame_count=int(row["frame_count"]),
                        date_dir=str(row["date_dir"]),
                        group_id=str(row["group_id"]),
                        rel_path=str(row["rel_path"]),
                    )
                )
            self._perceptual_cache = cache

    def _now_dt(self, timestamp: float | None = None) -> datetime:
        if timestamp is not None:
            return datetime.fromtimestamp(timestamp, tz=self._tz)
        return datetime.now(tz=self._tz)

    def update_config(self, config: ArchiveConfig) -> None:
        """Hot-update runtime filter/dedup settings without reopening SQLite."""
        with self._lock:
            self.config = config
            self._tz = config.resolve_zoneinfo()
            self.config.storage_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_target_dir(self, date_dir: str, group_id: str) -> Path:
        if self.config.subfolder_mode == "date_group":
            return self.config.storage_dir / date_dir / _sanitize_token(group_id, fallback="group")
        if self.config.subfolder_mode == "group_date":
            return self.config.storage_dir / _sanitize_token(group_id, fallback="group") / date_dir
        return self.config.storage_dir / date_dir

    def _write_atomic(self, target_dir: Path, filename: str, data: bytes) -> Path:
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / filename
        if dest.exists():
            stem = dest.stem
            suffix = dest.suffix
            counter = 1
            while dest.exists():
                dest = target_dir / f"{stem}_{counter}{suffix}"
                counter += 1

        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_img_", dir=str(target_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_path, dest)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return dest

    def _find_exact_match(
        self, sha256: str, *, date_dir: str, group_id: str
    ) -> sqlite3.Row | None:
        scope = self.config.dedup.scope
        if scope == "daily":
            return self._conn.execute(
                "SELECT id, rel_path FROM archived_images WHERE sha256 = ? AND date_dir = ? ORDER BY id ASC LIMIT 1",
                (sha256, date_dir),
            ).fetchone()
        if scope == "per_group":
            return self._conn.execute(
                "SELECT id, rel_path FROM archived_images WHERE sha256 = ? AND group_id = ? ORDER BY id ASC LIMIT 1",
                (sha256, group_id),
            ).fetchone()
        return self._conn.execute(
            "SELECT id, rel_path FROM archived_images WHERE sha256 = ? ORDER BY id ASC LIMIT 1",
            (sha256,),
        ).fetchone()

    def _find_perceptual_match(
        self, fp: ImageFingerprint, *, date_dir: str, group_id: str
    ) -> tuple[_PerceptualEntry, int, int] | None:
        if fp.is_flat or fp.dhash is None or fp.phash is None:
            return None

        scope = self.config.dedup.scope
        d_th = self.config.dedup.dhash_threshold
        p_th = self.config.dedup.phash_threshold
        aspect_diff = self.config.dedup.max_aspect_ratio_diff

        best_entry: _PerceptualEntry | None = None
        best_score = 129
        best_d = 64
        best_p = 64

        for entry in self._perceptual_cache:
            if scope == "daily" and entry.date_dir != date_dir:
                continue
            if scope == "per_group" and entry.group_id != group_id:
                continue

            matched, d_dist, p_dist = is_perceptual_match(
                fp,
                other_dhash=entry.dhash,
                other_phash=entry.phash,
                other_width=entry.width,
                other_height=entry.height,
                other_is_animated=entry.is_animated,
                other_frame_count=entry.frame_count,
                dhash_threshold=d_th,
                phash_threshold=p_th,
                max_aspect_ratio_diff=aspect_diff,
            )
            if not matched:
                continue
            score = d_dist + p_dist
            if score < best_score:
                best_score = score
                best_entry = entry
                best_d = d_dist
                best_p = p_dist
                if score == 0:
                    break

        if best_entry is None:
            return None
        return best_entry, best_d, best_p

    def _record_duplicate_hit(
        self,
        original_id: int,
        *,
        match_type: str,
        dhash_distance: int | None,
        phash_distance: int | None,
        meta: ImageMetadata,
        now_iso: str,
    ) -> None:
        self._conn.execute(
            "UPDATE archived_images SET hit_count = hit_count + 1, last_seen_at = ? WHERE id = ?",
            (now_iso, original_id),
        )
        self._conn.execute(
            """
            INSERT INTO duplicate_hits (
                original_image_id, match_type, dhash_distance, phash_distance,
                group_id, sender_id, message_id, seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                original_id,
                match_type,
                dhash_distance,
                phash_distance,
                meta.group_id,
                meta.sender_id,
                meta.message_id,
                now_iso,
            ),
        )
        self._conn.commit()

    def _remove_missing_record(self, image_id: int) -> None:
        self._conn.execute("DELETE FROM duplicate_hits WHERE original_image_id = ?", (image_id,))
        self._conn.execute("DELETE FROM archived_images WHERE id = ?", (image_id,))
        self._conn.commit()
        self._perceptual_cache = [
            entry for entry in self._perceptual_cache if entry.image_id != image_id
        ]

    def save_image(
        self,
        data: bytes,
        meta: ImageMetadata,
        *,
        fallback_ext: str = ".jpg",
    ) -> SaveResult:
        """Filter, deduplicate, and atomically save one image into today's subfolder."""
        if not data:
            return SaveResult(status="skipped_filter", reason="empty_bytes")

        flt = self.config.filter
        if flt.min_file_bytes > 0 and len(data) < flt.min_file_bytes:
            return SaveResult(status="skipped_filter", reason="below_min_file_bytes")
        if flt.max_file_bytes > 0 and len(data) > flt.max_file_bytes:
            return SaveResult(status="skipped_filter", reason="above_max_file_bytes")

        fp = compute_fingerprint(data, fallback_ext=fallback_ext)
        if not flt.is_format_allowed(fp.ext, is_animated=fp.is_animated):
            reason = "skipped_animated" if (flt.skip_animated and fp.is_animated) else "disallowed_format"
            return SaveResult(status="skipped_filter", reason=reason, fingerprint=fp)
        if flt.min_width > 0 and fp.width > 0 and fp.width < flt.min_width:
            return SaveResult(status="skipped_filter", reason="below_min_width", fingerprint=fp)
        if flt.min_height > 0 and fp.height > 0 and fp.height < flt.min_height:
            return SaveResult(status="skipped_filter", reason="below_min_height", fingerprint=fp)

        now = self._now_dt(meta.timestamp)
        date_dir = now.strftime("%Y-%m-%d")
        now_iso = now.isoformat()

        with self._lock:
            dedup_mode = self.config.dedup.mode

            # Stage 1: Exact SHA-256 deduplication
            if dedup_mode in ("exact_only", "exact_and_perceptual"):
                exact = self._find_exact_match(
                    fp.sha256, date_dir=date_dir, group_id=meta.group_id
                )
                if exact is not None:
                    orig_id = int(exact["id"])
                    orig_path = (self.config.storage_dir / str(exact["rel_path"])).resolve()
                    if orig_path.is_file() or not self.config.dedup.resave_if_missing:
                        self._record_duplicate_hit(
                            orig_id,
                            match_type="exact",
                            dhash_distance=0,
                            phash_distance=0,
                            meta=meta,
                            now_iso=now_iso,
                        )
                        return SaveResult(
                            status="duplicate_exact",
                            original_path=orig_path,
                            reason="sha256_match",
                            dhash_distance=0,
                            phash_distance=0,
                            fingerprint=fp,
                        )
                    self._remove_missing_record(orig_id)

            # Stage 2: Perceptual (dHash + pHash) deduplication
            if dedup_mode == "exact_and_perceptual":
                while True:
                    match = self._find_perceptual_match(
                        fp, date_dir=date_dir, group_id=meta.group_id
                    )
                    if match is None:
                        break
                    entry, d_dist, p_dist = match
                    orig_path = (self.config.storage_dir / entry.rel_path).resolve()
                    if orig_path.is_file() or not self.config.dedup.resave_if_missing:
                        self._record_duplicate_hit(
                            entry.image_id,
                            match_type="perceptual",
                            dhash_distance=d_dist,
                            phash_distance=p_dist,
                            meta=meta,
                            now_iso=now_iso,
                        )
                        return SaveResult(
                            status="duplicate_perceptual",
                            original_path=orig_path,
                            reason=f"perceptual_match(d={d_dist},p={p_dist})",
                            dhash_distance=d_dist,
                            phash_distance=p_dist,
                            fingerprint=fp,
                        )
                    self._remove_missing_record(entry.image_id)

            # Persist new unique image into today's subfolder
            target_dir = self._resolve_target_dir(date_dir, meta.group_id)
            time_prefix = now.strftime("%H%M%S")
            gid_tok = _sanitize_token(meta.group_id, fallback="group")
            uid_tok = _sanitize_token(meta.sender_id, fallback="user")
            filename = f"{time_prefix}_{gid_tok}_{uid_tok}_{fp.sha256[:12]}{fp.ext}"

            saved_path = self._write_atomic(target_dir, filename, data)
            rel_path = saved_path.relative_to(self.config.storage_dir).as_posix()

            cur = self._conn.execute(
                """
                INSERT INTO archived_images (
                    sha256, dhash_hex, phash_hex, width, height, file_size, ext,
                    is_animated, frame_count, date_dir, rel_path,
                    group_id, platform, sender_id, sender_name, message_id, source,
                    created_at, last_seen_at, hit_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    fp.sha256,
                    fp.dhash_hex,
                    fp.phash_hex,
                    fp.width,
                    fp.height,
                    fp.file_size,
                    fp.ext,
                    1 if fp.is_animated else 0,
                    fp.frame_count,
                    date_dir,
                    rel_path,
                    meta.group_id,
                    meta.platform,
                    meta.sender_id,
                    meta.sender_name,
                    meta.message_id,
                    meta.source,
                    now_iso,
                    now_iso,
                ),
            )
            self._conn.commit()
            image_id = int(cur.lastrowid or 0)

            if fp.dhash is not None and fp.phash is not None and not fp.is_flat:
                self._perceptual_cache.append(
                    _PerceptualEntry(
                        image_id=image_id,
                        sha256=fp.sha256,
                        dhash=fp.dhash,
                        phash=fp.phash,
                        width=fp.width,
                        height=fp.height,
                        is_animated=fp.is_animated,
                        frame_count=fp.frame_count,
                        date_dir=date_dir,
                        group_id=meta.group_id,
                        rel_path=rel_path,
                    )
                )

            return SaveResult(
                status="saved",
                saved_path=saved_path,
                fingerprint=fp,
            )

    def get_stats(self) -> ArchiveStats:
        """Return aggregate counts and disk usage from the archive index."""
        today_date = self._now_dt().strftime("%Y-%m-%d")
        with self._lock:
            total_saved = int(
                self._conn.execute("SELECT COUNT(*) FROM archived_images").fetchone()[0]
            )
            today_saved = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM archived_images WHERE date_dir = ?",
                    (today_date,),
                ).fetchone()[0]
            )
            total_bytes = int(
                self._conn.execute(
                    "SELECT COALESCE(SUM(file_size), 0) FROM archived_images"
                ).fetchone()[0]
            )
            exact_hits = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM duplicate_hits WHERE match_type = 'exact'"
                ).fetchone()[0]
            )
            perceptual_hits = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM duplicate_hits WHERE match_type = 'perceptual'"
                ).fetchone()[0]
            )
        return ArchiveStats(
            total_saved=total_saved,
            today_saved=today_saved,
            today_date=today_date,
            total_duplicate_hits=exact_hits + perceptual_hits,
            exact_duplicate_hits=exact_hits,
            perceptual_duplicate_hits=perceptual_hits,
            total_bytes=total_bytes,
            storage_dir=self.config.storage_dir,
        )

    def scan_and_dedup(self, *, apply: bool = False, delete: bool = False) -> DedupScanReport:
        """Scan existing image files under ``storage_dir``, index missing ones, and find duplicates.

        Args:
            apply: When True, move duplicates into ``storage_dir/_duplicates`` (or delete if ``delete=True``).
            delete: When True together with ``apply=True``, permanently delete duplicate files instead of moving them.

        Returns:
            DedupScanReport detailing scanned, newly indexed, and duplicate files.
        """
        root = self.config.storage_dir.resolve()
        dup_quarantine = root / "_duplicates"
        scanned = 0
        newly_indexed = 0
        duplicates: list[tuple[Path, Path, str]] = []
        handled = 0

        with self._lock:
            existing_rel = {
                str(row["rel_path"]): int(row["id"])
                for row in self._conn.execute("SELECT id, rel_path FROM archived_images").fetchall()
            }

            candidate_files = sorted(
                p
                for p in root.rglob("*")
                if p.is_file()
                and p.suffix.lower() in _IMAGE_EXTENSIONS
                and not p.name.startswith(".tmp_img_")
                and "_duplicates" not in p.relative_to(root).parts
            )

            for file_path in candidate_files:
                scanned += 1
                rel = file_path.relative_to(root).as_posix()
                if rel in existing_rel:
                    continue

                try:
                    data = file_path.read_bytes()
                except OSError:
                    continue
                if not data:
                    continue

                fp = compute_fingerprint(data, fallback_ext=file_path.suffix or ".jpg")
                parts = file_path.relative_to(root).parts
                date_dir = (
                    parts[0]
                    if parts and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0])
                    else datetime.fromtimestamp(file_path.stat().st_mtime, tz=self._tz).strftime("%Y-%m-%d")
                )

                dup_target: Path | None = None
                dup_reason = ""

                exact = self._find_exact_match(fp.sha256, date_dir=date_dir, group_id="")
                if exact is not None:
                    cand = (root / str(exact["rel_path"])).resolve()
                    if cand.is_file() and cand != file_path.resolve():
                        dup_target = cand
                        dup_reason = "exact"

                if dup_target is None and self.config.dedup.mode == "exact_and_perceptual":
                    match = self._find_perceptual_match(fp, date_dir=date_dir, group_id="")
                    if match is not None:
                        entry, d_dist, p_dist = match
                        cand = (root / entry.rel_path).resolve()
                        if cand.is_file() and cand != file_path.resolve():
                            dup_target = cand
                            dup_reason = f"perceptual(d={d_dist},p={p_dist})"

                if dup_target is not None:
                    duplicates.append((file_path, dup_target, dup_reason))
                    if apply:
                        if delete:
                            file_path.unlink(missing_ok=True)
                        else:
                            quarantine_dest = dup_quarantine / file_path.relative_to(root)
                            quarantine_dest.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(file_path), str(quarantine_dest))
                        handled += 1
                    continue

                # Register unique file into SQLite index
                mtime_iso = datetime.fromtimestamp(
                    file_path.stat().st_mtime, tz=self._tz
                ).isoformat()
                cur = self._conn.execute(
                    """
                    INSERT INTO archived_images (
                        sha256, dhash_hex, phash_hex, width, height, file_size, ext,
                        is_animated, frame_count, date_dir, rel_path,
                        group_id, platform, sender_id, sender_name, message_id, source,
                        created_at, last_seen_at, hit_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', '', '', 'scan', ?, ?, 1)
                    """,
                    (
                        fp.sha256,
                        fp.dhash_hex,
                        fp.phash_hex,
                        fp.width,
                        fp.height,
                        fp.file_size,
                        fp.ext,
                        1 if fp.is_animated else 0,
                        fp.frame_count,
                        date_dir,
                        rel,
                        mtime_iso,
                        mtime_iso,
                    ),
                )
                image_id = int(cur.lastrowid or 0)
                existing_rel[rel] = image_id
                newly_indexed += 1
                if fp.dhash is not None and fp.phash is not None and not fp.is_flat:
                    self._perceptual_cache.append(
                        _PerceptualEntry(
                            image_id=image_id,
                            sha256=fp.sha256,
                            dhash=fp.dhash,
                            phash=fp.phash,
                            width=fp.width,
                            height=fp.height,
                            is_animated=fp.is_animated,
                            frame_count=fp.frame_count,
                            date_dir=date_dir,
                            group_id="",
                            rel_path=rel,
                        )
                    )

            self._conn.commit()

        return DedupScanReport(
            scanned_files=scanned,
            newly_indexed=newly_indexed,
            duplicate_files=duplicates,
            removed_or_moved=handled,
            applied=apply,
        )
