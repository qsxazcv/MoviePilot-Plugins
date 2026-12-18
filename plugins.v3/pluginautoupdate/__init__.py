import asyncio
from datetime import datetime, timedelta
from threading import Lock, Thread
import re
import traceback

try:
    from version import APP_VERSION
except Exception:
    APP_VERSION = ""

import pytz
from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter

from app.sdk.config import settings
from app.sdk import scheduler as scheduler_sdk
from app.sdk.plugins import PluginManager
from app.application.plugin.catalog import get_plugin_catalog_query
from app.application.plugin.transaction import get_plugin_persistence
from app.runtime.loop import main_loop_registry
from app.db.oper.systemconfig import SystemConfigOper
from app.adapters.external.market import PluginHelper
from app.plugins import _PluginBase
from typing import Any, List, Dict, Tuple, Optional
from app.sdk.logging import logger
from app.schemas.types import SystemConfigKey
from app.schemas import NotificationType
from app.scheduler import Scheduler
from app.schemas.types import EventType
from app.sdk.events import eventmanager, Event

router = APIRouter()


class PluginAutoUpdate(_PluginBase):
    """插件更新管理器，负责检查、通知和执行插件更新。"""
    # 插件名称
    plugin_name = "插件更新管理"
    # 插件描述
    plugin_desc = "监测已安装插件，推送更新提醒，可配置自动更新"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/thsrite/MoviePilot-Plugins/main/icons/pluginupdate.png"
    # 插件版本
    plugin_version = "3.1.6"
    # 插件作者
    plugin_author = "thsrite"
    # 作者主页
    author_url = "https://github.com/thsrite/MoviePilot-Plugins"
    # 插件配置项ID前缀
    plugin_config_prefix = "pluginautoupdate_"
    # 加载顺序
    plugin_order = 97
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _enabled = False
    # 任务执行间隔
    _cron = None
    _onlyonce = False
    _update = False
    _notify = False
    _msgtype = None
    _update_ids = None
    _exclude_ids = None

    _plugin_version = None
    _disk_versions = None
    _update_lock = None
    _waiting_notified = None
    _waiting_updates_data_key = "waiting_updates"
    _manual_update_results_data_key = "manual_update_results"
    _manual_update_dedupe_seconds = 300

    def __init__(self):
        """初始化插件实例级运行状态，避免虚拟分身共享可变对象。"""
        super().__init__()
        self._update_ids = []
        self._exclude_ids = []
        self._plugin_version = {}
        self._update_lock = Lock()
        self._waiting_notified = set()

    def init_plugin(self, config: dict = None):
        """读取配置并启动插件更新检查任务。"""
        # 停止现有任务
        self.stop_service()

        if config:
            self._enabled = config.get("enabled")
            self._cron = config.get("cron")
            self._onlyonce = config.get("onlyonce")
            self._update = config.get("update")
            self._notify = config.get("notify")
            self._msgtype = config.get("msgtype")
            self._update_ids = config.get("update_ids")
            self._exclude_ids = config.get("exclude_ids")

        if self._enabled:
            if self._onlyonce:
                # 关闭一次性开关
                self._onlyonce = False
                self.update_config({
                    "onlyonce": self._onlyonce,
                    "cron": self._cron,
                    "enabled": self._enabled,
                    "update": self._update,
                    "notify": self._notify,
                    "msgtype": self._msgtype,
                    "update_ids": self._update_ids,
                    "exclude_ids": self._exclude_ids,
                })

                # 交给宿主调度器执行一次，避免自建调度器常驻线程
                if self._schedule_once_update():
                    logger.info("插件自动更新服务启动，立即运行一次")
                else:
                    logger.warning("插件自动更新：宿主调度器未运行，本次立即运行未提交")

    def _schedule_once_update(self) -> bool:
        """登记“立即运行一次”的一次性任务。

        插件启动早于宿主调度器初始化，此时调度器服务尚未注册，
        SDK 会抛出 RuntimeError，按未提交处理，避免影响插件加载。
        """
        try:
            return bool(scheduler_sdk.add_plugin_once_job(
                self.__class__.__name__,
                "update_once",
                self.plugin_update,
                "插件自动更新（立即运行一次）",
                delay_seconds=1,
                func_kwargs={"manual_once": True},
            ))
        except RuntimeError as err:
            logger.debug("插件自动更新：宿主调度器尚未初始化，无法登记一次性任务：%s", err)
            return False

    def _cancel_once_update(self) -> None:
        """取消尚未执行的“立即运行一次”任务。

        宿主停机顺序是先停调度器、再停插件，此时调度器服务已撤销注册，
        一次性任务也已随调度器清理，跳过即可，不再按错误上报。
        """
        try:
            scheduler_sdk.remove_plugin_once_job(self.__class__.__name__, "update_once")
        except RuntimeError as err:
            logger.debug("插件更新管理器：宿主调度器已停止，跳过一次性任务清理：%s", err)
        except Exception as err:
            logger.error("插件更新管理器退出失败：%s", err, exc_info=True)

    def get_service(self) -> List[Dict[str, Any]]:
        """注册插件自动更新的周期任务。"""
        if not self._enabled or not self._cron:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except Exception as err:
            logger.error(f"定时任务配置错误：{str(err)}")
            return []
        return [
            {
                "id": "PluginAutoUpdate.Cron",
                "name": "插件自动更新",
                "trigger": trigger,
                "func": self.plugin_update,
                "kwargs": {},
            }
        ]

    @eventmanager.register(EventType.PluginAction)
    def plugin_update(self, event: Event = None, manual_once: bool = False):
        """
        插件自动更新
        """
        if not self._enabled:
            logger.error("插件未开启")
            return

        update_forced: bool = False
        if event:
            event_data = event.event_data
            if not event_data or event_data.get("action") != "plugin_update":
                return
            logger.info("收到命令，开始插件更新 ...")
            update_forced = True

        if not self._update_lock.acquire(blocking=False):
            logger.warning("已有插件更新任务正在运行，本次跳过，避免重复更新和重复通知")
            if event:
                event_data = event.event_data
                if event_data and event_data.get("action") == "plugin_update":
                    self.post_message(channel=event_data.get("channel"),
                                      title="插件更新检查正在进行中",
                                      text="请稍后查看本次检查结果。",
                                      userid=event_data.get("user"))
            return

        logger.info("插件更新任务开始")
        try:
            self.__plugin_update(event=event, update_forced=update_forced, manual_once=manual_once)
        except Exception as err:
            logger.error(f"插件更新任务异常：{str(err)} - {traceback.format_exc()}")
        finally:
            self._update_lock.release()

    def __run_async_catalog_query(self, coroutine):
        """在同步插件任务中执行异步插件目录查询。

        插件任务运行在调度线程中，宿主数据库 worker 绑定主事件循环，
        因此必须把协程投递回主循环执行，不能自建事件循环或新线程，
        否则数据库 worker 会判定循环不匹配并拒绝任务。
        """
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        try:
            loop = main_loop_registry.require()
        except RuntimeError:
            loop = None

        if loop is not None and loop is not running_loop:
            return asyncio.run_coroutine_threadsafe(coroutine, loop).result()
        if running_loop is None:
            return asyncio.run(coroutine)
        # 已在主循环线程内，只能新建任务避免自等待死锁。
        return running_loop.create_task(coroutine)

    def __get_update_candidates(self):
        """获取宿主已按插件来源绑定收敛后的更新候选。"""
        try:
            candidates = self.__run_async_catalog_query(
                get_plugin_catalog_query().query(state="all", force=False)
            )
        except Exception as err:
            logger.error(f"获取宿主收敛插件候选失败，停止插件更新检查：{err}")
            return []
        logger.info(f"获取到 {len(candidates or [])} 个宿主收敛插件候选")
        return candidates or []

    def __get_bound_plugin_ids(self, plugin_ids):
        """批量读取已绑定可信在线来源的插件 ID。

        宿主对未绑定插件不会收敛跨库高版本，本插件需自行排除，
        避免「没有绑定库也提示升级」。
        """
        ids = [pid for pid in plugin_ids if pid]
        if not ids:
            return set()
        try:
            identities = self.__run_async_catalog_query(
                get_plugin_persistence().list_identities(ids)
            )
        except Exception as err:
            logger.error(f"读取插件来源绑定失败，本次不执行更新检查：{err}")
            return None
        return {
            str(identity.normalized_plugin_id).lower()
            for identity in (identities or [])
            if getattr(identity, "trusted_source_key", None)
        }

    @staticmethod
    def _version_tuple(raw: Any) -> Optional[Tuple[int, ...]]:
        """
        把插件版本号解析为可比较的数字元组。

        非数字段（如 v 前缀、rc 后缀）在遇到时截断，无法解析时返回 None 交由调用方跳过判断。
        """
        if raw is None:
            return None
        parts = []
        for token in str(raw).strip().lstrip("vV").split("."):
            digits = "".join(ch for ch in token if ch.isdigit())
            if not digits:
                break
            parts.append(int(digits))
        return tuple(parts) or None

    @classmethod
    def _is_not_newer(cls, target: Any, current: Any) -> bool:
        """
        判断目标版本是否并不高于现有版本，用于拦截无意义的重装。

        任一侧无法解析时返回 False，保持原有行为，避免误拦真正的升级。
        """
        target_tuple = cls._version_tuple(target)
        current_tuple = cls._version_tuple(current)
        if target_tuple is None or current_tuple is None:
            return False
        return target_tuple <= current_tuple

    def __get_installed_versions_on_disk(self, plugin_ids) -> Dict[str, Dict[str, Any]]:
        """
        读取插件身份表中已落盘的版本，作为内存版本的兜底事实来源。

        启动备份恢复可能把运行目录换回旧版本，而内存中的插件类未必与磁盘一致，
        这里以身份表记录的版本为准，读取失败时返回空映射而不影响本轮检查。
        """
        ids = [pid for pid in plugin_ids if pid]
        if not ids:
            return {}
        try:
            identities = self.__run_async_catalog_query(
                get_plugin_persistence().list_identities(ids)
            )
        except Exception as err:
            logger.warning(f"读取已安装插件版本失败，本次仅使用内存版本判断：{err}")
            return {}
        versions: Dict[str, Dict[str, Any]] = {}
        for identity in identities or []:
            key = str(getattr(identity, "normalized_plugin_id", "") or "").lower()
            if not key:
                continue
            versions[key] = {
                "plugin_id": getattr(identity, "plugin_id", None),
                "version": getattr(identity, "declared_version", None),
                "applied_at": getattr(identity, "payload_applied_at", None),
            }
        return versions

    def __get_current_version(self, plugin_id: str) -> Optional[str]:
        """
        返回插件当前实际版本：优先磁盘身份记录，缺失时回退到内存中已加载的版本。
        """
        record = (self._disk_versions or {}).get(str(plugin_id).lower()) or {}
        memory_versions = self._plugin_version or {}
        return record.get("version") or memory_versions.get(str(plugin_id))

    def __is_stale_memory_version(self, plugin_id: str, memory_version: Any) -> bool:
        """
        判断内存版本是否落后于磁盘记录，用于把陈旧版本纠正为磁盘事实。
        """
        record = (self._disk_versions or {}).get(str(plugin_id).lower()) or {}
        disk_version = record.get("version")
        if not disk_version or not memory_version:
            return False
        return self._is_not_newer(memory_version, disk_version) and not self._is_not_newer(
            disk_version, memory_version
        )

    def __plugin_update(self, event: Event = None, update_forced: bool = False, manual_once: bool = False):
        """按宿主收敛后的候选目录执行插件更新检查。"""
        # 已安装插件
        install_plugins = SystemConfigOper().get(SystemConfigKey.UserInstalledPlugins) or []

        # 使用宿主插件页已收敛的目录，避免跨来源同 ID 高版本绕过可信来源绑定
        online_plugins = self.__get_update_candidates()
        if not online_plugins:
            logger.error("未获取到宿主收敛插件候选，停止运行")
            return

        # 只提示绑定来源的插件：未绑定（无绑定库或仅本地）的插件不参与更新检查。
        # 宿主对未绑定插件不收敛跨库高版本，若在此再做同 ID 最大版本筛选，
        # 会把别的仓库高版本挑出来，因此先按绑定关系过滤。
        bound_ids = self.__get_bound_plugin_ids(
            [plugin.id for plugin in online_plugins]
        )
        if bound_ids is None:
            logger.error("插件来源绑定读取失败，跳过本次更新检查")
            return
        online_plugins = [
            plugin for plugin in online_plugins
            if str(plugin.id).lower() in bound_ids
        ]
        if not online_plugins:
            logger.info("没有已绑定来源的插件候选，跳过更新检查")
            return

        # 使用字典来存储每个插件的最大版本号
        max_versions = {}
        for plugin in online_plugins:
            if plugin.id not in max_versions or plugin.plugin_version > max_versions[plugin.id]:
                max_versions[plugin.id] = plugin.plugin_version
        # 根据最大版本号来筛选数据
        online_plugins = [plugin for plugin in online_plugins if
                          plugin.plugin_version == max_versions[plugin.id]]

        # 已安装插件版本
        self.__get_install_plugin_version()
        # 磁盘身份表记录的版本，用于纠正内存版本落后与无意义重装
        self._disk_versions = self.__get_installed_versions_on_disk(
            [plugin.id for plugin in online_plugins] + list(install_plugins)
        )

        # 系统运行的服务
        schedulers = Scheduler().list()
        running_scheduler = []
        for scheduler in schedulers:
            if scheduler.status == "正在运行":
                running_scheduler.append(scheduler.id)

        title = None
        manual_update_results = []
        current_system_version = self._get_current_system_version()
        # 支持更新的插件自动更新
        for plugin in online_plugins:
            # 只处理已安装的插件
            if str(plugin.id) in install_plugins:
                # 有更新 或者 本地未安装的
                if plugin.has_update or not plugin.installed:
                    # 已安装插件版本
                    install_plugin_version = self._plugin_version.get(str(plugin.id))
                    if not install_plugin_version or str(install_plugin_version) == "None":
                        continue

                    current_version = self.__get_current_version(plugin.id)
                    if self.__is_stale_memory_version(plugin.id, install_plugin_version):
                        # 内存版本落后于磁盘事实，说明运行目录已被写回旧版本，
                        # 此时按当前实际版本重装即可，不对外声称这是一次版本升级。
                        logger.warning(
                            f"插件 {plugin.plugin_name} 内存版本 {install_plugin_version} "
                            f"落后于磁盘版本 {current_version}，将按磁盘版本校正运行时"
                        )
                        install_plugin_version = current_version
                        plugin.has_update = True

                    if plugin.has_update and self._is_not_newer(
                            plugin.plugin_version, current_version
                    ):
                        # 目标版本不高于当前实际版本：无需重装，也不应发出更新通知
                        logger.info(
                            f"插件 {plugin.plugin_name} 当前版本 {current_version} "
                            f"已不低于目标版本 {plugin.plugin_version}，跳过更新"
                        )
                        continue

                    version_text = f"更新版本：v{install_plugin_version} -> v{plugin.plugin_version}"

                    # 自动更新
                    if self._update or update_forced:
                        # 判断是否是排除插件
                        if self._exclude_ids and str(plugin.id) in self._exclude_ids:
                            logger.info(f"插件 {plugin.plugin_name} 已被排除自动更新，跳过")
                            continue
                        # 判断是否是已选择插件
                        if self._update_ids and str(plugin.id) not in self._update_ids:
                            logger.info(f"插件 {plugin.plugin_name} 不在自动更新列表中，跳过")
                            continue
                        if not self._is_system_version_compatible(plugin, current_system_version):
                            waiting = self._build_waiting_update(plugin, install_plugin_version,
                                                                 current_system_version)
                            waiting["already_notified"] = self.__is_waiting_already_notified(waiting)
                            title = waiting["title"]
                            logger.warning(waiting["log"])
                            self.__send_waiting_notify(waiting)
                            manual_update_results.append(waiting)
                            continue
                        waiting_dedupe_key = None
                        waiting_entry = None
                        if self._get_system_version_requirement(plugin)[1]:
                            waiting_for_success = self._build_waiting_update(plugin, install_plugin_version,
                                                                              current_system_version)
                            waiting_dedupe_key = waiting_for_success.get("dedupe_key")
                            waiting_entry = self.__get_waiting_update(waiting_dedupe_key)
                        # 判断当前要升级的插件是否正在运行，正在运行则暂不更新
                        if plugin.id in running_scheduler:
                            msg = f"插件 {plugin.plugin_name} 正在运行，跳过自动升级，最新版本 v{plugin.plugin_version}"
                            logger.info(msg)
                            title = msg
                            continue
                        else:
                            # 下载安装
                            state, msg = PluginHelper().install(pid=plugin.id,
                                                                repo_url=plugin.repo_url)
                            # 安装失败
                            if not state:
                                waiting = self._build_waiting_update_from_install_message(
                                    plugin=plugin,
                                    install_plugin_version=install_plugin_version,
                                    current_system_version=current_system_version,
                                    install_message=msg
                                )
                                if waiting:
                                    waiting["already_notified"] = self.__is_waiting_already_notified(waiting)
                                    title = waiting["title"]
                                    logger.warning(waiting["log"])
                                    self.__send_waiting_notify(waiting)
                                    manual_update_results.append(waiting)
                                    continue
                                title = f"插件 {plugin.plugin_name} 更新失败"
                                logger.error(f"{title} {version_text}，原因：{msg}")
                            else:
                                title = f"插件 {plugin.plugin_name} 更新成功"
                                logger.info(f"{title} {version_text}")

                                if waiting_entry:
                                    self.__send_recovered_notify(plugin=plugin,
                                                                 install_plugin_version=install_plugin_version,
                                                                 waiting_entry=waiting_entry)
                                    self.__clear_waiting_update(waiting_dedupe_key)
                                else:
                                    self.__send_notify(title=title, plugin=plugin, version_text=version_text)

                                # 加载插件到内存
                                PluginManager().reload_plugin(plugin.id)
                                # 注册插件服务
                                Scheduler().update_plugin_job(plugin.id)
                                # 注册插件API
                                self.register_plugin_api(plugin.id)
                    else:
                        title = f"插件 {plugin.plugin_name} 有更新啦"
                        logger.info(f"{title} {version_text}")
                        self.__send_notify(title=title, plugin=plugin, version_text=version_text)

        # 重载插件管理器
        if (event or manual_once) and manual_update_results:
            event_data = event.event_data if event else None
            if event and (not event_data or event_data.get("action") != "plugin_update"):
                return
            reply_title, reply_text = self.__build_manual_update_reply(
                event_data=event_data or {},
                waiting_updates=manual_update_results,
                force_unchanged=bool(manual_once and all(
                    waiting.get("already_notified") for waiting in manual_update_results
                ))
            )
            post_kwargs = {
                "title": reply_title,
                "text": reply_text,
            }
            if event_data:
                post_kwargs["channel"] = event_data.get("channel")
                post_kwargs["userid"] = event_data.get("user")
            self.post_message(**post_kwargs)
            return

        if not title:
            logger.info("所有插件已是最新版本")
            if event:
                event_data = event.event_data
                if not event_data or event_data.get("action") != "plugin_update":
                    return
                self.post_message(channel=event.event_data.get("channel"),
                                  title="所有插件已是最新版本",
                                  userid=event.event_data.get("user"))

        else:
            if '正在运行，跳过自动升级' in title:
                if event:
                    event_data = event.event_data
                    if not event_data or event_data.get("action") != "plugin_update":
                        return
                    self.post_message(channel=event.event_data.get("channel"),
                                      title=title,
                                      userid=event.event_data.get("user"))

    @staticmethod
    def __format_manual_update_result(waiting: Dict[str, str]) -> str:
        return (
            f"{waiting.get('title')}\n"
            f"{waiting.get('version_text')}\n"
            f"要求：{waiting.get('system_requirement')}，"
            f"当前 MoviePilot：{waiting.get('current_system_version')}"
        )

    def __build_manual_update_reply(self, event_data: Dict[str, Any],
                                    waiting_updates: List[Dict[str, str]],
                                    force_unchanged: bool = False) -> Tuple[str, str]:
        if force_unchanged or self.__is_repeated_manual_update_result(event_data, waiting_updates):
            return "插件更新状态未变化", self.__format_manual_update_unchanged_summary(waiting_updates)
        return "插件更新任务完成", "\n\n".join(
            self.__format_manual_update_result(waiting)
            for waiting in waiting_updates
        )

    def __is_waiting_already_notified(self, waiting: Dict[str, str]) -> bool:
        dedupe_key = waiting.get("dedupe_key")
        if not dedupe_key:
            return False
        entry = self.__load_waiting_updates().get(dedupe_key) or {}
        return bool(entry.get("notified")) or dedupe_key in self._waiting_notified

    def __is_repeated_manual_update_result(self, event_data: Dict[str, Any],
                                           waiting_updates: List[Dict[str, str]]) -> bool:
        fingerprint = self.__manual_update_result_fingerprint(waiting_updates)
        if not fingerprint:
            return False
        scope = self.__manual_update_result_scope(event_data)
        now_ts = datetime.now(tz=pytz.timezone(settings.TZ)).timestamp()
        try:
            data = self.get_data(self._manual_update_results_data_key) or {}
        except Exception as err:
            logger.warning(f"读取手动插件更新结果记录失败：{str(err)}")
            data = {}
        if not isinstance(data, dict):
            data = {}
        entry = data.get(scope) or {}
        repeated = (
                entry.get("fingerprint") == fingerprint
                and now_ts - float(entry.get("last_seen_ts") or 0) <= self._manual_update_dedupe_seconds
        )
        data[scope] = {
            "fingerprint": fingerprint,
            "last_seen_ts": now_ts,
            "summary_count": len(waiting_updates),
        }
        try:
            self.save_data(self._manual_update_results_data_key, data)
        except Exception as err:
            logger.warning(f"保存手动插件更新结果记录失败：{str(err)}")
        return repeated

    @staticmethod
    def __manual_update_result_scope(event_data: Dict[str, Any]) -> str:
        return f"{event_data.get('channel') or '-'}:{event_data.get('user') or '-'}"

    @staticmethod
    def __manual_update_result_fingerprint(waiting_updates: List[Dict[str, str]]) -> str:
        items = []
        for waiting in waiting_updates:
            items.append("|".join([
                str(waiting.get("plugin_id") or ""),
                str(waiting.get("current_plugin_version") or ""),
                str(waiting.get("target_plugin_version") or ""),
                "waiting",
                str(waiting.get("system_requirement") or ""),
                str(waiting.get("current_system_version") or ""),
            ]))
        return "\n".join(sorted(items))

    @staticmethod
    def __format_manual_update_unchanged_summary(waiting_updates: List[Dict[str, str]]) -> str:
        count = len(waiting_updates)
        if count == 1:
            waiting = waiting_updates[0]
            return (
                "仍有 1 个插件暂缓更新：\n"
                f"{waiting.get('plugin_name')} "
                f"v{waiting.get('current_plugin_version')} -> v{waiting.get('target_plugin_version')}\n"
                f"要求 {waiting.get('system_requirement')}，"
                f"当前 {waiting.get('current_system_version')}"
            )
        lines = [f"仍有 {count} 个插件暂缓更新："]
        for index, waiting in enumerate(waiting_updates, start=1):
            lines.append(
                f"{index}. {waiting.get('plugin_name')} "
                f"v{waiting.get('current_plugin_version')} -> v{waiting.get('target_plugin_version')}"
            )
        lines.append("")
        lines.append("部分插件需升级 MoviePilot 后才能更新。")
        return "\n".join(lines)

    @staticmethod
    def _get_current_system_version() -> str:
        for attr in ("VERSION", "APP_VERSION", "FRONTEND_VERSION"):
            version = getattr(settings, attr, None)
            if version:
                return str(version)
        if APP_VERSION:
            return str(APP_VERSION)
        version_flag = str(getattr(settings, "VERSION_FLAG", "") or "")
        match = re.search(r"MoviePilot/([0-9][0-9A-Za-z.\-_]*)", version_flag)
        if match:
            return f"v{match.group(1)}"
        return ""

    @staticmethod
    def _normalize_version(version) -> List[int]:
        """提取版本号数字，用于比较 v2.13.16 与 2.13.17 这类格式。"""
        if not version:
            return []
        return [int(item) for item in re.findall(r"\d+", str(version))]

    @classmethod
    def _get_system_version_requirement(cls, plugin) -> Tuple[str, str]:
        """解析 MoviePilot 版本约束，兼容 2.13.17、>=2.13.17、>2.13.16 和提示文本。"""
        candidates = [
            str(getattr(plugin, "system_version", "") or "").strip(),
            str(getattr(plugin, "system_version_message", "") or "").strip(),
        ]
        for candidate in candidates:
            if not candidate:
                continue
            match = re.search(r"(>=|<=|>|<|==|=)\s*v?([0-9][0-9A-Za-z.\-_]*)", candidate)
            if match:
                operator = "==" if match.group(1) == "=" else match.group(1)
                return operator, match.group(2)
            match = re.search(r"v?([0-9]+(?:[.\-_][0-9A-Za-z]+)*)", candidate)
            if match:
                return ">=", match.group(1)
        return "", ""

    @staticmethod
    def _format_system_version_requirement(operator: str, version: str) -> str:
        if not version:
            return "当前 MoviePilot 版本不满足插件要求"
        return f"MoviePilot {operator or '>='} {version}"

    @classmethod
    def _compare_version(cls, current, required) -> int:
        current_parts = cls._normalize_version(current)
        required_parts = cls._normalize_version(required)
        length = max(len(current_parts), len(required_parts))
        current_parts += [0] * (length - len(current_parts))
        required_parts += [0] * (length - len(required_parts))
        if current_parts == required_parts:
            return 0
        return 1 if current_parts > required_parts else -1

    @classmethod
    def _is_system_version_compatible(cls, plugin, current_system_version) -> bool:
        if getattr(plugin, "system_version_compatible", None) is False:
            return False
        operator, required = cls._get_system_version_requirement(plugin)
        if not required:
            return True
        compare_result = cls._compare_version(current_system_version, required)
        if operator == ">":
            return compare_result > 0
        if operator == "<":
            return compare_result < 0
        if operator == "<=":
            return compare_result <= 0
        if operator == "==":
            return compare_result == 0
        return compare_result >= 0

    @classmethod
    def _build_waiting_update(cls, plugin, install_plugin_version, current_system_version,
                              system_version_requirement: str = None) -> Dict[str, str]:
        if system_version_requirement:
            operator, required = cls._get_system_version_requirement(
                type("PluginRequirement", (), {
                    "system_version": system_version_requirement,
                    "system_version_message": ""
                })()
            )
        else:
            operator, required = cls._get_system_version_requirement(plugin)
        requirement_text = cls._format_system_version_requirement(operator, required)
        current = str(current_system_version or "").lstrip("v")
        target = str(getattr(plugin, "plugin_version", "") or "").lstrip("v")
        current_plugin = str(install_plugin_version or "").lstrip("v")
        plugin_name = getattr(plugin, "plugin_name", getattr(plugin, "id", "未知插件"))
        plugin_id = getattr(plugin, "id", plugin_name)
        version_text = f"更新版本：v{current_plugin} -> v{target}"
        text = (
            f"检测到 {plugin_name} 新版本 v{target}，但该版本要求 {requirement_text}。\n\n"
            f"当前 MoviePilot 版本：{current}\n"
            f"当前插件版本：v{current_plugin}\n"
            f"待更新版本：v{target}\n\n"
            "已暂缓本次更新。MoviePilot 升级到兼容版本后，将在下次自动更新任务中继续更新。"
        )
        dedupe_requirement = f"{operator or '>='}{required}" if required else "incompatible"
        return {
            "title": f"插件更新暂缓：{plugin_name}",
            "text": text,
            "log": (
                f"插件 {plugin_name} 暂缓更新：v{current_plugin} -> v{target}，"
                f"要求 {requirement_text}，当前版本 {current}，等待 MoviePilot 版本兼容后自动更新"
            ),
            "dedupe_key": f"{plugin_id}:{target}:mp{dedupe_requirement}",
            "plugin_id": str(plugin_id),
            "plugin_name": str(plugin_name),
            "current_plugin_version": current_plugin,
            "target_plugin_version": target,
            "system_requirement": requirement_text,
            "current_system_version": current,
            "version_text": version_text,
        }

    @classmethod
    def _build_waiting_update_from_install_message(
            cls,
            plugin,
            install_plugin_version,
            current_system_version,
            install_message: str
    ) -> Optional[Dict[str, str]]:
        if not install_message:
            return None
        match = re.search(r"MoviePilot\s*版本\s*(>=|<=|>|<|==|=)\s*v?([0-9][0-9A-Za-z.\-_]*)",
                          str(install_message))
        if not match:
            return None
        operator = "==" if match.group(1) == "=" else match.group(1)
        return cls._build_waiting_update(
            plugin,
            install_plugin_version,
            current_system_version,
            system_version_requirement=f"{operator}{match.group(2)}"
        )

    @staticmethod
    def __now_text() -> str:
        return datetime.now(tz=pytz.timezone(settings.TZ)).strftime("%Y-%m-%d %H:%M:%S")

    def __load_waiting_updates(self) -> Dict[str, Dict[str, Any]]:
        try:
            data = self.get_data(self._waiting_updates_data_key) or {}
        except Exception as err:
            logger.warning(f"读取暂缓更新记录失败：{str(err)}")
            return {}
        if not isinstance(data, dict):
            return {}
        return data

    def __save_waiting_updates(self, updates: Dict[str, Dict[str, Any]]):
        try:
            self.save_data(self._waiting_updates_data_key, updates)
        except Exception as err:
            logger.warning(f"保存暂缓更新记录失败：{str(err)}")

    def __get_waiting_update(self, dedupe_key: str) -> Optional[Dict[str, Any]]:
        if not dedupe_key:
            return None
        return self.__load_waiting_updates().get(dedupe_key)

    def __clear_waiting_update(self, dedupe_key: str):
        if not dedupe_key:
            return
        updates = self.__load_waiting_updates()
        if dedupe_key in updates:
            updates.pop(dedupe_key, None)
            self.__save_waiting_updates(updates)
        self._waiting_notified.discard(dedupe_key)

    def __send_waiting_notify(self, waiting: Dict[str, str]):
        dedupe_key = waiting.get("dedupe_key")
        updates = self.__load_waiting_updates()
        now = self.__now_text()
        entry = updates.get(dedupe_key) or {}
        already_notified = bool(entry.get("notified")) or dedupe_key in self._waiting_notified
        entry.update({
            "plugin_id": waiting.get("plugin_id"),
            "plugin_name": waiting.get("plugin_name"),
            "current_plugin_version": waiting.get("current_plugin_version"),
            "target_plugin_version": waiting.get("target_plugin_version"),
            "system_requirement": waiting.get("system_requirement"),
            "first_system_version": entry.get("first_system_version") or waiting.get("current_system_version"),
            "last_system_version": waiting.get("current_system_version"),
            "first_seen": entry.get("first_seen") or now,
            "last_seen": now,
            "notified": bool(entry.get("notified")),
        })
        updates[dedupe_key] = entry
        self.__save_waiting_updates(updates)

        if already_notified:
            return
        if self._notify:
            mtype = NotificationType.Manual
            if self._msgtype:
                mtype = NotificationType.__getitem__(str(self._msgtype)) or NotificationType.Manual
            self.post_message(title=waiting["title"], mtype=mtype, text=waiting["text"])
            entry["notified"] = True
            entry["notified_at"] = now
            updates[dedupe_key] = entry
            self.__save_waiting_updates(updates)
            self._waiting_notified.add(dedupe_key)

    def __send_recovered_notify(self, plugin, install_plugin_version, waiting_entry: Dict[str, Any] = None):
        if not self._notify:
            return
        plugin_name = getattr(plugin, "plugin_name", getattr(plugin, "id", "未知插件"))
        target = str(getattr(plugin, "plugin_version", "") or "").lstrip("v")
        current_plugin = str(install_plugin_version or "").lstrip("v")
        current_system_version = self._get_current_system_version().lstrip("v")
        requirement = (waiting_entry or {}).get("system_requirement") or "MoviePilot 版本要求"
        first_system_version = (waiting_entry or {}).get("first_system_version")
        text = (
            f"{plugin_name} 已恢复更新并安装成功：v{current_plugin} -> v{target}\n\n"
            "之前因 MoviePilot 版本不兼容暂缓更新。\n"
            f"兼容要求：{requirement}\n"
            f"当前 MoviePilot 版本：{current_system_version}"
        )
        if first_system_version:
            text += f"\n首次暂缓时 MoviePilot 版本：{first_system_version}"
        mtype = NotificationType.Manual
        if self._msgtype:
            mtype = NotificationType.__getitem__(str(self._msgtype)) or NotificationType.Manual
        self.post_message(title=f"插件恢复更新成功：{plugin_name}", mtype=mtype, text=text)

    def __send_notify(self, title: str, plugin, version_text: str):
        # 发送通知
        if self._notify:
            mtype = NotificationType.Manual
            if self._msgtype:
                mtype = NotificationType.__getitem__(str(self._msgtype)) or NotificationType.Manual
            plugin_icon = plugin.plugin_icon
            if not str(plugin_icon).startswith("http"):
                plugin_icon = f"https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/{plugin_icon}"
            if plugin.history:
                for verison in plugin.history.keys():
                    if str(verison).replace("v", "") == str(plugin.plugin_version).replace("v", ""):
                        version_text += f"\n更新记录：{plugin.history[verison]}"
            self.post_message(title=title,
                              mtype=mtype,
                              text=version_text,
                              image=plugin_icon)

    def __get_install_plugin_version(self):
        """
        获取已安装插件版本
        """
        # 本地插件
        local_plugins = PluginManager().get_local_plugins()
        for plugin in local_plugins:
            self._plugin_version[plugin.id] = plugin.plugin_version

    def get_state(self) -> bool:
        """返回插件更新管理器是否启用。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件更新管理器的远程命令列表。"""
        return [{
            "cmd": "/plugin_update",
            "event": EventType.PluginAction,
            "desc": "插件更新",
            "category": "",
            "data": {
                "action": "plugin_update"
            }
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件更新管理器的 API 路由列表；本插件没有自定义 API。"""
        return []

    @staticmethod
    def register_plugin_api(plugin_id: str = None):
        """
        注册插件API（先删除后新增）
        """
        try:
            from app.api.endpoints.plugin import register_plugin_api as register_api

            register_api(plugin_id)
            return
        except Exception as err:
            logger.warning(f"调用系统插件API注册失败，尝试兼容注册：{err}")

        apis: List[Dict[str, Any]] = []
        for api in PluginManager().get_plugin_apis():
            if plugin_id in api.get("path"):
                apis.append(api)

        for api in apis:
            for r in router.routes:
                if r.path == api.get("path"):
                    router.routes.remove(r)
                    break
            route_api = dict(api)
            route_api.pop("allow_anonymous", None)
            route_api.pop("auth", None)
            router.add_api_route(**route_api)

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        # 编历 NotificationType 枚举，生成消息类型选项
        MsgTypeOptions = []
        for item in NotificationType:
            MsgTypeOptions.append({
                "title": item.value,
                "value": item.name
            })

        # 已安装插件
        local_plugins = PluginManager().get_local_plugins()
        # 编历 local_plugins，生成插件类型选项
        pluginOptions = []

        for plugin in local_plugins:
            if not plugin.installed:
                continue
            pluginOptions.append({
                "title": f"{plugin.plugin_name} v{plugin.plugin_version}",
                "value": plugin.id
            })
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled',
                                            'label': '启用插件',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce',
                                            'label': '立即运行一次',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'update',
                                            'label': '自动更新',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'notify',
                                            'label': '发送通知',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '监测周期',
                                            'placeholder': '5位cron表达式'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': False,
                                            'chips': True,
                                            'model': 'msgtype',
                                            'label': '消息类型',
                                            'items': MsgTypeOptions
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': True,
                                            'chips': True,
                                            'model': 'update_ids',
                                            'label': '更新插件',
                                            'items': pluginOptions
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': True,
                                            'chips': True,
                                            'model': 'exclude_ids',
                                            'label': '排除插件',
                                            'items': pluginOptions
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '已安装的插件自动更新最新版本。'
                                                    '如未开启自动更新则发送更新通知。'
                                                    '如更新插件正在运行，则本次跳过更新。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '所有已安装插件均会检查更新，发送通知。'
                                                    '更新插件/排除插件仅针对于自动更新场景。'
                                                    '如未选择更新插件，则默认为自动更新所有。'
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "update": False,
            "notify": False,
            "cron": "",
            "msgtype": "",
            "update_ids": [],
            "exclude_ids": [],
        }

    def get_page(self) -> List[dict]:
        """返回插件详情页面；配置页已包含全部管理信息。"""
        return []

    def stop_service(self):
        """
        退出插件
        """
        self._cancel_once_update()
