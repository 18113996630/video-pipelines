# 里程碑进度

入库进度摘要。详细执行台账（逐任务 Ruling / 评审逐条记录）在本地 `.superpowers/sdd/<plan>/progress.md`（gitignore，不入库）。

## M0 骨架 — 已完成（2026-11-27）

- 存储（SQLite WAL + blob store + 迁移）、配置（config.toml + config.local.toml + 环境变量）、资产库、日志事件、CLI 骨架。
- 两轮独立代码评审通过；44 tests。
- 计划：`docs/plans/2026-11-27-m0-skeleton.md`。

## M1 适配层 — 已完成（2026-11-27）

交付物：

- 6 个 Provider Protocol（`app/providers/base.py`）：LLM / VideoGen / TTS / VLM / ASR / OCR。
- 全离线 Mock（`app/providers/mock/`，仅依赖 ffmpeg）：MockLLM 确定性合法 JSON（正确 source_ref、可注入违规）；MockVideoGen 纯 lavfi 渐变真实 mp4（绝不类 UI）；MockTTS 正弦/静音按中文语速估时长；VLM 证据截图真实抽帧。
- AgyCliLLMProvider 真实示例（`app/providers/agy_cli/`）：stream-json stdin + `--json-schema` + 价格表估算费用；本机实测 claude-sonnet-4-6 调用成功。
- 版本化提示词（`prompts/` + PromptManager）：YAML front matter + Jinja2 StrictUndefined；调用记录模板 id/version/文件 sha256/渲染全文；AST 静态扫描禁止代码硬编码提示词。
- model_call 全量记录 + 设计 §5.3 幂等缓存：键不含 artifact_id、列表排序、含 json_schema_sha256；命中复用 blob、费用 0；毒条目自愈。
- Provider 注册表 + 每阶段覆写 + 统一运行时（超时 / 指数退避 / model_call 记录 / 密钥脱敏 processor）。
- `scripts/export_schemas.py` → `schemas/`（8 个 JSON Schema）；`vp provider smoke`；`docs/provider-integration.md` 接入指南。

验证：

- `uv run pytest` → 163 passed。
- `uv run vp provider smoke` → 8 model_call / 8 缓存命中 / ¥0；ffprobe 实测 h264 1080x1920 3.0s mp4 + pcm_s16le 1.333s wav。
- 无任何 API Key 时全 Mock 可跑。

评审：三轮独立评审（Halley × 2 + Nash × 1），全部 Critical / Important / Minor 修复并补回归；终轮收口。

已知延后项（台账在案）：

- edge-tts 真实 TTS 实现 → M4（pyproject 已声明可选 extra）。
- `registry.get` 类型 `@overload` → M2。
- 瞬时超时不重试（避免遗弃 worker 并发重试 / 重复计费）→ M2 job 队列退避重投承接。
- 视频 / ASR / OCR / VLM 真实适配器 → 仅接入文档，见 `docs/provider-integration.md`。

## M2 编排核心 — 已完成（2026-11-28）

交付物：

- **19 态转移规则引擎与状态机守卫**（`app/core/state_machine.py`）：
  - 严格定义 8 种 `StageStatus` 与 3 种 `RunStatus`。
  - 10 种驳回原因代码枚举（`RejectReasonCode`）。
  - 表 8.1 规范 19 态合法跃迁规则表与守卫函数（上游全 approved 且未 stale、active version、驳回目标与原因码、可选跳过等）。
  - 非法跃迁拦截抛出 `IllegalTransitionError` 并记录审计事件。
- **阶段定义协议与 S0~S8 骨架插件**（`app/stages/`）：
  - `StageDef` 声明输入输出、顺序、审核关卡（`gate_required`）与可选性（`optional`）。
  - 自动注册表机制（`StageRegistry`）与 S0~S8 内置阶段骨架（`BUILTIN_STAGES`）。
- **血缘 DAG 追踪与 Stale 级联传播服务**（`app/services/lineage.py`）：
  - 基于 SQLite 递归 CTE（`WITH RECURSIVE`）实现毫秒级下游影响面计算与多代血缘追踪。
  - 支持 `cascade_stale` 级联标脏产物与状态流转（approved/awaiting_review → stale），记录 `STALE_MARKED` 事件。
- **人工审核服务**（`app/services/review.py`）：
  - 原子事务（Savepoint Transaction）封装通过（`approve`）、驳回回退（`reject`）、产物编辑（`edit`）与重生成（`regenerate`）。
  - 人工编辑产物生成不可变新版本并完整继承上游血缘（`lineage_edge`）。
  - 严密记录 `review` 表审计日志与全链路 `trace_id` 事件。
- **纯同步流水线执行引擎**（`app/services/orchestrator.py`）：
  - `PipelineOrchestrator` 实现同步调度驱动、`auto_advance` 自动顺次执行与关卡暂停机制。
  - 遇到 `gate_required=True` 暂停在 `awaiting_review`；免关卡阶段自动流转至通过。
  - 支持从任意阶段显式重跑（`rerun_from`）与流水线全阶段达成时 Run 状态归口 `completed`。
- **完整 CLI 命令套件**（`app/cli/main.py`）：
  - `vp run`：`create`（支持 `--brief`、`--project`、`--no-auto-advance`）、`list`、`status`。
  - `vp stage`：`list`、`run`、`show`、`diff`（统一 diff 输出）。
  - `vp review`：`approve`（支持 `--note`）、`reject`（支持 `--rollback-to`、`--reason-code`、`--reason`）、`edit`（支持 `--file`）、`regenerate`（支持 `--feedback`）。
  - `vp rerun`：支持 `--from` 阶段级联重跑。
  - 细致异常捕获与友好错误提示，无未捕获原生 Python traceback。
- **端到端集成测试套件**（`tests/test_e2e_orchestration.py`）：
  - 全流程闭环走查测试：Run 创建 → S0/S1 推进暂停 → S2 驳回回退 S1 → S1 手动编辑升级 v2 → 重新通过 → 下游顺次推进至 S7/S8 → 归口 completed。
  - 严格全表审计核对：`event` 表（全事件类型与 trace_id 穿透）、`review` 表（驳回/编辑记录）、`lineage_edge` 表（DAG 连通性穿透）、`artifact_version` 表（版本与 sha256 不可变）。

验证：

- M2 单测与集成测试：`uv run pytest tests/test_e2e_orchestration.py tests/test_cli_orchestration.py tests/test_services tests/test_state_machine.py tests/test_stage_registry.py tests/test_lineage.py tests/test_stale.py tests/test_storage.py` → **133 passed** (1.02s)。
- 全量套件测试：`uv run pytest -k "not test_mock_media and not test_mock_av and not test_base and not test_smoke"` → **262 passed, 17 deselected**。
- 端到端走查 CLI 命令实测全部通过，审计记录完全闭环。

---

## M3 脚本与分镜能力 — 待启动

S1 创意方向生成 / S2 分镜脚本编写 / S3 分镜设计，接真实 LLM 适配器与事实源校验。等待确认后启动。

---

## M4 素材准备、配音与确定性合成 — 已完成（2026-11-29）

交付物：

- **S4/S5 数据契约、配置与模板**（`app/stages/models.py`、`app/core/config.py`、`app/core/media.py`、`templates/compose/vertical_9x16.json`、`schemas/`）：
  - 新增 `ShotCandidate`、`RecordingClip`、`SegmentTiming`、`VoiceoverTrack`、`ShotSelection`、`AssetBundle`（S4 `asset_bundle`）以及 `TimelineItem`、`OverlaySpec`、`AudioMixSpec`、`ComposePlan`、`VideoSpecs`、`ComposedVideo`（S5 `composed_video`）。
  - 新增 `ComposeConfig` 与 `EdgeTtsConfig`，新增竖屏 9:16 合成模板 `vertical_9x16.json`，并在 `app/core/media.py` 新增 `probe_video_specs` 解析视频与音频流规格。
- **子任务仓库与可选 EdgeTTS 适配器**（`app/storage/repositories.py`、`app/providers/edge_tts/`）：
  - 新增 `JobRepo` 管理 `job` 表状态（`queued`/`leased`/`done`/`failed`），支持按 `stage_run_id` 与 `sub_key` 追踪。
  - 新增可选 `EdgeTTSProvider`（`edge_tts` 未安装时保持惰性导入，不阻断离线测试）。
- **S4 素材准备与局部重生成服务**（`app/services/s4_assets.py`、`app/stages/s4_assets.py`、`app/services/review.py`）：
  - `AssetBundleService` 支持 `ai_generated` K=2 候选生成、`real_recording`/`stock`/`template` 按 `source_span` 裁剪与自动预选、按脚本分段合成并拼接连续时间轴配音（`VoiceoverTrack`）。
  - 支持单镜头/配音失败隔离、`select_shot` 选片、`upload_shot` 人工替换、`regen_shot` / `regen_voiceover` 局部重生成（不递增 `StageRun.attempt`、不自动推进下游）。
  - `ReviewService.approve` 增加 S4 审批前完整选片与无错误校验，并修复 `select_creative_option` 保留 S1 → S0 血缘边。
- **S5 确定性 FFmpeg 合成引擎**（`app/compose/`、`app/stages/s5_compose.py`）：
  - `load_compose_template`、`build_ass_subtitles`、`build_compose_plan`（以配音分段时长为准的 1:n 时间轴对齐与 `fit_mode`/`xfade` 计算）、`build_ffmpeg_args` / `execute_compose`（生成 `final.mp4` 与带预览水印 `preview.mp4` 并记录 `COMPOSE_EXECUTED` 事件）。
- **CLI 交互扩展与端到端测试**（`app/cli/main.py`、`tests/test_e2e_m4_assets_compose.py`、`tests/test_stage_registry.py`、`tests/test_e2e_orchestration.py`）：
  - 扩展 `vp review select`（兼容 S1 `--option/-o`，新增 S4 `--shot/--candidate` 与可重复 `--pick <shot_id>=<idx>`）、新增 `vp review upload`、扩展 `vp review regenerate`（支持 S4 `--shot` 与 `--voiceover` 局部重生成）。
  - 同步 `tests/test_stage_registry.py`（S4 `asset_bundle`、S5 `composed_video`）与 `tests/test_e2e_orchestration.py`（补全 `templates_dir` 与 S4 选片步骤）。

验证（离线非宿主 ffmpeg 套件，本机 `/opt/homebrew/bin/ffmpeg` 为 x86_64 架构）：

- `uv run pytest tests/test_e2e_m4_assets_compose.py -k "not real_ffmpeg" tests/test_stage_registry.py tests/test_prompts/test_static_scan.py tests/test_cli_orchestration.py` → **18 passed, 1 deselected**。
- `uv run pytest -k "not test_mock_media and not test_mock_av and not test_base and not test_smoke and not real_ffmpeg and not test_e2e_orchestration"` → **316 passed, 23 deselected**。
- 真实 `ffmpeg-full` 端到端测试（`test_e2e_m4_real_ffmpeg_s0_to_s5`、`test_compose_real_ffmpeg_end_to_end`、`test_e2e_orchestration`）需在具备原生 arm64 `ffmpeg-full`（含 `libass`/`freetype`）环境执行验收。

---

## M5 自动质检、导出、指标回填与 Web UI — 已完成（2026-11-30）

交付物：

- **S6~S8 数据契约与审核扩展**（`app/stages/models.py`、`app/core/config.py`、`app/core/events.py`、`app/services/review.py`）：
  - 新增 `QCEvidence`、`QCCheckResult`、`QCReport`、`ExportVideoBundle`、`ExportManifest`、`MetricEntry`、`MetricsBatch` 与 `QCConfig`。
  - `ReviewService` 新增 S6 失败强制放行守卫（`force=True` 记录 `QC_FORCE_APPROVED`）、`confirm_reuse`（`stale -> approved`）、`edit_payload`/`edit_payloads` 与 `rollback_version`。
- **S6 自动质检插件引擎**（`app/qc/`、`app/stages/s6_qc.py`）：
  - 实现 `QCRegistry`、`QCContext`、均匀抽帧 `extract_sample_frames` 与 6 个质检插件（`specs`、`subtitle_asr`、`subtitle_style`、`frame_ocr`、`visual_vlm`、`compliance`），接入 `s6_qc_runner`。
- **S7 导出交付与全血缘清单**（`app/services/export.py`、`app/stages/s7_export.py`）：
  - `ExportService` 校验视频 SHA-256、抽取封面候选帧、基于 SQLite 递归 CTE 构造从 `S7` 穿透至 `S0` 与原始素材的 `lineage_tree`，生成 `final.mp4`、`covers/cover_*.png` 与 `manifest.json`。
- **S8 指标回填与 Dashboard 聚合**（`app/services/metrics.py`、`app/services/dashboard.py`、`app/services/lineage.py`）：
  - `MetricsService` 支持单条手工录入与原子 CSV 批量导入（行级/列级全量错误收集、零写入回滚、自动关联 `variables_snapshot` 与 S8 `metrics_data` 产物）。
  - `DashboardService` 提供四问卡片（最费钱阶段 / 最耗时阶段 / 最常被驳回阶段 / 驳回主因）、阶段成本耗时质量、QC 失败率、Run 汇总与 S8 指标汇总。
  - `LineageService.cascade_stale_for_asset` 支持素材版本更新后向引用该素材的下游活跃产物与阶段传播 stale。
- **异步队列调度与 CLI 扩展**（`app/orchestrator/`、`app/cli/main.py`）：
  - 实现 `Executor` 协议（`SyncExecutor` / `QueueExecutor`）与 `SQLiteWorker`（lease 租约恢复、指数退避重投）。
  - CLI 新增 `vp export`、`vp metrics ingest` / `import-csv` / `list`、`vp dashboard`、`vp worker`、`vp serve` 与 `vp review approve --force`。
- **FastAPI + Jinja2 + HTMX 全离线 Web UI**（`app/api/`）：
  - 全部静态资源本地化（`htmx.min.js` + `style.css`，零外链 CDN）；安全媒体路由 `/media/{scope}/{relpath}` 支持路径遍历防护、`nosniff` 与 HTTP `Range 206`。
  - 完整路由：`/runs`、`/runs/{id}`（HTMX 5s 局部刷新）、`/runs/{id}/stages/{key}`（Prompt 预览、Diff 对比、S0~S4 专用表单/选片/上传/局部重生成）、`/runs/{id}/qc`（时间点跳转播放器 + 证据帧）、`/runs/{id}/export`、`/metrics`（手工表单 + CSV 校验错误回显）、`/dashboard`（四问卡片与全表聚合）、`/assets`（素材浏览、预览、上传更新与下游 stale 传播）。
- **端到端闭环验证**（`tests/test_api/test_metrics_dashboard_assets_ui.py`、`tests/test_e2e_m5_full.py`）：
  - 全离线 Mock（零 API Key）经 Web UI 跑通 `S0 -> S1 -> S2 驳回回退 -> S3 -> S4 -> S5 -> S6 QC 证据截图 -> S7 manifest 全血缘 -> S8 CSV 回填 -> Dashboard 四问非空` 与全部页面 HTTP 200 巡检。

验证（离线非宿主 ffmpeg 套件，本机 `/opt/homebrew/bin/ffmpeg` 为 x86_64 架构）：

- `uv run pytest tests/test_api/ tests/test_e2e_m5_full.py tests/test_prompts/test_static_scan.py -v` → **19 passed**。
- `uv run pytest -k "not test_mock_media and not test_mock_av and not test_base and not test_smoke and not real_ffmpeg and not test_e2e_orchestration" -q` → **399 passed, 23 deselected**。
