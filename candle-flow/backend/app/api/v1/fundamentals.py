from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.common import ApiResponse
from app.services.fundamental_screen import (
    AUTO_THEME_TOP_N,
    ScreenThresholds,
    analyze_symbols,
    clear_pool,
    list_pool,
    pool_items_out,
    screen_fundamentals,
    themes_catalog,
)

router = APIRouter()


class ScreenRequest(BaseModel):
    themes: list[str] | None = None
    auto_themes: bool = True
    top_themes: int = Field(default=AUTO_THEME_TOP_N, ge=1, le=6)
    pool_size: int = Field(default=20, ge=5, le=50)
    roe_min: float = 15.0
    growth_min: float = 15.0
    debt_max: float = 60.0
    pe_pct_max: float = 40.0
    pb_pct_max: float = 40.0
    peg_max: float = 1.5
    enrich_valuation: bool = True
    enrich_debt: bool = True


class AnalyzeRequest(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=50)
    enrich_valuation: bool = True
    enrich_debt: bool = True


@router.get("/fundamentals/themes")
def get_themes():
    return ApiResponse(
        data={
            "themes": themes_catalog(),
            "defaults": [],
            "auto": True,
            "note": "景气赛道采用四维验证（盈利/供需代理/政策/资金）：盈利端一票否决，共振≥3 才入选。供需为板块量价代理，非乘联会/SMM 原始数据。",
        }
    )


@router.get("/fundamentals/pool")
def get_pool(db: Session = Depends(get_db)):
    rows = list_pool(db)
    run_id = rows[0].pool_run_id if rows else ""
    return ApiResponse(
        data={
            "pool_run_id": run_id,
            "count": len(rows),
            "items": pool_items_out(rows, db),
        }
    )


@router.delete("/fundamentals/pool")
def delete_pool(db: Session = Depends(get_db)):
    n = clear_pool(db)
    return ApiResponse(data={"cleared": n})


@router.post("/fundamentals/analyze")
def analyze_watchlist(body: AnalyzeRequest, db: Session = Depends(get_db)):
    """Watchlist fundamental snapshot (ROE / growth / debt / verdict)."""
    if not body.symbols:
        return ApiResponse(data={"report_dates": [], "items": []})
    try:
        data = analyze_symbols(
            db,
            body.symbols,
            enrich_valuation=body.enrich_valuation,
            enrich_debt=body.enrich_debt,
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"基本面分析失败：{e}") from e
    return ApiResponse(data=data)


@router.post("/fundamentals/position")
def run_position(db: Session = Depends(get_db)):
    """Layer-2: PE percentile + weekly/monthly candles → bottom/mid/top zones."""
    from app.services.fundamental_position import position_pool

    rows = list_pool(db)
    if not rows:
        raise HTTPException(status_code=400, detail="请先运行第一层季度筛选生成候选池")
    try:
        data = position_pool(db)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"战略定位失败：{e}") from e
    return ApiResponse(data=data)


@router.post("/fundamentals/tactics")
def run_tactics(db: Session = Depends(get_db)):
    """Layer-3: daily pullback + confirm + stop for bottom-zone names."""
    from app.services.fundamental_tactics import tactics_pool

    rows = list_pool(db)
    if not rows:
        raise HTTPException(status_code=400, detail="请先运行第一层季度筛选生成候选池")
    try:
        data = tactics_pool(db, require_bottom=True)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"战术入场扫描失败：{e}") from e
    return ApiResponse(data=data)


@router.post("/fundamentals/hold")
def run_hold(db: Session = Depends(get_db)):
    """Layer-4: add / reduce / exit + market-regime weights."""
    from app.services.fundamental_hold import hold_pool

    rows = list_pool(db)
    if not rows:
        raise HTTPException(status_code=400, detail="请先运行第一层季度筛选生成候选池")
    try:
        data = hold_pool(db)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"持仓管理扫描失败：{e}") from e
    return ApiResponse(data=data)


@router.post("/fundamentals/screen")
def run_screen(body: ScreenRequest, db: Session = Depends(get_db)):
    th = ScreenThresholds(
        roe_min=body.roe_min,
        growth_min=body.growth_min,
        debt_max=body.debt_max,
        pe_pct_max=body.pe_pct_max,
        pb_pct_max=body.pb_pct_max,
        peg_max=body.peg_max,
        pool_size=body.pool_size,
    )
    try:
        run_id, rows, used_dates, theme_meta = screen_fundamentals(
            db,
            themes=body.themes,
            auto_themes=body.auto_themes if body.themes is None else False,
            top_themes=body.top_themes,
            thresholds=th,
            enrich_valuation=body.enrich_valuation,
            enrich_debt=body.enrich_debt,
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"基本面筛选失败：{e}") from e
    saved = list_pool(db)
    selected = [t["theme"] for t in theme_meta if t.get("selected")] if theme_meta else []
    scanned = selected or [t["theme"] for t in theme_meta] if theme_meta else (body.themes or [])
    return ApiResponse(
        data={
            "pool_run_id": run_id,
            "count": len(saved),
            "scanned_themes": scanned,
            "theme_prosperity": theme_meta,
            "theme_scorecards": theme_meta,
            "auto_themes": body.themes is None or body.auto_themes,
            "report_dates": used_dates,
            "items": pool_items_out(saved, db),
        }
    )


@router.get("/fundamentals/high-dividend")
def get_high_dividend(
    universe: str = Query(default="large_cap", pattern="^(large_cap|csi_div|all)$"),
    top: int = Query(default=5000, ge=1, le=6000),
    limit: int | None = Query(default=None, ge=1, le=500),
    refresh: bool = Query(default=False),
):
    """高股息选股（三档，按行业分流）。

    候选池：仅 A 股主板（沪 600/601/603/605、深 000/001/002/003），
    不含科创板（688/689）与创业板（300/301）。
    默认初始池：A股主板大盘（市值≥200亿）。
    ① 普通高股息（非银行）：PE≤15 · PB≤1.5 · 均息≥4% · 支付率30~80% · OCF/净利≥0.8
    ② 核心资产：PE≤25 · PB≤8.0 · 均息≥3.0% · ROE≥12% · OCF/净利≥0.6 · 市值≥1000亿
    ③ 银行特赦（仅银行）：PE≤15 · PB≤1.0 · 均息≥3.5% · 支付率25~80% · 跳过现金流
    分红口径：按会计年度归集（东财，中期+末期同属一年度，只认有末期的年度）。
    """
    from app.services.high_dividend import scan_high_dividend

    try:
        data = scan_high_dividend(
            universe=universe,
            limit=limit,
            refresh=refresh,
            top=top,
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"高股息筛选失败：{e}") from e
    return ApiResponse(data=data)


@router.get("/fundamentals/profit-top")
def get_profit_top(
    report_date: str | None = Query(default=None, description="报告期 YYYYMMDD，默认最新季度末"),
    limit: int = Query(default=20, ge=1, le=100),
):
    """A股归母净利润 TOP 榜（东财业绩报表，纯展示不参与评分）。"""
    from app.services.profit_top import profit_top

    try:
        data = profit_top(report_date, limit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"净利润榜取数失败：{e}") from e
    return ApiResponse(data=data)


@router.get("/fundamentals/rank-boards")
def get_rank_boards(
    report_date: str | None = Query(default=None, description="报告期 YYYYMMDD，默认最新季度末"),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """五个财务榜单一次返回（同屏展示，纯展示不参与评分）。"""
    from app.services.rank_board import rank_boards_all

    try:
        data = rank_boards_all(report_date=report_date, limit=limit, db=db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"榜单取数失败：{e}") from e
    return ApiResponse(data=data)


@router.get("/fundamentals/rank-board")
def get_rank_board(
    metric: str = Query(default="profit", description="profit/roe/ocf/gross_margin/debt_ratio"),
    report_date: str | None = Query(default=None, description="报告期 YYYYMMDD，默认最新季度末"),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """财务指标榜单（净利润/ROE/现金流/毛利率/资产负债率，纯展示不参与评分）。"""
    from app.services.rank_board import rank_board

    try:
        data = rank_board(metric=metric, report_date=report_date, limit=limit, db=db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"榜单取数失败：{e}") from e
    return ApiResponse(data=data)


@router.get("/fundamentals/large-cap-board")
def get_large_cap_board(
    min_cap_yi: float = Query(default=0.0, ge=0.0, le=5000.0),
    top: int = Query(default=6000, ge=1, le=6000),
    universe_limit: int = Query(default=6000, ge=50, le=6000),
    refresh: bool = Query(default=False),
    grade: str | None = Query(default="all"),
    pending_limit: int = Query(default=200, ge=1, le=500),
    pending_offset: int = Query(default=0, ge=0),
):
    """A股基本面榜：按 A/B/C/D/E 分组。默认只返回已评分，未评分分页拉取。"""
    from app.services.large_cap_board import scan_large_cap_board

    try:
        data = scan_large_cap_board(
            min_cap_yi=min_cap_yi,
            top=top,
            universe_limit=universe_limit,
            refresh=refresh,
            grade=grade,
            pending_limit=pending_limit,
            pending_offset=pending_offset,
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"大盘股榜失败：{e}") from e
    return ApiResponse(data=data)


@router.post("/fundamentals/large-cap-board/pause")
def pause_large_cap_scoring():
    """暂停后台打分：在个股之间挂起工作线程（协作式，不杀线程、不留半截状态）。"""
    from app.services.large_cap_board import pause_scoring

    return ApiResponse(data={"progress": pause_scoring(), "paused": True})


@router.post("/fundamentals/large-cap-board/resume")
def resume_large_cap_scoring():
    """继续后台打分。"""
    from app.services.large_cap_board import resume_scoring

    return ApiResponse(data={"progress": resume_scoring(), "paused": False})


