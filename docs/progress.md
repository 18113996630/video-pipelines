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

## M2 编排核心 — 待启动

状态机 / 队列 / worker / 审核服务 / lineage-stale / CLI 核心命令（设计 §13）。等待确认后启动。
