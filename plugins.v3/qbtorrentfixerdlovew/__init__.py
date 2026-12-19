from datetime import datetime, timedelta
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple

import pytz
import re
import time
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.schemas import ServiceInfo
from app.schemas.types import EventType, MessageType
from app.sdk.config import settings
from app.sdk.events import eventmanager, Event
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper


class QbTorrentFixerdlovew(_PluginBase):
    # 插件在界面中的展示名称
    plugin_name = "qBittorrent 混合种子修复 -dlovew"
    # 插件描述
    plugin_desc = (
        "定时扫描 qBittorrent 中因 MoviePilot 拆包只下载合集最后一集"
        "而处于混合状态的种子：只有在确认被取消的文件在磁盘上已有完整数据（校验通过）时"
        "才恢复文件优先级，否则保持种子暂停，避免把已入库的其它集重复下载一遍。"
    )
    # 插件图标
    plugin_icon = "Qbittorrent_A.png"
    # 插件版本，必须和 package.v3.json 中保持一致
    plugin_version = "3.1.3"
    # 作者信息
    plugin_author = "dlovew"
    author_url = "https://github.com/dlovew"
    # 配置项前缀，保持唯一
    plugin_config_prefix = "qbtorrentfixerdlovew_"
    # 插件加载顺序
    plugin_order = 50
    # 插件可见权限级别
    auth_level = 1

    # 临时调度器（「立即运行一次」使用）
    _scheduler = None
    # 线程锁
    _lock = None

    # 配置项
    _enabled = False
    _cron = "0 * * * *"
    _downloaders: List[str] = []
    _only_tag = ""
    _only_tracker = ""
    _notify_only = False
    _notify = True
    _onlyonce = False
    # 修复前先强制校验，确认被取消的文件在磁盘上是否已有完整数据
    _recheck_first = True
    # 校验后仍缺少数据时保持暂停，不启动种子，防止重复下载
    _keep_paused = True
    # 等待校验完成的最长时间（秒）
    _recheck_timeout = 90
    # 运行日志
    _message = "插件尚未初始化"
    _last_log: List[str] = []
    # 已确认缺少数据、等待人工处理的种子（避免每次扫描重复校验/重复通知）
    # 结构: {"下载器::hash": {"mixed": 被取消文件数, "status": 状态, "note": 说明}}
    _pending: Dict[str, Dict[str, Any]] = {}
    # 已处理的种子（展示在「数据」页）
    # 元素: {"name":..., "downloader":..., "mixed":被取消文件数, "total":文件总数, "fixed":是否已修复}
    _processed: List[Dict[str, Any]] = []

    def init_plugin(self, config: dict = None):
        self.stop_service()
        self._lock = RLock()
        config = config or {}
        self._enabled = config.get("enabled") or False
        self._cron = config.get("cron") or "0 * * * *"
        self._downloaders = config.get("downloaders") or []
        self._only_tag = config.get("only_tag") or ""
        self._only_tracker = config.get("only_tracker") or ""
        self._notify_only = config.get("notify_only") or False
        self._notify = config.get("notify", True)
        self._onlyonce = config.get("onlyonce") or False
        self._recheck_first = bool(config.get("recheck_first", True))
        self._keep_paused = bool(config.get("keep_paused", True))
        self._message = "插件已初始化，尚未运行过扫描。"
        self._last_log = []
        # 已处理历史从插件数据恢复，避免重启/重载后「数据」页丢失
        self._processed = self.get_data('processed') or []
        # 待处理种子的记忆，避免每次扫描对同一批缺失数据的种子反复校验
        pending = self.get_data('pending')
        self._pending = pending if isinstance(pending, dict) else {}

        # 「立即运行一次」：独立于「启用插件」，开关打开并保存后延迟 3 秒触发一次扫描，随后复位开关
        if self._onlyonce:
            logger.info("检测到「立即运行一次」，将延迟触发一次扫描")
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            self._scheduler.add_job(
                func=self.scan_and_fix,
                trigger="date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3),
                kwargs={"manual": True},
            )
            self._onlyonce = False
            self.update_config({
                "enabled": self._enabled,
                "cron": self._cron,
                "downloaders": self._downloaders,
                "only_tag": self._only_tag,
                "only_tracker": self._only_tracker,
                "notify_only": self._notify_only,
                "notify": self._notify,
                "onlyonce": False,
                "recheck_first": self._recheck_first,
                "keep_paused": self._keep_paused,
            })
            if self._scheduler.get_jobs():
                self._scheduler.print_jobs()
                self._scheduler.start()

    def get_state(self) -> bool:
        return self._enabled

    @property
    def service_infos(self) -> Optional[Dict[str, ServiceInfo]]:
        """
        获取可用的 qBittorrent 下载器服务
        未在配置中选择下载器时，默认使用全部已启用的 qBittorrent
        """
        helper = DownloaderHelper()
        # get_services 返回的是 {名称: ServiceInfo} 字典
        services = helper.get_services(
            type_filter="qbittorrent",
            name_filters=self._downloaders or None,
        )
        if not services:
            logger.warning("获取 qBittorrent 下载器实例失败，请检查下载器配置")
            return None

        active_services = {}
        for service_name, service_info in services.items():
            if not service_info.instance:
                logger.warning(f"下载器 {service_name} 实例不可用，已跳过")
            elif service_info.instance.is_inactive():
                logger.warning(f"下载器 {service_name} 未连接，请检查配置")
            else:
                active_services[service_name] = service_info

        if not active_services:
            logger.warning("没有已连接的 qBittorrent 下载器，请检查配置")
            return None

        return active_services

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [
            {
                "cmd": "/qbtorrentfixer_run",
                "event": EventType.PluginAction,
                "desc": "立即修复 qB 混合状态种子",
                "category": "插件命令",
                "data": {"action": "qbtorrentfixer_run"},
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        if not self.get_state():
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except Exception as e:  # noqa: BLE001
            logger.error(f"定时表达式无效：{str(e)}，已回退为每小时执行")
            trigger = CronTrigger.from_crontab("0 * * * *")
        return [
            {
                "id": f"{self.__class__.__name__}.Scan",
                "name": "qB 混合种子修复定时扫描",
                "trigger": trigger,
                "func": self.scan_and_fix,
                "kwargs": {},
            }
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        # 下载器配置读取失败不应让整个设置页无法打开，降级为空可选项
        try:
            downloader_items = [
                {"title": config.name, "value": config.name}
                for config in DownloaderHelper().get_configs().values()
                if config.type == "qbittorrent"
            ]
        except Exception as error:
            logger.warning(f"读取 qBittorrent 下载器配置失败: {error}")
            downloader_items = []
        return [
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
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "notify_only",
                                            "label": "仅通知不处理（只报告不修改）",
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
                                            "model": "notify",
                                            "label": "处理后发送通知",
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
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recheck_first",
                                            "label": "修复前先强制校验（识别磁盘上已有数据，避免误判为缺失）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "keep_paused",
                                            "label": "校验后仍缺数据则保持暂停（不启动种子，防止重复下载）",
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
                                        "component": "VSelect",
                                        "props": {
                                            "multiple": True,
                                            "chips": True,
                                            "clearable": True,
                                            "model": "downloaders",
                                            "label": "下载器（留空=全部已启用的 qBittorrent）",
                                            "items": downloader_items,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cron",
                                            "label": "定时扫描表达式（cron）",
                                            "placeholder": "0 * * * *",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "only_tag",
                                            "label": "仅处理带以下标签的种子（留空=不过滤）",
                                            "placeholder": "moviepilot",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "only_tracker",
                                            "label": "仅处理特定站点（tracker 域名，留空=全部）",
                                            "placeholder": "example.com,tracker.net",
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
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "onlyonce",
                                            "label": "立即运行一次（无需启用插件，保存后触发，运行完自动关闭）",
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
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "本插件会扫描选定的 qBittorrent 下载器（留空则为全部已启用的 qB），"
                                                    "找出处于「混合」状态（部分文件被取消）的种子。"
                                                    "修改文件优先级本身不会触发校验：qBittorrent 会把这些文件当作"
                                                    "「磁盘上没有数据」而重新下载。因此插件会先暂停种子并强制校验，"
                                                    "只有校验确认磁盘上已有完整数据时才恢复为正常状态（此时只做种、不下载）；"
                                                    "若校验后仍然缺数据，则默认保持暂停并通知，绝不会让种子开始重复下载。"
                                                    "关闭「强制校验」将回到旧行为（直接恢复全部文件，会重新下载）。"
                                                    "「立即运行一次」独立于「启用插件」，未启用插件时也可手动执行；"
                                                    "「启用插件」仅控制定时任务是否注册。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "cron": "0 * * * *",
            "downloaders": [],
            "only_tag": "",
            "only_tracker": "",
            "notify_only": False,
            "notify": True,
            "onlyonce": False,
            "recheck_first": True,
            "keep_paused": True,
        }

    def get_page(self) -> List[dict]:
        # 「数据」标签页：苹果风格分组列表，长名称两行截断、说明自动换行
        processed = [item for item in (self._processed or []) if isinstance(item, dict)]
        if not processed:
            return [
                {
                    "component": "div",
                    "props": {
                        "style": (
                            "display:flex;flex-direction:column;align-items:center;"
                            "justify-content:center;text-align:center;gap:6px;"
                            "padding:32px 20px;border-radius:18px;"
                            "background:rgba(128,128,128,0.08);"
                            "border:1px solid rgba(128,128,128,0.14)"
                        )
                    },
                    "content": [
                        {
                            "component": "div",
                            "props": {
                                "class": "text-high-emphasis",
                                "style": "font-size:15px;font-weight:600",
                            },
                            "text": "尚未处理过任何混合种子",
                        },
                        {
                            "component": "div",
                            "props": {
                                "class": "text-medium-emphasis",
                                "style": "font-size:12px",
                            },
                            "text": "点击下方「立即运行一次」开始扫描。",
                        },
                    ],
                }
            ]
        processed = sorted(processed, key=lambda x: str(x.get("time") or ""), reverse=True)
        # 苹果系统调色板：状态 -> (前景色, 胶囊背景色, 图标符号)
        status_styles = {
            "已修复": ("#30d158", "rgba(48, 209, 88, 0.16)", "✓"),
            "修复失败": ("#ff453a", "rgba(255, 69, 58, 0.16)", "×"),
            "待下载": ("#ff9f0a", "rgba(255, 159, 10, 0.16)", "↓"),
            "已跳过": ("#ff9f0a", "rgba(255, 159, 10, 0.16)", "–"),
            "校验中": ("#0a84ff", "rgba(10, 132, 255, 0.16)", "…"),
            "仅通知": ("#0a84ff", "rgba(10, 132, 255, 0.16)", "i"),
        }
        default_style = ("#8e8e93", "rgba(142, 142, 147, 0.18)", "•")

        total = len(processed)
        fixed_count = sum(1 for item in processed if item.get("fixed"))
        pending_count = sum(
            1 for item in processed
            if str(item.get("status") or "") in ("待下载", "已跳过", "校验中")
        )

        def stat_tile(label: str, value: int, dot_color: str) -> dict:
            return {
                "component": "div",
                "props": {
                    "style": (
                        "flex:1 1 0;min-width:0;padding:12px 14px;border-radius:16px;"
                        "background:rgba(128,128,128,0.10);"
                        "border:1px solid rgba(128,128,128,0.16)"
                    )
                },
                "content": [
                    {
                        "component": "div",
                        "props": {
                            "style": (
                                "display:flex;align-items:center;gap:6px;"
                                "font-size:11px;letter-spacing:0.02em;line-height:1.3"
                            )
                        },
                        "content": [
                            {
                                "component": "span",
                                "props": {
                                    "style": f"color:{dot_color};font-size:8px;line-height:1",
                                },
                                "text": "●",
                            },
                            {
                                "component": "span",
                                "props": {"class": "text-medium-emphasis"},
                                "text": label,
                            },
                        ],
                    },
                    {
                        "component": "div",
                        "props": {
                            "class": "text-high-emphasis",
                            "style": (
                                "font-size:24px;font-weight:600;letter-spacing:-0.02em;"
                                "line-height:1.2;margin-top:5px;"
                                "font-variant-numeric:tabular-nums"
                            ),
                        },
                        "text": str(value),
                    },
                ],
            }

        rows = []
        for index, item in enumerate(processed):
            name = str(item.get("name") or "-")
            status = str(item.get("status") or ("已修复" if item.get("fixed") else "仅通知"))
            note = str(item.get("note") or "").strip()
            color, background, glyph = status_styles.get(status, default_style)
            row_style = "display:flex;align-items:flex-start;gap:12px;padding:14px 16px"
            if index > 0:
                row_style += ";border-top:1px solid rgba(128,128,128,0.14)"

            main_children = [
                {
                    "component": "div",
                    "props": {
                        "class": "text-high-emphasis",
                        "title": name,
                        "style": (
                            "font-size:15px;font-weight:600;letter-spacing:-0.01em;"
                            "line-height:1.42;overflow-wrap:anywhere;word-break:break-word;"
                            "display:-webkit-box;-webkit-line-clamp:2;"
                            "-webkit-box-orient:vertical;overflow:hidden"
                        ),
                    },
                    "text": name,
                },
                {
                    "component": "div",
                    "props": {
                        "class": "text-medium-emphasis",
                        "style": "font-size:12px;line-height:1.4;margin-top:5px",
                    },
                    "text": (
                        f"{item.get('downloader') or '-'} · "
                        f"被取消 {item.get('mixed')}/{item.get('total')}"
                    ),
                },
            ]
            if note:
                main_children.append({
                    "component": "div",
                    "props": {
                        "class": "text-medium-emphasis",
                        "style": (
                            "font-size:12px;line-height:1.45;margin-top:3px;"
                            "overflow-wrap:anywhere;word-break:break-word"
                        ),
                    },
                    "text": note,
                })

            rows.append({
                "component": "div",
                "props": {"style": row_style},
                "content": [
                    {
                        "component": "div",
                        "props": {
                            "style": (
                                "flex:0 0 36px;width:36px;height:36px;border-radius:10px;"
                                "display:flex;align-items:center;justify-content:center;"
                                f"background:{background};color:{color};"
                                "font-size:16px;font-weight:700;line-height:1;margin-top:1px"
                            )
                        },
                        "text": glyph,
                    },
                    {
                        "component": "div",
                        "props": {"style": "flex:1 1 auto;min-width:0"},
                        "content": main_children,
                    },
                    {
                        "component": "div",
                        "props": {
                            "style": (
                                "flex:0 0 auto;display:flex;flex-direction:column;"
                                "align-items:flex-end;gap:6px"
                            )
                        },
                        "content": [
                            {
                                "component": "span",
                                "props": {
                                    "style": (
                                        f"display:inline-block;padding:3px 10px;"
                                        f"border-radius:999px;background:{background};"
                                        f"color:{color};font-size:11px;font-weight:600;"
                                        "white-space:nowrap;line-height:1.5"
                                    )
                                },
                                "text": status,
                            },
                            {
                                "component": "span",
                                "props": {
                                    "class": "text-medium-emphasis",
                                    "style": (
                                        "font-size:11px;white-space:nowrap;line-height:1.3;"
                                        "opacity:0.65;font-variant-numeric:tabular-nums"
                                    ),
                                },
                                "text": str(item.get("time") or "-"),
                            },
                        ],
                    },
                ],
            })

        return [
            {
                "component": "div",
                "props": {
                    "style": (
                        "display:flex;align-items:flex-end;justify-content:space-between;"
                        "gap:12px;flex-wrap:wrap;margin-bottom:12px"
                    )
                },
                "content": [
                    {
                        "component": "div",
                        "content": [
                            {
                                "component": "div",
                                "props": {
                                    "class": "text-high-emphasis",
                                    "style": (
                                        "font-size:20px;font-weight:700;"
                                        "letter-spacing:-0.02em;line-height:1.25"
                                    ),
                                },
                                "text": "已处理混合种子",
                            },
                            {
                                "component": "div",
                                "props": {
                                    "class": "text-medium-emphasis",
                                    "style": "font-size:12px;margin-top:4px;line-height:1.4",
                                },
                                "text": f"按处理时间倒序 · 共 {total} 条记录",
                            },
                        ],
                    }
                ],
            },
            {
                "component": "div",
                "props": {
                    "style": (
                        "display:flex;gap:10px;margin-bottom:14px;flex-wrap:wrap"
                    )
                },
                "content": [
                    stat_tile("全部记录", total, "#8e8e93"),
                    stat_tile("已修复", fixed_count, "#30d158"),
                    stat_tile("待处理", pending_count, "#ff9f0a"),
                ],
            },
            {
                "component": "div",
                "props": {
                    "style": (
                        "border-radius:18px;background:rgba(128,128,128,0.08);"
                        "border:1px solid rgba(128,128,128,0.14);overflow:hidden;"
                        "box-shadow:0 10px 30px rgba(0,0,0,0.18)"
                    )
                },
                "content": rows,
            },
        ]

    def stop_service(self):
        """
        清理「立即运行一次」用到的临时调度器（基类要求的抽象方法）
        """
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                self._scheduler.shutdown(wait=False)
                self._scheduler = None
        except Exception:  # noqa: BLE001
            pass

    @eventmanager.register(EventType.PluginAction)
    def run_command(self, event: Event):
        # 供远程命令（微信/API）调用
        event_data = event.event_data or {}
        action = str(event_data.get("action") or "").lstrip("/")
        if action != "qbtorrentfixer_run":
            return
        # 远程命令为手动触发，同样不受「启用插件」限制
        self.scan_and_fix(manual=True)

    # ------------------------------------------------------------------ #
    # 核心逻辑
    # ------------------------------------------------------------------ #
    @staticmethod
    def __get_file_field(file_item, key: str, default=None):
        """
        兼容读取种子文件字段
        qbittorrent-api 返回的是 TorrentFile 对象，既支持 get() 也支持属性访问
        """
        try:
            value = file_item.get(key)
        except Exception:  # noqa: BLE001
            value = getattr(file_item, key, None)
        return default if value is None else value

    @classmethod
    def __get_file_id(cls, file_item) -> Optional[int]:
        """
        获取文件 ID，主程序统一使用 id 字段，缺失时回退 index
        """
        value = cls.__get_file_field(file_item, "id")
        if value is None:
            value = cls.__get_file_field(file_item, "index")
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def __get_file_priority(cls, file_item) -> int:
        """
        获取文件优先级，0 表示不下载
        """
        try:
            return int(cls.__get_file_field(file_item, "priority", 1))
        except (TypeError, ValueError):
            return 1

    @classmethod
    def __get_file_progress(cls, file_item) -> float:
        """
        获取文件完成进度（0~1），qBittorrent 按文件报告已拥有的数据比例
        """
        try:
            value = float(cls.__get_file_field(file_item, "progress", 0) or 0)
        except (TypeError, ValueError):
            return 0.0
        return min(max(value, 0.0), 1.0)

    @classmethod
    def __get_file_size(cls, file_item) -> int:
        """
        获取文件大小（字节）
        """
        try:
            return max(int(cls.__get_file_field(file_item, "size", 0) or 0), 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def __format_size(size: int) -> str:
        """
        将字节数格式化为可读文本
        """
        value = float(size or 0)
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024:
                return f"{value:.2f}{unit}"
            value /= 1024
        return f"{value:.2f}TB"

    @staticmethod
    def __is_paused_state(state: Any) -> bool:
        """
        判断种子是否处于暂停/停止状态（qB 4.x 为 pausedXX，qB 5.x 为 stoppedXX）
        """
        value = str(state or "").strip().lower()
        return value.startswith("paused") or value.startswith("stopped")

    def __wait_recheck(self, downloader, torrent_hash: str) -> Optional[Any]:
        """
        等待强制校验结束，返回校验完成后的种子信息；超时返回 None
        校验期间任何非 checking 状态都视为已结束（暂停中的种子校验后会回到 paused/stopped）
        """
        deadline = time.monotonic() + max(self._recheck_timeout, 0)
        while True:
            torrents, error = downloader.get_torrents(ids=[torrent_hash])
            if not error and torrents:
                state = str(torrents[0].get("state") or "").strip().lower()
                if not state.startswith("checking"):
                    return torrents[0]
            if time.monotonic() >= deadline:
                logger.warning(f"种子 {torrent_hash} 校验超时（{self._recheck_timeout}s），保持暂停")
                return None
            time.sleep(2)

    def __fix_mixed(self, downloader, torrent, torrent_hash: str, files,
                    all_ids: List[int], recheck: bool = True) -> Tuple[bool, str, str]:
        """
        安全修复单个混合种子，返回（是否已修复，状态，说明）

        关键点：qBittorrent 修改文件优先级不会自动校验磁盘数据，被重新选中的文件若没有完整数据，
        libtorrent 会直接当作缺失从头下载。因此这里先暂停并强制校验，确认数据完整才恢复正常，
        避免把已经入库的其它集重复下载一遍。

        :param recheck: 是否发起强制校验；False 表示上一轮已发起过校验，本轮只读取校验结果
        """
        # 1. 被取消的文件在磁盘上已有完整数据：直接恢复优先级不会产生任何下载
        missing = [
            item for item in files
            if self.__get_file_priority(item) == 0 and self.__get_file_progress(item) < 0.999
        ]

        if not recheck:
            # 上一轮校验超时，这里只等校验结果，不重复哈希同一批文件
            state = str(torrent.get("state") or "").strip().lower()
            if state.startswith("checking"):
                return False, "校验中", "强制校验仍在进行，下次扫描继续判断"
            if not missing:
                if downloader.set_files(torrent_hash=torrent_hash, file_ids=all_ids, priority=1):
                    downloader.start_torrents(ids=[torrent_hash])
                    return True, "已修复", "校验确认磁盘数据完整，未产生下载"
                return False, "修复失败", "文件优先级设置失败"
            need_bytes = sum(
                max(int(self.__get_file_size(item) * (1 - self.__get_file_progress(item))), 0)
                for item in missing
            )
            if self._keep_paused:
                return False, "待下载", f"校验后仍缺少 {self.__format_size(need_bytes)} 数据，已保持暂停防止重复下载"
            downloader.start_torrents(ids=[torrent_hash])
            return False, "已跳过", f"校验后仍缺少 {self.__format_size(need_bytes)} 数据，已跳过以免重复下载"

        if not missing:
            if downloader.set_files(torrent_hash=torrent_hash, file_ids=all_ids, priority=1):
                return True, "已修复", "被取消的文件在磁盘上已有完整数据，未产生下载"
            return False, "修复失败", "文件优先级设置失败"

        if not self._recheck_first:
            # 回退为旧行为：直接恢复优先级，缺失文件会被重新下载
            if downloader.set_files(torrent_hash=torrent_hash, file_ids=all_ids, priority=1):
                return True, "已修复", "未校验，已直接恢复全部文件（可能触发下载）"
            return False, "修复失败", "文件优先级设置失败"

        was_running = not self.__is_paused_state(torrent.get("state"))

        # 2. 先暂停：避免恢复优先级或校验结束后立即开始下载
        if was_running and not downloader.stop_torrents(ids=[torrent_hash]):
            return False, "修复失败", "暂停种子失败，已放弃本次修复以免触发重复下载"

        # 3. 强制校验：让 qBittorrent 用磁盘上的实际数据核对，而不是直接判定为缺失
        if not downloader.recheck_torrents(ids=[torrent_hash]):
            if was_running and not self._keep_paused:
                downloader.start_torrents(ids=[torrent_hash])
            return False, "修复失败", "强制校验请求失败，未修改文件优先级"

        torrent_after = self.__wait_recheck(downloader, torrent_hash)
        files_after = downloader.get_files(torrent_hash) or files

        # 校验后重新统计仍被取消的文件还需要多少数据
        need_bytes = 0
        for item in files_after:
            if self.__get_file_priority(item) != 0:
                continue
            size = self.__get_file_size(item)
            need_bytes += max(int(size * (1 - self.__get_file_progress(item))), 0)

        if torrent_after is None:
            # 校验没在限定时间内结束，无法判断数据是否完整，保持暂停即可（不会下载）
            return False, "校验中", "强制校验未在限定时间内完成，种子已暂停"

        if need_bytes <= 0:
            # 校验确认磁盘数据完整，恢复正常后只会做种，不会下载
            if downloader.set_files(torrent_hash=torrent_hash, file_ids=all_ids, priority=1):
                if was_running:
                    downloader.start_torrents(ids=[torrent_hash])
                return True, "已修复", "校验确认磁盘数据完整，未产生下载"
            if was_running and not self._keep_paused:
                downloader.start_torrents(ids=[torrent_hash])
            return False, "修复失败", "校验通过但文件优先级设置失败"

        size_text = self.__format_size(need_bytes)
        if self._keep_paused:
            # 保持原文件选择不变（不选中缺失文件），并保持暂停，绝不触发下载
            return False, "待下载", (
                f"校验后仍缺少 {size_text} 数据，已保持暂停防止重复下载"
                "（手动启动会重新下载缺失文件）"
            )
        if was_running:
            downloader.start_torrents(ids=[torrent_hash])
        return False, "已跳过", f"校验后仍缺少 {size_text} 数据，已跳过以免重复下载"

    @staticmethod
    def __get_torrent_domains(torrent) -> set:
        """
        获取种子的 tracker 域名集合
        torrents_info 只返回当前生效的 tracker，做种完成时可能为空，
        此时回退到 qb 接口查询该种子的完整 tracker 列表
        """
        domains = set()

        def _add(url: str):
            if not url:
                return
            m = re.search(r"^(?:https?|udp)://([^:/]+)", str(url), re.IGNORECASE)
            if m:
                domains.add(m.group(1).lower())

        _add(torrent.get("tracker"))
        if not domains:
            try:
                # 回退：读取种子的全部 tracker
                trackers = torrent.trackers or []
                for tr in trackers:
                    _add(tr.get("url") if isinstance(tr, dict) else tr)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"获取种子 tracker 列表失败：{str(e)}")
        return domains

    def scan_and_fix(self, manual: bool = False):
        """
        扫描 qBittorrent 下载器，修复混合状态种子
        :param manual: 是否为手动触发（「立即运行一次」/远程命令），手动触发不受「启用插件」限制
        """
        with self._lock:
            logs: List[str] = [
                f"[开始] 扫描时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                f"{'（手动触发）' if manual else ''}"
            ]
            if not manual and not self.get_state():
                logs.append("[跳过] 插件未启用。")
                self._last_log = logs
                self._message = "插件未启用，已跳过。"
                logger.info(self._message)
                return

            service_infos = self.service_infos
            if not service_infos:
                msg = "未找到已连接的 qBittorrent 下载器，跳过本次扫描。"
                logs.append(f"[警告] {msg}")
                self._last_log = logs
                self._message = msg
                logger.warning(msg)
                return

            target_tags = {t.strip().lower() for t in self._only_tag.split(",") if t.strip()}
            target_trackers = [t.strip().lower() for t in self._only_tracker.split(",") if t.strip()]
            total_fixed = 0
            total_skipped = 0
            total_checked = 0
            # 本次扫描发现的混合种子（用于「数据」页展示与通知推送）
            mixed_torrents: List[Dict[str, Any]] = []
            # 需要推送通知的种子（已确认待处理的种子不重复推送，避免每小时刷屏）
            notify_torrents: List[Dict[str, Any]] = []
            # 本轮仍然混合的种子，用于清理已消失/不再混合的待处理记忆
            seen_mixed_keys = set()
            pending_before = dict(self._pending)

            logs.append(f"[信息] 发现 {len(service_infos)} 个可用 qBittorrent 下载器，"
                        f"标签过滤={self._only_tag or '无'}，站点过滤={self._only_tracker or '无'}")

            for name, service in service_infos.items():
                downloader = service.instance
                try:
                    # get_torrents() 返回 (list, error) 元组
                    torrents, error = downloader.get_torrents()
                except Exception as e:  # noqa: BLE001
                    logs.append(f"[错误] 读取下载器 {name} 种子列表失败：{str(e)}")
                    logger.error(f"读取下载器 {name} 种子列表失败：{str(e)}")
                    continue

                if error:
                    logs.append(f"[错误] 下载器 {name} 返回错误：{error}")
                    logger.error(f"下载器 {name} 返回错误：{error}")
                    continue
                if not torrents:
                    logs.append(f"[信息] 下载器 {name} 无种子。")
                    logger.info(f"下载器 {name} 无种子")
                    continue

                logs.append(f"[信息] 下载器 {name} 共 {len(torrents)} 个种子。")
                logger.info(f"下载器 {name} 共 {len(torrents)} 个种子，开始检查")

                for torrent in torrents:
                    t_hash = torrent.get("hash")
                    t_name = torrent.get("name", t_hash)
                    if not t_hash:
                        continue

                    # 标签过滤：qB 的 tags 是逗号分隔的字符串
                    if target_tags:
                        raw_tags = torrent.get("tags") or ""
                        if isinstance(raw_tags, str):
                            tags = {t.strip().lower() for t in raw_tags.split(",") if t.strip()}
                        else:
                            tags = {str(t).strip().lower() for t in raw_tags}
                        if not (target_tags & tags):
                            continue

                    # 站点过滤：匹配种子当前 tracker 的域名
                    if target_trackers:
                        domains = self.__get_torrent_domains(torrent)
                        if not any(tk in d for d in domains for tk in target_trackers):
                            continue

                    total_checked += 1

                    # 判定是否为「混合」状态：存在未选中的文件（priority == 0）
                    try:
                        files = downloader.get_files(t_hash) or []
                    except Exception as e:  # noqa: BLE001
                        logs.append(f"[错误] 读取种子 {t_name} 文件列表失败：{str(e)}")
                        logger.error(f"读取种子 {t_name} 文件列表失败：{str(e)}")
                        continue

                    if not files:
                        continue

                    # 单文件种子不存在「混合」概念，直接跳过
                    if len(files) <= 1:
                        continue

                    # 注意：priority 为 0 表示不下载，不能写成 `or 1`，
                    # 否则 0 会被判定为假值而被替换成 1，导致永远发现不了混合种子
                    all_ids = [self.__get_file_id(f) for f in files]
                    mixed_ids = [
                        self.__get_file_id(f)
                        for f in files
                        if self.__get_file_priority(f) == 0
                    ]

                    if None in all_ids:
                        logs.append(f"[跳过] {t_name} 文件列表缺少 id 字段，无法处理。")
                        logger.warning(f"种子 {t_name} 文件列表缺少 id 字段，无法处理")
                        continue

                    if not mixed_ids:
                        # 全部文件都在下载，属于正常状态
                        continue

                    if len(mixed_ids) == len(files):
                        # 所有文件都报告为未选中：更可能是下载器没返回文件优先级（各版本 qB 有差异），
                        # 按混合处理会误暂停正常种子，直接跳过更安全
                        logs.append(f"[跳过] {t_name} 全部文件均报告为未选中，"
                                    f"疑似读取不到文件优先级，已跳过以免误处理。")
                        logger.warning(f"种子 {t_name} 全部文件报告为未选中，疑似取不到文件优先级，已跳过")
                        continue

                    total_skipped += 1
                    mixed_size = sum(
                        self.__get_file_size(f) for f in files
                        if self.__get_file_priority(f) == 0
                    )
                    line = (f"[{name}] {t_name}（{len(mixed_ids)}/{len(files)} 个文件被取消，"
                            f"共 {self.__format_size(mixed_size)}）")
                    logs.append(f"[发现] {line}")
                    logger.info(f"发现混合状态种子：{line}")

                    record = {
                        "name": t_name,
                        "downloader": name,
                        "mixed": len(mixed_ids),
                        "total": len(files),
                        "fixed": False,
                        "status": "仅通知",
                        "note": "",
                        "time": datetime.now(tz=pytz.timezone(settings.TZ)).strftime("%Y-%m-%d %H:%M:%S"),
                    }

                    pending_key = f"{name}::{t_hash}"
                    seen_mixed_keys.add(pending_key)

                    if self._notify_only:
                        logs.append(f"[仅通知] {t_name} 未修改（仅通知不处理）。")
                        mixed_torrents.append(record)
                        notify_torrents.append(record)
                        continue

                    # 已确认缺少数据并暂停过的种子，不重复校验，避免每轮扫描反复哈希大文件
                    pending_item = self._pending.get(pending_key)
                    if not isinstance(pending_item, dict):
                        pending_item = {}
                    need_recheck = True
                    if pending_item.get("mixed") == len(mixed_ids):
                        if pending_item.get("status") != "校验中":
                            record["status"] = pending_item.get("status") or "待下载"
                            record["note"] = pending_item.get("note") or ""
                            logs.append(f"[跳过] {t_name} 已确认「{record['note']}」，未重复校验。")
                            mixed_torrents.append(record)
                            continue
                        # 上一轮校验超时：等校验结束后只按文件进度判断，不再重复发起校验
                        need_recheck = False

                    try:
                        fixed, status, note = self.__fix_mixed(
                            downloader, torrent, t_hash, files, all_ids, recheck=need_recheck
                        )
                    except Exception as e:  # noqa: BLE001
                        fixed, status, note = False, "修复失败", f"处理异常：{str(e)}"

                    record["fixed"] = fixed
                    record["status"] = status
                    record["note"] = note
                    if fixed:
                        total_fixed += 1
                        logs.append(f"[已修复] {t_name}（{note}）")
                        logger.info(f"已修复种子：{t_name}（{note}）")
                    else:
                        logs.append(f"[跳过] {t_name}：{note}")
                        logger.warning(f"未修复种子 {t_name}：{note}")
                        # 记录待处理状态，下一轮扫描直接跳过，不再暂停/校验同一颗种子
                        if status in ("待下载", "已跳过", "校验中"):
                            self._pending[pending_key] = {
                                "mixed": len(mixed_ids),
                                "status": status,
                                "note": note,
                            }
                    mixed_torrents.append(record)
                    notify_torrents.append(record)

            waiting_count = sum(1 for t in mixed_torrents if t.get("status") in ("待下载", "校验中"))
            summary = (f"[完成] 扫描 {len(service_infos)} 个下载器，"
                       f"过滤后检查 {total_checked} 个种子，"
                       f"发现 {total_skipped} 个混合种子，"
                       f"{'仅通知不处理' if self._notify_only else f'已修复 {total_fixed} 个'}"
                       + (f"，待处理 {waiting_count} 个（缺数据，已保持暂停）" if waiting_count else "")
                       + "。")
            logs.append(summary)
            self._last_log = logs
            self._message = summary

            # 清理不再混合或已消失的待处理记忆，剩余项持久化
            if self._pending:
                self._pending = {
                    key: value for key, value in self._pending.items()
                    if key in seen_mixed_keys
                }
            if self._pending or pending_before:
                self.save_data('pending', dict(self._pending))
            # 与历史合并去重后持久化，避免插件重启/重载后「数据」页丢失
            if mixed_torrents:
                history: List[Dict[str, Any]] = self.get_data('processed') or []
                index_map = {(h.get('name'), h.get('downloader')): i for i, h in enumerate(history)}
                for item in mixed_torrents:
                    key = (item.get('name'), item.get('downloader'))
                    if key in index_map:
                        history[index_map[key]] = item
                    else:
                        history.append(item)
                # 按时间倒序，仅保留最近 200 条
                history = sorted(history, key=lambda x: str(x.get('time') or ''), reverse=True)[:200]
                self._processed = history
                self.save_data('processed', history)
            else:
                self._processed = self.get_data('processed') or []
            logger.info(summary)

            if self._notify and notify_torrents:
                fixed_count = sum(1 for t in notify_torrents if t.get("fixed"))
                notify_lines = [
                    f"共处理 {len(notify_torrents)} 个混合种子"
                    + (f"（已修复 {fixed_count} 个）" if not self._notify_only else "（仅通知）") + "："
                ]
                for t in notify_torrents:
                    status = t.get("status") or ("已修复" if t.get("fixed") else "未处理")
                    line_text = (f"· {t.get('name')}（{status} | "
                                 f"{t.get('mixed')}/{t.get('total')} 文件被取消）")
                    if t.get("note"):
                        line_text += f"\n   {t.get('note')}"
                    notify_lines.append(line_text)
                self.post_message(
                    # 不传 mtype 时宿主按「无类型」处理，只会走管理员个人通知目标（通常只有 AppPush 一个渠道），
                    # 其它已启用的通知渠道会被静默过滤掉；插件消息统一声明为「插件」场景。
                    mtype=MessageType.Plugin,
                    title="qBittorrent 混合种子修复",
                    text="\n".join(notify_lines),
                )
