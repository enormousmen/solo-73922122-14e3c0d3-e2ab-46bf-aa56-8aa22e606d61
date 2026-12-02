"""线程安全的内存存储：物理页台账、版本号、普通页分配号与试算计划生命周期。"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional

from .planner import Move, PageRequest, PageState, PlanResult, plan_batch

PLAN_PENDING = "pending"
PLAN_CONFIRMED = "confirmed"
PLAN_REJECTED = "rejected"          # 确认时发现页已变动
PLAN_CANCELLED = "cancelled"
PLAN_SUPERSEDED = "superseded"      # 被更新的试算计划顶替


class StoreError(Exception):
    """业务校验失败（API 层映射为 4xx）。"""


class NotFoundStoreError(StoreError):
    """引用了不存在或已失效的资源（API 层映射为 404）。"""


@dataclass
class Page:
    pfn: int
    owner: Optional[str] = None
    movable: bool = True
    reserved: bool = False
    # 占用该页的普通页分配号；空闲页、台账预置页、预留页均为 None
    alloc_id: Optional[str] = None

    def snapshot(self) -> dict:
        return {
            "pfn": self.pfn,
            "owner": self.owner,
            "movable": self.movable,
            "reserved": self.reserved,
            "alloc_id": self.alloc_id,
        }


@dataclass
class Allocation:
    """一笔普通页分配：分配号始终指向它当前占用的页（搬页后自动跟随）。"""

    alloc_id: str
    owner: str
    pfn: int                  # 当前占用的物理页；归还后置为 None
    returned: bool = False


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
        self._allocations: Dict[str, Allocation] = {}
        self._version: int = 0
        self._plans: Dict[str, PlanRecord] = {}
        self._pending_id: Optional[str] = None

    # ---------- 内部工具 ----------
    def _bump(self) -> None:
        self._version += 1

    def _get(self, pfn: int) -> Page:
        if pfn not in self._pages:
            raise StoreError(f"页 {pfn} 不存在")
        return self._pages[pfn]

    def _snapshot_touched(self, pfns: List[int]) -> Dict[int, dict]:
        return {p: self._get(p).snapshot() for p in pfns}

    def _allocation_view(self, alloc: Allocation) -> dict:
        return {
            "alloc_id": alloc.alloc_id,
            "owner": alloc.owner,
            "pfn": alloc.pfn,
            "returned": alloc.returned,
        }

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
                    alloc_id=None,
                )
                for p in pages
            }
            # 重置后旧分配号全部失效，旧计划全部失效
            self._allocations = {}
            for old in self._plans.values():
                if old.status == PLAN_PENDING:
                    old.status = PLAN_SUPERSEDED
            self._plans.clear()
            self._pending_id = None
            self._bump()
            return {"state_version": self._version, "pages": len(self._pages)}

    def state_view(self) -> dict:
        with self._lock:
            return {
                "state_version": self._version,
                "pages": [self._pages[p].snapshot() for p in sorted(self._pages)],
                "allocations": [
                    self._allocation_view(self._allocations[i])
                    for i in sorted(self._allocations)
                ],
                "pending_plan_id": self._pending_id,
            }

    # ---------- 普通页申请 / 释放（试算期间照常工作） ----------
    def allocate(self, owner: str, pfn: int, movable: bool = True) -> dict:
        """普通页申请：成功即返回分配号，之后可凭号归还。"""
        with self._lock:
            page = self._get(pfn)
            if page.reserved:
                raise StoreError(f"页 {pfn} 已被大页预留，不能普通申请")
            if page.owner is not None:
                raise StoreError(f"页 {pfn} 已被 {page.owner} 占用")
            alloc_id = uuid.uuid4().hex[:12]
            page.owner = owner
            page.movable = movable
            page.alloc_id = alloc_id
            self._allocations[alloc_id] = Allocation(
                alloc_id=alloc_id, owner=owner, pfn=pfn
            )
            self._bump()
            return page.snapshot()

    def free(self, pfn: int) -> dict:
        """按页号释放：若该页来自普通申请，对应分配号一并标记为已归还。"""
        with self._lock:
            page = self._get(pfn)
            if page.reserved:
                raise StoreError(f"页 {pfn} 是预留页，不能普通释放")
            if page.owner is None:
                raise StoreError(f"页 {pfn} 本来就是空闲页")
            alloc_id = page.alloc_id
            if alloc_id is not None:
                self._allocations[alloc_id].returned = True
                self._allocations[alloc_id].pfn = None
            page.owner = None
            page.alloc_id = None
            self._bump()
            return page.snapshot()

    def free_by_id(self, alloc_id: str) -> dict:
        """按分配号归还：释放该分配当前占用的页（即使中间搬过多次）。

        幂等：同号重复归还仍返回成功；若原页号已被重新分配，不会触碰新占用。
        """
        with self._lock:
            alloc = self._allocations.get(alloc_id)
            if alloc is None:
                raise NotFoundStoreError(
                    f"分配号 {alloc_id} 不存在或已随台账重置失效"
                )
            if alloc.returned:
                # 幂等重试：不改动任何页（含已被重新分配的新占用），不推进版本号
                return {
                    "status": "already_returned",
                    "allocation": self._allocation_view(alloc),
                    "page": None,
                }
            page = self._get(alloc.pfn)
            # 不变量：活动分配记录的 pfn 必然指向仍由它占用的页
            if page.alloc_id != alloc_id or page.owner != alloc.owner:
                raise StoreError(
                    f"分配号 {alloc_id} 与页 {alloc.pfn} 的当前占用不一致"
                )
            page.owner = None
            page.alloc_id = None
            alloc.returned = True
            alloc.pfn = None
            self._bump()
            return {
                "status": "freed",
                "allocation": self._allocation_view(alloc),
                "page": page.snapshot(),
            }

    def get_allocation(self, alloc_id: str) -> dict:
        with self._lock:
            alloc = self._allocations.get(alloc_id)
            if alloc is None:
                raise NotFoundStoreError(
                    f"分配号 {alloc_id} 不存在或已随台账重置失效"
                )
            return self._allocation_view(alloc)

    # ---------- 批量试算 ----------
    def create_plan(self, requests: List[dict], move_budget: int) -> dict:
        with self._lock:
            if not self._pages:
                raise StoreError("物理页台账为空，请先录入物理页")
            vm_ids = [r["vm_id"] for r in requests]
            if len(vm_ids) != len(set(vm_ids)):
                raise StoreError("同一批次中 vm_id 不能重复")

            planner_pages = {
                pfn: PageState(
                    pfn=p.pfn, owner=p.owner, movable=p.movable, reserved=p.reserved
                )
                for pfn, p in self._pages.items()
            }
            page_requests = [
                PageRequest(vm_id=r["vm_id"], size=r["size"]) for r in requests
            ]
            result = plan_batch(planner_pages, page_requests, move_budget)

            plan_id = uuid.uuid4().hex[:12]
            if self._pending_id and self._pending_id in self._plans:
                self._plans[self._pending_id].status = PLAN_SUPERSEDED
            record = PlanRecord(
                plan_id=plan_id,
                status=PLAN_PENDING,
                result=result,
                version=self._version,
                # 快照包含 alloc_id：页号/页主相同但换了一笔分配，也算页已变动
                page_snapshots=self._snapshot_touched(result.touch_pfns),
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

            # 冲突检测：计划依赖的任何一页属性（含 alloc_id）发生变化即整批退回。
            # 因此即使页号与页主相同，只要换成了另一笔分配，确认同样整批退回。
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
            # 1) 搬页：先落目的地（目的地保证在获选区间之外且空闲）。
            # 分配号跟随页一起搬到目的地，保证按号归还始终命中当前占用页。
            for move in result.moves:
                src = self._get(move.pfn)
                dst = self._get(move.destination)
                dst.owner = move.owner
                dst.movable = src.movable
                dst.reserved = False
                dst.alloc_id = src.alloc_id
                if src.alloc_id is not None:
                    self._allocations[src.alloc_id].pfn = move.destination
                src.owner = None
                src.alloc_id = None
            # 2) 预留：获选区间整体预留，归属对应虚拟机，预留页不可再搬
            for vm_id, start, size in result.satisfied:
                for pfn in range(start, start + size):
                    page = self._get(pfn)
                    page.owner = vm_id
                    page.reserved = True
                    page.movable = False
                    page.alloc_id = None

            record.status = PLAN_CONFIRMED
            self._pending_id = None
            self._bump()
            record.detail = {
                "message": "搬页与预留已一次完成",
                "state_version_after_commit": self._version,
            }
            return self._plan_view(record)
