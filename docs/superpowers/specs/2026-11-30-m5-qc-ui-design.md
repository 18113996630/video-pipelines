# M5 质检与审核界面（S6/S7/S8、Web UI 与看板）设计规范

- 日期：2026-11-30
- 基线：`main` @ `901176b`（M0–M4 已合并）
- 上位设计：`docs/phase1-design.md`（§5.2–5.3、§7 S6–S8、§8.1–8.2、§9、§10.4、§11、§13 M5、§14）

---

## 1. 目标与已确认边界

### 1.1 里程碑目标
补齐阶段一半自动视频生产流水线的后段闭环与本地审核工作台：
1. **S6 自动质检与证据链**：插件式质检注册框架 `app/qc/`，实现 6 项检查（`specs` / `subtitle_asr` / `subtitle_style` / `frame_ocr` / `visual_vlm` / `compliance`），产出真实抽帧截图与时间戳证据链，并支持新增质检项零核心改动。
2. **S7 导出与全血缘 Manifest**：成品拷贝、FFmpeg 抽帧封面、`manifest.json` 导出到 `data/exports/<run_id>/`，利用 SQLite 递归 CTE 物化全链路不可变版本树与审核/成本/许可清单。
3. **S8 效果数据录入与 CSV 回填**：支持表单手工录入与整批事务校验的 CSV 导入，写入 `metric_record` 表并自动快照 Run 上游创意/受众/卖点维度，支持在 Run 完成后随时追加回填。
4. **异步执行器与审核 Web UI**：`Executor` 协议 + SQLite 持久化任务队列（`vp serve` 内嵌守护 Worker 线程 + `vp worker` 独立入口），FastAPI + Jinja2 + 本地静态 HTMX（5s 轮询）实现全量审核页面与 `/dashboard` 指标看板。

### 1.2 已确认设计决策（2026-11-30 Brainstorming）
| # | 决策点 | 结论 |
|---|---|---|
| D1 | S7 关卡与 S8 生命周期 | 保持 `S7.gate_required=False`、`output_slots=["final_video", "manifest"]`，S6 人工审批通过即视为终审放行并自动推进 S7 落盘导出、S8 默认收口，Run 标记 `completed`；Run 完成后仍支持随时通过 S8 表单 / CSV / CLI 追加录入指标并更新 `metrics_data` 版本。 |
| D2 | S6 质检判定与放行策略 | 检查项按严重度分级为 `pass` / `warn` / `fail`；无论 `overall` 为何状态，S6 均停在 `awaiting_review`。若 `overall == "fail"`，CLI（`--force`）与 Web UI 需显式二次确认方可强行 `approve`（记 `QC_FORCE_APPROVED` 事件）。 |
| D3 | Web UI 异步执行与轮询 | Web UI 提交创建 Run / 审批推进 / 重生成 / 重跑操作时向 SQLite 队列异步入队，`vp serve` 内嵌单后台 Worker 线程消费（支持 `lease_expires_at` 崩溃恢复），`/runs/{id}` 通过 HTMX 每 5s 轮询状态卡片；CLI 保持同步执行能力。 |
| D4 | 阶段详情页编辑深度 | 核心阶段提供专属结构化交互（S0 表单、S1 方向勾选与 Run B 派生跳转、S2 逐段编辑+实时事实核查展示、S3 镜头表调整、S4 候选播放/选片/上传/局部重生成、S5 双版本对比播放），全阶段同时保留 Pydantic 校验的 JSON 编辑器兜底与版本回滚。 |
| D5 | S7 导出物与 S8/看板口径 | S7 在 `data/exports/<run_id>/` 输出 `final.mp4`、`covers/cover_*.png`、`manifest.json`；S8 CSV 必填 `run_id, platform, date`，全量校验通过后整批事务提交；`/dashboard` 用只读 SQL 聚合回答 §10.4 四问与 QC 失败率、Run 汇总、S8 指标汇总。 |

---

## 2. 总体架构与模块职责

```text
app/
├── qc/                        # 新增：S6 插件式质检框架
│   ├── __init__.py
│   ├── base.py                # QCContext（共享抽帧/转写/OCR 缓存）、CheckDef
│   ├── registry.py            # QCRegistry、@register_check、pkgutil 自动发现
│   ├── runner.py              # run_qc() 统一抽帧、调度插件、汇总 QCReport
│   └── checks/
│       ├── __init__.py
│       ├── specs.py           # ffprobe 规格 vs 平台 profile & 目标时长偏差
│       ├── subtitle_asr.py    # ASR 转写 vs Script 台词逐段对齐（含 Mock 适配）
│       ├── subtitle_style.py  # ASS 几何安全区、行数/字宽、乱码、CTA 遮挡检查
│       ├── frame_ocr.py       # 抽帧 OCR 乱码扫描
│       ├── visual_vlm.py      # VLM 畸变/画面一致性评分 + 抽帧证据映射
│       └── compliance.py      # 违禁词/夸大词/许可状态/AI 元数据与角标检查
├── orchestrator/              # 新增：Executor 抽象与 SQLite 队列 Worker
│   ├── __init__.py
│   ├── executor.py            # Executor Protocol、SyncExecutor、QueueExecutor
│   └── worker.py              # SQLiteWorker（消费 job、lease 续租与过期恢复）
├── services/
│   ├── export.py              # 新增：ExportService（S7 导出、封面抽帧、血缘树物化）
│   ├── metrics.py             # 新增：MetricsService（S8 表单/CSV 校验与入库）
│   ├── dashboard.py           # 新增：DashboardService（SQL 聚合四问 + QC/Run/Metrics）
│   ├── review.py              # 扩展：S6 fail --force 守卫、confirm_reuse、rollback_version、edit_payload
│   └── orchestrator.py        # 扩展：S7/S8 真实执行兼容、与 Executor 协同
├── stages/
│   ├── models.py              # 新增：QCEvidence, QCCheckResult, QCReport, ExportVideoBundle, ExportManifest, MetricEntry, MetricsBatch
│   ├── s6_qc.py               # 新增：S6 runner
│   ├── s7_export.py           # 新增：S7 runner
│   ├── s8_metrics.py          # 新增：S8 runner
│   └── builtins.py            # 替换 S6/S7/S8 placeholder runner
└── api/                       # 新增：FastAPI + Jinja2 + HTMX 本地工作台
    ├── __init__.py
    ├── app.py                 # create_app()、lifespan 管理 Worker、异常映射
    ├── deps.py                # 共享 DB / Store / Services / Worker 依赖注入
    ├── routes/
    │   ├── runs.py            # /runs、/runs/{id}、/runs/{id}/partial、阶段详情与操作
    │   ├── qc_export.py       # /runs/{id}/qc、/runs/{id}/export
    │   ├── metrics_dash.py    # /metrics、/dashboard
    │   ├── assets.py          # /assets 浏览与上传
    │   └── media.py           # /media/{scope}/{relpath} 安全白名单视频/图片/音频响应
    ├── templates/             # Jinja2 全页模板与 HTMX partial 片段
    └── static/                # htmx.min.js（本地离线副本）+ style.css
```

---

## 3. 核心数据契约（`app/stages/models.py`）

1. **`QCEvidence`**：
   - `t_s: float | None = None`
   - `frame_path: str | None = None`（真实存在的文件路径，位于 `data/media/<run_id>/s6/attempt_<n>/frame_<t>.png`）
   - `detail: dict[str, Any] = Field(default_factory=dict)`
2. **`QCCheckResult`**：
   - `check_id: str`
   - `category: Literal["specs", "subtitle", "visual", "compliance"]`
   - `status: Literal["pass", "warn", "fail"]`
   - `score: float | None = None`
   - `message: str`
   - `evidence: list[QCEvidence] = Field(default_factory=list)`
3. **`QCReport`**：
   - `video_path: str`
   - `video_blob_sha: str`
   - `extracted_frames: list[str] = Field(default_factory=list)`
   - `checks: list[QCCheckResult] = Field(default_factory=list)`
   - `overall: Literal["pass", "warn", "fail"] = "pass"`（由 validator 自动归约：含 `fail` 则 `fail`，否则含 `warn` 则 `warn`，否则 `pass`）
   - `summary: dict[str, int] = Field(default_factory=dict)`（`{"pass": ..., "warn": ..., "fail": ...}`）
4. **`ExportVideoBundle`**（S7 `final_video` 槽位）：
   - `export_dir: str`
   - `video_path: str`
   - `video_blob_sha: str`
   - `cover_candidates: list[str] = Field(default_factory=list)`
   - `manifest_path: str`
   - `specs: VideoSpecs`
5. **`ExportManifest`**（S7 `manifest` 槽位 & `manifest.json`）：
   - `run_id: str`
   - `project_id: str`
   - `project_name: str`
   - `exported_at: str`
   - `ai_label_declared: bool = True`
   - `platform: str`
   - `video_path: str`
   - `video_blob_sha: str`
   - `cover_candidates: list[str]`
   - `script_version: int`
   - `storyboard_version: int`
   - `asset_sources: list[dict[str, Any]]`（含 `asset_id` / `kind` / `version` / `license_status` / `authorization_note` / `file_ref`）
   - `model_calls: list[dict[str, Any]]`（含 `id` / `provider` / `model` / `prompt_template_id` / `prompt_template_version` / `cost_cny` / `cache_hit`）
   - `reviews: list[dict[str, Any]]`
   - `lineage_tree: dict[str, Any]`（从 S5 `composed_video` 向上递归物化的全血缘 DAG 树，含上游产物版本与 `asset_version`）
   - `total_cost_cny: float`
6. **`MetricEntry` & `MetricsBatch`**（S8 `metrics_data` 槽位）：
   - `MetricEntry`：`id`, `run_id`, `video_artifact_id`, `video_version`, `platform`, `date`（`YYYY-MM-DD`）, `impressions`, `play_3s_rate`, `completion_rate`, `ctr`, `conversions`, `spend_cny`, `variables_snapshot`。
   - `MetricsBatch`：`total_records: int`, `records: list[MetricEntry]`。

---

## 4. 关键机制设计

### 4.1 S6 质检插件框架与各检查项边界
- **统一抽帧与缓存**：`run_qc` 在 `data/media/<run_id>/s6/attempt_<n>/` 下按均匀采样点抽取 `QCConfig.sample_frame_count`（默认 5）张 PNG，命名严格遵循 `app/core/media.py` 的 `frame_<t_s:.3f>.png`，确保 `frame_timestamp()` 可逆解析精确时间戳。`QCContext` 懒加载并缓存 `ASRProvider.transcribe(final_path)` 与 `OCRProvider.read(frames)` 结果，避免 `subtitle_asr` / `frame_ocr` / `compliance` 重复调用 Provider。
- **插件自动发现**：`QCRegistry.discover("app.qc.checks")` 通过 `pkgutil.iter_modules` 导入所有检查模块，外部或测试只需用 `@register_check(...)` 注册即可被 `run_qc` 自动执行，无需修改 `runner.py` 或 `s6_qc.py`。
- **6 项检查边界**：
  - `specs`：以 `probe_video_specs(final_path)` 实测宽高/比例/FPS/时长/码率/大小/编码与 `ComplianceRules.platform_profiles[brief.platform]` 及 `Settings.output` 对照；超平台硬限或编解码缺失记 `fail`，仅超出 `duration_tolerance_pct`（±10%）记 `warn`。
  - `subtitle_asr`：将 `Script` 拼装为参考文本；若当前使用默认 `MockASR` 且返回其内置占位文本（`"模拟转写段落一"`/`"模拟转写段落二"`），校验转写覆盖时长有效即返回 `pass`；否则逐段计算 `SequenceMatcher` 相似度并按 `asr_fail_similarity` (0.5) / `asr_warn_similarity` (0.85) 判定，输出差异段与时间戳证据。
  - `subtitle_style`：读取 `compose_plan.subtitle_ass_path`，解析所有 `Dialogue:` 事件与 `Style:` 定义，校验行数 `<= max_subtitle_lines`、每行字数 `<= subtitle_style.max_chars_per_line`、垂直安全区与 CTA 重叠、无乱码符号；有问题的行附最近截图路径与 `t_s`。
  - `frame_ocr`：对 `OCRProvider.read(frames)` 结果扫描乱码特征（`???`、`\ufffd`、连续异常符号），命中记 `fail` 并附精确 `t_s` 与 `frame_path`。
  - `visual_vlm`：通过 `PromptManager.render("common.vlm_question", {})` 渲染提示词（严禁硬编码提示词），调用 `VLMProvider.inspect(frames, question, context=CallContext(...))`。`score < vlm_fail_score`（0.6）记 `fail`；`score < vlm_warn_score`（0.8）或存在 `issues` 记 `warn`；将每个 `VLMIssue.t_s` 映射至最近真实抽帧路径。
  - `compliance`：合并扫描 `Script` 台词与 `OCR` 文本中的 `banned_words` / `selling_point.forbidden_phrases`（`fail`）和 `exaggeration_words`（`warn`）；核对 `AssetBundle.selections` 及 `Storyboard.bgm_ref` 对应素材的 `license_status != "unknown"`（`fail`）；核对平台 profile 的 `ai_label_metadata`（要求 `compose_plan.ai_label_declared=True`）及 `ai_label_visible`（默认 `False`，开启时检查 `overlays` 是否存在可见角标）。
- **人工审批守卫**：`ReviewService.approve(..., force: bool = False)` 对 `stage_key == "S6"` 检查最新 `qc_report` 的 `overall`，若为 `"fail"` 且 `force=False` 则抛出 `IllegalTransitionError`；`force=True` 时放行并记录 `EventType.QC_FORCE_APPROVED`。

### 4.2 S7 导出与全血缘物化
- `ExportService.export_run(run_id, out_dir=None)`：
  1. 校验 S5 `composed_video`（及可选 S6 `qc_report`）存在；创建导出目录（默认 `data/exports/<run_id>/`）。
  2. 复制 `final.mp4` 至导出目录，计算校验 sha256；按 `QCConfig.cover_fractions`（`[0.1, 0.5, 0.85]`）调用 `extract_frame` 生成 3 张封面图 `covers/cover_1.png..3.png`。
  3. 用 SQLite 递归 CTE（`WITH RECURSIVE`）从 `composed_video` 产物向上遍历 `lineage_edge`，构建包含上游 `artifact`/`asset` 节点的递归 `lineage_tree`，汇总去重后的 `asset_sources`（含 `license_status`）、`model_call` 记录（及 `total_cost_cny`）与 `review` 审计记录。
  4. 写出 `manifest.json` 并记录 `EventType.EXPORT`；当通过 `s7_export_runner` 执行时，产出 `final_video` 与 `manifest` 两个产物槽位。

### 4.3 S8 指标回填与看板 SQL
- **S8 指标写入**：`MetricsService.ingest_entries(entries)` 校验 `run_id`、视频产物版本（未传时自动绑定该 Run 最新导出或合成版本）、`YYYY-MM-DD` 日期、非负数值、`[0.0, 1.0]` 比率，自动从 Run 活跃 `Brief` / `CreativeDirections` / `Script` 抽取 `variables_snapshot`（`hook_type`, `audience_ref`, `scene_ref`, `selling_point_refs`, `platform`, `goal`），在单个 `db.transaction()` 内写入 `metric_record` 表、记录 `EventType.METRIC_INGEST`，并向 S8 `metrics_data` 槽位追加新不可变版本（Run 已 `completed` 或 S8 已 `approved`/`skipped` 均可正常追加）。
- **CSV 校验**：`import_csv` 先逐行解析并收集全部行级错误（行号+列名+原因），全部合法才执行整批事务入库；支持百分号格式（如 `"3.5%" -> 0.035`）与空可选字段。
- **看板统计（`DashboardService`）**：纯 SQL 聚合（不改动写表），返回：
  - `stage_cost_ranking`（按阶段 `SUM(cost_cny)` / `AVG(cost_cny)` / `cache_hits` / `calls`）
  - `stage_duration_ranking`（按阶段已完结 `stage_run` 平均/累计耗时秒数）
  - `stage_quality_stats`（各阶段首次一次通过率 `first_pass_rate`、驳回率 `reject_rate`、重跑次数）
  - `rejection_reasons`（`review` 表 `action='reject'` 的 `reason_code` 分布直方图）
  - `qc_check_stats`（各 `check_id` 的 `pass/warn/fail` 次数与失败率）
  - `run_summaries`（Run 级总成本、总耗时、状态、是否已导出）与 `metrics_summary`（各 Run/平台曝光、点击、转化、花费汇总）。

### 4.4 `Executor` 与 `SQLiteWorker`
- 复用现有 `job` 表（`sub_key="__advance__"` 或 `f"__rerun__:{from_stage}"`，外键绑定到目标 Run 的最新 `stage_run_id`）及 `stage_run.lease_owner` / `stage_run.lease_expires_at`：
  - `QueueExecutor.submit_advance(run_id)` 与 `QueueExecutor.submit_rerun(run_id, from_stage)` 在事务内向 `job` 插入排队任务并记 `EventType.JOB_ENQUEUED`。
  - `SQLiteWorker.run_once()`：先回收过期 `lease_expires_at < now` 的 `running` 阶段（按 §8.1 规则 5：`running -> pending`，记 `EventType.JOB_RECOVERED`），再领取一条 `queued` 且 `available_at <= now` 的流水线任务执行 `PipelineOrchestrator.advance_run()`（或 `rerun_from()`），失败按指数退避更新 `available_at`（最多 `retry.max_attempts` 次）。
  - `vp serve` 通过 FastAPI `lifespan` 启停单守护线程运行 `SQLiteWorker`；`vp worker` 提供独立进程消费循环。

### 4.5 FastAPI + Jinja2/HTMX 审核 UI 与安全边界
- **无外网依赖**：`app/api/static/htmx.min.js` 与 `style.css` 本地打包随库提供。
- **媒体安全路由**：`/media/{scope}/{relpath:path}` 仅开放 `artifacts` / `media` / `exports` / `assets` 四个白名单根目录，使用 `Path.resolve().is_relative_to(allowed_root)` 严防路径穿越，并支持视频/音频的 HTTP `Range`（`206 Partial Content`）以便前端点击 QC 时间戳即时 `video.currentTime = t_s` 跳转定位。
- **核心页面**：
  - `/runs`（Run 列表 + 创建表单）
  - `/runs/{id}` & `/runs/{id}/partial`（8 态彩色流水线卡片 + 5s HTMX 轮询 + 成本/耗时 + stale 影响面提示 + 一键从某阶段重跑）
  - `/runs/{id}/stages/{key}`（输入/输出、渲染后提示词、模型调用表、版本列表与文本/JSON unified diff、通用审核操作 + S0–S5 专属交互与结构化编辑 + JSON 兜底编辑 + 版本回滚 + stale 确认复用）
  - `/runs/{id}/qc`（`QCReport` 检查表 + `<video>` 播放器 + 点击时间戳 `t_s` 跳转 + 证据帧缩略图 + 通过/驳回操作区）
  - `/runs/{id}/export`（成品视频播放/下载 + 3 张封面预览下载 + `manifest.json` 展示与下载 + 血缘树摘要）
  - `/metrics`（单条录入表单 + CSV 上传与行级错误展示 + 已录入列表）
  - `/dashboard`（四问指标卡 + QC 失败率 + Run 成本耗时表 + S8 指标汇总）
  - `/assets`（资产库浏览 + 素材上传同步写入 `media.yaml`、DB 版本与下游 stale 传播）。

---

## 5. 测试与验收映射（对应 §14）

| 验收项 | 覆盖测试 |
|---|---|
| 质检插件零核心改动扩展 | `tests/test_qc/test_qc_registry.py`（注册自定义检查项并自动执行） |
| S6 全检查项 + 真实抽帧证据文件存在 | `tests/test_qc/test_qc_checks.py`、`tests/test_qc/test_s6_runner.py`（断言 `evidence[].frame_path` 文件存在且可解析时间戳、`force` 审批守卫） |
| S7 全链路血缘物化与 manifest 导出 | `tests/test_export.py`（断言 `final.mp4`、`covers/cover_*.png`、`manifest.json` 中 `lineage_tree`/`asset_sources`/`model_calls`/`reviews`/`ai_label_declared`） |
| S8 表单/CSV 校验与事后回填 | `tests/test_metrics.py`（断言行级错误拒绝全批回滚、`variables_snapshot` 自动填充、Run 完成后回填更新 `metrics_data`） |
| 看板四问 SQL 聚合 | `tests/test_dashboard.py`（构造多 Run/成本/耗时/驳回/QC 样本验证四问结果） |
| 异步 Worker 排队与 Lease 恢复 | `tests/test_worker.py`（`QueueExecutor` + `SQLiteWorker` 消费与过期 lease 恢复） |
| Web UI 全页面与交互走查 | `tests/test_api/`（FastAPI `TestClient` 覆盖全部页面路由、HTMX partial、S1 派生、S4 选片/上传、S6 QC 跳转与强行放行、S7 导出下载、S8 CSV 上传、`/media` 防穿越、`/dashboard`、`/assets`） |
| 静态扫描与全量离线回归 | `tests/test_prompts/test_static_scan.py`、`uv run pytest` 全量通过 |
