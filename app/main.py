"""FastAPI 入口：回归定位 API。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000

环境变量：
    REPO_PATH             本地 Git 仓库路径（默认 /repo，docker compose 里挂载）
    MAX_CONCURRENT_TESTS  CI 最大并发测试数（默认 2）
"""

from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException

from .core import (
    DEFAULT_MAX_CONCURRENT,
    ReportConflict,
    Result,
    Session,
    SessionManager,
    Status,
    TaskNotDispatched,
    UnknownCommit,
    UnknownSession,
)
from .gitutil import GitError, ensure_repo, first_parent_chain
from .models import (
    CandidateInfo,
    ClaimRequest,
    ClaimResponse,
    ContradictionInfo,
    CreateSessionRequest,
    CreateSessionResponse,
    ReportRequest,
    ReportResponse,
    SessionState,
    SessionSummary,
    TaskInfo,
)


def _contradiction_info(session: Session) -> ContradictionInfo | None:
    c = session.contradiction
    if c is None:
        return None
    return ContradictionInfo(
        earlier_fail_sha=c.fail_sha,
        earlier_fail_position=c.fail_position,
        later_pass_sha=c.pass_sha,
        later_pass_position=c.pass_position,
    )


def _candidates(session: Session) -> list[CandidateInfo] | None:
    if session.status == Status.CONTRADICTED:
        return None
    return [
        CandidateInfo(
            sha=session.chain[p],
            position=p,
            build_failed=session.results.get(p) == Result.BUILD_FAILED,
        )
        for p in session.candidate_positions()
    ]


def _state(session: Session) -> SessionState:
    return SessionState(
        session_id=session.id,
        status=session.status.value,
        repo_path=session.repo_path,
        good_sha=session.good_sha,
        bad_sha=session.bad_sha,
        chain_length=len(session.chain),
        last_good_sha=session.chain[session.last_good],
        first_bad_sha=session.chain[session.first_bad],
        remaining_candidates=len(session.candidate_positions()),
        candidates=_candidates(session),
        contradiction=_contradiction_info(session),
        in_flight=[
            TaskInfo(sha=t.sha, position=t.position, worker_id=t.worker_id)
            for t in sorted(session.in_flight.values(), key=lambda t: t.position)
        ],
        results={session.chain[p]: r.value for p, r in sorted(session.results.items())},
    )


def create_app(
    repo_path: str | None = None,
    max_concurrent: int | None = None,
) -> FastAPI:
    repo_path = repo_path or os.environ.get("REPO_PATH", "/repo")
    if max_concurrent is None:
        max_concurrent = int(os.environ.get("MAX_CONCURRENT_TESTS", DEFAULT_MAX_CONCURRENT))
    manager = SessionManager(repo_path, max_concurrent)

    app = FastAPI(
        title="Regression Bisect API",
        version="1.0.0",
        description="上线回归定位：沿第一父链二分，CI 并发受限下最优派测。",
    )
    app.state.manager = manager

    def get_session(session_id: str) -> Session:
        try:
            return manager.get(session_id)
        except UnknownSession:
            raise HTTPException(404, f"unknown session: {session_id}") from None

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.post("/sessions", response_model=CreateSessionResponse, status_code=201)
    def create_session(req: CreateSessionRequest) -> SessionState:
        repo = req.repo_path or manager.repo_path
        try:
            ensure_repo(repo)
            good, bad, chain = first_parent_chain(repo, req.good_sha, req.bad_sha)
        except GitError as exc:
            raise HTTPException(400, str(exc)) from None
        session = manager.create(good, bad, chain, repo_path=repo)
        return _state(session)

    @app.get("/sessions", response_model=list[SessionSummary])
    def list_sessions() -> list[SessionSummary]:
        return [
            SessionSummary(
                session_id=s.id,
                status=s.status.value,
                good_sha=s.good_sha,
                bad_sha=s.bad_sha,
                chain_length=len(s.chain),
                remaining_candidates=len(s.candidate_positions()),
            )
            for s in manager.list()
        ]

    @app.get("/sessions/{session_id}", response_model=SessionState)
    def get_session_state(session_id: str) -> SessionState:
        return _state(get_session(session_id))

    @app.post("/sessions/{session_id}/claim", response_model=ClaimResponse)
    def claim(session_id: str, req: ClaimRequest | None = None) -> ClaimResponse:
        session = get_session(session_id)
        worker_id = req.worker_id if req else None
        _, tasks = manager.claim(session_id, worker_id)
        return ClaimResponse(
            session_id=session.id,
            status=session.status.value,
            tasks=[TaskInfo(sha=t.sha, position=t.position, worker_id=t.worker_id) for t in tasks],
        )

    @app.post("/sessions/{session_id}/report", response_model=ReportResponse)
    def report(session_id: str, req: ReportRequest) -> ReportResponse:
        get_session(session_id)
        try:
            session = manager.report(
                session_id, req.sha, Result(req.result), req.worker_id
            )
        except UnknownCommit:
            raise HTTPException(404, f"commit not on this session's first-parent chain: {req.sha}") from None
        except TaskNotDispatched as exc:
            raise HTTPException(409, str(exc)) from None
        except ReportConflict as exc:
            raise HTTPException(409, str(exc)) from None
        detail = {
            Status.RUNNING: "accepted; bisect in progress",
            Status.CONVERGED: "accepted; no more tests can narrow the range — final candidates ready",
            Status.CONTRADICTED: "accepted; contradictory evidence found — dispatch stopped",
        }[session.status]
        return ReportResponse(
            session_id=session.id,
            status=session.status.value,
            accepted=True,
            detail=detail,
            contradiction=_contradiction_info(session),
            candidates=_candidates(session),
        )

    return app


app = create_app()
