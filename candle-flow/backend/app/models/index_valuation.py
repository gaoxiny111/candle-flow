from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Float, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class IndexValuation(Base):
    """跟踪指数的 PE/PB 估值快照（「我的关注」ETF 指数估值列）。

    ETF 自身是基金，行情接口不返回 PE，所以这里缓存的是**所跟踪指数**的估值。
    数据来自蛋卷估值中心，落库只为跨重启复用 + 少打外部接口。
    """

    __tablename__ = "index_valuation"

    index_code: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pe: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pb: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # 与前端同口径：0~100（蛋卷原始是 0~1）
    pe_percentile: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pb_percentile: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    eva_type: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    trade_date: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
