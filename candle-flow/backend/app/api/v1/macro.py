from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.common import ApiResponse
from app.services.macro_erp import build_signal, get_erp
from app.services.macro_buffett import get_buffett
from app.services.macro_clock import get_clock
from app.services.macro_money_supply import get_money_supply
from app.services.macro_trend import DEFAULT_RANGE, RANGES, get_trend

router = APIRouter()


@router.get("/macro/money-supply")
def money_supply(db: Session = Depends(get_db)):
    """M1-M2 剪刀差月度数据（全量历史 + 最新状态 + 口径断点提示）。

    纯展示指标，不参与 composite_score。数据来自 akshare（央行月度口径），
    2025-01 口径切换点由后端标注，前端画图须显式提示。
    """
    return ApiResponse(data=get_money_supply(db=db))


@router.get("/macro/buffett")
def buffett(db: Session = Depends(get_db)):
    """A股巴菲特指标（沪深北交易所总市值 / GDP TTM）与仓位信号。

    纯展示：<80% 高仓位/满仓、80%~120% 中性、>120% 降仓/止盈；
    不参与 composite_score、不自动执行调仓。
    """
    return ApiResponse(data=get_buffett(db=db))


@router.get("/macro/trend")
def macro_trend(
    range: str = Query(DEFAULT_RANGE, description="区间：3m/6m/1y/3y/5y/10y/all"),
    db: Session = Depends(get_db),
):
    """ERP 与巴菲特指标的历史走势（含分带与阈值，纯展示）。

    - ERP：沪深300 1/PE − 10年国债，月度序列，末端对齐当日快照；
    - 巴菲特指标：第三方总市值序列按当日官方沪深北比值等比锚定；
    - 分带按绝对水平分档，与卡片信号同源；不参与 composite_score。
    """
    key = range if range in RANGES else DEFAULT_RANGE
    return ApiResponse(data=get_trend(db=db, range_key=key))


@router.get("/macro/clock")
def merrill_clock(force: bool = Query(False, description="跳过缓存，强制重抓"), db: Session = Depends(get_db)):
    """美林投资时钟：官方制造业 PMI × CPI 同比四象限定位（纯展示）。

    - 增长：PMI ≥ 50 扩张、< 50 收缩；
    - 通胀：CPI 同比近 3 月均值 vs 前 3 月均值，>0 上行、≤0 回落；
    - 象限：复苏→股票 / 过热→大宗商品 / 滞胀→现金短债 / 衰退→债券；
    - 不参与 composite_score，不产生调仓指令。
    """
    return ApiResponse(data=get_clock(db=db, force=force))


@router.get("/macro/allocation-signal")
def allocation_signal(db: Session = Depends(get_db)):
    """剪刀差 × ERP 二维配置信号（当前象限 + 四象限定义）。

    纯展示：不参与 composite_score、不产生调仓信号。
    """
    money = get_money_supply(db=db)
    erp = get_erp(db=db)
    return ApiResponse(data=build_signal(money, erp))
