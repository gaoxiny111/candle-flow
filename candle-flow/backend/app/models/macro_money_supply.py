from datetime import datetime

from sqlalchemy import DateTime, Float, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MacroMoneySupply(Base):
    """月度货币供应量（M0/M1/M2）与 M1-M2 剪刀差。

    数据来自 akshare ``macro_china_money_supply``（央行口径），全量历史落库，
    只在月度更新时刷新。纯展示层：不参与 ``composite_score``，不写 ``SCORING_VERSION``。

    口径提醒：央行自 2025-01 起修订 M1 口径（纳入个人活期存款、非银支付机构
    客户备付金），新旧口径的同比不完全可比。``caliber`` 字段标注口径版本，
    前端画图时须显式提示断点，不得跨口径直接做趋势外推。
    """

    __tablename__ = "macro_money_supply"

    # 统计月份，形如 "2026-10"（主键，央行月度数据唯一）
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    m0: Mapped[float | None] = mapped_column(Float, nullable=True)
    m1: Mapped[float | None] = mapped_column(Float, nullable=True)
    m2: Mapped[float | None] = mapped_column(Float, nullable=True)
    m0_yoy: Mapped[float | None] = mapped_column(Float, nullable=True)
    m1_yoy: Mapped[float | None] = mapped_column(Float, nullable=True)
    m2_yoy: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 剪刀差 = M1 同比 - M2 同比（百分点）
    scissors: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 口径版本：old（2025-01 前）/ new（2025-01 起）
    caliber: Mapped[str] = mapped_column(String(8), nullable=False, default="new")
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
