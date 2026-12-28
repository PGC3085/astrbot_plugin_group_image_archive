"""AstrBot plugin entry point for archiving and deduplicating group chat images."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

try:
    from astrbot.api import AstrBotConfig, logger
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.star import Context, Star, StarTools
except ImportError:  # pragma: no cover - offline test environment
    AstrBotConfig = dict  # type: ignore[assignment,misc]
    Context = Any  # type: ignore[assignment,misc]
    Star = object  # type: ignore[assignment,misc]
    StarTools = None  # type: ignore[assignment,misc]
    AstrMessageEvent = Any  # type: ignore[assignment,misc]
    filter = None  # type: ignore[assignment,misc]
    logger = logging.getLogger("astrbot_plugin_group_image_archive")

try:
    from .config import VALID_GROUP_FILTER_MODES, ArchiveConfig
    from .extractor import extract_image_components, infer_fallback_ext, resolve_image_bytes
    from .store import ImageArchiveStore, ImageMetadata, SaveResult
except ImportError:  # pragma: no cover - offline flat import
    from config import VALID_GROUP_FILTER_MODES, ArchiveConfig  # type: ignore[import-not-found]
    from extractor import extract_image_components, infer_fallback_ext, resolve_image_bytes  # type: ignore[import-not-found]
    from store import ImageArchiveStore, ImageMetadata, SaveResult  # type: ignore[import-not-found]


def _on_group_message():
    if filter is None:

        def _noop(fn: Any) -> Any:
            return fn

        return _noop
    return filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)


def _command_group(name: str, alias: set[str] | None = None):
    if filter is None:

        class _DummyGroup:
            def __init__(self, fn: Any) -> None:
                self._fn = fn

            def __call__(self, *args: Any, **kwargs: Any) -> Any:
                return self._fn(*args, **kwargs)

            def command(self, *_args: Any, **_kwargs: Any):
                return lambda sub_fn: sub_fn

        def _decorator(fn: Any) -> Any:
            return _DummyGroup(fn)

        return _decorator
    return filter.command_group(name, alias=alias)


def _admin_only():
    if filter is None:
        return lambda fn: fn
    return filter.permission_type(filter.PermissionType.ADMIN)


def _format_bytes(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.2f} TB"


def _format_id_list(ids: frozenset[str]) -> str:
    if not ids:
        return "（空）"
    return ", ".join(sorted(ids))


class GroupImageArchivePlugin(Star):
    """Archive all group chat images into daily subfolders with two-stage deduplication."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | dict[str, Any] | None = None,
        *,
        data_dir: Path | None = None,
    ) -> None:
        if Star is not object:
            super().__init__(context)
        self.context = context
        self.raw_config: Any = config if config is not None else {}

        resolved_data_dir = data_dir
        if resolved_data_dir is None:
            if StarTools is not None:
                try:
                    resolved_data_dir = StarTools.get_data_dir("astrbot_plugin_group_image_archive")
                except Exception:
                    resolved_data_dir = Path("data/plugin_data/astrbot_plugin_group_image_archive")
            else:
                resolved_data_dir = Path("data/plugin_data/astrbot_plugin_group_image_archive")

        self._data_dir = Path(resolved_data_dir)
        self.archive_config = ArchiveConfig.from_mapping(self.raw_config, data_dir=self._data_dir)
        self._runtime_enabled = self.archive_config.enabled
        self.store = ImageArchiveStore(self.archive_config)
        self._save_lock = asyncio.Lock()

        logger.info(
            "[GroupImageArchive] initialized: storage_dir=%s subfolder_mode=%s "
            "filter=%s(wl=%d,bl=%d) dedup=%s(%s)",
            self.archive_config.storage_dir,
            self.archive_config.subfolder_mode,
            self.archive_config.filter.group_filter_mode,
            len(self.archive_config.filter.whitelist_groups),
            len(self.archive_config.filter.blacklist_groups),
            self.archive_config.dedup.mode,
            self.archive_config.dedup.scope,
        )

    async def terminate(self) -> None:
        """Close SQLite resources cleanly when the plugin unloads."""
        self.store.close()

    def _reload_and_persist_config(self) -> None:
        """Refresh parsed ArchiveConfig and persist to AstrBotConfig if supported."""
        self.archive_config = ArchiveConfig.from_mapping(self.raw_config, data_dir=self._data_dir)
        self.store.update_config(self.archive_config)
        save_fn = getattr(self.raw_config, "save_config", None)
        if callable(save_fn):
            save_fn()

    def _ensure_filter_dict(self) -> dict[str, Any]:
        flt = self.raw_config.get("filter")
        if not isinstance(flt, dict):
            flt = {}
            self.raw_config["filter"] = flt
        # Ensure parsed sets are mirrored back as clean lists before mutation
        cur = self.archive_config.filter
        flt.setdefault("group_filter_mode", cur.group_filter_mode)
        if "whitelist_groups" not in flt:
            flt["whitelist_groups"] = sorted(cur.whitelist_groups)
        if "blacklist_groups" not in flt:
            flt["blacklist_groups"] = sorted(cur.blacklist_groups)
        return flt

    def _resolve_target_group_id(self, event: AstrMessageEvent, group_id: str) -> str:
        explicit = str(group_id or "").strip()
        if explicit:
            return explicit
        return str(event.get_group_id() or "").strip()

    @_on_group_message()
    async def on_group_message(self, event: AstrMessageEvent) -> None:
        """Passively capture and deduplicate all images from group messages."""
        if not self._runtime_enabled:
            return

        group_id = str(event.get_group_id() or "").strip()
        if not group_id:
            return

        flt = self.archive_config.filter
        if not flt.is_group_allowed(group_id):
            return

        sender_id = str(event.get_sender_id() or "").strip()
        self_id = str(event.get_self_id() or "").strip()
        if flt.ignore_self and sender_id and self_id and sender_id == self_id:
            return
        if not flt.is_sender_allowed(sender_id):
            return

        extracted = extract_image_components(
            event.get_messages(),
            include_forwarded=flt.include_forwarded,
            include_reply=flt.include_reply,
        )
        if not extracted:
            return

        msg_obj = getattr(event, "message_obj", None)
        message_id = str(getattr(msg_obj, "message_id", "") or "")
        timestamp = getattr(msg_obj, "timestamp", None)
        if not isinstance(timestamp, (int, float)) or timestamp <= 0:
            timestamp = getattr(event, "created_at", None)
        platform = str(event.get_platform_name() or "")
        sender_name = str(event.get_sender_name() or "")

        for item in extracted:
            try:
                raw_bytes = await resolve_image_bytes(item.component)
            except Exception as exc:
                logger.warning(
                    "[GroupImageArchive] failed to read image in group=%s msg=%s: %s",
                    group_id,
                    message_id,
                    exc,
                )
                continue

            meta = ImageMetadata(
                group_id=group_id,
                platform=platform,
                sender_id=sender_id,
                sender_name=sender_name,
                message_id=message_id,
                source=item.source,
                timestamp=float(timestamp) if isinstance(timestamp, (int, float)) else None,
            )
            fallback_ext = infer_fallback_ext(item.component)

            async with self._save_lock:
                result: SaveResult = await asyncio.to_thread(
                    self.store.save_image,
                    raw_bytes,
                    meta,
                    fallback_ext=fallback_ext,
                )

            if result.status == "saved":
                logger.info(
                    "[GroupImageArchive] saved group=%s file=%s",
                    group_id,
                    result.saved_path,
                )
            elif result.status in ("duplicate_exact", "duplicate_perceptual"):
                logger.debug(
                    "[GroupImageArchive] skipped %s in group=%s (%s) -> original=%s",
                    result.status,
                    group_id,
                    result.reason,
                    result.original_path,
                )

    @_command_group("imgarchive", alias={"存图"})
    def imgarchive_group(self) -> None:
        """群图片归档管理指令组"""

    @imgarchive_group.command("status", alias={"状态"})
    async def cmd_status(self, event: AstrMessageEvent):
        """查看群图片归档与去重统计。"""
        stats = await asyncio.to_thread(self.store.get_stats)
        state = "运行中" if self._runtime_enabled else "已暂停"
        flt = self.archive_config.filter
        text = (
            f"群图片归档状态：{state}\n"
            f"保存根目录：{stats.storage_dir}\n"
            f"子目录结构：{self.archive_config.subfolder_mode}\n"
            f"群筛选模式：{flt.group_filter_mode}"
            f"（白名单 {len(flt.whitelist_groups)} 个 / 黑名单 {len(flt.blacklist_groups)} 个）\n"
            f"今日({stats.today_date})新增：{stats.today_saved} 张\n"
            f"累计已存：{stats.total_saved} 张（{_format_bytes(stats.total_bytes)}）\n"
            f"累计去重拦截：{stats.total_duplicate_hits} 次"
            f"（精确一致 {stats.exact_duplicate_hits} / 感知近似 {stats.perceptual_duplicate_hits}）\n"
            f"去重策略：{self.archive_config.dedup.mode} / 范围：{self.archive_config.dedup.scope}"
        )
        yield event.plain_result(text)

    @imgarchive_group.command("filter", alias={"筛选"})
    async def cmd_filter(self, event: AstrMessageEvent):
        """查看当前群聊黑白名单与图片筛选规则。"""
        flt = self.archive_config.filter
        cur_gid = str(event.get_group_id() or "").strip()
        cur_line = ""
        if cur_gid:
            allowed = "会保存" if flt.is_group_allowed(cur_gid) else "已忽略"
            cur_line = f"当前群({cur_gid})状态：{allowed}\n"
        formats = (
            ", ".join(sorted(f.lstrip(".") for f in flt.allowed_formats))
            if flt.allowed_formats
            else "全部格式"
        )
        text = (
            f"群图片筛选设置：\n"
            f"过滤模式：{flt.group_filter_mode}\n"
            f"{cur_line}"
            f"白名单群号：{_format_id_list(flt.whitelist_groups)}\n"
            f"黑名单群号：{_format_id_list(flt.blacklist_groups)}\n"
            f"黑名单发送者：{_format_id_list(flt.blacklist_senders)}\n"
            f"跳过动图：{'是' if flt.skip_animated else '否'} | 允许格式：{formats}\n"
            f"最小尺寸：{flt.min_width}x{flt.min_height} | 大小范围：{flt.min_file_bytes}~{flt.max_file_bytes} B"
        )
        yield event.plain_result(text)

    @_admin_only()
    @imgarchive_group.command("mode", alias={"模式"})
    async def cmd_mode(self, event: AstrMessageEvent, mode: str = ""):
        """切换群过滤模式：all / whitelist / blacklist（仅管理员）。"""
        if hasattr(event, "is_admin") and not event.is_admin():
            yield event.plain_result("该指令仅管理员可用。")
            return
        normalized = str(mode or "").strip().lower()
        if normalized not in VALID_GROUP_FILTER_MODES:
            yield event.plain_result(
                "无效模式，请使用：/imgarchive mode <all|whitelist|blacklist>"
            )
            return
        async with self._save_lock:
            flt = self._ensure_filter_dict()
            flt["group_filter_mode"] = normalized
            self._reload_and_persist_config()
        yield event.plain_result(f"群聊过滤模式已切换为：{normalized}。")

    @_admin_only()
    @imgarchive_group.command("allow", alias={"白名单添加"})
    async def cmd_allow(self, event: AstrMessageEvent, group_id: str = ""):
        """将当前群或指定群号加入白名单（仅管理员）。"""
        if hasattr(event, "is_admin") and not event.is_admin():
            yield event.plain_result("该指令仅管理员可用。")
            return
        target = self._resolve_target_group_id(event, group_id)
        if not target:
            yield event.plain_result("请指定群号，或在群聊中直接发送 /imgarchive allow。")
            return
        async with self._save_lock:
            flt = self._ensure_filter_dict()
            wl = set(self.archive_config.filter.whitelist_groups)
            wl.add(target)
            flt["whitelist_groups"] = sorted(wl)
            self._reload_and_persist_config()
        mode_hint = (
            ""
            if self.archive_config.filter.group_filter_mode == "whitelist"
            else f"\n提示：当前过滤模式为 {self.archive_config.filter.group_filter_mode}，如需仅存白名单群请执行 /imgarchive mode whitelist。"
        )
        yield event.plain_result(f"已将群 {target} 加入白名单。{mode_hint}")

    @_admin_only()
    @imgarchive_group.command("unallow", alias={"白名单移除"})
    async def cmd_unallow(self, event: AstrMessageEvent, group_id: str = ""):
        """将当前群或指定群号移出白名单（仅管理员）。"""
        if hasattr(event, "is_admin") and not event.is_admin():
            yield event.plain_result("该指令仅管理员可用。")
            return
        target = self._resolve_target_group_id(event, group_id)
        if not target:
            yield event.plain_result("请指定群号，或在群聊中直接发送 /imgarchive unallow。")
            return
        async with self._save_lock:
            flt = self._ensure_filter_dict()
            wl = set(self.archive_config.filter.whitelist_groups)
            existed = target in wl
            wl.discard(target)
            flt["whitelist_groups"] = sorted(wl)
            self._reload_and_persist_config()
        msg = f"已将群 {target} 移出白名单。" if existed else f"群 {target} 不在白名单中。"
        yield event.plain_result(msg)

    @_admin_only()
    @imgarchive_group.command("block", alias={"黑名单添加"})
    async def cmd_block(self, event: AstrMessageEvent, group_id: str = ""):
        """将当前群或指定群号加入黑名单（仅管理员）。"""
        if hasattr(event, "is_admin") and not event.is_admin():
            yield event.plain_result("该指令仅管理员可用。")
            return
        target = self._resolve_target_group_id(event, group_id)
        if not target:
            yield event.plain_result("请指定群号，或在群聊中直接发送 /imgarchive block。")
            return
        async with self._save_lock:
            flt = self._ensure_filter_dict()
            bl = set(self.archive_config.filter.blacklist_groups)
            bl.add(target)
            flt["blacklist_groups"] = sorted(bl)
            self._reload_and_persist_config()
        mode_hint = (
            ""
            if self.archive_config.filter.group_filter_mode in ("blacklist", "whitelist")
            else "\n提示：当前过滤模式为 all，如需启用黑名单过滤请执行 /imgarchive mode blacklist。"
        )
        yield event.plain_result(f"已将群 {target} 加入黑名单。{mode_hint}")

    @_admin_only()
    @imgarchive_group.command("unblock", alias={"黑名单移除"})
    async def cmd_unblock(self, event: AstrMessageEvent, group_id: str = ""):
        """将当前群或指定群号移出黑名单（仅管理员）。"""
        if hasattr(event, "is_admin") and not event.is_admin():
            yield event.plain_result("该指令仅管理员可用。")
            return
        target = self._resolve_target_group_id(event, group_id)
        if not target:
            yield event.plain_result("请指定群号，或在群聊中直接发送 /imgarchive unblock。")
            return
        async with self._save_lock:
            flt = self._ensure_filter_dict()
            bl = set(self.archive_config.filter.blacklist_groups)
            existed = target in bl
            bl.discard(target)
            flt["blacklist_groups"] = sorted(bl)
            self._reload_and_persist_config()
        msg = f"已将群 {target} 移出黑名单。" if existed else f"群 {target} 不在黑名单中。"
        yield event.plain_result(msg)

    @_admin_only()
    @imgarchive_group.command("toggle", alias={"开关"})
    async def cmd_toggle(self, event: AstrMessageEvent):
        """暂停或恢复群图片自动归档（仅管理员）。"""
        if hasattr(event, "is_admin") and not event.is_admin():
            yield event.plain_result("该指令仅管理员可用。")
            return
        self._runtime_enabled = not self._runtime_enabled
        async with self._save_lock:
            self.raw_config["enabled"] = self._runtime_enabled
            self._reload_and_persist_config()
        state = "已开启" if self._runtime_enabled else "已暂停"
        yield event.plain_result(f"群图片自动归档{state}。")

    @_admin_only()
    @imgarchive_group.command("dedup", alias={"去重扫描"})
    async def cmd_dedup(self, event: AstrMessageEvent, mode: str = "dry-run"):
        """扫描归档目录补建索引并清理重复图片（仅管理员）。

        用法：
        - /imgarchive dedup          仅扫描报告，不移动/删除文件
        - /imgarchive dedup apply    将重复图片移至 _duplicates 目录
        - /imgarchive dedup delete   直接删除重复图片
        """
        if hasattr(event, "is_admin") and not event.is_admin():
            yield event.plain_result("该指令仅管理员可用。")
            return
        normalized = str(mode or "dry-run").strip().lower()
        apply = normalized in {"apply", "move", "delete", "clean"}
        delete = normalized == "delete"

        async with self._save_lock:
            report = await asyncio.to_thread(
                self.store.scan_and_dedup,
                apply=apply,
                delete=delete,
            )

        action_note = (
            f"已删除 {report.removed_or_moved} 张重复图"
            if (apply and delete)
            else f"已将 {report.removed_or_moved} 张重复图移至 _duplicates 目录"
            if apply
            else "当前为预览模式（未修改文件），如需清理请执行 /imgarchive dedup apply"
        )
        text = (
            f"目录去重扫描完成：\n"
            f"扫描文件：{report.scanned_files} 张\n"
            f"补入索引：{report.newly_indexed} 张\n"
            f"发现重复：{len(report.duplicate_files)} 张\n"
            f"处理结果：{action_note}"
        )
        yield event.plain_result(text)
