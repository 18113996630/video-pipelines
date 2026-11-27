# APP 推广视频 AI 生产流水线 · 阶段一（半自动）设计文档

- 日期：2026-11-27
- 状态：**v2 · 已按 2026-11-27 反馈修订**（Q1/Q2/Q4/Q5/Q6/Q7 已确认；Q3 按默认执行，待最终确认）
- 范围：单人本地使用的半自动流水线；每阶段 AI 执行 + 人工审核关卡；全程可观测、可编辑、可重跑、可追溯。

---

## 1. 目标与非目标

### 1.1 目标（阶段一）
1. 输入产品信息与真实素材，经 S0→S8 结构化阶段，产出可投放短视频（预览版 + 成品版）。
2. 每个阶段：结构化输入输出（Pydantic + JSON Schema）、可单独运行/重跑/替换实现、结束后进入人工审核关卡。
3. 产物不可变 + 版本化；上游变更自动使下游 stale；任一产物可完整追溯（模型/提示词/输入/成本/审核）。
4. 无任何 API Key 时，全 Mock 端到端跑通并产出真实可播放的视频文件。
5. 为阶段二（自动质检回退、批量变体、数据回流分析）预留接口，但不实现。

### 1.2 非目标（阶段一不做）
- 自动质检回退重生成、模板×变量批量变体、投放数据分析与创意迭代、素材疲劳监控。
- 多产品/多语言/多平台并行扩展、多用户与权限体系、云端部署。
- 外部素材抓取（stock 仅指人工上传到本地素材库的文件）。

### 1.3 反目标（做了即算失败）
- AI 编造产品事实；脚本主张无 `source_ref`。
- 出现"AI 生成 APP UI"的路径（结构上禁止，而非仅靠提示词约束）。
- 产物被原地覆盖、提示词硬编码在代码里、密钥进入代码或日志。
- 引入 Airflow/Temporal/Redis 等重型外部依赖。

---

## 2. 环境勘察结论与假设

### 2.1 本机勘察（2026-11-27 实测）
| 项 | 结论 |
|---|---|
| 工作区 | `video-pipelines/` 为空目录，无 AGENTS.md，非 git 仓库（M0 时 `git init`） |
| Python | 系统仅 3.9.6，**需安装 3.12**（brew 可用） |
| FFmpeg/ffprobe | brew core 的 ffmpeg 9.1 为精简构建（**无 libass/drawtext**）；M0 实际安装 keg-only 的 `ffmpeg-full`（含 libass/freetype/fontconfig，另带 tesseract/whisper.cpp 可供后续质检选用）；代码经 `app/core/ffmpeg.py` 解析：配置指定 > VP_FFMPEG 环境变量 > ffmpeg-full > PATH |
| uv | 未安装，M0 前置：`brew install uv` |
| agy CLI | 已安装，支持 `--print --output-format json --json-schema <file> --model <m> --print-timeout <s>`，**可直接作为真实 LLM 适配器**（结构化输出由 CLI 强制） |
| codex CLI | 已安装（0.172.0），可作备选 LLM 适配器（`codex exec`） |
| deepseek harness | 未找到 `deepseek` 命令；已确认阶段一**只接 agy CLI**，harness 暂不接入 |
| 中文字体 | Hiragino Sans GB / STHeiti 存在，可用作默认字幕字体 |
| Node | v22 存在（本方案不依赖） |

### 2.2 默认假设（均可在确认时推翻）
| # | 假设 | 默认值 |
|---|---|---|
| A1 | 语言/字幕 | 简体中文，字幕必须烧录（硬字幕） |
| A2 | 输出规格 | 默认 9:16，1080×1920，30fps，目标 30s（15–45s 可调），H.264 + AAC，目标码率 6–10Mbps，文件 ≤100MB；**全部可配置**（config + 平台 profile） |
| A3 | 平台合规 | 平台 profile 可配置；**不加可见「AI生成」角标**（已确认）；AI 生成声明写入导出元数据（manifest）；可见角标仅作为 profile 可选项保留，默认关闭 |
| A4 | 使用者 | 单人，操作人固定 `owner`，无登录；服务只绑定 `127.0.0.1` |
| A5 | 成本 | **无预算上限、无超限暂停机制**（已确认）；仅按可配置价格表记录每次调用费用并供看板统计；Mock 费用=0 |
| A6 | 生成参数 | 创意方向 N=3；ai_generated 镜头候选 K=2；单镜头 2–4s；钩子 ≤3s |
| A7 | 重试 | 外部调用失败指数退避重试 3 次（1s/4s/16s），LLM 超时 120s、视频生成 600s、TTS 60s（均可配） |
| A8 | 示例 APP | 虚构效率笔记类 APP「FlowNote 流记」；示例"录屏"用 ffmpeg 生成占位视频并明确标记为占位，可一键替换真实录屏 |
| A9 | 币种/计价 | CNY；token/点数用量按价格表折算，记录原始用量 |
| A10 | 字体 | 字幕默认 Hiragino Sans GB，品牌规范可改 |
| A11 | 数据落盘 | 元数据/事件在 SQLite（`data/pipeline.db`），产物文件在 `data/artifacts/`、`data/blobs/`（内容寻址）；`assets/` 资产库入库版本管理，`data/` gitignore |
| A12 | 安装动作 | M0 实际执行：`brew install uv ffmpeg-full`；Python 3.12 由 uv 管理（`.python-version` 锁定 3.12） |

---

## 3. 方案对比与技术选型

### 3.1 整体方案（三选一）
| 方案 | 描述 | 优点 | 缺点 | 结论 |
|---|---|---|---|---|
| **A. Python 单体：FastAPI + SQLite + Jinja2/HTMX + 自研状态机/队列**（选定） | 一个进程内含 API、审核 UI、worker；CLI 直连同一存储层 | 与 Pydantic/FFmpeg 生态天然契合；零外部服务；UI 可精确实现版本对比/审核动作；CLI 与 UI 共享服务层 | 前端交互朴素（符合"不追求美观"） | ✅ 采纳 |
| B. Streamlit 全栈 | UI 用 Streamlit 快速搭 | 开发最快 | 自定义审核动作/版本 diff/媒体预览别扭；脚本 rerun 状态刷新模型不匹配；CLI 复用差 | ❌ |
| C. Node/TS 全栈 | Next.js + Prisma | 前端体验好 | 违背 Pydantic 硬性要求；FFmpeg/ASR/OCR 生态弱于 Python；单人项目维护两套类型体系 | ❌ |

### 3.2 关键组件选型
| 组件 | 选型 | 理由 / 放弃的替代 |
|---|---|---|
| 语言/运行时 | Python 3.12 + uv | Pydantic v2 硬性要求；uv 快且锁定可复现。放弃 poetry/conda（重） |
| Schema | Pydantic v2，导出 JSON Schema 到 `schemas/` | 同一份 Schema 供校验、前端表单、`agy --json-schema` 结构化输出复用 |
| 元数据存储 | SQLite（stdlib `sqlite3`，WAL 模式）+ 薄仓储层 | 事务性事件表/递归血缘查询（CTE）够用；零运维。放弃 Postgres（单人过重）、纯 JSON 文件（看板/事件查询弱）、ORM（表少，手写 SQL 更可控） |
| 产物存储 | 文件系统：`data/artifacts/<artifact_id>/v<n>/` + 内容寻址 `data/blobs/sha256/` | 不可变天然成立；媒体去重；缓存直接复用 blob |
| 编排 | 自研状态机 + SQLite 持久化任务表 + 单 worker 线程（可配并发） | 满足"简单可靠、接口可替换"；`Executor` 抽象接口，将来可换 Celery/Temporal 适配器。放弃引入重型框架 |
| API/UI | FastAPI + Jinja2 + HTMX（无 Node 构建链）+ 少量原生 CSS | 审核动作/版本 diff/媒体播放可精确控制；轮询刷新状态（5s），不上 WebSocket |
| CLI | Typer（入口 `vp`） | 与 API 共享 `app/services` 服务层；无 server 也可同步执行阶段 |
| 视频合成 | FFmpeg subprocess（filter_complex 由模板 JSON 生成）+ ffprobe | 唯一可靠本地合成路径；命令全量入事件日志 |
| 字幕 | ASS（libass 烧录），样式来自品牌规范 | 中文排版/描边/安全区可控 |
| 日志 | structlog，JSON lines | contextvars 自动绑定 run_id/stage_run_id/artifact_id/trace_id |
| 测试 | pytest（+ ffmpeg/ffprobe 断言的集成测试） | 状态机/Schema/缓存/血缘为必测项 |
| 真实 LLM 示例 | **仅 `AgyCliLLMProvider`**（子进程 + `--json-schema`，已确认） | agy 本机已验证可用、免管 Key；其他服务商（OpenAI 兼容 HTTP / 其他 CLI harness）只留接入文档 |
| 真实 TTS 示例 | `EdgeTTSProvider`（可选 extra，需联网、无 Key） | 中文音色可用、零成本示例 |
| 真实 ASR/OCR/VLM | 阶段一默认 Mock；接入文档指向 faster-whisper / rapidocr / 视觉 LLM（可选 extra） | 控制阶段一体量；接口已就位 |
| 真实视频生成 | 阶段一**只留接口 + 接入文档**，不接真实服务商 | 无 Key 也要可跑；避免为单一服务商写死逻辑 |

---

## 4. 总体架构

```mermaid
flowchart TB
  subgraph 入口
    UI["审核界面<br/>FastAPI + Jinja2/HTMX"]
    CLI["CLI vp（Typer）"]
  end
  subgraph 服务层["app/services（UI 与 CLI 共用）"]
    REV["审核服务<br/>通过/驳回/编辑/重生成/上传/选择"]
    EXP["导出服务 S7"]
    MET["指标服务 S8"]
    DASH["看板查询"]
  end
  subgraph 编排["app/orchestrator"]
    SM["状态机（规则表驱动）"]
    Q["任务队列 + worker（SQLite 持久化）"]
    LIN["血缘 & stale 传播"]
  end
  subgraph 阶段插件["app/stages（注册式，S0..S8）"]
    ST["S0 Brief → S1 创意 → S2 脚本 → S3 分镜<br/>→ S4 素材 → S5 合成 → S6 质检 → S7 终审 → S8 回填"]
  end
  subgraph 适配层["app/providers（统一接口 + 注册表）"]
    P["LLM / VideoGen / TTS / VLM / ASR / OCR<br/>Mock 全套 + AgyCLI + OpenAI 兼容 + EdgeTTS"]
  end
  subgraph 本地能力
    FF["FFmpeg：合成/裁剪/抽帧/占位媒体/ffprobe"]
    PR["prompts/ 版本化提示词模板"]
    AS["assets/ 事实源资产库（Pydantic 校验）"]
    TPL["templates/ 合成模板 + 品牌叠加件"]
  end
  subgraph 存储["app/storage"]
    DB[("SQLite：实体/事件/模型调用/血缘/缓存/指标")]
    BLOB[("文件：artifacts 版本目录 + blobs 内容寻址")]
  end
  UI --> REV & EXP & MET & DASH
  CLI --> REV & EXP & MET & DASH
  REV --> SM
  SM --> Q --> ST
  ST --> P & FF
  ST --> PR & AS & TPL
  SM --> LIN
  服务层 --> DB & BLOB
  编排 --> DB
  ST --> DB & BLOB
```

数据流要点：
1. 阶段插件从注册表按配置顺序执行；每个阶段读"上游产物的 active 版本 + 资产库"，产出新 ArtifactVersion，进入 `awaiting_review`。
2. 人工操作只走审核服务 → 状态机；状态机是唯一的合法状态变更入口，非法转换拒绝并记事件。
3. 任何模型调用经适配层统一记录（提示词模板版本/哈希、渲染后全文、用量、费用、缓存命中）。
4. 上游产生新 active 版本 → 沿血缘 DAG 向下游标 stale → UI/CLI 提示重跑或人工确认复用。

---

## 5. 数据模型（ER）

### 5.1 实体关系

```mermaid
erDiagram
  Project ||--o{ Run : "1:N"
  Run ||--o{ StageRun : "1:N（阶段×attempt）"
  StageRun ||--o{ ArtifactVersion : "产出"
  Artifact ||--o{ ArtifactVersion : "1:N 不可变版本链"
  Run ||--o{ Artifact : "1:N"
  ArtifactVersion ||--o{ LineageEdge : "作为子/父"
  StageRun ||--o{ Review : "1:N"
  StageRun ||--o{ ModelCall : "1:N"
  Run ||--o{ Event : "1:N"
  Run ||--o{ MetricRecord : "1:N"
  Asset ||--o{ AssetVersion : "1:N"
```

### 5.2 核心表
| 表 | 关键字段 | 说明 |
|---|---|---|
| `project` | id, name, product_profile_ref, brand_kit_ref, created_at | 产品 |
| `run` | id, project_id, status(active/completed/aborted), auto_advance=true, variant_of_run_id?, variables_snapshot?, created_at | 一次视频生产任务；成本由 model_call 聚合，不设预算字段；variant_of_run_id 用于 S1 双方向派生（Q3 默认）；variables_snapshot 为阶段二预留 |
| `stage_run` | id, run_id, stage_key, attempt, status, input_refs(JSON), output_artifact_ids(JSON), feedback_text?, error(JSON)?, lease_owner?, lease_expires_at?, started_at?, finished_at?, trace_id | 一次阶段执行；同阶段重跑=新 attempt 行 |
| `artifact` | id, run_id, stage_key, slot, kind, active_version, is_stale, created_at | 逻辑产物槽位（如 `script`、`shot_03_cand_01`、`voiceover`、`video_final`） |
| `artifact_version` | artifact_id, version, payload_path, sha256, created_by_type(model/human/system), created_by, stage_run_id?, created_at | **不可变**；编辑=新版本；回滚=改 active_version 指针（记事件） |
| `lineage_edge` | parent_type(artifact/asset), parent_id, parent_version, child_artifact_id, child_version | 血缘 DAG；递归 CTE 向上追溯 |
| `review` | id, stage_run_id, artifact_id, artifact_version, actor, action, reason_code?, reason_text?, rollback_to?, before_ref?, after_ref?, note?, created_at | 全部人工操作 |
| `model_call` | id, stage_run_id?, artifact_id?, provider, model, model_version, params(JSON), prompt_template_id, prompt_template_version, prompt_template_hash, rendered_prompt_blob, input_digest, output_digest, usage(JSON), cost_cny, duration_ms, cache_hit, error(JSON)?, created_at | 每次外部能力调用；渲染后提示词全文存 blob |
| `event` | id, ts, type, run_id?, stage_run_id?, artifact_id?, trace_id?, actor, payload(JSON) | append-only：state_change/model_call/human_action/artifact_created/stale_marked/cache_hit/illegal_transition/error/export/metric_ingest… |
| `cache_entry` | key(sha256), blob_sha, payload_meta(JSON), created_at, hit_count | 幂等缓存 |
| `asset` / `asset_version` | id, project_id, kind, key, version, content_hash, payload(JSON), file_ref? | 事实源资产索引（YAML 导入，见 §6） |
| `metric_record` | id, run_id, video_artifact_id, video_version, platform, date, impressions, play_3s_rate, completion_rate, ctr, conversions, spend_cny, variables_snapshot(JSON) | S8 回填 |
| `job` | id, stage_run_id, state(queued/leased/done), available_at, attempts | worker 队列（指数退避重投） |

### 5.3 版本、缓存、血缘规则
- **不可变**：`artifact_version` 与 blob 一经写入不再修改；"编辑"生成新版本（created_by=human，diff 入 review/event）；"回滚"仅移动 `active_version` 指针并记事件。
- **缓存键** = sha256(规范化 JSON{stage_key, provider, model, model_params, prompt_template_id+hash, rendered_prompt_hash, 输入产物版本内容 sha256 列表（排序，**不含 artifact_id**，保证跨 Run 同内容可命中）, 依赖资产 content_hash 排序, provider_impl_version})。命中 → 新 ArtifactVersion 复用同一 blob，`model_call.cache_hit=true`、费用 0。输入/提示词/参数任一变化 → 键变 → 自然失效。
- **跨 Run 共享（Q3 默认建模）**：S1 选 2 个方向派生 Run B 时，将 S0/S1 的 artifact 行**复制**到 Run B（新 artifact_id、指向同一 blob、复制成本 0），并以 lineage_edge 记录 origin 父版本。Run A 后续编辑 S0/S1 → stale 沿血缘**跨 Run** 传播到 Run B。费用只记在实际发起 model_call 的 Run（Run A），看板按 model_call 归属聚合，不会双计。
- **stale 传播**：产物 A 出现新 active 版本（编辑/重跑/回滚/上传替换）或依赖资产内容哈希变化 → 递归遍历 lineage 下游 → 下游 artifact 标 `is_stale=true`，对应最新 StageRun `approved→stale`；人工可"确认复用"（stale→approved，记事件）或重跑。
- **血缘追溯**：任一产物版本向上递归可得全部上游产物版本 + 资产版本；S7 导出时物化为 manifest。

---

## 6. 事实源资产库（Source of Truth）

### 6.1 数据模型（Pydantic，`app/assetlib/models.py`）
| 模型 | 字段要点 |
|---|---|
| `ProductProfile` | name, tagline, audience_desc, selling_points[]：{id, description, evidence, evidence_source, claimable: bool, forbidden_phrases[]} |
| `BrandKit` | logo_asset_ref, primary_color, secondary_colors[], font_family, subtitle_style{font, size, color, outline, margin_v, max_chars_per_line}, cta_style{bg, text_color, shape}, safe_area{top, bottom, left, right px} |
| `MediaAsset` | id, kind(recording/screenshot/image/audio_bgm/audio_sfx/frame_overlay), file_ref, tags[功能点], duration_s?, resolution?, license_status(owned/licensed/cc0/unknown), authorization_note? |
| `UserReview` | id, text, author_alias, rating?, authorization_status(authorized/anonymized/none), source |
| `AudienceScene` | id, persona, pains[], scenes[{id, desc, time, place}] |
| `ComplianceRules` | banned_words[], exaggeration_words[], category_rules[]（品类特殊要求）, platform_profiles{douyin/shipinhao/…: {ai_label_visible=false, ai_label_metadata=true, max_duration_s, …}} |

### 6.2 录入与校验
- 录入：`assets/<product>/` 下 YAML（profile.yaml / brand.yaml / media.yaml / reviews.yaml / audiences.yaml / compliance.yaml）+ 媒体文件；人工直接编辑 YAML，或 UI 上传素材（写入 media.yaml + 文件）。
- 校验：`vp assets validate` → Pydantic 校验 + 引用完整性（ref 必须存在）+ 许可状态检查（`license_status=unknown` 的素材禁止进入分镜）+ 每条卖点必须有 evidence。
- 导入：`vp assets import` 计算 content_hash 写入 asset/asset_version 表；内容变化=新 asset_version，触发下游 stale。
- **脚本取材约束**：S2 提示词只注入 `claimable=true` 的卖点（带 id）；输出每个主张必须带 `source_ref={asset_id, asset_version, field}`；确定性事实一致性检查兜底（见 S2）。

---

## 7. 阶段定义（S0–S8）

通用约定：每阶段 = 注册式插件（`@register_stage`），声明 input/output Schema、是否必经审核关卡、是否可跳过；重跑=新 attempt；失败=重试耗尽后 `failed`（完整错误入 stage_run.error + event），可手动重试。下表"AI 职责"均通过适配层调用，Mock 可全部替代。

实现者默认（已定，无需再确认）：S6 质检对象为**成品版**（预览版仅多水印）；S7 终审通过即触发导出；`vp demo` 以 `actor="demo-bot"` 自动通过各关卡（审核记录完整落库，仅用于演示）；价格表初值在 config.toml（Mock 一律 0）。

### S0 Brief 录入
- **输入**：人工填写的 Brief 草稿（JSON/表单）+ ProductProfile/AudienceScene。
- **输出 `Brief`**：goal(enum: awareness/conversion/retention/event_promo), audience_ref, primary_selling_point_refs[1..3], duration_target_s=30, platform=douyin, tone?, must_include[], must_avoid[], language="zh-CN"。
- **AI 职责**：辅助补全缺失字段（从资产库推断，补全项标 `suggested=true`）。
- **人工审核**：确认/编辑 Brief；通过后锁定为本次 Run 的事实边界。
- **重跑范围**：整段重填；下游全部 stale。
- **失败处理**：Schema 校验失败直接返回错误详情（不重试）；LLM 补全失败可降级为纯人工填写。

### S1 创意方向
- **输入**：Brief@v + ProductProfile + AudienceScene + ComplianceRules。
- **输出 `CreativeDirections`**：options[N=3]：{id, hook_type(enum: pain_point/curiosity/contrast/number_shock/story/demo_first), narrative_structure(如 hook→pain→demo→proof→cta), target_emotion, risk_notes[], selling_point_refs[], scene_ref}；`selected_option_ids`（人工填，1–2 个）。
- **AI 职责**：生成 N 个方向 + 推荐理由。
- **人工审核**：勾选 1–2 个方向；选 2 个 → 默认派生第二个 Run（共享 S0/S1 产物引用，见 Q3）。
- **重跑**：可附修改意见整批重生成（K 个方向数量可配）。

### S2 脚本
- **输入**：Brief@v + 选中 CreativeOption + claimable 卖点集 + ComplianceRules + UserReview(已授权)。
- **输出 `Script`**：hook{lines, subtitle, duration_s≤3, source_ref?}；segments[]：{idx, lines(台词), subtitle, duration_s, selling_point_ref?, source_ref[], visual_hint}；cta{lines, subtitle, style_ref, source_ref?}；total_duration_s。
- **输出附件 `FactCheckReport`**（确定性检查，非 LLM）：issues[]：{severity(error/warn), segment_idx, rule_id, message, evidence}；检查项：① 每个主张段必须有合法 source_ref 且指向 claimable 卖点；② 禁用说法/违禁词/夸大词扫描（含卖点自带 forbidden_phrases）；③ 活动规则类表述必须有证据字段；④ 总时长与 Brief 目标偏差合理性。
- **AI 职责**：按模板生成结构化脚本；Schema 校验失败或事实检查 error → 带违规反馈自动重试（上限 2 次），仍失败则产物带 FactCheckReport 进入审核（不静默丢弃）。
- **人工审核**：逐段编辑（每次编辑=新版本）；FactCheckReport 作为审核参考展示，error 未消除时 UI 强提示。
- **重跑**：整篇或附意见重生成。

### S3 分镜与素材计划
- **输入**：Script@v + MediaAsset 库 + BrandKit。
- **输出 `Storyboard`**：shots[]：{id, order, duration_s(2–4), description, shot_type(enum), source_type(enum: real_recording/ai_generated/template/stock), ui_visible: bool, asset_id?(real/stock 必填), source_span?{start_s,end_s,speed}, gen_prompt?(ai_generated 必填), transition(enum: cut/crossfade/slide), subtitle_segment_idx, audio{voiceover: bool, sfx_ref?}}；bgm_ref（许可校验）。
- **结构性约束（Schema validator + 阶段校验双层）**：`ui_visible=true ⇒ source_type ∈ {real_recording, template}`；`ai_generated ⇒ ui_visible=false` 且 gen_prompt 自动追加"禁止出现任何 APP 界面/屏幕/UI 文字"负向约束；素材 `license_status=unknown` 拒绝引用。**不存在 AI 生成 UI 的合法路径**。
- **AI 职责**：拆镜头、写画面描述与生成提示词、匹配真实录屏片段（按 tags/duration 检索建议 span）。
- **人工审核**：调整顺序/来源类型/提示词/片段区间；UI 可见镜头强制选择真实录屏。

### 时间轴与镜头映射规则（S2–S5 共用，已定）
- **权威时间轴**：S4 配音实际产出的 `segment_timings` 是唯一权威；S2 的 `duration_s` 是计划估计值；S5 合成向配音对齐（而非拉伸配音）。
- **映射基数**：一个脚本段可跨多个镜头（1:n，n≥1）；一个镜头只属于一个脚本段（`subtitle_segment_idx`）；hook 可跨镜头。S3 校验器保证：每段至少被 1 个镜头覆盖，镜头顺序与段顺序一致。
- **对齐算法（确定性，结果记入 ComposePlan）**：镜头目标时长 = 段内各镜头按计划时长占比 × 该段实际配音时长；素材不足 → 循环/慢放/冻帧补齐，超出 → trim。单镜头 2–4s 为**软约束**：越界在 S3 校验给 warn，不硬拒。
- **总时长**：与 Brief 目标偏差 > ±10% → S6 specs 记 warn（阈值可配）。

### S4 素材生成与采集
- **输入**：Storyboard@v + Script@v + MediaAsset 库。
- **输出 `AssetBundle`**：
  - candidates：{shot_id: [ShotCandidate×K=2]}，ShotCandidate{candidate_idx, provider, model, params, seed, video_path, duration_s, resolution, cost}；
  - clips：RecordingClip{shot_id, asset_id, span, speed, preview_path}（ffmpeg 裁剪/变速/定位预览）；
  - voiceover：VoiceoverTrack{script_version_ref, voice, speed, provider, audio_path, duration_s, segment_timings[]}；
  - selections：{shot_id: 选中 candidate_idx 或人工上传替换的 asset_ref}（人工填）。
- **AI 职责**：ai_generated 镜头走 VideoGenProvider（K 候选）；配音走 TTSProvider。
- **人工审核**：界面内逐镜头预览挑选/要求重生成（单镜头粒度重跑，不影响其他镜头）；试听配音，可换音色/语速/重生成；可手动上传替换素材。
- **失败处理**：单镜头失败只标记该镜头 failed，可单独重试；不阻塞其他镜头生成。
- **镜头级子任务模型（已定，衔接阶段级状态机）**：
  - S4 内部以**镜头级子 job** 执行（`job` 表粒度=子任务），StageRun attempt 不变；阶段状态推导：任一子 job running → 阶段 running；全部子 job 落定（成功或失败）→ awaiting_review。
  - 单镜头重生成 = 新子 job + 该镜头候选槽位的新版本；**已有 selections 保留**，不新建阶段 attempt。
  - 整阶段 approve 守卫：每个镜头都有 selection（候选或人工上传）且 voiceover 存在；存在 failed/未挑选镜头时 approve 被拒绝并提示。
  - 人工上传替换 ai_generated 镜头**不回写 S3**：selections 记录 `resolved_source_type + asset_ref`，S5/S6 一律以 selections 的 resolved 来源为准（Storyboard 是计划，AssetBundle 是决议），避免 stale 循环。

### S5 合成
- **输入**：AssetBundle@v（含 selections）+ Script@v + BrandKit + 合成模板（templates/compose/）。
- **输出 `ComposedVideo`**：ComposePlan{template_id/version, timeline, subtitle_ass_path, overlays[], audio_mix{ducking 参数}, ai_label_declared=true} + preview_path（带"预览"水印，CRF 28）+ final_path（无水印、**无 AI 角标**，CRF 20）+ specs{w,h,fps,duration,bitrate,size,codec}（ffprobe 实测，规格全部来自配置/平台 profile）。
- **实现**：确定性 FFmpeg filter graph（非 AI）：片段归一化（scale/pad/fps/trim/speed）→ xfade 转场 → 录屏嵌入手机框 overlay → ASS 字幕烧录（品牌样式）→ Logo/CTA 叠加（安全区内）→ 配音+BGM sidechaincompress ducking → loudnorm → 双版本输出。命令全文入事件。
- **人工审核**：预览播放；驳回可回退 S2/S3/S4。
- **失败处理**：ffmpeg 非零退出 → stderr 全文记录 → failed；模板/字体缺失在预检即报错。

### S6 质检（只检测，不自动处理）
- **输入**：ComposedVideo@v + Script@v + AssetBundle@v + ComplianceRules + BrandKit。
- **输出 `QCReport`**：checks[]：{check_id, category(specs/subtitle/visual/compliance), status(pass/warn/fail), score?, message, evidence[]：{t_s?, frame_path?, detail}}；overall。
- **检查项（注册式插件，`app/qc/checks/` 自动发现）**：
  | check_id | 内容 | 证据 |
  |---|---|---|
  | specs | ffprobe：分辨率/比例/时长/码率/帧率/大小 vs 平台 profile | 实测值 vs 阈值 |
  | subtitle_asr | ASR 转写 vs 台词逐段比对（Mock 默认返回对齐文本，可注入错误演示） | 差异段 + 时间戳 |
  | subtitle_style | 错别字/断句长度/安全区遮挡（ASS 几何计算） | 行号 + 截图 |
  | frame_ocr | 抽帧 OCR 检乱码文字（Mock 可注入） | 问题帧时间戳 + 截图 |
  | visual_vlm | VLM 人脸/手指/肢体畸变 + 画面一致性打分（Mock 返回确定性分数；**抽帧截图始终真实**） | 分数 + 问题帧时间戳 + 截图 |
  | compliance | 违禁词/夸大词扫描台词与 OCR 文本；素材/音乐授权状态核对；AI 声明检查：元数据声明必须存在（ai_label_declared），可见角标仅在平台 profile 开启时检查（默认关闭） | 命中词 + 位置 + 帧 |
- **人工审核**：查看报告与证据 → 通过 / 驳回并指定回退阶段（S2/S3/S4/S5）。

### S7 终审与导出
- **输入**：QCReport@v（须人工通过）+ ComposedVideo@v + 全血缘。
- **输出 `ExportBundle`**：video_path（成品）、cover_candidates[]（ffmpeg 抽帧封面）、metadata_path（manifest.json：AI 生成标识、脚本/分镜版本、素材来源清单[asset_id+版本+许可]、模型与提示词版本清单、全部审核记录、血缘树、成本合计）。
- **人工审核**：终审通过即导出到 `data/exports/<run_id>/`；驳回回退任意上游。

### S8 效果数据回填（可跳过）
- **输入**：ExportBundle + 人工录入表单或 CSV。
- **输出 `MetricsBatch`**：MetricRecord{video_artifact_ref+version, platform, date, impressions, play_3s_rate, completion_rate, ctr, conversions, spend_cny, variables_snapshot{hook_type, audience_ref, scene_ref, selling_point_refs}}。
- **人工**：录入/导入即确认；阶段一不做分析。CSV 列校验失败给出行级错误。

---

## 8. 状态机与编排

### 8.1 StageRun 状态转换规则表（唯一合法入口，其余一律拒绝 + `illegal_transition` 事件）
| # | From → To | 触发 | 守卫 / 副作用 |
|---|---|---|---|
| 1 | pending → running | worker 领取 | 上游全部 approved 且未 stale；写 lease |
| 2 | running → awaiting_review | 阶段成功 | 产出新 ArtifactVersion；记事件（S4 状态推导见 §7-S4） |
| 3 | running → failed | 重试耗尽/不可恢复错误 | error 全文入 stage_run + event |
| 4 | running → stale | 运行期间上游变更 | 不中断在途调用；完成时产物直接标 stale 落地 |
| 5 | running → pending | 崩溃恢复 | worker 启动时 lease 过期回收 |
| 6 | awaiting_review → approved | 人工通过 | 仅 **active version** 可通过；解锁下游；auto_advance=true 时下游 stale 阶段自动入队 |
| 7 | awaiting_review → rejected | 人工驳回 | 必填 rollback_to + reason_code + 文本；目标阶段置 pending（新 attempt），下游 approved/awaiting_review→stale |
| 8 | awaiting_review → rejected(reason=regenerate_requested) + 新 attempt pending | 人工要求重生成 | feedback 注入新 attempt 的提示词上下文 |
| 9 | awaiting_review → awaiting_review | 人工编辑 / 版本回滚 | 新版本或 active 指针回退；须重新通过；记 before/after |
| 10 | approved → awaiting_review | 人工编辑 / 回滚已 approved 产物 | 新 active version 须重新通过；下游标 stale |
| 11 | failed → pending | 手动重试 | attempts 计数保留 |
| 12 | approved → stale | 上游变更 | lineage 传播；UI/CLI 提示 |
| 13 | awaiting_review → stale | 上游变更 | 产物标 stale，需重跑或确认复用 |
| 14 | stale → pending | 人工重跑，或 auto_advance 自动入队 | 新 attempt |
| 15 | stale → approved | 人工确认复用 | 仅当上游已 approved；记事件（谁、何时、理由） |
| 16 | rejected → pending | 重跑/回退落地 | 新 attempt |
| 17 | approved → pending | 显式从该阶段重跑 | 旧版本保留；下游标 stale |
| 18 | pending → skipped | 人工跳过 | 仅 optional 阶段（S8） |
| 19 | skipped → pending | 取消跳过 | — |

- 上游变更时处于 pending / failed / rejected / skipped 的阶段**不改状态**：下次运行自然读取新的上游 active 版本。
- **auto_advance（Q7 默认 true）**：上游重新 approved 后，下游 stale 阶段自动依次入队重跑，**每个阶段仍停在自己的审核关卡**（半自动语义不变）；设为 false 则逐阶段手动"重跑/确认复用"。

- 驳回原因枚举：`fact_error / brand_violation / creative_weak / script_quality / visual_quality / audio_quality / compliance_risk / technical_failure / other` + 自由文本。
- Run 级状态：`active / completed / aborted`；**不设预算守卫**（已确认），成本仅记录与统计。
- 重跑影响面：执行前 UI/CLI 展示"将被标 stale 的下游产物清单"，确认后落地。
- 队列：`job` 表 + 单 worker 线程（默认并发 1，可配）；指数退避重投；CLI 可无 server 同步执行（DB lease 防双跑）。`Executor` 接口抽象，未来可替换。

### 8.2 阶段插件注册（满足"新增阶段不改核心"）
- `StageDef{key, order, input_schema, output_schema, gate_required, optional, run(ctx)}`，`@register_stage` 装饰器 + `pkgutil` 自动发现 `app/stages/` 下模块。
- 流水线顺序来自配置 `pipeline.stages = ["S0",...,"S8"]`；新增阶段 = 新文件 + 注册 + 配置插位。质检项同理（`@register_check` + 自动发现）。

---

## 9. 人工介入机制

### 9.1 审核界面（FastAPI + Jinja2/HTMX，127.0.0.1:8000）
| 页面 | 内容 |
|---|---|
| `/runs` | Run 列表 + 新建（选产品、填 Brief） |
| `/runs/{id}` | 流水线总览：各阶段状态卡片（颜色区分 8 态）、总耗时/总成本、stale 提示与影响面 |
| `/runs/{id}/stages/{key}` | 输入/输出 JSON、渲染后提示词、模型参数、模型调用表（成本/耗时/缓存）、产物预览（视频/音频/图片内联播放）、版本列表 + 文本/JSON diff、操作区：通过 / 驳回(回退目标+原因) / 编辑(表单) / 重生成(意见) / 上传替换 / 选择(方向/候选) |
| `/runs/{id}/qc` | 质检报告：逐项 pass/warn/fail + 证据截图 + 时间戳（点击跳转视频对应时刻） |
| `/runs/{id}/export` | 成品/封面下载 + manifest 查看 |
| `/metrics` | 指标录入表单 + CSV 上传 |
| `/dashboard` | 看板（§10.4） |
| `/assets` | 资产库只读浏览 + 素材上传 |
- 状态刷新：5s 轮询（HTMX）；不追求美观，原生 CSS。

### 9.2 CLI（`vp`，与 UI 同一服务层）
`vp init` / `vp assets validate|import` / `vp project create` / `vp run create --brief f.json` / `vp run list|status` / `vp stage run|show|diff` / `vp review approve|reject|edit|regenerate|select|upload` / `vp rerun --from S2` / `vp export` / `vp metrics import f.csv` / `vp serve`（API+UI+worker）/ `vp worker` / `vp demo`（离线端到端示例）/ `vp provider smoke`。

### 9.3 操作审计
所有人工操作写 `review` + `event`：操作人（owner）、时间、before/after 版本引用、原因码与备注。

---

## 10. 可观测性

### 10.1 结构化日志
structlog JSON lines → `data/logs/app.jsonl` + 控制台；contextvars 绑定 run_id / stage_run_id / artifact_id / trace_id（每次阶段执行生成新 trace_id，贯穿其模型调用与事件）。

### 10.2 事件表
append-only；类型覆盖状态变化、模型调用、人工操作、产物创建/编辑、stale、缓存命中、非法转换、错误、导出、指标导入。

### 10.3 模型调用记录与提示词管理
- `model_call` 表字段见 §5.2；渲染后完整提示词存 blob（不截断），输入输出摘要 + 原始用量 + 折算费用 + 耗时 + cache_hit + 错误。
- 提示词：`prompts/<stage>/<name>/v1.md`，YAML front matter（id/version/描述/变量声明）+ Jinja2 正文（StrictUndefined）；调用时记录模板版本 + 文件 sha256；**代码内禁止出现提示词字符串**（测试用静态扫描断言）。system prompt 同样模板化。
- 密钥：仅环境变量 / `config.local.toml`（gitignore）；日志与事件写入前经 redactor 过滤（key/token 模式）。

### 10.4 看板（SQL 聚合，够用即可）
- Run 级：总耗时、总成本。
- 阶段级：耗时/成本排名、一次通过率（attempt=1 且直接 approved）、驳回率、重跑次数。
- 质量：驳回原因分布（reason_code 直方图）、质检各 check 失败率。
- 回答四个问题：哪个阶段最费钱 / 最耗时 / 最常被驳回 / 驳回主因是什么。

---

## 11. 适配层与 Mock

### 11.1 接口（Python Protocol，`app/providers/base.py`）
| 接口 | 方法签名（要点） |
|---|---|
| `LLMProvider` | `complete(prompt, json_schema?, params) -> LLMResponse{text, parsed?, usage, cost, model_version, raw_ref}` |
| `VideoGenProvider` | `generate(prompt, duration_s, resolution, seed, n) -> list[VideoCandidate{path, duration_s, resolution, seed}]` |
| `TTSProvider` | `synthesize(text, voice, speed) -> AudioResult{path, duration_s}` |
| `VLMProvider` | `inspect(frame_paths, question, json_schema?) -> VLMResult{score, issues[{t_s, desc}]}` |
| `ASRProvider` | `transcribe(audio_path) -> Transcript{segments[{start_s, end_s, text}]}` |
| `OCRProvider` | `read(frame_paths) -> list[FrameText{t_s, texts[], boxes[]}]` |
- 注册表：配置 `providers.{capability} = "mock" | "agy_cli" | "edge_tts" | ...`；每阶段可覆写。
- 统一装饰器：超时、指数退避重试、model_call 记录、缓存查询/写入、密钥脱敏。

### 11.2 Mock 行为（全部离线，仅依赖 ffmpeg）
| Mock | 行为 |
|---|---|
| MockLLM | 基于输入（Brief/资产）确定性拼装合法 JSON（种子=输入哈希）；能产出带正确 source_ref 的脚本/分镜；可配置注入违规（演示事实检查/质检报警） |
| MockVideoGen | ffmpeg lavfi 渐变/测试图 + drawtext(场景描述)，按请求时长/分辨率输出真实 mp4；K 候选不同种子/色系；**绝不生成类 UI 画面** |
| MockTTS | ffmpeg sine/anullsrc，按中文语速估算时长（≈4.5字/秒），输出真实音频文件 |
| MockASR | 返回脚本台词与时间轴（可注入错字/漏句） |
| MockVLM | 确定性分数 + 种子化问题帧；证据截图由 ffmpeg 真实抽帧 |
| MockOCR | 返回合成计划中已知叠加文字（可注入乱码） |

### 11.3 真实实现示例与接入说明
- `AgyCliLLMProvider`（M1 实现）：子进程 `agy --print --output-format json --json-schema schemas/<stage>.json --model <配置> --print-timeout <配置>`，prompt 经 stdin；解析 JSON envelope；usage/cost 缺失时按价格表估算。本机已验证 CLI 存在。
- OpenAI 兼容 HTTP（DeepSeek 等）：**仅接入文档**（base_url + 环境变量 Key + `response_format=json_schema` 的实现清单），阶段一不实现。
- `EdgeTTSProvider`（M4 可选 extra）：中文音色、无 Key、需联网。
- 其他 CLI harness（含 deepseek harness）：按 AgyCli 同款子进程模式接入，文档给出清单，阶段一不实现。
- 视频生成/ASR/OCR/VLM 真实接入：`docs/provider-integration.md` 给出实现清单（实现哪个 Protocol、注册、配置、价格表），阶段一不实现。

---

## 12. 目录结构

```
video-pipelines/
├── app/
│   ├── core/            # config(pydantic-settings)、ids、errors、logging、events
│   ├── storage/         # db.py(迁移)、repositories、artifact_store、blob_store、cache
│   ├── assetlib/        # 事实源模型、YAML 导入、校验
│   ├── orchestrator/    # state_machine、queue、worker、lineage、executor 接口
│   ├── stages/          # base.py(注册表) + s0_brief.py … s8_metrics.py（自动发现）
│   ├── providers/       # base.py + mock/ + agy_cli/ + edge_tts/ + registry
│   ├── qc/              # base.py(注册表) + checks/（specs/subtitle/frames/compliance，自动发现）
│   ├── compose/         # ffmpeg graph builder、ass 字幕、模板加载、ffprobe
│   ├── services/        # review、export、metrics、dashboard（UI/CLI 共用）
│   ├── api/             # FastAPI 路由 + templates/(Jinja2) + static/
│   └── cli/             # Typer 入口 vp
├── prompts/             # <stage>/<name>/v1.md（front matter 版本化）
├── templates/           # compose/vertical_9x16.json、overlays/phone_frame.png、brand/
├── schemas/             # 导出的 JSON Schema（脚本生成，供 agy/前端复用）
├── assets/              # 示例产品事实源（YAML + 占位媒体）
├── data/                # 运行时（gitignore）：pipeline.db、artifacts/、blobs/、logs/、exports/
├── tests/               # state_machine/schema/cache/lineage/fact_check/compose/api/e2e
├── docs/                # 本设计文档、provider-integration.md、phase2-extension.md、新增阶段/质检指南
├── scripts/             # export_schemas.py、seed_demo.py、run_demo.sh
├── config.toml          # 默认配置；config.local.toml(gitignore) + .env 覆盖
├── pyproject.toml       # uv 管理
└── README.md
```

配置统一管理：模型选择与参数、K/N、输出规格（分辨率/比例/帧率/时长/码率）、成本价格表、重试/超时、QC 阈值、平台 profile、路径、流水线阶段顺序。

---

## 13. 里程碑拆分（每个结束时可运行、可测试、单独汇报后等你确认）

| 里程碑 | 交付物 | 验证方式（结束时实际执行） |
|---|---|---|
| **M0 骨架** | 环境安装（python@3.12/ffmpeg/uv）、git init、pyproject、配置、IDs、SQLite schema+迁移、产物/blob 存储、structlog、事件表、事实源模型+校验、示例产品 YAML | `uv run pytest tests/test_storage.py tests/test_assets.py`；`vp init`；`vp assets validate` |
| **M1 适配层** | 6 个 Provider 接口 + 全 Mock、提示词管理器、model_call 记录、缓存、AgyCli 真实 LLM 示例、schemas 导出 | `uv run pytest tests/test_providers tests/test_cache tests/test_prompts`；`vp provider smoke`（产出测试 mp4/wav） |
| **M2 编排** | 状态机规则表实现、队列/worker、审核服务、版本/血缘/stale、auto_advance、CLI 核心命令 | `uv run pytest tests/test_state_machine tests/test_lineage tests/test_stale`；CLI 用 dummy 阶段走查通过/驳回/重跑 |
| **M3 文本阶段** | S0–S3 真实实现（Mock LLM 可跑）、事实一致性检查、逐段编辑与 diff | `uv run pytest tests/test_fact_check tests/test_stages_text`；`vp run create` + S0→S3 全通过 |
| **M4 素材与合成** | S4 候选/挑选/裁剪预览/配音、S5 FFmpeg 合成（手机框/字幕/叠加/ducking/转场/双版本） | `uv run pytest tests/test_compose`（ffprobe 断言规格）；S4→S5 产出可播放 mp4 |
| **M5 质检与界面** | S6 全部检查项+证据、S7 导出+manifest、S8 录入/CSV、审核 UI 全页面、看板 | `uv run pytest tests/test_qc tests/test_api`；`vp serve` 浏览器走查全部操作 |
| **M6 端到端与文档** | `vp demo` 离线 S0→S7 出片、README（安装/示例/接真实模型/新增阶段/新增质检项）、测试补全、验收清单核对 | `uv run pytest`（全绿）；`vp demo` 产出成品 mp4 + manifest；逐条核对 §14 |

---

## 14. 验收标准映射

| 验收 | 落点 | 验证 |
|---|---|---|
| 1 无 Key Mock 端到端出片 | M6 `vp demo` | ffprobe 断言规格 |
| 2 编辑/驳回/重跑 + 下游 stale | M2 状态机 + M3 编辑 | test_stale / test_state_machine |
| 3 成品全链路可追溯 | M2 血缘 + M5 manifest | test_lineage + manifest 断言 |
| 4 主张可溯源、禁用说法提示 | M3 事实检查 | test_fact_check |
| 5 APP 界面只来自真实录屏 | S3 Schema 双层约束 + S6 OCR/VLM 兜底 | test_storyboard_constraints |
| 6 质检证据=时间戳+截图 | M5 QC | test_qc_evidence（文件存在断言） |
| 7 看板四问 | M5 dashboard SQL | test_dashboard |
| 8 新增阶段/质检项零核心改动 | 注册式插件 | 测试内注册 dummy 阶段/检查项跑通 |
| 9 状态机/Schema/缓存/血缘自动化测试 | M0–M2 | pytest 全绿 |

---

## 15. 阶段二预留（只留接口与文档，不实现）

- `AutoFixPolicy` 接口（QCReport → 回退决策）：定义 Protocol + 文档，阶段一恒为 human。
- Run 的 `variant_of_run_id`（阶段一用于 S1 双方向派生）与 `variables_snapshot`：为批量变体与数据回流进一步预留。
- `MetricRecord.variables_snapshot`：为效果归因分析预留。
- Provider 注册表天然支持多模型/多服务商；平台 profile 支持多平台扩展。
- `docs/phase2-extension.md`：自动回退、批量变体、数据分析、素材疲劳、多产品/多语言的扩展点说明。

---

## 16. 确认结果（2026-11-27）

| # | 问题 | 你的决定 |
|---|---|---|
| Q1 | 真实 LLM 接入 | ✅ **先只接 agy CLI**；其他服务商仅留接入文档 |
| Q2 | 输出规格与 AI 标识 | ✅ **规格全部可配置**（默认见 A2）；**不加可见「AI生成」角标**，AI 声明仅写入导出元数据 |
| Q3 | S1 选 2 个方向的处理 | ⏳ 待最终确认：默认**自动派生第二个 Run**（共享 Brief/创意产物，从 S2 起各自独立出片）；备选：阶段一限制只选 1 个 |
| Q4 | 真实视频生成 | ✅ 只留接口 + 接入文档 |
| Q5 | 真实 TTS / ASR / OCR / VLM | ✅ edge-tts 示例；其余默认 Mock + 文档 |
| Q6 | 预算 | ✅ **去掉预算因素**：无上限、无暂停；仅保留成本记录与看板统计 |
| Q7 | 回退后下游重跑方式 | ✅ 自动依次重跑（run.auto_advance=true，每阶段仍停审核关卡，可关闭） |

其余决策（技术栈、存储、UI 形态、单用户 owner、示例 APP 题材、字体等）均为本文档列明的默认假设（§2.2、§3），可在确认时一并推翻。

---

## 17. 实现顺序说明

本文档确认（或按默认放行）后：先执行 `superpowers:writing-plans` 产出 M0 实施计划，再按 §13 逐里程碑实现；每个里程碑结束提交"完成了什么 / 如何验证 / 已知问题 / 下一步"，等你确认再进入下一个。
