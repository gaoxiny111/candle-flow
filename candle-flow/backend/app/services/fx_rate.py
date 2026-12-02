"""外币 → 人民币汇率。

只用于资产配置的多币种持仓折算，不参与任何评分。
公开免费接口，无需 token；失败时返回 None 由上层保留已有汇率，不猜值。
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# 主要源：数据较新、带更新时间；备源：接口简单
_SOURCES = (
    "https://open.er-api.com/v6/latest/USD",
    "https://api.exchangerate-api.com/v4/latest/USD",
)
_TIMEOUT = 10.0
# 明显异常的汇率直接拒绝（防止接口被污染后把市值算飞）
_MIN_RATE = 0.5
_MAX_RATE = 20.0


def fetch_usd_cny() -> dict[str, Any] | None:
    """取最新 USD/CNY 中间价。返回 {"rate": float, "date": str, "source": str}。"""
    for url in _SOURCES:
        try:
            r = httpx.get(url, timeout=_TIMEOUT)
            r.raise_for_status()
            data = r.json()
            rate = float((data.get("rates") or {}).get("CNY") or 0)
            if not (_MIN_RATE < rate < _MAX_RATE):
                logger.warning("fx rate out of range from %s: %s", url, rate)
                continue
            date = ""
            raw = data.get("time_last_update_utc") or data.get("date") or ""
            if isinstance(raw, str) and len(raw) >= 10:
                # "Fri, 27 Nov 2026 00:02:31 +0000" 非 ISO；只保留可解析的 ISO 日期
                date = raw[:10] if raw[4:5] == "-" else ""
            return {"rate": round(rate, 6), "date": date, "source": url.split("/")[2]}
        except Exception as e:  # noqa: BLE001
            logger.warning("fx fetch failed %s: %s", url, e)
    return None


def to_cny(value: float, currency: str, fx_rate: float) -> float:
    """把外币金额折成人民币。CNY/未知币种原样返回。"""
    cur = (currency or "CNY").upper()
    if cur == "CNY" or not cur:
        return float(value)
    if cur == "USD":
        return float(value) * float(fx_rate or 0)
    # 未来扩展其它币种时，若已把汇率折算好存进 fx_rate，同样乘算
    return float(value) * float(fx_rate or 0)
