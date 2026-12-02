from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MacroBuffett(Base):
    """A股巴菲特指标快照（沪深北交易所总市值 / GDP TTM）。

    单行表（id=1），只保留最近一次抓取结果；落库仅为跨重启复用、少打外部接口。
    纯展示指标，不参与 composite_score、不自动执行调仓。
    """

    __tablename__ = "macro_buffett"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    market_cap_yi: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 沪深北分交易所市值（亿元）JSON；用于证明总市值确实是三大交易所合计。
    market_breakdown_json: Mapped[str | None] = mapped_column(Text, nullable=True, default="{}")
    gdp_ttm_yi: Mapped[float | None] = mapped_column(Float, nullable=True)
    ratio_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_date: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    gdp_period: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
