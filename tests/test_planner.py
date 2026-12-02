"""规划器纯逻辑单元测试：python -m unittest discover -s tests -v"""

import unittest

from app.planner import (
    MAX_REQUESTS_PER_BATCH,
    Move,
    PageRequest,
    PageState,
    REASON_BUDGET,
    REASON_NO_CANDIDATE,
    aligned_candidates,
    plan_batch,
)


def make_pages(spec):
    """spec: {pfn: (owner, movable, reserved)}，缺省为空闲可移动。"""
    pages = {}
    for pfn, item in spec.items():
        owner, movable, reserved = item
        pages[pfn] = PageState(
            pfn=pfn, owner=owner, movable=movable, reserved=reserved
        )
    return pages


def free_range(hi, lo=0):
    return {p: (None, True, False) for p in range(lo, hi)}


class AlignmentTest(unittest.TestCase):
    def test_size2_even_starts(self):
        pages = make_pages(free_range(8))
        starts = [s for s, _ in aligned_candidates(pages, 2)]
        self.assertEqual(starts, [0, 2, 4, 6])

    def test_size4_multiple_of_four(self):
        pages = make_pages(free_range(12))
        starts = [s for s, _ in aligned_candidates(pages, 4)]
        self.assertEqual(starts, [0, 4, 8])

    def test_hole_in_physical_map_skips_region(self):
        pages = make_pages({p: (None, True, False) for p in range(8) if p != 3})
        spans = dict(aligned_candidates(pages, 4))
        self.assertNotIn(0, spans)  # 0..3 缺页
        self.assertIn(4, spans)


class PlanBatchTest(unittest.TestCase):
    def test_all_free_mixed_sizes_no_moves(self):
        pages = make_pages(free_range(16))
        reqs = [
            PageRequest("vm-a", 2),
            PageRequest("vm-b", 4),
            PageRequest("vm-c", 2),
        ]
        result = plan_batch(pages, reqs, move_budget=0)
        self.assertEqual([v[0] for v in result.satisfied], ["vm-a", "vm-b", "vm-c"])
        self.assertEqual(result.satisfied[0][1:], (0, 2))
        self.assertEqual(result.satisfied[1][1:], (4, 4))
        self.assertEqual(result.satisfied[2][1:], (2, 2))
        self.assertEqual(result.total_moves, 0)
        self.assertEqual(result.unsatisfied, [])

    def test_fixed_page_blocks_region_but_other_region_works(self):
        spec = free_range(8)
        spec[1] = ("db", False, False)  # 固定页：区间 [0,2) 不可用
        pages = make_pages(spec)
        result = plan_batch(pages, [PageRequest("vm-a", 2)], move_budget=0)
        self.assertEqual(result.satisfied, [("vm-a", 2, 2)])
        self.assertEqual(result.total_moves, 0)

    def test_only_fixed_regions_means_no_candidate(self):
        spec = free_range(4)
        spec[1] = ("db", False, False)
        spec[3] = ("db", False, False)
        pages = make_pages(spec)
        result = plan_batch(pages, [PageRequest("vm-a", 2)], move_budget=5)
        self.assertEqual(result.satisfied, [])
        self.assertEqual(result.unsatisfied, [("vm-a", REASON_NO_CANDIDATE)])

    def test_movable_page_is_evicted_within_budget(self):
        # 10 个物理页、4 个 2 页申请。pfn2 与 pfn9 为可移动占用，
        # 完全空闲的对齐区间只剩 3 个，想满足 4 个申请就必须搬 1 页；
        # 获选区间之外仍有空闲页可作为目的地。
        spec = free_range(10)
        spec[2] = ("app-x", True, False)
        spec[9] = ("app-y", True, False)
        pages = make_pages(spec)
        reqs = [PageRequest(f"vm-{i}", 2) for i in range(4)]
        result = plan_batch(pages, reqs, move_budget=1)
        self.assertEqual(len(result.satisfied), 4)
        self.assertEqual(result.total_moves, 1)
        union = {
            p for _, start, size in result.satisfied for p in range(start, start + size)
        }
        self.assertEqual(len(result.moves), 1)
        move = result.moves[0]
        self.assertIn(move.owner, ("app-x", "app-y"))
        self.assertNotIn(move.destination, union)
        self.assertIn(move.pfn, union)  # 源页位于某个获选区间内，所以才必须搬走

    def test_budget_zero_prefers_free_region_over_eviction(self):
        spec = free_range(8)
        spec[0] = ("app-x", True, False)
        pages = make_pages(spec)
        result = plan_batch(pages, [PageRequest("vm-a", 2)], move_budget=0)
        self.assertEqual(result.satisfied, [("vm-a", 2, 2)])
        self.assertEqual(result.total_moves, 0)

    def test_budget_constraint_drops_lower_priority_count_first(self):
        # 8 页，两个 2 页申请 + 一个 4 页申请；预算只够 1 次搬页 -> 最多满足 2 个
        spec = free_range(8)
        spec[0] = ("app-x", True, False)
        spec[2] = ("app-y", True, False)
        pages = make_pages(spec)
        reqs = [
            PageRequest("vm-a", 2),
            PageRequest("vm-b", 4),
            PageRequest("vm-c", 2),
        ]
        result = plan_batch(pages, reqs, move_budget=1)
        self.assertEqual(len(result.satisfied), 2)
        self.assertLessEqual(result.total_moves, 1)
        rejected = dict(result.unsatisfied)
        self.assertIn(REASON_BUDGET, rejected.values())

    def test_tie_break_fewer_moves(self):
        # 同样满足 1 个申请：起点 0 需搬 1 页，起点 2 全空闲 -> 选起点 2
        spec = free_range(8)
        spec[0] = ("app-x", True, False)
        pages = make_pages(spec)
        result = plan_batch(pages, [PageRequest("vm-a", 2)], move_budget=3)
        self.assertEqual(result.satisfied, [("vm-a", 2, 2)])
        self.assertEqual(result.total_moves, 0)

    def test_destination_must_be_outside_all_selected_regions(self):
        # 8 页：两个 2 页 + 一个 4 页申请。若贪心选 [0,2)+[2,6) 会把页 0 搬到
        # 区间外；规划器必须保证任何搬页目的地都不在获选区间并集内。
        spec = free_range(8)
        spec[0] = ("app-x", True, False)
        pages = make_pages(spec)
        reqs = [PageRequest("vm-a", 2), PageRequest("vm-b", 4), PageRequest("vm-c", 2)]
        result = plan_batch(pages, reqs, move_budget=1)
        union = set()
        for _, start, size in result.satisfied:
            union.update(range(start, start + size))
        for move in result.moves:
            self.assertNotIn(move.destination, union)
        self.assertEqual(result.total_moves, len(result.moves))

    def test_eviction_without_outside_destination_degrades_to_feasible_combo(self):
        # 6 页占满两个对齐区间：若同时选中两个区间，区间外没有任何空闲页，
        # 搬页无处落地 -> 该组合必须被淘汰，规划器降级为可行的次优组合。
        spec = free_range(6)
        spec[0] = ("app-x", True, False)
        pages = make_pages(spec)
        reqs = [PageRequest("vm-a", 2), PageRequest("vm-b", 4)]
        result = plan_batch(pages, reqs, move_budget=1)
        union = {
            p for _, start, size in result.satisfied for p in range(start, start + size)
        }
        for move in result.moves:
            self.assertNotIn(move.destination, union)
        self.assertEqual(result.total_moves, len(result.moves))
        # 次优组合：放弃一个申请，无需搬页即可落地
        self.assertEqual(len(result.satisfied), 1)
        self.assertEqual(result.total_moves, 0)

    def test_reserved_page_blocks_region(self):
        spec = free_range(8)
        spec[0] = ("vm-old", True, True)  # 已预留
        pages = make_pages(spec)
        result = plan_batch(pages, [PageRequest("vm-a", 2)], move_budget=0)
        self.assertEqual(result.satisfied, [("vm-a", 2, 2)])

    def test_overlapping_requests_never_double_allocate(self):
        pages = make_pages(free_range(4))
        reqs = [PageRequest("vm-a", 2), PageRequest("vm-b", 2), PageRequest("vm-c", 2)]
        result = plan_batch(pages, reqs, move_budget=0)
        spans = [range(s, s + z) for _, s, z in result.satisfied]
        flat = [p for span in spans for p in span]
        self.assertEqual(len(flat), len(set(flat)))
        self.assertEqual(len(result.satisfied), 2)

    def test_batch_limit_enforced(self):
        with self.assertRaises(ValueError):
            plan_batch(
                make_pages(free_range(32)),
                [PageRequest(f"vm-{i}", 2) for i in range(MAX_REQUESTS_PER_BATCH + 1)],
                0,
            )

    def test_eviction_keeps_owner_on_destination(self):
        spec = free_range(8)
        spec[0] = ("app-x", True, False)
        pages = make_pages(spec)
        result = plan_batch(pages, [PageRequest("vm-a", 2)], move_budget=1)
        # 少搬页优先：选起点 2 时不搬页；构造必须搬页的场景见
        # test_movable_page_is_evicted_within_budget，这里单独验证预算 0 的免搬选择
        self.assertEqual(result.satisfied, [("vm-a", 2, 2)])
        self.assertEqual(result.moves, [])
        # 强制搬页场景下 owner 保留在目的地
        spec2 = free_range(10)
        spec2[2] = ("app-x", True, False)
        spec2[9] = ("app-y", True, False)
        pages2 = make_pages(spec2)
        reqs2 = [PageRequest(f"vm-{i}", 2) for i in range(4)]
        forced = plan_batch(pages2, reqs2, move_budget=1)
        self.assertEqual(forced.total_moves, 1)
        self.assertIn(forced.moves[0].owner, ("app-x", "app-y"))
        self.assertIn(forced.moves[0].destination, forced.touch_pfns)


if __name__ == "__main__":
    unittest.main()
