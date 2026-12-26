"""Conservative station/airport normalization; unknown places are preserved."""
from pathlib import Path
import re
import unicodedata

import yaml

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "travel.yml"
DEFAULTS = dict(home_city="上海", max_trip_days=30, max_connection_days=7,
                date_padding_days=1, meeting_date_gap_days=1, station_city_map={})

# Demonstration mappings, not an exhaustive national station database.
_CITY_STATIONS = {
    "上海": ["上海虹桥", "上海浦东", "虹桥机场", "浦东机场", "SHA", "PVG"],
    "北京": ["北京南", "北京西", "北京北", "北京丰台", "北京朝阳", "首都机场", "大兴机场", "PEK", "PKX"],
    "杭州": ["杭州东", "杭州西", "杭州萧山", "萧山机场", "HGH"],
    "南京": ["南京南", "南京禄口", "禄口机场", "NKG"],
    "苏州": ["苏州北", "苏州园区", "苏州新区"],
    "无锡": ["无锡东", "无锡新区", "苏南硕放", "硕放机场", "WUX"],
    "广州": ["广州南", "广州东", "广州北", "广州白云", "白云机场", "CAN"],
    "深圳": ["深圳北", "深圳东", "深圳坪山", "深圳宝安", "宝安机场", "SZX"],
    "成都": ["成都东", "成都南", "成都双流", "成都天府", "双流机场", "天府机场", "CTU", "TFU"],
    "重庆": ["重庆北", "重庆西", "重庆江北", "江北机场", "CKG"],
    "武汉": ["汉口", "武昌", "武汉天河", "天河机场", "WUH"],
    "西安": ["西安北", "西安咸阳", "咸阳机场", "XIY"],
    "长沙": ["长沙南", "长沙黄花", "黄花机场", "CSX"],
    "郑州": ["郑州东", "郑州新郑", "新郑机场", "CGO"],
    "天津": ["天津南", "天津西", "天津滨海", "TSN"],
    "济南": ["济南西", "济南东", "济南遥墙", "TNA"],
    "青岛": ["青岛北", "青岛西", "青岛胶东", "TAO"],
    "厦门": ["厦门北", "厦门高崎", "XMN"],
    "福州": ["福州南", "福州长乐", "FOC"],
    "合肥": ["合肥南", "合肥新桥", "HFE"],
    "宁波": ["宁波栎社", "NGB"],
}


def load_travel_settings() -> dict:
    try:
        data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("travel.yml 必须是配置对象")
    settings = {**DEFAULTS, **data}
    if not isinstance(settings["home_city"], str) or not settings["home_city"].strip():
        raise ValueError("home_city 必须是非空城市名称")
    limits = {"max_trip_days": (1, 365), "max_connection_days": (0, 365),
              "date_padding_days": (0, 30), "meeting_date_gap_days": (0, 30)}
    for key, (low, high) in limits.items():
        value = settings[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} 必须是 {low} 至 {high} 的整数")
    mapping = settings["station_city_map"]
    if not isinstance(mapping, dict) or any(
        not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
        for k, v in mapping.items()
    ):
        raise ValueError("station_city_map 必须是站名到城市的非空字符串映射")
    return settings


def _clean(value) -> str:
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")))
    return re.sub(r"(?:国际机场|机场|火车站|高铁站|站|市)$", "", text).upper()


def normalize_transport_city(value, station_city_map=None):
    if value is None or not str(value).strip():
        return None
    text = _clean(value)
    mappings = {_clean(alias): city for city, aliases in _CITY_STATIONS.items()
                for alias in [city, *(city + suffix for suffix in ("东", "南", "西", "北")), *aliases]}
    if station_city_map is None:
        station_city_map = load_travel_settings()["station_city_map"]
    mappings.update({_clean(k): _clean(v) for k, v in station_city_map.items()})
    return mappings.get(text, text) or None
