# Regression Bisect API —— 上线回归定位服务

上线后发现回归：开发者给出本地 Git 仓库里**先前通过**（`good_sha`）和**后来复现回归**（`bad_sha`）的两个提交，本服务沿**第一父链**二分，调度 CI 找出**首个坏提交**。

## 调度规则

- **并发上限**：CI 最多同时测 2 项（`MAX_CONCURRENT_TESTS`，默认 2）；一次 `claim` 可领满全部空位。
- **最优选点**：选点时把在测项算作固定切分点，假定各项都能判定成败，使**最坏情况下剩余候选最少**（最小化最大间隔；二分搜索 + 贪心落点，对小规模与穷举验证一致）。
- **只派能缩小范围的提交**：已测、在测、区间外（结果已被单调性蕴含）的提交不派；对最坏情况没有改善的点也不派。
- **构建失败**：`build_failed` 的提交不再派测，但仍可能是首个坏提交，会一直留在候选清单里。
- **矛盾证据**：发现较早的提交复现回归、较晚的却通过时（回归非单调），即使回报晚到，也列出间隔最紧的一对矛盾提交并停止派测（`status=contradicted`）。
- **收敛**：证据无矛盾时，等在测项全部回报、且没有未测项可再缩小范围，才返回最终候选清单（`status=converged`）。

## 快速开始（docker compose）

```bash
# 把开发者的本地 Git 仓库只读挂载进容器
REPO_PATH_HOST=/path/to/your/repo docker compose up --build
# 服务监听 http://localhost:8000 （PORT=xxxx 可改）
```

## 本地开发

```bash
pip install -r requirements-dev.txt
REPO_PATH=/path/to/your/repo uvicorn app.main:app --reload --port 8000
python -m pytest          # 运行测试
```

## API 用法

```bash
# 1. 创建定位会话：先前通过的提交 + 后来复现回归的提交
curl -s -X POST localhost:8000/sessions -H 'Content-Type: application/json' \
  -d '{"good_sha": "<先前通过>", "bad_sha": "<复现回归>"}'
# => {"session_id": "...", "chain_length": N, "status": "running", ...}

# 2. CI 循环：领任务（一次领满空位，最多 2 项）
curl -s -X POST localhost:8000/sessions/$SID/claim \
  -H 'Content-Type: application/json' -d '{"worker_id": "ci-runner-1"}'
# => {"tasks": [{"sha": "...", "position": 12}, ...]}

# 3. 回报结果：pass=通过 / fail=复现回归 / build_failed=构建失败
curl -s -X POST localhost:8000/sessions/$SID/report \
  -H 'Content-Type: application/json' -d '{"sha": "...", "result": "fail"}'

# 4. 查看状态 / 最终候选清单 / 矛盾提交对
curl -s localhost:8000/sessions/$SID
```

### 响应要点

- `status=converged`：`candidates` 即最终候选清单（无构建失败时通常只有 1 个提交，即首个坏提交）。
- `status=contradicted`：`contradiction` 给出矛盾提交对（`earlier_fail_sha` 较早却复现回归、`later_pass_sha` 较晚却通过），并停止派测。
- `candidates[].build_failed=true`：构建失败的提交，无法判定，仍是首个坏提交的嫌疑对象。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/sessions` | 创建会话（`good_sha`/`bad_sha`，可选 `repo_path`） |
| `GET` | `/sessions` | 会话列表 |
| `GET` | `/sessions/{id}` | 会话状态（候选、在测、矛盾、已回报结果） |
| `POST` | `/sessions/{id}/claim` | 领取测试任务（一次领满空位） |
| `POST` | `/sessions/{id}/report` | 回报测试结果 |
| `GET` | `/healthz` | 健康检查 |

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `REPO_PATH` | `/repo` | 本地 Git 仓库路径（compose 中为主机仓库的挂载点） |
| `MAX_CONCURRENT_TESTS` | `2` | CI 最大并发测试数 |
| `REPO_PATH_HOST`（compose） | `.` | 主机侧仓库路径，只读挂载到 `/repo` |
| `PORT`（compose） | `8000` | 宿主机暴露端口 |

## 项目结构

```
app/
  core.py      # 二分调度核心：候选区间、最优选点、矛盾检测、收敛判定
  gitutil.py   # 第一父链提取与校验（git rev-list --first-parent）
  main.py      # FastAPI 路由
  models.py    # 请求/响应模型
tests/         # 核心逻辑 + 端到端 API 测试（真实 git 仓库）
Dockerfile / docker-compose.yml
```
