# M3 脚本与分镜能力（S0～S3）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 S0～S3 文本生产阶段的真实 Runner、确定性事实核查引擎、模型提示词工程与分镜双层约束，打通从用户 Brief 到分镜与素材计划的完整文本生产闭环（全 Mock 离线与真实 LLM 均可 100% 运行），支持多创意方向分支派生（Variant Run）、逐段编辑、版本递增与文本 diff。

**Architecture:** 基于 M1 Provider 运行时（PromptManager / MockLLM / AgyCliLLMProvider）与 M2 编排状态机，实现 S0（Brief边界校验与补全）、S1（创意方向与多分支派生）、S2（脚本生成、确定性 FactCheck 引擎与自动重试回路）、S3（分镜拆解、双层 UI 强约束拦截、真实录屏智能推荐与 1:n 时间轴映射）。阶段 Runner 统一遵循 `StageRunner` 协议，通过 `StageContext` 访问持久层与 Provider；所有产物使用严格 Pydantic V2 模型校验。

**Tech Stack:** Python 3.12 + uv；pydantic v2、sqlite3（WAL）、typer、jinja2、pytest。

**Spec:** `docs/phase1-design.md`（§6 事实源资产库、§7 阶段定义 S0~S3、§8 状态机与编排、§13.3 M3 里程碑、§14 验收映射、§16 确认结果）

---

## Global Constraints

- Python >=3.12；严格类型注解；严格类型断言；禁止行内无意义注释与单字母变量（循环除外）。
- **零外部必须依赖**：在全离线、无任何 API Key 的环境下，基于 `MockLLM` 所有阶段与单测必须 100% 跑通。
- **绝不硬编码提示词**：代码内严禁出现提示词标记字符，所有提示词必须通过 `prompts/<stage>/<name>/<version>.md` 模板驱动并通过 AST 静态扫描。
- **事实检查确定性**：S2 的 `FactCheckReport` 检查引擎完全由非 LLM 的确定性代码实现，杜绝幻觉与不可控性。
- **UI 零生成原则**：不存在任何 AI 生成 APP 界面的路径；`ui_visible=true` 镜头必须来自 `real_recording` 或 `template`，`ai_generated` 必须自动追加负向提示词且 `ui_visible=false`。
- **不可变产物与血缘**：所有阶段产物作为一等公民存入 `artifact_version` 与 blob，编辑必须递增版本并维护完整 `lineage_edge`。
- 遵循测试驱动开发（TDD）：红灯（编写单测并报错）-> 绿灯（编写最小实现并通过）-> 重构（收敛代码）。

---

## File Structure

```
prompts/
├── s0/brief_complete/v1.md         # S0 Brief 事实边界校验与辅助补全提示词
├── s1/creative_directions/v1.md    # S1 创意方向生成提示词（N=3）
├── s2/script/v1.md                 # S2 脚本生成提示词（支持 feedback_text 重试）
└── s3/storyboard/v1.md             # S3 分镜与素材计划生成提示词

schemas/
├── brief.json                      # 导出的 Brief JSON Schema
├── creative_directions.json        # 导出的 CreativeDirections JSON Schema
├── fact_check_report.json          # 导出的 FactCheckReport JSON Schema
├── script.json                     # 导出的 Script JSON Schema
└── storyboard.json                 # 导出的 Storyboard JSON Schema

app/
├── stages/
│   ├── models.py                   # 扩充 Brief, CreativeDirections, FactCheckReport 模型
│   ├── base.py                     # 增强 StageContext（get_provider, read_upstream_json 助手）
│   ├── fact_check.py               # 确定性事实检查引擎（claimable/违禁词/证据/时长偏差）
│   ├── s0_brief.py                 # S0 真实 Runner（资产边界校验 + 辅助补全）
│   ├── s1_creative.py              # S1 真实 Runner（创意方向生成）
│   ├── s2_script.py                # S2 真实 Runner（脚本生成 + 事实检查自动重试）
│   ├── s3_storyboard.py            # S3 真实 Runner（分镜设计 + 双层约束 + 时间轴映射）
│   └── builtins.py                 # 注册 S0~S3 真实 Runner，更新 S2 output_slots 为 ["script", "fact_check_report"]
├── providers/mock/
│   └── llm.py                      # 增强 MockLLM 确定性生成 S0/S1/S2/S3 JSON 及违规注入
├── services/
│   └── review.py                   # 增强 ReviewService: select_creative_option 与 Variant Run 派生
└── cli/
    └── main.py                     # 增强 CLI: vp review select 支持多方向分支与派生反馈

tests/
├── test_fact_check.py              # 事实检查引擎全面单元测试（违禁词/卖点/证据链/时长）
├── test_storyboard_constraints.py  # S3 双层强约束与时间轴 1:n 映射测试
├── test_stages_text.py             # S0~S3 各阶段 Runner 独立与链路集成测试
├── test_variant_run.py             # S1 多方向选择与 Run B 派生血缘继承测试
└── test_prompts/
    └── test_static_scan.py         # 扩充 EXPECTED_TEMPLATES 校验新增模板
```

---

### Task 1: 数据模型与 Schema 导出增强

**Files:**
- Modify: `app/stages/models.py`
- Modify: `scripts/export_schemas.py`
- Modify: `tests/test_providers/test_schemas.py`

**Interfaces:**
- `Brief(BaseModel)`:
  - `goal: Literal["awareness", "conversion", "retention", "event_promo"]`
  - `audience_ref: str`
  - `primary_selling_point_refs: list[str] = Field(min_length=1, max_length=3)`
  - `duration_target_s: float = Field(default=30.0, gt=0)`
  - `platform: str = "douyin"`
  - `tone: str | None = None`
  - `must_include: list[str] = []`
  - `must_avoid: list[str] = []`
  - `language: str = "zh-CN"`
  - `suggested_fields: list[str] = []`
- `CreativeOption(BaseModel)`:
  - `id: str`
  - `hook_type: Literal["pain_point", "curiosity", "contrast", "number_shock", "story", "demo_first"]`
  - `narrative_structure: str`
  - `target_emotion: str`
  - `risk_notes: list[str] = []`
  - `selling_point_refs: list[str] = Field(min_length=1)`
  - `scene_ref: str | None = None`
  - `recommendation_reason: str = ""`
- `CreativeDirections(BaseModel)`:
  - `options: list[CreativeOption] = Field(min_length=1)`
  - `selected_option_ids: list[str] = []`
- `FactCheckIssue(BaseModel)`:
  - `severity: Literal["error", "warn"]`
  - `segment_idx: int | None = None`
  - `rule_id: str`
  - `message: str`
  - `evidence: str | None = None`
- `FactCheckReport(BaseModel)`:
  - `issues: list[FactCheckIssue] = []`
  - `passed: bool = True`
  - `total_errors: int = 0`
  - `total_warnings: int = 0`
  - `@model_validator(mode="after") compute_summary(self)`

- [x] **Step 1: 编写模型测试用例**
在 `tests/test_providers/test_schemas.py` 中增加对 `Brief`、`CreativeDirections`、`FactCheckReport` 的合法与非法输入断言测试。

- [x] **Step 2: 运行测试验证失败**
`uv run pytest tests/test_providers/test_schemas.py -k "brief or creative or fact_check"`
预期: FAIL（导入错误，模型未定义）。

- [x] **Step 3: 实现模型定义并更新 EXPORT_MODELS**
在 `app/stages/models.py` 中实现 `Brief`、`CreativeOption`、`CreativeDirections`、`FactCheckIssue`、`FactCheckReport`；在 `EXPORT_MODELS` 中添加这三个模型。

- [x] **Step 4: 重新导出 Schemas 并验证**
运行 `uv run python scripts/export_schemas.py`，确认 `schemas/brief.json`、`schemas/creative_directions.json`、`schemas/fact_check_report.json` 成功生成。
运行 `uv run pytest tests/test_providers/test_schemas.py`，确认全部通过。

---

### Task 2: 提示词模板扩展与静态扫描

**Files:**
- Create: `prompts/s0/brief_complete/v1.md`
- Create: `prompts/s1/creative_directions/v1.md`
- Modify: `prompts/s2/script/v1.md`
- Modify: `prompts/s3/storyboard/v1.md`
- Modify: `tests/test_prompts/test_static_scan.py`

**Interfaces:**
- 各模板遵循 YAML front matter 规范（`id`, `version`, `description`, `variables`）。
- `s0.brief_complete`: 变量 `[context_json]`，引导 LLM 根据产品卖点与受众补全 Brief 缺失字段，补全项列入 `suggested_fields`。
- `s1.creative_directions`: 变量 `[context_json]`，引导 LLM 输出 $N=3$ 个结构化创意方向，符合 `CreativeDirections` Schema。
- `s2.script`: 变量 `[context_json, feedback_text]`，支持在重试时注入 `feedback_text` 事实违规列表。
- `s3.storyboard`: 变量 `[context_json, feedback_text]`，明确分镜规范。

- [x] **Step 1: 更新静态扫描测试预期的模板清单**
在 `tests/test_prompts/test_static_scan.py` 中的 `EXPECTED_TEMPLATES` 列表中加入 `("s0", "brief_complete", "v1")` 和 `("s1", "creative_directions", "v1")`。

- [x] **Step 2: 运行静态扫描测试验证失败**
`uv run pytest tests/test_prompts/test_static_scan.py`
预期: FAIL（缺少模板文件）。

- [x] **Step 3: 创建并更新提示词模板**
创建 `prompts/s0/brief_complete/v1.md` 和 `prompts/s1/creative_directions/v1.md`，优化 `prompts/s2/script/v1.md` 与 `prompts/s3/storyboard/v1.md`，保证无语法错误且正文非空。

- [x] **Step 4: 运行静态扫描测试验证通过**
`uv run pytest tests/test_prompts/test_static_scan.py`
预期: PASS（所有期望模板存在，且 `app/**/*.py` 中无任何硬编码提示词标记）。

---

### Task 3: 确定性事实检查引擎（FactCheck Engine）

**Files:**
- Create: `app/stages/fact_check.py`
- Create: `tests/test_fact_check.py`

**Interfaces:**
- `check_script_facts(script: Script, brief: Brief, product: ProductProfile, compliance: ComplianceRules, asset_versions: dict[str, int] | None = None) -> FactCheckReport`
  - 检查项 1：`claimable_source_ref` 检查。每个段落若有 `selling_point_ref`，验证其必须存在且 `claimable == True`；其 `source_ref` 列表不能为空，每个 `SourceRef` 的 `field` 必须指向 `selling_points.<id>`。违规记为 ERROR。
  - 检查项 2：`compliance_words` 检查。台词与字幕逐段扫描 `compliance.banned_words`（ERROR）与 `compliance.exaggeration_words`（WARN）；扫描对应卖点自带的 `forbidden_phrases`（ERROR）。
  - 检查项 3：`evidence_support` 检查。有主张声明的段落，对应卖点 `evidence` 必须非空且有效。
  - 检查项 4：`duration_deviation` 检查。脚本 `total_duration_s` 与 `brief.duration_target_s` 偏差绝对值若超过 $10\%$，输出 WARN。

- [x] **Step 1: 编写事实核查引擎单测**
在 `tests/test_fact_check.py` 中编写以下测试用例：
1. 正常合法脚本返回 `passed=True`, `total_errors=0`。
2. 引用不可主张（`claimable=false`）卖点，返回 `FACT_UNCLAIMABLE_SELLING_POINT` 错误。
3. 缺失 `source_ref` 或指向不存在字段，返回 `FACT_INVALID_SOURCE_REF` 错误。
4. 包含 `banned_words` 返回 `COMPLIANCE_BANNED_WORD` 错误；包含 `exaggeration_words` 返回警告。
5. 包含卖点自带的 `forbidden_phrases` 返回 `SELLING_POINT_FORBIDDEN_PHRASE` 错误。
6. 总时长偏差 $>10\%$ 返回 `DURATION_DEVIATION_EXCEEDED` 警告。

- [x] **Step 2: 运行测试验证失败**
`uv run pytest tests/test_fact_check.py`
预期: FAIL（`app/stages/fact_check.py` 尚未实现）。

- [x] **Step 3: 实现 `check_script_facts` 函数**
在 `app/stages/fact_check.py` 中实现确定性核查逻辑，构建结构化 `FactCheckIssue` 列表并返回 `FactCheckReport`。

- [x] **Step 4: 运行测试验证通过**
`uv run pytest tests/test_fact_check.py`
预期: PASS。

---

### Task 4: 离线 MockLLM 增强与 S0～S3 真实 Runner 实现

**Files:**
- Modify: `app/providers/mock/llm.py`
- Modify: `app/stages/base.py`
- Create: `app/stages/s0_brief.py`
- Create: `app/stages/s1_creative.py`
- Create: `app/stages/s2_script.py`
- Create: `app/stages/s3_storyboard.py`
- Modify: `app/stages/builtins.py`
- Create: `tests/test_stages_text.py`
- Create: `tests/test_storyboard_constraints.py`

**Interfaces:**
- `app/stages/base.py`:
  - `StageContext` 补充方法：
    - `get_provider(capability: str) -> Any`（自动解析并装配 ProviderRuntime）
    - `read_upstream_json(stage_key: str, slot: str) -> dict[str, Any]`
    - `get_project_asset_library() -> AssetLibrary`
- `app/providers/mock/llm.py`:
  - 增强 `MockLLM`:
    - 当 schema 为 `Brief` 时，根据上下文确定性补全缺失字段并记录 `suggested_fields`。
    - 当 schema 为 `CreativeDirections` 时，根据 Brief 与 Audience 痛点确定性生成 3 个选项。
    - 当 schema 为 `Script` 时，严格根据 `claimable=true` 卖点填充合法 `source_ref`；支持 `inject_violations` 注入违禁词或不可主张卖点。
    - 当 schema 为 `Storyboard` 时，匹配可用录屏素材生成真实片段建议 span，并为 AI 镜头追加负向提示词。
- `s0_brief_runner(ctx: StageContext) -> StageResult`:
  - 校验 Brief 事实边界；若有未填项调用 LLM 补全；输出 slot `"brief"`。
- `s1_creative_runner(ctx: StageContext) -> StageResult`:
  - 结合 Brief 与受众资产生成 3 个方向；输出 slot `"creative_angles"`。
- `s2_script_runner(ctx: StageContext) -> StageResult`:
  - 生成脚本并执行 `check_script_facts`；若存在 error 且重试次数 $<2$，带违规反馈自动向 LLM 发起重试；重试耗尽若仍有违规，带 `FactCheckReport` 依然落地；输出 slots `["script", "fact_check_report"]`。
- `s3_storyboard_runner(ctx: StageContext) -> StageResult`:
  - 生成分镜；执行双层约束校验：
    1. Schema 强校验（`ui_visible` 与 `source_type` 互斥）；
    2. Stage 业务校验：AI 镜头强制拼装负向提示词；素材必须有明确授权；1:n 时间轴顺序覆盖。
    输出 slot `"storyboard"`。
- `app/stages/builtins.py`:
  - 更新 S0/S1/S2/S3 的 runner 为真实函数；更新 S2 的 `output_slots = ["script", "fact_check_report"]`。

- [x] **Step 1: 编写分镜强约束与时间轴映射单测**
在 `tests/test_storyboard_constraints.py` 中编写单测：
1. `ui_visible=True` 且 `source_type="ai_generated"` 必须被拒绝（Schema 校验报错）。
2. `source_type="ai_generated"` 且 `ui_visible=False`，自动追加负向提示词并校验通过。
3. 引用 `license_status="unknown"` 的素材必须被业务规则拒绝。
4. 验证时间轴 1:n 映射：每个脚本段必须被至少 1 个分镜覆盖，且分镜顺序与段落严格单调递增。

- [x] **Step 2: 编写 S0~S3 阶段 Runner 集成单测**
在 `tests/test_stages_text.py` 中编写单测：
1. S0: 缺省字段自动补全，生成 `Brief` 且标记 `suggested_fields`。
2. S1: 产出 3 个结构化创意方向。
3. S2: 正常生成结构化脚本并通过事实核查；在 MockLLM 注入违规时，捕获重试行为并验证反馈注入。
4. S3: 产出合法分镜与真实录屏片段匹配建议。

- [x] **Step 3: 运行测试验证失败**
`uv run pytest tests/test_storyboard_constraints.py tests/test_stages_text.py`
预期: FAIL。

- [x] **Step 4: 实现 MockLLM 增强与 S0~S3 Runner**
1. 升级 `app/providers/mock/llm.py`。
2. 在 `app/stages/base.py` 中增加便捷上下文获取方法。
3. 实现 `app/stages/s0_brief.py`, `s1_creative.py`, `s2_script.py`, `s3_storyboard.py`。
4. 在 `app/stages/builtins.py` 中装配各阶段 Runner 与更新 S2 输出槽位。

- [x] **Step 5: 运行测试验证通过**
`uv run pytest tests/test_storyboard_constraints.py tests/test_stages_text.py`
预期: PASS。

---

### Task 5: 创意方向选择与分支派生（Variant Run）

**Files:**
- Modify: `app/services/review.py`
- Modify: `app/cli/main.py`
- Create: `tests/test_variant_run.py`

**Interfaces:**
- `ReviewService.select_creative_option(run_id: str, selected_option_ids: list[str]) -> list[str]`:
  - 校验 S1 当前处于 `awaiting_review` 状态。
  - 若 `len(selected_option_ids) == 1`:
    - 更新 S1 产物中的 `selected_option_ids = [selected_option_ids[0]]`，生成新版本或保存选择，返回 `[run_id]`。
  - 若 `len(selected_option_ids) == 2`:
    - 当前 `run_id` 锁定第 1 个方向。
    - 派生新 Run `run_b`（`variant_of_run_id = run_id`）。
    - 将 S0（`brief`）与 S1（`creative_angles`）的产物行与 active version 复制到 `run_b`（相同 blob，新建 `artifact` 与 `artifact_version`，添加跨 Run `lineage_edge` 父子指针）。
    - `run_b` 中的 S1 产物锁定第 2 个方向。
    - 为 `run_b` 创建 S0（`approved`）与 S1（`approved`）的 `stage_run` 记录。
    - 返回 `[run_id, branch_run_id]`。
- CLI:
  - 增加/更新 `vp review select <run_id> S1 --option <id> [--option <id2>]` 命令。

- [x] **Step 1: 编写 Variant Run 分支派生单测**
在 `tests/test_variant_run.py` 中测试：
1. 单选方向 1：主 Run 状态正常推进，`selected_option_ids` 包含选定 ID。
2. 双选方向 1 与方向 2：主 Run 锁定方向 1，成功创建 `run_b`；验证 `run_b.variant_of_run_id == run_a.id`；验证 S0/S1 产物与血缘跨 Run 连通；验证 `run_b` 能直接从 S2 开始独立推进。

- [x] **Step 2: 运行测试验证失败**
`uv run pytest tests/test_variant_run.py`
预期: FAIL。

- [x] **Step 3: 实现 `select_creative_option` 与 CLI 联动**
在 `app/services/review.py` 中实现分支复制与血缘连通逻辑；在 `app/cli/main.py` 的 `review_app` 中补充 `select` 命令。

- [x] **Step 4: 运行测试验证通过**
`uv run pytest tests/test_variant_run.py`
预期: PASS。

---

### Task 6: CLI 与端到端闭环走查

**Files:**
- Create: `tests/test_e2e_stages_text.py`
- Modify: `tests/test_cli_orchestration.py`

**Interfaces:**
- 端到端走查场景：
  1. `vp run create --project FlowNote --brief brief.json`: 启动流水线。
  2. S0 自动校验补全并通过。
  3. S1 生成 3 个创意方向，暂停在 `awaiting_review`。
  4. 使用 `vp review select` 选定方向并推进。
  5. S2 自动生成真实脚本并通过事实检查，产生 `script` 与 `fact_check_report` 槽位。
  6. 验证对 S2 脚本执行 `vp review edit --file modified_script.json` 触发版本递增（v1 -> v2）。
  7. 验证 `vp stage diff <run_id> S2 --v1 1 --v2 2` 输出差异对比。
  8. S3 生成分镜计划并通过强约束校验，产生合法分镜。

- [x] **Step 1: 编写 CLI 端到端真实业务产物走查单测**
在 `tests/test_e2e_stages_text.py` 中模拟上述完整 CLI 交互与编排推进流程，断言真实生成的 JSON 结构和业务字段。

- [x] **Step 2: 运行测试验证**
`uv run pytest tests/test_e2e_stages_text.py tests/test_cli_orchestration.py`
预期: PASS。

- [x] **Step 3: 执行全套回归测试**
运行:
`uv run pytest tests/test_fact_check.py tests/test_storyboard_constraints.py tests/test_stages_text.py tests/test_variant_run.py tests/test_e2e_stages_text.py tests/test_e2e_orchestration.py tests/test_prompts/`
预期: 全部 PASS，0 失败。

---

## Cursor 执行指引 (Execution Instructions for Cursor)

1. **工作模式**：以 TDD 为核心原则，每个 Task 严格按照 `Step 1 (编写测试) -> Step 2 (验证失败) -> Step 3 (编写实现) -> Step 4 (验证通过)` 进行。
2. **环境要求**：使用 `uv run pytest` 执行测试，确保无需联网、无需外部 API Key 即可全绿。
3. **不可违背的设计红线**：
   - 严禁在 `app/` 代码内出现任何包含提示词标识符的硬编码字符串（`tests/test_prompts/test_static_scan.py` 必须持续通过）。
   - 分镜设计必须严格遵循双层校验，绝不生成 APP 界面，AI 镜头强制追加负向提示词。
   - S2 必须输出两个槽位：`script` 和 `fact_check_report`。
4. **提交标准**：每完成一个 Task，确保该 Task 对应的单元测试完全通过后再进入下一个 Task。
