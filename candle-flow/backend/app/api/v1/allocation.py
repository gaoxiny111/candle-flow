"""资产配置 / 动态平衡 API。"""

from typing import Any

from fastapi import APIRouter, Body, Depends, File, HTTPException, UploadFile
from sqlalchemy.orm import Session

from app.api.deps import get_optional_user
from app.database import get_db
from app.schemas.common import ApiResponse
from app.services import allocation as svc
from app.services.allocation_data import (
    CLASSES,
    CLASS_KEYS,
    DEFAULT_PROXIES,
    INSTRUMENTS,
    parse_import_text,
)

router = APIRouter()


def _uid(user: Any) -> str:
    return svc.effective_user_id(user)


def _bad(exc: Exception, code: int = 400) -> None:
    raise HTTPException(status_code=code, detail=str(exc)) from exc


@router.get("/allocation/options")
def allocation_options():
    return ApiResponse(
        data={
            "classes": [
                {
                    "key": k, "label": CLASSES[k]["label"],
                    "min": CLASSES[k]["min"], "max": CLASSES[k]["max"],
                    "default_proxy": DEFAULT_PROXIES[k],
                }
                for k in CLASS_KEYS
            ],
            "instruments": [{"key": k, "label": v} for k, v in INSTRUMENTS.items()],
            "import_hint": (
                "支持 Tab / 逗号 / 竖线分隔，可带表头。列顺序：代码 名称 数量 成本价 "
                "[类型] [大类] [现价]。类型可填 股票/B股/ETF/场外基金/黄金/债券；"
                "大类可填 核心底仓/卫星进攻/债券/黄金。不填则自动猜测，导入后可修改。"
            ),
        }
    )


@router.get("/allocation/config")
def get_config(db: Session = Depends(get_db), user: Any = Depends(get_optional_user)):
    return ApiResponse(data=svc.config_out(svc.get_config(db, _uid(user))))


@router.put("/allocation/config")
def put_config(
    body: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    try:
        data = svc.update_config(db, _uid(user), body)
    except ValueError as e:
        _bad(e)
    return ApiResponse(data=data)


@router.get("/allocation/holdings")
def get_holdings(db: Session = Depends(get_db), user: Any = Depends(get_optional_user)):
    rows = svc.list_holdings(db, _uid(user))
    # PE 分位是纯展示字段：用持仓自带名称匹配跟踪指数，覆盖场外基金
    return ApiResponse(data=svc.attach_valuations(rows, db))


@router.post("/allocation/holdings")
def post_holding(
    body: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    try:
        data = svc.create_holding(db, _uid(user), body)
    except ValueError as e:
        _bad(e)
    return ApiResponse(data=data)


@router.put("/allocation/holdings/{holding_id}")
def put_holding(
    holding_id: int,
    body: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    try:
        data = svc.update_holding(db, _uid(user), holding_id, body)
    except LookupError as e:
        _bad(e, 404)
    except ValueError as e:
        _bad(e)
    return ApiResponse(data=data)


@router.delete("/allocation/holdings/{holding_id}")
def remove_holding(
    holding_id: int,
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    try:
        svc.delete_holding(db, _uid(user), holding_id)
    except LookupError as e:
        _bad(e, 404)
    return ApiResponse(data={"deleted": holding_id})


@router.post("/allocation/holdings/bulk")
def bulk_holdings(
    body: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    rows = body.get("holdings")
    try:
        data = svc.bulk_replace(db, _uid(user), rows)
    except ValueError as e:
        _bad(e)
    return ApiResponse(data=data)


@router.post("/allocation/holdings/import")
def import_holdings(body: dict[str, Any] = Body(...)):
    """只解析预览，不写库；用户在页面上核对归类后再 bulk 保存。"""
    text = body.get("text") or ""
    return ApiResponse(data=parse_import_text(str(text)))


@router.post("/allocation/ocr")
async def ocr_holdings(file: UploadFile = File(...)):
    """上传持仓截图，识别为待核对的预览行（不写库）。"""
    from app.services import allocation_ocr as ocr

    data = await file.read(12 * 1024 * 1024)
    if not data:
        _bad(ValueError("图片内容为空"))
    return ApiResponse(data=ocr.recognize_image(data))


@router.post("/allocation/refresh")
def refresh(db: Session = Depends(get_db), user: Any = Depends(get_optional_user)):
    return ApiResponse(data=svc.refresh_prices(db, _uid(user)))


@router.post("/allocation/calculate")
def calculate(
    body: dict[str, Any] | None = Body(default=None),
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    do_refresh = True if body is None else bool(body.get("refresh", True))
    data = svc.calculate(db, _uid(user), do_refresh=do_refresh)
    return ApiResponse(data=data)


@router.get("/allocation/latest")
def latest(db: Session = Depends(get_db), user: Any = Depends(get_optional_user)):
    return ApiResponse(data=svc.get_latest(db, _uid(user)))


@router.get("/allocation/signals")
def signals(
    limit: int = 50,
    status: str | None = None,
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    return ApiResponse(data=svc.list_signals(db, _uid(user), limit=limit, status=status))


@router.post("/allocation/signals/{signal_id}/status")
def signal_status(
    signal_id: int,
    body: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    user: Any = Depends(get_optional_user),
):
    try:
        data = svc.set_signal_status(db, _uid(user), signal_id, str(body.get("status") or ""))
    except (ValueError, LookupError) as e:
        _bad(e, 404 if isinstance(e, LookupError) else 400)
    return ApiResponse(data=data)
