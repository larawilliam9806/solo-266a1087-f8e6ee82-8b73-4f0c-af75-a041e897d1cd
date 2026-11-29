"""API 端到端测试：真实 git 仓库 + FastAPI TestClient。"""

from __future__ import annotations

import subprocess

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """21 个线性提交的仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "ci@example.com")
    git(repo, "config", "user.name", "CI")
    for i in range(21):
        git(repo, "commit", "-q", "--allow-empty", "-m", f"c{i}")
    commits = git(repo, "rev-list", "--reverse", "HEAD").splitlines()
    return repo, commits


@pytest.fixture()
def repo_with_merge(tmp_path):
    """带合并提交的仓库：第一父链不应包含侧分支提交。"""
    repo = tmp_path / "repo-merge"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "ci@example.com")
    git(repo, "config", "user.name", "CI")
    for i in range(6):
        git(repo, "commit", "-q", "--allow-empty", "-m", f"c{i}")
    git(repo, "checkout", "-q", "-b", "feature")
    git(repo, "commit", "-q", "--allow-empty", "-m", "f1")
    git(repo, "commit", "-q", "--allow-empty", "-m", "f2")
    side = git(repo, "rev-list", "--reverse", "main..feature").splitlines()
    git(repo, "checkout", "-q", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "c6")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge feature", "feature")
    git(repo, "commit", "-q", "--allow-empty", "-m", "c7")
    commits = git(repo, "rev-list", "--first-parent", "--reverse", "HEAD").splitlines()
    return repo, commits, side


@pytest.fixture()
def client(repo):
    repo_path, _ = repo
    app = create_app(repo_path=str(repo_path), max_concurrent=2)
    return TestClient(app)


def create_session(client, good, bad):
    resp = client.post("/sessions", json={"good_sha": good, "bad_sha": bad})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_full_bisect_flow(client, repo):
    _, commits = repo
    first_bad_idx = 12
    state = create_session(client, commits[0], commits[20])
    sid = state["session_id"]
    assert state["status"] == "running"
    assert state["chain_length"] == 21
    assert state["remaining_candidates"] == 20

    while True:
        claim = client.post(f"/sessions/{sid}/claim", json={"worker_id": "ci-1"}).json()
        assert len(claim["tasks"]) <= 2
        if not claim["tasks"]:
            break
        for task in claim["tasks"]:
            result = "pass" if task["position"] < first_bad_idx else "fail"
            resp = client.post(
                f"/sessions/{sid}/report", json={"sha": task["sha"], "result": result}
            )
            assert resp.status_code == 200, resp.text
        state = client.get(f"/sessions/{sid}").json()
        if state["status"] != "running":
            break

    state = client.get(f"/sessions/{sid}").json()
    assert state["status"] == "converged"
    assert state["remaining_candidates"] == 1
    assert [c["sha"] for c in state["candidates"]] == [commits[first_bad_idx]]
    # 收敛后不再派测
    assert client.post(f"/sessions/{sid}/claim", json={}).json()["tasks"] == []


def test_first_parent_chain_excludes_side_branch(repo_with_merge, tmp_path):
    repo, commits, side = repo_with_merge
    app = create_app(repo_path=str(repo), max_concurrent=2)
    client = TestClient(app)
    state = create_session(client, commits[0], commits[-1])
    assert state["chain_length"] == len(commits)
    assert not set(side) & {c["sha"] for c in state["candidates"]}


def test_claim_fills_all_slots_then_blocks(client, repo):
    _, commits = repo
    sid = create_session(client, commits[0], commits[20])["session_id"]
    first = client.post(f"/sessions/{sid}/claim", json={}).json()
    assert len(first["tasks"]) == 2  # 一次领满空位
    second = client.post(f"/sessions/{sid}/claim", json={}).json()
    assert second["tasks"] == []  # 并发已满
    # 回报一个后又能领一个
    client.post(
        f"/sessions/{sid}/report",
        json={"sha": first["tasks"][0]["sha"], "result": "pass"},
    )
    third = client.post(f"/sessions/{sid}/claim", json={}).json()
    assert len(third["tasks"]) == 1


def test_contradiction_via_api(client, repo):
    _, commits = repo
    sid = create_session(client, commits[0], commits[20])["session_id"]
    tasks = client.post(f"/sessions/{sid}/claim", json={}).json()["tasks"]
    earlier, later = sorted(tasks, key=lambda t: t["position"])
    client.post(f"/sessions/{sid}/report", json={"sha": later["sha"], "result": "pass"})
    resp = client.post(
        f"/sessions/{sid}/report", json={"sha": earlier["sha"], "result": "fail"}
    ).json()
    assert resp["status"] == "contradicted"
    c = resp["contradiction"]
    assert c["earlier_fail_sha"] == earlier["sha"]
    assert c["later_pass_sha"] == later["sha"]
    assert c["earlier_fail_position"] < c["later_pass_position"]
    # 停止派测
    assert client.post(f"/sessions/{sid}/claim", json={}).json()["tasks"] == []
    state = client.get(f"/sessions/{sid}").json()
    assert state["status"] == "contradicted"
    assert state["candidates"] is None


def test_build_failed_not_redispatched_via_api(client, repo):
    _, commits = repo
    sid = create_session(client, commits[0], commits[20])["session_id"]
    tasks = client.post(f"/sessions/{sid}/claim", json={}).json()["tasks"]
    victim = tasks[0]
    client.post(
        f"/sessions/{sid}/report", json={"sha": victim["sha"], "result": "build_failed"}
    )
    # 之后任何派测都不能再出现构建失败的提交
    for _ in range(30):
        claim = client.post(f"/sessions/{sid}/claim", json={}).json()
        assert victim["sha"] not in {t["sha"] for t in claim["tasks"]}
        state = client.get(f"/sessions/{sid}").json()
        if not claim["tasks"]:
            break
        for t in claim["tasks"]:
            client.post(f"/sessions/{sid}/report", json={"sha": t["sha"], "result": "pass"})
        if state["status"] != "running":
            break
    state = client.get(f"/sessions/{sid}").json()
    # 构建失败的提交只要还在候选区间内，就带标记留在候选清单里
    if victim["position"] > 0 and state["status"] != "contradicted":
        in_range = [
            c for c in (state["candidates"] or []) if c["sha"] == victim["sha"]
        ]
        for c in in_range:
            assert c["build_failed"] is True


def test_session_not_found(client):
    assert client.get("/sessions/nope").status_code == 404
    assert client.post("/sessions/nope/claim", json={}).status_code == 404


def test_create_session_bad_revisions(client, repo):
    _, commits = repo
    # 未知提交
    resp = client.post("/sessions", json={"good_sha": "x" * 40, "bad_sha": commits[20]})
    assert resp.status_code == 400
    # good 不在 bad 的第一父链上（顺序颠倒）
    resp = client.post("/sessions", json={"good_sha": commits[20], "bad_sha": commits[0]})
    assert resp.status_code == 400
    # 同一提交
    resp = client.post(
        "/sessions", json={"good_sha": commits[5], "bad_sha": commits[5]}
    )
    assert resp.status_code == 400


def test_report_validation(client, repo):
    _, commits = repo
    sid = create_session(client, commits[0], commits[20])["session_id"]
    # 未派测的提交
    resp = client.post(
        f"/sessions/{sid}/report", json={"sha": commits[10], "result": "pass"}
    )
    assert resp.status_code == 409
    # 不在链上的提交
    resp = client.post(
        f"/sessions/{sid}/report", json={"sha": "a" * 40, "result": "pass"}
    )
    assert resp.status_code == 404
    # 重复回报：同结果幂等，不同结果 409
    task = client.post(f"/sessions/{sid}/claim", json={}).json()["tasks"][0]
    assert client.post(
        f"/sessions/{sid}/report", json={"sha": task["sha"], "result": "pass"}
    ).status_code == 200
    assert client.post(
        f"/sessions/{sid}/report", json={"sha": task["sha"], "result": "pass"}
    ).status_code == 200
    assert client.post(
        f"/sessions/{sid}/report", json={"sha": task["sha"], "result": "fail"}
    ).status_code == 409


def test_list_sessions(client, repo):
    _, commits = repo
    create_session(client, commits[0], commits[20])
    create_session(client, commits[5], commits[20])
    listing = client.get("/sessions").json()
    assert len(listing) == 2
    assert {s["chain_length"] for s in listing} == {21, 16}
