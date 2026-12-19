import os
import shutil
import time
from pathlib import Path
from typing import List, Tuple, Dict, Any, Optional

from app import schemas
from app.db.oper.downloadhistory import DownloadHistoryOper
from app.db.oper.transferhistory import TransferHistoryOper
from app.schemas.types import EventType, MediaImageType, MediaSource, MediaType, MessageType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import build_media_key, resolve_media_identity
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper
from app.sdk.utilities import StringUtils, SystemUtils


class MediaSyncDeldlovew(_PluginBase):
    """根据媒体服务器删除事件同步清理整理历史、源文件和下载任务。"""

    # 插件名称
    plugin_name = "媒体文件同步删除 -dlovew"
    # 插件描述
    plugin_desc = "同步删除历史记录、源文件和下载任务。"
    # 插件图标
    plugin_icon = "mediasyncdel.png"
    # 插件版本，必须和 package.v3.json 中保持一致
    plugin_version = "3.0.8"
    # 插件作者
    plugin_author = "dlovew"
    # 作者主页
    author_url = "https://github.com/dlovew"
    # 插件配置项ID前缀
    plugin_config_prefix = "mediasyncdeldlovew_"
    # 加载顺序
    plugin_order = 9
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _enabled = False
    _sync_type: str = ""
    _notify = False
    _del_source = False
    _del_history = False
    # 是否响应「非媒体服务器触发的源文件删除」事件；默认关闭，
    # 避免手动删整理记录时再次进入删种/辅种链路
    _sync_download_deleted = False
    _exclude_path = None
    _library_path = None
    _transferhis = None
    _downloadhis = None
    _default_downloader = None

    def init_plugin(self, config: dict = None):
        """读取配置并重建本次运行所需的宿主服务句柄。"""
        config = config or {}
        self._downloader_helper = DownloaderHelper()
        self._transferhis = TransferHistoryOper()
        self._downloadhis = DownloadHistoryOper()
        self._enabled = bool(config.get("enabled"))
        self._sync_type = config.get("sync_type") or "webhook"
        self._notify = bool(config.get("notify"))
        self._del_source = bool(config.get("del_source"))
        self._del_history = bool(config.get("del_history"))
        self._sync_download_deleted = bool(config.get("sync_download_deleted"))
        self._exclude_path = config.get("exclude_path") or ""
        self._library_path = config.get("library_path") or ""
        self._default_downloader = None

        # 获取默认下载器
        downloader_services = self._downloader_helper.get_services()
        for downloader_name, downloader_info in downloader_services.items():
            if downloader_info.config.default:
                self._default_downloader = downloader_name

        # 清理插件历史
        if self._del_history:
            self.del_data(key="history")
            self.update_config({
                "enabled": self._enabled,
                "sync_type": self._sync_type,
                "notify": self._notify,
                "del_source": self._del_source,
                "sync_download_deleted": self._sync_download_deleted,
                "del_history": False,
                "exclude_path": self._exclude_path,
                "library_path": self._library_path
            })

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        定义远程控制命令
        :return: 命令关键字、事件、描述、附带数据
        """
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/delete_history",
                "endpoint": self.delete_history,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "删除订阅历史记录",
                "response_model": schemas.Response[None],
            },
            {
                "path": "/retry_pending",
                "endpoint": self.retry_pending,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "重试删种失败的待处理种子",
            },
            {
                "path": "/clear_pending",
                "endpoint": self.clear_pending,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "清空待处理种子列表",
            },
        ]

    def delete_history(self, key: str) -> schemas.Response[None]:
        """删除详情页中指定的插件历史记录。"""
        # 历史记录
        historys = self.get_data('history')
        if not historys:
            return schemas.Response(success=False, message="未找到历史记录")
        # 删除指定记录
        historys = [h for h in historys if h.get("unique") != key]
        self.save_data('history', historys)
        return schemas.Response(success=True, message="删除成功")

    def retry_pending(self) -> schemas.Response[None]:
        """重试删种失败的待处理种子；整理历史已清理，无需用户手动删记录。"""
        pending = self.get_data('pending_torrents') or []
        if not isinstance(pending, list) or not pending:
            return schemas.Response(success=True, message="没有待处理种子")
        remaining = []
        cleared_cnt = 0
        for item in pending:
            torrent_hash = str(item.get('hash') or '')
            src = str(item.get('src') or '')
            # 缺少定位信息的条目无法重试，直接移出列表
            if not torrent_hash or not src:
                cleared_cnt += 1
                continue
            success_flag = False
            try:
                _, success_flag, _ = self.handle_torrent(
                    type=item.get('type') or '',
                    src=src,
                    torrent_hash=torrent_hash)
            except Exception as err:
                logger.warning(f"重试待处理种子 {torrent_hash} 失败：{str(err)}")
            if success_flag:
                cleared_cnt += 1
                continue
            # 下载历史无记录时 handle_torrent 会判失败，但种子可能已被手动删除，
            # 此时同样没有可处理的内容，不能一直挂在待处理列表里
            if self.__torrent_exists(downloader=self._default_downloader,
                                     torrent_hash=torrent_hash) is False:
                logger.info(f"待处理种子 {torrent_hash} 已不在下载器中，移出待处理列表")
                cleared_cnt += 1
                continue
            remaining.append(item)
        remaining = self.__dedupe_pending(remaining)
        self.save_data('pending_torrents', remaining)
        return schemas.Response(
            success=True,
            message=f"已重试 {len(pending)} 条，清理 {cleared_cnt} 条，剩余 {len(remaining)} 条")

    def clear_pending(self) -> schemas.Response[None]:
        """清空待处理种子列表，用于种子已在下载器手动处理完成的场景。"""
        self.save_data('pending_torrents', [])
        return schemas.Response(success=True, message="待处理种子已清空")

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
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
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
                                            'model': 'del_source',
                                            'label': '删除源文件',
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
                                            'model': 'sync_download_deleted',
                                            'label': '响应非媒体库删除（默认关）',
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
                                            'model': 'del_history',
                                            'label': '删除历史',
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
                                        'component': 'VSelect',
                                        'props': {
                                            'model': 'sync_type',
                                            'label': '媒体库同步方式',
                                            'items': [
                                                {'title': 'Webhook', 'value': 'webhook'},
                                                {'title': 'Scripter X', 'value': 'plugin'}
                                            ]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 8
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'exclude_path',
                                            'label': '排除路径'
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
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'library_path',
                                            'rows': 2,
                                            'label': '媒体库路径映射',
                                            'placeholder': '媒体服务器路径:MoviePilot路径（一行一个）'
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
                                            'text': '媒体库同步方式分为Webhook、Scripter X：'
                                                    '1、Webhook需要Emby4.8.0.45及以上开启媒体删除的Webhook。'
                                                    '2、Scripter X方式需要emby安装并配置Scripter X插件，无需配置执行周期。'
                                                    '3、「响应非媒体库删除」默认关闭：宿主手动删整理记录时已会处理种子，开启后插件会再处理一次，'
                                                    '仅在确实需要该兜底时才打开。'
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
                                            'text': '关于路径映射（转移后文件路径）：'
                                                    'emby:/data/A.mp4,'
                                                    'moviepilot:/mnt/link/A.mp4。'
                                                    '路径映射填/data:/mnt/link。'
                                                    '不正确配置会导致查询不到转移记录！（路径一样可不填）'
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
                                            'text': '排除路径：命中排除路径后请求云盘删除插件删除云盘资源。'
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
                                            'text': 'Scripter X配置文档：'
                                                    'https://github.com/thsrite/'
                                                    'MediaSyncDel/blob/main/MoviePilot/MoviePilot.md'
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
                                            'text': '路径映射配置文档：'
                                                    'https://github.com/thsrite/MediaSyncDel/blob/main/path.md'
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
            "notify": True,
            "del_source": False,
            "sync_download_deleted": False,
            "del_history": False,
            "library_path": "",
            "sync_type": "webhook",
            "exclude_path": "",
        }

    def get_page(self) -> List[dict]:
        """
        拼装插件详情页面，需要返回页面配置，同时附带数据
        """
        # 查询同步详情
        historys = self.get_data('history') or []
        # 待处理种子：删种失败但整理历史已清理，避免用户再去手动删整理记录
        pending = self.get_data('pending_torrents') or []
        if not isinstance(pending, list):
            pending = []
        # 数据按时间降序排序
        historys = sorted(historys, key=lambda x: str(x.get('del_time') or ""), reverse=True)
        # 拼装页面
        contents = []
        if pending:
            pending_lines = [
                f"{item.get('title') or '-'}　{item.get('hash') or '-'}　{item.get('time') or '-'}"
                for item in pending[-20:]
            ]
            contents.append({
                'component': 'VCard',
                'props': {'class': 'mb-3 pa-2', 'variant': 'tonal', 'color': 'warning'},
                'content': [
                    {'component': 'VCardTitle',
                     'props': {'class': 'text-subtitle-2'},
                     'text': f'待处理种子（{len(pending)}）'},
                    {'component': 'VCardText',
                     'props': {'class': 'text-caption'},
                     'text': '整理记录已清理；重试会自动跳过下载器中已不存在的种子，也可到下载器手动处理后清除记录。'},
                    *[{'component': 'div',
                       'props': {'class': 'text-caption'},
                       'text': line} for line in pending_lines],
                    {'component': 'VCardActions', 'content': [{
                        'component': 'VBtn',
                        'props': {'color': 'primary', 'variant': 'tonal', 'size': 'small'},
                        'text': '重试未完成种子',
                        'events': {'click': {
                            'api': f'plugin/{self.__class__.__name__}/retry_pending',
                            'method': 'get',
                            'params': {},
                        }},
                    }, {
                        'component': 'VBtn',
                        'props': {'color': 'secondary', 'variant': 'text', 'size': 'small'},
                        'text': '清除待处理记录',
                        'events': {'click': {
                            'api': f'plugin/{self.__class__.__name__}/clear_pending',
                            'method': 'get',
                            'params': {},
                        }},
                    }]},
                ],
            })
        for history in historys:
            htype = history.get("type")
            title = history.get("title")
            unique = history.get("unique")
            year = history.get("year")
            season = history.get("season")
            episode = history.get("episode")
            image = history.get("image")
            del_time = history.get("del_time")

            if season:
                sub_contents = [
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'类型：{htype}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'标题：{title}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'年份：{year}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'季：{season}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'集：{episode}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'时间：{del_time}'
                    }
                ]
            else:
                sub_contents = [
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'类型：{htype}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'标题：{title}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'年份：{year}'
                    },
                    {
                        'component': 'VCardText',
                        'props': {
                            'class': 'pa-0 px-2'
                        },
                        'text': f'时间：{del_time}'
                    }
                ]

            contents.append(
                {
                    'component': 'VCard',
                    'content': [
                        {
                            "component": "VDialogCloseBtn",
                            "props": {
                                'innerClass': 'absolute top-0 right-0',
                            },
                            'events': {
                                'click': {
                                    'api': f'plugin/{self.__class__.__name__}/delete_history',
                                    'method': 'get',
                                    'params': {
                                        'key': unique
                                    }
                                }
                            },
                        },
                        {
                            'component': 'div',
                            'props': {
                                'class': 'd-flex justify-space-start flex-nowrap flex-row',
                            },
                            'content': [
                                {
                                    'component': 'div',
                                    'content': [
                                        {
                                            'component': 'VImg',
                                            'props': {
                                                'src': image,
                                                'height': 120,
                                                'width': 80,
                                                'aspect-ratio': '2/3',
                                                'class': 'object-cover shadow ring-gray-500',
                                                'cover': True
                                            }
                                        }
                                    ]
                                },
                                {
                                    'component': 'div',
                                    'content': sub_contents
                                }
                            ]
                        }
                    ]
                }
            )

        if not contents:
            return [{
                'component': 'div',
                'text': '暂无数据',
                'props': {'class': 'text-center'},
            }]

        return [
            {
                'component': 'div',
                'props': {
                    'class': 'grid gap-3 grid-info-card',
                },
                'content': contents
            }
        ]

    @eventmanager.register(EventType.WebhookMessage)
    def sync_del_by_webhook(self, event: Event):
        """
        emby删除媒体库同步删除历史记录
        webhook
        """
        if not self._enabled or str(self._sync_type) != "webhook":
            return

        event_data: schemas.WebhookEventInfo = event.event_data
        event_type = event_data.event

        # Emby Webhook event_type = library.deleted
        if not event_type or str(event_type) not in ['library.deleted', 'ItemDeleted']:
            return

        # 媒体类型
        media_type = event_data.media_type
        # 媒体名称
        media_name = event_data.item_name
        # 媒体路径
        media_path = event_data.item_path or ""
        # 兼容windows路径 如 C:\test.mp4 转换为 C:/test.mp4
        media_path = media_path.replace('\\', '/')
        media_source, media_id = resolve_media_identity(event_data)
        # 季数
        season_num = event_data.season_id
        # 集数
        episode_num = event_data.episode_id
        # 操作时间戳
        delete_time = self.format_timestamp(event_data.json_object)

        """
        执行删除逻辑
        """
        if self._exclude_path and media_path and any(
                os.path.abspath(media_path).startswith(os.path.abspath(path)) for path in
                self._exclude_path.split(",")):
            logger.info(f"媒体路径 {media_path} 已被排除，暂不处理")
            # 发送消息通知网盘删除插件删除网盘资源
            self.eventmanager.send_event(EventType.PluginAction,
                                         {
                                             "action": "networkdisk_del",
                                             "media_path": media_path,
                                             "media_name": media_name,
                                             "media_source": media_source.value if media_source else None,
                                             "media_id": media_id,
                                             "media_type": media_type,
                                             "season_num": season_num,
                                             "episode_num": episode_num,
                                         })
            return

        # 删除链路必须绑定唯一媒体身份，缺失时不能按标题、季号或路径猜测目标。
        if not media_source or not media_id:
            logger.error(f"{media_name} 同步删除失败，未获取到有效媒体身份，请检查媒体库媒体是否刮削")
            return

        self.__sync_del(media_type=media_type,
                        media_name=media_name,
                        media_path=media_path,
                        media_source=media_source,
                        media_id=media_id,
                        season_num=season_num,
                        episode_num=episode_num,
                        delete_time=delete_time)

    @eventmanager.register(EventType.WebhookMessage)
    def sync_del_by_plugin(self, event: Event):
        """
        emby删除媒体库同步删除历史记录
        Scripter X插件
        """
        if not self._enabled or str(self._sync_type) != "plugin":
            return

        event_data: schemas.WebhookEventInfo = event.event_data
        event_type = event_data.event

        # Scripter X插件 event_type = media_del
        if not event_type or str(event_type) != 'media_del':
            return

        # Scripter X插件 需要是否虚拟标识
        item_isvirtual = event_data.item_isvirtual
        if item_isvirtual is None:
            logger.error("Scripter X插件方式，item_isvirtual参数未配置，为防止误删除，暂停插件运行")
            self.update_config({
                "enabled": False,
                "del_source": self._del_source,
                "sync_download_deleted": self._sync_download_deleted,
                "exclude_path": self._exclude_path,
                "library_path": self._library_path,
                "notify": self._notify,
                "sync_type": self._sync_type,
            })
            return

        # 如果是虚拟item，则直接return，不进行删除
        # Scripter X 以 GET 参数上报时，宿主会把 item_isvirtual 以原始字符串（如 "False"）透传，
        # 直接做真值判断会把全部删除事件当作虚拟条目跳过，因此需显式转换为布尔值
        if StringUtils.to_bool(item_isvirtual):
            return

        # 媒体类型
        media_type = event_data.item_type
        # 媒体名称
        media_name = event_data.item_name
        # 媒体路径
        media_path = event_data.item_path or ""
        # 兼容windows路径 如 C:\test.mp4 转换为 C:/test.mp4
        media_path = media_path.replace('\\', '/')
        media_source, media_id = resolve_media_identity(event_data)
        # 季数
        season_num = event_data.season_id
        # 集数
        episode_num = event_data.episode_id

        """
        执行删除逻辑
        """
        if self._exclude_path and media_path and any(
                os.path.abspath(media_path).startswith(os.path.abspath(path)) for path in
                self._exclude_path.split(",")):
            logger.info(f"媒体路径 {media_path} 已被排除，暂不处理")
            # 发送消息通知网盘删除插件删除网盘资源
            self.eventmanager.send_event(EventType.PluginAction,
                                         {
                                             "action": "networkdisk_del",
                                             "media_path": media_path,
                                             "media_name": media_name,
                                             "media_source": media_source.value if media_source else None,
                                             "media_id": media_id,
                                             "media_type": media_type,
                                             "season_num": season_num,
                                             "episode_num": episode_num,
                                         })
            return

        if not media_source or not media_id:
            logger.error(f"{media_name} 同步删除失败，未获取到有效媒体身份，请检查媒体库媒体是否刮削")
            return

        self.__sync_del(media_type=media_type,
                        media_name=media_name,
                        media_path=media_path,
                        media_source=media_source,
                        media_id=media_id,
                        season_num=season_num,
                        episode_num=episode_num)

    @eventmanager.register(EventType.PluginAction)
    def sync_del(self, event: Event = None):
        """
        扫描
        """
        if not self._enabled or not event:
            return

        event_data = event.event_data
        if not event_data or event_data.get("action") != "media_sync_del":
            return

        logger.info(f"收到媒体同步删除请求：{event_data}")
        # 媒体类型
        media_type = event_data.get("media_type")
        # 媒体名称
        media_name = event_data.get("media_name")
        # 媒体路径
        media_path = event_data.get("media_path")
        media_source, media_id = resolve_media_identity(media=event_data)
        # 季数
        season_num = event_data.get("season_num")
        # 集数
        episode_num = event_data.get("episode_num")

        self.__sync_del(media_type=media_type,
                        media_name=media_name,
                        media_path=media_path,
                        media_source=media_source,
                        media_id=media_id,
                        season_num=season_num,
                        episode_num=episode_num)

    def __sync_del(
        self,
        media_type: str,
        media_name: str,
        media_path: Optional[str],
        media_source: Optional[MediaSource],
        media_id: Optional[str],
        season_num: Optional[str],
        episode_num: Optional[str],
        delete_time: Optional[str] = None,
    ):
        if not media_type or not media_name:
            logger.error(f"{media_name} 同步删除失败，未获取到媒体类型，请检查媒体是否刮削")
            return

        media_source, media_id = resolve_media_identity(
            media_source=media_source,
            media_id=media_id,
        )
        media_path = (media_path or "").replace('\\', '/')

        # 处理路径映射 (处理同一媒体多分辨率的情况)
        if self._library_path:
            paths = self._library_path.split("\n")
            for path in paths:
                sub_paths = path.split(":", 1)
                if len(sub_paths) < 2:
                    continue
                media_path = media_path.replace(sub_paths[0], sub_paths[1]).replace('\\', '/')

        # 兼容重新整理的场景
        if media_path and Path(media_path).exists():
            logger.warning(f"转移路径 {media_path} 未被删除或重新生成，跳过处理")
            return

        # 查询转移记录
        msg, transfer_history = self.__get_transfer_his(media_type=media_type,
                                                        media_name=media_name,
                                                        media_path=media_path,
                                                        media_source=media_source,
                                                        media_id=media_id,
                                                        season_num=season_num,
                                                        episode_num=episode_num)

        if not transfer_history:
            logger.warning(
                f"{media_type} {media_name} 未获取到可删除数据，请检查路径映射或媒体身份是否正确")
            return

        if delete_time:
            latest_his = max(transfer_history, key=lambda x: x.date)
            if delete_time < latest_his.date:
                logger.warning(f"忽略删除 {msg}, 整理时间: {latest_his.date}, 发生在删除事件: {delete_time} 之后")
                return

        logger.info(f"开始同步删除 {msg}, 获取到 {len(transfer_history)} 条转移记录")
        if not media_source or not media_id:
            for transferhis in transfer_history:
                media_source, media_id = resolve_media_identity(transferhis)
                if media_source and media_id:
                    break
        # 开始删除
        year = None
        del_torrent_hashs = []
        stop_torrent_hashs = []
        error_cnt = 0
        pending_items = []
        image = 'https://emby.media/notificationicon.png'
        for transferhis in transfer_history:
            title = transferhis.title or ''
            # 记录已按 media_source + media_id 精确查询（__get_transfer_his 每个分支
            # 都要求有效身份），title 只是入库时的快照。TMDB 元数据哪怕一字之差
            # 也不该让整条记录被跳过，否则会留下孤儿整理记录。
            if title and title not in media_name:
                logger.info(
                    f"转移记录 {transferhis.id} 标题快照「{title}」与删除媒体「{media_name}」不同，"
                    f"已按媒体身份继续处理")
            image = transferhis.image or image
            year = transferhis.year
            history_delete_ready = True

            # 删除种子任务
            if self._del_source:
                # 1、直接删除源文件
                if transferhis.src and Path(transferhis.src).suffix in settings.RMT_MEDIAEXT:
                    # 空目录清理可能与下载器产生竞态（目录已被抢先删除），
                    # 属于可预期的非致命情况，不能中断后续删种与历史处理
                    try:
                        # 删除硬链接文件和源文件
                        if Path(transferhis.dest).exists():
                            Path(transferhis.dest).unlink(missing_ok=True)
                            self.__remove_parent_dir(Path(transferhis.dest))
                        if Path(transferhis.src).exists():
                            logger.info(f"源文件 {transferhis.src} 开始删除")
                            Path(transferhis.src).unlink(missing_ok=True)
                            logger.info(f"源文件 {transferhis.src} 已删除")
                            self.__remove_parent_dir(Path(transferhis.src))
                    except OSError as e:
                        logger.debug(f"清理空目录跳过（目录可能已被下载器删除）：{e}")

                    if transferhis.download_hash:
                        try:
                            # 2、判断种子是否被删除完
                            delete_flag, success_flag, handle_torrent_hashs = self.handle_torrent(
                                type=transferhis.type,
                                src=transferhis.src,
                                torrent_hash=transferhis.download_hash)
                            if not success_flag:
                                error_cnt += 1
                                history_delete_ready = False
                            else:
                                if delete_flag:
                                    del_torrent_hashs += handle_torrent_hashs
                                else:
                                    stop_torrent_hashs += handle_torrent_hashs
                        except Exception as e:
                            error_cnt += 1
                            history_delete_ready = False
                            logger.error("删除种子失败：%s" % str(e))

            # 整理历史无条件删除：留着会诱导用户手动删整理记录，
            # 进而触发 DownloadFileDeleted 事件二次进入删种/辅种链路。
            # 删种未完成的条目改记入 pending_torrents，由数据页提供重试入口。
            self._transferhis.delete(transferhis.id)
            if not history_delete_ready:
                pending_items.append({
                    'title': title or media_name,
                    'src': transferhis.src or '',
                    'dest': transferhis.dest or '',
                    'hash': str(transferhis.download_hash or ''),
                    'type': transferhis.type or '',
                    'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time())),
                })
                logger.warning(f"删种未完成，整理历史已清理，待处理种子：{transferhis.download_hash}")

        if pending_items:
            pending = self.get_data('pending_torrents') or []
            if not isinstance(pending, list):
                pending = []
            pending = self.__dedupe_pending(pending + pending_items)
            self.save_data('pending_torrents', pending[-200:])

        logger.info(
            f"同步删除 {msg} 完成：处理 {len(transfer_history)} 条整理记录，"
            f"删种失败 {error_cnt} 条（已转入待处理列表）")

        media_type = MediaType.MOVIE if media_type in ["Movie", "MOV"] else MediaType.TV

        # 发送消息
        if self._notify:
            backrop_image = image
            if media_source == MediaSource.TMDB and media_id:
                backrop_image = self.chain.obtain_specific_image(
                    mediaid=media_id,
                    mtype=media_type,
                    image_type=MediaImageType.Backdrop,
                    season=season_num,
                    episode=episode_num
                ) or image

            torrent_cnt_msg = ""
            if del_torrent_hashs:
                torrent_cnt_msg += f"删除种子{len(set(del_torrent_hashs))}个\n"
            if stop_torrent_hashs:
                stop_cnt = 0
                # 排除已删除
                for stop_hash in set(stop_torrent_hashs):
                    if stop_hash not in set(del_torrent_hashs):
                        stop_cnt += 1
                if stop_cnt > 0:
                    torrent_cnt_msg += f"暂停种子{stop_cnt}个\n"
            if error_cnt:
                torrent_cnt_msg += (
                    f"删种失败 {error_cnt} 个：整理记录已清理，待处理种子可在数据页重试\n"
                )
            # 发送通知
            self.post_message(
                mtype=MessageType.Plugin,
                title="媒体库同步删除任务完成",
                image=backrop_image,
                text=f"{msg}\n"
                     f"删除记录{len(transfer_history)}个\n"
                     f"{torrent_cnt_msg}"
                     f"时间 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time()))}"
            )

        # 读取历史记录
        history = self.get_data('history') or []

        # 获取poster
        poster_image = image
        if media_source == MediaSource.TMDB and media_id:
            poster_image = self.chain.obtain_specific_image(
                mediaid=media_id,
                mtype=media_type,
                image_type=MediaImageType.Poster,
            ) or image
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
        history.append({
            "type": media_type.value,
            "title": media_name,
            "year": year,
            "path": media_path,
            "media_source": media_source.value if media_source else None,
            "media_id": media_id,
            "season": season_num if season_num and str(season_num).isdigit() else None,
            "episode": episode_num if episode_num and str(episode_num).isdigit() else None,
            "image": poster_image,
            "del_time": now,
            "unique": f"{media_name}:{build_media_key(media_source, media_id) or 'unknown'}:{now}"
        })

        # 保存历史
        self.save_data("history", history)

    def __remove_parent_dir(self, file_path: Path):
        """
        删除父目录
        """
        # 删除空目录
        # 判断当前媒体父路径下是否有媒体文件，如有则无需遍历父级
        if not SystemUtils.exits_files(file_path.parent, settings.RMT_MEDIAEXT):
            # 判断父目录是否为空, 为空则删除
            i = 0
            for parent_path in file_path.parents:
                i += 1
                if i > 3:
                    break
                if str(parent_path.parent) != str(file_path.root):
                    # 父目录非根目录，才删除父目录
                    if not SystemUtils.exits_files(parent_path, settings.RMT_MEDIAEXT):
                        # 当前路径下没有媒体文件则删除
                        # 目录可能已被下载器抢先删除，rmtree 需容忍 FileNotFoundError
                        try:
                            shutil.rmtree(parent_path)
                            logger.warning(f"本地空目录 {parent_path} 已删除")
                        except FileNotFoundError:
                            logger.debug(f"本地空目录 {parent_path} 已不存在，跳过")

    def __get_transfer_his(self, media_type: str, media_name: str, media_path: str,
                           media_source: Optional[MediaSource], media_id: Optional[str],
                           season_num: Optional[str], episode_num: Optional[str]):
        """
        查询转移记录
        """
        # 季数
        if season_num:
            if not str(season_num).isdigit():
                logger.error(f"{media_name} 同步删除失败，季编号格式无效")
                return "", []
            season_num = str(season_num).rjust(2, '0')
        # 集数
        if episode_num:
            if not str(episode_num).isdigit() or not season_num:
                logger.error(f"{media_name} 同步删除失败，集编号格式无效或缺少季编号")
                return "", []
            episode_num = str(episode_num).rjust(2, '0')

        # 类型
        mtype = MediaType.MOVIE if media_type in ["Movie", "MOV"] else MediaType.TV
        identity_text = build_media_key(media_source, media_id) or "未识别媒体"

        # 删除电影
        if mtype == MediaType.MOVIE:
            msg = f'电影 {media_name} {identity_text}'
            if not media_source or not media_id:
                return msg, []
            transfer_history = self._transferhis.get_by(
                media_source=media_source,
                media_id=media_id,
                mtype=mtype.value,
                dest=media_path,
            )
        # 删除电视剧
        elif mtype == MediaType.TV and not season_num and not episode_num:
            msg = f'剧集 {media_name} {identity_text}'
            if not media_source or not media_id:
                return msg, []
            transfer_history = self._transferhis.get_by(
                media_source=media_source,
                media_id=media_id,
                mtype=mtype.value,
            )
        # 删除季 S02
        elif mtype == MediaType.TV and season_num and not episode_num:
            msg = f'剧集 {media_name} S{season_num} {identity_text}'
            if not media_source or not media_id:
                return msg, []
            transfer_history = self._transferhis.get_by(
                media_source=media_source,
                media_id=media_id,
                mtype=mtype.value,
                season=f'S{season_num}',
            )
        # 删除剧集S02E02
        elif mtype == MediaType.TV and season_num and episode_num:
            msg = f'剧集 {media_name} S{season_num}E{episode_num} {identity_text}'
            if not media_source or not media_id:
                return msg, []
            transfer_history = self._transferhis.get_by(
                media_source=media_source,
                media_id=media_id,
                mtype=mtype.value,
                season=f'S{season_num}',
                episode=f'E{episode_num}',
                dest=media_path,
            )
        else:
            return "", []

        return msg, transfer_history

    def __torrent_exists(self, downloader: Optional[str], torrent_hash: str) -> Optional[bool]:
        """查询种子是否仍在下载器中：True 存在 / False 已不存在 / None 无法确认。"""
        if not torrent_hash:
            return False
        try:
            services = self._downloader_helper.get_services()
        except Exception as e:
            logger.debug(f"获取下载器服务失败，无法确认种子 {torrent_hash} 是否存在：{e}")
            return None
        if not services:
            return None
        if downloader and downloader in services:
            targets = [services[downloader]]
        else:
            targets = list(services.values())
        queried = False
        for service in targets:
            instance = getattr(service, "instance", None)
            if not instance:
                continue
            try:
                torrents, error = instance.get_torrents(ids=[torrent_hash])
            except Exception as e:
                logger.debug(f"下载器查询种子 {torrent_hash} 失败：{e}")
                continue
            if error:
                logger.debug(f"下载器查询种子 {torrent_hash} 返回错误：{error}")
                continue
            queried = True
            if torrents:
                return True
        return False if queried else None

    @staticmethod
    def __seed_history_plugin_ids() -> List[str]:
        """V3 插件数据按插件类名隔离，兼容官方与本仓库的 IYUU 辅种插件标识。"""
        return ["IYUUAutoSeed", "IYUUAutoSeeddlovew"]

    def __get_seed_history(self, torrent_hash: str) -> Tuple[Any, Optional[str]]:
        """按多个插件标识读取同一 hash 的辅种历史，返回数据与命中的插件标识。"""
        for plugin_id in self.__seed_history_plugin_ids():
            data = self.get_data(key=torrent_hash, plugin_id=plugin_id)
            if data:
                return data, plugin_id
        return [], None

    def __remove_torrent(self, torrent_hash: str, downloader: Optional[str] = None,
                         delete_file: bool = False) -> bool:
        """
        删除下载任务并确认结果。

        源文件已由插件自行清理时不再让下载器删文件（delete_file=False），避免下载器
        重复删文件或与硬链接/其他种子竞态；请求后按 hash 回查下载器确认真实结果，
        未生效时重试一次，仍失败返回 False 交由待处理列表处理。
        """
        if not torrent_hash:
            return True
        target = downloader or self._default_downloader
        last_error: Optional[Exception] = None
        for attempt in (1, 2):
            removed_flag = False
            try:
                removed_flag = bool(self.chain.remove_torrents(
                    hashs=torrent_hash,
                    delete_file=delete_file,
                    downloader=target))
            except Exception as e:
                last_error = e
                logger.warning(f"删除种子 {torrent_hash} 第 {attempt} 次请求异常：{e}")
            exists = self.__torrent_exists(downloader=target, torrent_hash=torrent_hash)
            if exists is False:
                return True
            if exists is True:
                logger.warning(f"删除种子 {torrent_hash} 第 {attempt} 次未生效，下载器中仍存在")
                continue
            if removed_flag:
                return True
            logger.warning(f"删除种子 {torrent_hash} 第 {attempt} 次未被下载器确认")
        if last_error:
            logger.error(f"删除种子 {torrent_hash} 失败：{last_error}")
        return False

    @staticmethod
    def __dedupe_pending(items: list) -> list:
        """按 hash + 源文件去重，避免同一条失败记录反复堆叠。"""
        seen = set()
        result = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            key = (str(item.get('hash') or ''), str(item.get('src') or ''))
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
        return result

    def handle_torrent(self, type: str, src: str, torrent_hash: str):
        """
        判断种子是否局部删除
        局部删除则暂停种子
        全部删除则删除种子
        """
        download_id = torrent_hash
        download = self._default_downloader
        history_key = "%s-%s" % (download, torrent_hash)
        plugin_id = "TorrentTransfer"
        transfer_history = self.get_data(key=history_key,
                                         plugin_id=plugin_id)
        logger.info(f"查询到 {history_key} 转种历史 {transfer_history}")

        handle_torrent_hashs = []
        try:
            # 删除本次种子记录
            self._downloadhis.delete_file_by_fullpath(fullpath=src)

            # 根据种子hash查询所有下载器文件记录
            download_files = self._downloadhis.get_files_by_hash(download_hash=torrent_hash)
            file_still_exists = bool(src and Path(src).exists())
            if not download_files:
                # 下载历史里没有文件记录：要么下载历史从未同步，要么种子早已被手动删除。
                # 种子已不存在时视为删除完成；种子仍在但源文件已被删（例如待处理重试、
                # 下载历史缺失）时直接执行删种，否则会永远卡在待处理列表里。
                if self.__torrent_exists(downloader=download,
                                         torrent_hash=torrent_hash) is False:
                    logger.warning(
                        f"种子任务 {torrent_hash} 无下载文件记录且下载器中已不存在，视为删除完成")
                    return False, True, []
                if file_still_exists:
                    logger.error(
                        f"未查询到种子任务 {torrent_hash} 存在文件记录，未执行下载器文件同步或该种子已被删除")
                    return False, False, 0
                logger.info(
                    f"种子任务 {torrent_hash} 无下载文件记录但源文件已不存在，执行删除种子操作")
                delete_flag = True
            else:
                # 查询未删除数
                no_del_cnt = 0
                for download_file in download_files:
                    if download_file and download_file.state and int(download_file.state) == 1:
                        no_del_cnt += 1

                if no_del_cnt > 0:
                    logger.info(
                        f"查询种子任务 {torrent_hash} 存在 {no_del_cnt} 个未删除文件，执行暂停种子操作")
                    delete_flag = False
                else:
                    logger.info(
                        f"查询种子任务 {torrent_hash} 文件已全部删除，执行删除种子操作")
                    delete_flag = True

            # 如果有转种记录，则删除转种后的下载任务
            if transfer_history and isinstance(transfer_history, dict):
                download = transfer_history['to_download']
                download_id = transfer_history['to_download_id']
                delete_source = transfer_history['delete_source']

                # 删除种子
                if delete_flag:
                    # 转种后未删除源种时，同步删除源种
                    if not delete_source:
                        logger.info(f"{history_key} 转种时未删除源下载任务，开始删除源下载任务…")

                        # 删除源种子
                        logger.info(f"删除源下载器下载任务：{self._default_downloader} - {torrent_hash}")
                        if not self.__remove_torrent(torrent_hash,
                                                     downloader=self._default_downloader,
                                                     delete_file=file_still_exists):
                            raise RuntimeError(f"删除源下载任务失败：{torrent_hash}")
                        handle_torrent_hashs.append(torrent_hash)

                    # 删除转种后任务
                    logger.info(f"删除转种后下载任务：{download} - {download_id}")
                    if not self.__remove_torrent(download_id,
                                                 downloader=download,
                                                 delete_file=file_still_exists):
                        raise RuntimeError(f"删除转种后下载任务失败：{download_id}")
                    handle_torrent_hashs.append(download_id)
                    # 删除转种记录
                    self.del_data(key=history_key, plugin_id=plugin_id)
                else:
                    # 暂停种子
                    # 转种后未删除源种时，同步暂停源种
                    if not delete_source:
                        logger.info(f"{history_key} 转种时未删除源下载任务，开始暂停源下载任务…")

                        # 暂停源种子
                        logger.info(f"暂停源下载器下载任务：{self._default_downloader} - {torrent_hash}")
                        self.chain.stop_torrents(torrent_hash)
                        handle_torrent_hashs.append(torrent_hash)

                    logger.info(f"暂停转种后下载任务：{download} - {download_id}")
                    # 暂停转种后下载任务
                    self.chain.stop_torrents(hashs=download_id, downloader=download)
                    handle_torrent_hashs.append(download_id)
            else:
                # 未转种de情况
                if delete_flag:
                    # 删除源种子
                    logger.info(f"删除源下载器下载任务：{download} - {download_id}")
                    if not self.__remove_torrent(download_id,
                                                 downloader=download,
                                                 delete_file=file_still_exists):
                        raise RuntimeError(f"删除下载任务失败：{download_id}")
                else:
                    # 暂停源种子
                    logger.info(f"暂停源下载器下载任务：{download} - {download_id}")
                    self.chain.stop_torrents(download_id)
                handle_torrent_hashs.append(download_id)

            # 处理辅种
            handle_torrent_hashs = self.__del_seed(download_id=download_id,
                                                   delete_flag=delete_flag,
                                                   handle_torrent_hashs=handle_torrent_hashs)
            # 处理合集
            if str(type) == "电视剧":
                handle_torrent_hashs = self.__del_collection(src=src,
                                                             delete_flag=delete_flag,
                                                             torrent_hash=torrent_hash,
                                                             download_files=download_files,
                                                             handle_torrent_hashs=handle_torrent_hashs)
            return delete_flag, True, handle_torrent_hashs
        except Exception as e:
            logger.error(f"删种失败： {str(e)}")
            return False, False, 0

    def __del_collection(self, src: str, delete_flag: bool, torrent_hash: str, download_files: list,
                         handle_torrent_hashs: list):
        """
        处理合集
        """
        try:
            if not download_files:
                return handle_torrent_hashs
            src_download_files = self._downloadhis.get_files_by_fullpath(fullpath=src)
            if src_download_files:
                for download_file in src_download_files:
                    # src查询记录 判断download_hash是否不一致
                    if download_file and download_file.download_hash and str(download_file.download_hash) != str(
                            torrent_hash):
                        # 查询新download_hash对应files数量
                        hash_download_files = self._downloadhis.get_files_by_hash(
                            download_hash=download_file.download_hash)
                        # 新download_hash对应files数量 > 删种download_hash对应files数量 = 合集种子
                        if hash_download_files \
                                and len(hash_download_files) > len(download_files) \
                                and hash_download_files[0].id > download_files[-1].id:
                            # 查询未删除数
                            no_del_cnt = 0
                            for hash_download_file in hash_download_files:
                                if hash_download_file and hash_download_file.state and int(
                                        hash_download_file.state) == 1:
                                    no_del_cnt += 1
                            if no_del_cnt > 0:
                                logger.info(f"合集种子 {download_file.download_hash} 文件未完全删除，执行暂停种子操作")
                                delete_flag = False

                            # 删除合集种子
                            if delete_flag:
                                if not self.__remove_torrent(download_file.download_hash,
                                                             downloader=download_file.downloader):
                                    logger.error(
                                        f"删除合集种子失败 {download_file.downloader} {download_file.download_hash}")
                                    continue
                                logger.info(f"删除合集种子 {download_file.downloader} {download_file.download_hash}")
                            else:
                                # 暂停合集种子
                                self.chain.stop_torrents(hashs=download_file.download_hash,
                                                         downloader=download_file.downloader)
                                logger.info(f"暂停合集种子 {download_file.downloader} {download_file.download_hash}")
                            # 已处理种子+1
                            handle_torrent_hashs.append(download_file.download_hash)

                            # 处理合集辅种
                            handle_torrent_hashs = self.__del_seed(download_id=download_file.download_hash,
                                                                   delete_flag=delete_flag,
                                                                   handle_torrent_hashs=handle_torrent_hashs)
        except Exception as e:
            logger.error(f"处理 {torrent_hash} 合集失败：{str(e)}")

        return handle_torrent_hashs

    def __del_seed(self, download_id, delete_flag, handle_torrent_hashs, visited=None):
        """
        删除辅种。

        辅种历史常出现双向引用（A 的辅种含 B、B 的辅种又含 A），旧实现无保护地
        递归「辅种的辅种」，会无限递归直至 RecursionError。这里用 visited 打破环，
        并对已处理过的 hash 去重。
        """
        if visited is None:
            visited = set()
        key = str(download_id)
        if key in visited:
            return handle_torrent_hashs
        visited.add(key)

        history_key = download_id
        seed_history, plugin_id = self.__get_seed_history(history_key)
        logger.info(f"查询到 {history_key} 辅种历史 {seed_history}")

        if seed_history and isinstance(seed_history, list):
            kept_history = []
            for history in seed_history:
                if not isinstance(history, dict):
                    continue
                downloader = history.get("downloader")
                torrents = history.get("torrents")
                if not downloader or not torrents:
                    continue
                if not isinstance(torrents, list):
                    torrents = [torrents]

                kept_torrents = []
                for torrent in torrents:
                    torrent_key = str(torrent)
                    if torrent_key in visited:
                        continue
                    if delete_flag:
                        logger.info(f"删除辅种：{downloader} - {torrent}")
                        if not self.__remove_torrent(torrent, downloader=downloader):
                            logger.error(f"删除辅种失败：{downloader} - {torrent}")
                            kept_torrents.append(torrent)
                            visited.add(torrent_key)
                            continue
                    else:
                        self.chain.stop_torrents(hashs=torrent, downloader=downloader)
                        logger.info(f"辅种：{downloader} - {torrent} 暂停")
                    if torrent_key not in [str(x) for x in handle_torrent_hashs]:
                        handle_torrent_hashs.append(torrent)

                    handle_torrent_hashs = self.__del_seed(
                        download_id=torrent,
                        delete_flag=delete_flag,
                        handle_torrent_hashs=handle_torrent_hashs,
                        visited=visited)

                if delete_flag and kept_torrents:
                    kept_entry = dict(history)
                    kept_entry["torrents"] = kept_torrents
                    kept_history.append(kept_entry)

            if delete_flag and plugin_id:
                if kept_history:
                    self.save_data(key=history_key,
                                   value=kept_history,
                                   plugin_id=plugin_id)
                else:
                    self.del_data(key=history_key,
                                  plugin_id=plugin_id)
        return handle_torrent_hashs

    def get_state(self):
        return self._enabled

    def stop_service(self):
        """插件没有常驻调度资源，无需额外清理。"""
        return None

    @eventmanager.register(EventType.DownloadFileDeleted)
    def downloadfile_del_sync(self, event: Event):
        """
        下载文件删除处理事件（默认关闭，避免手动删整理记录时重复进入删种链路）
        """
        if not self._enabled or not self._sync_download_deleted or not event:
            return
        event_data = event.event_data
        src = event_data.get("src")
        if not src:
            return
        # 查询下载hash
        download_hash = self._downloadhis.get_hash_by_fullpath(src)
        if download_hash:
            download_history = self._downloadhis.get_by_hash(download_hash)
            if not download_history:
                logger.warning(f"未查询到文件 {src} 对应的下载历史")
                return
            self.handle_torrent(type=download_history.type, src=src, torrent_hash=download_hash)
        else:
            logger.warning(f"未查询到文件 {src} 对应的下载记录")

    @staticmethod
    def get_tmdbimage_url(path: str, prefix="w500"):
        if not path:
            return ""
        tmdb_image_url = f"https://{settings.TMDB_IMAGE_DOMAIN}"
        return tmdb_image_url + f"/t/p/{prefix}{path}"

    @staticmethod
    def format_timestamp(json_data: dict) -> str:
        return StringUtils.format_timestamp(
            StringUtils.str_to_timestamp(
                json_data.get("UtcTimestamp")  # jellyfin
                or json_data.get("Date")  # emby
            )
        )
