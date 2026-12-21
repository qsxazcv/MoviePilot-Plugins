# -*- coding: utf-8 -*-
"""微云 Cookie 助手 MoviePilot V2 本地插件。

通过 Playwright 启动后端 Chromium 打开微云登录页，用户选择 QQ / 微信扫码登录后，
插件截图二维码、等待扫码后的自动跳转，并提取 weiyun.com / qq.com 相关 Cookie。
"""

from __future__ import annotations

import base64
import os
import secrets
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.request import Request, urlopen

from apscheduler.triggers.cron import CronTrigger
from fastapi import Body, Response

from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.notification import PluginNotificationSample, PluginNotificationType
from app.plugins import _PluginBase
from app.schemas.types import EventType, NotificationType

try:
    from .browser import browser_args, playwright_launch_kwargs, prepare_cloakbrowser_env
    from .cookie_utils import cookie_names, cookies_to_header, filter_relevant_cookies, looks_logged_in
    from .image_utils import crop_qrcode_png, decode_data_image
    from .openlist import OpenListClient, set_cookie_field
except ImportError:  # pragma: no cover - 兼容直接从插件目录加载
    from browser import browser_args, playwright_launch_kwargs, prepare_cloakbrowser_env
    from cookie_utils import cookie_names, cookies_to_header, filter_relevant_cookies, looks_logged_in
    from image_utils import crop_qrcode_png, decode_data_image
    from openlist import OpenListClient, set_cookie_field

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover
    sync_playwright = None

try:
    from cloakbrowser import launch_context as cloak_launch_context
except Exception:  # pragma: no cover
    cloak_launch_context = None


_NOTICE_SPECS: List[Tuple[str, str, str, str, str, Dict[str, Any]]] = [
    (
        "login_qrcode",
        "扫码登录二维码",
        "生成微云登录二维码并推送扫码提醒时发送（文字卡片走模板，二维码原图单独上传）",
        "微云扫码登录",
        "请使用QQ扫描下方二维码完成登录。登录成功后插件会自动保存 Cookie，并按配置同步到 OpenList。",
        {
            "source": "command",
            "login_type": "qq",
            "login_type_name": "QQ扫码登录",
            "image_url": "",
        },
    ),
    (
        "login_busy",
        "登录任务进行中",
        "远程命令触发登录时已有扫码任务在运行的提示",
        "微云登录任务正在运行",
        "已有微云扫码登录任务在运行，请稍后等待二维码或登录结果。",
        {"source": "command"},
    ),
    (
        "login_summary",
        "扫码登录结果",
        "扫码登录成功并提取 Cookie 后发送的合并摘要（含 OpenList 同步状态）",
        "微云 Cookie 已更新",
        "已通过QQ扫码完成登录，提取并保存微云 Cookie，共 12 项。\n已同步 OpenList 存储 12345",
        {
            "login_type": "qq",
            "login_type_name": "QQ扫码登录",
            "cookie_count": 12,
            "openlist_state": "ok",
            "openlist_detail": "已同步 OpenList 存储 12345",
        },
    ),
    (
        "login_failed",
        "登录或提取失败",
        "扫码等待超时、页面流程异常或未提取到 Cookie 时发送",
        "微云 Cookie 提取失败",
        "QQ扫码登录流程失败：等待扫码登录超时，未检测到有效微云登录 Cookie",
        {
            "source": "command",
            "login_type": "qq",
            "login_type_name": "QQ扫码登录",
            "error": "等待扫码登录超时，未检测到有效微云登录 Cookie",
        },
    ),
    (
        "cookie_check",
        "Cookie 检测结果",
        "远程 /weiyun_check 命令返回检测结果时发送",
        "微云 Cookie 有效",
        "Cookie 有效，微云页面响应正常（HTTP 200）",
        {
            "valid": True,
            "status": "valid",
            "detail": "Cookie 有效，微云页面响应正常（HTTP 200）",
        },
    ),
    (
        "cookie_status",
        "运行状态查询",
        "远程 /weiyun_status 命令返回当前运行状态时发送",
        "微云 Cookie 状态",
        "运行状态：空闲\n登录方式：QQ\nCookie 状态：已保存\nCookie 数量：12\n"
        "上次登录：2026-12-21 10:00:00\n上次检测：2026-12-21 10:05:00\n"
        "检测结果：Cookie 有效\nOpenList 同步：未执行",
        {
            "running": False,
            "login_type": "qq",
            "login_type_name": "QQ",
            "has_cookie": True,
            "cookie_count": 12,
            "last_run": "2026-12-21 10:00:00",
            "last_check": "2026-12-21 10:05:00",
            "last_check_status": "Cookie 有效",
            "openlist_sync_status": "未执行",
        },
    ),
    (
        "cookie_invalid",
        "Cookie 失效提醒",
        "定时检测发现微云 Cookie 失效或被拦截时发送（同一次失效只提醒一次）",
        "微云 Cookie 已失效",
        "检测到微云 Cookie 可能已失效。你可以在机器人里发送 /weiyun_login 重新扫码登录。\n"
        "原因：微云页面提示需要重新登录",
        {"reason": "微云页面提示需要重新登录"},
    ),
    (
        "openlist_sync_success",
        "OpenList 同步成功",
        "未合并进登录摘要的 OpenList 同步成功时发送",
        "微云 Cookie 已同步到 OpenList",
        "已将最新微云 Cookie 写入 OpenList 存储 12345。",
        {"storage_id": "12345", "source": "manual"},
    ),
    (
        "openlist_sync_failed",
        "OpenList 同步失败",
        "同步 OpenList 存储抛出异常时单独发送的告警",
        "微云 Cookie 同步 OpenList 失败",
        "同步到 OpenList 存储 12345 失败：连接超时",
        {"storage_id": "12345", "source": "login_success", "error": "连接超时"},
    ),
]


def _build_notification_types() -> List[PluginNotificationType]:
    """声明微云 Cookie 助手全部通知类型与固定预览样本（纯静态，不访问配置或外部服务）。"""
    return [
        PluginNotificationType(
            type=notice_type,
            name=name,
            description=description,
            sample=PluginNotificationSample(
                title=sample_title,
                text=sample_text,
                variables=dict(variables),
            ),
        )
        for notice_type, name, description, sample_title, sample_text, variables in _NOTICE_SPECS
    ]


class weiyuncookie(_PluginBase):
    """微云 Cookie 助手，负责扫码登录、Cookie 检测和 OpenList 同步。"""
    plugin_name = "微云Cookie助手"
    plugin_desc = "扫码登录 QQ/微信微云，一键提取 Cookie，支持有效性检测、隐藏展示和同步到 OpenList。"
    plugin_icon = "https://raw.githubusercontent.com/qsxazcv/MoviePilot-Plugins/main/icons/weiyuncookie.png"
    plugin_version = "1.2.12"
    plugin_author = "qsxazcv"
    author_url = "https://github.com/qsxazcv/MoviePilot-Plugins"
    plugin_config_prefix = "weiyuncookie_"
    plugin_order = 88
    auth_level = 1

    _enabled: bool = False
    _onlyonce: bool = False
    _headless: bool = True
    _login_type: str = "qq"
    _login_url: str = "https://www.weiyun.com/"
    _timeout_seconds: int = 180
    _include_qq_domain: bool = True
    _browser_mode: str = "cloakbrowser"
    _notify_enabled: bool = True
    _notify_login_result: bool = True
    _notify_openlist_result: bool = True
    _qrcode_public_base_url: str = ""
    _check_enabled: bool = False
    _check_notify: bool = True
    _check_onlyonce: bool = False
    _check_cron: str = "0 */6 * * *"
    _last_status: str = "未运行"
    _last_run: str = ""
    _last_cookie_count: int = 0
    _last_check: str = ""
    _last_check_status: str = "未检测"
    _openlist_enabled: bool = False
    _openlist_auto_sync: bool = False
    _openlist_sync_after_relogin: bool = True
    _openlist_sync_onlyonce: bool = False
    _openlist_url: str = "http://192.168.5.100:5244"
    _openlist_token: str = ""
    _openlist_storage_id: int = 2
    _last_openlist_sync: str = ""
    _last_openlist_sync_status: str = "未同步"
    _login_running: bool = False
    _login_thread: Optional[threading.Thread] = None
    _login_lock: Optional[threading.Lock] = None
    _stop_event: Optional[threading.Event] = None
    _cookie_reveal_lock: Optional[threading.Lock] = None
    _cookie_reveal_tokens: Dict[str, Tuple[float, str]] = {}
    _openlist_sync_lock: Optional[threading.Lock] = None
    _browser_context = None
    _browser = None
    _playwright = None

    def init_plugin(self, config: dict = None):
        """读取配置并初始化登录、检测和同步任务。"""
        self.stop_service()
        config = config or {}
        if self._login_lock is None:
            self._login_lock = threading.Lock()
        self._enabled = bool(config.get("enabled", False))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._headless = bool(config.get("headless", True))
        self._login_type = self.__normalize_login_type(config.get("login_type"))
        self._login_url = str(config.get("login_url") or "https://www.weiyun.com/").strip()
        self._timeout_seconds = self.__to_int(config.get("timeout_seconds"), 180, 30, 600)
        self._include_qq_domain = bool(config.get("include_qq_domain", True))
        self._browser_mode = self.__normalize_browser_mode(config.get("browser_mode"))
        self._notify_enabled = bool(config.get("notify_enabled", True))
        self._notify_login_result = bool(config.get("notify_login_result", True))
        self._notify_openlist_result = bool(config.get("notify_openlist_result", True))
        self._qrcode_public_base_url = str(config.get("qrcode_public_base_url") or "").strip().rstrip("/")
        self._check_enabled = bool(config.get("check_enabled", False))
        self._check_notify = bool(config.get("check_notify", True))
        self._check_onlyonce = bool(config.get("check_onlyonce", False))
        self._check_cron = str(config.get("check_cron") or "0 */6 * * *").strip()
        self._last_status = config.get("last_status") or self._last_status
        self._last_run = config.get("last_run") or self._last_run
        self._last_cookie_count = self.__to_int(config.get("last_cookie_count"), self._last_cookie_count, 0, 999)
        self._last_check = config.get("last_check") or self._last_check
        self._last_check_status = config.get("last_check_status") or self._last_check_status
        self._openlist_enabled = bool(config.get("openlist_enabled", False))
        self._openlist_auto_sync = bool(config.get("openlist_auto_sync", False))
        self._openlist_sync_after_relogin = bool(config.get("openlist_sync_after_relogin", True))
        self._openlist_sync_onlyonce = bool(config.get("openlist_sync_onlyonce", False))
        self._openlist_url = str(config.get("openlist_url") or "http://192.168.5.100:5244").strip().rstrip("/")
        self._openlist_token = str(config.get("openlist_token") or "").strip()
        self._openlist_storage_id = self.__to_int(config.get("openlist_storage_id"), 2, 1, 999999)
        self._last_openlist_sync = config.get("last_openlist_sync") or self._last_openlist_sync
        self._last_openlist_sync_status = config.get("last_openlist_sync_status") or self._last_openlist_sync_status
        logger.info(
            "微云 Cookie 助手初始化：enabled=%s, onlyonce=%s, login_type=%s, browser_mode=%s, headless=%s, timeout=%s, notify_enabled=%s, check_enabled=%s, check_cron=%s, openlist_enabled=%s, openlist_auto_sync=%s",
            self._enabled,
            self._onlyonce,
            self._login_type,
            self._browser_mode,
            self._headless,
            self._timeout_seconds,
            self._notify_enabled,
            self._check_enabled,
            self._check_cron,
            self._openlist_enabled,
            self._openlist_auto_sync,
        )
        if self._onlyonce:
            self._onlyonce = False
            self.__update_config()
            self.__start_login_thread(source="onlyonce")
        if self._check_onlyonce:
            self._check_onlyonce = False
            self.__update_config()
            threading.Thread(target=self.check_cookie_validity, name="WeiyunCookieCheckOnce", daemon=True).start()
        if self._openlist_sync_onlyonce:
            self._openlist_sync_onlyonce = False
            self.__update_config()
            threading.Thread(target=self.sync_cookie_to_openlist, name="WeiyunCookieOpenListSyncOnce", daemon=True).start()

    def get_state(self) -> bool:
        """返回插件当前是否启用。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回微云 Cookie 助手支持的远程命令。"""
        return [
            {
                "cmd": "/weiyun_login",
                "event": EventType.PluginAction,
                "desc": "微云扫码登录并推送二维码",
                "category": "微云",
                "data": {"action": "weiyun_login"},
            },
            {
                "cmd": "/weiyun_status",
                "event": EventType.PluginAction,
                "desc": "查询微云 Cookie 状态",
                "category": "微云",
                "data": {"action": "weiyun_status"},
            },
            {
                "cmd": "/weiyun_check",
                "event": EventType.PluginAction,
                "desc": "立即检测微云 Cookie 有效性",
                "category": "微云",
                "data": {"action": "weiyun_check"},
            },
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """返回微云 Cookie 有效性检测服务定义。"""
        if self._enabled and self._check_enabled and self._check_cron:
            try:
                return [{
                    "id": "weiyuncookie_check",
                    "name": "微云 Cookie 有效性检测",
                    "trigger": CronTrigger.from_crontab(self._check_cron, timezone=settings.TZ),
                    "func": self.check_cookie_validity,
                    "kwargs": {},
                }]
            except Exception as err:
                logger.error("微云 Cookie 助手检测 Cron 配置错误：%s", err)
                self._last_check_status = f"检测 Cron 配置错误：{err}"
                self.__update_config()
        return []

    def get_notification_types(self) -> List[PluginNotificationType]:
        """返回本插件声明的通知类型与预览样本，供宿主通知模板设置页使用。"""
        return _build_notification_types()

    def get_api(self) -> List[Dict[str, Any]]:
        """返回微云 Cookie 助手的 API 路由定义。"""
        return [
            {
                "path": "/start_login",
                "endpoint": self.__api_start_login,
                "methods": ["POST", "GET"],
                "auth": "bear",
                "summary": "启动微云扫码登录并提取 Cookie",
            },
            {
                "path": "/status",
                "endpoint": self.__api_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询微云 Cookie 助手状态",
            },
            {
                "path": "/cookie",
                "endpoint": self.__api_cookie,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "读取已保存的微云 Cookie",
            },
            {
                "path": "/request_cookie_reveal",
                "endpoint": self.__api_request_cookie_reveal,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "申请一次性 Cookie 读取授权",
            },
            {
                "path": "/reveal_cookie",
                "endpoint": self.__api_reveal_cookie,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "短时一次性读取已保存的微云 Cookie",
            },
            {
                "path": "/clear_cookie",
                "endpoint": self.__api_clear_cookie,
                "methods": ["POST", "GET"],
                "auth": "bear",
                "summary": "清除已保存的微云 Cookie",
            },
            {
                "path": "/check_cookie",
                "endpoint": self.__api_check_cookie,
                "methods": ["POST", "GET"],
                "auth": "bear",
                "summary": "立即检测微云 Cookie 是否有效",
            },
            {
                "path": "/sync_openlist",
                "endpoint": self.__api_sync_openlist,
                "methods": ["POST", "GET"],
                "auth": "bear",
                "summary": "将微云 Cookie 同步到 OpenList 腾讯微云存储",
            },
            {
                "path": "/qrcode_image",
                "endpoint": self.__api_qrcode_image,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "返回最近一次微云登录二维码图片",
            },
        ]


    def get_render_mode(self) -> Tuple[str, str]:
        """使用 Vue 联邦组件渲染配置页与详情页。"""
        return "vue", "dist/assets"

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """Vue 模式下配置页由联邦 Config 组件渲染；这里仅返回默认模型。"""
        return None, self.__build_form_model()

    def __build_form_model(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "onlyonce": False,
            "headless": self._headless,
            "login_type": self._login_type,
            "login_url": self._login_url,
            "browser_mode": self._browser_mode,
            "timeout_seconds": self._timeout_seconds,
            "include_qq_domain": self._include_qq_domain,
            "notify_enabled": self._notify_enabled,
            "notify_login_result": self._notify_login_result,
            "notify_openlist_result": self._notify_openlist_result,
            "qrcode_public_base_url": self._qrcode_public_base_url,
            "check_enabled": self._check_enabled,
            "check_notify": self._check_notify,
            "check_onlyonce": False,
            "check_cron": self._check_cron,
            "last_status": self._last_status,
            "last_run": self._last_run,
            "last_cookie_count": self._last_cookie_count,
            "last_check": self._last_check,
            "last_check_status": self._last_check_status,
            "openlist_enabled": self._openlist_enabled,
            "openlist_auto_sync": self._openlist_auto_sync,
            "openlist_sync_after_relogin": self._openlist_sync_after_relogin,
            "openlist_sync_onlyonce": False,
            "openlist_url": self._openlist_url,
            "openlist_token": self._openlist_token,
            "openlist_storage_id": self._openlist_storage_id,
            "last_openlist_sync": self._last_openlist_sync,
            "last_openlist_sync_status": self._last_openlist_sync_status,
        }

    def get_page(self) -> Optional[List[dict]]:
        """Vue 模式下详情页由联邦 Page 组件渲染。"""
        return None

    def __api_qrcode_image(self):
        qrcode = self.get_data("qrcode") or ""
        data, media_type = decode_data_image(qrcode)
        if not data:
            return Response(
                content=b"qrcode not ready",
                media_type="text/plain",
                status_code=404,
                headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
            )
        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )

    @eventmanager.register(EventType.PluginAction)
    def plugin_action(self, event: Event):
        """处理微云登录、状态查询和 Cookie 检测远程命令。"""
        if not self._enabled:
            return
        event_data = event.event_data if event else None
        if not event_data:
            return
        action = event_data.get("action")
        if action == "weiyun_login":
            logger.info("微云 Cookie 助手收到远程命令：/weiyun_login")
            started = self.__start_login_thread(source="command")
            if started:
                # 不再单独推送「已启动」：同一次扫码里二维码消息必然紧随其后，
                # 这条通知只会多占一条消息位（见 __notify_qrcode）。
                logger.info("微云 Cookie 助手登录任务已启动，跳过单独通知，等待二维码推送")
            else:
                self.__post_mp_notification(
                    title="微云登录任务正在运行",
                    text="已有微云扫码登录任务在运行，请稍后等待二维码或登录结果。",
                    enabled=self._notify_login_result,
                    notice_type="login_busy",
                    template_vars={"source": "command"},
                )
        elif action == "weiyun_status":
            logger.info("微云 Cookie 助手收到远程命令：/weiyun_status")
            cookie = self.get_data("cookie") or ""
            status_lines = [
                f"运行状态：{'运行中' if self._login_running else '空闲'}",
                f"登录方式：{'QQ' if self._login_type == 'qq' else '微信'}",
                f"Cookie 状态：{'已保存' if cookie else '未保存'}",
                f"Cookie 数量：{self._last_cookie_count}",
                f"上次登录：{self._last_run or '从未'}",
                f"上次检测：{self._last_check or '从未'}",
                f"检测结果：{self._last_check_status}",
                f"OpenList 同步：{self._last_openlist_sync_status}",
            ]
            self.__post_mp_notification(
                title="微云 Cookie 状态",
                text="\n".join(status_lines),
                enabled=True,
                notice_type="cookie_status",
                template_vars={
                    "running": bool(self._login_running),
                    "login_type": str(self._login_type or ""),
                    "login_type_name": "微信" if self._login_type == "wechat" else "QQ",
                    "has_cookie": bool(cookie),
                    "cookie_count": int(self._last_cookie_count or 0),
                    "last_run": str(self._last_run or ""),
                    "last_check": str(self._last_check or ""),
                    "last_check_status": str(self._last_check_status or ""),
                    "openlist_sync_status": str(self._last_openlist_sync_status or ""),
                },
            )
        elif action == "weiyun_check":
            logger.info("微云 Cookie 助手收到远程命令：/weiyun_check")
            result = self.check_cookie_validity(source="command")
            valid = result.get("valid", False)
            message = result.get("message", "未知结果")
            self.__post_mp_notification(
                title=f"微云 Cookie {'有效' if valid else '失效'}",
                text=message,
                enabled=True,
                notice_type="cookie_check",
                template_vars={
                    "valid": bool(valid),
                    "status": str(result.get("status") or ""),
                    "detail": str(message),
                },
            )

    def __api_start_login(self) -> Dict[str, Any]:
        logger.info("微云 Cookie 助手收到立即运行请求：login_type=%s", self._login_type)
        started = self.__start_login_thread(source="api")
        if not started:
            return {"success": False, "message": "扫码登录任务正在运行，请稍后刷新状态"}
        return {"success": True, "message": "已启动微云扫码登录，请刷新插件详情页查看二维码"}

    def __api_status(self) -> Dict[str, Any]:
        cookie = self.get_data("cookie") or ""
        qrcode = self.get_data("qrcode") or ""
        browser_mode = self._browser_mode or "cloakbrowser"
        return {
            "success": True,
            "enabled": self._enabled,
            "running": self._login_running,
            "login_type": self._login_type,
            "login_type_title": self.__login_type_title(),
            "browser_mode": browser_mode,
            "browser_mode_title": "CloakBrowser",
            "last_status": self._last_status,
            "last_run": self._last_run,
            "cookie_count": self._last_cookie_count,
            "has_cookie": bool(cookie),
            "cookie_length": len(cookie),
            "has_qrcode": bool(qrcode),
            "qrcode": qrcode,
            "last_check": self._last_check,
            "last_check_status": self._last_check_status,
            "check_cron": self._check_cron,
            "last_openlist_sync": self._last_openlist_sync,
            "last_openlist_sync_status": self._last_openlist_sync_status,
        }

    def __api_cookie(self) -> Dict[str, Any]:
        """返回脱敏后的 Cookie 状态，不通过普通接口暴露 Cookie 原文。"""
        cookie = self.get_data("cookie") or ""
        names = cookie_names(cookie)
        masked = "; ".join(f"{name}=***" for name in sorted(names))
        return {
            "success": True,
            "has_cookie": bool(cookie),
            "cookie_names": sorted(names),
            "masked_cookie": masked,
            "cookie_length": len(cookie),
        }

    def __api_request_cookie_reveal(self) -> Dict[str, Any]:
        """创建有效期三十秒且只能消费一次的 Cookie 读取授权。"""
        if not self.get_data("cookie"):
            return {"success": False, "message": "当前没有已保存的 Cookie", "data": None}
        if self._cookie_reveal_lock is None:
            self._cookie_reveal_lock = threading.Lock()
        token = secrets.token_urlsafe(32)
        with self._cookie_reveal_lock:
            now = time.monotonic()
            self._cookie_reveal_tokens = {
                key: item for key, item in self._cookie_reveal_tokens.items() if item[0] > now
            }
            self._cookie_reveal_tokens[token] = (now + 30, self.get_data("cookie") or "")
        return {"success": True, "message": "授权已创建，仅三十秒内可使用一次", "data": {"reveal_token": token, "expires_in": 30}}

    def __api_reveal_cookie(self, payload: Any = Body(default=None)) -> Dict[str, Any]:
        """校验短时一次性令牌并返回 Cookie 原文。"""
        if isinstance(payload, dict):
            reveal_token = str(payload.get("reveal_token") or "")
        else:
            reveal_token = str(payload or "")
        now = time.monotonic()
        with self._cookie_reveal_lock or threading.Lock():
            expires, cookie = self._cookie_reveal_tokens.pop(str(reveal_token or ""), (0, ""))
        if not expires or expires < now:
            return {"success": False, "message": "读取授权已失效，请重新申请", "data": None}
        if not cookie:
            return {"success": False, "message": "当前没有已保存的 Cookie", "data": None}
        return {"success": True, "message": "", "data": {"cookie": cookie, "expires_in": 0}}

    def __api_clear_cookie(self) -> Dict[str, Any]:
        """清除已保存的 Cookie 和相关登录状态。"""
        logger.info("微云 Cookie 助手收到清除 Cookie 请求")
        self.del_data("cookie")
        self.del_data("cookies_json")
        self.del_data("qrcode")
        self.del_data("cookie_invalid_notified")
        self.del_data("openlist_sync_after_relogin_pending")
        self._last_cookie_count = 0
        self._last_check_status = "未检测"
        self._last_status = "已清除 Cookie"
        self._last_run = self.__now()
        self.__update_config()
        logger.info("微云 Cookie 助手已清除 Cookie 数据")
        return {"success": True, "message": "已清除微云 Cookie"}

    def __api_check_cookie(self) -> Dict[str, Any]:
        logger.info("微云 Cookie 助手收到立即检测请求")
        result = self.check_cookie_validity(source="api")
        return {"success": True, **result}

    def __api_sync_openlist(self) -> Dict[str, Any]:
        logger.info("微云 Cookie 助手收到 OpenList 同步请求")
        result = self.sync_cookie_to_openlist(source="api")
        return {"success": result.get("success", False), **result}

    def sync_cookie_to_openlist(self, source: str = "manual", notify_merged: bool = True) -> Dict[str, Any]:
        """
        将插件保存的完整 Cookie 写入 OpenList 指定存储。

        :param source: 触发来源，仅用于日志区分（manual / login_success / relogin_success）
        :param notify_merged: 为 False 时不单独推送同步结果，由调用方合并进一条摘要通知；
            失败时仍会推送，避免同步异常被静默吞掉
        """
        if self._openlist_sync_lock is None:
            self._openlist_sync_lock = threading.Lock()
        with self._openlist_sync_lock:
            return self.__sync_cookie_to_openlist_locked(source, notify_merged)

    def __sync_cookie_to_openlist_locked(self, source: str, notify_merged: bool = True) -> Dict[str, Any]:
        """在 OpenList 同步锁内执行完整的读取、修改和写回流程。"""
        self._last_openlist_sync = self.__now()
        cookie = self.get_data("cookie") or ""
        if not self._openlist_enabled:
            self._last_openlist_sync_status = "未启用 OpenList 同步"
            self.__update_config()
            return {"success": False, "message": self._last_openlist_sync_status}
        if not cookie:
            self._last_openlist_sync_status = "未保存 Cookie，无法同步"
            self.__update_config()
            return {"success": False, "message": self._last_openlist_sync_status}
        if not self._openlist_url:
            self._last_openlist_sync_status = "未配置 OpenList 地址"
            self.__update_config()
            return {"success": False, "message": self._last_openlist_sync_status}
        if not self._openlist_token:
            self._last_openlist_sync_status = "未配置 OpenList Token"
            self.__update_config()
            return {"success": False, "message": self._last_openlist_sync_status}
        try:
            client = OpenListClient(self._openlist_url, self._openlist_token)
            storage = client.get_storage(self._openlist_storage_id)
            updated = set_cookie_field(storage, cookie)
            client.update_storage(updated, self._openlist_storage_id)
            self._last_openlist_sync_status = f"同步成功：已更新 OpenList 存储 {self._openlist_storage_id} 的 Cookie"
            logger.info("微云 Cookie 助手 OpenList 同步成功：source=%s, storage_id=%s", source, self._openlist_storage_id)
            if notify_merged:
                self.__post_mp_notification(
                    title="微云 Cookie 已同步到 OpenList",
                    text=f"已将最新微云 Cookie 写入 OpenList 存储 {self._openlist_storage_id}。",
                    enabled=self._notify_openlist_result,
                    notice_type="openlist_sync_success",
                    template_vars={
                        "storage_id": str(self._openlist_storage_id or ""),
                        "source": str(source or ""),
                    },
                )
            else:
                logger.info("微云 Cookie 助手 OpenList 同步结果已合并进登录摘要通知，跳过单独推送")
            self.__update_config()
            return {"success": True, "message": self._last_openlist_sync_status}
        except Exception as err:
            self._last_openlist_sync_status = f"同步失败：{err}"
            logger.error("微云 Cookie 助手 OpenList 同步失败：%s\n%s", err, traceback.format_exc())
            # 失败始终单独推送：合并模式只合并成功结果，不能让异常被摘要吞掉。
            self.__post_mp_notification(
                title="微云 Cookie 同步 OpenList 失败",
                text=f"同步到 OpenList 存储 {self._openlist_storage_id} 失败：{err}",
                enabled=self._notify_openlist_result,
                notice_type="openlist_sync_failed",
                template_vars={
                    "storage_id": str(self._openlist_storage_id or ""),
                    "source": str(source or ""),
                    "error": str(err),
                },
            )
            self.__update_config()
            return {"success": False, "message": self._last_openlist_sync_status}

    def check_cookie_validity(self, source: str = "scheduler") -> Dict[str, Any]:
        """检测 Cookie 并返回稳定状态分类，同时兼容旧 valid/message 字段。"""
        cookie = self.get_data("cookie") or ""
        self._last_check = self.__now()
        if not cookie:
            status, message = "missing", "未保存 Cookie，请先扫码登录"
        else:
            try:
                status, message = self.__probe_cookie(cookie)
            except TimeoutError:
                status, message = "network_error", "检测微云 Cookie 超时，请稍后重试"
            except OSError:
                status, message = "network_error", "检测微云 Cookie 网络连接失败，请稍后重试"
            except Exception as err:
                logger.error("微云 Cookie 助手检测失败：%s", err, exc_info=True)
                status, message = "unknown", "检测微云 Cookie 时发生未知错误，请稍后重试"
        valid = status == "valid"
        self._last_check_status = message
        if valid:
            self.del_data("cookie_invalid_notified")
        elif status in {"invalid", "blocked"}:
            self._last_status = "Cookie 已失效，请重新登录"
            self.__notify_cookie_invalid(message)
        self.__update_config()
        return {"valid": valid, "status": status, "message": message}

    def __probe_cookie(self, cookie: str) -> Tuple[str, str]:
        """按登录证据区分有效、失效、拦截与无法确定的响应。"""
        names = cookie_names(cookie)
        if not names.intersection({"TOK", "wyctoken", "p_skey", "pt4_token", "skey", "uin", "uid", "weiyun_wx_access_token"}):
            return "invalid", "Cookie 缺少微云登录关键字段"
        request = Request(
            "https://www.weiyun.com/disk",
            headers={
                "Cookie": cookie,
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.1",
            },
        )
        with urlopen(request, timeout=20) as response:
            status = getattr(response, "status", 200)
            final_url = response.geturl() or ""
            body = response.read(512 * 1024).decode("utf-8", errors="ignore")
        low_url = final_url.lower()
        low_body = body.lower()
        if status in {401, 403}:
            return "blocked", f"微云返回未授权状态：HTTP {status}"
        if "ptlogin" in low_url or "login" in low_url and "weiyun.com/disk" not in low_url:
            return "invalid", f"访问微云时被跳转到登录页：{final_url}"
        invalid_markers = ["请登录", "登录微云", "扫码登录", "账号密码登录", "login_frame", "ptlogin"]
        if any(marker.lower() in low_body for marker in invalid_markers) and not ({"TOK", "wyctoken", "uid"}.intersection(names)):
            return "invalid", "微云页面提示需要重新登录"
        return "valid", f"Cookie 有效，微云页面响应正常（HTTP {status}）"

    def __login_summary_title(self, openlist_state: Optional[str]) -> str:
        """
        生成登录结果的合并通知标题。

        :param openlist_state: ok 表示已同步、failed 表示同步未完成、pending 表示按配置未同步、None 表示未启用同步
        :return: 一条能直接看出结果的标题
        """
        if openlist_state == "failed":
            return "微云 Cookie 已更新（OpenList 同步失败）"
        return "微云 Cookie 已更新"

    def __login_summary_text(self, cookie_count: int, openlist_detail: Optional[str]) -> str:
        """
        生成登录结果的合并通知正文：Cookie 数量与 OpenList 同步状态放在同一条里。

        :param cookie_count: 本次提取到的 Cookie 条数
        :param openlist_detail: OpenList 同步状态描述；None 表示未启用同步
        :return: 正文文本
        """
        lines = [f"已通过{self.__login_type_short()}扫码完成登录，提取并保存微云 Cookie，共 {cookie_count} 项。"]
        if openlist_detail:
            lines.append(openlist_detail)
        return "\n".join(lines)

    def __post_mp_notification(
            self,
            title: str,
            text: str,
            enabled: bool = True,
            image: Optional[str] = None,
            link: Optional[str] = None,
            file_path: Optional[str] = None,
            notice_type: Optional[str] = None,
            template_vars: Optional[Dict[str, Any]] = None) -> None:
        if not self._notify_enabled or not enabled:
            return
        try:
            self.post_message(
                mtype=NotificationType.Plugin,
                title=title,
                text=text,
                image=image,
                link=link,
                file_path=file_path,
                notice_type=notice_type,
                template_vars=template_vars,
            )
            logger.info("微云 Cookie 助手已发送 MP 通知：%s", title)
        except Exception as err:
            logger.error("微云 Cookie 助手发送 MP 通知失败：%s", err, exc_info=True)

    def __notify_qrcode(self, qrcode: str, login_type: str, source: str) -> None:
        if source not in {"command", "api", "onlyonce"}:
            return
        image_url = self.__qrcode_image_url(public=bool(self._qrcode_public_base_url))
        # 正文不拼二维码地址：link 字段会让各渠道自己追加（微信「点击查看」、Telegram 富文本「查看详情」），
        # 正文再写一遍会显示两个链接。
        text = f"请使用{self.__login_type_short(login_type)}扫描下方二维码完成登录。登录成功后插件会自动保存 Cookie，并按配置同步到 OpenList。"
        # 带附件的消息（file_path / native_image）不会被宿主插件通知模板渲染，
        # 所以文字提醒单独一条走模板（富文本卡片），二维码原图再单独上传一条。
        self.__post_mp_notification(
            title="微云扫码登录",
            text=text,
            enabled=self._notify_login_result,
            link=image_url or None,
            notice_type="login_qrcode",
            template_vars={
                "source": str(source or ""),
                "login_type": str(login_type or ""),
                "login_type_name": self.__login_type_title(login_type),
                # 富文本里的 <img> 只会由渠道服务器去拉，内网二维码地址拉不到，
                # 所以不把地址交给模板，二维码改由 __post_qrcode_image 上传原图。
                "image_url": "",
            },
        )
        qrcode_file = self.__save_qrcode_tempfile(qrcode)
        self.__post_qrcode_image(qrcode_file, image_url)

    def __post_qrcode_image(
            self,
            qrcode_file: Optional[str],
            image_url: Optional[str]) -> None:
        """单独发送扫码二维码原图，不带标题/文字（说明已在文字卡片里），不走通知模板。"""
        if not self._notify_enabled or not self._notify_login_result:
            return
        image = qrcode_file or image_url or ""
        if not image:
            return
        try:
            # 不传 title/text：微信等渠道会先把说明文字单独发一条，造成重复气泡
            # （且「微信扫码登录」+「扫码登录」会拼出重复词），这里只发纯图片。
            self.post_message(
                mtype=NotificationType.Plugin,
                image=image,
                native_image=bool(qrcode_file),
            )
            logger.info("微云 Cookie 助手已发送二维码图片")
        except Exception as err:
            logger.error("微云 Cookie 助手发送二维码图片失败：%s", err, exc_info=True)

    def __save_qrcode_tempfile(self, qrcode: str) -> Optional[str]:
        """将 base64 二维码保存为临时 PNG 文件，返回文件路径。"""
        if not qrcode:
            return None
        try:
            data, _ = decode_data_image(qrcode)
            if not data:
                return None
            data_path = self.get_data_path()
            if data_path:
                temp_dir = Path(data_path) / "qrcache"
                temp_dir.mkdir(parents=True, exist_ok=True)
                temp_file = temp_dir / "qrcode.png"
                temp_file.write_bytes(data)
                logger.info("微云 Cookie 助手已保存二维码临时文件：%s", temp_file)
                return str(temp_file)
        except Exception as err:
            logger.error("微云 Cookie 助手保存二维码临时文件失败：%s", err)
        return None

    def __qrcode_image_url(self, public: bool = False) -> str:
        try:
            path = f"/api/v1/plugin/{self.__class__.__name__}/qrcode_image?apikey={settings.API_TOKEN}&ts={int(time.time())}"
            if public and self._qrcode_public_base_url:
                return f"{self._qrcode_public_base_url}{path}"
            port = getattr(settings, "PORT", 3001) or 3001
            return f"http://192.168.5.100:{port}{path}"
        except Exception:
            return ""

    def __qrcode_image_path(self) -> str:
        return f"/api/v1/plugin/{self.__class__.__name__}/qrcode_image?apikey={settings.API_TOKEN}"

    def __qrcode_auto_hide_html(self) -> str:
        image_path = self.__qrcode_image_path()
        src = f"{image_path}&ts={int(time.time())}"
        poll_src = image_path
        return f"""
<div id=\"weiyun-qrcode-box\" style=\"text-align:center;margin:16px 0;\">
  <img id=\"weiyun-qrcode-img\" src=\"{src}\" alt=\"微云登录二维码\"
       style=\"max-width:320px;width:100%;background:#fff;\"
       onload=\"if(!window.__weiyunQrTimer){{window.__weiyunQrTimer=setInterval(function(){{var box=document.getElementById('weiyun-qrcode-box');var img=document.getElementById('weiyun-qrcode-img');if(!box||!img){{clearInterval(window.__weiyunQrTimer);window.__weiyunQrTimer=null;return;}}var probe=new Image();probe.onload=function(){{img.src='{poll_src}&ts='+Date.now();}};probe.onerror=function(){{box.style.display='none';clearInterval(window.__weiyunQrTimer);window.__weiyunQrTimer=null;}};probe.src='{poll_src}&ts='+Date.now();}},3000);}}\" />
</div>
"""

    def __notify_cookie_invalid(self, reason: str) -> None:
        if not self._check_notify:
            return
        if self.get_data("cookie_invalid_notified"):
            logger.info("微云 Cookie 助手已提醒过 Cookie 失效，本次不重复通知")
            return
        self.__post_mp_notification(
            title="微云 Cookie 已失效",
            text=f"检测到微云 Cookie 可能已失效。你可以在机器人里发送 /weiyun_login 重新扫码登录。\n原因：{reason}",
            enabled=self._check_notify,
            notice_type="cookie_invalid",
            template_vars={"reason": str(reason or "")},
        )
        self.save_data("cookie_invalid_notified", True)

    def __start_login_thread(self, source: str = "manual") -> bool:
        if self._login_lock is None:
            self._login_lock = threading.Lock()
        with self._login_lock:
            if self._login_running or (self._login_thread and self._login_thread.is_alive()):
                logger.warning("微云 Cookie 助手扫码登录任务已在运行，忽略本次请求：source=%s", source)
                return False
            logger.info("微云 Cookie 助手准备启动扫码登录线程：source=%s, login_type=%s", source, self._login_type)
            self._login_running = True
            if self._stop_event is None:
                self._stop_event = threading.Event()
            self._stop_event.clear()
            self._login_thread = threading.Thread(
                target=self.__run_login_flow,
                kwargs={"source": source, "login_type": self._login_type},
                name="WeiyunCookieLogin",
                daemon=True,
            )
            try:
                self._login_thread.start()
            except Exception:
                self._login_running = False
                self._login_thread = None
                raise
        return True

    def __run_login_flow(self, source: str = "manual", login_type: str = "qq") -> None:
        logger.info("微云 Cookie 助手扫码登录流程开始：source=%s, login_type=%s", source, login_type)
        self._login_running = True
        self._last_run = self.__now()
        self._last_status = "正在启动 Chromium 浏览器"
        self.del_data("qrcode")
        self.__update_config()
        browser = None
        context = None
        playwright = None
        try:
            if self._browser_mode == "cloakbrowser":
                context = self.__launch_cloakbrowser_context()
            else:
                if sync_playwright is None:
                    raise RuntimeError("当前环境未安装 Playwright，无法启动后端浏览器")
                launch_kwargs = playwright_launch_kwargs(headless=bool(self._headless))
                logger.info(
                    "微云 Cookie 助手启动 Playwright Chromium：headless=%s, executable=%s",
                    self._headless,
                    launch_kwargs.get("executable_path") or "playwright-default",
                )
                playwright = sync_playwright().start()
                browser = playwright.chromium.launch(**launch_kwargs)
                context = browser.new_context(locale="zh-CN", viewport={"width": 1280, "height": 900})
            page = context.new_page()
            self._browser_context = context
            self._browser = browser
            self._playwright = playwright
            logger.info("微云 Cookie 助手打开登录页：%s", self._login_url)
            page.goto(self._login_url, wait_until="domcontentloaded", timeout=60000)
            logger.info("微云 Cookie 助手登录页加载完成：url=%s", page.url)
            self.__select_login_type(page, login_type)
            self.__wait_qrcode_ready(page, login_type)
            qrcode = self.__capture_qrcode(page)
            self.save_data("qrcode", qrcode)
            logger.info("微云 Cookie 助手已生成二维码截图，等待扫码：timeout=%s 秒", self._timeout_seconds)
            self.__notify_qrcode(qrcode, login_type, source)
            self._last_status = f"已生成{self.__login_type_title(login_type)}二维码，请扫码登录"
            self.__update_config()

            deadline = datetime.now() + timedelta(seconds=self._timeout_seconds)
            extracted: List[Dict[str, Any]] = []
            last_url = page.url
            while datetime.now() < deadline:
                if self._stop_event and self._stop_event.is_set():
                    raise RuntimeError("登录任务已停止")
                cookies = context.cookies()
                extracted = filter_relevant_cookies(cookies, self._include_qq_domain)
                cookie_names = {c.get("name") for c in extracted}
                if page.url != last_url:
                    logger.info("微云 Cookie 助手检测到页面跳转：%s -> %s", last_url, page.url)
                    last_url = page.url
                if looks_logged_in(cookie_names, page.url):
                    logger.info("微云 Cookie 助手检测到疑似登录 Cookie：count=%s, url=%s", len(extracted), page.url)
                    break
                try:
                    if page.locator("text=退出").count() or page.locator("text=上传").count():
                        logger.info("微云 Cookie 助手检测到登录后页面元素")
                        break
                except Exception:
                    pass
                if self._stop_event and self._stop_event.wait(2):
                    raise RuntimeError("登录任务已停止")
            else:
                raise TimeoutError("等待扫码登录超时，未检测到有效微云登录 Cookie")

            extracted = filter_relevant_cookies(context.cookies(), self._include_qq_domain)
            cookie_string = cookies_to_header(extracted)
            if not cookie_string:
                raise RuntimeError("已结束等待，但未提取到 weiyun.com/qq.com Cookie")
            logger.info(
                "微云 Cookie 助手准备保存 Cookie：count=%s, names=%s",
                len(extracted),
                ",".join([str(c.get("name")) for c in extracted[:30]]),
            )
            self.save_data("cookie", cookie_string)
            self.save_data("cookies_json", extracted)
            self.del_data("qrcode")
            self.del_data("cookie_invalid_notified")
            self._last_cookie_count = len(extracted)
            self._last_check = self.__now()
            self._last_check_status = "扫码后 Cookie 已刷新"
            self._last_status = f"Cookie 提取成功，共 {len(extracted)} 项"
            logger.info("微云 Cookie 提取成功，已保存到插件数据")
            relogin_pending = bool(self.get_data("openlist_sync_after_relogin_pending"))
            openlist_state: Optional[str] = None
            openlist_detail: Optional[str] = None
            sync_triggered = self._openlist_enabled and (
                self._openlist_auto_sync or (self._openlist_sync_after_relogin and relogin_pending)
            )
            if sync_triggered:
                # 先完成 OpenList 同步再发通知：合并成一条摘要，顺序天然正确，
                # notify_merged=False 让同步流程不再单独推送「已同步到 OpenList」。
                result = self.sync_cookie_to_openlist(
                    source="relogin_success" if relogin_pending else "login_success",
                    notify_merged=False,
                )
                if result.get("success"):
                    self.del_data("openlist_sync_after_relogin_pending")
                    openlist_state = "ok"
                    openlist_detail = f"已同步 OpenList 存储 {self._openlist_storage_id}"
                else:
                    openlist_state = "failed"
                    openlist_detail = f"OpenList 同步未完成：{result.get('message') or self._last_openlist_sync_status}"
            elif self._openlist_enabled:
                openlist_state = "pending"
                openlist_detail = "OpenList 未自动同步（按配置跳过）"
            self.__post_mp_notification(
                title=self.__login_summary_title(openlist_state),
                text=self.__login_summary_text(len(extracted), openlist_detail),
                enabled=self._notify_login_result,
                notice_type="login_summary",
                template_vars={
                    "login_type": str(login_type or ""),
                    "login_type_name": self.__login_type_title(login_type),
                    "cookie_count": len(extracted),
                    "openlist_state": str(openlist_state or "none"),
                    "openlist_detail": str(openlist_detail or ""),
                },
            )
        except Exception as err:
            self._last_status = f"Cookie 提取失败：{err}"
            logger.error("微云 Cookie 提取失败：%s", err, exc_info=True)
            self.__post_mp_notification(
                title="微云 Cookie 提取失败",
                text=f"{self.__login_type_title(login_type)}流程失败：{err}",
                enabled=self._notify_login_result,
                notice_type="login_failed",
                template_vars={
                    "source": str(source or ""),
                    "login_type": str(login_type or ""),
                    "login_type_name": self.__login_type_title(login_type),
                    "error": str(err),
                },
            )
        finally:
            try:
                if context:
                    context.close()
                elif browser:
                    browser.close()
                if playwright:
                    playwright.stop()
            except Exception:
                logger.debug("微云 Cookie 助手登录资源关闭时出现异常", exc_info=True)
            if self._browser_context is context:
                self._browser_context = None
            if self._browser is browser:
                self._browser = None
            if self._playwright is playwright:
                self._playwright = None
            self._login_running = False
            logger.info("微云 Cookie 助手扫码登录流程结束：status=%s", self._last_status)
            self.__update_config()


    def __launch_cloakbrowser_context(self):
        if cloak_launch_context is None:
            raise RuntimeError("当前环境未安装 CloakBrowser，无法使用 MP CloakBrowser 兼容模式")
        browser_binary = prepare_cloakbrowser_env(logger)
        logger.info(
            "微云 Cookie 助手启动 MP CloakBrowser：headless=%s, cache_dir=%s, executable=%s",
            self._headless,
            os.environ.get("CLOAKBROWSER_CACHE_DIR"),
            browser_binary or os.environ.get("CLOAKBROWSER_BINARY_PATH") or "cloakbrowser-default",
        )
        context = cloak_launch_context(
            headless=bool(self._headless),
            args=browser_args(),
            locale="zh-CN",
            viewport={"width": 1280, "height": 900},
            stealth_args=True,
        )
        try:
            context.set_extra_http_headers({"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.1"})
        except Exception as err:
            logger.debug("微云 Cookie 助手设置 CloakBrowser 请求头失败：%s", err)
        return context

    def __select_login_type(self, page, login_type: str) -> None:
        logger.info("微云 Cookie 助手尝试切换登录方式：%s", login_type)
        candidates = ["QQ登录", "QQ 登录", "帐号密码登录"] if login_type == "qq" else ["微信登录", "微信 登录", "微信扫码"]
        for text in candidates:
            try:
                locator = page.get_by_text(text, exact=False).first
                if locator.count():
                    locator.click(timeout=3000)
                    logger.info("微云 Cookie 助手已点击登录入口：%s", text)
                    if self._stop_event and self._stop_event.wait(1):
                        raise RuntimeError("登录任务已停止")
                    return
            except Exception as err:
                logger.debug("微云 Cookie 助手点击登录入口失败：%s, err=%s", text, err)
        logger.info("微云 Cookie 助手未找到明确登录入口，保留当前页面二维码")

    def __wait_qrcode_ready(self, page, login_type: str) -> None:
        """等待二维码元素就绪后再截图，避免截到未加载完成的页面。"""
        logger.info("微云 Cookie 助手等待二维码就绪：login_type=%s", login_type)
        deadline = datetime.now() + timedelta(seconds=15)
        while datetime.now() < deadline:
            try:
                if login_type == "qq":
                    qr_selectors = ["img[src*='ptqrshow']", "img[src*='qrcode']", "img[src*='qr']"]
                else:
                    qr_selectors = ["img[src*='qrcode']", "img[src*='qr']", "canvas"]
                for selector in qr_selectors:
                    locator = page.locator(selector).first
                    if locator.count() and locator.bounding_box():
                        logger.info("微云 Cookie 助手二维码元素已就绪：selector=%s", selector)
                        if self._stop_event and self._stop_event.wait(0.5):
                            raise RuntimeError("登录任务已停止")
                        return
                iframe_selectors = ["iframe[src*='ptlogin']", "iframe"]
                for selector in iframe_selectors:
                    locator = page.locator(selector).first
                    if locator.count() and locator.bounding_box():
                        logger.info("微云 Cookie 助手 iframe 登录框已就绪：selector=%s", selector)
                        if self._stop_event and self._stop_event.wait(0.5):
                            raise RuntimeError("登录任务已停止")
                        return
                if self._stop_event and self._stop_event.wait(0.5):
                    raise RuntimeError("登录任务已停止")
            except Exception:
                if self._stop_event and self._stop_event.wait(0.5):
                    raise RuntimeError("登录任务已停止")
        logger.warning("微云 Cookie 助手等待二维码就绪超时，将使用当前页面截图")

    def __capture_qrcode(self, page) -> str:
        selectors = [
            "img[src*='ptqrshow']",
            "img[src*='qr']",
            "canvas",
        ]
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if locator.count():
                    # 只认接近正方形的元素：登录框里的小图标、logo 也是 img/canvas，
                    # 截到它们再强行裁剪就是「半张二维码」的另一种来源。
                    box = locator.bounding_box()
                    if not box or not self.__is_square_box(box):
                        logger.debug(
                            "微云 Cookie 助手跳过非方形候选：%s, box=%s", selector, box,
                        )
                        continue
                    data = locator.screenshot(type="png", timeout=5000)
                    data = crop_qrcode_png(data, logger=logger)
                    logger.info("微云 Cookie 助手二维码截图命中选择器：%s", selector)
                    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")
            except Exception as err:
                logger.debug("微云 Cookie 助手二维码选择器截图失败：%s, err=%s", selector, err)
        frame_selectors = ["iframe[src*='ptlogin']", "iframe"]
        for selector in frame_selectors:
            try:
                locator = page.locator(selector).first
                if locator.count():
                    box = locator.bounding_box()
                    if box and box["width"] >= 120 and box["height"] >= 120:
                        # 早期版本只截 iframe 中心 ±120px（240x240），
                        # 二维码比这个范围大时会被截掉边缘，扫码必然失败。
                        # 改为整框截图，再按方形外接框裁切，保证二维码完整。
                        screenshot = getattr(page, "screenshot", None)
                        clip = {"x": box["x"], "y": box["y"], "width": box["width"], "height": box["height"]}
                        data = screenshot(type="png", clip=clip) if screenshot else None
                        if data:
                            data = crop_qrcode_png(data, logger=logger)
                            logger.info(
                                "微云 Cookie 助手二维码截图从 iframe 全框裁剪：%s, box=%sx%s",
                                selector, round(box["width"]), round(box["height"]),
                            )
                            return "data:image/png;base64," + base64.b64encode(data).decode("ascii")
            except Exception as err:
                logger.debug("微云 Cookie 助手 iframe 二维码裁剪失败：%s, err=%s", selector, err)
        data = page.screenshot(type="png", clip={"x": 440, "y": 180, "width": 360, "height": 360})
        data = crop_qrcode_png(data, logger=logger)
        logger.warning("微云 Cookie 助手未命中二维码元素，已裁剪页面中心区域")
        return "data:image/png;base64," + base64.b64encode(data).decode("ascii")

    @staticmethod
    def __is_square_box(box: dict, tolerance: float = 0.12, min_side: float = 80) -> bool:
        """判断元素外框是否接近正方形且足够大，用于筛掉图标、横条等非二维码元素。"""
        try:
            width = float(box.get("width") or 0)
            height = float(box.get("height") or 0)
        except (TypeError, ValueError):
            return False
        if width < min_side or height < min_side:
            return False
        return abs(width - height) / max(width, height) <= tolerance

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "onlyonce": False,
            "headless": self._headless,
            "login_type": self._login_type,
            "login_url": self._login_url,
            "browser_mode": self._browser_mode,
            "timeout_seconds": self._timeout_seconds,
            "include_qq_domain": self._include_qq_domain,
            "notify_enabled": self._notify_enabled,
            "notify_login_result": self._notify_login_result,
            "notify_openlist_result": self._notify_openlist_result,
            "qrcode_public_base_url": self._qrcode_public_base_url,
            "check_enabled": self._check_enabled,
            "check_notify": self._check_notify,
            "check_onlyonce": False,
            "check_cron": self._check_cron,
            "last_status": self._last_status,
            "last_run": self._last_run,
            "last_cookie_count": self._last_cookie_count,
            "last_check": self._last_check,
            "last_check_status": self._last_check_status,
            "openlist_enabled": self._openlist_enabled,
            "openlist_auto_sync": self._openlist_auto_sync,
            "openlist_sync_after_relogin": self._openlist_sync_after_relogin,
            "openlist_sync_onlyonce": False,
            "openlist_url": self._openlist_url,
            "openlist_token": self._openlist_token,
            "openlist_storage_id": self._openlist_storage_id,
            "last_openlist_sync": self._last_openlist_sync,
            "last_openlist_sync_status": self._last_openlist_sync_status,
        })

    @staticmethod
    def __to_int(value: Any, default: int, min_value: int, max_value: int) -> int:
        try:
            number = int(value)
        except Exception:
            number = default
        return max(min_value, min(max_value, number))

    @staticmethod
    def __normalize_login_type(value: Any) -> str:
        value = str(value or "qq").strip().lower()
        if value in {"wechat", "wx", "weixin", "微信"}:
            return "wechat"
        return "qq"

    def __login_type_title(self, login_type: Optional[str] = None) -> str:
        login_type = self.__normalize_login_type(login_type or self._login_type)
        return "微信扫码登录" if login_type == "wechat" else "QQ扫码登录"

    def __login_type_short(self, login_type: Optional[str] = None) -> str:
        """返回登录方式短名（微信 / QQ），用于拼「请使用微信扫描…」这类自然句子。"""
        login_type = self.__normalize_login_type(login_type or self._login_type)
        return "微信" if login_type == "wechat" else "QQ"

    @staticmethod
    def __normalize_browser_mode(value: Any) -> str:
        """
        统一浏览器模式为 CloakBrowser。

        1.2.4 起登录统一走 MP CloakBrowser，界面与后端都不再提供 Playwright 启动方式；
        历史配置里遗留的 playwright 值在此一并归一，避免下拉框出现空白项。
        """
        return "cloakbrowser"

    @staticmethod
    def __now() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def stop_service(self) -> None:
        """停止后台登录任务并关闭浏览器资源。"""
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is None:
            stop_event = threading.Event()
            self._stop_event = stop_event
        stop_event.set()
        for resource_name in ("_browser_context", "_browser"):
            resource = getattr(self, resource_name, None)
            if resource is not None:
                try:
                    resource.close()
                except Exception as err:
                    logger.debug("微云 Cookie 助手关闭浏览器资源失败：%s", err)
        playwright = getattr(self, "_playwright", None)
        if playwright is not None:
            try:
                playwright.stop()
            except Exception as err:
                logger.debug("微云 Cookie 助手停止 Playwright 失败：%s", err)
        thread = getattr(self, "_login_thread", None)
        if thread and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2)
        self._browser_context = None
        self._browser = None
        self._playwright = None
        self._login_thread = None
        self._login_running = False
