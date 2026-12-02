"""纯函数式的批量预留规划器。

规则（与题目对应）：
* 每个申请（虚拟机）需要一个“对齐连续区间”：size=2 起点为偶数，size=4 起点为 4 的倍数。
* 区间内若存在固定页（movable=False）或已预留页，该区间不可用。
* 区间内被占用的可移动页必须先搬走；固定页不搬。
* 搬页目的地只能从“所有获选区间之外”的空闲页中挑选，搬走后页仍归原主。
* 目标优先级：先最大化满足的申请数，再最小化总搬页数；预算不足的方案直接淘汰。
* 每批最多 6 个申请，规模小，采用带回剪的 DFS 穷举，保证结果确定且最优。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# 未满足申请的原因码
REASON_NO_CANDIDATE = "no_feasible_region"   # 没有任何不含固定/预留页的对齐区间
REASON_BUDGET = "move_budget_exceeded"       # 受搬页上限约束，全局最优解里仍放不下
REASON_UNPROCESSED = "unprocessed"           # 理论上不会出现，仅作兜底

MAX_REQUESTS_PER_BATCH = 6


@dataclass(frozen=True)
class PageState:
    """规划器视角的单页快照。"""

    pfn: int
    owner: Optional[str]          # None 表示空闲
    movable: bool
    reserved: bool = False


@dataclass(frozen=True)
class PageRequest:
    vm_id: str
    size: int                     # 2 或 4


@dataclass(frozen=True)
class Move:
    pfn: int                      # 被搬走的页
    owner: str                    # 页主（搬走后仍归原主）
    destination: int              # 目的地空闲页


@dataclass
class PlanResult:
    satisfied: List[Tuple[str, int, int]] = field(default_factory=list)
    # 每项：(vm_id, 起点 pfn, 页数)
    moves: List[Move] = field(default_factory=list)
    unsatisfied: List[Tuple[str, str]] = field(default_factory=list)
    # 每项：(vm_id, 原因码)
    total_moves: int = 0
    touch_pfns: List[int] = field(default_factory=list)
    # 计划依赖的所有页（区间页 + 搬页目的地），供确认时做版本比对


def _is_blocking(page: PageState) -> bool:
    """固定页或已预留页会让区间直接不可用。"""
    return page.reserved or (page.owner is not None and not page.movable)


def aligned_candidates(
    pages: Dict[int, PageState], size: int
) -> List[Tuple[int, Tuple[int, ...]]]:
    """枚举某页数下全部合法的对齐区间。

    返回 [(起点, (区间内 pfn 序列), ...)]，按起点升序。
    """
    if not pages:
        return []
    max_pfn = max(pages)
    candidates: List[Tuple[int, Tuple[int, ...]]] = []
    start = 0
    while start + size - 1 <= max_pfn:
        span = tuple(range(start, start + size))
        if all(p in pages for p in span):
            candidates.append((start, span))
        start += size  # 对齐：2 页走偶数起点，4 页走 4 的倍数起点
    return candidates


def _region_feasible(pages: Dict[int, PageState], span: Tuple[int, ...]) -> bool:
    return not any(_is_blocking(pages[p]) for p in span)


def _evictions_in_region(
    pages: Dict[int, PageState], span: Tuple[int, ...]
) -> List[int]:
    """区间内需要搬走的占用可移动页（按 pfn 升序）。"""
    return [p for p in span if pages[p].owner is not None and pages[p].movable]


def plan_batch(
    pages: Dict[int, PageState],
    requests: List[PageRequest],
    move_budget: int,
) -> PlanResult:
    """计算最优批量预留方案（不修改任何输入状态）。"""
    if move_budget < 0:
        raise ValueError("move_budget 不能为负数")
    if len(requests) > MAX_REQUESTS_PER_BATCH:
        raise ValueError(f"每批最多 {MAX_REQUESTS_PER_BATCH} 个申请")

    # 1) 为每个申请准备候选区间（过滤掉含固定/预留页的）
    per_request: List[Tuple[PageRequest, List[Tuple[int, Tuple[int, ...]]]]] = []
    no_candidate: List[str] = []
    for req in requests:
        if req.size not in (2, 4):
            raise ValueError(f"申请 {req.vm_id} 的页数必须是 2 或 4")
        feasible = [
            (start, span)
            for start, span in aligned_candidates(pages, req.size)
            if _region_feasible(pages, span)
        ]
        if feasible:
            per_request.append((req, feasible))
        else:
            no_candidate.append(req.vm_id)

    # DFS 状态
    chosen_union: set[int] = set()
    chosen: List[Tuple[str, int, int]] = []
    chosen_evicted: set[int] = set()  # 当前已选区间内待搬走的页
    best: Optional[dict] = None  # {"count": int, "moves": int, "chosen": [...]}

    def leaf_feasible() -> bool:
        """搬页目的地约束：区间外空闲页必须放得下全部待搬页。"""
        outside_free = sum(
            1
            for p, page in pages.items()
            if page.owner is None and not page.reserved and p not in chosen_union
        )
        return outside_free >= len(chosen_evicted)

    def update_best(moves_so_far: int) -> None:
        nonlocal best
        if not leaf_feasible():
            return  # 该组合搬页无处落地，整组淘汰，继续找次优组合
        count = len(chosen)
        if (
            best is None
            or count > best["count"]
            or (count == best["count"] and moves_so_far < best["moves"])
        ):
            best = {
                "count": count,
                "moves": moves_so_far,
                "chosen": list(chosen),
            }

    def dfs(index: int, moves_so_far: int) -> None:
        # 上界剪枝：剩余申请全收也追不上当前最优满足数
        if best is not None and len(chosen) + (len(per_request) - index) < best["count"]:
            return
        if index == len(per_request):
            update_best(moves_so_far)
            return

        req, candidates = per_request[index]
        # 候选区间按起点升序，保证同等方案下字典序确定
        for start, span in candidates:
            if any(p in chosen_union for p in span):
                continue  # 区间与已选区间重叠
            evict = _evictions_in_region(pages, span)
            extra = len(evict)
            if moves_so_far + extra > move_budget:
                continue  # 超搬页上限
            chosen.append((req.vm_id, start, req.size))
            chosen_union.update(span)
            evicted_here = set(evict)
            chosen_evicted.update(evicted_here)
            dfs(index + 1, moves_so_far + extra)
            chosen.pop()
            for p in span:
                chosen_union.discard(p)
            chosen_evicted.difference_update(evicted_here)

        # 跳过该申请
        dfs(index + 1, moves_so_far)

    dfs(0, 0)
    assert best is not None  # 至少存在“全部跳过”的叶子

    # 2) 根据最优选择重建搬页清单与目的地
    selected_vm_ids = {vm_id for vm_id, _, _ in best["chosen"]}
    selected_spans: List[Tuple[int, ...]] = []
    for vm_id, start, size in best["chosen"]:
        selected_spans.append(tuple(range(start, start + size)))
    union = {p for span in selected_spans for p in span}

    evicted: List[Tuple[int, str]] = []
    for span in selected_spans:
        for p in span:
            page = pages[p]
            if page.owner is not None and page.movable:
                evicted.append((p, page.owner))
    evicted.sort()

    # 目的地：所有获选区间之外的空闲页，按 pfn 升序取用
    outside_free = sorted(
        p
        for p, page in pages.items()
        if page.owner is None and not page.reserved and p not in union
    )
    if len(outside_free) < len(evicted):
        # 正常不会走到这里：没有空闲目的地意味着搬页无法落地。
        # 保守处理为“受预算约束无法满足”，由上层拒绝整个方案。
        raise RuntimeError("获选区间之外的空闲页不足以容纳搬页")
    moves = [
        Move(pfn=src, owner=owner, destination=outside_free[i])
        for i, (src, owner) in enumerate(evicted)
    ]

    satisfied_vm_ids = selected_vm_ids
    unsatisfied: List[Tuple[str, str]] = []
    for req in requests:
        if req.vm_id in satisfied_vm_ids:
            continue
        if req.vm_id in no_candidate:
            unsatisfied.append((req.vm_id, REASON_NO_CANDIDATE))
        else:
            unsatisfied.append((req.vm_id, REASON_BUDGET))

    touch = sorted(union | {m.destination for m in moves} | {m.pfn for m in moves})
    return PlanResult(
        satisfied=list(best["chosen"]),
        moves=moves,
        unsatisfied=unsatisfied,
        total_moves=len(moves),
        touch_pfns=touch,
    )
