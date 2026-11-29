"""二分定位核心逻辑。

模型
----
开发者给出本地仓库里两个提交：

* ``good_sha`` —— 先前通过（无回归）的提交；
* ``bad_sha``  —— 后来复现回归的提交。

沿第一父链 ``good..bad`` 找**首个坏提交**。链上位置 ``0`` 是 good,
位置 ``N`` 是 bad。假设回归单调：首个坏提交之前全部通过、自它起全部复现。

调度规则
--------
* CI 最多同时测 ``max_concurrent``（默认 2）项；一次 claim 可领满全部空位。
* 只派"能缩小范围"的未测提交：选点时把在测项算作已固定的切分点，
  假定每项都能判定成败，使**最坏情况下剩余候选最少**；对最坏情况没有
  改善的点不派（不浪费 CI)。
* 构建失败（``build_failed``）的提交不再派测，但仍可能是首个坏提交，
  会一直留在候选清单里。
* 发现矛盾证据（较早的提交复现回归、较晚的却通过）时，即使回报晚到，
  也列出这对提交并停止派测。
* 证据无矛盾时，等在测项全部回报、且没有未测项可再缩小范围，
  才收敛并给出最终候选清单。
"""

from __future__ import annotations

import threading
import time
import uuid
from bisect import bisect_right
from dataclasses import dataclass, field
from enum import Enum

DEFAULT_MAX_CONCURRENT = 2


class Result(str, Enum):
    PASS = "pass"  # 通过：该提交无回归
    FAIL = "fail"  # 复现回归：该提交有回归
    BUILD_FAILED = "build_failed"  # 构建失败：无法判定，不再派测，但仍是候选


class Status(str, Enum):
    RUNNING = "running"  # 定位中
    CONVERGED = "converged"  # 证据一致且无法再缩小：给出最终候选清单
    CONTRADICTED = "contradicted"  # 证据矛盾：给出矛盾提交对，停止派测


class UnknownCommit(KeyError):
    """提交不在本会话的第一父链上。"""


class TaskNotDispatched(RuntimeError):
    """回报的提交并未被派测。"""


class ReportConflict(RuntimeError):
    """同一提交已有不同结论的回报。"""


@dataclass
class Task:
    position: int
    sha: str
    worker_id: str | None = None
    claimed_at: float = field(default_factory=time.time)


@dataclass
class Contradiction:
    """一对矛盾证据：较早的提交复现回归，较晚的提交却通过。"""

    fail_position: int  # 较早、复现回归
    pass_position: int  # 较晚、却通过
    fail_sha: str
    pass_sha: str


# ---------------------------------------------------------------------------
# 选点：在固定点（区间端点 + 在测项）之间插入至多 k 个新测点，
# 使最坏情况下剩余候选数（= 最大间隔）最小。
# ---------------------------------------------------------------------------


def _max_gap(boundaries: list[int]) -> int:
    return max(r - l for l, r in zip(boundaries, boundaries[1:]))


def _min_points_for_gap(l: int, r: int, allowed: list[int], limit: int) -> int | None:
    """在 (l, r) 内从 allowed 选最少的点，使相邻点距都不超过 limit。

    贪心：每次取不超过 cur+limit 的最右可用点。无可行点返回 None。
    """
    if r - l <= limit:
        return 0
    count = 0
    cur = l
    while r - cur > limit:
        i = bisect_right(allowed, cur + limit)
        if i == 0 or allowed[i - 1] <= cur:
            return None
        cur = allowed[i - 1]
        count += 1
    return count


def _placement_for_gap(l: int, r: int, allowed: list[int], limit: int) -> list[int]:
    """与 _min_points_for_gap 同贪心，返回具体选点。"""
    points: list[int] = []
    cur = l
    while r - cur > limit:
        i = bisect_right(allowed, cur + limit)
        points.append(allowed[i - 1])
        cur = points[-1]
    return points


def optimal_points(boundaries: list[int], allowed: list[int], k: int) -> list[int]:
    """从 allowed 中选至多 k 个点加入 boundaries（有序、含两端），
    使最大间隔最小；返回达到该最优值所需的最小点集。

    用二分搜出最小可行最大间隔 D，再按 D 贪心落点。若无法改善当前
    最坏情况（D 不小于现有最大间隔），返回空 —— 这些点不值得派测。
    """
    if k <= 0 or not allowed:
        return []
    boundaries = sorted(boundaries)
    gaps = list(zip(boundaries, boundaries[1:]))

    def feasible(limit: int) -> bool:
        total = 0
        for l, r in gaps:
            n = _min_points_for_gap(l, r, allowed, limit)
            if n is None:
                return False
            total += n
            if total > k:
                return False
        return True

    lo, hi = 1, _max_gap(boundaries)
    while lo < hi:
        mid = (lo + hi) // 2
        if feasible(mid):
            hi = mid
        else:
            lo = mid + 1
    if lo >= _max_gap(boundaries):
        return []  # 任何新点都无法缩小最坏情况
    points: list[int] = []
    for l, r in gaps:
        points.extend(_placement_for_gap(l, r, allowed, lo))
    return sorted(points)


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------


@dataclass
class Session:
    id: str
    repo_path: str
    good_sha: str
    bad_sha: str
    chain: list[str]  # 第一父链：index 0 = good，最后一个 = bad
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    results: dict[int, Result] = field(default_factory=dict)
    in_flight: dict[int, Task] = field(default_factory=dict)
    status: Status = Status.RUNNING
    contradiction: Contradiction | None = None
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        self.pos_of = {sha: i for i, sha in enumerate(self.chain)}

    # ----- 证据边界 -----

    @property
    def last_good(self) -> int:
        """已知通过的最晚位置（0 号 good 提交恒为通过）。"""
        passes = [p for p, r in self.results.items() if r == Result.PASS]
        return max([0, *passes])

    @property
    def first_bad(self) -> int:
        """已知复现回归的最早位置（末位 bad 提交恒为复现）。"""
        fails = [p for p, r in self.results.items() if r == Result.FAIL]
        return min([len(self.chain) - 1, *fails])

    def candidate_positions(self) -> list[int]:
        """当前可能是首个坏提交的位置集合 (last_good, first_bad]。"""
        return list(range(self.last_good + 1, self.first_bad + 1))

    # ----- 派测 -----

    def plan(self, slots: int) -> list[int]:
        """在当前证据下，为 slots 个空位选出最值得派测的位置。"""
        if self.status != Status.RUNNING or slots <= 0:
            return []
        g, b = self.last_good, self.first_bad
        if b - g <= 1:
            return []  # 只剩一个候选，无可派测
        # 在测项算作固定切分点（假定各项都能判定成败）
        fixed = sorted(p for p in self.in_flight if g < p < b)
        settled = set(self.results) | set(self.in_flight)
        allowed = [p for p in range(g + 1, b) if p not in settled]
        if not allowed:
            return []
        boundaries = sorted({g, b, *fixed})
        return optimal_points(boundaries, allowed, slots)

    def claim(self, worker_id: str | None = None) -> list[Task]:
        """一次领满全部空位（不超过 max_concurrent 并发上限）。"""
        slots = self.max_concurrent - len(self.in_flight)
        tasks = []
        for p in self.plan(slots):
            task = Task(position=p, sha=self.chain[p], worker_id=worker_id)
            self.in_flight[p] = task
            tasks.append(task)
        return tasks

    # ----- 回报 -----

    def report(self, sha: str, result: Result, worker_id: str | None = None) -> None:
        if sha not in self.pos_of:
            raise UnknownCommit(sha)
        p = self.pos_of[sha]
        existing = self.results.get(p)
        if existing is not None:
            if existing == result:
                self.in_flight.pop(p, None)  # 幂等重报
                return
            raise ReportConflict(
                f"{sha} already reported as {existing.value}, got {result.value}"
            )
        if p not in self.in_flight:
            raise TaskNotDispatched(f"{sha} was not dispatched for testing")
        del self.in_flight[p]
        self.results[p] = result
        self._reevaluate()

    def _reevaluate(self) -> None:
        # 矛盾一旦成立便不可撤销（证据只增不减）；晚到的回报仍要检查，
        # 并可能给出更紧的矛盾对。
        pair = self._find_contradiction()
        if pair is not None:
            self.contradiction = pair
            self.status = Status.CONTRADICTED
            return
        if self.status == Status.RUNNING:
            # 等在测项全部回报、且没有未测项可再缩小范围，才收敛
            if not self.in_flight and not self.plan(self.max_concurrent):
                self.status = Status.CONVERGED

    def _find_contradiction(self) -> Contradiction | None:
        """较早的提交复现回归、较晚的却通过：返回间隔最紧的一对。"""
        fails = sorted(p for p, r in self.results.items() if r == Result.FAIL)
        passes = sorted(p for p, r in self.results.items() if r == Result.PASS)
        best: tuple[int, int, int] | None = None  # (间隔, fail位置, pass位置)
        for f in fails:
            i = bisect_right(passes, f)
            if i < len(passes):
                q = passes[i]
                key = (q - f, -f, q)
                if best is None or key < best:
                    best = key
        if best is None:
            return None
        _, f, q = best[0], -best[1], best[2]
        return Contradiction(f, q, self.chain[f], self.chain[q])


# ---------------------------------------------------------------------------
# 会话管理
# ---------------------------------------------------------------------------


class UnknownSession(KeyError):
    pass


class SessionManager:
    def __init__(self, repo_path: str, max_concurrent: int = DEFAULT_MAX_CONCURRENT):
        self.repo_path = repo_path
        self.max_concurrent = max_concurrent
        self._sessions: dict[str, Session] = {}
        self._lock = threading.RLock()

    def create(
        self,
        good_sha: str,
        bad_sha: str,
        chain: list[str],
        repo_path: str | None = None,
    ) -> Session:
        session = Session(
            id=uuid.uuid4().hex[:12],
            repo_path=repo_path or self.repo_path,
            good_sha=good_sha,
            bad_sha=bad_sha,
            chain=chain,
            max_concurrent=self.max_concurrent,
        )
        with self._lock:
            self._sessions[session.id] = session
            session._reevaluate()  # 区间只隔一个提交时立即收敛
        return session

    def get(self, session_id: str) -> Session:
        with self._lock:
            try:
                return self._sessions[session_id]
            except KeyError:
                raise UnknownSession(session_id) from None

    def list(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())

    def claim(self, session_id: str, worker_id: str | None = None) -> tuple[Session, list[Task]]:
        with self._lock:
            session = self.get(session_id)
            return session, session.claim(worker_id)

    def report(
        self, session_id: str, sha: str, result: Result, worker_id: str | None = None
    ) -> Session:
        with self._lock:
            session = self.get(session_id)
            session.report(sha, result, worker_id)
            return session
