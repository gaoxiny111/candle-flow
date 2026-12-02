"""可转债每日快照：供双低筛选与风控展示使用（不参与综合评分）。"""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Float, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ConvertibleBondSnapshot(Base):
    """单只可转债的截面快照，按债代码唯一。

    数据口径：东财公开行情 + 公告字段为主，集思录可选增强。
    缺失字段一律留 None，不用 0 或估算值冒充真实值。
    """

    __tablename__ = "convertible_bond_snapshot"

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    name: Mapped[str] = mapped_column(String(40), nullable=False, default="")

    # 正股
    stock_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    stock_name: Mapped[str | None] = mapped_column(String(40), nullable=True)

    # 价格与估值
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    premium_rt: Mapped[float | None] = mapped_column(Float, nullable=True)
    double_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    pure_bond_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    transfer_value: Mapped[float | None] = mapped_column(Float, nullable=True)

    # 债底保护与弹性
    rating: Mapped[str | None] = mapped_column(String(10), nullable=True)
    scale_yi: Mapped[float | None] = mapped_column(Float, nullable=True)
    scale_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    years_left: Mapped[float | None] = mapped_column(Float, nullable=True)
    ytm: Mapped[float | None] = mapped_column(Float, nullable=True)
    ytm_estimated: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    # 状态与流动性
    redeem_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    expire_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    listing_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    turnover_wan: Mapped[float | None] = mapped_column(Float, nullable=True)

    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
