from datetime import datetime

from sqlalchemy import DateTime, Integer, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MacroClock(Base):
    """美林投资时钟的原始月度序列缓存（只存一行，payload 为 JSON）。

    与 `MacroTrend` 同理：PMI / CPI 都是国家统计局月度序列，
    系统既不生成也不修订它们，只按月份对齐后判定象限，单行 JSON 足够。
    存的是**原始序列**，象限与动能由 `services/macro_clock.py` 在请求时计算，
    这样判定规则调整后无需清缓存。
    """

    __tablename__ = "macro_clock"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
