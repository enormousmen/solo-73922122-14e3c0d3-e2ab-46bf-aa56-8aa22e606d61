"""分配号 API 集成测试：搬页后按号归还、幂等重试、页号复用与确认冲突。

台账（12 页）设计：
* pfn0/1 固定页（db），pfn9 固定页（pin）：用来构造“必须搬走指定页”的试算；
* pfn2、pfn8 预置可移动占用（无分配号），pfn4 用于普通申请（带分配号）；
* 其余页空闲。
"""

import unittest

import httpx

from app.main import app


async def client():
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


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
    {"pfn": 9, "owner": "pin", "movable": False},
    {"pfn": 10},
    {"pfn": 11, "owner": "pin2", "movable": False},
    {"pfn": 12},
]


class AllocationFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.c = await client()
        r = await self.c.post("/admin/pages", json={"pages": PAGES})
        self.assertEqual(r.status_code, 200)

    async def asyncTearDown(self):
        await self.c.aclose()

    async def _allocate(self, owner, pfn, movable=True):
        r = await self.c.post(
            "/pages/allocate",
            json={"owner": owner, "pfn": pfn, "movable": movable},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def _state_by_pfn(self):
        state = (await self.c.get("/state")).json()
        return {p["pfn"]: p for p in state["pages"]}

    async def test_allocate_returns_id_and_query(self):
        body = await self._allocate("job-1", 4)
        self.assertIn("alloc_id", body)
        self.assertTrue(body["alloc_id"])
        alloc_id = body["alloc_id"]
        r = await self.c.get(f"/allocations/{alloc_id}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {"alloc_id": alloc_id, "owner": "job-1", "pfn": 4, "returned": False},
        )
        # 未知分配号 -> 404
        r = await self.c.get("/allocations/nope1234567")
        self.assertEqual(r.status_code, 404)

    async def test_free_by_id_follows_page_across_two_moves(self):
        # 在 pfn4 上普通申请，拿到分配号
        alloc_id = (await self._allocate("job-move", 4))["alloc_id"]

        # 第一次试算确认：区间 [4,8) 唯一可行（[0,4) 含固定页），
        # 分配页 4 被搬到区间外空闲页 pfn3
        plan = (
            await self.c.post(
                "/plans",
                json={"move_budget": 4, "requests": [{"vm_id": "vm-a", "size": 4}]},
            )
        ).json()
        self.assertEqual(plan["satisfied"], [{"vm_id": "vm-a", "start_pfn": 4, "size": 4}])
        self.assertEqual(plan["moves"][0]["pfn"], 4)
        first_dst = plan["moves"][0]["destination"]
        await self.c.post(f"/plans/{plan['plan_id']}/confirm")

        by_pfn = await self._state_by_pfn()
        self.assertEqual(by_pfn[first_dst]["owner"], "job-move")
        self.assertEqual(by_pfn[first_dst]["alloc_id"], alloc_id)
        self.assertIsNone(by_pfn[4]["alloc_id"])
        self.assertEqual(
            (await self.c.get(f"/allocations/{alloc_id}")).json()["pfn"], first_dst
        )

        # 第二次试算确认：分配页在 pfn3 上再被搬走一次。
        # 其余 2 页区间全部不可行：[0,2) 固定页、[4,8) 已预留、[8,10) 含固定页
        # pfn9、[10,12) 含固定页 pfn11；唯一可行区间 [2,4) 需搬走 pfn2 与 pfn3，
        # 区间外空闲页 pfn10/pfn12 按升序落地：app-x→10、本分配页 3→12
        plan2 = (
            await self.c.post(
                "/plans",
                json={"move_budget": 4, "requests": [{"vm_id": "vm-b", "size": 2}]},
            )
        ).json()
        self.assertEqual(
            plan2["satisfied"], [{"vm_id": "vm-b", "start_pfn": 2, "size": 2}]
        )
        move_pfns = {m["pfn"]: m["destination"] for m in plan2["moves"]}
        self.assertEqual(move_pfns.get(3), 12)
        second_dst = move_pfns[3]
        await self.c.post(f"/plans/{plan2['plan_id']}/confirm")

        by_pfn = await self._state_by_pfn()
        self.assertEqual(by_pfn[second_dst]["owner"], "job-move")
        self.assertEqual(by_pfn[second_dst]["alloc_id"], alloc_id)
        self.assertIsNone(by_pfn[first_dst]["alloc_id"])

        # 原页号 4 早已不是这笔分配：按原页号释放会失败（它现在是预留页）
        r = await self.c.post("/pages/free", json={"pfn": 4})
        self.assertEqual(r.status_code, 409)

        # 按号归还：释放的是当前占用页 second_dst，而不是原页号 4
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["status"], "freed")
        self.assertEqual(body["page"]["pfn"], second_dst)
        self.assertTrue(body["allocation"]["returned"])
        self.assertIsNone(body["allocation"]["pfn"])

        by_pfn = await self._state_by_pfn()
        self.assertIsNone(by_pfn[second_dst]["owner"])
        self.assertIsNone(by_pfn[second_dst]["alloc_id"])

    async def test_free_by_id_idempotent_and_pfn_reuse_safe(self):
        alloc_id = (await self._allocate("job-1", 6))["alloc_id"]

        # 第一次按号归还成功
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "freed")

        # 原页号 6 被重新分配给另一笔分配
        alloc2 = (await self._allocate("job-2", 6))["alloc_id"]
        self.assertNotEqual(alloc_id, alloc2)

        # 旧号重试仍成功，但绝不能动新占用
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "already_returned")
        by_pfn = await self._state_by_pfn()
        self.assertEqual(by_pfn[6]["owner"], "job-2")
        self.assertEqual(by_pfn[6]["alloc_id"], alloc2)

        # 未知分配号 -> 404
        r = await self.c.post(
            "/pages/free_by_id", json={"alloc_id": "deadbeef0000"}
        )
        self.assertEqual(r.status_code, 404)

        # 新号正常归还页 6
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc2})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["page"]["pfn"], 6)

    async def test_free_by_pfn_marks_allocation_returned(self):
        alloc_id = (await self._allocate("job-1", 7))["alloc_id"]
        # 原端点按页号释放继续可用
        r = await self.c.post("/pages/free", json={"pfn": 7})
        self.assertEqual(r.status_code, 200)

        # 经按页号释放后，这笔分配也算已归还：同号再还 -> already_returned
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "already_returned")

        # 页号被重新分配后，旧号重试仍不能动新占用
        alloc2 = (await self._allocate("job-2", 7))["alloc_id"]
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.status_code, 200)
        by_pfn = await self._state_by_pfn()
        self.assertEqual(by_pfn[7]["alloc_id"], alloc2)

    async def test_confirm_rejects_when_allocation_replaced_same_owner_same_pfn(self):
        alloc_id = (await self._allocate("job-1", 4))["alloc_id"]
        plan = (
            await self.c.post(
                "/plans",
                json={"move_budget": 4, "requests": [{"vm_id": "vm-a", "size": 4}]},
            )
        ).json()
        plan_id = plan["plan_id"]
        self.assertTrue(any(m["pfn"] == 4 for m in plan["moves"]))

        # 试算后把页 4 释放，再由【同一页主】重新申请：页号、owner 都相同，
        # 但背后已是另一笔分配（alloc_id 不同）
        await self.c.post("/pages/free", json={"pfn": 4})
        new_alloc = (await self._allocate("job-1", 4))["alloc_id"]
        self.assertNotEqual(alloc_id, new_alloc)

        r = await self.c.post(f"/plans/{plan_id}/confirm")
        self.assertEqual(r.status_code, 409)
        detail = r.json()["detail"]
        self.assertIn("整批退回", detail["message"])
        conflict_pfns = {c["pfn"] for c in detail["conflicts"]}
        self.assertIn(4, conflict_pfns)
        conflict4 = next(c for c in detail["conflicts"] if c["pfn"] == 4)
        self.assertEqual(conflict4["snapshot_at_plan"]["owner"], "job-1")
        self.assertEqual(conflict4["current"]["owner"], "job-1")
        self.assertEqual(
            conflict4["snapshot_at_plan"]["alloc_id"], alloc_id
        )
        self.assertEqual(conflict4["current"]["alloc_id"], new_alloc)
        self.assertEqual(
            (await self.c.get(f"/plans/{plan_id}")).json()["status"], "rejected"
        )

        # 重新试算后确认可以成功
        plan2 = (
            await self.c.post(
                "/plans",
                json={"move_budget": 4, "requests": [{"vm_id": "vm-a", "size": 4}]},
            )
        ).json()
        r = await self.c.post(f"/plans/{plan2['plan_id']}/confirm")
        self.assertEqual(r.status_code, 200)

        # 新分配号跟随搬页到目的地，旧号已失效为“已归还”
        view = (await self.c.get(f"/allocations/{new_alloc}")).json()
        self.assertFalse(view["returned"])
        dst = next(m["destination"] for m in plan2["moves"] if m["pfn"] == 4)
        self.assertEqual(view["pfn"], dst)
        old = (await self.c.post(
            "/pages/free_by_id", json={"alloc_id": alloc_id}
        )).json()
        self.assertEqual(old["status"], "already_returned")

    async def test_reset_invalidates_old_allocations(self):
        alloc_id = (await self._allocate("job-1", 5))["alloc_id"]
        r = await self.c.post("/admin/pages", json={"pages": PAGES})
        self.assertEqual(r.status_code, 200)

        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.status_code, 404)
        r = await self.c.get(f"/allocations/{alloc_id}")
        self.assertEqual(r.status_code, 404)
        state = (await self.c.get("/state")).json()
        self.assertEqual(state["allocations"], [])

    async def test_free_by_id_after_move_then_destination_reallocated(self):
        # 综合场景：搬页 -> 按号归还目的地 -> 目的地被新分配复用 -> 旧号幂等不伤人
        alloc_id = (await self._allocate("job-1", 5))["alloc_id"]
        plan = (
            await self.c.post(
                "/plans",
                json={"move_budget": 4, "requests": [{"vm_id": "vm-a", "size": 4}]},
            )
        ).json()
        move = next(m for m in plan["moves"] if m["pfn"] == 5)
        dst = move["destination"]
        r = await self.c.post(f"/plans/{plan['plan_id']}/confirm")
        self.assertEqual(r.status_code, 200)

        # 源页 5 现在属于预留区间；按号归还命中的是目的地 dst
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["page"]["pfn"], dst)

        # dst 被新分配复用，旧号重试保持幂等且不触碰新占用
        alloc2 = (await self._allocate("job-2", dst))["alloc_id"]
        r = await self.c.post("/pages/free_by_id", json={"alloc_id": alloc_id})
        self.assertEqual(r.json()["status"], "already_returned")
        by_pfn = await self._state_by_pfn()
        self.assertEqual(by_pfn[dst]["alloc_id"], alloc2)


if __name__ == "__main__":
    unittest.main()
