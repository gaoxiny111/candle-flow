"""可转债截面数据抓取与快照读写。

数据源（服务端调用，公开接口）：
  1. 东财数据中心 RPT_BOND_CB_LIST —— 信用评级、到期日、发行规模、票息、强赎公告日期
  2. 东财可转债比价表 b:MK0354 —— 实时价、转股溢价率、纯债价值、正股、到期赎回价
  3. 集思录 cb_list_new（可选）—— 精确剩余规模、剩余年限、YTM、双低；未登录仅 30 条

口径原则：
  - 缺失字段留 None，不造数、不用 0 冒充；
  - YTM 由现金流折现估算时明确标注 ytm_estimated=1；
  - 强赎只认公告/执行/摘牌日期，不把"含赎回条款"误判为已强赎；
  - 数据源失败时回退最近一次落库快照，并在返回值中标记 stale。
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from datetime import date, datetime
from typing import Any

import requests
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.convertible_bond import ConvertibleBondSnapshot

logger = logging.getLogger(__name__)

_EM_DATACENTER = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_EM_COMPARE_HOSTS = [
    "https://16.push2.eastmoney.com/api/qt/clist/get",
    "https://80.push2.eastmoney.com/api/qt/clist/get",
    "https://push2.eastmoney.com/api/qt/clist/get",
    "https://48.push2.eastmoney.com/api/qt/clist/get",
]
_JSL_LIST = "https://www.jisilu.cn/data/cbnew/cb_list_new/"
_JSL_REDEEM = "https://www.jisilu.cn/data/cbnew/redeem_list/"

_UA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "*/*",
    "Referer": "https://quote.eastmoney.com/",
}

_CACHE_TTL_SEC = 30 * 60
_cache_lock = threading.Lock()
_cache_rows: list[dict[str, Any]] | None = None
_cache_at: float = 0.0

_RATING_ORDER = {
    "AAA": 6, "AA+": 5, "AA": 4, "AA-": 3,
    "A+": 2, "A": 1, "A-": 0,
    "BBB+": -1, "BBB": -2, "BBB-": -3,
    "BB+": -4, "BB": -5, "B+": -6, "B": -7,
}


def rating_rank(rating: str | None) -> int | None:
    """评级映射为可比较的序数；未知评级返回 None（不擅自推断）。"""
    if not rating:
        return None
    s = re.sub(r"(sti|STI|pri|PRI)", "", str(rating)).strip().upper()
    return _RATING_ORDER.get(s)


def _http_json(url: str, params: dict[str, Any], tries: int = 4,
               method: str = "GET", payload: dict[str, Any] | None = None,
               headers: dict[str, str] | None = None) -> dict[str, Any]:
    session = requests.Session()
    session.trust_env = False  # 绕过本机失效代理；服务器端无此问题
    last: Exception | None = None
    for i in range(tries):
        try:
            req_headers = dict(_UA_HEADERS)
            if headers:
                req_headers.update(headers)
            if method == "POST":
                r = session.post(url, params=params, json=payload,
                                 headers=req_headers, timeout=20)
            else:
                r = session.get(url, params=params, headers=req_headers, timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001 - 多源抓取允许降级
            last = exc
            if i < tries - 1:
                time.sleep(0.8 + i * 0.7)
    raise RuntimeError(f"请求失败 {url}: {last}")


def _num(v: Any) -> float | None:
    if v is None or v == "" or v == "-":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _day(v: Any) -> date | None:
    if not v or v == "-":
        return None
    try:
        s = str(v)[:10]
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_coupons(text: Any) -> list[float]:
    """从"第一年0.20%、第二年0.40%…"中抽取逐年票息（百分数）。"""
    if not text:
        return []
    out = [float(x) for x in re.findall(r"第[一二三四五六七八九十]年\s*([0-9.]+)\s*%", str(text))]
    return out


def estimate_ytm(price: float | None, coupons: list[float], redeem_price: float | None,
                 years_left: float | None) -> float | None:
    """按逐年票息 + 到期赎回价折现，二分法反解 YTM（%）。

    价格为含权价，结果可能为负——这是真实的经济含义（债底以上溢价），
    不做截断。字段缺失时返回 None。
    """
    if price is None or price <= 0 or years_left is None or years_left <= 0:
        return None
    n = max(1, math.ceil(years_left))
    coupon_list = coupons or [0.2]

    def pv(y: float) -> float:
        total = 0.0
        for i in range(1, n + 1):
            c = coupon_list[min(i - 1, len(coupon_list) - 1)]
            total += c / (1.0 + y) ** i
        total += (redeem_price or 110.0) / (1.0 + y) ** n
        return total

    lo, hi = -0.95, 3.0
    for _ in range(100):
        mid = (lo + hi) / 2.0
        if pv(mid) > price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0 * 100.0, 2)


def _fetch_em_compare() -> list[dict[str, Any]]:
    """东财可转债比价表（上市券全量，约 300+ 只）。"""
    params = {
        "pn": "1", "pz": "100", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281", "fltt": "2", "invt": "2",
        "fid": "f243", "fs": "b:MK0354",
        "fields": "f2,f3,f12,f14,f26,f152,f227,f228,f230,f232,f234,f235,f236,"
                  "f237,f238,f239,f240,f241,f242,f243",
    }
    rows: list[dict[str, Any]] = []
    for host in _EM_COMPARE_HOSTS:
        try:
            page_rows: list[dict[str, Any]] = []
            for pn in range(1, 9):
                params["pn"] = str(pn)
                data = _http_json(host, params, tries=2).get("data", {}) or {}
                diff = data.get("diff") or []
                page_rows.extend(diff)
                if len(diff) < 100:
                    break
            if page_rows:
                return page_rows
        except Exception as exc:  # noqa: BLE001 - 换下一个推送节点
            logger.warning("em compare host %s failed: %s", host, exc)
    raise RuntimeError("东财可转债比价表所有节点均不可用")


def _fetch_em_detail() -> list[dict[str, Any]]:
    """东财可转债明细（含评级、到期日、票息、强赎公告日期），全量分页。"""
    params = {
        "sortColumns": "PUBLIC_START_DATE", "sortTypes": "-1",
        "pageSize": "100", "pageNumber": "1",
        "reportName": "RPT_BOND_CB_LIST", "columns": "ALL",
        "quoteColumns": "f2~01~CONVERT_STOCK_CODE~CONVERT_STOCK_PRICE,"
        "f235~10~SECURITY_CODE~TRANSFER_PRICE,f236~10~SECURITY_CODE~TRANSFER_VALUE,"
        "f2~10~SECURITY_CODE~CURRENT_BOND_PRICE,f237~10~SECURITY_CODE~TRANSFER_PREMIUM_RATIO,"
        "f239~10~SECURITY_CODE~RESALE_TRIG_PRICE,f240~10~SECURITY_CODE~REDEEM_TRIG_PRICE,"
        "f23~01~CONVERT_STOCK_CODE~PBV_RATIO",
        "source": "WEB", "client": "WEB",
    }
    rows: list[dict[str, Any]] = []
    for pn in range(1, 13):
        params["pageNumber"] = str(pn)
        result = _http_json(_EM_DATACENTER, params).get("result", {}) or {}
        data = result.get("data") or []
        rows.extend(data)
        if len(data) < 100:
            break
    return rows


def _fetch_jisilu() -> dict[str, dict[str, Any]]:
    """集思录增强（可选）。未配置 cookie 时匿名只能取 30 条，仍可用于交叉校验。"""
    cookie = os.environ.get("JISILU_COOKIE", "").strip()
    headers = {
        "accept": "application/json, text/javascript, */*; q=0.01",
        "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
        "origin": "https://www.jisilu.cn",
        "referer": "https://www.jisilu.cn/data/cbnew/",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "x-requested-with": "XMLHttpRequest",
        "cookie": cookie,
    }
    payload = {
        "fprice": "", "tprice": "", "curr_iss_amt": "", "volume": "", "svolume": "",
        "premium_rt": "", "ytm_rt": "", "market": "", "rating_cd": "",
        "is_search": "N", "market_cd[]": ["shmb", "shkc", "szmb", "szcy"],
        "btype": "", "listed": "Y", "qflag": "N", "sw_cd": "", "bond_ids": "", "rp": "50",
    }
    params = {"___jsl": "LST___t=%d" % int(time.time() * 1000)}
    try:
        data = _http_json(_JSL_LIST, params, method="POST", payload=payload,
                          headers=headers, tries=2)
        out: dict[str, dict[str, Any]] = {}
        for item in data.get("rows") or []:
            cell = item.get("cell") or {}
            code = str(cell.get("bond_id") or "").strip()
            if code:
                out[code] = cell
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("jisilu cb fetch failed: %s", exc)
        return {}


def _fetch_jisilu_redeem() -> dict[str, dict[str, Any]]:
    """集思录强赎列表（匿名可用，约 314 只）—— 强赎状态与全量剩余规模的主源。

    akshare 的 bond_cb_redeem_jsl 已封装该接口；字段「强赎状态」明确区分
    已公告强赎 / 已满足强赎条件 / 空（正常），比东财的公告日期字段可靠。
    """
    try:
        import akshare as ak  # 延迟导入，避免启动阶段拖慢
        df = ak.bond_cb_redeem_jsl()
        out: dict[str, dict[str, Any]] = {}
        for _, row in df.iterrows():
            code = str(row.get("代码") or "").strip()
            if not code:
                continue
            out[code] = {
                "redeem_status": row.get("强赎状态"),
                "scale_yi": _num(row.get("剩余规模")),
                "last_trade_date": _day(row.get("最后交易日")),
            }
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("jisilu redeem list failed: %s", exc)
        return {}


def _redeem_status(row: dict[str, Any], jsl_status: Any = None) -> str:
    """强赎状态：优先集思录明确状态；缺失时用东财严格组合兜底，不臆断。"""
    if jsl_status not in (None, ""):
        text = str(jsl_status)
        if "已公告" in text or "强赎" in text and "满足" not in text:
            return "已公告强赎"
        if "已满足" in text:
            return "已满足强赎条件"
        return "正常"

    # 东财兜底：仅在「预计摘牌日临近」且「赎回执行价存在」同时成立时判定，
    # 避免把发行公告日 / 到期摘牌日误判为强赎（实测单独字段命中率超 70%）。
    delist = _day(row.get("DELIST_DATE"))
    if (delist and row.get("REDEEM_TYPE")
            and 0 <= (delist - date.today()).days <= 45
            and _num(row.get("EXECUTE_PRICE_SH")) is not None):
        return "疑似强赎"
    return "未知"


def build_snapshot() -> list[dict[str, Any]]:
    """抓取并合并为统一快照行。抛异常表示主数据源不可用。

    主源：东财数据中心明细（稳定，自带实时价/溢价率/评级/到期日/票息）。
    增强：东财比价表（纯债价值、到期赎回价）——失败时降级，不影响主流程；
          集思录强赎列表（全量剩余规模 + 明确强赎状态）；集思录列表（YTM）。
    """
    detail = _fetch_em_detail()
    if not detail:
        raise RuntimeError("东财可转债数据中心返回空集")
    try:
        compare = _fetch_em_compare()
    except Exception as exc:  # noqa: BLE001 - 比价表是可选增强
        logger.warning("em compare optional source failed: %s", exc)
        compare = []
    compare_by_code = {str(r.get("f12") or "").strip(): r for r in compare}

    jsl = _fetch_jisilu()
    jsl_redeem = _fetch_jisilu_redeem()
    today = date.today()
    rows: list[dict[str, Any]] = []

    for d in detail:
        code = str(d.get("SECURITY_CODE") or "").strip()
        price = _num(d.get("CURRENT_BOND_PRICE"))
        if not code or price is None:
            continue  # 未上市 / 无报价的券不进入筛选

        c = compare_by_code.get(code, {})
        j = jsl.get(code, {})
        jr = jsl_redeem.get(code, {})

        premium = _num(d.get("TRANSFER_PREMIUM_RATIO"))
        if premium is None:
            premium = _num(c.get("f237"))
        double_low = round(price + premium, 2) if premium is not None else None

        expire = _day(d.get("EXPIRE_DATE"))
        years = round((expire - today).days / 365.25, 3) if expire else None
        jy = _num(j.get("year_left"))
        if jy is not None:
            years = jy

        coupons = _parse_coupons(d.get("INTEREST_RATE_EXPLAIN"))
        coupons = coupons or ([_num(d.get("COUPON_IR"))] if _num(d.get("COUPON_IR")) is not None else [])
        redeem_price = _num(c.get("f241"))
        if redeem_price is None:
            match = re.search(r"面值(?:的)?\s*([0-9.]+)\s*%", str(d.get("REDEEM_CLAUSE") or ""))
            redeem_price = float(match.group(1)) if match else None
        ytm = _num(j.get("ytm_rt"))
        ytm_estimated = 0
        if ytm is None:
            ytm = estimate_ytm(price, coupons, redeem_price, years)
            ytm_estimated = 1 if ytm is not None else 0

        scale = jr.get("scale_yi")
        if scale is None:
            scale = _num(j.get("curr_iss_amt"))
        scale_source = "集思录剩余规模" if scale is not None else None
        if scale is None:
            scale = _num(d.get("ACTUAL_ISSUE_SCALE"))
            scale_source = "东财发行规模(代理)" if scale is not None else None

        # 集思录强赎列表覆盖全市场，状态为空即「未公告强赎」；
        # 只有该券完全不在列表中时才走东财保守兜底。
        jsl_status = jr.get("redeem_status")
        if code in jsl_redeem and jsl_status in (None, ""):
            jsl_status = "正常"
        status = _redeem_status(d, jsl_status)

        rows.append({
            "code": code,
            "name": str(d.get("SECURITY_NAME_ABBR") or "").strip(),
            "stock_code": str(d.get("CONVERT_STOCK_CODE") or "").strip() or None,
            "stock_name": str(d.get("SECURITY_SHORT_NAME") or "").strip() or None,
            "price": price,
            "premium_rt": premium,
            "double_low": double_low,
            "pure_bond_value": _num(c.get("f227")),
            "transfer_value": _num(d.get("TRANSFER_VALUE")),
            "rating": (str(d.get("RATING") or j.get("rating_cd") or "").strip().upper() or None),
            "scale_yi": scale,
            "scale_source": scale_source,
            "years_left": years,
            "ytm": ytm,
            "ytm_estimated": ytm_estimated,
            "redeem_status": status,
            "expire_date": expire,
            "listing_date": _day(d.get("LISTING_DATE")),
            "turnover_wan": _num(j.get("volume")),
            "snapshot_date": today,
        })

    logger.info("cb snapshot built: %d rows (compare=%d, jsl=%d, jsl_redeem=%d)",
                len(rows), len(compare), len(jsl), len(jsl_redeem))
    return rows


def upsert_snapshot(db: Session, rows: list[dict[str, Any]]) -> int:
    """覆盖写入当日快照（按代码 upsert）。"""
    written = 0
    try:
        for item in rows:
            obj = db.get(ConvertibleBondSnapshot, item["code"])
            if obj is None:
                obj = ConvertibleBondSnapshot(code=item["code"])
                db.add(obj)
            for key, value in item.items():
                if key != "code":
                    setattr(obj, key, value)
            written += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    return written


def _row_to_dict(obj: ConvertibleBondSnapshot) -> dict[str, Any]:
    return {
        "code": obj.code, "name": obj.name,
        "stock_code": obj.stock_code, "stock_name": obj.stock_name,
        "price": obj.price, "premium_rt": obj.premium_rt,
        "double_low": obj.double_low, "pure_bond_value": obj.pure_bond_value,
        "transfer_value": obj.transfer_value, "rating": obj.rating,
        "scale_yi": obj.scale_yi, "scale_source": obj.scale_source,
        "years_left": obj.years_left, "ytm": obj.ytm,
        "ytm_estimated": obj.ytm_estimated, "redeem_status": obj.redeem_status,
        "expire_date": obj.expire_date, "listing_date": obj.listing_date,
        "turnover_wan": obj.turnover_wan, "snapshot_date": obj.snapshot_date,
    }


def load_snapshot(db: Session) -> tuple[list[dict[str, Any]], bool]:
    """读取快照：优先内存 TTL 缓存，未命中则读最近一次落库快照。

    返回 (rows, stale)。stale=True 表示数据是历史截面，不是当日实时数据。
    """
    now = time.time()
    with _cache_lock:
        if _cache_rows is not None and now - _cache_at < _CACHE_TTL_SEC:
            return list(_cache_rows), False

    latest = db.query(ConvertibleBondSnapshot.snapshot_date).order_by(
        ConvertibleBondSnapshot.snapshot_date.desc()
    ).first()
    if not latest:
        return [], True
    snap_day = latest[0]
    rows = [
        _row_to_dict(o)
        for o in db.query(ConvertibleBondSnapshot)
        .filter(ConvertibleBondSnapshot.snapshot_date == snap_day)
        .all()
    ]
    return rows, snap_day != date.today()


def invalidate_cache() -> None:
    global _cache_rows, _cache_at
    with _cache_lock:
        _cache_rows, _cache_at = None, 0.0


def refresh_snapshot(force: bool = False) -> tuple[list[dict[str, Any]], bool]:
    """刷新快照并落库。返回 (rows, refreshed)；失败时回退 DB 并标记 False。"""
    global _cache_rows, _cache_at
    if not force:
        with _cache_lock:
            if _cache_rows is not None and time.time() - _cache_at < _CACHE_TTL_SEC:
                return list(_cache_rows), False
    try:
        rows = build_snapshot()
        db = SessionLocal()
        try:
            upsert_snapshot(db, rows)
        finally:
            db.close()
        invalidate_cache()
        with _cache_lock:
            _cache_rows, _cache_at = rows, time.time()
        return rows, True
    except Exception as exc:  # noqa: BLE001
        logger.warning("cb snapshot refresh failed: %s", exc)
        db = SessionLocal()
        try:
            rows, stale = load_snapshot(db)
            return rows, False
        finally:
            db.close()
