import os
import platform
import re
import tarfile
import tempfile
import shutil
import threading
from typing import Any, List, Dict, Tuple
from pathlib import Path
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import pytz
import psutil
import requests
from ruamel.yaml import YAML
from ruamel.yaml.representer import RoundTripRepresenter

from app.sdk.config import settings
from app.sdk import scheduler as scheduler_sdk
from app.sdk.logging import logger
from app.sdk.services import MediaServerHelper
from app.plugins import _PluginBase


def _normalize_media_url(value: Any) -> str:
    """
    规范化媒体地址：补全协议、去尾部斜杠并校验 http(s) 与主机。

    :param value: 原始地址
    :return: 规范化地址；非法或空值返回空字符串
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    try:
        parsed = urlsplit(text)
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _derive_fntv_addr(host: Any = None, play_host: Any = None) -> str:
    """
    从 MoviePilot 飞牛影视配置推导 MediaWarp FNTV 上游地址。

    MoviePilot 的 host 通常是飞牛影视 API 根（如 http://nas:5666/v），
    而 MediaWarp 反代需要飞牛影视前端服务（默认端口 8005，不是 5666）。

    :param host: MoviePilot 飞牛影视配置的 host
    :param play_host: MoviePilot 飞牛影视配置的 play_host（优先）
    :return: 推导出的地址；无法推导返回空字符串
    """
    play_addr = _normalize_media_url(play_host)
    if play_addr:
        return play_addr
    base = _normalize_media_url(host)
    if not base:
        return ""
    parsed = urlsplit(base)
    path = parsed.path.rstrip("/")
    if path.lower().endswith("/v"):
        path = path[:-2].rstrip("/")
    netloc = parsed.netloc
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port in (5666, 5667):
        hostname = parsed.hostname or ""
        if ":" in hostname:
            hostname = f"[{hostname}]"
        netloc = f"{hostname}:8005"
    return urlunsplit((parsed.scheme, netloc, path, "", "")).rstrip("/")


class MediaWarp(_PluginBase):
    """
    Emby/Jellyfin 中间件：优化 Strm 播放、自定义前端样式、允许访问客户端控制、脚本注入
    """

    # 插件名称
    plugin_name = "MediaWarp"
    # 插件描述
    plugin_desc = "EmbyServer/Jellyfin/飞牛影视 中间件：优化播放 Strm 文件、自定义前端样式、自定义允许访问客户端、嵌入脚本。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/refs/heads/main/icons/cloud.png"
    # 插件版本
    plugin_version = "2.0.10"
    # 插件作者
    plugin_author = "DDSRem"
    # 作者主页
    author_url = "https://github.com/DDSRem"
    # 插件配置项ID前缀
    plugin_config_prefix = "mediawarp_"
    # 加载顺序
    plugin_order = 15
    # 可使用的用户级别
    auth_level = 1

    _mediaserver_helper = None
    _mediaserver = None
    _mediaservers = None
    _emby_server = None
    _emby_host = None
    _emby_apikey = None
    _fntv_addr = ""
    # 私有属性
    process = None
    _enabled = False
    _port = None
    _media_strm_path = None
    _crx = False
    _actor_plus = False
    _fanart_show = False
    _external_player_url = False
    _danmaku = False
    _video_together = False
    _srt2ass = False
    # HTTPStrm 兼容模式（对应 config.yaml 的 http_strm.compatibility_mode）
    _http_compatibility = True
    # HTTPStrm 其他开关（对应 config.yaml 的 http_strm.*）
    _http_enable = True
    _http_proxy = False
    _http_final_url = True
    # HTTPStrm 重定向内存缓存总开关（对应 config.yaml 的 cache.enable）
    _cache_enable = False
    # 缓存有效期（Go duration 字串，对应 config.yaml 的 cache.*_ttl）
    _cache_http_strm_ttl = "1m"
    _cache_alist_api_ttl = "10m"
    _cache_image_ttl = "0m"
    _cache_subtitle_ttl = "2h"

    # 缓存有效期默认值：留空或格式不合法时回退到这里的值
    __CACHE_TTL_DEFAULTS = {
        "cache_http_strm_ttl": "1m",
        "cache_alist_api_ttl": "10m",
        "cache_image_ttl": "0m",
        "cache_subtitle_ttl": "2h",
    }
    # Go time.ParseDuration 可接受的格式（含纯 0，以及 1h30m 这类复合写法；
    # 除 0 外必须带单位，否则上游会报 invalid duration）
    __DURATION_PATTERN = re.compile(
        r"^(?:[+-]?(?:\d+(?:\.\d+)?(?:ns|us|µs|ms|s|m|h))+|[+-]?0)$"
    )

    def __init__(self):
        """
        初始化
        """
        super().__init__()
        # 类名小写
        class_name = self.__class__.__name__.lower()
        # 二级制文件路径
        self.__mediawarp_path = settings.PLUGIN_DATA_PATH / class_name / "MediaWarp"
        # 配置文件路径
        self.__config_path = settings.PLUGIN_DATA_PATH / class_name / "config"
        # 日志路径
        self.__logs_dir = settings.PLUGIN_DATA_PATH / class_name / "logs"
        # 配置文件名
        self.__config_filename = "config.yaml"
        # 二级制文件版本（上游 MediaWarp 最新正式版）
        self.__mediawarp_version = "0.2.6"
        self.__mediawarp_version_path = (
            settings.PLUGIN_DATA_PATH / class_name / "version.txt"
        )

    def init_plugin(self, config: dict = None):
        """
        初始化插件：读取配置，获取媒体服务器信息，启动代理服务

        :param config: 插件配置字典，包含 enabled、port、mediaservers 等
        """
        self._mediaserver_helper = MediaServerHelper()
        self._mediaserver = None

        if config:
            self._enabled = config.get("enabled")
            self._port = config.get("port")
            self._media_strm_path = config.get("media_strm_path")
            self._mediaservers = config.get("mediaservers") or []
            self._fntv_addr = str(config.get("fntv_addr") or "").strip()
            self._crx = config.get("crx")
            self._actor_plus = config.get("actor_plus")
            self._fanart_show = config.get("fanart_show")
            self._external_player_url = config.get("external_player_url")
            self._danmaku = config.get("danmaku")
            self._video_together = config.get("video_together")
            self._srt2ass = config.get("srt2ass")
            # 兼容模式默认 True：配置里没有该键（老配置或首次加载）时保持开启，
            # 避免外网播放退回 HEAD 跟链导致一直转圈
            self._http_compatibility = (
                True
                if config.get("http_compatibility") is None
                else bool(config.get("http_compatibility"))
            )
            # HTTPStrm 其他开关：enable / final_url 默认 True（与现网一致），
            # proxy 默认 False（仅直接播放，不允许流量经过媒体服务器）
            self._http_enable = (
                True
                if config.get("http_enable") is None
                else bool(config.get("http_enable"))
            )
            self._http_final_url = (
                True
                if config.get("http_final_url") is None
                else bool(config.get("http_final_url"))
            )
            self._http_proxy = bool(config.get("http_proxy"))
            # 缓存总开关默认 False（与上游 example / 现网一致）
            self._cache_enable = bool(config.get("cache_enable"))
            # 缓存有效期：Go duration 字串，留空或格式不合法时回退默认值
            self._cache_http_strm_ttl = self.__pick_duration(
                config, "cache_http_strm_ttl"
            )
            self._cache_alist_api_ttl = self.__pick_duration(
                config, "cache_alist_api_ttl"
            )
            self._cache_image_ttl = self.__pick_duration(config, "cache_image_ttl")
            self._cache_subtitle_ttl = self.__pick_duration(
                config, "cache_subtitle_ttl"
            )

            # 获取媒体服务器
            if self._mediaservers:
                self._mediaserver = [self._mediaservers[0]]

        # 获取媒体服务信息：手动飞牛地址优先，其次按所选媒体服务器类型推导
        self._emby_server = None
        self._emby_host = None
        self._emby_apikey = None
        fntv_addr = _normalize_media_url(self._fntv_addr)
        if self._fntv_addr and not fntv_addr:
            logger.warning("飞牛影视地址格式无效，已忽略手动覆盖地址")
        if fntv_addr:
            self._emby_server = "trimemedia"
            self._emby_host = fntv_addr
            self._emby_apikey = ""
        elif self._mediaserver:
            emby_servers = self._mediaserver_helper.get_services(
                name_filters=self._mediaserver
            )

            for _, emby_server in emby_servers.items():
                server_type = str(emby_server.type or "").strip().lower()
                server_config = emby_server.config.config or {}
                if server_type == "trimemedia":
                    derived_host = _derive_fntv_addr(
                        host=server_config.get("host"),
                        play_host=server_config.get("play_host"),
                    )
                    if derived_host:
                        self._emby_server = "trimemedia"
                        self._emby_host = derived_host
                        self._emby_apikey = ""
                        logger.info(f"已根据 MoviePilot 飞牛影视配置推导 MediaWarp 地址：{derived_host}")
                    else:
                        logger.warning("无法从 MoviePilot 飞牛影视配置推导地址，请在插件中手动填写飞牛影视地址")
                    continue
                self._emby_server = server_type
                self._emby_apikey = server_config.get("apikey")
                host = server_config.get("host")
                self._emby_host = _normalize_media_url(host) or host

        self.stop_service()

        if self._enabled:
            logger.info("MediaWarp 服务启动中...")
            # 优先交给宿主调度器延迟启动；宿主调度器未就绪时用本地线程兜底，确保服务能起来
            if self._schedule_start_service():
                logger.info("MediaWarp 启动服务已注册到宿主调度器")
            else:
                logger.warning("宿主调度器未就绪，改用本地线程启动 MediaWarp 服务")
                threading.Thread(
                    target=self.__run_service,
                    daemon=True,
                    name="MediaWarp-start",
                ).start()

    def __update_config(self):
        self.update_config(
            {
                "enabled": self._enabled,
                "port": self._port,
                "media_strm_path": self._media_strm_path,
                "mediaservers": self._mediaservers,
                "fntv_addr": self._fntv_addr,
                "crx": self._crx,
                "actor_plus": self._actor_plus,
                "fanart_show": self._fanart_show,
                "external_player_url": self._external_player_url,
                "danmaku": self._danmaku,
                "video_together": self._video_together,
                "srt2ass": self._srt2ass,
                "http_compatibility": self._http_compatibility,
                "http_enable": self._http_enable,
                "http_proxy": self._http_proxy,
                "http_final_url": self._http_final_url,
                "cache_enable": self._cache_enable,
                "cache_http_strm_ttl": self._cache_http_strm_ttl,
                "cache_alist_api_ttl": self._cache_alist_api_ttl,
                "cache_image_ttl": self._cache_image_ttl,
                "cache_subtitle_ttl": self._cache_subtitle_ttl,
            }
        )

    def __pick_duration(self, config: dict, key: str) -> str:
        """
        读取并校验 Go duration 格式的缓存有效期配置

        留空或格式不合法时回退该字段默认值，并写日志说明原因，避免把
        MediaWarp 无法解析的值写进 config.yaml（上游解析失败会报
        invalid duration）。

        :param config: 插件配置字典
        :param key: 配置键名
        :return: 合法的 duration 字串
        """
        default = self.__CACHE_TTL_DEFAULTS[key]
        value = config.get(key)
        if value is None:
            return default
        text = str(value).strip()
        if not text:
            logger.warning(f"{key} 为空，已回退默认值 {default}")
            return default
        if not self.__DURATION_PATTERN.match(text):
            logger.warning(
                f"{key} 的值 {text!r} 不是合法的时长格式"
                f"（如 30s / 1m / 2h / 1h30m），已回退默认值 {default}"
            )
            return default
        return text

    def get_state(self) -> bool:
        """
        返回插件启用状态

        :return: True 表示插件已启用
        """
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        返回插件远程命令列表，本插件无远程命令

        :return: None
        """
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 端点列表，本插件无自定义 API

        :return: None
        """
        pass

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """

        web_ui = [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "crx",
                                    "label": "CRX美化",
                                    "hint": "crx 美化",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "actor_plus",
                                    "label": "头像过滤",
                                    "hint": "过滤没有头像的演员和制作人员",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "fanart_show",
                                    "label": "显示同人图",
                                    "hint": "显示同人图（fanart 图）",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "external_player_url",
                                    "label": "外置播放器",
                                    "hint": "是否开启外置播放器（仅 Emby）",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "danmaku",
                                    "label": "Web弹幕",
                                    "hint": "Web 弹幕",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "video_together",
                                    "label": "共同观影",
                                    "hint": "共同观影",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                ],
            },
        ]

        subtitle = [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "srt2ass",
                                    "label": "SRT转ASS",
                                    "hint": "SRT 字幕转 ASS 字幕",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                ],
            },
        ]

        # HTTPStrm 相关开关（对应 config.yaml 的 http_strm.*）：把「兼容模式」
        # 一起挪进本标签页，四个开关聚在一起控制 STRM 播放链路。
        http_settings = [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "http_enable",
                                    "label": "HTTPStrm 重定向",
                                    "hint": "HTTP 类型 Strm 的 302 重定向总开关，关闭后不再处理",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "http_proxy",
                                    "label": "HTTPStrm 代理",
                                    "hint": "允许流量经过媒体服务器（开启可串流/转码，关闭仅直接播放）",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "http_final_url",
                                    "label": "查找最终地址",
                                    "hint": "先解析重定向链找到最终地址再返回，减少客户端跳转（公网播放需要）",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "http_compatibility",
                                    "label": "兼容模式",
                                    "hint": "使用更兼容的方式获取最终 URL，外部网络播放需开启",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "cache_enable",
                                    "label": "HTTPStrm 缓存",
                                    "hint": "启用重定向内存缓存，重复播放更快（仅 final_url 生效时有效）",
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    },
                ],
            },
        ]

        return [
            {
                "component": "VCard",
                "props": {"variant": "outlined", "class": "mb-3"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "d-flex align-center"},
                        "content": [
                            {
                                "component": "VIcon",
                                "props": {
                                    "icon": "mdi-cog",
                                    "color": "primary",
                                    "class": "mr-2",
                                },
                            },
                            {"component": "span", "text": "基础设置"},
                        ],
                    },
                    {"component": "VDivider"},
                    {
                        "component": "VCardText",
                        "content": [
                            {
                                "component": "VForm",
                                "content": [
                                    {
                                        "component": "VRow",
                                        "content": [
                                            {
                                                "component": "VCol",
                                                "props": {"cols": 12, "md": 4},
                                                "content": [
                                                    {
                                                        "component": "VSwitch",
                                                        "props": {
                                                            "model": "enabled",
                                                            "label": "启用插件",
                                                        },
                                                    }
                                                ],
                                            },
                                            {
                                                "component": "VCol",
                                                "props": {"cols": 12, "md": 4},
                                                "content": [
                                                    {
                                                        "component": "VTextField",
                                                        "props": {
                                                            "model": "port",
                                                            "label": "端口",
                                                            "hint": "反代后媒体服务器访问端口",
                                                            "persistent-hint": True,
                                                        },
                                                    }
                                                ],
                                            },
                                            {
                                                "component": "VCol",
                                                "props": {"cols": 12, "md": 4},
                                                "content": [
                                                    {
                                                        "component": "VSelect",
                                                        "props": {
                                                            "multiple": True,
                                                            "chips": True,
                                                            "clearable": True,
                                                            "model": "mediaservers",
                                                            "label": "媒体服务器",
                                                            "items": [
                                                                {
                                                                    "title": config.name,
                                                                    "value": config.name,
                                                                }
                                                                for config in (
                                                                    self._mediaserver_helper.get_configs().values()
                                                                )
                                                                if str(config.type or "").lower()
                                                                in (
                                                                    "emby",
                                                                    "jellyfin",
                                                                    "trimemedia",
                                                                )
                                                            ],
                                                            "hint": "同时只能选择一个；支持 Emby / Jellyfin / 飞牛影视",
                                                            "persistent-hint": True,
                                                        },
                                                    }
                                                ],
                                            },
                                        ],
                                    },
                                    {
                                        "component": "VRow",
                                        "content": [
                                            {
                                                "component": "VCol",
                                                "props": {"cols": 12, "md": 8},
                                                "content": [
                                                    {
                                                        "component": "VTextField",
                                                        "props": {
                                                            "model": "fntv_addr",
                                                            "label": "飞牛影视地址（可选覆盖）",
                                                            "hint": "仅飞牛影视(FNTV)使用：留空则按所选飞牛配置自动推导（默认端口 8005，不是 5666）；推导不对时填如 http://192.168.5.100:8005；FNTV 下 CRX美化/头像过滤/同人图/外置播放器/字幕SRT2ASS 不生效",
                                                            "persistent-hint": True,
                                                            "clearable": True,
                                                        },
                                                    }
                                                ],
                                            }
                                        ],
                                    },
                                ],
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "md": 3},
                                        "content": [
                                            {
                                                "component": "VTextField",
                                                "props": {
                                                    "model": "cache_http_strm_ttl",
                                                    "label": "重定向缓存有效期",
                                                    "hint": "仅当「查找最终地址」开启时生效",
                                                    "placeholder": "1m",
                                                    "persistent-hint": True,
                                                },
                                            }
                                        ],
                                    },
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "md": 3},
                                        "content": [
                                            {
                                                "component": "VTextField",
                                                "props": {
                                                    "model": "cache_alist_api_ttl",
                                                    "label": "Alist API 缓存有效期",
                                                    "hint": "Alist API 结果缓存时间",
                                                    "placeholder": "10m",
                                                    "persistent-hint": True,
                                                },
                                            }
                                        ],
                                    },
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "md": 3},
                                        "content": [
                                            {
                                                "component": "VTextField",
                                                "props": {
                                                    "model": "cache_image_ttl",
                                                    "label": "图片缓存有效期",
                                                    "hint": "0m 表示不缓存图片",
                                                    "placeholder": "0m",
                                                    "persistent-hint": True,
                                                },
                                            }
                                        ],
                                    },
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12, "md": 3},
                                        "content": [
                                            {
                                                "component": "VTextField",
                                                "props": {
                                                    "model": "cache_subtitle_ttl",
                                                    "label": "字幕缓存有效期",
                                                    "hint": "字幕文件缓存时间",
                                                    "placeholder": "2h",
                                                    "persistent-hint": True,
                                                },
                                            }
                                        ],
                                    },
                                ],
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {"cols": 12},
                                        "content": [
                                            {
                                                "component": "VTextarea",
                                                "props": {
                                                    "model": "media_strm_path",
                                                    "label": "Emby STRM 媒体库路径",
                                                    "rows": 5,
                                                    "placeholder": "一行一个",
                                                },
                                            },
                                        ],
                                    }
                                ],
                            },
                            {
                                "component": "VAlert",
                                "props": {
                                    "type": "info",
                                    "variant": "tonal",
                                    "density": "compact",
                                    "class": "mt-2",
                                },
                                "content": [
                                    {
                                        "component": "div",
                                        "text": "注意：",
                                    },
                                    {
                                        "component": "div",
                                        "text": "如果 MoviePilot 容器为 bridge 模式需要手动映射配置的端口",
                                    },
                                    {
                                        "component": "div",
                                        "text": "更多配置可以前往 MoviePilot 配置目录找到此插件的配置目录进行详细配置文件配置",
                                    },
                                ],
                            },
                            {
                                "component": "VAlert",
                                "props": {
                                    "type": "info",
                                    "variant": "tonal",
                                    "density": "compact",
                                    "class": "mt-2",
                                },
                                "content": [
                                    {
                                        "component": "div",
                                        "text": "目前支持 115网盘STRM助手，123云盘STRM助手，CloudMediaSync，OneStrm",
                                    },
                                    {
                                        "component": "div",
                                        "text": "Symedia，q115-strm 等软件生成的STRM文件",
                                    },
                                ],
                            },
                            {
                                "component": "VAlert",
                                "props": {
                                    "type": "info",
                                    "variant": "tonal",
                                    "density": "compact",
                                    "class": "mt-2",
                                },
                                "content": [
                                    {
                                        "component": "div",
                                        "text": "感谢项目作者：https://github.com/Akimio521/MediaWarp",
                                    },
                                ],
                            },
                        ],
                    },
                ],
            },
            {
                "component": "VCard",
                "props": {"variant": "outlined"},
                "content": [
                    {
                        "component": "VTabs",
                        "props": {"model": "tab", "grow": True, "color": "primary"},
                        "content": [
                            {
                                "component": "VTab",
                                "props": {"value": "web-ui"},
                                "content": [
                                    {
                                        "component": "VIcon",
                                        "props": {
                                            "icon": "mdi-file-move-outline",
                                            "start": True,
                                            "color": "#1976D2",
                                        },
                                    },
                                    {"component": "span", "text": "Web页面配置"},
                                ],
                            },
                            {
                                "component": "VTab",
                                "props": {"value": "subtitle"},
                                "content": [
                                    {
                                        "component": "VIcon",
                                        "props": {
                                            "icon": "mdi-sync",
                                            "start": True,
                                            "color": "#4CAF50",
                                        },
                                    },
                                    {"component": "span", "text": "字体相关设置"},
                                ],
                            },
                            {
                                "component": "VTab",
                                "props": {"value": "http-settings"},
                                "content": [
                                    {
                                        "component": "VIcon",
                                        "props": {
                                            "icon": "mdi-swap-horizontal",
                                            "start": True,
                                            "color": "#FF9800",
                                        },
                                    },
                                    {"component": "span", "text": "HTTPStrm 设置"},
                                ],
                            },
                        ],
                    },
                    {"component": "VDivider"},
                    {
                        "component": "VWindow",
                        "props": {"model": "tab"},
                        "content": [
                            {
                                "component": "VWindowItem",
                                "props": {"value": "web-ui"},
                                "content": [
                                    {
                                        "component": "VCardText",
                                        "content": web_ui,
                                    }
                                ],
                            },
                            {
                                "component": "VWindowItem",
                                "props": {"value": "subtitle"},
                                "content": [
                                    {"component": "VCardText", "content": subtitle}
                                ],
                            },
                            {
                                "component": "VWindowItem",
                                "props": {"value": "http-settings"},
                                "content": [
                                    {
                                        "component": "VCardText",
                                        "content": http_settings,
                                    }
                                ],
                            },
                        ],
                    },
                ],
            },
        ], {
            "enabled": False,
            "port": "",
            "media_strm_path": "",
            "mediaservers": [],
            "fntv_addr": "",
            "crx": False,
            "actor_plus": False,
            "fanart_show": False,
            "external_player_url": False,
            "danmaku": False,
            "video_together": False,
            "srt2ass": False,
            "http_compatibility": True,
            "http_enable": True,
            "http_proxy": False,
            "http_final_url": True,
            "cache_enable": False,
            "cache_http_strm_ttl": "1m",
            "cache_alist_api_ttl": "10m",
            "cache_image_ttl": "0m",
            "cache_subtitle_ttl": "2h",
            "tab": "web-ui",
        }

    def get_page(self) -> List[dict]:
        """
        返回插件数据页面配置，本插件无数据页面

        :return: None
        """
        pass

    def __run_service(self):
        """
        运行服务
        """
        if not Path(self.__mediawarp_path).exists():
            logger.info("尝试自动下载二级制文件中...")
            self.__download_and_extract()
            if not Path(self.__mediawarp_path).exists():
                logger.error("下载失败，MediaWarp 二级制文件不存在，无法启动插件")
                logger.info(
                    f"请将 MediaWarp 二级制文件放入 {settings.PLUGIN_DATA_PATH / self.__class__.__name__.lower()} 文件夹内"
                )
                self.__update_config()
                return

        if os.path.exists(self.__mediawarp_version_path):
            with open(self.__mediawarp_version_path, "r", encoding="utf-8") as f:
                version = f.read().strip()
            if version != self.__mediawarp_version:
                logger.info("尝试自动更新二级制文件中...")
                self.__download_and_extract()

        if not Path(self.__config_path / self.__config_filename).exists():
            logger.error("MediaWarp 配置文件不存在，无法启动插件")
            self.__update_config()
            return

        # v0.2.4 起配置字段由大写驼峰改为小写下划线；port 必须为整数（Go uint16）
        changes = {
            "port": int(self._port or 9000),
            "log.access.file": True,
            "log.access.console": False,
            "server.type": "FNTV"
            if str(self._emby_server or "").lower() in ("trimemedia", "fntv")
            else (
                "Jellyfin"
                if str(self._emby_server or "").lower() == "jellyfin"
                else "Emby"
            ),
            "server.addr": self._emby_host,
            "server.auth": ""
            if str(self._emby_server or "").lower() in ("trimemedia", "fntv")
            else self._emby_apikey,
            # web.enable：Web 前端注入总开关，改由各子开关 any 计算（参照
            # redwebsite/MoviePilot-Plugins 的处理方式），不再无条件写死 True。
            # 全部子开关关闭时自动为 False，与界面上的开关状态保持一致。
            "web.enable": bool(
                self._crx
                or self._actor_plus
                or self._fanart_show
                or self._external_player_url
                or self._danmaku
                or self._video_together
            ),
            "web.index": bool(
                Path(self.__config_path / "static" / "index.html").exists()
            ),
            "web.crx": bool(self._crx),
            "web.actor_plus": bool(self._actor_plus),
            "web.fanart_show": bool(self._fanart_show),
            "web.danmaku": bool(self._danmaku),
            "web.external_player_url": bool(self._external_player_url),
            "web.video_together": bool(self._video_together),
            # alist_strm 子系统：官方 v0.2.4 example 默认 enable/proxy 均为 True，
            # 而少爷现网实际为 False（未使用 AlistStrm）。插件表单无对应开关，
            # 这里显式固化为现网值，避免 config.yaml 重建后被 example 默认值带偏。
            "alist_strm.enable": False,
            "alist_strm.proxy": False,
            # web.custom 必须为 True：自定义注入（web.head 里的 emby-front-end-mod
            # 系列脚本）依赖它，若被 example 默认值 False 覆盖，前端增强模块会全部失效。
            "web.custom": True,
            # http_strm.enable：HTTP 类型 Strm 的 302 重定向总开关，
            # 由插件表单「HTTPStrm 重定向」开关控制（默认 True）。
            "http_strm.enable": bool(self._http_enable),
            # http_strm.proxy：是否允许流量经过媒体服务器（True 允许串流/转码，
            # False 仅直接播放），由插件表单「HTTPStrm 代理」开关控制（默认 False）。
            "http_strm.proxy": bool(self._http_proxy),
            # http_strm.final_url：先解析重定向链找到最终地址再返回，减少客户端
            # 跳转次数（公网播放场景需要），由插件表单「查找最终地址」开关控制。
            "http_strm.final_url": bool(self._http_final_url),
            # cache.enable：HTTPStrm 重定向内存缓存总开关，由插件表单
            # 「HTTPStrm 缓存」开关控制（默认 False，与上游 example 一致）。
            "cache.enable": bool(self._cache_enable),
            # cache.*_ttl：各类缓存有效期（Go duration 字串），由插件表单的
            # 四个输入框控制；已在 __pick_duration 校验过格式，非法值不会写到这里。
            # v0.2.6 起缓存有效期改为嵌套字段（旧的平铺 cache.*_ttl 已弃用）
            "cache.http_strm.ttl": self._cache_http_strm_ttl,
            "cache.alist_api.ttl": self._cache_alist_api_ttl,
            "cache.image.ttl": self._cache_image_ttl,
            "cache.subtitle.ttl": self._cache_subtitle_ttl,
            # http_strm.compatibility_mode：由插件表单「兼容模式」开关控制，
            # 默认 True。公开线上播放需要开启：关闭时 getFinalURL 用 HEAD
            # 请求，P115StrmHelper 的 /redirect 端点只允许 GET 会返回 405，
            # getFinalURL 把 405 当成"已到终点"原样返回局域网 STRM 地址，
            # 导致外网客户端无法播放、一直转圈。
            "http_strm.compatibility_mode": bool(self._http_compatibility),
            # 前缀列表必须过滤空行：_media_strm_path 为空或含空行时，
            # split("\n") 会产出 ['']，MediaWarp 会把它当成合法前缀，
            # 导致所有 HTTP 类型 Strm 都被误路由到 http_strm 规则下。
            "http_strm.prefix_list": [
                _line.strip()
                for _line in str(self._media_strm_path or "").split("\n")
                if _line.strip()
            ],
            "subtitle.enable": True,
            "subtitle.srt2ass": bool(self._srt2ass),
        }
        self.__modify_config(Path(self.__config_path / self.__config_filename), changes)

        Path(self.__config_path).mkdir(parents=True, exist_ok=True)
        Path(self.__logs_dir).mkdir(parents=True, exist_ok=True)

        # v0.2.4 从当前工作目录读取 config/config.yaml，必须显式指定 cwd，
        # 否则子进程找不到配置会立即退出（表现为进程 defunct 僵尸但日志显示启动成功）
        self.process = psutil.Popen([self.__mediawarp_path], cwd=str(self.__config_path.parent))

        if self.process.is_running():
            logger.info("MediaWarp 服务成功启动！")

    def __modify_config(self, config_path, modifications):
        """
        修改配置文件

        :param config_path: 配置文件路径
        :param modifications: 要修改的配置项字典
        :return: None
        """
        yaml = YAML()
        yaml.preserve_quotes = True
        yaml.indent(mapping=2, sequence=4, offset=2)

        def represent_bool(self, data):
            """
            将 Python bool 序列化为 YAML 大写 True/False 字符串

            :param data: 布尔值
            :return: YAML 标量节点
            """
            if data:
                return self.represent_scalar("tag:yaml.org,2002:bool", "True")
            else:
                return self.represent_scalar("tag:yaml.org,2002:bool", "False")

        RoundTripRepresenter.add_representer(bool, represent_bool)

        with open(config_path, "r", encoding="utf-8") as file:
            config = yaml.load(file)

        for key, value in modifications.items():
            keys = key.split(".")
            current = config
            for k in keys[:-1]:
                current = current.setdefault(k, {})
            current[keys[-1]] = value

        # 清理 v0.2.6 已弃用的平铺缓存字段，避免每次启动都产生弃用告警
        cache = config.get("cache")
        if cache is not None:
            for legacy_key in (
                "http_strm_ttl",
                "alist_api_ttl",
                "image_ttl",
                "subtitle_ttl",
            ):
                if legacy_key in cache:
                    del cache[legacy_key]

        with open(config_path, "w", encoding="utf-8") as file:
            yaml.dump(config, file)

    def __get_download_url(self):
        """
        获取二进制来源
        """
        return (
            f"docker.io/{self.__get_docker_repository()}:v{self.__mediawarp_version}"
        )

    def __get_docker_repository(self):
        """
        获取 MediaWarp 镜像仓库（上游 GitHub Release 已不可用，改从 Docker Hub 提取）
        """
        return "akimio/mediawarp"

    def __download_and_extract(self):
        """
        从 Docker Hub 镜像提取 MediaWarp 二进制
        """
        repository = self.__get_docker_repository()
        tag = f"v{self.__mediawarp_version}"
        temp_dir = tempfile.mkdtemp()

        try:
            Path(self.__config_path).mkdir(parents=True, exist_ok=True)

            logger.info(f"正在下载: {self.__get_download_url()}")
            token_response = requests.get(
                "https://auth.docker.io/token",
                params={
                    "service": "registry.docker.io",
                    "scope": f"repository:{repository}:pull",
                },
                proxies=settings.PROXY,
                timeout=30,
            )
            token_response.raise_for_status()
            token = token_response.json().get("token")
            if not token:
                raise RuntimeError("获取 Docker Hub 访问令牌失败")

            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": ", ".join(
                    [
                        "application/vnd.oci.image.index.v1+json",
                        "application/vnd.docker.distribution.manifest.list.v2+json",
                        "application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.v2+json",
                    ]
                ),
            }
            base_url = f"https://registry-1.docker.io/v2/{repository}"

            def fetch_manifest(reference: str):
                response = requests.get(
                    f"{base_url}/manifests/{reference}",
                    headers=headers,
                    proxies=settings.PROXY,
                    timeout=60,
                )
                response.raise_for_status()
                return response.json()

            manifest = fetch_manifest(tag)
            if "manifests" in manifest:
                machine = platform.machine().lower()
                if machine in ("arm64", "aarch64"):
                    architecture = "arm64"
                else:
                    architecture = "amd64"
                digest = None
                for item in manifest.get("manifests", []):
                    platform_info = item.get("platform") or {}
                    if (
                        platform_info.get("os") == "linux"
                        and platform_info.get("architecture") == architecture
                    ):
                        digest = item.get("digest")
                        break
                if not digest:
                    raise RuntimeError(
                        f"Docker 镜像中未找到 linux/{architecture} 平台清单"
                    )
                manifest = fetch_manifest(digest)

            logger.info("正在从镜像层提取 MediaWarp 二进制...")
            extracted = False
            layer_file = os.path.join(temp_dir, "layer.tar.gz")
            for layer in manifest.get("layers", []):
                digest = layer.get("digest")
                if not digest:
                    continue
                response = requests.get(
                    f"{base_url}/blobs/{digest}",
                    headers=headers,
                    proxies=settings.PROXY,
                    stream=True,
                    timeout=120,
                )
                response.raise_for_status()
                with open(layer_file, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                try:
                    with tarfile.open(layer_file, "r:*") as tar:
                        candidates = [
                            m
                            for m in tar.getmembers()
                            if m.isfile() and m.name.rsplit("/", 1)[-1] == "MediaWarp"
                        ]
                        if not candidates:
                            continue
                        source = tar.extractfile(candidates[0])
                        if source is None:
                            continue
                        with open(self.__mediawarp_path, "wb") as f:
                            shutil.copyfileobj(source, f)
                        Path(self.__mediawarp_path).chmod(0o755)
                        extracted = True
                        break
                except (tarfile.TarError, OSError):
                    continue
                finally:
                    if os.path.exists(layer_file):
                        os.remove(layer_file)

            if not extracted:
                raise RuntimeError("Docker 镜像层中未找到 MediaWarp 二进制")

            config_target = Path(self.__config_path / self.__config_filename)
            if not config_target.exists():
                bundled_config = Path(__file__).with_name("config.yaml.example")
                if bundled_config.exists():
                    shutil.copy2(bundled_config, config_target)
                    logger.info(f"示例配置文件已保存到 {config_target}")
                else:
                    logger.warning("未找到内置示例配置文件 config.yaml.example")

            with open(self.__mediawarp_version_path, "w", encoding="utf-8") as f:
                f.write(self.__mediawarp_version)
            logger.info(f"安装完成！MediaWarp 已安装到 {self.__mediawarp_path}")
        except Exception as e:
            logger.error(f"下载或解压 MediaWarp 失败: {e}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _schedule_start_service(self) -> bool:
        """登记延迟启动 MediaWarp 服务的一次性任务。

        插件启动早于宿主调度器初始化，此时调度器服务尚未注册，
        SDK 会抛出 RuntimeError，返回 False 交由调用方走本地线程兜底。
        """
        try:
            return bool(scheduler_sdk.add_plugin_once_job(
                self.__class__.__name__,
                "start_service",
                self.__run_service,
                "MediaWarp 启动服务",
                delay_seconds=2,
            ))
        except RuntimeError as e:
            logger.debug(f"MediaWarp：宿主调度器尚未初始化，无法登记启动任务：{e}")
            return False

    def _cancel_start_service(self) -> None:
        """取消尚未执行的服务启动任务。

        宿主停机顺序是先停调度器、再停插件，此时调度器服务已撤销注册，
        一次性任务也已随调度器清理，跳过即可，不再按错误上报。
        """
        try:
            scheduler_sdk.remove_plugin_once_job(self.__class__.__name__, "start_service")
        except RuntimeError as e:
            logger.debug(f"MediaWarp：宿主调度器已停止，跳过一次性任务清理：{e}")
        except Exception as e:
            logger.error(f"退出插件失败：{e}")

    def stop_service(self):
        """
        退出插件
        """
        self._cancel_start_service()
        try:
            if self.process and self.process.is_running():
                self.process.terminate()
        except Exception as e:
            logger.warning(f"终止 MediaWarp 进程失败：{e}")
        try:
            target = str(self.__mediawarp_path)
            for proc in psutil.process_iter(["pid", "cmdline", "status"]):
                try:
                    if (
                        proc.pid == os.getpid()
                        or proc.info.get("status") == psutil.STATUS_ZOMBIE
                    ):
                        continue
                    cmdline = proc.info.get("cmdline") or []
                    if cmdline and cmdline[0] == target:
                        proc.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except Exception as e:
            logger.warning(f"清理残留 MediaWarp 进程失败：{e}")
