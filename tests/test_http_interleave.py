"""真实 HTTP 服务器上的交错测试：uvicorn 跑在后台线程，同步 httpx 发请求。

ASGI 单测是串行事件循环，无法暴露“计算持锁阻塞其他请求”的问题；
这里起真实 socket 服务，用两个线程并发打 /plans 与 /pages/allocate。
"""

import socket
import threading
import time
import unittest

import httpx
import uvicorn

from app.main import app

PAGES = [
    {"pfn": p, "owner": None, "movable": True, "reserved": False}
    for p in range(10)
]
PAGES[2] = {"pfn": 2, "owner": "app-x", "movable": True, "reserved": False}
PAGES[9] = {"pfn": 9, "owner": "app-y", "movable": True, "reserved": False}
REQS = [{"vm_id": f"vm-{i}", "size": 2} for i in range(4)]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HttpInterleaveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.config = uvicorn.Config(
            app, host="127.0.0.1", port=cls.port, log_level="warning"
        )
        cls.server = uvicorn.Server(cls.config)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", cls.port), 0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("uvicorn 未在 10s 内就绪")
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=10)

    def setUp(self):
        self.c = httpx.Client(base_url=self.base, timeout=10)
        r = self.c.post("/admin/pages", json={"pages": PAGES})
        self.assertEqual(r.status_code, 200)

    def tearDown(self):
        self.c.close()

    def test_allocate_during_plan_compute_is_not_blocked(self):
        # 先取一次瞬时试算，预测搬页落点
        probe = self.c.post(
            "/plans", json={"move_budget": 1, "requests": REQS}
        ).json()
        destination = probe["moves"][0]["destination"]

        holder = {}

        def slow_plan():
            holder["resp"] = self.c.post(
                "/plans",
                json={
                    "move_budget": 1,
                    "requests": REQS,
                    "compute_delay_ms": 400,
                },
            )

        t = threading.Thread(target=slow_plan)
        t.start()
        time.sleep(0.1)  # 确保试算已进入锁外计算

        t0 = time.monotonic()
        r = self.c.post(
            "/pages/allocate",
            json={"owner": "intruder", "pfn": destination},
        )
        blocked_ms = (time.monotonic() - t0) * 1000
        self.assertEqual(r.status_code, 200)
        self.assertLess(
            blocked_ms, 150, f"普通申请被试算阻塞了 {blocked_ms:.0f}ms"
        )
        t.join()

        resp = holder["resp"]
        self.assertEqual(resp.status_code, 200)
        plan = resp.json()
        # 试算结果来自开始时的快照：落点仍是被 intruder 抢占的那页
        self.assertEqual(plan["moves"][0]["destination"], destination)

        # 确认 -> 409 整批退回，冲突明细指向被抢占的落点
        r = self.c.post(f"/plans/{plan['plan_id']}/confirm")
        self.assertEqual(r.status_code, 409)
        conflicts = {c["pfn"] for c in r.json()["detail"]["conflicts"]}
        self.assertIn(destination, conflicts)
        self.assertEqual(
            self.c.get(f"/plans/{plan['plan_id']}").json()["status"], "rejected"
        )

    def test_reset_during_compute_returns_409_and_no_pending_plan(self):
        holder = {}

        def slow_plan():
            holder["resp"] = self.c.post(
                "/plans",
                json={
                    "move_budget": 1,
                    "requests": REQS,
                    "compute_delay_ms": 400,
                },
            )

        t = threading.Thread(target=slow_plan)
        t.start()
        time.sleep(0.1)
        r = self.c.post(
            "/admin/pages",
            json={
                "pages": [
                    {"pfn": p} for p in range(4)
                ]
            },
        )
        self.assertEqual(r.status_code, 200)
        t.join()

        resp = holder["resp"]
        self.assertEqual(resp.status_code, 409)
        self.assertIn("重新发起", resp.json()["detail"])
        # 新台账上没有遗留待确认计划
        state = self.c.get("/state").json()
        self.assertIsNone(state["pending_plan_id"])
        self.assertEqual(self.c.get("/plans").json()["plans"], [])


if __name__ == "__main__":
    unittest.main()
