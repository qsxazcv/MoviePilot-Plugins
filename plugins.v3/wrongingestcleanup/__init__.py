"""MoviePilot 插件：旧落点联动清理。

MoviePilot 识别错误时会把同一个下载文件硬链接到错误的剧集/电影目录；Muvyo（原
MediaVault）监控入库后，会在 115 网盘「影库」与 Emby 中留下错误条目并生成 STRM。
当用户修正识别或命名模板、在 MoviePilot 重新整理出正确条目后，本插件比对同一源文件
的整理落点变化，自动通过 Emby 接口删除此前错入库的旧条目，从而触发 Muvyo 的删除联动，
把网盘文件与 STRM 记录一起清掉。
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.schemas.types import EventType, MessageType
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.notification import PluginNotificationSample, PluginNotificationType
from app.sdk.plugin import _PluginBase
from app.sdk.services import MediaServerHelper

LEDGER_KEY = "ledger"
RECORDS_KEY = "records"
SEEN_KEY = "seen"
MAX_LEDGER_ENTRIES = 2000
MAX_RECORDS = 200
MAX_SEEN_ENTRIES = 3000
CLEANUP_ATTEMPTS = 3
ATTEMPT_DELAYS = (0, 15, 45)
MEDIA_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
    ".rmvb", ".webm", ".m4v", ".mpg", ".mpeg", ".iso",
}
DEFAULT_PATH_MAPPINGS = "/volume4/link => /volume4/strm"

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "dry_run": True,
    "emby_server": "",
    "path_mappings": DEFAULT_PATH_MAPPINGS,
    "manual_paths": "",
    "run_manual": False,
    "notify": True,
    "remove_empty_dirs": True,
    "mv_url": "",
    "mv_api_key": "",
    "mv_delete_records": True,
}

STATUS_LABELS = {
    "deleted": "已删除",
    "dry_run": "演练（未真删）",
    "not_found": "未找到条目",
    "error": "失败",
    "skipped": "已跳过",
}
STATUS_COLORS = {
    "deleted": "success",
    "dry_run": "info",
    "not_found": "warning",
    "error": "error",
    "skipped": "grey",
}

NOTICE_DELETED = "cleanup_deleted"
NOTICE_DRY_RUN = "cleanup_dry_run"
NOTICE_NOT_FOUND = "cleanup_not_found"
NOTICE_ERROR = "cleanup_error"
RESULT_NOTICE_TYPES = {
    "deleted": NOTICE_DELETED,
    "dry_run": NOTICE_DRY_RUN,
    "not_found": NOTICE_NOT_FOUND,
    "error": NOTICE_ERROR,
    "skipped": NOTICE_DRY_RUN,
}


def _now() -> str:
    """返回当前本地时间字符串。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _field(obj: Any, key: str, default: Any = None) -> Any:
    """兼容字典与对象两种事件负载的字段读取。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _text(value: Any) -> str:
    """把任意标量（含枚举）转为去空白字符串。"""
    if value is None:
        return ""
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, (list, tuple)):
        for item in value:
            text = _text(item)
            if text:
                return text
        return ""
    if isinstance(value, dict):
        return ""
    return str(value).strip()


def _first(*values: Any) -> str:
    """返回第一个非空的字符串值。"""
    for value in values:
        text = _text(value)
        if text:
            return text
    return ""


def _path_of(item: Any) -> str:
    """读取文件项或路径对象中的路径文本。"""
    if item is None:
        return ""
    if isinstance(item, str):
        return item.strip()
    path = _field(item, "path")
    return _text(path)


def _iterable(value: Any) -> Iterable[Any]:
    """把单个值或容器统一为可迭代对象。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _is_media_path(path: str) -> bool:
    """判断路径是否为常见视频媒体扩展名。"""
    return os.path.splitext(str(path or ""))[1].lower() in MEDIA_EXTENSIONS


def _swap_to_strm(path: str) -> str:
    """把媒体路径换算为同目录、同名的 STRM 路径。"""
    if not path:
        return ""
    base, ext = os.path.splitext(path)
    if not ext:
        return ""
    if ext.lower() == ".strm":
        return path
    return f"{base}.strm"


def _normalize_prefix(prefix: str) -> str:
    """去掉路径前缀末尾的斜杠。"""
    return str(prefix or "").strip().rstrip("/")


def _notice_text(record: Dict[str, Any]) -> str:
    """按清理记录生成默认通知正文（各渠道与消息历史共用）。"""
    status = str(record.get("status") or "")
    label = STATUS_LABELS.get(status, status)
    lines = [
        f"结果：{label}",
        f"旧路径：{record.get('old_path') or ''}",
    ]
    if record.get("item_name"):
        lines.append(f"条目：{record['item_name']}")
    if record.get("title"):
        lines.append(f"媒体：{record['title']}")
    if record.get("message"):
        lines.append(f"说明：{record['message']}")
    return "\n".join(lines)


def _notice_variables(record: Dict[str, Any]) -> Dict[str, Any]:
    """把清理记录投影为插件通知模板可用的顶层变量（纯 JSON 数据）。"""
    status = str(record.get("status") or "")
    new_dests = [str(p) for p in (record.get("new_dests") or []) if str(p).strip()]
    return {
        "result": status,
        "result_label": STATUS_LABELS.get(status, status),
        "media_title": str(record.get("title") or ""),
        "media_year": str(record.get("year") or ""),
        "media_source": str(record.get("media_source") or ""),
        "media_id": str(record.get("media_id") or ""),
        "old_path": str(record.get("old_path") or ""),
        "new_paths": new_dests,
        "new_path": "、".join(new_dests),
        "src_path": str(record.get("src") or ""),
        "emby_path": str(record.get("emby_path") or ""),
        "item_id": str(record.get("item_id") or ""),
        "item_name": str(record.get("item_name") or ""),
        "detail": str(record.get("message") or ""),
        "time": str(record.get("time") or ""),
    }


def _build_notification_types() -> List[PluginNotificationType]:
    """声明本插件全部通知类型与固定预览样本（不访问配置或外部服务）。"""
    sample_old = (
        "/volume4/link/国产剧/示例旧剧 (2026) {tmdbid=10001}/Season 1/"
        "示例旧剧.S01E01.2026.2160p.WEB-DL.H265.AAC-ADWeb.mkv"
    )
    sample_new = (
        "/volume4/link/国产剧/正确剧名 (2026) {tmdbid=10002}/Season 1/"
        "正确剧名.S01E01.2026.2160p.WEB-DL.H265.AAC-ADWeb.mkv"
    )
    base_sample: Dict[str, Any] = {
        "time": "2026-12-20 23:00:00",
        "old_path": sample_old,
        "new_dests": [sample_new],
        "title": "正确剧名",
        "year": "2026",
        "media_source": "themoviedb",
        "media_id": "10002",
        "src": "/volume4/115/待整理/示例旧剧.S01E01.mkv",
        "emby_path": (
            "/volume4/strm/国产剧/示例旧剧 (2026) {tmdbid=10001}/Season 1/"
            "示例旧剧.S01E01.2026.2160p.WEB-DL.H265.AAC-ADWeb.strm"
        ),
        "item_id": "1000001",
        "item_name": "示例旧剧 S01E01",
    }
    specs = [
        (
            NOTICE_DELETED,
            "已清理旧条目",
            "识别纠错后成功删除 Emby 旧条目并触发 Muvyo 联动清理时发送",
            dict(base_sample, status="deleted", message="已删除旧条目，等待 Muvyo 联动清理网盘与 STRM；已删除 Muvyo 整理记录 1 条"),
        ),
        (
            NOTICE_DRY_RUN,
            "演练待清理",
            "演练模式下发现可清理旧条目时发送，不会实际删除",
            dict(base_sample, status="dry_run", message="演练模式，未真正删除；将同时删除 Muvyo 整理记录 1 条"),
        ),
        (
            NOTICE_NOT_FOUND,
            "未找到条目",
            "旧路径在 Emby 中找不到对应已入库条目时发送",
            dict(base_sample, status="not_found", message="Emby 中未找到该旧路径的已入库条目"),
        ),
        (
            NOTICE_ERROR,
            "清理失败",
            "调用 Emby 删除接口失败、缺少 Emby 配置或条目删除后仍存在时发送",
            dict(base_sample, status="error", message="调用 Emby 删除接口失败"),
        ),
    ]
    result: List[PluginNotificationType] = []
    for notice_type, name, description, record in specs:
        result.append(
            PluginNotificationType(
                type=notice_type,
                name=name,
                description=description,
                sample=PluginNotificationSample(
                    title="旧落点联动清理",
                    text=_notice_text(record),
                    variables=_notice_variables(record),
                ),
            )
        )
    return result


class WrongIngestCleanup(_PluginBase):
    """旧落点联动清理插件。"""

    plugin_name = "旧落点联动清理"
    plugin_desc = (
        "MP 纠错重新整理后，自动通过 Emby 删除 Muvyo 中此前错入库的旧条目，"
        "触发网盘与 STRM 联动清理。"
    )
    plugin_icon = "https://raw.githubusercontent.com/qsxazcv/MoviePilot-Plugins/main/icons/wrongingestcleanup.png"
    plugin_version = "1.2.1"
    plugin_author = "qsxazcv"
    author_url = "https://github.com/qsxazcv"
    plugin_label = "工具,整理,Emby,Muvyo"
    plugin_config_prefix = "wrongingestcleanup_"
    plugin_order = 30
    auth_level = 1

    def __init__(self) -> None:
        """初始化插件运行状态与数据锁。"""
        super().__init__()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._config: Dict[str, Any] = dict(DEFAULT_CONFIG)
        self._enabled = False
        self._mappings: List[Tuple[str, str]] = []

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置、解析路径映射，并按需触发一次手动清理。"""
        self._stop.clear()
        merged = dict(DEFAULT_CONFIG)
        if isinstance(config, dict):
            merged.update({key: value for key, value in config.items() if value is not None})
        self._config = merged
        self._enabled = bool(merged.get("enabled", True))
        self._mappings = self._parse_mappings(merged.get("path_mappings"))
        if not self._enabled:
            logger.info("旧落点联动清理插件已停用")
        if merged.get("run_manual"):
            paths = self._parse_manual_paths(merged.get("manual_paths"))
            self._config["run_manual"] = False
            self.update_config({**self._config, "run_manual": False})
            if paths:
                logger.info(f"旧落点联动清理：开始手动清理 {len(paths)} 条路径")
                threading.Thread(
                    target=self._manual_worker, args=(paths,), daemon=True,
                    name="WrongIngestCleanup-manual",
                ).start()

    def stop_service(self) -> None:
        """停止插件后台重试循环。"""
        self._stop.set()

    def get_state(self) -> bool:
        """返回插件总开关状态。"""
        return self._enabled

    def get_api(self) -> List[Dict[str, Any]]:
        """本插件不注册对外 API。"""
        return []

    def get_notification_types(self) -> List[PluginNotificationType]:
        """向宿主通知模板设置页声明本插件的通知类型与预览样本。"""
        return _build_notification_types()

    # ------------------------------------------------------------------ #
    # 配置读取辅助
    # ------------------------------------------------------------------ #

    def _dry_run(self) -> bool:
        """当前是否演练模式（只记录不删除）。"""
        return bool(self._config.get("dry_run", True))

    def _notify_enabled(self) -> bool:
        """当前是否发送清理通知。"""
        return bool(self._config.get("notify", True))

    def _remove_empty_dirs(self) -> bool:
        """是否清理删除后残留的空目录。"""
        return bool(self._config.get("remove_empty_dirs", True))

    # ------------------------------------------------------------------ #
    # 配置表单 / 详情页
    # ------------------------------------------------------------------ #

    @staticmethod
    def _col(cols: int, md: int, content: List[Dict[str, Any]]) -> Dict[str, Any]:
        """生成一个栅格列组件。"""
        return {"component": "VCol", "props": {"cols": cols, "md": md}, "content": content}

    @staticmethod
    def _row(*cols: Dict[str, Any]) -> Dict[str, Any]:
        """生成一个栅格行组件。"""
        return {"component": "VRow", "content": list(cols)}

    def _emby_server_names(self) -> List[str]:
        """读取已启用的 Emby 服务器名称，供配置页选择。"""
        try:
            configs = MediaServerHelper().get_configs() or {}
        except Exception as err:  # noqa: BLE001 - 读取失败只影响下拉选项
            logger.debug(f"旧落点联动清理：读取 Emby 服务器列表失败：{err}")
            return []
        return [
            str(name)
            for name, conf in configs.items()
            if str(getattr(conf, "type", "")).lower() == "emby"
        ]

    def get_form(self) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
        """拼装插件配置页面与默认配置。"""
        server_items = [{"title": name, "value": name} for name in self._emby_server_names()]
        components: List[Dict[str, Any]] = [
            {
                "component": "VForm",
                "content": [
                    self._row(
                        self._col(12, 4, [{
                            "component": "VSwitch",
                            "props": {"model": "enabled", "label": "启用插件"},
                        }]),
                        self._col(12, 4, [{
                            "component": "VSwitch",
                            "props": {
                                "model": "dry_run",
                                "label": "演练模式（只记录不删除）",
                                "hint": "先演练确认记录的旧路径无误，再关闭它才会真正删除",
                                "persistent-hint": True,
                            },
                        }]),
                        self._col(12, 4, [{
                            "component": "VSwitch",
                            "props": {"model": "notify", "label": "清理时发送通知"},
                        }]),
                    ),
                    self._row(
                        self._col(12, 6, [{
                            "component": "VSelect",
                            "props": {
                                "model": "emby_server",
                                "label": "Emby 服务器",
                                "items": server_items,
                                "clearable": True,
                                "hint": "留空自动使用第一台已启用的 Emby",
                                "persistent-hint": True,
                            },
                        }]),
                        self._col(12, 6, [{
                            "component": "VSwitch",
                            "props": {
                                "model": "remove_empty_dirs",
                                "label": "同时清理空的 STRM 目录",
                                "hint": "删除旧条目后，顺带移除因此变空的季/剧集目录",
                                "persistent-hint": True,
                            },
                        }]),
                    ),
                    self._row(
                        self._col(12, 12, [{
                            "component": "VTextarea",
                            "props": {
                                "model": "path_mappings",
                                "label": "路径映射（每行一条：MP 路径前缀 => STRM 路径前缀）",
                                "rows": 2,
                                "placeholder": "/volume4/link => /volume4/strm",
                                "hint": "把 MP 整理后的目标路径换算为 Muvyo 生成的 STRM 路径，用于在 Emby 里定位旧条目",
                                "persistent-hint": True,
                            },
                        }]),
                    ),
                    self._row(
                        self._col(12, 12, [{
                            "component": "VTextarea",
                            "props": {
                                "model": "manual_paths",
                                "label": "手动清理路径（每行一条：旧入库的 Emby/STRM 路径，或 MP 旧目标路径）",
                                "rows": 3,
                                "placeholder": "/volume4/strm/国产剧/错误的剧 (2026) {tmdbid=12345}/Season 1/xxx.strm",
                                "hint": "用于清理插件安装前就已错入库的条目，以及自动比对漏掉的情况",
                                "persistent-hint": True,
                            },
                        }]),
                    ),
                    self._row(
                        self._col(12, 12, [{
                            "component": "VSwitch",
                            "props": {
                                "model": "run_manual",
                                "label": "保存后立即执行一次手动清理",
                                "hint": "一次性开关，执行后会自行关闭",
                                "persistent-hint": True,
                            },
                        }]),
                    ),
                    self._row(
                        self._col(12, 5, [{
                            "component": "VTextField",
                            "props": {
                                "model": "mv_url",
                                "label": "Muvyo 地址",
                                "placeholder": "http://192.168.5.100:7811",
                                "hint": "留空时自动使用媒体服务器里配置的 Muvyo 地址",
                                "persistent-hint": True,
                            },
                        }]),
                        self._col(12, 5, [{
                            "component": "VTextField",
                            "props": {
                                "model": "mv_api_key",
                                "label": "Muvyo API Key",
                                "type": "password",
                                "hint": "Muvyo 系统配置里的 API Key，留空时自动取媒体服务器里的配置",
                                "persistent-hint": True,
                            },
                        }]),
                        self._col(12, 2, [{
                            "component": "VSwitch",
                            "props": {
                                "model": "mv_delete_records",
                                "label": "联动删整理记录",
                                "hint": "删除旧条目后，顺带删除 Muvyo 中对应的整理记录",
                                "persistent-hint": True,
                            },
                        }]),
                    ),
                ],
            }
        ]
        return components, dict(DEFAULT_CONFIG)

    def get_page(self) -> Optional[List[Dict[str, Any]]]:
        """拼装详情页：当前模式提示与最近清理记录表。"""
        records = self.get_data(RECORDS_KEY) or []
        if not isinstance(records, list):
            records = []
        rows = list(reversed(records[-50:]))
        mode_text = (
            "当前为演练模式：只记录将要清理的条目，不会真正删除。"
            if self._dry_run()
            else "当前为真实删除模式：会调用 Emby 删除旧条目，联动 Muvyo 清理网盘与 STRM。"
        )
        page: List[Dict[str, Any]] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "warning" if self._dry_run() else "success",
                    "variant": "tonal",
                    "density": "compact",
                    "class": "mb-3",
                    "text": mode_text,
                },
            }
        ]
        if not rows:
            page.append({
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": (
                        "暂无清理记录。自动清理只会在同一源文件被重新整理到不同目标路径时触发；"
                        "安装前已存在的错入库条目，请在上方「手动清理路径」中填写后执行一次。"
                    ),
                },
            })
            return page
        body: List[Dict[str, Any]] = []
        for row in rows:
            item_label = _first(row.get("item_name"), row.get("item_id"), row.get("emby_path"))
            body.append({
                "component": "tr",
                "content": [
                    {"component": "td", "text": str(row.get("time") or "")},
                    {"component": "td", "text": str(row.get("old_path") or "")},
                    {"component": "td", "text": str(item_label or "")},
                    {
                        "component": "td",
                        "content": [{
                            "component": "VChip",
                            "props": {
                                "size": "small",
                                "variant": "tonal",
                                "color": STATUS_COLORS.get(str(row.get("status") or ""), "grey"),
                            },
                            "text": STATUS_LABELS.get(
                                str(row.get("status") or ""), str(row.get("status") or "")
                            ),
                        }],
                    },
                    {"component": "td", "text": str(row.get("message") or "")},
                ],
            })
        page.append({
            "component": "VTable",
            "props": {"density": "comfortable", "hover": True},
            "content": [
                {
                    "component": "thead",
                    "content": [{
                        "component": "tr",
                        "content": [
                            {"component": "th", "text": "时间"},
                            {"component": "th", "text": "旧落点路径"},
                            {"component": "th", "text": "Emby 条目"},
                            {"component": "th", "text": "结果"},
                            {"component": "th", "text": "说明"},
                        ],
                    }],
                },
                {"component": "tbody", "content": body},
            ],
        })
        return page

    # ------------------------------------------------------------------ #
    # 事件处理
    # ------------------------------------------------------------------ #

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Any) -> None:
        """监听整理完成事件，比对同一源文件历史落点并在变化时异步清理旧条目。"""
        if not self._enabled:
            return
        try:
            data = getattr(event, "event_data", None)
            info = self._extract_transfer(data)
            if not info:
                return
            if not self._remember_event(info.get("fingerprint")):
                return
            threading.Thread(
                target=self._handle_transfer, args=(info,), daemon=True,
                name="WrongIngestCleanup-transfer",
            ).start()
        except Exception as err:  # noqa: BLE001 - 事件回调异常不能影响整理链路
            logger.error(f"旧落点联动清理：处理整理完成事件失败：{err}")

    @classmethod
    def _extract_transfer(cls, data: Any) -> Optional[Dict[str, Any]]:
        """从整理完成事件负载中提取源路径、目标文件与媒体身份。"""
        if data is None:
            return None
        transferinfo = _field(data, "transferinfo")
        if transferinfo is None or not bool(_field(transferinfo, "success", True)):
            return None
        fileitem = _field(data, "fileitem") or _field(transferinfo, "fileitem")
        src = _path_of(fileitem)
        dests: List[str] = []
        for raw in _iterable(_field(transferinfo, "file_list_new")):
            path = _text(raw)
            if path and _is_media_path(path) and path not in dests:
                dests.append(path)
        if not dests:
            path = _path_of(_field(transferinfo, "target_item"))
            if path and _is_media_path(path):
                dests.append(path)
        if not dests:
            return None
        mediainfo = _field(data, "mediainfo")
        meta = _field(data, "meta")
        download_hash = _first(_field(data, "download_hash"))
        key = src or (f"hash:{download_hash}" if download_hash else "")
        if not key:
            return None
        history_id = _field(data, "transfer_history_id")
        fingerprint = hashlib.sha1(
            "|".join([key, ",".join(dests), str(history_id or "")]).encode("utf-8", "ignore")
        ).hexdigest()
        return {
            "key": key,
            "src": src,
            "dests": dests,
            "title": _first(
                _field(mediainfo, "title"),
                _field(meta, "cn_name"),
                _field(meta, "en_name"),
                _field(meta, "name"),
            ),
            "year": _first(_field(mediainfo, "year"), _field(meta, "year")),
            "media_id": _first(_field(mediainfo, "media_id"), _field(meta, "media_id")),
            "media_source": _first(
                _field(mediainfo, "media_source"), _field(meta, "media_source")
            ),
            "history_id": history_id,
            "fingerprint": fingerprint,
        }

    def _remember_event(self, fingerprint: str) -> bool:
        """记录事件指纹，返回是否首次见到（重复投递返回 False）。"""
        if not fingerprint:
            return True
        with self._lock:
            seen = self.get_data(SEEN_KEY) or {}
            if not isinstance(seen, dict):
                seen = {}
            if fingerprint in seen:
                return False
            seen[fingerprint] = _now()
            seen = self._trim_mapping(seen, MAX_SEEN_ENTRIES, None)
            self.save_data(SEEN_KEY, seen)
            return True

    @staticmethod
    def _trim_mapping(mapping: Dict[str, Any], limit: int, field: Optional[str]) -> Dict[str, Any]:
        """按更新时间或插入顺序裁剪映射，避免插件数据无限增长。"""
        if len(mapping) <= limit:
            return mapping
        if field:
            ordered = sorted(mapping.items(), key=lambda pair: str(pair[1].get(field, "") if isinstance(pair[1], dict) else ""))
        else:
            ordered = list(mapping.items())
        return dict(ordered[-limit:])

    # ------------------------------------------------------------------ #
    # 整理落点比对
    # ------------------------------------------------------------------ #

    def _handle_transfer(self, info: Dict[str, Any]) -> None:
        """记录新的整理落点，并在同一源文件落点变化时清理旧错条目。"""
        key = info["key"]
        dests = list(info["dests"])
        with self._lock:
            ledger = self.get_data(LEDGER_KEY) or {}
            if not isinstance(ledger, dict):
                ledger = {}
            previous = ledger.get(key) if isinstance(ledger.get(key), dict) else None
            old_dests = [
                str(item) for item in (previous.get("dests") or []) if str(item).strip()
            ] if previous else []
            ledger[key] = {
                "src": info.get("src"),
                "dests": dests,
                "title": info.get("title"),
                "year": info.get("year"),
                "media_id": info.get("media_id"),
                "media_source": info.get("media_source"),
                "history_id": info.get("history_id"),
                "updated_at": _now(),
            }
            ledger = self._trim_mapping(ledger, MAX_LEDGER_ENTRIES, "updated_at")
            self.save_data(LEDGER_KEY, ledger)
        stale_dests = [path for path in old_dests if path not in dests]
        for path in stale_dests:
            if self._stop.is_set():
                break
            self._cleanup_stale_path(path, dests, info)

    def _manual_worker(self, paths: List[str]) -> None:
        """处理配置页提交的一次性手动清理路径。"""
        for path in paths:
            if self._stop.is_set():
                break
            self._cleanup_stale_path(path, [], {"title": "手动清理", "src": ""})

    # ------------------------------------------------------------------ #
    # 清理旧条目
    # ------------------------------------------------------------------ #

    def _cleanup_stale_path(
        self, old_path: str, new_dests: List[str], info: Dict[str, Any]
    ) -> None:
        """把旧落点换算为 Emby 条目，按需删除以触发 Muvyo 联动清理。"""
        if not old_path:
            return
        if old_path in (new_dests or []):
            logger.debug(f"旧落点联动清理：旧路径仍是当前目标，跳过 {old_path}")
            return
        candidates = self._emby_candidates(old_path)
        if not candidates:
            return
        connection = self._emby_connection()
        if not connection:
            self._add_record(old_path, info, status="error", message="未找到可用的 Emby 服务器，请检查插件配置")
            return
        host, api_key = connection
        items: List[Dict[str, Any]] = []
        for delay in ATTEMPT_DELAYS[:CLEANUP_ATTEMPTS]:
            if self._stop.is_set():
                return
            if delay:
                time.sleep(delay)
            found: List[Dict[str, Any]] = []
            for candidate in candidates:
                found.extend(self._find_emby_items(host, api_key, candidate))
            unique: List[Dict[str, Any]] = []
            seen_ids = set()
            for item in found:
                item_id = _text(item.get("Id"))
                if not item_id or item_id in seen_ids:
                    continue
                item_path = _text(item.get("Path"))
                if item_path not in candidates:
                    continue
                if _text(item.get("Type")) not in ("Episode", "Movie"):
                    continue
                seen_ids.add(item_id)
                unique.append(item)
            if unique:
                items = unique
                break
        if not items:
            self._add_record(old_path, info, status="not_found", message="Emby 中未找到该旧路径的已入库条目")
            return
        for item in items:
            item_id = _text(item.get("Id"))
            item_path = _text(item.get("Path"))
            item_name = _text(item.get("Name"))
            label = self._item_label(item)
            if self._dry_run():
                preview_message = "演练模式，未真正删除"
                if self._mv_enabled():
                    preview_message = f"{preview_message}；{self._preview_mv_records(old_path, candidates)}"
                self._add_record(
                    old_path, info, status="dry_run", emby_path=item_path,
                    item_id=item_id, item_name=label, message=preview_message,
                )
                continue
            ok = self._delete_emby_item(host, api_key, item_id)
            if not ok:
                self._add_record(
                    old_path, info, status="error", emby_path=item_path,
                    item_id=item_id, item_name=label, message="调用 Emby 删除接口失败",
                )
                continue
            if not self._wait_item_removed(host, api_key, item_path):
                self._add_record(
                    old_path, info, status="error", emby_path=item_path,
                    item_id=item_id, item_name=label, message="删除后条目仍存在于 Emby",
                )
                continue
            self._clean_local_artifacts(item_path)
            message = "已删除旧条目，等待 Muvyo 联动清理网盘与 STRM"
            if self._mv_enabled():
                mv_text = self._delete_mv_records(old_path, candidates)
                if mv_text:
                    message = f"{message}；{mv_text}"
            self._add_record(
                old_path, info, status="deleted", emby_path=item_path,
                item_id=item_id, item_name=label, message=message,
            )
            logger.info(f"旧落点联动清理：已删除旧条目 {item_name or item_id} ({item_path})")

    def _item_label(self, item: Dict[str, Any]) -> str:
        """拼接 Emby 条目的人类可读名称。"""
        series = _text(item.get("SeriesName"))
        season = _field(item, "ParentIndexNumber")
        episode = _field(item, "IndexNumber")
        name = _text(item.get("Name"))
        parts = [series] if series else []
        episode_text = ""
        if isinstance(season, int) and isinstance(episode, int):
            episode_text = f"S{season:02d}E{episode:02d}"
        elif name:
            episode_text = name
        if episode_text:
            parts.append(episode_text)
        return " ".join(parts) if parts else name

    def _emby_connection(self) -> Optional[Tuple[str, str]]:
        """按插件配置选择已启用的 Emby 服务器，返回地址与 API Key。"""
        preferred = str(self._config.get("emby_server") or "").strip()
        try:
            configs = MediaServerHelper().get_configs() or {}
        except Exception as err:  # noqa: BLE001
            logger.error(f"旧落点联动清理：读取 Emby 配置失败：{err}")
            return None
        ordered = list(configs.items())
        if preferred:
            ordered = [(name, conf) for name, conf in ordered if str(name) == preferred]
        for name, conf in ordered:
            if str(getattr(conf, "type", "")).lower() != "emby":
                continue
            raw = getattr(conf, "config", {}) or {}
            if not isinstance(raw, dict):
                continue
            host = _text(raw.get("host")).rstrip("/")
            api_key = _text(raw.get("apikey"))
            if not host or not api_key:
                continue
            if not host.startswith(("http://", "https://")):
                host = f"http://{host}"
            return host, api_key
        return None

    def _parse_mappings(self, raw: Any) -> List[Tuple[str, str]]:
        """解析「MP 前缀 => STRM 前缀」形式的路径映射配置。"""
        mappings: List[Tuple[str, str]] = []
        for line in str(raw or "").splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            if "=>" in text:
                left, right = text.split("=>", 1)
            elif "->" in text:
                left, right = text.split("->", 1)
            else:
                continue
            source = _normalize_prefix(left)
            target = _normalize_prefix(right)
            if source and target and (source, target) not in mappings:
                mappings.append((source, target))
        return mappings

    @staticmethod
    def _parse_manual_paths(raw: Any) -> List[str]:
        """解析手动清理路径列表。"""
        paths: List[str] = []
        for line in str(raw or "").splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            if text not in paths:
                paths.append(text)
        return paths

    def _apply_mapping(self, path: str, source: str, target: str) -> str:
        """按一条前缀映射换算路径，未命中返回空串。"""
        if not path or not source or not target:
            return ""
        if path == source:
            return target
        if path.startswith(f"{source}/"):
            return f"{target}{path[len(source):]}"
        return ""

    def _emby_candidates(self, old_path: str) -> List[str]:
        """把旧落点路径换算为可能出现在 Emby 中的 STRM 路径候选。"""
        path = str(old_path or "").strip()
        if not path:
            return []
        candidates: List[str] = [path]
        for source, target in self._mappings:
            mapped = self._apply_mapping(path, source, target)
            if not mapped:
                continue
            candidates.append(mapped)
            swapped = _swap_to_strm(mapped)
            if swapped:
                candidates.append(swapped)
        swapped = _swap_to_strm(path)
        if swapped:
            candidates.append(swapped)
        result: List[str] = []
        for item in candidates:
            if item and item not in result:
                result.append(item)
        return result

    @staticmethod
    def _find_emby_items(host: str, api_key: str, path: str) -> List[Dict[str, Any]]:
        """按精确路径查询 Emby 中已入库的条目。"""
        res = RequestUtils().get_res(
            f"{host}/emby/Items",
            params={
                "api_key": api_key,
                "Recursive": "true",
                "Path": path,
                "Fields": "Path,SeriesId,ParentIndexNumber,IndexNumber,SeriesName",
            },
        )
        if res is None:
            return []
        try:
            if res.status_code != 200:
                return []
            payload = res.json() or {}
        except Exception:  # noqa: BLE001 - 响应解析失败按未找到处理
            return []
        finally:
            res.close()
        items = payload.get("Items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict) and item.get("Id")]

    @staticmethod
    def _delete_emby_item(host: str, api_key: str, item_id: str) -> bool:
        """调用 Emby 删除接口移除条目（同时移除对应媒体文件）。"""
        url = f"{host}/emby/Items/{item_id}"
        res = RequestUtils().delete_res(url, params={"api_key": api_key})
        ok = res is not None and res.status_code in (200, 204)
        if res is not None:
            res.close()
        if ok:
            return True
        res = RequestUtils().post_res(f"{url}/Delete", params={"api_key": api_key})
        ok = res is not None and res.status_code in (200, 204)
        if res is not None:
            res.close()
        return ok

    def _wait_item_removed(self, host: str, api_key: str, path: str) -> bool:
        """删除后复核该路径在 Emby 中是否已不存在。"""
        for index in range(4):
            if not self._find_emby_items(host, api_key, path):
                return True
            if index < 3:
                time.sleep(2)
        return False

    def _clean_local_artifacts(self, item_path: str) -> None:
        """清理 Emby 删除后仍残留在本地的 STRM 文件及空目录。"""
        path = str(item_path or "").strip()
        if not path.lower().endswith(".strm"):
            return
        if os.path.isfile(path):
            try:
                os.remove(path)
                logger.info(f"旧落点联动清理：已清理残留 STRM 文件 {path}")
            except OSError as err:
                logger.warning(f"旧落点联动清理：删除残留 STRM 文件失败 {path}：{err}")
        if not self._remove_empty_dirs():
            return
        target_prefixes = [
            _normalize_prefix(target) for _, target in self._mappings if target
        ]
        if not target_prefixes:
            return
        parent = os.path.dirname(path)
        while parent:
            inside = any(
                parent == prefix or parent.startswith(f"{prefix}/")
                for prefix in target_prefixes
            )
            if not inside or parent in target_prefixes:
                break
            try:
                if os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)
                    parent = os.path.dirname(parent)
                    continue
            except OSError:
                pass
            break

    # ------------------------------------------------------------------ #
    # Muvyo 整理记录联动
    # ------------------------------------------------------------------ #

    def _mv_enabled(self) -> bool:
        """是否开启 Muvyo 整理记录联动清理。"""
        return bool(self._config.get("mv_delete_records", True))

    def _mv_connection(self) -> Optional[Tuple[str, str]]:
        """读取插件配置或已配置的 Muvyo 服务器连接（地址与 API Key）。"""
        url = str(self._config.get("mv_url") or "").strip().rstrip("/")
        key = str(self._config.get("mv_api_key") or "").strip()
        if url and key:
            if not url.startswith(("http://", "https://")):
                url = f"http://{url}"
            return url, key
        try:
            configs = MediaServerHelper().get_configs(include_disabled=True) or {}
        except Exception as err:  # noqa: BLE001 - 读取失败按未配置处理
            logger.debug(f"旧落点联动清理：读取 Muvyo 连接失败：{err}")
            return None
        for _, conf in configs.items():
            if str(getattr(conf, "type", "")).lower() not in ("mediavault", "muvyo"):
                continue
            raw = getattr(conf, "config", {}) or {}
            host = _text(raw.get("host")).rstrip("/")
            api_key = _text(raw.get("apikey"))
            if host and api_key:
                if not host.startswith(("http://", "https://")):
                    host = f"http://{host}"
                return host, api_key
        return None

    def _find_mv_records(self, old_path: str, candidates: List[str]) -> List[Dict[str, Any]]:
        """按旧路径或 STRM 路径查询 Muvyo 中对应的整理记录。"""
        connection = self._mv_connection()
        if not connection:
            return []
        base, api_key = connection
        keyword = os.path.basename(old_path) or old_path
        res = RequestUtils().get_res(
            f"{base}/api/v1/monitor/events",
            params={"api_key": api_key, "page": 1, "page_size": 50, "keyword": keyword},
        )
        if res is None:
            return []
        try:
            if res.status_code != 200:
                return []
            payload = res.json() or {}
        except Exception:  # noqa: BLE001 - 响应解析失败按未找到处理
            return []
        finally:
            res.close()
        data = payload.get("data") if isinstance(payload, dict) else None
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        candidate_set = set(candidates or [])
        matched: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            file_path = _text(item.get("file_path"))
            strm_path = _text(item.get("strm_path"))
            if (
                file_path == old_path
                or strm_path == old_path
                or (strm_path and strm_path in candidate_set)
            ):
                matched.append(item)
        return matched

    def _preview_mv_records(self, old_path: str, candidates: List[str]) -> str:
        """演练模式下只读查询，提示将联动删除多少条 Muvyo 整理记录。"""
        if not self._mv_connection():
            return "未配置 Muvyo API，无法清理整理记录"
        matched = self._find_mv_records(old_path, candidates)
        if not matched:
            return "未找到对应 Muvyo 整理记录"
        return f"将同时删除 Muvyo 整理记录 {len(matched)} 条"

    def _delete_mv_records(self, old_path: str, candidates: List[str]) -> str:
        """调用 Muvyo API 删除对应的整理记录（只删记录，不动文件）。"""
        connection = self._mv_connection()
        if not connection:
            return "未配置 Muvyo API，未清理整理记录"
        base, api_key = connection
        matched = self._find_mv_records(old_path, candidates)
        if not matched:
            return "未找到对应 Muvyo 整理记录（可能已被联动清理）"
        deleted = 0
        for item in matched:
            event_id = item.get("id")
            res = RequestUtils().delete_res(
                f"{base}/api/v1/monitor/events/{event_id}",
                params={"api_key": api_key, "cascade": "false"},
            )
            ok = False
            if res is not None:
                try:
                    payload = res.json() or {}
                    detail = payload.get("data") if isinstance(payload, dict) else None
                    ok = bool(payload.get("success")) and int(
                        (detail or {}).get("deleted") or 0
                    ) > 0
                except Exception:  # noqa: BLE001
                    ok = False
                finally:
                    res.close()
            if ok:
                deleted += 1
            else:
                logger.warning(f"旧落点联动清理：删除 Muvyo 整理记录失败 id={event_id}")
        if deleted:
            return f"已删除 Muvyo 整理记录 {deleted} 条"
        return "Muvyo 整理记录删除失败"

    # ------------------------------------------------------------------ #
    # 记录与通知
    # ------------------------------------------------------------------ #

    def _add_record(
        self,
        old_path: str,
        info: Dict[str, Any],
        *,
        status: str,
        emby_path: str = "",
        item_id: str = "",
        item_name: str = "",
        message: str = "",
    ) -> None:
        """写入一条清理记录并按需发送通知。"""
        record = {
            "time": _now(),
            "old_path": old_path,
            "new_dests": list(info.get("dests") or []),
            "title": info.get("title") or "",
            "year": info.get("year") or "",
            "media_source": info.get("media_source") or "",
            "media_id": info.get("media_id") or "",
            "src": info.get("src") or "",
            "emby_path": emby_path,
            "item_id": item_id,
            "item_name": item_name,
            "status": status,
            "message": message,
        }
        with self._lock:
            records = self.get_data(RECORDS_KEY) or []
            if not isinstance(records, list):
                records = []
            records.append(record)
            if len(records) > MAX_RECORDS:
                records = records[-MAX_RECORDS:]
            self.save_data(RECORDS_KEY, records)
        self._notify(record)

    def _notify(self, record: Dict[str, Any]) -> None:
        """按配置推送清理结果通知，并接入宿主插件通知模板。"""
        if not self._notify_enabled():
            return
        status = str(record.get("status") or "")
        notice_type = RESULT_NOTICE_TYPES.get(status, NOTICE_NOT_FOUND)
        try:
            self.post_message(
                mtype=MessageType.Plugin,
                title=self.plugin_name,
                text=_notice_text(record),
                notice_type=notice_type,
                template_vars=_notice_variables(record),
            )
        except Exception as err:  # noqa: BLE001 - 通知失败不影响清理结果
            logger.warning(f"旧落点联动清理：发送通知失败：{err}")
