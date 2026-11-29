"""API 请求/响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class CreateSessionRequest(BaseModel):
    good_sha: str = Field(..., description="先前通过（无回归）的提交")
    bad_sha: str = Field(..., description="后来复现回归的提交")
    repo_path: str | None = Field(
        default=None, description="本地 Git 仓库路径；缺省用服务端 REPO_PATH"
    )


class ClaimRequest(BaseModel):
    worker_id: str | None = Field(default=None, description="CI 执行者标识（可选）")


class ReportRequest(BaseModel):
    sha: str = Field(..., description="被测提交的 SHA")
    result: Literal["pass", "fail", "build_failed"] = Field(
        ...,
        description="pass=通过；fail=复现回归；build_failed=构建失败（不再派测，仍是候选）",
    )
    worker_id: str | None = Field(default=None, description="CI 执行者标识（可选）")


class TaskInfo(BaseModel):
    sha: str
    position: int
    worker_id: str | None = None


class CandidateInfo(BaseModel):
    sha: str
    position: int
    build_failed: bool


class ContradictionInfo(BaseModel):
    earlier_fail_sha: str = Field(..., description="较早、复现回归的提交")
    earlier_fail_position: int
    later_pass_sha: str = Field(..., description="较晚、却通过的提交")
    later_pass_position: int


class SessionState(BaseModel):
    session_id: str
    status: Literal["running", "converged", "contradicted"]
    repo_path: str
    good_sha: str
    bad_sha: str
    chain_length: int
    last_good_sha: str
    first_bad_sha: str
    remaining_candidates: int
    candidates: list[CandidateInfo] | None = Field(
        ..., description="当前候选清单；status=converged 时即最终候选清单"
    )
    contradiction: ContradictionInfo | None
    in_flight: list[TaskInfo]
    results: dict[str, str] = Field(..., description="已回报结果：sha -> result")


class CreateSessionResponse(SessionState):
    pass


class ClaimResponse(BaseModel):
    session_id: str
    status: Literal["running", "converged", "contradicted"]
    tasks: list[TaskInfo]


class ReportResponse(BaseModel):
    session_id: str
    status: Literal["running", "converged", "contradicted"]
    accepted: bool
    detail: str
    contradiction: ContradictionInfo | None
    candidates: list[CandidateInfo] | None


class SessionSummary(BaseModel):
    session_id: str
    status: str
    good_sha: str
    bad_sha: str
    chain_length: int
    remaining_candidates: int
