# Provider 接入指南

阶段一只实现两个真实适配器：**AgyCliLLMProvider**（真实 LLM）与全套离线 Mock。本文给出其余服务商的接入清单：实现哪个 Protocol、如何注册、如何配置、如何计价。所有接入都复用统一运行时（缓存 / 超时 / 指数退避 / model_call 记录 / 密钥脱敏），不需要重复实现这些能力。

## 1. 架构与约定

- 接口：`app/providers/base.py` 的 6 个 Protocol（`LLMProvider` / `VideoGenProvider` / `TTSProvider` / `VLMProvider` / `ASRProvider` / `OCRProvider`）。每个实现暴露 `provider_name` / `model` / `impl_version` 三个属性；`impl_version` 进入缓存键，改动输出语义时请递增它。
- 注册：`app/providers/registry.py` 的 `register_provider(capability, name, factory)`；factory 接收 `ProviderContext(settings, prompts, work_dir, pricing)`。
- 配置：`config.toml` 的 `[providers] <capability> = "<name>"`；每阶段覆写用 `[providers.overrides.<stage>] <capability> = "<name>"`（建议写在 `config.local.toml`）。
- 计价：`[pricing.models."<model>"]`，字段 `input_cny_per_mtok` / `output_cny_per_mtok` / `cache_read_cny_per_mtok` / `thinking_cny_per_mtok` / `per_call_cny` / `per_second_cny`。未知模型费用记 0 并告警。Mock 一律 0。
- 密钥：只从环境变量或 `config.local.toml` 读取（gitignore）。日志、事件、model_call.params/error 写入前经 `app/core/redaction.py` 脱敏；新适配器仍应避免把密钥放进异常消息。
- 提示词：一律放 `prompts/<stage>/<name>/v1.md`（YAML front matter + Jinja2 StrictUndefined），调用时传 `CallContext.prompt=RenderedPrompt`；禁止在代码里写提示词字符串（有静态扫描测试）。
- 结构化输出：`uv run python scripts/export_schemas.py` 导出 `schemas/*.json`，供 `agy --json-schema` 与前端表单复用。

## 2. agy CLI（已实现，本机实测 2026-11-27）

实测可用的调用形式（`--print` 必须带参数；纯 `--output-format json` 没有 stdin 通路；`--print-timeout` 需要单位后缀）：

```bash
agy --input-format stream-json --output-format stream-json \
    --json-schema schemas/script.json --model claude-sonnet-4-6 \
    --print-timeout 120s --print ''
```

stdin 写入一行 NDJSON 后关闭：

```json
{"event":"user","message":{"role":"user","content":[{"type":"text","text":"<渲染后的提示词全文>"}]}}
```

stdout 为 NDJSON 事件流；取最后一个 `{"event":"result","result":{…}}`：

- `status`：`SUCCESS` / `ERROR`；`error`：错误文本
- `structured_output`：符合 `--json-schema` 的 JSON 对象（优先使用）
- `response`：原始文本（structured_output 缺失时尝试 JSON 解析）
- `usage`：`input_tokens` / `output_tokens` / `thinking_tokens` / `cache_read_tokens` / `total_tokens`
- `init` 事件的 `init.model` → `model_version`

envelope 无费用字段，按价格表估算（`claude-sonnet-4-6` 初值 input 21.6 / output 108.0 / cache_read 2.16 / thinking 108.0 CNY 每百万 token，可在 config 修改）。漏配 `thinking_cny_per_mtok` 时 thinking token 费用记 0。

配置切换：

```toml
[providers]
llm = "agy_cli"

[providers.agy_cli]
model = "claude-sonnet-4-6"
binary = "agy"
```

`params.effort` 会映射为 `--effort`；其余 params 只进入缓存键。故障排查：`User location is not supported` 表示该模型区域不可用（本机 gemini 系不可用，claude 系可用）；`--print-timeout` 缺单位会直接报旗标错误。

## 3. OpenAI 兼容 HTTP（DeepSeek 等，仅清单，未实现）

1. 新建 `app/providers/openai_compat/provider.py`，实现 `LLMProvider.complete(prompt, json_schema, params)`。
2. `base_url` / `model` 放 `[providers.openai_compat]`（config 扩展字段）；API Key 只从环境变量（如 `DEEPSEEK_API_KEY`）读取，绝不落 config.toml/代码/日志。
3. 请求体：`messages=[{"role":"user","content":prompt}]`；结构化输出用 `response_format={"type":"json_schema","json_schema":{"name":…,"schema":json_schema,"strict":True}}`（服务商不支持时退化为提示词约束 + 解析校验）。
4. 解析 `choices[0].message.content` → `parsed`；`usage.prompt_tokens/completion_tokens` 映射为 `input_tokens/output_tokens`；`cost_cny=PricingTable.estimate_cost_cny(model, usage)`。
5. 超时用 `httpx.Timeout(settings.retry.llm_timeout_s)`；429/5xx 抛 `ProviderError`（运行时自动退避重试），401/404 抛 `ProviderConfigError`（不重试）。
6. `register_provider("llm", "openai_compat", factory)`；config `[providers] llm="openai_compat"`；价格表加对应模型条目。
7. 测试用 fake HTTP（respx/本地 server），不在 CI 打真实 API。

## 4. 其他 CLI harness（含 deepseek harness，仅清单）

照抄 `app/providers/agy_cli/provider.py` 的子进程模式：prompt 走 stdin（避免 argv 长度限制与进程列表泄漏）→ 解析结构化输出 → usage/cost → 错误分类（配置错误不重试）。`binary` 可配置；`shutil.which` 找不到时抛 `ProviderConfigError`。注册与配置同上。

## 5. 真实视频生成（仅清单）

1. 实现 `VideoGenProvider.generate(prompt, duration_s, resolution, seed, count) -> list[VideoCandidate]`；产物写到 `ProviderContext.work_dir`，返回真实文件路径。
2. 结构性约束由上游 Storyboard Schema 保证（ai_generated 镜头 `ui_visible=false`，gen_prompt 自带负向约束）；适配器不得生成类 UI 画面。
3. 异步任务型服务商：轮询间隔指数退避，总时长受 `retry.video_timeout_s` 约束；失败抛 `ProviderError`。
4. usage 记 `{"duration_s": 总秒数, "candidates": n}`；价格表用 `per_second_cny` 或 `per_call_cny`。
5. `register_provider("video_gen", "<name>", factory)` + config + 价格表。

## 6. edge-tts（真实 TTS 示例，M4 实现，可选 extra）

已声明 extra：`uv sync --extra tts`（或 `uv pip install edge-tts`）。实现清单：

1. `app/providers/edge_tts/provider.py` 实现 `TTSProvider.synthesize(text, voice, speed)`；默认音色 `zh-CN-XiaoxiaoNeural`，`speed` 映射 `rate=f"{(speed-1)*100:+.0f}%"`。
2. `edge_tts.Communicate(text, voice, rate=…).save(mp3_path)`（asyncio.run 包装）；ffmpeg 转 wav 并 `probe_media` 实测时长回填 `AudioResult.duration_s`。
3. 需联网、无 Key；失败抛 `ProviderError` 交给运行时重试。价格表 `per_call_cny=0`。
4. `register_provider("tts", "edge_tts", factory)`；config `[providers] tts="edge_tts"`。

## 7. 真实 ASR / OCR / VLM（仅清单）

- **ASR**（faster-whisper）：实现 `ASRProvider.transcribe(audio_path)`；模型本地缓存目录可配；`segments` 直接映射 `TranscriptSegment`。运行时统一派生 usage `{"segments": N}`，计价用 `per_call_cny`（本地算力可为 0）；如需按秒计价，扩展运行时 usage 派生后再用 `per_second_cny`。
- **OCR**（rapidocr-onnxruntime）：实现 `OCRProvider.read(frame_paths)`；每帧输出 `FrameText{t_s, texts, boxes}`；`t_s` 用 `app/core/media.frame_timestamp` 从帧文件名解析（命名约定 `frame_<秒>.png`）。
- **VLM**（视觉 LLM）：实现 `VLMProvider.inspect(frame_paths, question, json_schema)`；question 来自模板（如 `prompts/common/vlm_question/v1.md`）；图片 base64 入消息；输出 `{score, issues[{t_s, desc}]}`；证据截图由 QC 阶段用 ffmpeg 真实抽帧提供，适配器只引用时间戳。
- 三者注册/配置/计价方式与前述一致；阶段一默认 Mock，接口与文档已就位。

## 8. 缓存与观测

- 缓存键 = sha256(规范化 JSON{stage_key, provider, model, params, 模板 id+hash, 渲染提示词 hash, 输入产物内容 sha 排序列表, 资产 content_hash 排序, provider_impl_version})，不含 artifact_id，跨 Run 同内容可命中。LLM/VLM 的 params 内含 `json_schema_sha256`（schema 变化即失效）；非 LLM 的 params 由运行时从调用参数派生（时长/分辨率/种子/数量/输入文件哈希）。
- 命中：复用 blob（媒体文件从 blob 物化）、`model_call.cache_hit=1`、费用 0。
- 每次 attempt 一行 `model_call`（含模板 id/version/hash、渲染提示词全文 blob、usage、cost_cny、耗时、错误），事件表同步 `model_call` / `cache_hit` 事件。
- LLM 适配器自行返回 usage 与 cost_cny；非 LLM 能力的 usage 由运行时统一派生（video：candidates/duration_s，tts：duration_s，asr：segments，vlm/ocr：frames），适配器只需返回正确的结果模型，其余观测能力（缓存/重试/记录/脱敏）由运行时自动提供。
