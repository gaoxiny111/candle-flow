from datetime import datetime

from sqlalchemy import DateTime, Integer, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MacroTrend(Base):
    """宏观估值指标的原始历史序列缓存（只存一行，payload 为 JSON）。

    为什么不落业务表：ERP 与巴菲特指标的历史序列都是「第三方日频序列」，
    系统不参与其数值生成，只做锚定与抽样展示。按天一行会把库撑到几万行，
    而查询只有「取全量」一种，单行 JSON 更简单也不会写放大。

    只缓存**原始序列**（未锚定）；锚定要跟随当天实时总市值/GDP 变化，
    由 `services/macro_trend.py` 在请求时计算，因此缓存不失效于口径变动。
    """

    __tablename__ = "macro_trend"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
