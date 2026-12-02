"""存储层并发语义测试：试算计算在锁外进行，普通页操作与台账重置不被阻塞。"""

import threading
import time
import unittest

from app.store import (
    PLAN_PENDING,
    StalePlanError,
    StoreError,
    PageStore,
)

# 与规划器单测一致的 10 页台账：pfn2/pfn9 可移动占用，其余空闲。
# 4 个 2 页申请 + 预算 1 时必然产生 1 次搬页，目的地可提前预测。
PAGES = [
    {"pfn": p, "owner": None, "movable": True, "reserved": False}
    for p in range(10)
]
for pfn, owner in ((2, "app-x"), (9, "app-y")):
    PAGES[pfn] = {"pfn": pfn, "owner": owner, "movable": True, "reserved": False}

REQS = [{"vm_id": f"vm-{i}", "size": 2} for i in range(4)]


class PlanInterleaveStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = PageStore()
        self.store.reset_pages(PAGES)

    def test_allocate_and_free_not_blocked_during_plan_compute(self):
        # 先快速试算一次，拿到规划器确定性选出的搬页落点
        probe = self.store.create_plan(REQS, move_budget=1)
        self.assertEqual(probe["total_moves"], 1)
        move_destination = probe["moves"][0]["destination"]
        self.assertNotIn(move_destination, [m["pfn"] for m in probe["moves"]])

        done = {}

        def slow_plan():
            # 计算阶段 300ms，全程不应持有锁
            done["plan"] = self.store.create_plan(
                REQS, move_budget=1, compute_delay_ms=300
            )

        t = threading.Thread(target=slow_plan)
        start = time.monotonic()
        t.start()
        # 等待试算进入锁外计算阶段
        time.sleep(0.08)

        # 普通页申请命中搬页落点，必须立即成功，不能等试算结束
        t0 = time.monotonic()
        self.store.allocate("intruder", move_destination)
        blocked_ms = (time.monotonic() - t0) * 1000
        self.assertLess(blocked_ms, 100, f"普通申请被试算阻塞 {blocked_ms:.0f}ms")

        # 普通页释放同样立即成功
        t0 = time.monotonic()
        self.store.free(move_destination)
        blocked_ms = (time.monotonic() - t0) * 1000
        self.assertLess(blocked_ms, 100)

        t.join()
        elapsed_ms = (time.monotonic() - start) * 1000
        self.assertGreaterEqual(elapsed_ms, 250)  # 试算确实睡了 300ms

        # 试算按开始时读到的台账返回：落点仍是开始时空闲的那一页
        plan = done["plan"]
        self.assertEqual(plan["status"], PLAN_PENDING)
        self.assertEqual(plan["moves"][0]["destination"], move_destination)
        self.assertEqual(plan["total_moves"], 1)

    def test_plan_reflects_snapshot_but_confirm_rejects_changed_destination(self):
        probe = self.store.create_plan(REQS, move_budget=1)
        destination = probe["moves"][0]["destination"]

        done = {}

        def slow_plan():
            done["plan"] = self.store.create_plan(
                REQS, move_budget=1, compute_delay_ms=300
            )

        t = threading.Thread(target=slow_plan)
        t.start()
        time.sleep(0.08)
        # 试算进行中，普通任务抢占搬页落点
        self.store.allocate("intruder", destination)
        t.join()

        plan = done["plan"]
        # 返回的是开始计算时读到的快照：清单里的落点仍是被抢占的那页
        self.assertEqual(plan["moves"][0]["destination"], destination)

        # 确认时逐页比对发现落点已变动 -> 整批退回，不能搬页或预留
        view = self.store.confirm_plan(plan["plan_id"])
        self.assertEqual(view["status"], "rejected")
        conflict_pfns = {c["pfn"] for c in view["detail"]["conflicts"]}
        self.assertIn(destination, conflict_pfns)

        # 台账未被确认动作修改：侵入页仍归 intruder，且没有任何预留
        state = self.store.state_view()
        by_pfn = {p["pfn"]: p for p in state["pages"]}
        self.assertEqual(by_pfn[destination]["owner"], "intruder")
        self.assertFalse(any(p["reserved"] for p in state["pages"]))

    def test_unrelated_page_change_does_not_block_confirm(self):
        # 用更大的 16 页台账：4 个 2 页申请只会占用其中 8 页，存在真正的无关页
        pages = [
            {"pfn": p, "owner": None, "movable": True, "reserved": False}
            for p in range(16)
        ]
        pages[2] = {"pfn": 2, "owner": "app-x", "movable": True, "reserved": False}
        pages[15] = {"pfn": 15, "owner": "app-z", "movable": True, "reserved": False}
        self.store.reset_pages(pages)
        reqs = [{"vm_id": f"vm-{i}", "size": 2} for i in range(4)]
        plan = self.store.create_plan(reqs, move_budget=1)
        touched = set()
        for item in plan["satisfied"]:
            touched.update(
                range(item["start_pfn"], item["start_pfn"] + item["size"])
            )
        for m in plan["moves"]:
            touched.add(m["pfn"])
            touched.add(m["destination"])
        self.assertLess(len(touched), 16)  # 前置条件：确实存在无关页

        state_before = self.store.state_view()
        unrelated = next(
            p["pfn"]
            for p in state_before["pages"]
            if p["pfn"] not in touched and p["owner"] is None
        )
        self.store.allocate("background-job", unrelated)
        self.store.free(unrelated)  # 即使改回去，版本号也已推进两次

        view = self.store.confirm_plan(plan["plan_id"])
        self.assertEqual(view["status"], "confirmed")
        # 无关页保持空闲
        state = self.store.state_view()
        by_pfn = {p["pfn"]: p for p in state["pages"]}
        self.assertIsNone(by_pfn[unrelated]["owner"])

    def test_reset_during_compute_rejects_publish_and_leaves_no_pending_plan(self):
        done = {}

        def slow_plan():
            try:
                done["plan"] = self.store.create_plan(
                    REQS, move_budget=1, compute_delay_ms=300
                )
            except StalePlanError as exc:
                done["error"] = exc

        t = threading.Thread(target=slow_plan)
        t.start()
        time.sleep(0.08)
        # 试算取数后、发布前重置为全新台账
        new_pages = [
            {"pfn": p, "owner": None, "movable": True, "reserved": False}
            for p in range(4)
        ]
        self.store.reset_pages(new_pages)
        t.join()

        self.assertIsInstance(done.get("error"), StalePlanError)
        # 新台账上没有任何待确认计划
        self.assertIsNone(self.store.state_view()["pending_plan_id"])
        self.assertEqual(self.store.list_plans(), [])

    def test_reset_after_publish_is_seen_on_confirm_via_rejection(self):
        # 已发布的 pending 计划在重置后被清空，确认时按“计划不存在”处理，
        # 同样不会在新台账上执行搬页/预留。
        plan = self.store.create_plan(REQS, move_budget=1)
        self.store.reset_pages(
            [
                {"pfn": p, "owner": None, "movable": True, "reserved": False}
                for p in range(6)
            ]
        )
        with self.assertRaises(StoreError):
            self.store.confirm_plan(plan["plan_id"])
        self.assertFalse(
            any(p["reserved"] for p in self.store.state_view()["pages"])
        )


if __name__ == "__main__":
    unittest.main()
