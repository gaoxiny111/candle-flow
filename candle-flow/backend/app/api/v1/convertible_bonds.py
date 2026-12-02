"""可转债双低筛选 API（研究展示，不参与评分与调仓）。"""

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.common import ApiResponse
from app.services.convertible_bond_screen import PROFILES, screen

router = APIRouter()


@router.get("/convertible-bonds/profiles")
def get_profiles():
    """返回三档预设阈值，供前端展示。"""
    return ApiResponse(data={key: asdict(value) for key, value in PROFILES.items()})


@router.get("/convertible-bonds/screen")
def get_screen(
    profile: str = Query(default="standard", description="standard / strict / loose"),
    max_price: float | None = Query(default=None, ge=50, le=300),
    max_premium: float | None = Query(default=None, ge=-10, le=200),
    min_scale_yi: float | None = Query(default=None, ge=0, le=100),
    min_years: float | None = Query(default=None, ge=0, le=20),
    min_rating: str | None = Query(default=None, description="如 AA- / AA / AAA"),
    max_double_low: float | None = Query(default=None, ge=50, le=400),
    pool_size: int | None = Query(default=None, ge=1, le=50),
    refresh: bool = Query(default=False, description="强制刷新行情快照"),
    fundamental_check: bool = Query(
        default=True, description="正股基本面二次确认（自动剔除连续亏损的伪双低）"
    ),
    db: Session = Depends(get_db),
):
    """按双低值升序筛选可转债，返回候选池与等权配置建议。"""
    if profile not in PROFILES:
        raise HTTPException(status_code=400, detail=f"未知策略档位: {profile}")
    overrides = {
        "max_price": max_price,
        "max_premium": max_premium,
        "min_scale_yi": min_scale_yi,
        "min_years": min_years,
        "min_rating": min_rating,
        "max_double_low": max_double_low,
        "pool_size": pool_size,
    }
    overrides = {key: value for key, value in overrides.items() if value is not None}
    try:
        data = screen(db, profile, overrides, force_refresh=refresh,
                      fundamental_check=fundamental_check)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 数据源异常转 503
        raise HTTPException(
            status_code=503, detail=f"可转债筛选失败（数据源不可用）：{exc}"
        ) from exc
    return ApiResponse(data=data)
