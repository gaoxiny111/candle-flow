"""资产配置 / 动态平衡：配置、持仓、快照、调仓信号。

纯配置层功能，不参与 composite_score，也不需要 bump SCORING_VERSION。
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, Numeric, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AssetAllocationConfig(Base):
    """每个用户一条的四类资产目标区间配置。"""

    __tablename__ = "asset_allocation_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(50), nullable=False, unique=True, index=True)
    bond_min: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=15.0)
    bond_max: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=20.0)
    core_min: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=45.0)
    core_max: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=50.0)
    satellite_min: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=20.0)
    satellite_max: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=25.0)
    gold_min: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=5.0)
    gold_max: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=10.0)
    # 偏离阈值，单位「百分点」；默认 ±5pp
    deviation_threshold: Mapped[float] = mapped_column(Numeric(6, 3), nullable=False, default=5.0)
    # JSON: {"bond": "511010.SH", "core": "510300.SH", ...}，低配且该类无持仓时的参考标的
    proxy_symbols: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class AssetHolding(Base):
    """一条持仓。instrument_type 决定取价方式，asset_class 决定归类。"""

    __tablename__ = "asset_holding"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    # stock_a / stock_b / etf / fund_otc / gold / bond
    instrument_type: Mapped[str] = mapped_column(String(20), nullable=False, default="stock_a")
    # bond / core / satellite / gold
    asset_class: Mapped[str] = mapped_column(String(20), nullable=False, default="core")
    quantity: Mapped[float] = mapped_column(Numeric(20, 6), nullable=False, default=0.0)
    cost_price: Mapped[float] = mapped_column(Numeric(20, 6), nullable=False, default=0.0)
    current_price: Mapped[float] = mapped_column(Numeric(20, 6), nullable=False, default=0.0)
    # 当日盈亏基准：股票为上一交易日收盘价，场外基金为上一期已披露净值
    prev_price: Mapped[float] = mapped_column(Numeric(20, 6), nullable=False, default=0.0)
    prev_price_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # 场外基金盘中估值（天天基金 gsz）：当日净值未披露时用于当日盈亏，不参与市值
    estimate_price: Mapped[float] = mapped_column(Numeric(20, 6), nullable=False, default=0.0)
    estimate_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # 计价币种：CNY / USD（沪市B股）；所有汇总金额统一折成人民币
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY", server_default="CNY")
    # 外币折人民币汇率：刷新行情时抓取并落库，避免每次汇总汇率漂移
    fx_rate: Mapped[float] = mapped_column(Numeric(12, 6), nullable=False, default=1.0, server_default="1")
    fx_rate_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # 手工市值：>0 时优先于 quantity * current_price（场外基金/实物黄金兜底）
    manual_market_value: Mapped[float | None] = mapped_column(Numeric(20, 4), nullable=True)
    # true 时刷新行情跳过这条，完全用手工价格/市值
    lock_price: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    price_source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    price_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("ix_asset_holding_user_class", "user_id", "asset_class"),)


class AllocationSnapshot(Base):
    """一次动态平衡计算的完整结果快照。"""

    __tablename__ = "allocation_snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    calculated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    total_value: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False, default=0.0)
    triggered_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payload: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class AllocationSignal(Base):
    """触发的调仓信号。同类同方向未处理时更新而非重复插入。"""

    __tablename__ = "allocation_signal"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    snapshot_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    asset_class: Mapped[str] = mapped_column(String(20), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)  # buy / sell
    current_pct: Mapped[float] = mapped_column(Numeric(8, 4), nullable=False, default=0.0)
    target_pct: Mapped[float] = mapped_column(Numeric(8, 4), nullable=False, default=0.0)
    deviation_pp: Mapped[float] = mapped_column(Numeric(8, 4), nullable=False, default=0.0)
    amount: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False, default=0.0)
    suggestions: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("ix_allocation_signal_user_status", "user_id", "status"),)
