"""API 集成测试：通过 httpx AsyncClient + ASGITransport 驱动完整 HTTP 语义。"""

import unittest

import httpx

from app.main import app


async def client():
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


# 12 页混合台账：含固定页、可移动占用页、空闲页
PAGES = [
    {"pfn": 0, "owner": "db", "movable": False},
    {"pfn": 1, "owner": "db", "movable": False},
    {"pfn": 2, "owner": "app-x", "movable": True},
    {"pfn": 3},
    {"pfn": 4},
    {"pfn": 5},
    {"pfn": 6},
    {"pfn": 7},
    {"pfn": 8, "owner": "app-y", "movable": True},
    {"pfn": 9, "owner": "app-y", "movable": True},
    {"pfn": 10},
    {"pfn": 11},
]


class ApiFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.c = await client()
        r = await self.c.post("/admin/pages", json={"pages": PAGES})
        self.assertEqual(r.status_code, 200)
        self.base_version = r.json()["state_version"]

    async def asyncTearDown(self):
        await self.c.aclose()

    async def test_health_and_state(self):
        r = await self.c.get("/health")
        self.assertEqual(r.json()["status"], "ok")
        state = (await self.c.get("/state")).json()
        self.assertEqual(len(state["pages"]), 12)
        self.assertEqual(state["state_version"], self.base_version)

    async def test_validation_errors(self):
        # size 非法
        r = await self.c.post(
            "/plans",
            json={"move_budget": 0, "requests": [{"vm_id": "v1", "size": 3}]},
        )
        self.assertEqual(r.status_code, 422)
        # 超过 6 台
        r = await self.c.post(
            "/plans",
            json={
                "move_budget": 0,
                "requests": [{"vm_id": f"v{i}", "size": 2} for i in range(7)],
            },
        )
        self.assertEqual(r.status_code, 422)
        # 重复 vm_id
        r = await self.c.post(
            "/plans",
            json={
                "move_budget": 0,
                "requests": [{"vm_id": "v", "size": 2}, {"vm_id": "v", "size": 2}],
            },
        )
        self.assertEqual(r.status_code, 422)

    async def test_normal_allocate_and_free_during_pending_plan(self):
        plan = (
            await self.c.post(
                "/plans",
                json={"move_budget": 1, "requests": [{"vm_id": "vm-a", "size": 4}]},
            )
        ).json()
        self.assertEqual(plan["status"], "pending")
        # 试算期间普通页申请/释放照常
        r = await self.c.post(
            "/pages/allocate", json={"owner": "job-1", "pfn": 10}
        )
        self.assertEqual(r.status_code, 200)
        r = await self.c.post("/pages/free", json={"pfn": 10})
        self.assertEqual(r.status_code, 200)
        # 占用冲突
        r = await self.c.post(
            "/pages/allocate", json={"owner": "job-2", "pfn": 0}
        )
        self.assertEqual(r.status_code, 409)

    async def test_plan_confirm_conflict_then_replan_and_commit(self):
        plan = (
            await self.c.post(
                "/plans",
                json={
                    "move_budget": 2,
                    "requests": [
                        {"vm_id": "vm-a", "size": 4},
                        {"vm_id": "vm-b", "size": 2},
                    ],
                },
            )
        ).json()
        plan_id = plan["plan_id"]
        self.assertGreaterEqual(len(plan["satisfied"]), 1)

        # 在确认前改动计划依赖的页（普通申请照常生效）
        touched = set()
        for item in plan["satisfied"]:
            touched.update(
                range(item["start_pfn"], item["start_pfn"] + item["size"])
            )
        for m in plan["moves"]:
            touched.add(m["destination"])
        target = sorted(touched)[0]
        r = await self.c.post(
            "/pages/allocate", json={"owner": "intruder", "pfn": target}
        )
        self.assertEqual(r.status_code, 200)

        # 确认应整批退回 409
        r = await self.c.post(f"/plans/{plan_id}/confirm")
        self.assertEqual(r.status_code, 409)
        body = r.json()["detail"]
        self.assertIn("整批退回", body["message"])
        self.assertTrue(body["conflicts"])
        # 计划状态落库为 rejected
        self.assertEqual(
            (await self.c.get(f"/plans/{plan_id}")).json()["status"], "rejected"
        )

        # 释放侵入页后重新试算
        await self.c.post("/pages/free", json={"pfn": target})
        plan2 = (
            await self.c.post(
                "/plans",
                json={
                    "move_budget": 2,
                    "requests": [
                        {"vm_id": "vm-a", "size": 4},
                        {"vm_id": "vm-b", "size": 2},
                    ],
                },
            )
        ).json()
        self.assertEqual(plan2["status"], "pending")

        before = (await self.c.get("/state")).json()
        r = await self.c.post(f"/plans/{plan2['plan_id']}/confirm")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "confirmed")
        after = (await self.c.get("/state")).json()
        self.assertGreater(after["state_version"], before["state_version"])

        # 校验预留结果：获选区间全部 reserved=True 且归属对应虚拟机
        by_pfn = {p["pfn"]: p for p in after["pages"]}
        for item in plan2["satisfied"]:
            for pfn in range(item["start_pfn"], item["start_pfn"] + item["size"]):
                self.assertTrue(by_pfn[pfn]["reserved"])
                self.assertEqual(by_pfn[pfn]["owner"], item["vm_id"])
                self.assertFalse(by_pfn[pfn]["movable"])
        # 搬页目的地保留原主
        for m in plan2["moves"]:
            self.assertEqual(by_pfn[m["destination"]]["owner"], m["owner"])
            self.assertFalse(by_pfn[m["destination"]]["reserved"])

        # 已确认计划不能重复确认；预留页不能普通申请
        r = await self.c.post(f"/plans/{plan2['plan_id']}/confirm")
        self.assertEqual(r.status_code, 409)
        reserved_pfn = plan2["satisfied"][0]["start_pfn"]
        r = await self.c.post(
            "/pages/allocate", json={"owner": "x", "pfn": reserved_pfn}
        )
        self.assertEqual(r.status_code, 409)

    async def test_cancel_plan(self):
        plan = (
            await self.c.post(
                "/plans",
                json={"move_budget": 0, "requests": [{"vm_id": "v", "size": 2}]},
            )
        ).json()
        r = await self.c.post(f"/plans/{plan['plan_id']}/cancel")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "cancelled")
        r = await self.c.post(f"/plans/{plan['plan_id']}/cancel")
        self.assertEqual(r.status_code, 409)

    async def test_superseded_when_new_plan_created(self):
        p1 = (
            await self.c.post(
                "/plans",
                json={"move_budget": 0, "requests": [{"vm_id": "v", "size": 2}]},
            )
        ).json()
        await self.c.post(
            "/plans",
            json={"move_budget": 0, "requests": [{"vm_id": "w", "size": 2}]},
        )
        self.assertEqual(
            (await self.c.get(f"/plans/{p1['plan_id']}")).json()["status"],
            "superseded",
        )

    async def test_fixed_page_never_selected_in_region(self):
        # pfn0/1 固定，任何含它们的 2 页区间（起点 0）都不可选
        plan = (
            await self.c.post(
                "/plans",
                json={"move_budget": 0, "requests": [{"vm_id": "v", "size": 2}]},
            )
        ).json()
        start = plan["satisfied"][0]["start_pfn"]
        self.assertNotEqual(start, 0)
        self.assertEqual(plan["total_moves"], 0)


if __name__ == "__main__":
    unittest.main()
