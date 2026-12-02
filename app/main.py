"""FastAPI 入口：物理页台账、普通页申请/释放、批量试算与确认。"""

from __future__ import annotations

from typing import List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, validator

from .planner import MAX_REQUESTS_PER_BATCH
from .store import StalePlanError, StoreError
from . import store as store_module

app = FastAPI(
    title="大页批量预留演练 API",
    description=(
        "录入物理页归属与可移动状态，对最多 6 台虚拟机的 2/4 页对齐连续区间申请"
        "做批量试算：优先满足最多申请，其次最少搬页；确认时做乐观并发冲突检测。"
    ),
    version="1.0.0",
)

store = store_module.PageStore()


# ---------------- 请求 / 响应模型 ----------------
class PageIn(BaseModel):
    pfn: int = Field(..., ge=0, description="物理页帧号")
    owner: Optional[str] = Field(None, description="页主，null/缺省表示空闲")
    movable: bool = Field(True, description="false 表示固定页，固定页不搬")
    reserved: bool = Field(False, description="是否已被大页预留")


class ResetIn(BaseModel):
    pages: List[PageIn]


class AllocateIn(BaseModel):
    owner: str = Field(..., min_length=1)
    pfn: int = Field(..., ge=0)
    movable: bool = True


class FreeIn(BaseModel):
    pfn: int = Field(..., ge=0)


class VmRequestIn(BaseModel):
    vm_id: str = Field(..., min_length=1)
    size: int = Field(..., description="申请页数，只允许 2 或 4")

    @validator("size")
    def _size_ok(cls, v: int) -> int:
        if v not in (2, 4):
            raise ValueError("size 只允许 2 或 4")
        return v


class PlanIn(BaseModel):
    move_budget: int = Field(..., ge=0, description="搬页上限")
    requests: List[VmRequestIn]
    compute_delay_ms: int = Field(
        0,
        ge=0,
        description=(
            "测试/演示用：规划计算在锁外额外睡眠的毫秒数，用于模拟长试算期间的"
            "并发普通页操作；生产环境保持 0"
        ),
    )

    @validator("requests")
    def _batch_size(cls, v: List[VmRequestIn]) -> List[VmRequestIn]:
        if not v:
            raise ValueError("至少需要一个申请")
        if len(v) > MAX_REQUESTS_PER_BATCH:
            raise ValueError(f"每批最多 {MAX_REQUESTS_PER_BATCH} 台虚拟机")
        ids = [item.vm_id for item in v]
        if len(ids) != len(set(ids)):
            raise ValueError("同一批次中 vm_id 不能重复")
        return v


# ---------------- 路由 ----------------
@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/admin/pages", summary="录入/重置物理页台账")
def reset_pages(payload: ResetIn) -> dict:
    try:
        return store.reset_pages([p.dict() for p in payload.pages])
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/state", summary="查看当前物理页与版本号")
def get_state() -> dict:
    return store.state_view()


@app.post("/pages/allocate", summary="普通页申请（试算期间照常可用）")
def allocate_page(payload: AllocateIn) -> dict:
    try:
        return store.allocate(payload.owner, payload.pfn, payload.movable)
    except StoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/pages/free", summary="普通页释放（试算期间照常可用）")
def free_page(payload: FreeIn) -> dict:
    try:
        return store.free(payload.pfn)
    except StoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/plans", summary="批量预留试算（返回获选区间、搬页清单、未满足申请）")
def create_plan(payload: PlanIn) -> dict:
    try:
        return store.create_plan(
            [r.dict() for r in payload.requests],
            payload.move_budget,
            compute_delay_ms=payload.compute_delay_ms,
        )
    except StalePlanError as exc:
        # 试算取数后台账被整体重置：在途计划作废，要求调用方重新发起
        raise HTTPException(status_code=409, detail=str(exc))
    except StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/plans", summary="列出全部试算计划")
def list_plans() -> dict:
    return {"plans": store.list_plans()}


@app.get("/plans/{plan_id}", summary="查询单个计划")
def get_plan(plan_id: str) -> dict:
    try:
        return store.get_plan(plan_id)
    except StoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/plans/{plan_id}/cancel", summary="取消待确认计划")
def cancel_plan(plan_id: str) -> dict:
    try:
        return store.cancel_plan(plan_id)
    except StoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post(
    "/plans/{plan_id}/confirm",
    summary="确认计划：页已变动则整批退回，否则一次完成搬页和预留",
)
def confirm_plan(plan_id: str) -> dict:
    try:
        view = store.confirm_plan(plan_id)
    except StoreError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if view["status"] == "rejected":
        raise HTTPException(status_code=409, detail=view["detail"])
    return view
