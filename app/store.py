"""线程安全的内存存储：物理页台账、版本号与试算计划生命周期。"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .planner import Move, PageRequest, PageState, PlanResult, plan_batch

PLAN_PENDING = "pending"
PLAN_CONFIRMED = "confirmed"
PLAN_REJECTED = "rejected"          # 确认时发现页已变动
PLAN_CANCELLED = "cancelled"
PLAN_SUPERSEDED = "superseded"      # 被更新的试算计划顶替


class StoreError(Exception):
    """业务校验失败（API 层映射为 4xx）。"""


class StalePlanError(StoreError):
    """试算取数后、发布前台账被整体重置，在途计划必须作废、重新发起。"""


@dataclass
class Page:
    pfn: int
    owner: Optional[str] = None
    movable: bool = True
    reserved: bool = False

    def snapshot(self) -> dict:
        return {
            "pfn": self.pfn,
            "owner": self.owner,
            "movable": self.movable,
            "reserved": self.reserved,
        }


@dataclass
class PlanRecord:
    plan_id: str
    status: str
    result: PlanResult
    version: int                       # 试算时的状态版本
    page_snapshots: Dict[int, dict]    # 计划依赖页的快照
    move_budget: int
    requests: List[dict]
    detail: Optional[dict] = None     # 确认/驳回后的结果说明


class PageStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pages: Dict[int, Page] = {}
        self._version: int = 0
        # 台账年代号：每次整体重置 +1，用于作废“取数后、发布前”跨过重置的在途试算。
        # 与 state_version 区分：普通申请/释放只推进 state_version，不动 epoch。
        self._epoch: int = 0
        self._plans: Dict[str, PlanRecord] = {}
        self._pending_id: Optional[str] = None

    # ---------- 内部工具 ----------
    def _bump(self) -> None:
        self._version += 1

    def _get(self, pfn: int) -> Page:
        if pfn not in self._pages:
            raise StoreError(f"页 {pfn} 不存在")
        return self._pages[pfn]

    def _plan_view(self, record: PlanRecord) -> dict:
        r = record.result
        return {
            "plan_id": record.plan_id,
            "status": record.status,
            "state_version": record.version,
            "current_version": self._version,
            "move_budget": record.move_budget,
            "satisfied": [
                {"vm_id": vm_id, "start_pfn": start, "size": size}
                for vm_id, start, size in r.satisfied
            ],
            "moves": [
                {"pfn": m.pfn, "owner": m.owner, "destination": m.destination}
                for m in r.moves
            ],
            "total_moves": r.total_moves,
            "unsatisfied": [
                {"vm_id": vm_id, "reason": reason}
                for vm_id, reason in r.unsatisfied
            ],
            "detail": record.detail,
        }

    # ---------- 台账初始化 ----------
    def reset_pages(self, pages: List[dict]) -> dict:
        with self._lock:
            pfns = [p["pfn"] for p in pages]
            if len(pfns) != len(set(pfns)):
                raise StoreError("物理页 pfn 存在重复")
            if any(p < 0 for p in pfns):
                raise StoreError("pfn 不能为负数")
            self._pages = {
                p["pfn"]: Page(
                    pfn=p["pfn"],
                    owner=p.get("owner"),
                    movable=bool(p.get("movable", True)),
                    reserved=bool(p.get("reserved", False)),
                )
                for p in pages
            }
            # 旧计划全部失效
            for old in self._plans.values():
                if old.status == PLAN_PENDING:
                    old.status = PLAN_SUPERSEDED
            self._plans.clear()
            self._pending_id = None
            self._bump()
            self._epoch += 1
            return {"state_version": self._version, "pages": len(self._pages)}

    def state_view(self) -> dict:
        with self._lock:
            return {
                "state_version": self._version,
                "pages": [self._pages[p].snapshot() for p in sorted(self._pages)],
                "pending_plan_id": self._pending_id,
            }

    # ---------- 普通页申请 / 释放（试算期间照常工作） ----------
    def allocate(self, owner: str, pfn: int, movable: bool = True) -> dict:
        with self._lock:
            page = self._get(pfn)
            if page.reserved:
                raise StoreError(f"页 {pfn} 已被大页预留，不能普通申请")
            if page.owner is not None:
                raise StoreError(f"页 {pfn} 已被 {page.owner} 占用")
            page.owner = owner
            page.movable = movable
            self._bump()
            return page.snapshot()

    def free(self, pfn: int) -> dict:
        with self._lock:
            page = self._get(pfn)
            if page.reserved:
                raise StoreError(f"页 {pfn} 是预留页，不能普通释放")
            if page.owner is None:
                raise StoreError(f"页 {pfn} 本来就是空闲页")
            page.owner = None
            self._bump()
            return page.snapshot()

    # ---------- 批量试算 ----------
    def create_plan(
        self,
        requests: List[dict],
        move_budget: int,
        compute_delay_ms: int = 0,
    ) -> dict:
        # 阶段 1（短锁）：校验并冻结试算所需的台账快照。锁只持有拷贝的时间，
        # 普通页申请/释放与台账重置不会被随后的规划计算阻塞。
        with self._lock:
            if not self._pages:
                raise StoreError("物理页台账为空，请先录入物理页")
            vm_ids = [r["vm_id"] for r in requests]
            if len(vm_ids) != len(set(vm_ids)):
                raise StoreError("同一批次中 vm_id 不能重复")

            epoch_at_read = self._epoch
            version_at_read = self._version
            planner_pages = {
                pfn: PageState(
                    pfn=p.pfn,
                    owner=p.owner,
                    movable=p.movable,
                    reserved=p.reserved,
                )
                for pfn, p in self._pages.items()
            }
            page_requests = [
                PageRequest(vm_id=r["vm_id"], size=r["size"]) for r in requests
            ]

        # 阶段 2（锁外）：DFS 规划在冻结快照上进行，期间台账可被任意并发修改。
        # compute_delay_ms 仅用于演示/测试“试算进行中”的交错操作，生产传 0。
        if compute_delay_ms > 0:
            time.sleep(compute_delay_ms / 1000.0)
        result = plan_batch(planner_pages, page_requests, move_budget)
        page_snapshots = {
            pfn: {
                "pfn": ps.pfn,
                "owner": ps.owner,
                "movable": ps.movable,
                "reserved": ps.reserved,
            }
            for pfn, ps in planner_pages.items()
            if pfn in result.touch_pfns
        }

        # 阶段 3（短锁）：发布前先比对台账年代号；取数后发生过整体重置则拒绝发布，
        # 不能在新台账上留下待确认计划。普通申请/释放不推进 epoch，不受影响。
        with self._lock:
            if self._epoch != epoch_at_read:
                raise StalePlanError(
                    "台账在试算期间被重置，本次试算基于旧台账，请重新发起试算"
                )
            plan_id = uuid.uuid4().hex[:12]
            if self._pending_id and self._pending_id in self._plans:
                self._plans[self._pending_id].status = PLAN_SUPERSEDED
            record = PlanRecord(
                plan_id=plan_id,
                status=PLAN_PENDING,
                result=result,
                version=version_at_read,
                page_snapshots=page_snapshots,
                move_budget=move_budget,
                requests=list(requests),
            )
            self._plans[plan_id] = record
            self._pending_id = plan_id
            return self._plan_view(record)

    def get_plan(self, plan_id: str) -> dict:
        with self._lock:
            record = self._plans.get(plan_id)
            if record is None:
                raise StoreError(f"计划 {plan_id} 不存在")
            return self._plan_view(record)

    def list_plans(self) -> List[dict]:
        with self._lock:
            return [self._plan_view(self._plans[i]) for i in sorted(self._plans)]

    def cancel_plan(self, plan_id: str) -> dict:
        with self._lock:
            record = self._plans.get(plan_id)
            if record is None:
                raise StoreError(f"计划 {plan_id} 不存在")
            if record.status != PLAN_PENDING:
                raise StoreError(f"计划当前状态为 {record.status}，不能取消")
            record.status = PLAN_CANCELLED
            if self._pending_id == plan_id:
                self._pending_id = None
            return self._plan_view(record)

    # ---------- 确认：冲突检测 + 一次性搬页与预留 ----------
    def confirm_plan(self, plan_id: str) -> dict:
        with self._lock:
            record = self._plans.get(plan_id)
            if record is None:
                raise StoreError(f"计划 {plan_id} 不存在")
            if record.status != PLAN_PENDING:
                raise StoreError(f"计划当前状态为 {record.status}，不能确认")

            # 冲突检测：计划依赖的任何一页属性发生变化即整批退回
            conflicts = []
            for pfn, snap in record.page_snapshots.items():
                current = self._get(pfn)
                if current.snapshot() != snap:
                    conflicts.append(
                        {
                            "pfn": pfn,
                            "snapshot_at_plan": snap,
                            "current": current.snapshot(),
                        }
                    )
            if conflicts:
                record.status = PLAN_REJECTED
                if self._pending_id == plan_id:
                    self._pending_id = None
                record.detail = {
                    "message": "计划依赖的页已变动，整批退回，请重新试算",
                    "state_version_at_plan": record.version,
                    "current_state_version": self._version,
                    "conflicts": conflicts,
                }
                return self._plan_view(record)

            result = record.result
            # 1) 搬页：先落目的地（目的地保证在获选区间之外且空闲）
            for move in result.moves:
                src = self._get(move.pfn)
                dst = self._get(move.destination)
                dst.owner = move.owner
                dst.movable = src.movable
                dst.reserved = False
                src.owner = None
            # 2) 预留：获选区间整体预留，归属对应虚拟机，预留页不可再搬
            for vm_id, start, size in result.satisfied:
                for pfn in range(start, start + size):
                    page = self._get(pfn)
                    page.owner = vm_id
                    page.reserved = True
                    page.movable = False

            record.status = PLAN_CONFIRMED
            self._pending_id = None
            self._bump()
            record.detail = {
                "message": "搬页与预留已一次完成",
                "state_version_after_commit": self._version,
            }
            return self._plan_view(record)
