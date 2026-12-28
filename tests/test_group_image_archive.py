"""Comprehensive unit and integration tests for astrbot_plugin_group_image_archive."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from config import ArchiveConfig  # noqa: E402
from dedup import compute_fingerprint, hamming_distance  # noqa: E402
from extractor import extract_image_components  # noqa: E402
from main import GroupImageArchivePlugin  # noqa: E402
from store import ImageArchiveStore, ImageMetadata  # noqa: E402


def _make_rich_image(seed: int = 1, size: tuple[int, int] = (320, 240)) -> Image.Image:
    """Create a structured, non-trivial RGB image simulating a real screenshot/photo."""
    w, h = size
    img = Image.new("RGB", (w, h), (245, 242, 238))
    draw = ImageDraw.Draw(img)
    if seed == 1:
        draw.rectangle([0, 0, w, 40], fill=(38, 70, 120))
        draw.rectangle([20, 60, w - 20, 140], fill=(220, 90, 65))
        draw.ellipse([40, 150, 130, 225], fill=(40, 165, 110))
        draw.polygon([(170, 220), (240, 155), (300, 220)], fill=(235, 185, 45))
        for y in range(70, 130, 14):
            draw.line([(35, y), (w - 50, y)], fill=(250, 250, 250), width=4)
    elif seed == 2:
        draw.rectangle([0, 0, w // 2, h], fill=(25, 30, 45))
        draw.rectangle([w // 2, 0, w, h], fill=(240, 210, 170))
        draw.ellipse([w // 2 - 60, h // 2 - 60, w // 2 + 60, h // 2 + 60], fill=(180, 45, 140))
        draw.line([(0, 0), (w, h)], fill=(255, 255, 255), width=8)
    else:
        for i in range(0, w, 32):
            color = (30 + (i * seed) % 200, 200 - (i * 3) % 180, 90 + (i * 5) % 150)
            draw.rectangle([i, (i * seed) % (h // 2), i + 26, h - 10], fill=color)
    return img


def _encode(img: Image.Image, fmt: str = "PNG", **kwargs) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def _make_animated_gif(frame_count: int = 4) -> bytes:
    frames = []
    for idx in range(frame_count):
        img = _make_rich_image(seed=1, size=(160, 120))
        draw = ImageDraw.Draw(img)
        draw.rectangle([10 + idx * 15, 10, 25 + idx * 15, 25], fill=(0, 0, 0))
        frames.append(img.convert("P", palette=Image.Palette.ADAPTIVE))
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=100,
        loop=0,
    )
    return buf.getvalue()


class _FakeImageComponent:
    type = "Image"

    def __init__(self, data: bytes, file: str = "") -> None:
        self._data = data
        self.file = file or f"base64://{base64.b64encode(data).decode()}"
        self.url = ""
        self.path = ""

    async def convert_to_file_path(self) -> str:
        raise FileNotFoundError("use fallback")

    async def convert_to_base64(self) -> str:
        return base64.b64encode(self._data).decode()


class _FakeEvent:
    def __init__(
        self,
        *,
        group_id: str,
        messages: list,
        sender_id: str = "10001",
        self_id: str = "99999",
        message_id: str = "msg-1",
        timestamp: float | None = None,
        admin: bool = True,
    ) -> None:
        self._group_id = group_id
        self._messages = messages
        self._sender_id = sender_id
        self._self_id = self_id
        self._admin = admin
        self.created_at = timestamp or 1766920000.0
        self.message_obj = SimpleNamespace(message_id=message_id, timestamp=self.created_at)

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_self_id(self) -> str:
        return self._self_id

    def get_sender_name(self) -> str:
        return "Tester"

    def get_platform_name(self) -> str:
        return "aiocqhttp"

    def get_messages(self) -> list:
        return self._messages

    def is_admin(self) -> bool:
        return self._admin

    def plain_result(self, text: str) -> str:
        return text


def test_daily_subfolders_and_exact_dedup(tmp_path: Path) -> None:
    cfg = ArchiveConfig.from_mapping(
        {"storage_dir": str(tmp_path / "imgs"), "timezone": "Asia/Shanghai"},
        data_dir=tmp_path,
    )
    store = ImageArchiveStore(cfg)
    try:
        img1 = _encode(_make_rich_image(1), "PNG")
        img2 = _encode(_make_rich_image(2), "PNG")

        # 2026-12-28 12:00:00 +08:00
        ts_day1 = datetime(2026, 12, 28, 4, 0, 0, tzinfo=timezone.utc).timestamp()
        # 2026-12-29 00:05:00 +08:00
        ts_day2 = datetime(2026, 12, 28, 16, 5, 0, tzinfo=timezone.utc).timestamp()

        r1 = store.save_image(img1, ImageMetadata(group_id="1001", sender_id="u1", timestamp=ts_day1))
        assert r1.status == "saved"
        assert r1.saved_path is not None
        assert r1.saved_path.parent == (tmp_path / "imgs" / "2026-12-28")
        assert r1.saved_path.suffix == ".png"

        # Exact duplicate on next day in a different group -> skipped under global scope
        r1_dup = store.save_image(img1, ImageMetadata(group_id="2002", sender_id="u2", timestamp=ts_day2))
        assert r1_dup.status == "duplicate_exact"
        assert r1_dup.original_path == r1.saved_path

        # New distinct image on day 2 -> creates 2026-12-29 subfolder
        r2 = store.save_image(img2, ImageMetadata(group_id="2002", sender_id="u2", timestamp=ts_day2))
        assert r2.status == "saved"
        assert r2.saved_path is not None
        assert r2.saved_path.parent == (tmp_path / "imgs" / "2026-12-29")

        stats = store.get_stats()
        assert stats.total_saved == 2
        assert stats.exact_duplicate_hits == 1
        assert stats.perceptual_duplicate_hits == 0
    finally:
        store.close()


def test_perceptual_dedup_catches_recompression_and_resize(tmp_path: Path) -> None:
    cfg = ArchiveConfig.from_mapping({"storage_dir": str(tmp_path / "imgs")}, data_dir=tmp_path)
    store = ImageArchiveStore(cfg)
    try:
        base_img = _make_rich_image(1, size=(400, 300))
        png_bytes = _encode(base_img, "PNG")
        jpg_lowq = _encode(base_img, "JPEG", quality=50)
        jpg_resized = _encode(base_img.resize((300, 225)), "JPEG", quality=75)
        distinct_bytes = _encode(_make_rich_image(2, size=(400, 300)), "JPEG", quality=85)

        r0 = store.save_image(png_bytes, ImageMetadata(group_id="g1"))
        assert r0.status == "saved"

        r_jpg = store.save_image(jpg_lowq, ImageMetadata(group_id="g2"))
        assert r_jpg.status == "duplicate_perceptual"
        assert r_jpg.original_path == r0.saved_path

        r_resized = store.save_image(jpg_resized, ImageMetadata(group_id="g3"))
        assert r_resized.status == "duplicate_perceptual"

        r_other = store.save_image(distinct_bytes, ImageMetadata(group_id="g1"))
        assert r_other.status == "saved"

        stats = store.get_stats()
        assert stats.total_saved == 2
        assert stats.perceptual_duplicate_hits == 2
    finally:
        store.close()


def test_animated_gif_and_flat_images_not_falsely_deduped(tmp_path: Path) -> None:
    cfg = ArchiveConfig.from_mapping({"storage_dir": str(tmp_path / "imgs")}, data_dir=tmp_path)
    store = ImageArchiveStore(cfg)
    try:
        static_first = _encode(_make_rich_image(1, size=(160, 120)), "PNG")
        anim_gif = _make_animated_gif(frame_count=5)

        r_static = store.save_image(static_first, ImageMetadata(group_id="g1"))
        r_gif = store.save_image(anim_gif, ImageMetadata(group_id="g1"))
        assert r_static.status == "saved"
        assert r_gif.status == "saved"

        # Two solid images of different colors must NOT collide perceptually
        solid_red = _encode(Image.new("RGB", (128, 128), (220, 20, 20)), "PNG")
        solid_blue = _encode(Image.new("RGB", (128, 128), (20, 20, 220)), "PNG")
        assert store.save_image(solid_red, ImageMetadata(group_id="g1")).status == "saved"
        assert store.save_image(solid_blue, ImageMetadata(group_id="g1")).status == "saved"
        assert store.save_image(solid_red, ImageMetadata(group_id="g1")).status == "duplicate_exact"
    finally:
        store.close()


def test_dedup_scopes_and_resave_if_missing(tmp_path: Path) -> None:
    img_bytes = _encode(_make_rich_image(1), "PNG")
    ts_day1 = datetime(2026, 12, 28, 4, 0, 0, tzinfo=timezone.utc).timestamp()
    ts_day2 = datetime(2026, 12, 28, 16, 5, 0, tzinfo=timezone.utc).timestamp()

    # Daily scope: duplicate same day, allowed next day
    daily_cfg = ArchiveConfig.from_mapping(
        {"storage_dir": str(tmp_path / "daily"), "dedup": {"scope": "daily"}},
        data_dir=tmp_path / "daily_data",
    )
    daily_store = ImageArchiveStore(daily_cfg)
    try:
        assert daily_store.save_image(img_bytes, ImageMetadata(group_id="g1", timestamp=ts_day1)).status == "saved"
        assert daily_store.save_image(img_bytes, ImageMetadata(group_id="g2", timestamp=ts_day1)).status == "duplicate_exact"
        assert daily_store.save_image(img_bytes, ImageMetadata(group_id="g1", timestamp=ts_day2)).status == "saved"
    finally:
        daily_store.close()

    # Resave if missing file was deleted on disk
    heal_cfg = ArchiveConfig.from_mapping(
        {"storage_dir": str(tmp_path / "heal"), "dedup": {"resave_if_missing": True}},
        data_dir=tmp_path / "heal_data",
    )
    heal_store = ImageArchiveStore(heal_cfg)
    try:
        first = heal_store.save_image(img_bytes, ImageMetadata(group_id="g1", timestamp=ts_day1))
        assert first.saved_path is not None and first.saved_path.is_file()
        first.saved_path.unlink()
        second = heal_store.save_image(img_bytes, ImageMetadata(group_id="g1", timestamp=ts_day2))
        assert second.status == "saved"
        assert second.saved_path is not None and second.saved_path.is_file()
    finally:
        heal_store.close()


def test_plugin_event_handler_forwarded_and_concurrency(tmp_path: Path) -> None:
    plugin = GroupImageArchivePlugin(
        context=None,
        config={
            "storage_dir": str(tmp_path / "archive"),
            "filter": {
                "group_filter_mode": "whitelist",
                "group_list": ["12345"],
                "include_forwarded": True,
                "include_reply": False,
            },
        },
        data_dir=tmp_path / "pdata",
    )

    async def _run() -> None:
        img1 = _encode(_make_rich_image(1), "PNG")
        img2 = _encode(_make_rich_image(2), "PNG")
        img3 = _encode(_make_rich_image(3), "PNG")

        # Forwarded node + direct image + ignored reply image
        node = SimpleNamespace(type="Node", content=[_FakeImageComponent(img2)])
        nodes = SimpleNamespace(type="Nodes", nodes=[node])
        reply = SimpleNamespace(type="Reply", chain=[_FakeImageComponent(img3)])

        # Whitelisted group event + concurrent identical duplicate event
        ev1 = _FakeEvent(group_id="12345", messages=[_FakeImageComponent(img1), nodes, reply], message_id="m1")
        ev2 = _FakeEvent(group_id="12345", messages=[_FakeImageComponent(img1)], message_id="m2")
        # Non-whitelisted group must be ignored
        ev_blocked = _FakeEvent(group_id="99999", messages=[_FakeImageComponent(img3)], message_id="m3")
        # Self message must be ignored
        ev_self = _FakeEvent(group_id="12345", sender_id="99999", self_id="99999", messages=[_FakeImageComponent(img3)], message_id="m4")

        await asyncio.gather(
            plugin.on_group_message(ev1),
            plugin.on_group_message(ev2),
            plugin.on_group_message(ev_blocked),
            plugin.on_group_message(ev_self),
        )

        stats = plugin.store.get_stats()
        assert stats.total_saved == 2  # img1 + forwarded img2 (reply img3 & blocked/self ignored)
        assert stats.exact_duplicate_hits == 1

        # Verify status command output
        status_outputs = [msg async for msg in plugin.cmd_status(ev1)]
        assert len(status_outputs) == 1
        assert "累计已存：2 张" in status_outputs[0]

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(plugin.terminate())


def test_scan_and_dedup_existing_directory(tmp_path: Path) -> None:
    storage = tmp_path / "imgs"
    day_dir = storage / "2026-12-28"
    day_dir.mkdir(parents=True)

    img1 = _make_rich_image(1, size=(320, 240))
    (day_dir / "a_orig.png").write_bytes(_encode(img1, "PNG"))
    (day_dir / "b_exact.png").write_bytes(_encode(img1, "PNG"))
    (day_dir / "c_recompressed.jpg").write_bytes(_encode(img1, "JPEG", quality=55))
    (day_dir / "d_unique.png").write_bytes(_encode(_make_rich_image(2, size=(320, 240)), "PNG"))

    cfg = ArchiveConfig.from_mapping({"storage_dir": str(storage)}, data_dir=tmp_path)
    store = ImageArchiveStore(cfg)
    try:
        preview = store.scan_and_dedup(apply=False)
        assert preview.scanned_files == 4
        assert preview.newly_indexed == 2
        assert len(preview.duplicate_files) == 2
        assert preview.removed_or_moved == 0
        assert (day_dir / "b_exact.png").exists()

        applied = store.scan_and_dedup(apply=True, delete=False)
        assert len(applied.duplicate_files) == 2
        assert applied.removed_or_moved == 2
        assert not (day_dir / "b_exact.png").exists()
        assert not (day_dir / "c_recompressed.jpg").exists()
        assert (storage / "_duplicates" / "2026-12-28" / "b_exact.png").is_file()
        assert (storage / "_duplicates" / "2026-12-28" / "c_recompressed.jpg").is_file()
    finally:
        store.close()


def test_schema_and_metadata_validity() -> None:
    schema_path = PLUGIN_DIR / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert "storage_dir" in schema
    assert "dedup" in schema
    assert "filter" in schema

    # Also verify fingerprint sanity on synthetic image
    fp1 = compute_fingerprint(_encode(_make_rich_image(1), "PNG"))
    fp2 = compute_fingerprint(_encode(_make_rich_image(1), "JPEG", quality=60))
    assert fp1.dhash is not None and fp2.dhash is not None
    assert fp1.phash is not None and fp2.phash is not None
    assert hamming_distance(fp1.dhash, fp2.dhash) <= 4
    assert hamming_distance(fp1.phash, fp2.phash) <= 4


class _PersistableDict(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.save_calls = 0

    def save_config(self) -> None:
        self.save_calls += 1


def test_whitelist_blacklist_sender_format_and_group_date_filters(tmp_path: Path) -> None:
    cfg = ArchiveConfig.from_mapping(
        {
            "storage_dir": str(tmp_path / "local_imgs"),
            "subfolder_mode": "group_date",
            "filter": {
                "group_filter_mode": "whitelist",
                "whitelist_groups": ["1001, 1002", "1003"],
                "blacklist_groups": ["1003"],  # blacklist overrides whitelist
                "blacklist_senders": ["bad_bot"],
                "skip_animated": True,
                "allowed_formats": ["png", "jpeg"],
            },
        },
        data_dir=tmp_path,
    )
    assert cfg.filter.is_group_allowed("1001") is True
    assert cfg.filter.is_group_allowed("1002") is True
    assert cfg.filter.is_group_allowed("1003") is False
    assert cfg.filter.is_group_allowed("9999") is False
    assert cfg.filter.is_sender_allowed("bad_bot") is False
    assert cfg.filter.is_sender_allowed("good_user") is True

    store = ImageArchiveStore(cfg)
    try:
        ts_day1 = datetime(2026, 12, 28, 4, 0, 0, tzinfo=timezone.utc).timestamp()
        png_bytes = _encode(_make_rich_image(1), "PNG")
        webp_bytes = _encode(_make_rich_image(2), "WEBP")
        gif_bytes = _make_animated_gif(frame_count=3)

        r_png = store.save_image(png_bytes, ImageMetadata(group_id="1001", sender_id="u1", timestamp=ts_day1))
        assert r_png.status == "saved"
        assert r_png.saved_path is not None
        assert r_png.saved_path.parent == (tmp_path / "local_imgs" / "1001" / "2026-12-28")

        r_webp = store.save_image(webp_bytes, ImageMetadata(group_id="1001", sender_id="u1", timestamp=ts_day1))
        assert r_webp.status == "skipped_filter"
        assert r_webp.reason == "disallowed_format"

        r_gif = store.save_image(gif_bytes, ImageMetadata(group_id="1001", sender_id="u1", timestamp=ts_day1))
        assert r_gif.status == "skipped_filter"
        assert r_gif.reason == "skipped_animated"
    finally:
        store.close()


def test_dynamic_whitelist_blacklist_commands_and_persistence(tmp_path: Path) -> None:
    raw_cfg = _PersistableDict(
        {
            "storage_dir": str(tmp_path / "archive"),
            "filter": {
                "group_filter_mode": "blacklist",
                "whitelist_groups": [],
                "blacklist_groups": [],
                "blacklist_senders": ["spammer"],
            },
        }
    )
    plugin = GroupImageArchivePlugin(context=None, config=raw_cfg, data_dir=tmp_path / "pdata")

    async def _run() -> None:
        img1 = _encode(_make_rich_image(1), "PNG")
        img2 = _encode(_make_rich_image(2), "PNG")
        img3 = _encode(_make_rich_image(3), "PNG")

        ev_g1 = _FakeEvent(group_id="111", messages=[_FakeImageComponent(img1)], sender_id="u1")
        ev_g2 = _FakeEvent(group_id="222", messages=[_FakeImageComponent(img2)], sender_id="u2")
        ev_spam = _FakeEvent(group_id="111", messages=[_FakeImageComponent(img3)], sender_id="spammer")
        ev_non_admin = _FakeEvent(group_id="111", messages=[], admin=False)

        # Non-admin cannot change mode
        denied = [m async for m in plugin.cmd_mode(ev_non_admin, "whitelist")]
        assert "仅管理员可用" in denied[0]

        # Block group 222 dynamically -> persisted & immediately ignored
        out_block = [m async for m in plugin.cmd_block(ev_g2)]
        assert "222" in out_block[0]
        assert "222" in raw_cfg["filter"]["blacklist_groups"]
        assert raw_cfg.save_calls == 1

        await plugin.on_group_message(ev_g1)
        await plugin.on_group_message(ev_g2)
        await plugin.on_group_message(ev_spam)
        assert plugin.store.get_stats().total_saved == 1

        # Switch to whitelist mode and allow group 222 (after unblocking it)
        _ = [m async for m in plugin.cmd_unblock(ev_g2)]
        _ = [m async for m in plugin.cmd_mode(ev_g1, "whitelist")]
        _ = [m async for m in plugin.cmd_allow(ev_g2, "222")]
        assert raw_cfg["filter"]["group_filter_mode"] == "whitelist"
        assert raw_cfg["filter"]["whitelist_groups"] == ["222"]

        # Now group 222 is archived, while group 111 is filtered out
        ev_g1_new = _FakeEvent(group_id="111", messages=[_FakeImageComponent(img3)], sender_id="u1")
        await plugin.on_group_message(ev_g1_new)
        await plugin.on_group_message(ev_g2)
        assert plugin.store.get_stats().total_saved == 2

        flt_out = [m async for m in plugin.cmd_filter(ev_g2)]
        assert "过滤模式：whitelist" in flt_out[0]
        assert "当前群(222)状态：会保存" in flt_out[0]

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(plugin.terminate())
