"""优酷探索插件：把优酷剧集、电影、动漫等分类筛选数据接入 MoviePilot 探索。"""
import asyncio
import hashlib
import json
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app import schemas
from app.plugins import _PluginBase
from app.schemas import DiscoverSourceEventData, MediaRecognizeConvertEventData, Response
from app.schemas.types import ChainEventType, MediaSource, MediaType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import MetaInfo
from app.sdk.network import RequestUtils

# 优酷 mtop 列表接口
LIST_API = "mtop.youku.columbus.home.query"
LIST_VERSION = "1.0"
LIST_URL = f"https://acs.youku.com/h5/{LIST_API}/{LIST_VERSION}/"
APP_KEY = "24679788"
LIST_REFERER = "https://www.youku.com/ku/webhome/list"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# 接口单页固定返回的节目数量上限
PAGE_SIZE = 30

# 探索页分类标识到优酷频道名称的映射
MTYPE_CATEGORY = {
    "all": "全部",
    "tv": "电视剧",
    "movie": "电影",
    "variety": "综艺",
    "anime": "动漫",
    "child": "少儿",
    "documentary": "纪录片",
    "culture": "文化",
    "sports": "体育",
    "game": "游戏",
}

# 分类显示名称
MTYPE_LABEL = {
    "all": "全部",
    "tv": "剧集",
    "movie": "电影",
    "variety": "综艺",
    "anime": "动漫",
    "child": "少儿",
    "documentary": "纪录片",
    "culture": "人文",
    "sports": "体育",
    "game": "游戏",
}

# 分类对应的资费参数名，None 表示该分类不提供资费筛选
PAY_KEY = {
    "all": "pay_type",
    "tv": "status_type",
    "movie": "pay_type",
    "anime": "pay_type",
    "variety": "status_type",
    "child": "pay_type",
    "documentary": "pay_type",
    "culture": "pay_type",
    "sports": None,
    "game": None,
}

# 分类对应的状态参数名，None 表示该分类不提供状态筛选
STATUS_KEY = {
    "all": None,
    "tv": None,
    "movie": None,
    "anime": "completed",
    "variety": None,
    "child": "age",
    "documentary": None,
    "culture": None,
    "sports": "status_type",
    "game": "status_type",
}

# 各分类的筛选分组配置，值与优酷筛选树保持一致
FILTER_GROUPS: Dict[str, Dict[str, Any]] = {
    "all": {
        "pay": [("免费", "0"), ("会员", "2"), ("付费", "1"), ("限免中", "3")],
        "sort": [("热度最高", "7"), ("最多播放", "2"), ("最新上线", "1")],
    },
    "tv": {
        "area": [
            ("内地", "中国内地"), ("中国香港", "中国香港"), ("中国台湾", "中国台湾"),
            ("韩国", "韩国"), ("美国", "美国"), ("英国", "英国"), ("日本", "日本"),
            ("泰国", "泰国"),
        ],
        "tags": [
            ("青春", "青春"), ("古装", "古装"), ("爱情", "爱情"), ("都市", "都市"),
            ("喜剧", "喜剧,搞笑"), ("战争", "战争"), ("军旅", "军旅"), ("谍战", "谍战"),
            ("偶像", "偶像"), ("警匪", "警匪"), ("冒险", "冒险"), ("穿越", "穿越"),
            ("仙侠", "仙侠"), ("武侠", "武侠"), ("悬疑", "悬疑"), ("罪案", "罪案"),
            ("家庭", "家庭"), ("历史", "历史"), ("年代", "年代"), ("农村", "农村"),
        ],
        "pay": [("独播", "1"), ("自制", "7"), ("免费", "0"), ("会员", "2"), ("限免中", "3")],
        "sort": [("热度最高", "7"), ("最新上线", "1")],
        "theatre": [
            ("人间宝酷", "0"), ("白夜剧场", "1"), ("生花剧场", "2"),
            ("港剧场", "3"), ("都市剧场", "4"), ("合家欢剧场", "5"),
        ],
        "award": [
            ("白玉兰", "白玉兰奖"), ("飞天", "中国电视剧飞天奖"),
            ("金鹰", "中国电视金鹰奖"), ("万千星辉", "万千星辉颁奖典礼"),
        ],
    },
    "movie": {
        "area": [
            ("内地", "中国内地"), ("中国香港", "中国香港"), ("中国台湾", "中国台湾"),
            ("美国", "美国"), ("印度", "印度"), ("英国", "英国"), ("法国", "法国"),
            ("日本", "日本"), ("韩国", "韩国"), ("泰国", "泰国"), ("欧洲", "欧洲"),
        ],
        "tags": [
            ("喜剧", "喜剧,搞笑"), ("动作", "动作"), ("怪兽", "怪兽"), ("战争", "战争"),
            ("爱情", "爱情"), ("悬疑", "悬疑"), ("武侠", "武侠"), ("奇幻", "奇幻"),
            ("科幻", "科幻"), ("冒险", "冒险"), ("警匪", "警匪"), ("动画", "动画"),
            ("惊悚", "惊悚"), ("犯罪", "犯罪"), ("恐怖", "恐怖"), ("剧情", "剧情"),
            ("历史", "历史"), ("纪录片", "纪录片"), ("传记", "传记"), ("歌舞", "歌舞"),
            ("短片", "短片"), ("运动", "运动"), ("其他", "其他"),
        ],
        "pay": [("免费", "0"), ("会员", "2"), ("付费", "1")],
        "sort": [("热度最高", "7"), ("最多播放", "2"), ("最新上线", "1"), ("最好评", "3")],
        "source": [
            ("院线", "1"), ("网络电影", "0"), ("独播", "2"), ("高清修复", "3"),
            ("帧享", "4"), ("粤语", "6"), ("国配", "7"),
        ],
        "movie_theatre": [
            ("爆笑影厅", "0"), ("港片影厅", "1"), ("文艺影厅", "2"), ("黑灯影厅", "3"),
        ],
        "brand": [
            ("优酷出品", "0"), ("环球", "1"), ("迪士尼", "2"), ("索尼", "3"),
            ("派拉蒙", "4"), ("华纳", "5"), ("邵氏", "6"), ("漫威", "7"), ("DC", "8"),
            ("皮克斯", "9"), ("梦工厂", "10"), ("照明娱乐", "11"), ("银河映像", "12"),
            ("开心麻花", "13"), ("英皇", "14"), ("追光动画", "15"), ("20世纪影业", "16"),
        ],
        "award": [
            ("奥斯卡金像奖", "奥斯卡金像奖"), ("华表奖", "中国电影华表奖"),
            ("金鸡奖", "中国电影金鸡奖"), ("百花奖", "大众电影百花奖"),
            ("香港金像奖", "香港电影金像奖"), ("金球奖", "金球奖"),
        ],
    },
    "anime": {
        "area": [
            ("内地", "中国内地"), ("日本", "日本"), ("美国", "美国"),
            ("中国台湾", "中国台湾"), ("其他", "其他"),
        ],
        "tags": [
            ("热血", "热血,战斗"), ("励志", "励志"), ("玄幻", "玄幻"), ("古风", "历史,古风"),
            ("动态漫", "动态漫画"), ("恋爱", "恋爱"), ("青春", "青春"), ("校园", "校园"),
            ("运动", "社团,运动"), ("科幻", "科幻"), ("冒险", "冒险"), ("魔法", "魔法"),
            ("日常", "日常"), ("治愈", "治愈"), ("机战", "机战"), ("推理", "推理"),
            ("都市", "都市"), ("小说改", "小说改编"), ("游戏改", "游戏改编"),
            ("漫画改", "漫画改编"), ("特摄", "特摄"), ("布袋戏", "布袋戏"),
        ],
        "pay": [("免费", "0"), ("会员", "2"), ("付费", "1")],
        "status": [("更新中", "0"), ("已完结", "1")],
        "sort": [("最多播放", "2"), ("最好评", "3"), ("最新上线", "1")],
    },
    "variety": {
        "tags": [
            ("搞笑", "搞笑"), ("偶像", "偶像"), ("舞蹈", "舞蹈"), ("音乐", "音乐"),
            ("情感", "情感"), ("喜剧", "喜剧,搞笑"), ("体育", "体育"), ("游戏", "游戏"),
            ("相声", "相声"), ("婚恋", "婚恋"), ("时尚", "时尚"), ("晚会", "晚会"),
            ("明星访谈", "明星访谈"), ("亲子", "亲子"), ("生活", "生活"), ("文化", "文化"),
            ("美食", "美食"), ("旅游", "旅游"), ("益智", "益智"),
        ],
        "pay": [
            ("免费", "0"), ("会员", "2"), ("付费", "1"), ("自制", "3"),
            ("独播", "4"), ("电视综艺", "6"),
        ],
        "sort": [("热度最高", "7"), ("最新更新", "8"), ("最近开播", "9"), ("最多评论", "4")],
        "theatre": [
            ("酷酷综", "6"), ("小甜综", "7"), ("戏精剧场", "8"), ("德云社", "12"),
            ("下饭搭子", "9"), ("荷尔蒙现场", "10"), ("大笑特笑", "11"),
        ],
    },
    "child": {
        "area": [("中国", "中国,香港,台湾"), ("美国", "美国"), ("英国", "英国"), ("其他国家", "其他")],
        "tags": [
            ("动画", "动画"), ("儿歌", "儿歌"), ("玩具", "玩具"), ("动画电影", "电影"),
            ("纪录片", "纪录片"), ("绘本故事", "绘本故事"), ("少儿综艺", "少儿综艺"),
            ("音频", "音频"), ("冒险", "冒险"), ("益智", "益智"), ("幽默", "幽默"),
            ("机甲", "机甲"), ("公主魔法", "公主,魔法"), ("交通工具", "交通工具"),
            ("恐龙", "恐龙"), ("科幻", "科幻"), ("科普", "科普"), ("热血", "热血"),
            ("动物", "动物"), ("认知启蒙", "认知启蒙"),
        ],
        "pay": [("会员", "2"), ("免费", "0"), ("付费", "1")],
        "status": [("0-2岁", "0-2"), ("3-6岁", "3-6"), ("7-12岁", "7-12"), ("12岁以上", "12岁以上")],
        "character": [
            ("小猪佩奇", "小猪佩奇"), ("宝贝赳赳", "JOJO"), ("喜羊羊", "喜羊羊"),
            ("汪汪队", "汪汪队"), ("熊出没", "熊大"), ("奶龙", "奶龙"),
            ("猪猪侠", "猪猪侠"), ("萌鸡小队", "萌鸡小队"), ("叶罗丽", "叶罗丽"),
            ("奇妙萌可", "爱心萌可"), ("海绵宝宝", "海绵宝宝"),
        ],
        "sort": [("最多播放", "2"), ("最新上线", "1"), ("最多收藏", "5")],
    },
    "documentary": {
        "tags": [
            ("美食", "美食"), ("自然", "自然"), ("历史", "历史"), ("探险", "探险"),
            ("军事", "军事"), ("人物", "人物"), ("宇宙", "宇宙"), ("刑侦", "刑侦"),
            ("社会", "社会"), ("科技", "科技"), ("旅游", "旅游"), ("知识", "知识"),
        ],
        "pay": [("付费", "1"), ("免费", "0"), ("会员", "2"), ("限免中", "3")],
        "sort": [("热度最高", "7"), ("最新上线", "1"), ("最好评", "3"), ("最多收藏", "5")],
        "company": [
            ("BBC", "bbc,british"),
            ("央视", "央视,中央电视台,cctv,中国广播电影电视节目交易中心"),
            ("国家地理", "国家地理"), ("Love Nature", "love nature"),
            ("LGI", "looking"), ("A&E", "ae"), ("OTF", "fence"),
        ],
    },
    "culture": {
        "tags": [
            ("谈话", "谈话"), ("脱口秀", "脱口秀"), ("访谈", "访谈"), ("视频播客", "视频播客"),
            ("历史", "历史"), ("戏曲曲艺", "戏曲,曲艺"), ("健康", "健康"), ("演出", "演出"),
            ("科普生活", "科普生活"), ("文学", "文学"), ("国学", "国学"), ("艺术", "艺术"),
            ("培训课程", "培训课程"), ("有声书", "有声书"), ("畅听", "畅听"),
        ],
        "pay": [("免费", "0"), ("会员", "2"), ("付费", "1")],
        "sort": [("热度最高", "7"), ("最新上线", "1"), ("最好评", "3"), ("最多收藏", "5")],
        "people": [
            ("窦文涛", "窦文涛"), ("马未都", "马未都"), ("白岩松", "白岩松"),
            ("梅毅", "梅毅"), ("陈鲁豫", "陈鲁豫"), ("樊登", "樊登"),
            ("罗振宇", "罗振宇"), ("蒋方舟", "蒋方舟"), ("其他", "其他"),
        ],
    },
    "sports": {
        "tags": [("篮球", "篮球"), ("足球", "足球"), ("台球", "台球"), ("CBA", "CBA"), ("钓鱼", "钓鱼")],
        "status": [("独播", "6"), ("VIP", "4"), ("免费", "5")],
        "sort": [("最多播放", "2"), ("最好评", "3"), ("最新上线", "1")],
    },
    "game": {
        "tags": [
            ("剧情动画", "剧情动画,动画"), ("解说实况", "实况,解说"),
            ("游戏资讯", "资讯,游戏文化,展会活动"), ("悬疑推理", "解密,推理,侦探"),
            ("IP系列", "动漫IP,少儿IP,影视IP"), ("电竞赛事", "电子竞技"),
        ],
        "game_brand": [
            ("迷你世界", "迷你世界"), ("植物僵尸", "植物僵尸"), ("我的世界", "我的世界"),
            ("趣味游戏", "茶杯头,车祸模拟器,蛋仔派对,愤怒的小鸟,火柴人,糖豆人,躺平发育,香肠派对,樱花校园模拟器,周五夜放克"),
            ("王者荣耀", "王者荣耀"),
            ("射击游戏", "和平精英,荒野行动,绝地求生,生死狙击,使命召唤,守望先锋,穿越火线,CSGO"),
            ("单机主机", "艾尔登法环,光环无限,孤岛惊魂,荒岛求生,极限竞速,地平线,双人成型"),
            ("生存游戏", "舟生存进化,荒岛求生,明日之后,木筏求生"),
            ("剧本桌游", "剧本杀"),
            ("棋牌", "斗地主,云顶之弈,多多自走棋,三国杀,炉石传说"),
        ],
        "status": [("免费", "0"), ("会员", "2"), ("独播", "4"), ("更新中", "5"), ("已完结", "6")],
        "sort": [("热度最高", "7"), ("最新上线", "1"), ("最新更新", "8")],
    },
}

# 年份筛选项，按当前年份动态生成最近 15 年
YEAR_ITEMS = [("即将上线", "0")] + [
    (str(year), str(year)) for year in range(datetime.now().year, datetime.now().year - 15, -1)
] + [("更早", "-2010")]

# 全部、人文、电影、综艺、动漫、纪录片按 App 筛选条没有「即将上线」
YEAR_ITEMS_NO_COMING = [
    (str(year), str(year)) for year in range(datetime.now().year, datetime.now().year - 15, -1)
] + [("更早", "-2010")]

# 翻页切片使用的地区顺序，优酷筛选接口每页只给 30 条，用地区切片继续取数
# 奖项合集里 App 端没有展示的条目（网页合集多出来的 2 部）
AWARD_EXCLUDE_IDS = {
    "dbaaefe0170847c7bfb4",  # 我的天才女友 第二季
    "cbfc0eca962411de83b1",  # 新结婚时代
}

# 翻页请求必须携带网页端的埋点 session：只带 scene、id、pageName 等单个字段都会返回 0 条，
# 且其中 category 必须与当前分类一致，否则同样拿不到数据。
PAGING_SESSION: Dict[str, Any] = {
    "trackInfo": {},
    "spmA": "a2hkl",
    "level": 2,
    "spmC": "drawer2",
    "spmB": "12701310",
    "experimentBucketId": 7524,
    "index": 1,
    "pageId": 8733,
    "pageName": "page_tnavigate",
    "scene": "search_component_paging",
    "xPcCaller": "cms_mobile_new",
    "scmB": "manual",
    "path": "",
    "scmA": "20140719",
    "scmC": "51118",
    "tab": "",
    "experimentId": 2893,
    "from": "ALL",
    "id": 303015,
}


class YoukuDiscover(_PluginBase):
    """优酷探索插件，为探索页提供优酷分类浏览与筛选数据源。"""

    plugin_name = "优酷探索"
    plugin_desc = "让探索支持优酷剧集、电影、动漫、综艺等分类浏览与筛选。"
    plugin_icon = (
        "https://img.alicdn.com/imgextra/i2/O1CN01BeAcgL1ywY0G5nSn8_"
        "!!6000000006643-2-tps-195-195.png"
    )
    plugin_version = "1.9.3"
    plugin_author = "qsxazcv"
    plugin_config_prefix = "youkudiscover_"
    plugin_order = 98
    auth_level = 1

    _enabled = False
    _identity_cache_key = "media_identity"
    _cookies: Dict[str, str] = {}
    _token_time = 0.0
    _token_lock = threading.Lock()
    _detail_cache: Dict[str, Dict[str, Any]] = {}
    _detail_cache_time: float = 0.0
    _paging_state: Dict[str, Dict[str, Any]] = {}
    _paging_lock = threading.Lock()

    def init_plugin(self, config: dict = None) -> None:
        """根据插件配置初始化启用状态并登记图片域名。"""
        self.stop_service()
        self._cookies = {}
        self._paging_state = {}
        self._enabled = bool(config.get("enabled")) if config else False
        for domain in ("ykimg.com", "alicdn.com"):
            if domain not in settings.SECURITY_IMAGE_DOMAINS:
                settings.SECURITY_IMAGE_DOMAINS.append(domain)

    def get_state(self) -> bool:
        """返回插件是否已启用。"""
        return self._enabled

    def get_module(self) -> Dict[str, Any]:
        """返回优酷媒体识别模块。"""
        return {
            "recognize_media": self.recognize_media,
            "async_recognize_media": self.async_recognize_media,
        }

    @staticmethod
    def get_media_source() -> List[Dict[str, Any]]:
        """返回优酷媒体数据源声明。"""
        return [
            {
                "name": "优酷",
                "media_source": MediaSource("youku"),
                "media_types": [MediaType.MOVIE, MediaType.TV],
            }
        ]

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 端点列表。"""
        return [
            {
                "path": "/youku_discover",
                "endpoint": self.youku_discover,
                "methods": ["GET"],
                "summary": "优酷探索数据源",
                "description": "获取优酷分类筛选数据",
                "response_model": schemas.Response[List[schemas.MediaInfo]],
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """返回插件定时服务列表，本插件无需定时任务。"""
        return []

    def stop_service(self) -> None:
        """停止插件后台服务并释放缓存。"""
        self._detail_cache.clear()
        self._paging_state.clear()

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""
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
                            }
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
                                            "text": (
                                                "启用后，探索页会出现「优酷」数据源，筛选条按优酷 App 的"
                                                "分类与筛选项对齐：分类、地区、类型、年份、资费、排序，"
                                                "剧集另有剧场与奖项。优酷接口每次只返回 30 条，"
                                                "插件会在翻页时用地区、类型标签、年份、资费、剧场"
                                                "及其交叉组合切片继续取数并自动去重，翻到切片用尽为止。"
                                                "无需配置 Cookie。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {"enabled": False}

    def get_page(self) -> List[dict]:
        """返回插件详情页面。"""
        if not self._enabled:
            return []
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "success",
                    "variant": "tonal",
                    "text": "优酷探索已启用，请到「探索」页选择「优酷」数据源浏览。",
                },
            }
        ]

    @staticmethod
    def _clean(value: Any) -> Optional[str]:
        """把探索页传入的空值字符串清理为 None。"""
        if value is None:
            return None
        text = str(value).strip()
        if text in ("", "None", "null", "undefined", "-1"):
            return None
        return text

    @staticmethod
    def _sign(token: str, t: str, data: str) -> str:
        """计算 mtop H5 签名。"""
        return hashlib.md5(f"{token}&{t}&{APP_KEY}&{data}".encode("utf-8")).hexdigest()

    def _build_list_data(self, filter_param: str, category: str, page_no: int = 1) -> str:
        """构造优酷列表接口请求体。

        首屏用 nodeKey=ALL_ALL 且不带 session；后续页改用 nodeKey=ALL 并带上完整
        session，优酷才会按真正的 pageNo 返回同一筛选条件下的后续内容。
        """
        params = {
            "gray": "0",
            "pageNo": page_no,
            "utdid": "",
            "debug": 0,
            "bizKey": "kuflix_pc_home",
            "appPackageKey": "com.youku.pcweb",
            "appPackageId": "com.youku.pcweb",
            "ip": "127.0.0.1",
            "reqSubNode": 1,
            "showNodeList": 1,
            "nodeKey": "ALL_ALL" if page_no <= 1 else "ALL",
            "bizContext": json.dumps(
                {"filterParam": filter_param, "category": category}, ensure_ascii=False
            ),
        }
        if page_no > 1:
            session = dict(PAGING_SESSION)
            session["subIndex"] = PAGE_SIZE
            session["category"] = category
            params["session"] = json.dumps(session, ensure_ascii=False)
        payload = {
            "ms_codes": "2019061000",
            "params": json.dumps(params, ensure_ascii=False),
            "system_info": json.dumps(
                {
                    "device": "pcweb",
                    "os": "pcweb",
                    "ver": "1.0.0.0",
                    "userAgent": USER_AGENT,
                    "appPackageKey": "com.youku.pcweb",
                    "appPackageId": "com.youku.pcweb",
                },
                ensure_ascii=False,
            ),
        }
        return json.dumps(payload, ensure_ascii=False)

    def _request_list(self, data: str) -> Dict[str, Any]:
        """发起一次 mtop 列表请求并返回解析后的 JSON。"""
        t = str(int(time.time() * 1000))
        token = (self._cookies.get("_m_h5_tk") or "").split("_")[0]
        params = {
            "jsv": "2.6.1",
            "appKey": APP_KEY,
            "t": t,
            "sign": self._sign(token, t, data),
            "api": LIST_API,
            "v": LIST_VERSION,
            "type": "originaljson",
            "dataType": "json",
            "data": data,
        }
        headers = {"User-Agent": USER_AGENT, "Referer": LIST_REFERER}
        if self._cookies:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in self._cookies.items())
        res = RequestUtils(headers=headers).get_res(LIST_URL, params=params)
        if res is None:
            raise ConnectionError("无法连接优酷，请检查网络连接")
        if not res.ok:
            raise ValueError(f"优酷接口返回异常状态：{res.status_code}")
        for name in ("_m_h5_tk", "_m_h5_tk_enc", "mtop_partitioned_detect"):
            value = res.cookies.get(name)
            if value:
                self._cookies[name] = value
        self._token_time = time.time()
        return res.json()

    def _list_payload(self, filter_param: str, category: str, page_no: int = 1) -> Dict[str, Any]:
        """带令牌重试地获取列表数据。"""
        data = self._build_list_data(filter_param, category, page_no)
        with self._token_lock:
            payload: Dict[str, Any] = {}
            for _ in range(3):
                payload = self._request_list(data)
                ret = " ".join(payload.get("ret") or [])
                if "FAIL_SYS_TOKEN" not in ret:
                    break
                # 首次握手会下发 _m_h5_tk 与 _m_h5_tk_enc，拿到后立刻带 Cookie 重试
                if not self._cookies.get("_m_h5_tk"):
                    break
            return payload

    @staticmethod
    def _parse_cards(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """从列表响应中提取节目卡片。"""
        body = (
            (payload.get("data") or {})
            .get("2019061000", {})
            .get("data")
            or {}
        )
        cards: List[Dict[str, Any]] = []

        def walk(node: Dict[str, Any]) -> None:
            """深度遍历节点树收集节目卡片。"""
            data = node.get("data") or {}
            action = data.get("action") or {}
            if action.get("type") == "JUMP_TO_SHOW" and action.get("value"):
                cards.append(
                    {
                        "title": data.get("title") or "",
                        "show_id": str(action.get("value") or ""),
                        "img": data.get("img") or data.get("hImg") or "",
                        "himg": data.get("hImg") or "",
                        "tags": [
                            (tag.get("text") or {}).get("title") or ""
                            for tag in (data.get("tags") or [])
                        ],
                        "desc": data.get("desc") or "",
                    }
                )
            for child in node.get("nodes") or []:
                walk(child)

        for node in body.get("nodes") or []:
            walk(node)
        return cards

    @staticmethod
    def _poster(url: str) -> Optional[str]:
        """把优酷海报地址规范为 HTTPS。"""
        if not url:
            return None
        if url.startswith("//"):
            return f"https:{url}"
        if url.startswith("http://"):
            return "https://" + url[len("http://"):]
        return url

    def _remember_identity(
        self,
        show_id: str,
        title: str,
        year: Optional[str] = None,
        media_type: Optional[MediaType] = None,
    ) -> None:
        """记住节目身份、年份与频道类型，供后续媒体识别和跨源转换使用。"""
        identities = self.get_data(self._identity_cache_key) or {}
        current = identities.get(str(show_id)) or {}
        identities[str(show_id)] = {
            "title": title or current.get("title"),
            "year": year or current.get("year"),
            "type": (
                media_type.value if isinstance(media_type, MediaType) else media_type
            ) or current.get("type"),
        }
        self.save_data(self._identity_cache_key, dict(list(identities.items())[-2000:]))

    def _get_identity(self, show_id: str) -> Dict[str, Any]:
        """读取缓存的节目身份。"""
        identities = self.get_data(self._identity_cache_key) or {}
        return identities.get(str(show_id)) or {}

    def _fetch_detail(self, show_id: str) -> Dict[str, Any]:
        """抓取优酷节目详情页并解析标题、年份、类型与海报。"""
        now = time.time()
        if now - self._detail_cache_time > 1800:
            self._detail_cache.clear()
            self._detail_cache_time = now
        if show_id in self._detail_cache:
            return self._detail_cache[show_id]
        url = f"https://v.youku.com/video?s={show_id}"
        headers = {"User-Agent": USER_AGENT, "Referer": "https://www.youku.com/"}
        res = RequestUtils(headers=headers).get_res(url)
        if res is None or not res.ok:
            return {}
        html = res.text or ""
        marker = "window.__INITIAL_DATA__"
        index = html.find(marker)
        if index < 0:
            return {}
        segment = html[index + len(marker):]
        segment = segment[segment.find("=") + 1:].lstrip()
        try:
            data, _ = json.JSONDecoder().raw_decode(segment)
        except (ValueError, TypeError):
            return {}
        extra = ((data.get("pageMap") or {}).get("extra")) or {}
        release = str(extra.get("showReleaseTime") or "")
        detail = {
            "title": extra.get("showName") or "",
            "year": release[:4] if len(release) >= 4 else None,
            "category": extra.get("showCategory") or "",
            "poster": self._poster(extra.get("showImg") or ""),
            "episode_total": extra.get("episodeTotal"),
            "completed": extra.get("completed"),
        }
        if detail["title"]:
            self._detail_cache[show_id] = detail
        return detail

    def _build_filter_param(
        self,
        mtype: str,
        tags: Optional[str],
        area: Optional[str],
        year: Optional[str],
        pay: Optional[str],
        status: Optional[str],
        sort: Optional[str],
        theatre: Optional[str] = None,
        award: Optional[str] = None,
        source: Optional[str] = None,
        movie_theatre: Optional[str] = None,
        brand: Optional[str] = None,
        company: Optional[str] = None,
        people: Optional[str] = None,
        game_brand: Optional[str] = None,
        character: Optional[str] = None,
    ) -> str:
        """把探索页筛选条件拼接为优酷 filterParam。"""
        parts: List[str] = []
        if year:
            parts.append(f"year:{year}")
        if sort:
            parts.append(f"sort:{sort}")
        parts.append(f"type:{MTYPE_CATEGORY[mtype]}")
        if area:
            parts.append(f"main_area:{area}")
        if tags:
            if mtype == "child":
                key = "child_lable_type"
            elif mtype == "game":
                key = "game_type"
            else:
                key = "tags"
            parts.append(f"{key}:{tags}")
        if pay:
            pay_key = PAY_KEY.get(mtype)
            if pay_key:
                parts.append(f"{pay_key}:{pay}")
        if status:
            status_key = STATUS_KEY.get(mtype)
            if status_key:
                parts.append(f"{status_key}:{status}")
        if theatre:
            parts.append(f"theatre:{theatre}")
        if award:
            parts.append(f"award_collection_index_meizi:{award}")
        if source:
            parts.append(f"source:{source}")
        if movie_theatre:
            parts.append(f"movie_theatre:{movie_theatre}")
        if brand:
            parts.append(f"brand:{brand}")
        if company:
            parts.append(f"company:{company}")
        if people:
            parts.append(f"people_collection_index:{people}")
        if game_brand:
            parts.append(f"game_brand:{game_brand}")
        if character:
            parts.append(f"character_collection_index_new_meizi:{character}")
        return "|".join(parts)

    @staticmethod
    def _media_type(category: str) -> str:
        """按优酷频道名称返回 MoviePilot 媒体类型。"""
        return "电影" if category == "电影" else "电视剧"

    def _query_cards(
        self,
        mtype: str,
        tags: Optional[str],
        area: Optional[str],
        year: Optional[str],
        pay: Optional[str],
        status: Optional[str],
        sort: Optional[str],
        theatre: Optional[str] = None,
        award: Optional[str] = None,
        source: Optional[str] = None,
        movie_theatre: Optional[str] = None,
        brand: Optional[str] = None,
        company: Optional[str] = None,
        people: Optional[str] = None,
        game_brand: Optional[str] = None,
        character: Optional[str] = None,
        page_no: int = 1,
    ) -> List[Dict[str, Any]]:
        """按筛选条件请求一页优酷节目卡。"""
        filter_param = self._build_filter_param(
            mtype=mtype, tags=tags, area=area, year=year,
            pay=pay, status=status, sort=sort, theatre=theatre, award=award,
            source=source, movie_theatre=movie_theatre, brand=brand,
            company=company, people=people, game_brand=game_brand, character=character,
        )
        payload = self._list_payload(filter_param, MTYPE_CATEGORY[mtype], page_no)
        return self._parse_cards(payload)

    async def _collect_page(
        self,
        mtype: str,
        filters: Tuple[Optional[str], ...],
        state: Dict[str, Any],
        max_real_pages: int = 10,
        max_empty_pages: int = 3,
    ) -> List[Dict[str, Any]]:
        """从游标处按真实 pageNo 连续取页，去重后拼满一页。

        网页端翻到第 4～8 页时会夹带运营位、只返回几条内容，所以不能以单页条数判断
        是否到底，要连续多页为空才收手。
        """
        cards: List[Dict[str, Any]] = []
        attempts = 0
        while len(cards) < PAGE_SIZE and attempts < max_real_pages:
            current = max(2, int(state.get("next_page") or 2))
            attempts += 1
            try:
                chunk = await asyncio.to_thread(
                    self._query_cards, mtype, *filters, page_no=current
                )
            except Exception as err:  # noqa: BLE001
                logger.warning(f"优酷翻页请求失败：pageNo={current} {err}")
                chunk = []
            state["next_page"] = current + 1
            if not chunk:
                state["empty_streak"] = int(state.get("empty_streak") or 0) + 1
                if state["empty_streak"] >= max_empty_pages:
                    break
                continue
            state["empty_streak"] = 0
            for card in chunk:
                if filters[7] and str(card.get("show_id")) in AWARD_EXCLUDE_IDS:
                    continue
                show_id = str(card.get("show_id") or "")
                if show_id and show_id not in state["seen"]:
                    state["seen"].add(show_id)
                    cards.append(card)
                    if len(cards) >= PAGE_SIZE:
                        break
        state["ts"] = time.time()
        return cards

    def _prune_paging_state(self) -> None:
        """清理超过 15 分钟没有更新的翻页状态。"""
        now = time.time()
        expired = [
            key for key, state in self._paging_state.items()
            if now - state.get("ts", 0) > 900
        ]
        for key in expired:
            self._paging_state.pop(key, None)

    def _cards_to_media(self, cards: List[Dict[str, Any]], mtype: str) -> List[schemas.MediaInfo]:
        """把优酷节目卡转换为探索页媒体信息。"""
        media_type = self._media_type(MTYPE_CATEGORY[mtype])
        results: List[schemas.MediaInfo] = []
        for card in cards:
            title = card.get("title")
            show_id = str(card.get("show_id") or "")
            if not title or not show_id:
                continue
            self._remember_identity(show_id, title, media_type=media_type)
            results.append(
                schemas.MediaInfo(
                    type=media_type,
                    title=title,
                    year=None,
                    media_source=MediaSource("youku"),
                    media_id=show_id,
                    poster_path=self._poster(card.get("img")),
                )
            )
        return results

    async def youku_discover(
        self,
        apikey: str = None,
        mtype: str = "tv",
        tags: str = None,
        area: str = None,
        year: str = None,
        pay: str = None,
        status: str = None,
        sort: str = None,
        theatre: str = None,
        award: str = None,
        source: str = None,
        movie_theatre: str = None,
        brand: str = None,
        company: str = None,
        people: str = None,
        game_brand: str = None,
        character: str = None,
        page: int = 1,
        count: int = PAGE_SIZE,
    ) -> Response[List[schemas.MediaInfo]]:
        """获取优酷探索数据。"""
        if apikey != settings.API_TOKEN:
            return Response(success=True, data=[])
        if mtype not in MTYPE_CATEGORY:
            logger.warning(f"未知的优酷分类类型：{mtype}")
            return Response(success=True, data=[])
        page_no = max(1, int(page or 1))
        filters = (
            self._clean(tags),
            self._clean(area),
            self._clean(year),
            self._clean(pay),
            self._clean(status),
            self._clean(sort),
            self._clean(theatre),
            self._clean(award),
            self._clean(source),
            self._clean(movie_theatre),
            self._clean(brand),
            self._clean(company),
            self._clean(people),
            self._clean(game_brand),
            self._clean(character),
        )
        signature = "|".join([mtype, *[item or "" for item in filters]])
        category = MTYPE_CATEGORY[mtype]
        try:
            if page_no == 1:
                cards = await asyncio.to_thread(self._query_cards, mtype, *filters)
                if filters[7]:
                    # 奖项合集里过滤掉 App 端没有展示的条目
                    cards = [
                        card for card in cards
                        if str(card.get("show_id")) not in AWARD_EXCLUDE_IDS
                    ]
                seen = {str(card.get("show_id")) for card in cards if card.get("show_id")}
                with self._paging_lock:
                    self._prune_paging_state()
                    self._paging_state[signature] = {
                        "seen": seen,
                        "next_page": 2,
                        "empty_streak": 0,
                        "ts": time.time(),
                    }
            else:
                with self._paging_lock:
                    state = self._paging_state.get(signature)
                if state is None:
                    # 直接翻到后续页时先重建首页集合，让去重基线完整
                    first_page = await asyncio.to_thread(self._query_cards, mtype, *filters)
                    state = {
                        "seen": {str(card.get("show_id")) for card in first_page if card.get("show_id")},
                        "next_page": 2,
                        "empty_streak": 0,
                        "ts": time.time(),
                    }
                    with self._paging_lock:
                        self._paging_state[signature] = state
                    # 跳过中间页，最多补 40 页，避免异常页码打出过多请求
                    for _ in range(min(page_no - 2, 40)):
                        await self._collect_page(mtype, filters, state)
                cards = await self._collect_page(mtype, filters, state)
        except Exception as err:
            logger.error(f"获取优酷探索数据失败：{err}")
            return Response(success=True, data=[])

        results = self._cards_to_media(cards, mtype)
        logger.info(
            f"优酷探索：分类={category} 第 {page_no} 页 "
            f"筛选={'/'.join(item or '-' for item in filters)} 返回 {len(results)} 条"
        )
        return Response(success=True, data=results[: max(1, int(count or PAGE_SIZE))])

    def recognize_media(
        self,
        meta: Any = None,
        mtype: Any = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        episode_group: Optional[str] = None,
        cache: bool = True,
        **kwargs: Any,
    ) -> Any:
        """通过优酷节目 ID 识别媒体信息，返回并保留 TMDB 主身份。"""
        if str(media_source or "").lower() not in {"youku", "youkudiscover"} or not media_id:
            return None
        cached = self._get_identity(str(media_id))
        detail = self._fetch_detail(str(media_id))
        title = detail.get("title") or cached.get("title") or getattr(meta, "title", None)
        year = detail.get("year") or cached.get("year") or getattr(meta, "year", None)
        if not title:
            return None
        self._remember_identity(str(media_id), title, str(year) if year else None)
        media_type = self._normalize_type(
            detail.get("category") or mtype or getattr(meta, "type", None)
        )
        recognize_meta = MetaInfo(title=title)
        recognize_meta.year = str(year) if year else None
        recognize_meta.type = media_type
        mediainfo = self.chain.run_module(
            "recognize_media",
            meta=recognize_meta,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=None,
            episode_group=episode_group,
            cache=cache,
        )
        if not mediainfo:
            return None
        # 保留 TMDB 主身份，不改写成 youku:<节目ID>：站点种子识别结果是 themoviedb:<id>，
        # 订阅匹配要求候选与订阅目标身份一致，改写成 youku 会让 RSS/订阅搜索的候选在
        # 候选索引阶段被静默过滤，订阅永远下不到资源。优酷节目 ID 与标题的对应关系已由
        # _remember_identity 记录，跨源查询与下载提交需要 youku -> TMDB 投影时仍由
        # media_recognize_convert 事件按需提供。
        if detail.get("poster") and not mediainfo.poster_path:
            mediainfo.poster_path = detail["poster"]
        return mediainfo

    async def async_recognize_media(
        self,
        meta: Any = None,
        mtype: Any = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        episode_group: Optional[str] = None,
        cache: bool = True,
        **kwargs: Any,
    ) -> Any:
        """异步通过优酷节目 ID 识别媒体信息，返回并保留 TMDB 主身份。"""
        if str(media_source or "").lower() not in {"youku", "youkudiscover"} or not media_id:
            return None
        cached = self._get_identity(str(media_id))
        detail = await asyncio.to_thread(self._fetch_detail, str(media_id))
        title = detail.get("title") or cached.get("title") or getattr(meta, "title", None)
        year = detail.get("year") or cached.get("year") or getattr(meta, "year", None)
        if not title:
            return None
        self._remember_identity(str(media_id), title, str(year) if year else None)
        media_type = self._normalize_type(
            detail.get("category") or mtype or getattr(meta, "type", None)
        )
        recognize_meta = MetaInfo(title=title)
        recognize_meta.year = str(year) if year else None
        recognize_meta.type = media_type
        mediainfo = await self.chain.async_run_module(
            "async_recognize_media",
            meta=recognize_meta,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=None,
            episode_group=episode_group,
            cache=cache,
        )
        if not mediainfo:
            return None
        # 保留 TMDB 主身份，不改写成 youku:<节目ID>：站点种子识别结果是 themoviedb:<id>，
        # 订阅匹配要求候选与订阅目标身份一致，改写成 youku 会让 RSS/订阅搜索的候选在
        # 候选索引阶段被静默过滤，订阅永远下不到资源。优酷节目 ID 与标题的对应关系已由
        # _remember_identity 记录，跨源查询与下载提交需要 youku -> TMDB 投影时仍由
        # media_recognize_convert 事件按需提供。
        if detail.get("poster") and not mediainfo.poster_path:
            mediainfo.poster_path = detail["poster"]
        return mediainfo

    @staticmethod
    def _normalize_type(value: Any) -> Optional[MediaType]:
        """把优酷频道名称或媒体类型规范化为 MediaType。"""
        if isinstance(value, MediaType):
            return value
        text = str(value or "").strip()
        if text in ("电影", "movie", "MOVIE"):
            return MediaType.MOVIE
        if text in ("电视剧", "tv", "TV", "动漫", "综艺", "少儿", "纪录片", "文化", "体育", "游戏"):
            return MediaType.TV
        try:
            return MediaType(value) if value else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _chips(items: List[Tuple[str, str]]) -> List[dict]:
        """把筛选值列表转换为 Vuetify 芯片配置。"""
        return [
            {
                "component": "VChip",
                "props": {"filter": True, "tile": True, "value": value},
                "text": label,
            }
            for label, value in items
        ]

    @classmethod
    def _filter_row(
        cls,
        label: str,
        model: str,
        items: List[Tuple[str, str]],
        mtype: str,
    ) -> dict:
        """生成一行带分类显隐条件的筛选项。"""
        return {
            "component": "div",
            "props": {
                "class": "flex justify-start items-center mb-1",
                "show": "{{mtype == '" + mtype + "'}}",
            },
            "content": [
                {
                    "component": "div",
                    "props": {"class": "mr-5"},
                    "content": [{"component": "VLabel", "text": label}],
                },
                {
                    "component": "VChipGroup",
                    "props": {"model": model, "mandatory": False},
                    "content": cls._chips(items),
                },
            ],
        }

    @classmethod
    def filter_ui(cls) -> List[dict]:
        """生成优酷探索筛选 UI。"""
        mtype_ui = [
            {
                "component": "VChip",
                "props": {"filter": True, "tile": True, "value": key},
                "text": MTYPE_LABEL[key],
            }
            for key in MTYPE_CATEGORY
        ]
        ui: List[dict] = [
            {
                "component": "div",
                "props": {"class": "flex justify-start items-center mb-1"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "mr-5"},
                        "content": [{"component": "VLabel", "text": "分类"}],
                    },
                    {
                        "component": "VChipGroup",
                        "props": {"model": "mtype"},
                        "content": mtype_ui,
                    },
                ],
            }
        ]
        for mtype, groups in FILTER_GROUPS.items():
            area = groups.get("area")
            if area:
                ui.append(cls._filter_row("地区", "area", area, mtype))
            tags = groups.get("tags")
            if tags:
                ui.append(cls._filter_row("类型", "tags", tags, mtype))
            year_label = "年份"
            if mtype in ("all", "tv", "movie", "anime", "variety", "documentary", "culture", "game"):
                year_items = YEAR_ITEMS if mtype in ("tv", "game") else YEAR_ITEMS_NO_COMING
                ui.append(cls._filter_row(year_label, "year", year_items, mtype))
            pay = groups.get("pay")
            if pay:
                ui.append(cls._filter_row("资费", "pay", pay, mtype))
            status = groups.get("status")
            if status:
                label = "年龄" if mtype == "child" else "状态"
                ui.append(cls._filter_row(label, "status", status, mtype))
            sort = groups.get("sort")
            if sort:
                ui.append(cls._filter_row("排序", "sort", sort, mtype))
            theatre = groups.get("theatre")
            if theatre:
                ui.append(cls._filter_row("剧场", "theatre", theatre, mtype))
            award = groups.get("award")
            if award:
                ui.append(cls._filter_row("奖项", "award", award, mtype))
            source = groups.get("source")
            if source:
                ui.append(cls._filter_row("规格", "source", source, mtype))
            movie_theatre = groups.get("movie_theatre")
            if movie_theatre:
                ui.append(cls._filter_row("影厅", "movie_theatre", movie_theatre, mtype))
            brand = groups.get("brand")
            if brand:
                ui.append(cls._filter_row("出品", "brand", brand, mtype))
            company = groups.get("company")
            if company:
                ui.append(cls._filter_row("出品", "company", company, mtype))
            people = groups.get("people")
            if people:
                ui.append(cls._filter_row("大咖", "people", people, mtype))
            game_brand = groups.get("game_brand")
            if game_brand:
                ui.append(cls._filter_row("品牌", "game_brand", game_brand, mtype))
            character = groups.get("character")
            if character:
                ui.append(cls._filter_row("动画明星", "character", character, mtype))
        return ui

    @eventmanager.register(ChainEventType.DiscoverSource)
    def discover_source(self, event: Event) -> None:
        """监听探索事件并注册优酷探索数据源。"""
        if not self._enabled:
            return
        event_data: DiscoverSourceEventData = event.event_data
        source = schemas.DiscoverMediaSource(
            name="优酷",
            media_source=MediaSource("youku"),
            mediaid_prefix="youku",
            api_path=f"plugin/YoukuDiscover/youku_discover?apikey={settings.API_TOKEN}",
            filter_params={
                "mtype": "all",
                "tags": None,
                "area": None,
                "year": None,
                "pay": None,
                "status": None,
                "sort": None,
                "theatre": None,
                "award": None,
                "source": None,
                "movie_theatre": None,
                "brand": None,
                "company": None,
                "people": None,
                "game_brand": None,
                "character": None,
                "page": 1,
                "count": PAGE_SIZE,
            },
            filter_ui=self.filter_ui(),
            depends={
                "tags": ["mtype"],
                "area": ["mtype"],
                "year": ["mtype"],
                "pay": ["mtype"],
                "status": ["mtype"],
                "sort": ["mtype"],
                "theatre": ["mtype"],
                "award": ["mtype"],
                "source": ["mtype"],
                "movie_theatre": ["mtype"],
                "brand": ["mtype"],
                "company": ["mtype"],
                "people": ["mtype"],
                "game_brand": ["mtype"],
                "character": ["mtype"],
                "page": ["mtype"],
                "count": ["mtype"],
            },
        )
        if not event_data.extra_sources:
            event_data.extra_sources = [source]
        else:
            event_data.extra_sources.append(source)

    @eventmanager.register(ChainEventType.MediaRecognizeConvert)
    def media_recognize_convert(self, event: Event) -> None:
        """把优酷节目身份补全为 TMDB 主身份，供订阅状态与订阅搜索链路跨源匹配。"""
        if not self._enabled:
            return
        event_data: MediaRecognizeConvertEventData = event.event_data
        if not event_data or event_data.target_media_source != MediaSource.TMDB:
            return
        if str(event_data.media_source) not in {"youku", "youkudiscover"}:
            return
        show_id = str(event_data.media_id or "").strip()
        if not show_id:
            return
        try:
            tmdb_id = self._recognize_tmdb_id(show_id)
        except Exception as err:
            logger.error(f"优酷媒体身份转换失败：{err}")
            return
        if not tmdb_id:
            logger.warning(f"优酷媒体身份转换未取得 TMDB 标识：{show_id}")
            return
        event_data.media_dict.update(
            {
                "id": tmdb_id,
                "media_source": MediaSource.TMDB,
                "media_id": str(tmdb_id),
            }
        )

    def _recognize_tmdb_id(self, show_id: str) -> Optional[int]:
        """用已缓存的节目身份识别 TMDB 标识，仅在标题缺失时补抓一次详情。"""
        cached = self._get_identity(show_id)
        title = cached.get("title")
        year = cached.get("year")
        media_type: Optional[MediaType] = None
        raw_type = cached.get("type")
        if raw_type:
            try:
                media_type = MediaType(raw_type)
            except ValueError:
                media_type = None
        if not title:
            detail = self._fetch_detail(show_id)
            title = detail.get("title")
            year = year or detail.get("year")
            media_type = media_type or self._normalize_type(detail.get("category"))
        if not title:
            return None
        meta = MetaInfo(title=title)
        if year:
            meta.year = str(year)
        if media_type:
            meta.type = media_type
        mediainfo = self.chain.run_module(
            "recognize_media",
            meta=meta,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=None,
            cache=True,
        )
        if not mediainfo:
            return None
        tmdb_id = getattr(mediainfo, "tmdb_id", None)
        if not tmdb_id and mediainfo.media_source == MediaSource.TMDB:
            tmdb_id = mediainfo.media_id
        try:
            return int(tmdb_id) if tmdb_id else None
        except (TypeError, ValueError):
            return None
