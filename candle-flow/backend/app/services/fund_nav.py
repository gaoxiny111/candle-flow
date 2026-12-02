"""场外基金净值抓取（天天基金公开接口）。

口径：只取**已披露的单位净值**作为市值依据（dwjz / DWJZ），盘中估值 gsz
仅作为展示字段返回，不参与市值计算——避免估值波动制造假调仓信号。
任何异常都返回 None，由调用方回退到手填市值。
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import requests

logger = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://fundf10.eastmoney.com/",
}
_TIMEOUT = 6
_FUND_CODE = re.compile(r"^\d{6}$")


def is_fund_code(code: str) -> bool:
    return bool(_FUND_CODE.fullmatch((code or "").strip()))


def _num(value: Any) -> float | None:
    if value in (None, "", "-", "--"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _from_lsjz(code: str) -> dict | None:
    """f10 历史净值：最新一条已披露净值。"""
    r = requests.get(
        "https://api.fund.eastmoney.com/f10/lsjz",
        params={"fundCode": code, "pageIndex": 1, "pageSize": 3},
        headers=_HEADERS,
        timeout=_TIMEOUT,
    )
    payload = r.json() or {}
    rows = ((payload.get("Data") or {}).get("LSJZList")) or []
    if not rows:
        return None
    row = rows[0]
    nav = _num(row.get("DWJZ"))
    if nav is None:
        return None
    # 第二行为上一期已披露净值：当日盈亏的唯一合法基准
    prev_row = rows[1] if len(rows) > 1 else {}
    return {
        "nav": nav,
        "nav_date": (row.get("FSRQ") or "")[:10],
        "prev_nav": _num(prev_row.get("DWJZ")),
        "prev_nav_date": (prev_row.get("FSRQ") or "")[:10],
        "name": "",
        "source": "fund_eastmoney_lsjz",
        "estimate": None,
        "estimate_time": None,
    }


def _from_gz(code: str) -> dict | None:
    """fundgz 估值接口：dwjz=已披露净值，gsz=盘中估值（仅展示）。"""
    r = requests.get(
        f"https://fundgz.1234567.com.cn/js/{code}.js",
        params={"rt": int(time.time() * 1000)},
        headers={**_HEADERS, "Referer": "https://fund.eastmoney.com/"},
        timeout=_TIMEOUT,
    )
    text = r.text.strip()
    m = re.search(r"jsonpgz\s*\((.*)\)\s*;?$", text, re.S)
    if not m:
        return None
    data = json.loads(m.group(1))
    nav = _num(data.get("dwjz"))
    if nav is None:
        return None
    return {
        "nav": nav,
        "nav_date": (data.get("jzrq") or "")[:10],
        # gz 接口只给dwjz一条，无上一期净值；当日盈亏留空，不拿盘中估值冒充
        "prev_nav": None,
        "prev_nav_date": None,
        "name": data.get("name") or "",
        "source": "fund_gz",
        "estimate": _num(data.get("gsz")),
        "estimate_time": data.get("gztime") or None,
    }


def _from_pingzhong(code: str) -> dict | None:
    """pingzhongdata 净值走势兜底（响应较大，最后才试）。"""
    r = requests.get(
        f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
        params={"v": int(time.time())},
        headers=_HEADERS,
        timeout=_TIMEOUT,
    )
    text = r.text
    m = re.search(r"var\s+Data_netWorthTrend\s*=\s*(\[.*?\])\s*;", text, re.S)
    if not m:
        return None
    rows = json.loads(m.group(1))
    if not rows:
        return None
    last = rows[-1]
    nav = _num(last.get("y"))
    if nav is None:
        return None
    ts = last.get("x")
    nav_date = ""
    if isinstance(ts, (int, float)):
        nav_date = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
    prev_row = rows[-2] if len(rows) > 1 else {}
    prev_nav = _num(prev_row.get("y"))
    prev_ts = prev_row.get("x")
    prev_nav_date = ""
    if isinstance(prev_ts, (int, float)):
        prev_nav_date = datetime.fromtimestamp(prev_ts / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
    name = ""
    nm = re.search(r'var\s+fS_name\s*=\s*"([^"]+)"', text)
    if nm:
        name = nm.group(1)
    return {
        "nav": nav,
        "nav_date": nav_date,
        "prev_nav": prev_nav,
        "prev_nav_date": prev_nav_date,
        "name": name,
        "source": "fund_eastmoney_pingzhong",
        "estimate": None,
        "estimate_time": None,
    }


def fetch_fund_nav(code: str) -> dict | None:
    """返回最新已披露单位净值；任何失败返回 None。

    lsjz 成功后再尝试 fundgz 合并盘中估值（gsz）：估值只用于「当日盈亏」
    的当日参考，不参与市值与调仓信号（口径见 fundgz 字段）。
    """
    code = (code or "").strip()
    if not is_fund_code(code):
        return None
    for name, fn in (("lsjz", _from_lsjz), ("gz", _from_gz), ("pingzhong", _from_pingzhong)):
        try:
            result = fn(code)
            if result and result.get("nav"):
                if name == "lsjz":
                    try:
                        gz = _from_gz(code)
                        if gz and _num(gz.get("estimate")):
                            # 估值对应的净值日与最新披露日一致才算有效（盘后披露后估值即过期）
                            if (gz.get("nav_date") or "") == (result.get("nav_date") or ""):
                                result["estimate"] = gz["estimate"]
                                result["estimate_time"] = gz.get("estimate_time")
                    except Exception as e:  # noqa: BLE001 - 估值合并失败不影响净值
                        logger.warning("fund estimate merge failed for %s: %s", code, e)
                return result
        except Exception as e:  # noqa: BLE001 - 外部接口，异常一律降级
            logger.warning("fund nav %s failed for %s: %s", name, code, e)
    return None
