"""Configuration model and parsing for astrbot_plugin_group_image_archive."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


VALID_SUBFOLDER_MODES = frozenset({"date", "date_group", "group_date"})
VALID_DEDUP_MODES = frozenset({"exact_and_perceptual", "exact_only", "off"})
VALID_DEDUP_SCOPES = frozenset({"global", "daily", "per_group"})
VALID_GROUP_FILTER_MODES = frozenset({"all", "whitelist", "blacklist"})
_SPLIT_TOKENS_RE = re.compile(r"[\s,，;；]+")


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return default


def _as_int(value: Any, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def _as_float(
    value: Any,
    default: float,
    *,
    minimum: float = 0.0,
    maximum: float | None = None,
) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def _as_choice(value: Any, valid: frozenset[str], default: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in valid else default


def _as_str_set(value: Any) -> frozenset[str]:
    items: list[Any]
    if isinstance(value, str):
        items = _SPLIT_TOKENS_RE.split(value.strip())
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = []
        for entry in value:
            if isinstance(entry, str) and _SPLIT_TOKENS_RE.search(entry):
                items.extend(_SPLIT_TOKENS_RE.split(entry.strip()))
            else:
                items.append(entry)
    else:
        return frozenset()

    result: set[str] = set()
    for item in items:
        text = str(item).strip()
        if text:
            result.add(text)
    return frozenset(result)


def _normalize_format_set(value: Any) -> frozenset[str]:
    raw_items = _as_str_set(value)
    normalized: set[str] = set()
    for item in raw_items:
        ext = item.lower().lstrip(".")
        if not ext:
            continue
        if ext == "jpeg":
            ext = "jpg"
        elif ext == "tiff":
            ext = "tif"
        normalized.add(f".{ext}")
    return frozenset(normalized)


@dataclass(frozen=True)
class DedupConfig:
    """Deduplication settings."""

    mode: str = "exact_and_perceptual"
    scope: str = "global"
    dhash_threshold: int = 6
    phash_threshold: int = 6
    max_aspect_ratio_diff: float = 0.08
    resave_if_missing: bool = True


@dataclass(frozen=True)
class FilterConfig:
    """Group, sender, and image filtering settings."""

    group_filter_mode: str = "all"
    whitelist_groups: frozenset[str] = field(default_factory=frozenset)
    blacklist_groups: frozenset[str] = field(default_factory=frozenset)
    blacklist_senders: frozenset[str] = field(default_factory=frozenset)
    ignore_self: bool = True
    include_forwarded: bool = True
    include_reply: bool = False
    skip_animated: bool = False
    allowed_formats: frozenset[str] = field(default_factory=frozenset)
    min_file_bytes: int = 0
    max_file_bytes: int = 52_428_800
    min_width: int = 0
    min_height: int = 0

    def is_group_allowed(self, group_id: str) -> bool:
        """Return whether messages from ``group_id`` should be archived."""
        gid = str(group_id or "").strip()
        if not gid:
            return False
        if self.group_filter_mode == "whitelist":
            return gid in self.whitelist_groups and gid not in self.blacklist_groups
        if self.group_filter_mode == "blacklist":
            return gid not in self.blacklist_groups
        return True

    def is_sender_allowed(self, sender_id: str) -> bool:
        """Return whether messages from ``sender_id`` should be archived."""
        uid = str(sender_id or "").strip()
        if uid and uid in self.blacklist_senders:
            return False
        return True

    def is_format_allowed(self, ext: str, *, is_animated: bool = False) -> bool:
        """Return whether an image with extension ``ext`` and animation flag passes filters."""
        if self.skip_animated and is_animated:
            return False
        if not self.allowed_formats:
            return True
        norm = ext.lower()
        if not norm.startswith("."):
            norm = f".{norm}"
        if norm == ".jpeg":
            norm = ".jpg"
        elif norm == ".tiff":
            norm = ".tif"
        return norm in self.allowed_formats


@dataclass(frozen=True)
class ArchiveConfig:
    """Top-level plugin configuration."""

    enabled: bool = True
    storage_dir: Path = field(default_factory=lambda: Path("images"))
    db_path: Path = field(default_factory=lambda: Path("archive_index.db"))
    subfolder_mode: str = "date"
    timezone: str = "Asia/Shanghai"
    dedup: DedupConfig = field(default_factory=DedupConfig)
    filter: FilterConfig = field(default_factory=FilterConfig)

    def resolve_zoneinfo(self) -> ZoneInfo:
        """Return a valid ZoneInfo object, falling back to Asia/Shanghai or UTC."""
        for candidate in (self.timezone, "Asia/Shanghai", "UTC"):
            try:
                return ZoneInfo(candidate)
            except (ZoneInfoNotFoundError, KeyError, ValueError):
                continue
        return ZoneInfo("UTC")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None, *, data_dir: Path) -> ArchiveConfig:
        """Build a validated ArchiveConfig from an AstrBotConfig or dict."""
        cfg = raw if isinstance(raw, Mapping) else {}
        dedup_raw = cfg.get("dedup") if isinstance(cfg.get("dedup"), Mapping) else {}
        filter_raw = cfg.get("filter") if isinstance(cfg.get("filter"), Mapping) else {}

        storage_raw = str(cfg.get("storage_dir") or "").strip()
        if storage_raw:
            storage_dir = Path(storage_raw).expanduser()
            if not storage_dir.is_absolute():
                storage_dir = (data_dir / storage_dir).resolve()
        else:
            storage_dir = (data_dir / "images").resolve()

        db_path = (data_dir / "archive_index.db").resolve()

        dedup = DedupConfig(
            mode=_as_choice(dedup_raw.get("mode"), VALID_DEDUP_MODES, "exact_and_perceptual"),
            scope=_as_choice(dedup_raw.get("scope"), VALID_DEDUP_SCOPES, "global"),
            dhash_threshold=_as_int(dedup_raw.get("dhash_threshold"), 6, minimum=0, maximum=64),
            phash_threshold=_as_int(dedup_raw.get("phash_threshold"), 6, minimum=0, maximum=64),
            max_aspect_ratio_diff=_as_float(
                dedup_raw.get("max_aspect_ratio_diff"), 0.08, minimum=0.0, maximum=10.0
            ),
            resave_if_missing=_as_bool(dedup_raw.get("resave_if_missing"), True),
        )

        group_filter_mode = _as_choice(
            filter_raw.get("group_filter_mode"), VALID_GROUP_FILTER_MODES, "all"
        )
        whitelist_groups = _as_str_set(filter_raw.get("whitelist_groups"))
        blacklist_groups = _as_str_set(filter_raw.get("blacklist_groups"))

        # Backward compatibility for legacy single `group_list` key
        legacy_groups = _as_str_set(filter_raw.get("group_list"))
        if legacy_groups:
            if group_filter_mode == "whitelist" and not whitelist_groups:
                whitelist_groups = legacy_groups
            elif group_filter_mode == "blacklist" and not blacklist_groups:
                blacklist_groups = legacy_groups

        flt = FilterConfig(
            group_filter_mode=group_filter_mode,
            whitelist_groups=whitelist_groups,
            blacklist_groups=blacklist_groups,
            blacklist_senders=_as_str_set(filter_raw.get("blacklist_senders")),
            ignore_self=_as_bool(filter_raw.get("ignore_self"), True),
            include_forwarded=_as_bool(filter_raw.get("include_forwarded"), True),
            include_reply=_as_bool(filter_raw.get("include_reply"), False),
            skip_animated=_as_bool(filter_raw.get("skip_animated"), False),
            allowed_formats=_normalize_format_set(filter_raw.get("allowed_formats")),
            min_file_bytes=_as_int(filter_raw.get("min_file_bytes"), 0, minimum=0),
            max_file_bytes=_as_int(filter_raw.get("max_file_bytes"), 52_428_800, minimum=0),
            min_width=_as_int(filter_raw.get("min_width"), 0, minimum=0),
            min_height=_as_int(filter_raw.get("min_height"), 0, minimum=0),
        )

        return cls(
            enabled=_as_bool(cfg.get("enabled"), True),
            storage_dir=storage_dir,
            db_path=db_path,
            subfolder_mode=_as_choice(cfg.get("subfolder_mode"), VALID_SUBFOLDER_MODES, "date"),
            timezone=str(cfg.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai",
            dedup=dedup,
            filter=flt,
        )
