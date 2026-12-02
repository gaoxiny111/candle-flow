from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MacroErp(Base):
    """股债收益差 ERP 快照（沪深300 盈利收益率 - 10 年期国债收益率）。

    单行表（id=1），只保留最近一次抓取结果；落库仅为跨重启复用、少打外部接口。
    纯展示指标，不参与 composite_score。
    """

    __tablename__ = "macro_erp"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    trade_date: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    index_code: Mapped[str] = mapped_column(String(16), nullable=False, default="SH000300")
    pe: Mapped[float | None] = mapped_column(Float, nullable=True)
    pe_percentile: Mapped[float | None] = mapped_column(Float, nullable=True)
    bond_yield_10y: Mapped[float | None] = mapped_column(Float, nullable=True)
    bond_date: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    erp: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
