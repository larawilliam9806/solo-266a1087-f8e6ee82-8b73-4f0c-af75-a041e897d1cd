"""核心调度逻辑测试（不依赖真实 git 仓库）。"""

from __future__ import annotations

import itertools

import pytest

from app.core import (
    ReportConflict,
    Result,
    Session,
    Status,
    Task,
    TaskNotDispatched,
    UnknownCommit,
    optimal_points,
)

_counter = itertools.count()


def make_session(n: int, max_concurrent: int = 2) -> Session:
    """构造 n 个提交的会话：位置 0 是 good，位置 n-1 是 bad。"""
    chain = [f"{i:040x}" for i in range(n)]
    s = Session(
        id=f"s{next(_counter)}",
        repo_path="/nonexistent",
        good_sha=chain[0],
        bad_sha=chain[-1],
        chain=chain,
        max_concurrent=max_concurrent,
    )
    s._reevaluate()
    return s


def run_until_converged(session: Session, first_bad: int) -> None:
    """模拟 CI：位置 < first_bad 报 pass，否则报 fail。"""
    rounds = 0
    while session.status == Status.RUNNING:
        tasks = session.claim(worker_id="sim")
        assert len(tasks) <= session.max_concurrent
        assert len(session.in_flight) <= session.max_concurrent
        assert tasks, "running 状态下应能派测"
        for t in tasks:
            session.report(t.sha, Result.PASS if t.position < first_bad else Result.FAIL)
        rounds += 1
        assert rounds < 1000, "未能在有限轮内收敛"


# ---------------------------------------------------------------------------
# 基本二分流程
# ---------------------------------------------------------------------------


def test_full_bisect_finds_first_bad():
    n, first_bad = 101, 37
    s = make_session(n)
    run_until_converged(s, first_bad)
    assert s.status == Status.CONVERGED
    assert s.candidate_positions() == [first_bad]
    assert not s.in_flight


def test_full_bisect_first_bad_is_bad_endpoint():
    s = make_session(50)
    run_until_converged(s, first_bad=49)
    assert s.candidate_positions() == [49]


def test_full_bisect_first_bad_right_after_good():
    s = make_session(50)
    run_until_converged(s, first_bad=1)
    assert s.candidate_positions() == [1]


def test_adjacent_good_bad_converges_immediately():
    s = make_session(2)
    assert s.status == Status.CONVERGED
    assert s.candidate_positions() == [1]
    assert s.claim() == []


def test_claim_respects_concurrency_limit():
    s = make_session(101)
    tasks = s.claim(worker_id="w1")
    assert len(tasks) == 2
    assert len(s.in_flight) == 2
    assert s.claim(worker_id="w2") == []  # 没有空位
    s.report(tasks[0].sha, Result.PASS)
    assert len(s.claim()) == 1  # 只空出一个


# ---------------------------------------------------------------------------
# 选点最优性
# ---------------------------------------------------------------------------


def test_initial_spread_minimizes_worst_case():
    # 90 个候选、2 个空位：最优三分，最坏情况剩余 30
    s = make_session(91)
    positions = {t.position for t in s.claim()}
    assert positions == {30, 60}


def test_plan_accounts_for_in_flight():
    s = make_session(101)
    first = {t.position: t for t in s.claim()}
    assert set(first) == {34, 68}  # ceil(100/3)=34 的最优三分
    s.report(first[34].sha, Result.PASS)
    # 在测的 68 被算作固定切分点：新点与之一并把最坏情况从 34 降到 32
    nxt = s.claim()
    assert [t.position for t in nxt] == [66]


def test_no_dispatch_when_worst_case_cannot_improve():
    """最大间隔内没有可测点时，较小间隔内的可测点不值得派。"""
    s = make_session(11)
    # 白盒构造：在测 {5}；候选 6..9 全部构建失败；1..4 可测
    s.in_flight[5] = Task(position=5, sha=s.chain[5], worker_id="w")
    for p in (6, 7, 8, 9):
        s.results[p] = Result.BUILD_FAILED
    # 区间 (0,10]，间隔 (0,5)=5 与 (5,10)=5；最大间隔 (5,10) 内无可测点，
    # 最坏情况恒为 5，(0,5) 内的点无法改善 -> 不派测
    assert s.plan(slots=1) == []
    assert s.claim() == []
    # 在测项回报后局面改变：5 通过 -> g=5，候选 {6..10} 全构建失败 -> 收敛
    s.report(s.chain[5], Result.PASS)
    assert s.status == Status.CONVERGED
    assert s.candidate_positions() == [6, 7, 8, 9, 10]


def test_optimal_points_brute_force():
    """对小规模情形与穷举对比：最大间隔最优、达到最优的点数最少。"""
    forbidden_sets = [set(), {3}, {2, 5}, {1, 4, 6}, {2, 3, 5, 7}]
    for length in range(2, 13):
        boundaries = [0, length]
        d0 = length
        for forbidden in forbidden_sets:
            allowed = [p for p in range(1, length) if p not in forbidden]
            for k in (1, 2, 3):
                points = optimal_points(boundaries, allowed, k)
                # 穷举：最优最大间隔，以及达到它的最小点数
                opt_gap, opt_size = d0, 0
                for size in range(0, k + 1):
                    for combo in itertools.combinations(allowed, size):
                        pts = sorted(boundaries + list(combo))
                        gap = max(b - a for a, b in zip(pts, pts[1:]))
                        if gap < opt_gap:
                            opt_gap, opt_size = gap, size
                if opt_gap >= d0:
                    assert points == [], (length, forbidden, k, points)
                else:
                    pts = sorted(boundaries + points)
                    gap = max(b - a for a, b in zip(pts, pts[1:]))
                    assert gap == opt_gap, (length, forbidden, k, points, opt_gap)
                    assert len(points) == opt_size, (length, forbidden, k, points)


# ---------------------------------------------------------------------------
# 构建失败
# ---------------------------------------------------------------------------


def test_build_failed_not_redispatched():
    s = make_session(11)
    tasks = {t.position: t for t in s.claim()}
    assert set(tasks) == {4, 8}
    s.report(tasks[4].sha, Result.BUILD_FAILED)

    # 空出一个位：新点要跳过构建失败的 4
    nxt = s.claim()
    assert [t.position for t in nxt] == [5]
    assert 4 not in [t.position for t in nxt]

    s.report(nxt[0].sha, Result.PASS)  # g=5
    s.report(tasks[8].sha, Result.FAIL)  # b=8
    rest = s.claim()
    assert {t.position for t in rest} == {6, 7}
    s.report(rest[0].sha, Result.PASS)
    s.report(rest[1].sha, Result.PASS)
    assert s.status == Status.CONVERGED
    assert s.candidate_positions() == [8]


def test_build_failed_remains_in_final_candidates():
    s = make_session(6)  # 位置 0..5
    tasks = {t.position: t for t in s.claim()}
    assert set(tasks) == {2, 4}
    s.report(tasks[4].sha, Result.BUILD_FAILED)
    s.report(tasks[2].sha, Result.PASS)  # g=2
    nxt = s.claim()
    assert [t.position for t in nxt] == [3]
    s.report(nxt[0].sha, Result.PASS)  # g=3
    # 候选 {4, 5}：4 构建失败无法再测，5 已知坏 -> 收敛，4 仍在候选清单
    assert s.status == Status.CONVERGED
    assert s.candidate_positions() == [4, 5]


# ---------------------------------------------------------------------------
# 矛盾证据
# ---------------------------------------------------------------------------


def test_contradiction_stops_dispatch():
    s = make_session(21)
    tasks = {t.position: t for t in s.claim()}
    assert set(tasks) == {7, 14}
    s.report(tasks[14].sha, Result.PASS)  # 较晚的通过
    s.report(tasks[7].sha, Result.FAIL)  # 较早的复现回归 -> 矛盾
    assert s.status == Status.CONTRADICTED
    c = s.contradiction
    assert (c.fail_position, c.pass_position) == (7, 14)
    assert c.fail_sha == s.chain[7] and c.pass_sha == s.chain[14]
    assert s.claim() == []  # 停止派测


def test_late_report_reveals_contradiction():
    """较晚回报的在测项与已有证据矛盾时，即使回报晚到也要列出提交对。"""
    s = make_session(21)
    tasks = {t.position: t for t in s.claim()}  # {7, 14}
    s.report(tasks[7].sha, Result.FAIL)  # b=7；14 仍在测（结果已被蕴含）
    # 14 占用一个并发位，但已不在候选区间内，不作为切分点
    t2 = s.claim()
    assert [t.position for t in t2] == [4]
    s.report(t2[0].sha, Result.PASS)  # g=4
    t3 = s.claim()
    assert [t.position for t in t3] == [6]
    s.report(t3[0].sha, Result.FAIL)  # b=6
    t4 = s.claim()
    assert [t.position for t in t4] == [5]
    s.report(t4[0].sha, Result.PASS)  # g=5
    # 候选只剩 {6}，但 14 仍在测：必须等它回报，不能收敛
    assert s.status == Status.RUNNING
    assert s.claim() == []
    # 晚到的回报：14 通过，与 6、7 复现回归矛盾；最紧的一对是 (7, 14)
    s.report(tasks[14].sha, Result.PASS)
    assert s.status == Status.CONTRADICTED
    c = s.contradiction
    assert (c.fail_position, c.pass_position) == (7, 14)
    assert s.claim() == []


def test_convergence_waits_for_in_flight():
    """无矛盾时要等在测项全部回报、且没有未测项可再缩小范围才收敛。"""
    s = make_session(21)
    tasks = {t.position: t for t in s.claim()}  # {7, 14}
    s.report(tasks[7].sha, Result.FAIL)  # b=7，14 在测
    t2 = s.claim()
    assert [t.position for t in t2] == [4]
    s.report(t2[0].sha, Result.FAIL)  # b=4
    t3 = s.claim()
    assert [t.position for t in t3] == [2]
    s.report(t3[0].sha, Result.FAIL)  # b=2
    # 候选 {1,2}：位置 1 可测，但 14 占着一个并发位
    t4 = s.claim()
    assert [t.position for t in t4] == [1]
    s.report(t4[0].sha, Result.PASS)  # g=1，候选 {2}
    assert s.status == Status.RUNNING  # 14 尚未回报
    s.report(tasks[14].sha, Result.FAIL)  # 与证据一致（14 > 2 复现回归）
    assert s.status == Status.CONVERGED
    assert s.candidate_positions() == [2]


# ---------------------------------------------------------------------------
# 回报校验
# ---------------------------------------------------------------------------


def test_report_unknown_commit():
    s = make_session(10)
    with pytest.raises(UnknownCommit):
        s.report("f" * 40, Result.PASS)


def test_report_not_dispatched():
    s = make_session(10)
    with pytest.raises(TaskNotDispatched):
        s.report(s.chain[5], Result.PASS)


def test_duplicate_report_idempotent():
    s = make_session(10)
    t = s.claim()[0]
    s.report(t.sha, Result.PASS)
    s.report(t.sha, Result.PASS)  # 同结果幂等
    with pytest.raises(ReportConflict):
        s.report(t.sha, Result.FAIL)  # 不同结果冲突
