import hashlib
import os
import re
import time
from datetime import datetime, timedelta
from threading import Event
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from lxml import etree

from app.application.torrent.download import TorrentHelper
from app import schemas
from app.db.oper.site import SiteOper
from app.schemas import ServiceInfo
from app.schemas.types import EventType, MessageType
from app.sdk.config import settings
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.network import RequestUtils, SitesHelper
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper
from app.sdk.utilities import StringUtils

from .iyuu_helper import IyuuHelper


class IYUUAutoSeeddlovew(_PluginBase):
    # 插件名称
    plugin_name = "IYUU自动辅种 -dlovew"
    # 插件描述
    plugin_desc = "基于IYUU官方Api实现自动辅种，修复站点API缺少User-Agent导致的取种失败。"
    # 插件图标
    plugin_icon = "IYUU.png"
    # 插件版本
    plugin_version = "3.2.0"
    # 插件作者
    plugin_author = "dlovew"
    # 作者主页
    author_url = "https://github.com/dlovew"
    # 插件配置项ID前缀
    plugin_config_prefix = "iyuuautoseeddlovew_"
    # 加载顺序
    plugin_order = 17
    # 可使用的用户级别
    auth_level = 2

    # 私有属性
    _scheduler = None
    iyuu_helper = None
    # 开关
    _enabled = False
    _cron = None
    _skipverify = False
    _onlyonce = False
    _token = None
    _downloaders = []
    # 辅种下载器
    _auto_downloader = None
    # 自动分类
    _auto_category = False
    _sites = []
    # 站点用户ID缓存，按域名索引，取种需要
    _site_user_ids = {}
    # 已扫描种子的名称，按 info_hash 索引
    _hash_names = {}
    # 站点 RSS 的 rsskey 缓存，按域名索引
    _rss_keys = {}
    # 各站点可用的 API 端点，按域名索引；本次任务内失败的记为空，避免逐个种子重复试探
    _api_bases = {}
    # 站点账号级下载凭证缓存，按域名索引；站点检索命中不到旧种时复用
    _account_downhashes = {}
    _notify = False
    _nolabels = None
    _nopaths = None
    _labelsafterseed = None
    _categoryafterseed = None
    _addhosttotag = False
    _size = None
    _clearcache = False
    _auto_start = False
    # 退出事件
    _event = Event()
    # 种子链接xpaths
    _torrent_xpaths = [
        "//form[contains(@action, 'download.php?id=')]/@action",
        "//a[contains(@href, 'download.php?hash=')]/@href",
        "//a[contains(@href, 'download.php?id=')]/@href",
        "//a[@class='index'][contains(@href, '/dl/')]/@href",
    ]
    # 详情页取种时最多尝试的候选链接数
    _page_candidate_limit = 8
    # 待校全种子hash清单
    _recheck_torrents = {}
    _is_recheck_running = False
    # 已自动补发校验的种子hash，避免重复补发
    _auto_rechecked = set()
    # 本轮失败缓存，仅本次任务内跳过，下一轮重新尝试
    _error_caches = []
    # 辅种缓存，辅种成功的种子，可清除
    _success_caches = []
    # 失败缓存：hash -> {"expire": 过期时间戳, "tries": 已重试次数}，expire 为 0 表示永久失效
    _permanent_error_caches = {}
    # 取种链接获取失败的原因，供上层输出可排查的日志
    _enclosure_error = ""
    # 本轮已确认不可用的站点，本轮跳过其余候选，不判种子失效
    _site_down = set()
    # 退避重试间隔与最大次数：满次数才判失效
    _failed_cache_ttl = 3 * 24 * 3600
    _failed_cache_max_retries = 5
    # 辅种缓存最大保存条数，避免长期运行时配置缓存无限增长
    _seed_cache_max_items = 10000
    # 失败明细最多保留条数
    _fail_record_max_items = 200
    # 失败明细，供数据页展示
    _fail_records = []
    # 本轮各站点成功/失败计数
    _run_site_stats = {}
    # 本轮开始时间
    _run_started_at = None
    _run_start_ts = 0
    # 辅种计数
    total = 0
    realtotal = 0
    success = 0
    exist = 0
    fail = 0
    cached = 0

    def init_plugin(self, config: dict = None):
        self._error_caches = []
        self._success_caches = []
        self._permanent_error_caches = {}

        # 读取配置
        if config:
            self._enabled = config.get("enabled")
            self._skipverify = config.get("skipverify")
            self._onlyonce = config.get("onlyonce")
            self._cron = config.get("cron")
            self._token = config.get("token")
            self._downloaders = config.get("downloaders")
            self._auto_downloader = config.get("auto_downloader")
            self._sites = config.get("sites") or []
            self._notify = config.get("notify")
            self._nolabels = config.get("nolabels")
            self._nopaths = config.get("nopaths")
            self._labelsafterseed = config.get("labelsafterseed") if config.get("labelsafterseed") else "已整理,辅种"
            self._categoryafterseed = config.get("categoryafterseed")
            self._auto_category = config.get("auto_category")
            self._auto_start = config.get("auto_start")
            self._reuse_save_path = config.get("reuse_save_path", True)
            self._addhosttotag = config.get("addhosttotag")
            self._size = float(config.get("size")) if config.get("size") else 0
            self._clearcache = config.get("clearcache")
            self._permanent_error_caches = (
                {} if self._clearcache else self.__load_seed_cache(config.get("permanent_error_caches"))
            )
            self._error_caches = [] if self._clearcache else list(config.get("error_caches") or [])
            self._success_caches = [] if self._clearcache else list(config.get("success_caches") or [])
            self.__trim_seed_cache(self._permanent_error_caches)
            self.__trim_seed_cache(self._error_caches)
            self.__trim_seed_cache(self._success_caches)

            # 过滤掉已删除的站点
            all_sites = [site.id for site in SiteOper().list_order_by_pri()] + [site.get("id") for site in
                                                                                self.__custom_sites()]
            self._sites = [site_id for site_id in all_sites if site_id in self._sites]
            self.__update_config()

        # 停止现有任务
        self.stop_service()
        # 重新初始化运行期校验队列，避免类级字典跨插件重载残留。
        self._recheck_torrents = {}
        self._auto_rechecked = set()
        self._site_user_ids = {}
        self._hash_names = {}
        self._api_bases = {}
        self._account_downhashes = {}
        self._run_site_stats = {}
        self._run_started_at = None
        self._run_start_ts = 0
        # 失败明细持久化在插件数据中，重启后数据页仍可查看
        fail_records = self.get_data(key='fail_records') or []
        self._fail_records = fail_records if isinstance(fail_records, list) else []

        # 启动定时任务 & 立即运行一次
        if self.get_state() or self._onlyonce:
            self.iyuu_helper = IyuuHelper(token=self._token)
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)

            if self._onlyonce:
                logger.info(f"辅种服务启动，立即运行一次")
                self._scheduler.add_job(self.auto_seed, 'date',
                                        run_date=datetime.now(
                                            tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3)
                                        )
                # 关闭一次性开关
                self._onlyonce = False

            if self._clearcache:
                # 关闭清除缓存开关
                self._clearcache = False
            # 保存配置
            self.__update_config()

            # 追加种子校验服务
            self._scheduler.add_job(self.check_recheck, 'interval', minutes=3)
            # 启动服务
            self._scheduler.print_jobs()
            self._scheduler.start()

    @property
    def service_infos(self) -> Optional[Dict[str, ServiceInfo]]:
        """
        服务信息
        """
        if not self._downloaders:
            logger.warning("尚未配置下载器，请检查配置")
            return None

        services = DownloaderHelper().get_services(name_filters=self._downloaders)
        if not services:
            logger.warning("获取下载器实例失败，请检查配置")
            return None

        active_services = {}
        for service_name, service_info in services.items():
            if service_info.instance.is_inactive():
                logger.warning(f"下载器 {service_name} 未连接，请检查配置")
            else:
                active_services[service_name] = service_info

        if not active_services:
            logger.warning("没有已连接的下载器，请检查配置")
            return None

        return active_services

    @property
    def auto_service_info(self) -> ServiceInfo | None:
        """
        服务信息
        """
        if not self._auto_downloader:
            logger.debug("尚未配置主辅分离下载器，辅种不分离")
            return None

        service = DownloaderHelper().get_service(name=self._auto_downloader)
        if not service:
            logger.warning("获取主辅分离下载器实例失败，请检查配置")
            return None

        if service.instance.is_inactive():
            logger.warning(f"下载器 {service.name} 未连接，请检查配置")
            return None
        return service

    def get_state(self) -> bool:
        return True if self._enabled and self._cron and self._token and self._downloaders else False

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/clear_failures",
                "endpoint": self.clear_failures,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "清空辅种失败明细，不影响成功缓存与失败缓存"
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        if self.get_state():
            return [{
                "id": self.__class__.__name__,
                "name": "IYUU自动辅种服务 -dlovew",
                "trigger": CronTrigger.from_crontab(self._cron),
                "func": self.auto_seed,
                "kwargs": {}
            }]
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        # 站点的可选项（内置站点 + 自定义站点）
        customSites = self.__custom_sites()

        # 站点的可选项
        site_options = ([{"title": site.name, "value": site.id}
                         for site in SiteOper().list_order_by_pri()]
                        + [{"title": site.get("name"), "value": site.get("id")}
                           for site in customSites])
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
                                            'model': 'notify',
                                            'label': '发送通知',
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
                                            'model': 'clearcache',
                                            'label': '清除缓存后运行',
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
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'token',
                                            'label': 'IYUU Token',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '执行周期',
                                            'placeholder': '0 0 0 ? *'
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
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'clearable': True,
                                            'model': 'downloaders',
                                            'label': '下载器',
                                            'items': [{"title": config.name, "value": config.name}
                                                      for config in DownloaderHelper().get_configs().values()]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'clearable': True,
                                            'model': 'auto_downloader',
                                            'label': '主辅分离',
                                            'items': [{"title": config.name, "value": config.name}
                                                      for config in DownloaderHelper().get_configs().values()]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'size',
                                            'label': '辅种体积大于(GB)',
                                            'placeholder': '只有大于该值的才辅种'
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
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'model': 'sites',
                                            'label': '辅种站点',
                                            'items': site_options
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
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'nolabels',
                                            'label': '不辅种标签',
                                            'placeholder': '使用,分隔多个标签'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'labelsafterseed',
                                            'label': '辅种后增加标签',
                                            'placeholder': '使用,分隔多个标签,不填写则默认为(已整理,辅种)'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'categoryafterseed',
                                            'label': '辅种后增加分类',
                                            'placeholder': '设置辅种的种子分类'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'nopaths',
                                            'label': '不辅种数据文件目录',
                                            'rows': 3,
                                            'placeholder': '每一行一个目录'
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
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'addhosttotag',
                                            'label': '将站点名添加到标签中',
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
                                            'model': 'skipverify',
                                            'label': '跳过校验(仅QB有效)',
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
                                            'model': 'auto_start',
                                            'label': '自动开始(跳过校验有效)',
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
                                            'model': 'auto_category',
                                            'label': '分类复用(仅QB有效)',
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
                                            'model': 'reuse_save_path',
                                            'label': '沿用原种路径(仅QB有效)',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'props': {
                            'style': {
                                'margin-top': '12px'
                            },
                        },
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
                                            'type': 'error',
                                            'variant': 'tonal'
                                        },
                                        'content': [
                                            {
                                                'component': 'span',
                                                'text': '注意：详细配置说明和注意事项请参考：'
                                            },
                                            {
                                                'component': 'a',
                                                'props': {
                                                    'href': 'https://github.com/dlovew/MoviePilot-Plugins/tree/main/plugins.v3/iyuuautoseeddlovew/README.md',
                                                    'target': '_blank'
                                                },
                                                'content': [
                                                    {
                                                        'component': 'u',
                                                        'text': 'README'
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "skipverify": False,
            "onlyonce": False,
            "notify": False,
            "clearcache": False,
            "addhosttotag": False,
            "auto_category": False,
            "auto_start": False,
            "reuse_save_path": True,
            "cron": "",
            "token": "",
            "downloaders": [],
            "auto_downloader": "",
            "sites": [],
            "nopaths": "",
            "nolabels": "",
            "labelsafterseed": "",
            "categoryafterseed": "",
            "size": ""
        }

    def get_page(self) -> List[dict]:
        """
        拼装辅种数据页：运行统计、站点统计与失败明细
        """
        try:
            stats = self.get_data(key='last_run') or {}
            if not isinstance(stats, dict):
                stats = {}
            records = self._fail_records or self.get_data(key='fail_records') or []
            if not isinstance(records, list):
                records = []
            records = [item for item in records if isinstance(item, dict)]
            records = sorted(records, key=lambda item: str(item.get("time") or ""), reverse=True)

            def duration_text(seconds) -> str:
                try:
                    seconds = int(seconds or 0)
                except (TypeError, ValueError):
                    return "-"
                if seconds >= 3600:
                    return f"{seconds // 3600} 小时 {seconds % 3600 // 60} 分"
                if seconds >= 60:
                    return f"{seconds // 60} 分 {seconds % 60} 秒"
                return f"{seconds} 秒"

            def stat_card(label: str, value, color: str) -> dict:
                return {
                    "component": "VCol",
                    "props": {"cols": 6, "sm": 4, "md": 2},
                    "content": [{
                        "component": "VCard",
                        "props": {"variant": "tonal", "color": color, "class": "pa-3"},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption"}, "text": label},
                            {"component": "div", "props": {"class": "text-h6"},
                             "text": "-" if value is None else str(value)},
                        ],
                    }],
                }

            run_count = stats.get("run_count") or 0
            if stats:
                summary = (f"上次运行：{stats.get('start_time') or '-'} ~ {stats.get('end_time') or '-'}"
                           f"　耗时 {duration_text(stats.get('duration'))}　第 {run_count} 次运行")
            else:
                summary = "暂未运行过辅种任务，运行一次后可在此查看统计与失败明细。"

            blocks = [
                {"component": "VAlert",
                 "props": {"type": "info", "variant": "tonal", "title": "IYUU 自动辅种统计",
                           "text": summary}},
                {"component": "VRow", "props": {"class": "mt-3"}, "content": [
                    stat_card("可辅种总数", stats.get("total"), "primary"),
                    stat_card("实际检查", stats.get("realtotal"), "info"),
                    stat_card("成功", stats.get("success"), "success"),
                    stat_card("已存在", stats.get("exist"), "secondary"),
                    stat_card("失败", stats.get("fail"), "error"),
                    stat_card("缓存跳过", stats.get("cached"), "warning"),
                ]},
            ]

            # 缓存与运行期状态
            recheck_count = sum(len(items or []) for items in self._recheck_torrents.values())
            blocks.append({
                "component": "div",
                "props": {"class": "d-flex flex-wrap ga-2 my-3"},
                "content": [
                    {"component": "VChip", "props": {"size": "small", "variant": "tonal", "color": "success"},
                     "text": f"成功缓存 {len(self._success_caches)}"},
                    {"component": "VChip", "props": {"size": "small", "variant": "tonal", "color": "warning"},
                     "text": f"失败缓存 {len(self._permanent_error_caches)}"},
                    {"component": "VChip", "props": {"size": "small", "variant": "tonal", "color": "info"},
                     "text": f"待校验 {recheck_count}"},
                    {"component": "VChip", "props": {"size": "small", "variant": "tonal"},
                     "text": f"失败明细 {len(records)}"},
                ],
            })

            # 站点统计
            sites = stats.get("sites") if isinstance(stats.get("sites"), dict) else {}
            if sites:
                rows = []
                for name, value in list(sites.items())[:30]:
                    value = value if isinstance(value, dict) else {}
                    rows.append({
                        "component": "tr",
                        "content": [
                            {"component": "td", "text": str(name)},
                            {"component": "td", "text": str(value.get("success") or 0)},
                            {"component": "td", "text": str(value.get("fail") or 0)},
                        ],
                    })
                blocks.append({
                    "component": "VCard",
                    "props": {"variant": "outlined", "class": "mb-3 pa-3"},
                    "content": [
                        {"component": "div", "props": {"class": "text-subtitle-1 mb-2"},
                         "text": "站点统计（上次运行）"},
                        {"component": "VTable", "props": {"hover": True, "density": "compact"},
                         "content": [
                             {"component": "thead", "content": [{
                                 "component": "tr",
                                 "content": [
                                     {"component": "th", "text": "站点"},
                                     {"component": "th", "text": "成功"},
                                     {"component": "th", "text": "失败"},
                                 ],
                             }]},
                             {"component": "tbody", "content": rows},
                         ]},
                    ],
                })

            # 失败明细
            if not records:
                blocks.append({
                    "component": "VAlert",
                    "props": {"type": "success", "variant": "tonal",
                              "text": "暂无失败记录。取种失败或添加任务失败时会记录在这里。"},
                })
            else:
                rows = []
                for item in records[:80]:
                    item = item if isinstance(item, dict) else {}
                    hash_str = str(item.get("info_hash") or "")
                    title = str(item.get("title") or "")
                    seed_text = title or hash_str or "-"
                    reason = str(item.get("reason") or "未返回原因")
                    retry = str(item.get("retry") or "")
                    count = int(item.get("count") or 1)
                    if retry:
                        reason = f"{reason}（{retry}）"
                    if count > 1:
                        reason = f"{reason} ×{count}"
                    if item.get("permanent"):
                        reason = f"【永久失效】{reason}"
                    seed_cell = {"component": "td",
                                 "props": {"style": "white-space:normal;max-width:260px"},
                                 "content": [
                                     {"component": "div", "text": seed_text},
                                     {"component": "div",
                                      "props": {"class": "text-caption text-medium-emphasis"},
                                      "text": hash_str[:16] if title else ""},
                                 ]}
                    url = str(item.get("url") or "")
                    if url:
                        link_cell = {"component": "td", "content": [{
                            "component": "a",
                            "props": {"href": url, "target": "_blank",
                                      "rel": "noopener noreferrer"},
                            "text": "打开站点",
                        }]}
                    else:
                        link_cell = {"component": "td", "text": "-"}
                    rows.append({
                        "component": "tr",
                        "content": [
                            {"component": "td", "props": {"style": "white-space:nowrap"},
                             "text": str(item.get("time") or "-")},
                            {"component": "td", "text": str(item.get("site") or "-")},
                            seed_cell,
                            {"component": "td",
                             "props": {"style": "white-space:normal;max-width:320px"},
                             "text": reason},
                            link_cell,
                        ],
                    })
                title = f"失败记录（{len(records)}）"
                if len(records) > 80:
                    title += "，仅显示最近 80 条"
                blocks.append({
                    "component": "VCard",
                    "props": {"variant": "outlined", "class": "pa-3"},
                    "content": [
                        {"component": "div",
                         "props": {"class": "d-flex align-center justify-space-between mb-2"},
                         "content": [
                             {"component": "div", "props": {"class": "text-subtitle-1"}, "text": title},
                             {"component": "VBtn",
                              "props": {"size": "small", "color": "error", "variant": "text"},
                              "text": "清空失败记录",
                              "events": {"click": {
                                  "api": f"plugin/{self.__class__.__name__}/clear_failures",
                                  "method": "get",
                                  "params": {},
                              }}},
                         ]},
                        {"component": "div",
                         "props": {"class": "text-caption text-medium-emphasis mb-2"},
                         "text": "失败明细最多保留最近 200 条，同一站点同一 info_hash 只保留最新一条并累加次数。"},
                        {"component": "VTable", "props": {"hover": True, "density": "compact"},
                         "content": [
                             {"component": "thead", "content": [{
                                 "component": "tr",
                                 "content": [
                                     {"component": "th", "text": "时间"},
                                     {"component": "th", "text": "站点"},
                                     {"component": "th", "text": "种子"},
                                     {"component": "th", "text": "原因"},
                                     {"component": "th", "text": "链接"},
                                 ],
                             }]},
                             {"component": "tbody", "content": rows},
                         ]},
                    ],
                })

            return [{
                "component": "div",
                "props": {"style": "width:100%;box-sizing:border-box;padding:0.75rem 1.25rem;overflow-x:auto"},
                "content": blocks,
            }]
        except Exception as err:
            logger.error(f"拼装辅种数据页失败：{err}")
            return [{"component": "div", "text": "数据页加载失败，请查看插件日志"}]

    def clear_failures(self):
        """清空辅种失败明细，不影响成功缓存与失败缓存"""
        self._fail_records = []
        self.save_data(key='fail_records', value=[])
        return schemas.Response(success=True, message="失败记录已清空")

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "skipverify": self._skipverify,
            "onlyonce": self._onlyonce,
            "clearcache": self._clearcache,
            "cron": self._cron,
            "token": self._token,
            "downloaders": self._downloaders,
            "auto_downloader": self._auto_downloader,
            "sites": self._sites,
            "notify": self._notify,
            "nolabels": self._nolabels,
            "nopaths": self._nopaths,
            "labelsafterseed": self._labelsafterseed,
            "categoryafterseed": self._categoryafterseed,
            "addhosttotag": self._addhosttotag,
            "auto_category": self._auto_category,
            "auto_start": self._auto_start,
            "reuse_save_path": self._reuse_save_path,
            "size": self._size,
            "success_caches": self._success_caches,
            "error_caches": self._error_caches,
            "permanent_error_caches": self._permanent_error_caches
        })

    @staticmethod
    def __load_seed_cache(raw) -> dict:
        """
        读入失败缓存，结构为 hash→{"expire": 过期时间戳, "tries": 重试次数}；
        expire 为 0 表示永久失效。旧版永久禁用清单按永久处理，其余无法识别的条目丢弃重试。
        """
        cache = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                if not isinstance(value, dict) or "expire" not in value:
                    continue
                try:
                    expire = float(value["expire"] or 0)
                    tries = int(value.get("tries") or 0)
                except (TypeError, ValueError):
                    continue
                cache[str(key)] = {"expire": expire, "tries": max(tries, 0)}
        elif isinstance(raw, list):
            # 旧版只有永久失效清单，保持原有语义
            for item in raw:
                if item:
                    cache[str(item)] = {"expire": 0.0, "tries": 0}
        return cache

    def __trim_seed_cache(self, cache):
        """
        限制缓存条数，避免长期任务把配置缓存无限撑大；字典缓存优先淘汰最早过期的条目。
        """
        if not cache:
            return
        if isinstance(cache, dict):
            overflow = len(cache) - self._seed_cache_max_items
            if overflow <= 0:
                return
            expiring = sorted((entry.get("expire") or 0, key)
                              for key, entry in cache.items() if entry.get("expire"))
            for _, key in expiring[:overflow]:
                cache.pop(key, None)
            for key in list(cache)[:max(0, len(cache) - self._seed_cache_max_items)]:
                cache.pop(key, None)
            return
        unique_cache = []
        seen = set()
        for item in reversed(cache):
            if not item or item in seen:
                continue
            seen.add(item)
            unique_cache.append(item)
        unique_cache.reverse()
        cache[:] = unique_cache[-self._seed_cache_max_items:]

    def __append_seed_cache(self, cache, value: str, ttl: float = 0, tries: int = 0):
        """
        写入辅种缓存并保持上限，ttl 为 0 表示永久。
        """
        if not value:
            return
        if isinstance(cache, dict):
            cache[value] = {"expire": time.time() + ttl if ttl else 0.0, "tries": int(tries or 0)}
        elif value not in cache:
            cache.append(value)
        self.__trim_seed_cache(cache)

    @staticmethod
    def __cache_hit(cache, value: str) -> bool:
        """判断缓存是否命中，过期条目视为未命中。"""
        if not value:
            return False
        if isinstance(cache, dict):
            entry = cache.get(value)
            if not entry:
                return False
            expire = entry.get("expire") or 0
            return not expire or expire > time.time()
        return value in cache

    @staticmethod
    def __is_permanent_torrent_error(error_msg: Optional[str]) -> bool:
        """
        只有明确提示资源不存在才永久缓存；解析失败、流控、网络抖动都允许下一轮重试。
        """
        message = (error_msg or "").lower()
        return any(marker in message for marker in ("404", "not found"))

    @staticmethod
    def __is_transient_torrent_error(error_msg: Optional[str]) -> bool:
        """
        判断站点侧暂时异常：5xx、超时、连接失败与限流不代表种子失效。
        """
        message = (error_msg or "").lower()
        if any(marker in message for marker in ("timeout", "timed out", "connection", "ssl", "proxy", "429")):
            return True
        return bool(re.search(r"\b5\d\d\b", message))

    def __record_failure(self, info_hash: str, site_name: Optional[str], reason: str,
                         seed: Optional[dict] = None, site: Optional[dict] = None,
                         permanent: bool = False, retry: str = ""):
        """
        记录一条失败明细，同一站点同一 info_hash 只保留最新一条并累加次数
        """
        try:
            hash_str = str(info_hash or "").strip()
            if not hash_str:
                return
            name = str(site_name or "未知站点")
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            url = ""
            if seed and site:
                try:
                    url = self.__details_page_url(seed=seed, site=site)
                except Exception:
                    url = ""
            title = str(self._hash_names.get(hash_str) or "")[:100]
            record = {
                "key": f"{name}|{hash_str}",
                "time": now,
                "site": name,
                "info_hash": hash_str,
                "torrent_id": seed.get("torrent_id") if seed else "",
                "title": title,
                "reason": str(reason or "未返回原因")[:300],
                "url": url[:500],
                "permanent": bool(permanent),
                "retry": str(retry or ""),
            }
            existing = None
            for item in self._fail_records:
                if item.get("key") == record["key"]:
                    existing = item
                    break
            if existing:
                record["count"] = int(existing.get("count") or 0) + 1
                # 名称、链接与种子 ID 只在本次能取到时更新，避免覆盖历史有效信息
                for key in ("title", "url", "torrent_id"):
                    if not record.get(key) and existing.get(key):
                        record[key] = existing[key]
                self._fail_records.remove(existing)
            else:
                record["count"] = 1
            self._fail_records.append(record)
            self._fail_records = self._fail_records[-self._fail_record_max_items:]
            site_stat = self._run_site_stats.setdefault(name, {"success": 0, "fail": 0})
            site_stat["fail"] = int(site_stat.get("fail") or 0) + 1
        except Exception as err:
            logger.warning(f"记录辅种失败明细失败：{err}")

    def __save_fail_records(self):
        try:
            self.save_data(key='fail_records', value=self._fail_records[-self._fail_record_max_items:])
        except Exception as err:
            logger.warning(f"保存辅种失败明细失败：{err}")

    def __drop_failure_record(self, site_name: Optional[str], info_hash: str):
        """辅种成功后移除该站点该种子的失败明细，避免数据页残留已解决的问题"""
        key = f"{str(site_name or '未知站点')}|{info_hash}"
        self._fail_records = [
            item for item in self._fail_records
            if not isinstance(item, dict)
            or (item.get("key") or f"{str(item.get('site') or '未知站点')}|{item.get('info_hash')}") != key
        ]

    def __save_run_stats(self):
        """
        保存本轮辅种统计，供数据页展示
        """
        if not self._run_started_at:
            return
        try:
            previous = self.get_data(key='last_run') or {}
            if not isinstance(previous, dict):
                previous = {}
            sites = sorted(self._run_site_stats.items(),
                           key=lambda item: (-int((item[1] or {}).get("fail") or 0),
                                             -int((item[1] or {}).get("success") or 0)))
            stats = {
                "start_time": self._run_started_at.strftime("%Y-%m-%d %H:%M:%S"),
                "end_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "duration": int(time.time() - self._run_start_ts) if self._run_start_ts else 0,
                "run_count": int(previous.get("run_count") or 0) + 1,
                "total": self.total,
                "realtotal": self.realtotal,
                "success": self.success,
                "exist": self.exist,
                "fail": self.fail,
                "cached": self.cached,
                "sites": dict(sites[:50]),
                "fail_records": len(self._fail_records),
            }
            self.save_data(key='last_run', value=stats)
        except Exception as err:
            logger.warning(f"保存辅种统计失败：{err}")
        self.__save_fail_records()

    def __register_seed_failure(self, info_hash: str, site_name: Optional[str], reason: str,
                                domain: str = "", permanent: bool = False,
                                seed: Optional[dict] = None, site: Optional[dict] = None):
        """
        记录一次取种失败：资源缺失永久缓存，站点暂时异常只跳过本轮，其余按天退避重试。
        """
        self.fail += 1
        reason = (reason or "未返回原因").strip() or "未返回原因"
        name = site_name or "未知站点"
        if permanent or self.__is_permanent_torrent_error(reason):
            self.__append_seed_cache(self._permanent_error_caches, info_hash)
            self.__record_failure(info_hash, name, reason, seed=seed, site=site,
                                  permanent=True, retry="永久失效")
            logger.error(f"{name} 取种失败：{reason}（已按永久失效缓存）")
            return
        if self.__is_transient_torrent_error(reason):
            self.__append_seed_cache(self._error_caches, info_hash)
            self.cached += 1
            # 5xx 与限流多为整站问题，本轮跳过该站其余候选，避免逐个种子重复撞
            if domain and (re.search(r"\b5\d\d\b", reason) or "429" in reason):
                self._site_down.add(domain)
            self.__record_failure(info_hash, name, reason, seed=seed, site=site,
                                  retry="本轮跳过，下一轮重试")
            logger.error(f"{name} 取种失败：{reason}（本轮跳过，下一轮重试）")
            return
        entry = self._permanent_error_caches.get(info_hash) or {}
        if entry.get("expire") == 0:
            return
        tries = int(entry.get("tries") or 0) + 1
        if tries >= self._failed_cache_max_retries:
            self.__append_seed_cache(self._permanent_error_caches, info_hash)
            self.__record_failure(info_hash, name, reason, seed=seed, site=site,
                                  permanent=True, retry=f"第 {tries} 次，已判失效")
            logger.error(f"{name} 取种失败：{reason}（第 {tries} 次，已判失效）")
            return
        self.__append_seed_cache(self._permanent_error_caches, info_hash,
                                 self._failed_cache_ttl, tries)
        self.cached += 1
        self.__record_failure(info_hash, name, reason, seed=seed, site=site,
                              retry=f"第 {tries} 次，{self._failed_cache_ttl // 86400} 天后重试")
        logger.error(f"{name} 取种失败：{reason}"
                     f"（第 {tries} 次，{self._failed_cache_ttl // 86400} 天后重试）")

    def auto_seed(self):
        """
        开始辅种
        """
        if not self.iyuu_helper or not self.service_infos:
            return
        logger.info("开始辅种任务 ...")
        # 端点失败与 rsskey 缓存只在单次任务内有效，避免一次失败固化为长期失败
        self._api_bases = {key: value for key, value in self._api_bases.items() if isinstance(value, str)}
        self._rss_keys = {}
        # 本轮失败缓存只用于本轮内去重，下一轮重新给站点机会
        self._error_caches = []
        self._site_down = set()
        # 本轮统计起点
        self._run_started_at = datetime.now()
        self._run_start_ts = time.time()
        self._run_site_stats = {}

        # 计数器初始化
        self.total = 0
        self.realtotal = 0
        self.success = 0
        self.exist = 0
        self.fail = 0
        self.cached = 0
        # 扫描下载器辅种
        for service in self.service_infos.values():
            downloader = service.name
            downloader_obj = service.instance
            logger.info(f"开始扫描下载器 {downloader} ...")
            # 获取下载器中已完成的种子
            torrents = downloader_obj.get_completed_torrents()
            if torrents:
                logger.info(f"下载器 {downloader} 已完成种子数：{len(torrents)}")
            else:
                logger.info(f"下载器 {downloader} 没有已完成种子")
                continue
            hash_strs = []
            # 当前下载器中所有已完成种子
            completed_hashes_downloader = set()
            for torrent in torrents:
                if self._event.is_set():
                    logger.info(f"辅种服务停止")
                    self.__save_run_stats()
                    return
                # 获取种子hash
                hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
                completed_hashes_downloader.add(hash_str)
                # 记录种子名称，站点API按标题换取下载凭证时使用
                torrent_name = self.__get_torrent_name(torrent=torrent, dl_type=service.type)
                if hash_str and torrent_name:
                    self._hash_names[hash_str] = torrent_name
                if self.__cache_hit(self._error_caches, hash_str) \
                        or self.__cache_hit(self._permanent_error_caches, hash_str):
                    logger.info(f"种子 {hash_str} 辅种失败且已缓存，跳过 ...")
                    continue
                save_path = self.__get_save_path(torrent=torrent, dl_type=service.type)

                if self._nopaths and save_path:
                    # 过滤不需要转移的路径
                    nopath_skip = False
                    for nopath in self._nopaths.split('\n'):
                        if os.path.normpath(save_path).startswith(os.path.normpath(nopath)):
                            logger.info(f"种子 {hash_str} 保存路径 {save_path} 不需要辅种，跳过 ...")
                            nopath_skip = True
                            break
                    if nopath_skip:
                        continue

                # 获取种子标签
                torrent_labels = self.__get_label(torrent=torrent, dl_type=service.type)
                if torrent_labels and self._nolabels:
                    is_skip = False
                    for label in self._nolabels.split(','):
                        if label in torrent_labels:
                            logger.info(f"种子 {hash_str} 含有不辅种标签 {label}，跳过 ...")
                            is_skip = True
                            break
                    if is_skip:
                        continue
                # 体积排除辅种
                torrent_size = self.__get_torrent_size(torrent=torrent, dl_type=service.type) / 1024 / 1024 / 1024
                if self._size and torrent_size < self._size:
                    logger.info(f"种子 {hash_str} 大小:{torrent_size:.2f}GB，小于设定 {self._size}GB，跳过 ...")
                    continue
                # 拆包种子排除辅种
                if service.type == "qbittorrent":
                    if torrent.availability != -1 and torrent.availability < 1:
                        logger.info(f"种子 {hash_str} 下载不完整，跳过 ...")
                        continue
                    if torrent.total_size != torrent.completed:
                        logger.info(f"种子 {hash_str} 完成字节数与总体积不一致，跳过 ...")
                        continue
                category = self.__get_category(torrent=torrent, dl_type=service.type) if self._auto_category else None
                hash_strs.append({
                    "hash": hash_str,
                    "save_path": save_path,
                    "category": category or self._categoryafterseed
                })
            if hash_strs:
                logger.info(f"总共需要辅种的种子数：{len(hash_strs)}")
                # 分组处理，减少IYUU Api请求次数
                chunk_size = 200
                for i in range(0, len(hash_strs), chunk_size):
                    # 切片操作
                    chunk = hash_strs[i:i + chunk_size]
                    # 处理分组
                    self.__seed_torrents(hash_strs=chunk,
                                         service=service,
                                         completed_hashes_downloader=completed_hashes_downloader)
                # 触发校验检查
                logger.info(f"下载器 {downloader} 辅种全部完成。")
                self.check_recheck()
            else:
                logger.info(f"没有需要辅种的种子")

        # 保存缓存
        self.__update_config()
        # 保存本轮统计与失败明细
        self.__save_run_stats()
        # 发送消息
        if self._notify:
            if self.success or self.fail:
                self.post_message(
                    mtype=MessageType.SiteMessage,
                    title="【IYUU自动辅种任务完成】",
                    text=f"服务器返回可辅种总数：{self.total}\n"
                         f"实际可辅种数：{self.realtotal}\n"
                         f"已存在：{self.exist}\n"
                         f"成功：{self.success}\n"
                         f"失败：{self.fail}\n"
                         f"{self.cached} 条失败记录已加入缓存"
                )
        logger.info("辅种任务执行完成")

    def check_recheck(self):
        """
        定时检查下载器中种子是否校验完成，校验完成且完整的自动开始辅种
        """
        if not self._recheck_torrents:
            return
        if self._is_recheck_running:
            return
        self._is_recheck_running = True
        if self.auto_service_info:
            # 检查指定下载器
            self.check_recheck_service(self.auto_service_info)
            self._is_recheck_running = False
            return
        if not self.service_infos:
            return
        for service in self.service_infos.values():
            # 需要检查的种子
            self.check_recheck_service(service)
        self._is_recheck_running = False

    def check_recheck_service(self, service: ServiceInfo):
        """
        检查指定下载器中种子是否校验完成，校验完成且完整的自动开始辅种
        """
        # 需要检查的种子
        downloader = service.name
        downloader_obj = service.instance
        recheck_torrents = self._recheck_torrents.get(downloader) or []
        if not recheck_torrents:
            return
        logger.info(f"开始检查下载器 {downloader} 的校验任务 ...")
        # 获取下载器中的种子状态
        torrents, _ = downloader_obj.get_torrents(ids=recheck_torrents)
        if torrents:
            can_seeding_torrents = []
            need_recheck_torrents = []
            for torrent in torrents:
                # 获取种子hash
                hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
                if self.__can_seeding(torrent=torrent, dl_type=service.type):
                    can_seeding_torrents.append(hash_str)
                elif (service.type == "qbittorrent"
                      and torrent.get("state") in ("stoppedDL", "pausedDL")
                      and not torrent.get("progress")
                      and hash_str not in self._auto_rechecked):
                    # qBittorrent 5.3+ 的 WebAPI 移除了 skip_checking 参数，
                    # 跳过校验添加的种子不再被标记为已完成，而是停在未校验状态；
                    # 此处主动补发一次校验，校验完成后即可自动开始辅种
                    need_recheck_torrents.append(hash_str)
            if can_seeding_torrents:
                logger.info(f"共 {len(can_seeding_torrents)} 个任务校验完成，开始辅种 ...")
                # 开始任务
                downloader_obj.start_torrents(ids=can_seeding_torrents)
                # 去除已经处理过的种子
                self._recheck_torrents[downloader] = list(
                    set(recheck_torrents).difference(set(can_seeding_torrents)))
            if need_recheck_torrents:
                logger.info(f"共 {len(need_recheck_torrents)} 个任务未校验，自动补发校验 ...")
                self._auto_rechecked.update(need_recheck_torrents)
                downloader_obj.recheck_torrents(ids=need_recheck_torrents)
        elif torrents is None:
            logger.info(f"下载器 {downloader} 查询校验任务失败，将在下次继续查询 ...")
            return
        else:
            logger.info(f"下载器 {downloader} 中没有需要检查的校验任务，清空待处理列表 ...")
            self._recheck_torrents[downloader] = []

    def __seed_torrents(self, hash_strs: list, service: ServiceInfo, completed_hashes_downloader: set[str]):
        """
        执行一批种子的辅种，排除当前下载器全部已完成种子。

        :param hash_strs: 本批次参与查询的源种子。
        :param service: 当前扫描的下载器服务。
        :param completed_hashes_downloader: 当前下载器中所有的已完成种子
        """
        if not hash_strs:
            return
        logger.info(f"下载器 {service.name} 开始查询辅种，数量：{len(hash_strs)} ...")
        # 下载器中的本批次 Hashs
        hashs = [item.get("hash") for item in hash_strs]
        # 每个Hash的保存目录
        save_paths = {}
        save_category = {}
        for item in hash_strs:
            save_paths[item.get("hash")] = item.get("save_path")
            save_category[item.get("hash")] = item.get("category")
        # 查询可辅种数据
        seed_list, msg = self.iyuu_helper.get_seed_info(hashs)
        if not isinstance(seed_list, dict):
            # 判断辅种异常是否是由于Token未认证导致的，由于没有解决接口，只能从返回值来判断
            if self._token and msg == '请求缺少token':
                logger.warning(f'IYUU辅种失败，疑似站点未绑定插件配置不完整，请先检查是否完成站点绑定！{msg}')
            else:
                logger.warning(f"当前种子列表没有可辅种的站点：{msg}")
            return
        else:
            logger.info(f"IYUU返回可辅种数：{len(seed_list)}")
        # 遍历
        for current_hash, seed_info in seed_list.items():
            if not seed_info:
                continue
            seed_torrents = seed_info.get("torrent")
            if not isinstance(seed_torrents, list):
                seed_torrents = [seed_torrents]

            # 本次辅种成功的种子
            success_torrents = []

            for seed in seed_torrents:
                if not seed:
                    continue
                if not isinstance(seed, dict):
                    continue
                if not seed.get("sid") or not seed.get("info_hash"):
                    continue
                if seed.get("info_hash") in completed_hashes_downloader:
                    logger.info(f"{seed.get('info_hash')} 已在下载器中，跳过 ...")
                    continue
                if self.__cache_hit(self._success_caches, seed.get("info_hash")):
                    logger.info(f"{seed.get('info_hash')} 已处理过辅种，跳过 ...")
                    continue
                if self.__cache_hit(self._error_caches, seed.get("info_hash")) \
                        or self.__cache_hit(self._permanent_error_caches, seed.get("info_hash")):
                    logger.info(f"种子 {seed.get('info_hash')} 辅种失败且已缓存，跳过 ...")
                    continue
                # 添加任务 如果配置了主辅分离使用辅种下载器
                if self._auto_downloader:
                    success = self.__download_torrent(seed=seed,
                                                      service=self.auto_service_info,
                                                      save_path=save_paths.get(current_hash),
                                                      save_category=save_category.get(current_hash))
                else:
                    success = self.__download_torrent(seed=seed,
                                                      service=service,
                                                      save_path=save_paths.get(current_hash),
                                                      save_category=save_category.get(current_hash))
                if success:
                    success_torrents.append(seed.get("info_hash"))

            # 辅种成功的去重放入历史
            if len(success_torrents) > 0:
                self.__save_history(current_hash=current_hash,
                                    downloader=service.name,
                                    success_torrents=success_torrents)

        # 每个批次结束落盘一次失败明细，便于运行中查看数据页
        self.__save_fail_records()
        logger.info(f"下载器 {service.name} 辅种本批次完成")

    def __save_history(self, current_hash: str, downloader: str, success_torrents: []):
        """
        [
            {
                "downloader":"2",
                "torrents":[
                    "248103a801762a66c201f39df7ea325f8eda521b",
                    "bd13835c16a5865b01490962a90b3ec48889c1f0"
                ]
            },
            {
                "downloader":"3",
                "torrents":[
                    "248103a801762a66c201f39df7ea325f8eda521b",
                    "bd13835c16a5865b01490962a90b3ec48889c1f0"
                ]
            }
        ]
        """
        try:
            # 查询当前Hash的辅种历史
            seed_history = self.get_data(key=current_hash) or []

            new_history = True
            if len(seed_history) > 0:
                for history in seed_history:
                    if not history:
                        continue
                    if not isinstance(history, dict):
                        continue
                    if not history.get("downloader"):
                        continue
                    # 如果本次辅种下载器之前有过记录则继续添加
                    if str(history.get("downloader")) == downloader:
                        history_torrents = history.get("torrents") or []
                        history["torrents"] = list(set(history_torrents + success_torrents))
                        new_history = False
                        break

            # 本次辅种下载器之前没有成功记录则新增
            if new_history:
                seed_history.append({
                    "downloader": downloader,
                    "torrents": list(set(success_torrents))
                })

            # 保存历史
            self.save_data(key=current_hash,
                           value=seed_history)
        except Exception as e:
            logger.warning(str(e))

    def __download(self, service: ServiceInfo, content: bytes,
                   save_path: str, save_category: str, site_name: str) -> Tuple[Optional[str], bool]:

        torrent_tags = self._labelsafterseed.split(',')

        # 辅种 tag 叠加站点名
        if self._addhosttotag:
            torrent_tags.append(site_name)

        """
        添加下载任务
        :return: 任务标识与任务是否已提交到下载器；已提交但未取到标识时不应记入失败缓存
        """
        if service.type == "qbittorrent":
            # 生成随机Tag
            tag = StringUtils.generate_random_str(10)

            torrent_tags.append(tag)

            # 沿用原种保存路径：强制关闭 qB 自动种子管理(ATM)。
            # 开启自动分类管理时 ATM 会覆盖 save_path，辅种落到分类目录而非原种路径，
            # 原种文件不复用即表现为“文件丢失”。
            force_reuse = bool(self._reuse_save_path)
            result = service.instance.add_torrent(content=content,
                                                  download_dir=save_path,
                                                  is_paused=True,
                                                  tag=torrent_tags,
                                                  category=None if force_reuse else save_category,
                                                  is_skip_checking=self._skipverify,
                                                  ignore_category_check=not force_reuse)
            # 兼容宿主返回布尔值或 (是否添加, 任务标识列表) 两种形态
            if isinstance(result, tuple):
                added, torrent_ids = result
                added = bool(added)
            else:
                added, torrent_ids = bool(result), []
            if not added:
                logger.error(f"{service.name} 下载任务添加失败")
                return None, False
            # 优先使用添加响应里的任务标识，取不到再按临时标签查询
            torrent_hash = str(torrent_ids[0]) if torrent_ids else ""
            if not torrent_hash:
                torrent_hash = service.instance.get_torrent_id_by_tag(tags=tag)
            if not torrent_hash:
                logger.error(f"{service.name} 下载任务已添加，但获取任务信息失败！")
                # 任务已入库只是取不到标识，仍要删掉临时标签定义
                self.__drop_temp_tag(service.instance, service.name, "", tag)
                return None, True
            # 强制复用路径时分类未在添加时下发(ATM已关闭)，此处补设；
            # ATM 关闭下修改分类不会触发文件移动，save_path 保持不变
            if force_reuse and save_category:
                service.instance.set_torrent_category(hash_string=torrent_hash,
                                                      category=save_category)
            # 临时标签只用于定位本次添加的任务，定位完成后连同标签定义一起删除
            self.__drop_temp_tag(service.instance, service.name, torrent_hash, tag)
            return torrent_hash, True
        elif service.type == "transmission":
            # 添加任务
            torrent = service.instance.add_torrent(content=content,
                                                   download_dir=save_path,
                                                   is_paused=True,
                                                   labels=torrent_tags)
            if not torrent:
                return None, False
            return torrent.hashString, True

        logger.error(f"不支持的下载器：{service.type}")
        return None, False

    def __drop_temp_tag(self, instance, name: str, torrent_hash: str, tag: str) -> None:
        """
        摘除本次添加用的临时标签，无法定位任务时退化为仅删除全局标签定义
        """
        drop = getattr(instance, "delete_torrents_tag", None)
        if drop:
            attempts = ([{"ids": torrent_hash, "tag": tag}, {"ids": None, "tag": tag}]
                        if torrent_hash else [{"ids": None, "tag": tag}])
            for index, kwargs in enumerate(attempts):
                try:
                    if not drop(**kwargs):
                        continue
                except Exception as err:
                    logger.debug(f"{name} 摘除临时标签失败：{err}")
                    continue
                if index == 0 and torrent_hash:
                    # 宿主删定义的结果不参与返回值，补删一次确保定义落地删除
                    try:
                        drop(ids=None, tag=tag)
                    except Exception as err:
                        logger.debug(f"{name} 补删临时标签定义失败：{err}")
                return
            logger.warning(f"{name} 临时标签 {tag} 未能确认删除")
            return
        remove = getattr(instance, "remove_torrents_tag", None)
        if not remove:
            return
        try:
            if not remove(ids=torrent_hash, tag=tag):
                logger.warning(f"{name} 临时标签 {tag} 未能确认移除")
        except Exception as err:
            logger.debug(f"{name} 移除临时标签失败：{err}")

    def __download_torrent(self, seed: dict, service: ServiceInfo, save_path: str, save_category: str):
        """
        下载种子
        torrent: {
                    "sid": 3,
                    "torrent_id": 377467,
                    "info_hash": "a444850638e7a6f6220e2efdde94099c53358159"
                }
        """

        self.total += 1
        # 获取种子站点及下载地址模板
        site_url, download_page = self.iyuu_helper.get_torrent_url(seed.get("sid"))
        if not site_url or not download_page:
            # IYUU 缺少站点模板属于站点层面问题，不判种子失效
            self.__append_seed_cache(self._error_caches, seed.get("info_hash"))
            self.fail += 1
            self.cached += 1
            reason = f"IYUU 未返回该站点（sid={seed.get('sid')}）的下载模板"
            self.__record_failure(seed.get("info_hash"), "IYUU 站点未配置", reason,
                                  seed=seed, retry="站点模板缺失")
            logger.warning(f"{reason}，跳过：{seed.get('torrent_id')}")
            return False
        # 查询站点
        site_domain = StringUtils.get_url_domain(site_url)
        # 站点信息
        sites_helper = SitesHelper()
        site_info = sites_helper.get_indexer(site_domain)
        if not site_info or not site_info.get('url'):
            # 域名对不上时按 IYUU 站点信息兜底，站点改名换域名后无需改代码
            site_info = self.__get_site_by_iyuu(seed.get("sid"), sites_helper)
            if site_info and site_info.get('url'):
                # domain 键实为站点地址，按同口径归一后再作键使用
                site_domain = StringUtils.get_url_domain(site_info.get('domain') or site_info.get('url'))
                logger.debug(f"辅种站点按IYUU站点信息匹配：{site_domain}")
            else:
                site_info = None
        if not site_info or not site_info.get('url'):
            logger.debug(f"没有维护种子对应的站点：{site_url}")
            return False
        if self._sites and site_info.get('id') not in self._sites:
            logger.info("当前站点不在选择的辅种站点范围，跳过 ...")
            return False
        # 本轮已确认不可用（5xx、限流或流控）的站点，跳过其余候选，下一轮重新尝试
        if site_domain in self._site_down:
            logger.debug(f"{site_info.get('name')} 本轮已判定不可用，跳过剩余候选 ...")
            return False
        self.realtotal += 1
        # 查询hash值是否已经在下载器中
        downloader_obj = service.instance
        torrent_info, _ = downloader_obj.get_torrents(ids=[seed.get("info_hash")])
        if torrent_info:
            logger.info(f"{seed.get('info_hash')} 已在下载器中，跳过 ...")
            self.exist += 1
            self.__adopt_recheck_torrents(service=service, torrent=torrent_info[0])
            return False
        # 站点流控：本轮跳过，下一轮重新尝试
        check, checkmsg = sites_helper.check(site_domain)
        if check:
            logger.warning(checkmsg)
            self.__append_seed_cache(self._error_caches, seed.get("info_hash"))
            self.__record_failure(seed.get("info_hash"), site_info.get("name"),
                                  f"站点流控：{checkmsg}", seed=seed, site=site_info,
                                  retry="本轮跳过")
            self._site_down.add(site_domain)
            self.fail += 1
            self.cached += 1
            return False
        # 下载种子
        torrent_url, use_cookie = self.__get_download_url(seed=seed,
                                                          site=site_info,
                                                          base_url=download_page)
        if not torrent_url:
            # 拿不到取种链接通常与站点凭据或接口有关，按失败原因分类
            self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"),
                                         self._enclosure_error or "未获取到取种链接",
                                         domain=site_domain, seed=seed, site=site_info)
            return False
        # 详情页可能返回多条候选，逐个下载并校验 info_hash，只有一致才继续添加
        candidate_urls = torrent_url if isinstance(torrent_url, list) else [torrent_url]
        target_hash = str(seed.get("info_hash") or "").lower()
        if not target_hash:
            self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"),
                                         "缺少目标 info_hash，无法校验取种内容",
                                         domain=site_domain, seed=seed, site=site_info)
            return False
        content, error_msg, magnet_only = None, "", False
        for index, candidate_url in enumerate(candidate_urls):
            if index:
                logger.info(f"{site_info.get('name')} 换下一条候选取种：{index + 1}/{len(candidate_urls)}")
            # 强制使用Https
            if self.__need_https_param(candidate_url):
                candidate_url += ("&" if "?" in candidate_url else "?") + "https=1"
            # 下载种子文件
            _, candidate, _, _, msg = TorrentHelper().download_torrent(
                url=candidate_url,
                cookie=site_info.get("cookie") if use_cookie else None,
                ua=site_info.get("ua") or settings.USER_AGENT,
                referer=site_info.get("url"),
                proxy=site_info.get("proxy"))
            if isinstance(candidate, str):
                # 宿主把磁力链接放在 content 位置返回，没有文件清单无法复用原种文件
                magnet_only, error_msg = True, msg or error_msg
                continue
            if not candidate:
                error_msg = msg or error_msg
                continue
            if self.__torrent_info_hash(candidate) != target_hash:
                error_msg = "候选种子与目标 info_hash 不一致"
                continue
            content, torrent_url = candidate, candidate_url
            break
        if not content:
            if magnet_only:
                self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"),
                                             "只返回磁力链接，无法匹配原种文件清单",
                                             domain=site_domain, permanent=True,
                                             seed=seed, site=site_info)
            else:
                self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"),
                                             error_msg or "未返回取种内容", domain=site_domain,
                                             seed=seed, site=site_info)
            return False
        # 添加下载，辅种任务默认暂停
        logger.info(f"添加下载任务：{torrent_url} ...")
        download_id, added = self.__download(service=service,
                                             content=content,
                                             save_path=save_path,
                                             save_category=save_category,
                                             site_name=site_info.get("name"))
        if not download_id:
            if not added:
                self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"),
                                             f"{service.name} 拒绝添加任务", domain=site_domain,
                                             seed=seed, site=site_info)
            else:
                self.fail += 1
                # 任务已进入下载器只是未取到标识，交给下一轮的存在性检查兜底，不写缓存
                logger.warning(f"{site_info.get('name')} 辅种任务已添加但未取到标识，本条不写入失败缓存")
            return False
        self.success += 1
        site_stat = self._run_site_stats.setdefault(str(site_info.get("name") or "未知站点"),
                                                    {"success": 0, "fail": 0})
        site_stat["success"] = int(site_stat.get("success") or 0) + 1
        self.__drop_failure_record(site_info.get("name"), seed.get("info_hash"))
        # 成功后清掉失败记录，避免残留计数压缩后续重试次数
        self._permanent_error_caches.pop(seed.get("info_hash"), None)
        if seed.get("info_hash") in self._error_caches:
            self._error_caches.remove(seed.get("info_hash"))
        if service.type == "qbittorrent":
            if self._skipverify:
                if self._auto_start:
                    logger.info(f"{download_id} 跳过校验，开启自动开始，注意观察种子的完整性")
                    self.__add_recheck_torrents(service, download_id)
                else:
                    # 跳过校验
                    logger.info(f"{download_id} 跳过校验，请自行检查手动开始任务...")
            else:
                # 开始校验种子
                downloader_obj.recheck_torrents(ids=[download_id])
                self.__add_recheck_torrents(service, download_id)
        else:
            self.__add_recheck_torrents(service, download_id)
        # 下载成功
        logger.info(f"成功添加辅种下载，站点：{site_info.get('name')}，种子：{seed.get('info_hash')}")
        # 成功也加入缓存，有一些改了路径校验不通过的，手动删除后，下一次又会辅上
        self.__append_seed_cache(self._success_caches, seed.get("info_hash"))
        return True

    def __add_recheck_torrents(self, service: ServiceInfo, download_id: str):
        # 追加校验任务
        logger.info(f"添加校验检查任务：{download_id} ...")
        if not self._recheck_torrents.get(service.name):
            self._recheck_torrents[service.name] = []
        self._recheck_torrents[service.name].append(download_id)

    def __adopt_recheck_torrents(self, service: ServiceInfo, torrent: Any):
        """
        把此前已添加但未纳入校验轮询的辅种任务补回校验队列。
        仅按辅种标签认领，不触碰用户自行暂停的普通任务。
        """
        try:
            hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
            if not hash_str:
                return
            if hash_str in (self._recheck_torrents.get(service.name) or []):
                return
            seed_labels = {label.strip() for label in (self._labelsafterseed or "").split(",") if label.strip()}
            if not seed_labels:
                return
            if not seed_labels.intersection(self.__get_label(torrent=torrent, dl_type=service.type)):
                return
            if self.__is_seeding(torrent=torrent, dl_type=service.type):
                return
            logger.info(f"种子 {hash_str} 带辅种标签且未进入做种状态，补入校验队列 ...")
            self.__add_recheck_torrents(service, hash_str)
        except Exception as err:
            logger.warning(f"补登校验队列失败：{err}")

    @staticmethod
    def __is_seeding(torrent: Any, dl_type: str):
        """
        判断种子是否已完成下载（含做种中与已暂停的做种），无需再补校验
        """
        try:
            if dl_type == "qbittorrent":
                return torrent.get("state") in ("uploading", "stalledUP", "pausedUP",
                                                "stoppedUP", "queuedUP", "forcedUP")
            # 校验中不视为已做种，避免校验完成后无人开始
            return bool(torrent.percent_done == 1
                        and not getattr(torrent.status, "checking", False))
        except Exception as e:
            logger.warning(f"判断种子做种状态失败：{e}")
            return False

    @staticmethod
    def __get_hash(torrent: Any, dl_type: str):
        """
        获取种子hash
        """
        try:
            return torrent.get("hash") if dl_type == "qbittorrent" else torrent.hashString
        except Exception as e:
            logger.warning(str(e))
            return ""

    @staticmethod
    def __get_label(torrent: Any, dl_type: str):
        """
        获取种子标签
        """
        try:
            return [str(tag).strip() for tag in torrent.get("tags").split(',')] \
                if dl_type == "qbittorrent" else torrent.labels or []
        except Exception as e:
            logger.warning(str(e))
            return []

    @staticmethod
    def __get_category(torrent: Any, dl_type: str):
        """
        获取种子分类
        """
        try:
            return torrent.get("category") if dl_type == "qbittorrent" else None
        except Exception as e:
            logger.warning(str(e))
            return []

    @staticmethod
    def __can_seeding(torrent: Any, dl_type: str):
        """
        判断种子是否可以做种并处于暂停状态
        """
        try:
            return torrent.get("state") in ["pausedUP", "stoppedUP"] if dl_type == "qbittorrent" \
                else (torrent.status.stopped and torrent.percent_done == 1)
        except Exception as e:
            logger.warning(str(e))
            return False

    @staticmethod
    def __get_save_path(torrent: Any, dl_type: str):
        """
        获取种子保存路径
        """
        try:
            return torrent.get("save_path") if dl_type == "qbittorrent" else torrent.download_dir
        except Exception as e:
            logger.warning(str(e))
            return ""

    @staticmethod
    def __get_torrent_size(torrent: Any, dl_type: str):
        """
        获取种子大小 int bytes
        """
        try:
            return torrent.get("total_size") if dl_type == "qbittorrent" else torrent.total_size
        except Exception as e:
            logger.warning(str(e))
            return ""

    @staticmethod
    def __get_torrent_name(torrent: Any, dl_type: str):
        """
        获取种子名称
        """
        try:
            return torrent.get("name") if dl_type == "qbittorrent" else torrent.name
        except Exception as e:
            logger.warning(str(e))
            return ""

    @staticmethod
    def __api_user_agent(site: dict) -> str:
        """
        生成站点 API 请求使用的 User-Agent。

        高清杜比等站点的 API 没有 UA 时返回 405 / Browser access is blocked!，
        而 RequestUtils 一旦传了 headers 就会忽略 ua 参数，所以必须把 UA 写进
        headers。站点配置了非浏览器 UA 时继续沿用，否则使用插件标识。
        """
        ua = str(site.get("ua") or "").strip()
        if ua and not re.match(r"^(Mozilla|Opera|Chrome|Safari|Edge|Version)/", ua, re.IGNORECASE):
            return ua
        return "MoviePilot"

    @staticmethod
    def __need_https_param(url: str) -> bool:
        """
        判断下载链接是否需要追加 https=1

        带站点签名的链接追加参数后签名失效，站点会直接返回 404。

        :param url: 种子下载链接
        :return: 需要追加时返回 True
        """
        return not re.search(r"[?&]sign=", url or "", flags=re.IGNORECASE)

    def __get_download_url(self, seed: dict, site: dict, base_url: str) -> Tuple[Optional[Any], bool]:
        """
        按 IYUU 返回的下载地址模板拼装种子下载链接

        取种方式由模板形态决定，不判断站点域名，站点更换域名时无需改代码。

        :return: 下载链接（详情页取种时为候选列表）与下载时是否需要携带站点 Cookie
        """
        template = base_url or ""
        self._enclosure_error = ""
        if not template:
            self._enclosure_error = "未获取到站点的下载地址模板"
            logger.warning(f"未获取到站点 {site.get('name')} 的下载地址模板")
            return None, True
        # IYUU 声明的站点入口，API 类模板据此拼装，域名随 IYUU 站点列表更新
        iyuu_base_url = (self.iyuu_helper.get_torrent_url(seed.get("sid")) or (None, None))[0]
        iyuu_api_base = f"https://{str(iyuu_base_url).strip('/')}" if iyuu_base_url else ""

        def __placeholders(text: str) -> set:
            """
            模板中的占位符集合，裸占位符 {} 视为种子ID
            """
            return {found.strip("{}") or "id" for found in re.findall(r"\{\w*\}", text or "")}

        def __fill(values: dict) -> Tuple[str, set]:
            """
            替换已知占位符，返回链接与仍未填充的占位符
            """
            url = template.replace("id={}", "id={id}")
            # 这类模板只要 id 即可取种，整段丢弃
            url = url.replace("/{torrent_key}", "")
            if values.get("id"):
                url = url.replace("{}", str(values.get("id")))
            for key in ("id", "uid", "passkey", "hash", "downHash", "rsskey"):
                url = url.replace("{%s}" % key, str(values.get(key) or ""))
            return url, __placeholders(url)

        def __page_torrent_url():
            """
            从详情页面取种，返回候选列表，由调用方逐个校验 info_hash
            """
            return self.__get_torrent_urls_from_page(seed=seed, site=site), True

        def __get_token_enclosure(tid: str, apikey: str, token: str, path: str):
            """
            通过猪猪实验室接口换取种子签名下载链接
            """
            access_token = (apikey or "").strip() or (token or "").strip()
            if not access_token:
                self._enclosure_error = "站点存取令牌未配置"
                logger.error("站点存取令牌未配置")
                return None
            url = f"{iyuu_api_base}/{path.lstrip('/').replace('{}', str(tid))}"
            res = RequestUtils(
                headers={
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'User-Agent': self.__api_user_agent(site),
                    'Authorization': f'Bearer {access_token}'
                }
            ).post_res(url, json={})
            if not res:
                self._enclosure_error = f"下载链接接口无响应：{url}"
                logger.warning(f"站点获取签名下载链接失败：{tid}")
                return None
            try:
                return (res.json().get("data") or {}).get("url")
            except ValueError:
                self._enclosure_error = f"下载链接接口响应非 JSON（HTTP {res.status_code}）"
                logger.warning(f"站点获取签名下载链接失败，响应解析失败：{tid}")
                return None

        def __get_api_enclosure(tid: str, apikey: str, path: str):
            """
            对无占位符的 API 模板，用站点 apikey 换取种子下载链接
            """
            if not apikey:
                self._enclosure_error = "站点的apikey未配置"
                logger.error("站点的apikey未配置")
                return None
            site_key = site.get("domain") or site.get("url") or ""
            known_base = self._api_bases.get(site_key)
            if known_base is None and site_key in self._api_bases:
                # 本次任务内已确认该站点的 API 端点不可用，不再逐个种子重试
                self._enclosure_error = "本次任务内该站点 API 端点已确认不可用"
                return None
            # IYUU 的域名可能滞后于站点，失败时依次试 api 子域、注册域名与站点地址本身
            site_domain = self.__registered_domain(site.get("domain") or site.get("url") or "")
            site_host = urlparse(site.get("url") or "").hostname or ""
            api_bases = []
            for api_base in ([known_base] if known_base else []) + [iyuu_api_base,
                             f"https://api.{site_domain}" if site_domain else "",
                             f"https://{site_domain}" if site_domain else "",
                             f"https://{site_host}" if site_host else ""]:
                if api_base and api_base.rstrip("/").lower() not in [item.rstrip("/").lower() for item in api_bases]:
                    api_bases.append(api_base)
            for api_base in api_bases:
                # RequestUtils 传 headers 时会忽略 ua 参数，UA 必须写进 headers
                res = RequestUtils(headers={'Accept': 'application/json, text/plain, */*',
                                            'x-api-key': apikey,
                                            'User-Agent': self.__api_user_agent(site)}
                                   ).post_res(f"{api_base}/{path.lstrip('/')}", params={'id': tid})
                if not res:
                    self._enclosure_error = f"下载链接接口无响应：{api_base}"
                    logger.warning(f"获取种子下载链接失败：{tid}（{api_base}）")
                    continue
                try:
                    data = res.json().get("data")
                except ValueError:
                    self._enclosure_error = f"下载链接接口响应非 JSON（HTTP {res.status_code}）"
                    logger.warning(f"获取种子下载链接失败，响应解析失败：{tid}（{api_base}）")
                    continue
                if data:
                    self._api_bases[site_key] = api_base
                    return data
            self._api_bases[site_key] = None
            self._enclosure_error = self._enclosure_error or "站点接口未返回下载链接"
            return None

        try:
            placeholders = __placeholders(template)
            if "download-link" in template:
                # 用站点存取令牌换取签名下载链接
                return __get_token_enclosure(tid=seed.get("torrent_id"),
                                             apikey=site.get("apikey"),
                                             token=site.get("token"),
                                             path=template), True
            if not placeholders:
                # 没有占位符的模板是 API 端点，需要用站点 apikey 换取下载链接
                return __get_api_enclosure(tid=seed.get("torrent_id"),
                                           apikey=site.get("apikey"),
                                           path=template), True
            if "rsskey" in placeholders:
                # 用站点 RSS 的 rsskey 拼装下载链接，RSS 空白时从站点页面提取
                rsskey = self.__get_rss_key(site)
                if not rsskey:
                    logger.info(f"{site.get('name')} 取不到rsskey，回退详情页取种：{seed.get('torrent_id')}")
                    return __page_torrent_url()
                download_url, rest = __fill({"id": seed.get("torrent_id"), "rsskey": rsskey})
                if rest:
                    return __page_torrent_url()
                return urljoin(site.get('url') or "", download_url), True
            if placeholders & {"hash", "downHash"}:
                # 模板要求站点下载凭证，先用站点API换取，换到即免 Cookie 取种
                api_url = self.__get_downhash_torrent_url(seed=seed, site=site, base_url=template)
                if api_url:
                    return api_url, False
                if "uid" in placeholders:
                    # 退到站点用户ID + Cookie 取种，模板里空的凭证参数必须去掉
                    download_url, rest = __fill({"id": seed.get("torrent_id"),
                                                 "uid": self.__get_site_user_id(site),
                                                 "hash": "", "downHash": ""})
                    if not rest:
                        download_url = re.sub(r"[&?](?:downHash|hash)=", "", download_url, flags=re.IGNORECASE)
                        logger.info(f"{site.get('name')} 未取得下载凭证，改用站点用户ID取种：{seed.get('torrent_id')}")
                        return urljoin(site.get('url') or "", download_url), True
                return __page_torrent_url()
            if placeholders & {"sign", "cuhash", "authkey", "torrent_pass"}:
                # 模板带站点侧签名参数，本地生成不了，只能从详情页取种
                return __page_torrent_url()
            if "passkey" in placeholders and "download" not in template:
                # 非 download 形态的模板要带 passkey，而 v3 站点配置不保存 passkey，只能从详情页取种
                return __page_torrent_url()
            download_url, rest = __fill({
                "id": seed.get("torrent_id"),
                "uid": site.get("uid"),
                "passkey": site.get("passkey"),
            })
            if rest:
                self._enclosure_error = "当前站点的下载模板不支持，URL 转换失败"
                logger.warning(f"当前不支持该站点的辅助任务，Url转换失败：{seed}")
                return None
            download_url = re.sub(r"[&?](?:passkey|uid)=", "", download_url, flags=re.IGNORECASE)
            return urljoin(site.get('url') or "", download_url), True
        except Exception as e:
            self._enclosure_error = f"URL 转换失败：{e}"
            logger.warning(
                f"{site.get('name')} Url转换失败，{str(e)}：site_url={site.get('url')}，base_url={base_url}, seed={seed}")
            return self.__get_torrent_urls_from_page(seed=seed, site=site), True

    @staticmethod
    def __registered_domain(url: Optional[str]) -> str:
        """
        取注册域名，忽略协议与子域并保留多级公共后缀

        :param url: 站点地址、域名或站点标识
        :return: 注册域名，无法解析时为空字符串
        """
        labels = [label for label in re.sub(r"^https?://", "", (url or "").lower()).split("/")[0].split(".")
                  if label]
        # api./www. 是常见入口前缀，保留会让 api 子域兜底拼成 api.api.xxx
        while len(labels) > 1 and labels[0] in ("api", "www"):
            labels = labels[1:]
        if len(labels) < 2:
            return "".join(labels)
        # 二级公共后缀（com.cn / co.uk / com.au…）要多取一段，ccTLD 固定为两字母
        suffix = 3 if len(labels) >= 3 and len(labels[-1]) == 2 \
            and labels[-2] in ("com", "net", "org", "edu", "co") else 2
        return ".".join(labels[-suffix:])

    @classmethod
    def __domain_body(cls, url: Optional[str]) -> str:
        """
        取域名主体，忽略协议、子域和公共后缀，便于跨后缀匹配同一站点

        :param url: 站点地址、域名或站点标识
        :return: 归一化后的域名主体，无法解析时为空字符串
        """
        registered = cls.__registered_domain(url)
        return registered.rsplit(".", 1)[0] if "." in registered else registered

    def __get_site_by_iyuu(self, sid: Any, sites_helper: Any) -> Optional[dict]:
        """
        按 IYUU 站点信息匹配 MoviePilot 站点，站点名称不同也能对上

        依次比较注册域名、域名主体、IYUU 站点标识、站点昵称，命中需唯一。

        :param sid: IYUU 返回的站点 ID
        :param sites_helper: 站点助手
        :return: 命中的站点配置，未命中或命中不唯一时返回 None
        """
        meta = self.iyuu_helper.get_site_info(sid) or {}
        if not meta:
            return None
        indexers = sites_helper.get_indexers() or []
        base_url = meta.get("base_url") or ""
        slug = meta.get("site") or ""
        keys = {
            "domain": self.__domain_body(base_url),
            "slug": self.__domain_body(slug),
            "name": str(meta.get("nickname") or "").strip().lower(),
            "compact": self.__compact(slug),
        }
        for key, getter in (
                (keys["domain"], lambda site: self.__domain_body(site.get("domain"))),
                (keys["slug"], lambda site: self.__domain_body(site.get("domain"))),
                (keys["name"], lambda site: str(site.get("name") or "").strip().lower()),
                # 站点名常写成 M-Team 这类，去掉分隔符后与 IYUU 标识比对
                (keys["compact"], lambda site: self.__compact(site.get("name"))),
        ):
            if not key:
                continue
            matched = [site for site in indexers if getter(site) == key]
            if len(matched) == 1:
                logger.debug(f"辅种站点匹配：{meta.get('nickname')} {base_url} -> {matched[0].get('domain')}")
                return matched[0]
        return None

    @staticmethod
    def __compact(text: Optional[str]) -> str:
        """
        去掉分隔符并小写，用于站点名与 IYUU 站点标识的宽松比对

        :param text: 站点名或站点标识
        :return: 归一化后的文本
        """
        return re.sub(r"[^a-z0-9]", "", (text or "").lower())

    def __get_rss_key(self, site: dict) -> Optional[str]:
        """
        取站点的 rsskey：优先读配置的 RSS 链接，空白时从站点页面提取

        :param site: MoviePilot 维护的站点信息，需包含 rss、url
        :return: rsskey，取不到时返回 None
        """
        rssurl = site.get("rss") or ""
        for pattern in (r"/rss/\d+\.(\w+)", r"rsskey=(\w{8,})"):
            match = re.search(pattern, rssurl)
            if match:
                return match.group(1)
        domain = site.get("domain") or ""
        if domain and domain in self._rss_keys:
            return self._rss_keys.get(domain)
        site_url = (site.get("url") or "").rstrip("/")
        if not site_url:
            return None
        res = RequestUtils(cookies=site.get("cookie"),
                           ua=site.get("ua") or settings.USER_AGENT,
                           proxies=settings.PROXY if site.get("proxy") else None
                           ).get_res(url=f"{site_url}/")
        text = getattr(res, "text", "") or ""
        # 页面上的下载链接形如 torrents/download/123.<rsskey>
        for pattern in (r"/rss/\d+\.(\w+)", r"rsskey=(\w{8,})", r"download/\d+\.(\w{8,})"):
            match = re.search(pattern, text)
            if match:
                if domain:
                    self._rss_keys[domain] = match.group(1)
                return match.group(1)
        return None

    def __get_downhash_torrent_url(self, seed: dict, site: dict, base_url: str) -> Optional[str]:
        """
        用站点API按种子标题换取下载凭证（downhash），换到即可免 Cookie 取种

        详情页被站点两步验证拦截时，这条链路仍可用。

        :param seed: IYUU 返回的种子信息，需包含 torrent_id 与 info_hash
        :param site: MoviePilot 维护的站点信息，需包含 url 与 apikey
        :param base_url: IYUU 返回的种子下载地址模板
        :return: 下载链接，换取失败时返回 None
        """
        apikey = (site.get("apikey") or "").strip()
        site_url = (site.get("url") or "").rstrip("/")
        if not apikey:
            logger.warning(f"{site.get('name')} 站点未配置apikey，无法换取下载凭证")
            return None
        if not site_url:
            return None
        site_key = site.get("domain") or site_url

        def __build_url(torrent_id: Any, downhash: str) -> Optional[str]:
            """
            用下载凭证拼装下载链接，模板里空的凭证参数必须去掉
            """
            download_url = (base_url or "").replace("id={}", "id={id}")
            for placeholder, value in (("{id}", torrent_id),
                                       ("{hash}", downhash),
                                       ("{downHash}", downhash),
                                       ("{uid}", ""),
                                       ("{passkey}", "")):
                download_url = download_url.replace(placeholder, str(value))
            if "{" in download_url:
                return None
            download_url = re.sub(r"([&?])hash=", r"\1downhash=", download_url, flags=re.IGNORECASE)
            download_url = re.sub(r"[&?](?:uid|passkey)=", "", download_url, flags=re.IGNORECASE)
            return urljoin(f"{site_url}/", download_url)

        def __search(keyword: str, page_size: int) -> Optional[list]:
            """
            调用站点检索接口，失败时返回 None
            """
            res = RequestUtils(
                headers={
                    "x-api-key": apikey,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    # RequestUtils 传 headers 时会忽略 ua 参数，UA 必须写进 headers
                    "User-Agent": self.__api_user_agent(site)
                }
            ).post_res(f"{site_url}/api/v1/torrent/search",
                       json={"keyword": keyword, "page_number": 0, "page_size": page_size, "visible": 1})
            if not res:
                logger.warning(
                    f"{site.get('name')} 下载凭证接口无响应：{seed.get('torrent_id')}，"
                    f"状态码：{res.status_code if res is not None else '无响应'}"
                )
                return None
            try:
                payload = res.json()
            except ValueError:
                logger.warning(f"{site.get('name')} 下载凭证接口响应解析失败：{seed.get('torrent_id')}")
                return None
            if payload.get("status") not in (None, 0):
                error = payload.get("error") or {}
                message = error.get("message") if isinstance(error, dict) else str(error)
                logger.warning(f"{site.get('name')} 下载凭证接口返回错误：{payload.get('status')} {message}")
                return None
            return payload.get("data") or []

        info_hash = str(seed.get("info_hash") or "").lower()
        keyword = self._hash_names.get(seed.get("info_hash") or "") or seed.get("name") or ""
        # 检索按标题匹配，长标题经常搜不到，从完整标题逐级缩到首个词
        keywords = [keyword, keyword[:40], keyword[:24], re.split(r"[.\s\[]", keyword)[0]]
        keywords = [item for item in dict.fromkeys(keywords) if item and len(item) >= 4]
        for keyword in keywords:
            torrents = __search(keyword, 50)
            if torrents is None:
                # 接口异常时不再逐个关键词重试，直接走账号凭证兜底
                break
            for torrent in torrents:
                if str(torrent.get("info_hash") or "").lower() != info_hash or not torrent.get("downhash"):
                    continue
                download_url = __build_url(torrent.get("id"), torrent.get("downhash"))
                if download_url:
                    return download_url
        # 下载凭证是账号级的，站点检索索引里没有这条种子（多为老种）时，复用任意一条
        # 结果的凭证，仍用种子ID直接取种，避免退回必然失败的 uid 链接
        downhash = self._account_downhashes.get(site_key)
        if not downhash:
            for torrent in __search("", 1) or []:
                if torrent.get("downhash"):
                    downhash = torrent.get("downhash")
                    self._account_downhashes[site_key] = downhash
                    break
        if downhash:
            download_url = __build_url(seed.get("torrent_id"), downhash)
            if download_url:
                logger.info(f"{site.get('name')} 检索未命中该种子，复用站点下载凭证取种：{seed.get('torrent_id')}")
                return download_url
        return None

    def __get_site_user_id(self, site: dict) -> Optional[str]:
        """
        取站点的用户ID，优先读站点配置，缺失时按域名查站点数据。

        :param site: MoviePilot 维护的站点信息
        :return: 纯数字的用户ID，取不到时返回 None
        """
        user_id = str(site.get("uid") or "").strip()
        if user_id.isdigit():
            return user_id
        if not self._site_user_ids:
            self._site_user_ids = {
                row.domain: row.userid
                for row in SiteOper().get_userdata_latest() or []
                if row.domain and row.userid
            }
        # 站点数据里的域名可能不带 www 或带子域，按域名后缀比对
        for host in (site.get("domain"), urlparse(site.get("url") or "").hostname):
            host = str(host or "").strip().lower()
            if not host:
                continue
            for domain, userid in self._site_user_ids.items():
                domain = str(domain or "").strip().lower()
                if domain and (host == domain or host.endswith(f".{domain}") or domain.endswith(f".{host}")):
                    found = str(userid or "").strip()
                    if found.isdigit():
                        return found
        return None

    def __get_torrent_urls_from_page(self, seed: dict, site: dict) -> list:
        """
        从详情页面获取候选种子链接

        详情页地址优先用 IYUU 声明的模板，缺失时回退 details.php；候选按 xpath 顺序收集，
        带 passkey/authkey/sign/torrent_pass 的链接排前面，由调用方逐个校验 info_hash。
        """
        if not site.get('url'):
            self._enclosure_error = "站点未配置地址，无法从详情页取种"
            logger.warning(f"站点 {site.get('name')} 未获取站点地址，无法获取种子下载链接")
            return []
        try:
            page_url = self.__details_page_url(seed=seed, site=site)
            logger.info(f"正在获取种子下载链接：{page_url} ...")
            res = RequestUtils(
                cookies=site.get("cookie"),
                ua=site.get("ua") or settings.USER_AGENT,
                proxies=settings.PROXY if site.get("proxy") else None
            ).get_res(url=page_url)
            if res is None or res.status_code not in (200, 500):
                self._enclosure_error = f"详情页请求失败：{res.status_code if res else ''}"
                logger.error(f"获取种子下载链接失败，请求失败：{page_url}，{res.status_code if res else ''}")
                return []
            if "charset=utf-8" in res.text or "charset=UTF-8" in res.text:
                res.encoding = "UTF-8"
            else:
                res.encoding = res.apparent_encoding
            if not res.text:
                self._enclosure_error = "详情页内容为空"
                logger.warning(f"获取种子下载链接失败，页面内容为空：{page_url}")
                return []
            # 使用 xpath 从页面里收集候选下载链接
            html = etree.HTML(res.text)
            candidates = []
            for xpath in self._torrent_xpaths:
                for found in html.xpath(xpath):
                    download_url = self.__absolute_url(found, site.get('url'))
                    if download_url and download_url not in candidates \
                            and self.__is_torrent_link(download_url, site.get('url')):
                        candidates.append(download_url)
            if not candidates:
                self._enclosure_error = "详情页未找到下载链接"
                logger.warning(f"获取种子下载链接失败，未找到下载链接：{page_url}")
                return []
            # 带站点凭证的链接更可能直接对应目标种子，排在前面后交由 info_hash 校验
            candidates.sort(key=lambda item: 0 if self.__has_download_credential(item) else 1)
            logger.info(f"获取种子下载链接成功，候选 {len(candidates)} 条")
            return candidates[:self._page_candidate_limit]
        except Exception as e:
            self._enclosure_error = f"详情页取种失败：{e}"
            logger.warning(f"获取种子下载链接失败：{str(e)}")
            return []

    def __details_page_url(self, seed: dict, site: dict) -> str:
        """按 IYUU 详情页模板拼装详情页地址，模板缺失或残留占位符时回退默认形态。"""
        template = ""
        if self.iyuu_helper:
            template = (self.iyuu_helper.get_site_pages(seed.get("sid")) or {}).get("details_page") or ""
        template = template or "details.php?id={id}&hit=1"
        torrent_id = str(seed.get("torrent_id"))
        url = template.replace("id={}", "id={id}")
        url = url.replace("{}", torrent_id).replace("{id}", torrent_id)
        if "{" in url:
            url = f"details.php?id={torrent_id}&hit=1"
        return urljoin(site.get('url') or "", url)

    @staticmethod
    def __absolute_url(url: str, site_url: str) -> Optional[str]:
        """把页面里的相对链接补成绝对地址，空值与非 http 协议返回 None。"""
        url = str(url or "").strip()
        if not url or url.lower().startswith(("javascript:", "#", "mailto:")):
            return None
        if url.startswith("http"):
            return url
        return urljoin(site_url or "", url)

    @staticmethod
    def __is_torrent_link(url: str, site_url: str) -> bool:
        """排除跨域链接与静态资源，其余交给 info_hash 校验。"""
        host = urlparse(url).hostname or ""
        site_host = urlparse(site_url or "").hostname or ""
        if not host:
            return False
        if site_host and not (host == site_host or host.endswith(f".{site_host}")
                              or site_host.endswith(f".{host}")):
            return False
        return not re.search(r"\.(?:css|js|png|jpe?g|gif|svg|ico|woff2?)$", urlparse(url).path.lower())

    @staticmethod
    def __has_download_credential(url: str) -> bool:
        """判断链接是否带站点下载凭证。"""
        return bool(re.search(r"[?&](?:passkey|authkey|sign|torrent_pass)=", url, flags=re.IGNORECASE))

    @staticmethod
    def __torrent_info_hash(content: bytes) -> str:
        """
        从种子文件内容计算 info_hash：只认顶层字典里键为 info 的值，
        避免 announce/comment 等处出现的 "4:info" 造成误判。
        """
        try:
            if content[:1] != b"d":
                return ""
            pos = 1
            while pos < len(content):
                if content[pos:pos + 1] == b"e":
                    return ""
                colon = content.index(b":", pos)
                key_length = int(content[pos:colon])
                key = content[colon + 1:colon + 1 + key_length]
                value_start = colon + 1 + key_length
                value_end = IYUUAutoSeeddlovew.__bencode_end(content, value_start)
                if not value_end:
                    return ""
                if key == b"info":
                    return hashlib.sha1(content[value_start:value_end]).hexdigest()
                pos = value_end
            return ""
        except (ValueError, IndexError):
            return ""

    @staticmethod
    def __bencode_end(content: bytes, pos: int) -> int:
        """返回 pos 处 bencode 值结束后的偏移，无法解析时返回 0。"""
        char = content[pos:pos + 1]
        if char == b"i":
            return content.index(b"e", pos) + 1
        if char.isdigit():
            colon = content.index(b":", pos)
            return colon + 1 + int(content[pos:colon])
        if char not in (b"l", b"d"):
            return 0
        depth, index = 0, pos
        while index < len(content):
            current = content[index:index + 1]
            if current in (b"l", b"d"):
                depth += 1
                index += 1
            elif current == b"e":
                depth -= 1
                index += 1
                if depth == 0:
                    return index
            elif current == b"i":
                index = content.index(b"e", index) + 1
            elif current.isdigit():
                colon = content.index(b":", index)
                index = colon + 1 + int(content[index:colon])
            else:
                return 0
        return 0

    def stop_service(self):
        """
        退出插件
        """
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._event.set()
                    self._scheduler.shutdown()
                    self._event.clear()
                self._scheduler = None
        except Exception as e:
            logger.warning(str(e))

    def __custom_sites(self) -> List[Any]:
        custom_sites = []
        custom_sites_config = self.get_config("CustomSites")
        if custom_sites_config and custom_sites_config.get("enabled"):
            custom_sites = custom_sites_config.get("sites")
        return custom_sites

    @eventmanager.register(EventType.SiteDeleted)
    def site_deleted(self, event):
        """
        删除对应站点选中
        """
        site_id = event.event_data.get("site_id")
        config = self.get_config()
        if config:
            sites = config.get("sites")
            if sites:
                if isinstance(sites, str):
                    sites = [sites]

                # 删除对应站点
                if site_id:
                    sites = [site for site in sites if int(site) != int(site_id)]
                else:
                    # 清空
                    sites = []

                # 若无站点，则停止
                if len(sites) == 0:
                    self._enabled = False

                self._sites = sites
                # 保存配置
                self.__update_config()
