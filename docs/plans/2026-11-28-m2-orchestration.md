# M2 编排核心 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans（本会话内联执行，用户已确认）。Steps use checkbox syntax.

**Goal:** 实现半自动流水线的编排核心：19 种状态转移规则引擎、S0~S8 阶段插件注册与占位骨架、血缘与 Stale 级联传播、人工审核服务（通过/驳回/编辑/重生成）、纯同步流水线执行引擎（支持 auto_advance 与关卡暂停）、CLI 核心编排命令集（`vp run` / `vp stage` / `vp review` / `vp rerun`）。

**Architecture:** 集中式服务层驱动（`app/services/`）。纯逻辑状态机规则表（`app/core/state_machine.py`）严格校验 19 种合法转移，非法转移抛出 `IllegalTransitionError` 并记录审计事件；阶段定义通过 `@register_stage` 声明输入输出与审核关卡；血缘服务递归追踪下游依赖并计算影响面；审核服务保证人工干预事务原子性；编排引擎在进程内同步调度执行，遇到 `gate_required` 自动暂停在 `awaiting_review`。

**Tech Stack:** Python 3.12 + uv；pydantic v2、sqlite3（WAL）、typer、structlog、pytest。

**Spec:** `docs/phase1-design.md`（§5.2 数据模型、§8 状态机与编排、§9 人工介入机制、§13 M2 里程碑、§16 确认结果）

## Global Constraints

- Python >=3.12；严格类型注解；禁止行内无意义注释与单字母变量（循环除外）
- 零外部服务依赖；M2 阶段纯同步执行（Sync-only），不引入常驻后台 Worker 进程与 Job 队列表（留待 M5 Web 端扩展）
- 19 种合法状态转移为唯一合法入口，任何未列入规则表的跃迁一律拒绝并触发 `ILLEGAL_TRANSITION` 事件
- 人工驳回（reject）必须包含 `rollback_to` 与合法 `reason_code` 枚举
- 人工编辑（edit）在 CLI 仅通过 `--file <path>` 注入新产物，自动递增版本号并切 active version
- 所有写操作严格保证 SQLite 事务完整性；`artifact_version` 与 `event` 数据库级不可变
- 所有命令以 `uv run` 执行；无需考虑旧版本向后兼容

---

## File Structure

```
app/
├── core/
│   ├── errors.py             # 补充 IllegalTransitionError, StageExecutionError
│   ├── events.py             # 补充 M2 审核与编排相关的 EventType
│   └── state_machine.py      # 状态枚举、19 态转移规则表、TransitionContext、转移校验
├── storage/
│   └── repositories.py       # 补充 StageRunRepo, ReviewRepo，补齐 RunRepo 方法
├── stages/
│   ├── base.py               # StageDef, StageContext, StageResult 协议与模型
│   ├── registry.py           # @register_stage 装饰器、StageRegistry 发现与编排顺序
│   └── builtins.py           # S0~S8 标准阶段骨架与 Mock 占位 Runner
├── services/
│   ├── __init__.py
│   ├── lineage.py            # LineageService: 下游依赖拓扑、影响面预览、级联 Stale 标记
│   ├── review.py             # ReviewService: approve, reject, edit, regenerate 原子操作
│   └── orchestrator.py       # PipelineOrchestrator: create_run, run_stage, advance_run, rerun_from
└── cli/
    └── main.py               # 装配 run / stage / review / rerun 命令组

tests/
├── test_storage.py           # 追加 StageRunRepo & ReviewRepo 存储测试
├── test_state_machine.py     # 19 种合法转移与非法防御单测
├── test_stage_registry.py    # 阶段注册、排序与占位执行测试
├── test_lineage.py           # 血缘 DAG 反向与正向查询测试
├── test_stale.py             # 影响面预测与级联 Stale 传播测试
├── test_services/
│   ├── test_review.py        # 人工审核动作、版本回退与驳回事务测试
│   └── test_orchestrator.py  # 同步执行、auto_advance 级联推进与关卡暂停测试
└── test_cli_orchestration.py # CLI 命令全套走查（run/stage/review/rerun）
```

---

### Task 1: 存储层增强（StageRunRepo 与 ReviewRepo）

**Files:**
- Modify: `app/storage/repositories.py`
- Modify: `tests/test_storage.py`

**Interfaces:**
- `StageRunRepo`:
  - `create(run_id: str, stage_key: str, attempt: int = 1, trace_id: str = ..., input_refs: list[str] = []) -> str`
  - `get(stage_run_id: str) -> sqlite3.Row`
  - `get_latest(run_id: str, stage_key: str) -> sqlite3.Row | None`
  - `list_for_run(run_id: str) -> list[sqlite3.Row]`
  - `update_status(stage_run_id: str, status: str, error: str | None = None, finished: bool = False) -> None`
  - `create_next_attempt(run_id: str, stage_key: str, trace_id: str, feedback_text: str | None = None) -> tuple[str, int]`
- `ReviewRepo`:
  - `create(stage_run_id: str, actor: str, action: str, reason_code: str | None = None, reason_text: str | None = None, rollback_to: str | None = None, before_ref: str | None = None, after_ref: str | None = None, note: str | None = None, artifact_id: str | None = None, artifact_version: int | None = None) -> str`
  - `list_for_stage_run(stage_run_id: str) -> list[sqlite3.Row]`
- `RunRepo`:
  - `get(run_id: str) -> sqlite3.Row`
  - `list(limit: int = 50) -> list[sqlite3.Row]`
  - `update_status(run_id: str, status: str) -> None`

- [ ] **Step 1: 编写存储层仓储单测**

在 `tests/test_storage.py` 中添加对 `StageRunRepo`、`ReviewRepo` 及 `RunRepo` 新增方法的测试用例，覆盖：
1. 阶段运行创建、状态更新、多 attempt 递增。
2. 审核记录落库与查询。
3. Run 获取与状态更新。

- [ ] **Step 2: 运行测试验证失败**

运行: `uv run pytest tests/test_storage.py -k "stage_run or review"`
预期: FAIL（类未定义或方法缺失）

- [ ] **Step 3: 实现仓储方法**

在 `app/storage/repositories.py` 中实现 `StageRunRepo`、`ReviewRepo`，并在 `RunRepo` 中补充 `get`、`list`、`update_status`。

- [ ] **Step 4: 运行测试验证通过**

运行: `uv run pytest tests/test_storage.py`
预期: PASS

---

### Task 2: 状态机核心（规则表与 19 态转移校验）

**Files:**
- Modify: `app/core/errors.py`
- Modify: `app/core/events.py`
- Create: `app/core/state_machine.py`
- Create: `tests/test_state_machine.py`

**Interfaces:**
- `StageStatus(str, Enum)`: `PENDING="pending"`, `RUNNING="running"`, `AWAITING_REVIEW="awaiting_review"`, `APPROVED="approved"`, `REJECTED="rejected"`, `STALE="stale"`, `SKIPPED="skipped"`, `FAILED="failed"`
- `RunStatus(str, Enum)`: `ACTIVE="active"`, `COMPLETED="completed"`, `ABORTED="aborted"`
- `RejectReasonCode(str, Enum)`: `FACT_ERROR`, `BRAND_VIOLATION`, `CREATIVE_WEAK`, `SCRIPT_QUALITY`, `VISUAL_QUALITY`, `AUDIO_QUALITY`, `COMPLIANCE_RISK`, `TECHNICAL_FAILURE`, `REGENERATE_REQUESTED`, `OTHER`
- `TransitionContext`: `dataclass(has_active_version: bool = False, upstream_all_approved: bool = True, upstream_has_stale: bool = False, rollback_to: str | None = None, reason_code: RejectReasonCode | None = None, is_optional: bool = False)`
- `validate_transition(current: StageStatus, target: StageStatus, trigger: str, ctx: TransitionContext) -> None`
  (若非法，抛出 `IllegalTransitionError`)

- [ ] **Step 1: 编写状态机 19 种合法转移与非法防护测试**

在 `tests/test_state_machine.py` 中编写用例：
1. 测试全部 19 种合法转移路径（表 8.1 每行一条）。
2. 测试守卫条件拦截（如未通过 active version 不允许 approved、必填 rollback_to 缺失被拒等）。
3. 测试未定义转移（如 pending 直接到 approved）抛出 `IllegalTransitionError`。

- [ ] **Step 2: 运行测试验证失败**

运行: `uv run pytest tests/test_state_machine.py`
预期: FAIL（模块不存在）

- [ ] **Step 3: 补充错误类型与事件类型，并实现状态机核心**

1. 在 `app/core/errors.py` 中增加 `IllegalTransitionError(PipelineError)`。
2. 在 `app/core/events.py` 中增加 `STAGE_STATUS_CHANGED`, `ILLEGAL_TRANSITION`, `STAGE_APPROVED`, `STAGE_REJECTED`, `STAGE_EDITED`, `STAGE_REGENERATE_REQUESTED`, `STALE_MARKED` 等事件类型。
3. 在 `app/core/state_machine.py` 中实现完整的转移校验逻辑与守卫规则。

- [ ] **Step 4: 运行测试验证通过**

运行: `uv run pytest tests/test_state_machine.py`
预期: PASS

---

### Task 3: 阶段定义与插件注册体系（S0~S8 骨架）

**Files:**
- Create: `app/stages/base.py`
- Create: `app/stages/registry.py`
- Create: `app/stages/builtins.py`
- Modify: `app/stages/__init__.py`
- Create: `tests/test_stage_registry.py`

**Interfaces:**
- `StageContext`: `run_id: str, stage_run_id: str, stage_key: str, attempt: int, settings: Settings, db: Database, artifact_store: ArtifactStore, blobs: BlobStore, feedback_text: str | None = None`
- `StageResult`: `output_payloads: dict[str, Any]` (slot -> payload dict)
- `StageDef`: `key: str, order: int, name: str, gate_required: bool, optional: bool, input_keys: list[str], output_slots: list[str], runner: Callable[[StageContext], StageResult]`
- `@register_stage(stage_def: StageDef)`
- `StageRegistry`: `get(key: str) -> StageDef`, `list_pipeline() -> list[StageDef]`, `get_downstream_keys(key: str) -> list[str]`
- 内置 S0~S8 阶段（S0 Brief, S1 Creative, S2 Script, S3 Storyboard, S4 Media, S5 Compose, S6 QC, S7 Export, S8 Metrics[optional]），全部挂载轻量 Mock 占位 Runner（产生合法的最小 JSON 输出）。

- [ ] **Step 1: 编写阶段注册与骨架测试**

在 `tests/test_stage_registry.py` 中测试：
1. 注册表能正确自动发现并按 `order` 顺序加载 S0~S8。
2. 校验每个阶段的输入依赖和输出槽位声明。
3. 执行 Mock 占位 Runner，验证产出的 `StageResult` 格式合法。

- [ ] **Step 2: 运行测试验证失败**

运行: `uv run pytest tests/test_stage_registry.py`
预期: FAIL

- [ ] **Step 3: 实现阶段基础协议、注册表与 S0~S8 内置骨架**

编写 `app/stages/base.py`、`app/stages/registry.py`、`app/stages/builtins.py`。

- [ ] **Step 4: 运行测试验证通过**

运行: `uv run pytest tests/test_stage_registry.py`
预期: PASS

---

### Task 4: 血缘与 Stale 级联传播服务（LineageService）

**Files:**
- Create: `app/services/lineage.py`
- Create: `tests/test_lineage.py`
- Create: `tests/test_stale.py`

**Interfaces:**
- `ImpactedItem`: `artifact_id: str, stage_key: str, slot: str, current_version: int`
- `LineageService(db: Database, artifact_store: ArtifactStore)`:
  - `trace_downstream_artifacts(artifact_id: str, version: int) -> list[ImpactedItem]`
    (基于 `lineage_edge` 递归 CTE 查询下游受影响产物)
  - `preview_stale_impact(run_id: str, source_stage_key: str) -> list[ImpactedItem]`
    (计算该阶段变更将导致哪些下游产物被标记 stale)
  - `cascade_stale(run_id: str, source_stage_key: str, actor: str) -> list[str]`
    (将受影响产物在 DB 中置 `is_stale=1`；将处于 `approved` 或 `awaiting_review` 的下游 StageRun 置为 `stale`；处于 `pending`/`failed`/`rejected` 的 StageRun 保持不变；记录 `STALE_MARKED` 审计事件)

- [ ] **Step 1: 编写血缘追踪与 Stale 级联单测**

在 `tests/test_lineage.py` 和 `tests/test_stale.py` 中构造多级血缘图（如 S0->S1->S2->S3）：
1. 验证正向（下游）递归 CTE 能够准确找到全部直接和间接依赖。
2. 验证预测影响面（preview）只读不写。
3. 验证 `cascade_stale` 正确修改 DB 状态，并跳过未开始阶段。

- [ ] **Step 2: 运行测试验证失败**

运行: `uv run pytest tests/test_lineage.py tests/test_stale.py`
预期: FAIL

- [ ] **Step 3: 实现 LineageService**

在 `app/services/lineage.py` 中实现递归查询与级联状态变更逻辑。

- [ ] **Step 4: 运行测试验证通过**

运行: `uv run pytest tests/test_lineage.py tests/test_stale.py`
预期: PASS

---

### Task 5: 人工审核服务（ReviewService）

**Files:**
- Create: `app/services/review.py`
- Create: `tests/test_services/test_review.py`

**Interfaces:**
- `ReviewResult`: `success: bool, stage_run_id: str, new_status: StageStatus, new_version: int | None = None`
- `ReviewService(db: Database, artifact_store: ArtifactStore, lineage: LineageService, actor: str)`:
  - `approve(stage_run_id: str, note: str = "") -> ReviewResult`
    (校验 active version；执行状态机校验；更新状态为 `approved`；写 `review` 记录与 `STAGE_APPROVED` 事件)
  - `reject(stage_run_id: str, rollback_to: str, reason_code: RejectReasonCode, reason_text: str) -> ReviewResult`
    (校验 rollback_to 是否为合法上游；更新当前阶段为 `rejected`；写 `review` 记录；级联向下标记 stale；为目标阶段创建新的 `pending` attempt)
  - `edit(stage_run_id: str, slot: str, new_payload_path: Path, note: str = "") -> ReviewResult`
    (读取外部 JSON；验证合法性；调用 `ArtifactStore.add_json_version` 产生新版本并自动切 active；下游级联 stale；当前状态置回 `awaiting_review`；写 `review` 记录与 `STAGE_EDITED` 事件)
  - `regenerate(stage_run_id: str, feedback_text: str) -> ReviewResult`
    (标记当前阶段为 `rejected(reason=regenerate_requested)`；写 feedback；为本阶段创建新的 `pending` attempt 并注入 feedback 上下文)

- [ ] **Step 1: 编写审核服务完整单元测试**

在 `tests/test_services/test_review.py` 中编写针对 `approve`, `reject`, `edit`, `regenerate` 的场景测试，重点测试事务回滚、版本递增、事件产生及原因码检查。

- [ ] **Step 2: 运行测试验证失败**

运行: `uv run pytest tests/test_services/test_review.py`
预期: FAIL

- [ ] **Step 3: 实现 ReviewService**

在 `app/services/review.py` 中编写四个核心审核方法。

- [ ] **Step 4: 运行测试验证通过**

运行: `uv run pytest tests/test_services/test_review.py`
预期: PASS

---

### Task 6: 同步流水线编排引擎（PipelineOrchestrator）

**Files:**
- Create: `app/services/orchestrator.py`
- Create: `tests/test_services/test_orchestrator.py`

**Interfaces:**
- `PipelineOrchestrator(settings: Settings, db: Database, artifact_store: ArtifactStore, blobs: BlobStore, review: ReviewService, lineage: LineageService)`:
  - `create_run(project_id: str, brief: dict[str, Any], auto_advance: bool = True) -> str`
    (创建 run 记录；将 S0 初始化为 attempt=1 pending；将 brief 作为 S0 的输入/初态写入产物库)
  - `run_stage(run_id: str, stage_key: str) -> str`
    (获取当前最新 attempt；检查上游是否全部 approved 且未 stale；状态切为 `running`；调用阶段 Runner 执行；将产物写入 `ArtifactStore` 并绑定上游血缘；若为 `gate_required` 则状态切为 `awaiting_review`，否则直接切为 `approved`)
  - `advance_run(run_id: str) -> list[str]`
    (若 `run.auto_advance=True`：按 pipeline stages 顺序扫描；遇到待重跑或待跑且前置均通过的阶段，同步执行 `run_stage`；一旦有阶段停留在 `awaiting_review` 或发生错误则立即暂停推进并返回已执行阶段列表)
  - `rerun_from(run_id: str, from_stage_key: str, actor: str) -> None`
    (沿血缘级联标记下游 stale；为 `from_stage_key` 创建新 attempt pending；若 auto_advance 则触发 `advance_run`)

- [ ] **Step 1: 编写编排引擎单元测试**

在 `tests/test_services/test_orchestrator.py` 中测试：
1. `create_run` 成功初始化。
2. 单步 `run_stage` 正确执行并流转至 `awaiting_review`。
3. `auto_advance` 在审核通过后自动拉起下一个阶段，并准时暂停在下一个 `gate_required` 关卡。
4. 上游未通过时调用 `run_stage` 被拒绝。

- [ ] **Step 2: 运行测试验证失败**

运行: `uv run pytest tests/test_services/test_orchestrator.py`
预期: FAIL

- [ ] **Step 3: 实现 PipelineOrchestrator**

在 `app/services/orchestrator.py` 中实现同步调度与推进逻辑。

- [ ] **Step 4: 运行测试验证通过**

运行: `uv run pytest tests/test_services/test_orchestrator.py`
预期: PASS

---

### Task 7: CLI 命令集装配（`vp run` / `vp stage` / `vp review` / `vp rerun`）

**Files:**
- Modify: `app/cli/main.py`
- Create: `tests/test_cli_orchestration.py`

**Interfaces:**
- `vp run create --project <name> --brief <file.json> [--no-auto-advance]`
- `vp run list`
- `vp run status <run_id>`
- `vp stage run <run_id> <stage_key>`
- `vp stage show <run_id> <stage_key>`
- `vp stage diff <run_id> <stage_key> [--v1 <num>] [--v2 <num>]`
- `vp review approve <run_id> <stage_key> [--note <text>]`
- `vp review reject <run_id> <stage_key> --rollback-to <stage> --reason-code <code> --reason <text>`
- `vp review edit <run_id> <stage_key> --file <path> [--slot <name>]`
- `vp review regenerate <run_id> <stage_key> --feedback <text>`
- `vp rerun <run_id> --from <stage_key>`

- [ ] **Step 1: 编写 CLI 命令集成测试**

在 `tests/test_cli_orchestration.py` 中利用 `typer.testing.CliRunner` 测试全部命令行接口的调用、参数解析与标准输出格式。

- [ ] **Step 2: 运行测试验证失败**

运行: `uv run pytest tests/test_cli_orchestration.py`
预期: FAIL（子命令未注册）

- [ ] **Step 3: 在 `app/cli/main.py` 中注册并接入各服务**

增加 `run_app`, `stage_app`, `review_app`, `rerun` 顶层命令，打通 CLI 到服务层的调用链。

- [ ] **Step 4: 运行测试验证通过**

运行: `uv run pytest tests/test_cli_orchestration.py`
预期: PASS

---

### Task 8: 全流程离线端到端走查与验收（End-to-End Walkthrough）

**Files:**
- Create: `tests/test_e2e_orchestration.py`
- Modify: `docs/progress.md`

**Interfaces:**
- 完整闭环走查场景：
  1. `vp run create` 启动新 Run。
  2. S0 执行完毕停在 `awaiting_review`。
  3. 执行 `vp review approve S0`，触发 `auto_advance` 自动跑完 S1 并在 S1 关卡暂停。
  4. 模拟人工驳回：`vp review reject S1 --rollback-to S0`。
  5. 检查 S1 标为 `rejected`，下游标为 `stale`，S0 生成新 attempt 并重置为 `pending`。
  6. 人工通过 `--file` 编辑 S0 产物生成 v2。
  7. 重新通过 S0，流水线顺次向下重跑推进。
  8. 全程核对 `event` 表审计日志、`review` 操作记录与血缘表记录。

- [ ] **Step 1: 编写端到端编排走查测试**

编写 `tests/test_e2e_orchestration.py`。

- [ ] **Step 2: 运行全量测试套件**

运行: `uv run pytest`
预期: 现有测试 + M2 新增测试全绿（通过测试数预期由 148+ 增加至 200+）。

- [ ] **Step 3: 更新进度文档 `docs/progress.md`**

将 M2 状态更新为完成，记录交付物清单与实测数据。

---
