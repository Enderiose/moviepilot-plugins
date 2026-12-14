import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from app.core.config import settings
from app.core.context import MediaInfo
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import MediaType


class TrendingShow(_PluginBase):
    # 插件名称
    plugin_name = "流行趋势轮播"
    # 插件描述
    plugin_desc = "在仪表板中显示流行趋势海报轮播图。TMDB 不可达时自动回退到上一次成功获取的数据，不再显示「无数据」。"
    # 插件图标
    plugin_icon = "TrendingShow.jpg"
    # 插件版本
    plugin_version = "1.7"
    # 插件作者
    plugin_author = "jxxghp"
    # 作者主页
    author_url = "https://github.com/jxxghp"
    # 插件配置项ID前缀
    plugin_config_prefix = "trendingshow_"
    # 加载顺序
    plugin_order = 99
    # 可使用的用户级别
    auth_level = 1

    _enable: bool = False
    _small_dev_size: str = "small"
    _big_dev_size: str = "large"
    # 背景图尺寸（TMDB 支持 w500/w780/w1280/original）
    _image_size: str = "w1280"
    # 离线回退
    _stale_fallback: bool = True
    # 失败重试次数（不含首次）
    _retry_times: int = 2
    # 回退缓存有效期（天），0 = 永不过期
    _cache_days: int = 30
    # 图片可用性校验（TMDB 偶发 path 存在但文件 404，导致轮播空白）
    _verify_image: bool = True
    # 图片走 MoviePilot 同源代理（避开本机 DNS/hosts 对 image.tmdb.org 的干扰）
    _use_image_proxy: bool = False

    # 缓存键
    _CACHE_KEY = "trending_cache"
    # 请求超时（秒）
    _TIMEOUT = 20
    # 可选图片尺寸
    _IMAGE_SIZES = ("w500", "w780", "w1280", "original")
    # 图片校验结果内存缓存（url -> (ok, ts)）
    _img_ok_cache: Dict[str, Tuple[bool, float]] = {}
    _img_lock = threading.Lock()
    _IMG_OK_TTL = 3600
    # 重试间隔（秒）
    _RETRY_DELAY = 1.5
    # 取数锁：仪表板可能被多个客户端并发刷新
    _fetch_lock = threading.Lock()

    def init_plugin(self, config: dict = None):
        config = config or {}
        self._enable = config.get("enable") or False
        self._small_dev_size = config.get("small_dev_size") or "small"
        self._big_dev_size = config.get("big_dev_size") or "large"
        image_size = config.get("image_size") or "w1280"
        self._image_size = image_size if image_size in self._IMAGE_SIZES else "w1280"
        self._verify_image = config.get("verify_image", True)
        self._use_image_proxy = config.get("use_image_proxy", False)
        self._stale_fallback = config.get("stale_fallback", True)
        self._retry_times = self._to_int(config.get("retry_times"), 2, 0, 5)
        self._cache_days = self._to_int(config.get("cache_days"), 30, 0, 3650)

    @staticmethod
    def _to_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, number))

    # ------------------------------------------------------------------ 取数

    @staticmethod
    def _trending_url() -> str:
        """
        拼 TMDB 流行趋势接口地址，兼容用户把 TMDB_API_DOMAIN 配成完整 URL 的情况。
        """
        domain = (settings.TMDB_API_DOMAIN or "api.themoviedb.org").strip()
        if domain.startswith("http://") or domain.startswith("https://"):
            return f"{domain.rstrip('/')}/3/trending/all/week"
        return f"https://{domain.rstrip('/')}/3/trending/all/week"

    def _request_trending(self) -> Optional[List[dict]]:
        """
        请求一次 TMDB 趋势接口。
        :return: 原始 dict 列表；失败返回 None
        """
        params = {
            "api_key": settings.TMDB_API_KEY,
            "language": settings.TMDB_LOCALE or "zh-CN",
            "page": 1,
        }
        headers = {"User-Agent": getattr(settings, "NORMAL_USER_AGENT", None) or "MoviePilot"}
        try:
            resp = requests.get(
                self._trending_url(),
                params=params,
                proxies=settings.PROXY or None,
                timeout=self._TIMEOUT,
                headers=headers,
                verify=False,
            )
        except Exception as err:
            logger.warn(f"【TrendingShow】请求 TMDB 失败：{err!r}")
            return None

        status = getattr(resp, "status_code", None)
        if status != 200:
            logger.warn(f"【TrendingShow】TMDB 返回异常状态码：{status}")
            return None
        try:
            data = resp.json()
        except Exception as err:
            logger.warn(f"【TrendingShow】TMDB 响应不是合法 JSON：{err!r}")
            return None

        items = (data or {}).get("results") or []
        return items or None

    def _fetch_items(self) -> Tuple[Optional[List[dict]], bool]:
        """
        取趋势数据，失败时按配置回退到上一次成功的缓存。
        :return: (items, from_cache)
        """
        attempts = max(0, self._retry_times) + 1
        for attempt in range(attempts):
            items = self._request_trending()
            if items:
                self._save_cache(items)
                return items, False
            if attempt < attempts - 1:
                time.sleep(self._RETRY_DELAY)

        # 全部失败 → 回退缓存
        if self._stale_fallback:
            cached = self._load_cache()
            if cached:
                logger.warn(
                    f"【TrendingShow】TMDB 连续 {attempts} 次不可达，"
                    f"回退到 {cached['ts_text']} 的缓存数据（{len(cached['items'])} 条）"
                )
                return cached["items"], True
        return None, False

    # ------------------------------------------------------------------ 缓存

    def _save_cache(self, items: List[dict]):
        try:
            self.save_data(self._CACHE_KEY, {"ts": int(time.time()), "items": items})
        except Exception as err:
            logger.warn(f"【TrendingShow】写入缓存失败：{err!r}")

    def _load_cache(self) -> Optional[dict]:
        try:
            cache = self.get_data(self._CACHE_KEY)
        except Exception as err:
            logger.warn(f"【TrendingShow】读取缓存失败：{err!r}")
            return None
        if not cache or not isinstance(cache, dict):
            return None
        items = cache.get("items") or []
        if not items:
            return None

        ts = int(cache.get("ts") or 0)
        if self._cache_days and ts:
            age_days = (time.time() - ts) / 86400
            if age_days > self._cache_days:
                logger.warn(
                    f"【TrendingShow】缓存已过期（{age_days:.1f} 天 > 上限 {self._cache_days} 天），不再使用"
                )
                return None
        try:
            ts_text = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "未知时间"
        except (ValueError, OSError):
            ts_text = "未知时间"
        return {"ts": ts, "ts_text": ts_text, "items": items}

    @staticmethod
    def _to_medias(items: Optional[List[dict]]) -> List[MediaInfo]:
        medias: List[MediaInfo] = []
        for info in items or []:
            if not isinstance(info, dict):
                continue
            media_type = info.get("media_type")
            if media_type not in ("movie", "tv"):
                continue
            data = dict(info)
            data["media_type"] = MediaType.MOVIE if media_type == "movie" else MediaType.TV
            try:
                medias.append(MediaInfo(tmdb_info=data))
            except Exception as err:
                logger.debug(f"【TrendingShow】跳过无法解析的条目：{err!r}")
                continue
        return medias

    @staticmethod
    def _pick_image(media: MediaInfo, size: str) -> Optional[str]:
        """
        取轮播图地址：优先背景图，缺失时回退海报；并把 TMDB 的 original 尺寸
        换成指定尺寸（original 单张可达 2~3 MB，仪表板根本用不到）。
        """
        for path in (media.backdrop_path, media.poster_path):
            if not path:
                continue
            if "/original/" in path:
                return path.replace("/original/", f"/{size}/")
            return path
        return None

    def _image_ok(self, url: str) -> bool:
        """
        HEAD 校验图片是否真实存在。TMDB 偶发 backdrop_path 有值但文件已 404，
        浏览器拿不到图 → 轮播空白。校验结果缓存 1 小时；校验本身异常时放行（不阻断渲染）。
        """
        if not url:
            return False
        if not self._verify_image:
            return True
        now = time.time()
        with self._img_lock:
            hit = self._img_ok_cache.get(url)
        if hit and now - hit[1] < self._IMG_OK_TTL:
            return hit[0]
        ok = True
        try:
            resp = requests.head(
                url,
                proxies=settings.PROXY or None,
                timeout=5,
                headers={"User-Agent": getattr(settings, "NORMAL_USER_AGENT", None) or "MoviePilot"},
                verify=False,
            )
            ok = getattr(resp, "status_code", 0) in (200, 206)
        except Exception as err:
            # 网络异常/超时不能当作「坏图」：不写缓存，下次重新校验
            logger.debug(f"【TrendingShow】图片校验异常（放行）：{url} {err!r}")
            return True
        with self._img_lock:
            if len(self._img_ok_cache) > 500:
                self._img_ok_cache.clear()
            self._img_ok_cache[url] = (ok, now)
        return ok

    def _wrap_url(self, url: str) -> str:
        """
        把外网图片改写成 MoviePilot 同源图片代理：
        - 浏览器只请求 MoviePilot（同源），不再直连 image.tmdb.org
        - 后端用 settings.PROXY 取图，并写磁盘缓存（cache=true），一次成功即稳定
        """
        if not url or not self._use_image_proxy:
            return url
        return f"api/v1/system/img/1?imgurl={quote(url, safe='')}&cache=true"

    def _verify_slides(self, candidates: List[Tuple[MediaInfo, str]], size: str) -> List[Tuple[MediaInfo, str]]:
        """
        并发校验候选图片，坏图回退到海报；海报也不可用则跳过该条目。
        """
        if not self._verify_image or not candidates:
            return candidates
        with ThreadPoolExecutor(max_workers=8) as pool:
            oks = list(pool.map(lambda item: self._image_ok(item[1]), candidates))
        result: List[Tuple[MediaInfo, str]] = []
        for (media, src), ok in zip(candidates, oks):
            if ok:
                result.append((media, src))
                continue
            poster = media.poster_path or ""
            if "/original/" in poster:
                poster = poster.replace("/original/", f"/{size}/")
            if poster and self._image_ok(poster):
                result.append((media, poster))
            else:
                logger.warn(f"【TrendingShow】跳过无可用图片的条目：{media.title}")
        return result

    # ------------------------------------------------------------------ 插件接口

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        pass

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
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
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable',
                                            'label': '启用插件',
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
                                            'model': 'small_dev_size',
                                            'label': '小屏幕组件规格',
                                            'items': [
                                                {"title": "迷你", "value": "mini"},
                                                {"title": "小型", "value": "small"},
                                                {"title": "中型", "value": "medium"},
                                                {"title": "大型", "value": "large"}
                                            ]
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'model': 'big_dev_size',
                                            'label': '大屏幕组件规格',
                                            'items': [
                                                {"title": "迷你", "value": "mini"},
                                                {"title": "小型", "value": "small"},
                                                {"title": "中型", "value": "medium"},
                                                {"title": "大型", "value": "large"}
                                            ]
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'model': 'image_size',
                                            'label': '背景图尺寸',
                                            'items': [
                                                {"title": "w500（最省流量）", "value": "w500"},
                                                {"title": "w780", "value": "w780"},
                                                {"title": "w1280（推荐）", "value": "w1280"},
                                                {"title": "original（原图，最大）", "value": "original"}
                                            ],
                                            'hint': 'original 单张可达 2~3 MB，加载慢时轮播会空白',
                                            'persistent-hint': True,
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'verify_image',
                                            'label': '校验图片可用性',
                                            'hint': 'TMDB 偶发图片 404，开启后坏图自动回退海报，避免轮播空白',
                                            'persistent-hint': True,
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'use_image_proxy',
                                            'label': '图片走 MoviePilot 代理',
                                            'hint': '浏览器只请求 MoviePilot（同源），由后端取图并缓存；可绕开本机 DNS/hosts 对 image.tmdb.org 的干扰',
                                            'persistent-hint': True,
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
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'stale_fallback',
                                            'label': 'TMDB 不可达时回退旧数据',
                                            'hint': '关闭后行为与内置版一致：取不到就显示「无数据」',
                                            'persistent-hint': True,
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'retry_times',
                                            'label': '失败重试次数',
                                            'type': 'number',
                                            'min': 0,
                                            'max': 5,
                                            'hint': '0~5，每次重试间隔 1.5 秒',
                                            'persistent-hint': True,
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'cache_days',
                                            'label': '回退缓存有效期（天）',
                                            'type': 'number',
                                            'min': 0,
                                            'max': 3650,
                                            'hint': '0 表示永不过期',
                                            'persistent-hint': True,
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
                                            'text': '本版本在原始插件基础上增加了「请求重试 + 离线回退」：'
                                                    'TMDB 接口不可达时，用插件数据目录中保存的上一次成功数据渲染仪表板，'
                                                    '避免轮播区域整块变成「无数据」。'
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enable": self._enable,
            "small_dev_size": self._small_dev_size,
            "big_dev_size": self._big_dev_size,
            "image_size": self._image_size,
            "verify_image": self._verify_image,
            "use_image_proxy": self._use_image_proxy,
            "stale_fallback": self._stale_fallback,
            "retry_times": self._retry_times,
            "cache_days": self._cache_days,
        }

    def get_page(self) -> List[dict]:
        pass

    def get_dashboard(self, **kwargs) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], List[dict]]]:
        """
        获取插件仪表盘页面，需要返回：1、仪表板col配置字典；2、全局配置（自动刷新等）；3、仪表板页面元素配置json（含数据）
        1、col配置参考：
        {
            "cols": 12, "md": 6
        }
        2、全局配置参考：
        {
            "refresh": 10 // 自动刷新时间，单位秒
        }
        3、页面配置使用Vuetify组件拼装，参考：https://vuetifyjs.com/
        """
        # 列配置
        size_config = {
            "mini": {"cols": {"cols": 12, "md": 4}, "height": 160},
            "small": {"cols": {"cols": 12, "md": 6}, "height": 262},
            "medium": {"cols": {"cols": 12, "md": 8}, "height": 335},
            "large": {"cols": {"cols": 12, "md": 12}, "height": 500}
        }

        is_mobile = self.is_mobile(kwargs.get('user_agent') or "")
        if is_mobile:
            config = size_config.get(self._small_dev_size, size_config["large"])
        else:
            config = size_config.get(self._big_dev_size, size_config["small"])

        cols = config["cols"]
        height = config["height"]
        # 全局配置
        attrs = {
            "border": False
        }

        # 获取流行趋势数据（含重试 + 离线回退）
        with self._fetch_lock:
            items, from_cache = self._fetch_items()
        medias = self._to_medias(items)

        # 移动端 mini 用更小的图；其余按配置尺寸（默认 w1280，不用 original 大图）
        image_size = "w500" if (is_mobile and self._small_dev_size == "mini") else self._image_size
        candidates: List[Tuple[MediaInfo, str]] = []
        for media in medias:
            src = self._pick_image(media, image_size)
            if src:
                candidates.append((media, src))
            if len(candidates) >= 12:
                break
        slides = self._verify_slides(candidates, image_size)[:10]
        # 图片改走同源代理（校验用原始 URL，改写放到校验之后）
        slides = [(media, self._wrap_url(src)) for media, src in slides]

        if not slides:
            elements = [
                {
                    'component': 'VCard',
                    'content': [
                        {
                            'component': 'VCardText',
                            'props': {
                                'class': 'text-center',
                            },
                            'content': [
                                {
                                    'component': 'span',
                                    'props': {
                                        'class': 'text-h6'
                                    },
                                    'text': '无数据'
                                }
                            ]
                        }
                    ]
                }
            ]
        else:
            elements = [
                {
                    'component': 'VCard',
                    'props': {
                        'class': 'p-0'
                    },
                    'content': [
                        {
                            'component': 'VCarousel',
                            'props': {
                                'continuous': True,
                                'show-arrows': 'hover',
                                'hide-delimiters': True,
                                'cycle': True,
                                'interval': 10000,
                                'height': height
                            },
                            'content': [
                                {
                                    'component': 'VCarouselItem',
                                    'props': {
                                        'src': src,
                                        'cover': True,
                                        'position': 'top'
                                    },
                                    'content': [
                                        {
                                            'component': 'VCardText',
                                            'props': {
                                                'class': 'w-full flex flex-col flex-wrap justify-end align-left text-white absolute bottom-0 pa-4',
                                            },
                                            'content': [
                                                {
                                                    'component': 'h1',
                                                    'props': {
                                                        'class': 'mb-1 text-white text-shadow font-extrabold text-xl line-clamp-2 overflow-hidden text-ellipsis ...'
                                                    },
                                                    'html': f"{media.title} <span class='text-sm font-normal'>{media.year}</span>",
                                                },
                                                {
                                                    'component': 'span',
                                                    'props': {
                                                        'class': 'text-shadow line-clamp-2 overflow-hidden text-ellipsis ...'
                                                    },
                                                    'text': media.overview,
                                                }
                                            ]
                                        }
                                    ]
                                } for media, src in slides
                            ]
                        }
                    ]
                }]

        return cols, attrs, elements

    def get_state(self) -> bool:
        return self._enable

    def stop_service(self):
        pass

    @staticmethod
    def is_mobile(user_agent):
        mobile_keywords = [
            'Mobile', 'iPhone', 'Android', 'Kindle', 'Opera Mini', 'Opera Mobi'
        ]
        for keyword in mobile_keywords:
            if re.search(keyword, user_agent, re.IGNORECASE):
                return True
        return False
