# M1 适配层与 Mock Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans（本会话内联执行，用户已指定）。Steps use checkbox syntax.

**Goal:** 6 个 Provider Protocol + 全离线 Mock + AgyCli 真实 LLM 示例 + 提示词管理器 + model_call 记录 + 幂等缓存 + 注册表/统一装饰器 + schemas 导出 + `vp provider smoke` + 接入文档。

**Architecture:** Provider 只实现纯能力调用；注册表按 config 解析实例，统一运行时包装（缓存→超时→指数退避→model_call/事件记录→脱敏）。提示词全部在 `prompts/` 模板（Jinja2 StrictUndefined），渲染结果与模板哈希随调用落库。缓存键按 §5.3 规范化 JSON 哈希，命中复用 blob、费用 0。

**Tech Stack:** Python 3.12 + uv；pydantic v2、jinja2（新增）、structlog、typer、pytest；ffmpeg-full（lavfi/抽帧/ffprobe）；agy CLI（真实 LLM，子进程）。

**Spec:** docs/phase1-design.md（§3 选型、§5.2 model_call、§5.3 缓存键、§7 S2/S3 结构约束、§10.3、§11、§13 M1、§16）

## Global Constraints

- Python >=3.12；类型注解完整；禁止行内注释与单字母变量（docstring 允许）
- 密钥只从环境变量/config.local.toml；严禁进代码或日志；提示词严禁硬编码在代码里（静态扫描测试）
- 无预算字段/守卫；仅 cost_cny 记录；Mock 价格一律 0；价格表初值在 config.toml
- 真实 LLM 只接 agy CLI；视频生成/ASR/OCR/VLM 真实实现只留文档；edge-tts 为可选 extra（M4 实现）
- Mock 全离线仅依赖 ffmpeg；MockVideoGen 绝不生成类 UI 画面（纯 lavfi 渐变/测试图，无文字）
- 规范化 JSON = sort_keys + ensure_ascii=False + separators(",",":")（沿用 app/core/util.canonical_json_bytes）
- 不做 git commit（用户未要求）；所有命令 uv run 前缀；不做 M2+（状态机/队列/审核服务/阶段实现）

## 实测勘察（2026-11-27，本机）

- agy 真实调用路径（已验证成功 envelope）：`agy --input-format stream-json --output-format stream-json --json-schema <file> --model <m> --print-timeout <N>s --print ''`；stdin 一行 NDJSON：`{"event":"user","message":{"role":"user","content":[{"type":"text","text":"<prompt>"}]}}` 后关闭。
- 用户给定旗标组合 `--print --output-format json` 实测不可行：`--print` 必须带参数；纯 json 输出模式无 stdin 通路；`--print-timeout` 需要单位后缀 `s`。保留「prompt 走 stdin + --json-schema 强制结构化」的确认意图，改用 stream-json 通路（Ruling 记台账）。
- stdout NDJSON：`{"event":"init","init":{"model":…}}` … 末尾 `{"event":"result","result":{status:"SUCCESS"|"ERROR", response, error, structured_output?, usage:{input_tokens,output_tokens,thinking_tokens,cache_read_tokens,total_tokens}, duration_seconds, num_turns, conversation_id}}`；exit 0=成功。无 cost 字段→按价格表估算。
- 模型：`claude-sonnet-4-6` 本机可用（gemini 系区域不可用）；默认模型取 claude-sonnet-4-6。
- ffmpeg-full 含 gradients/testsrc2/sine/anullsrc/drawtext；解析经 app/core/ffmpeg.resolve_ffmpeg/ffprobe。

## Review Focus

1. 缓存键混入 artifact_id / 列表未排序 → 跨 Run 同内容不命中或伪命中（test_cache：同内容不同 artifact_id 命中；输入 sha 变化失效）
2. 渲染提示词含未声明变量 / 模板缺变量 → 静默空串而非报错（test_prompts：StrictUndefined 报错；front matter 变量校验）
3. 密钥出现在异常消息/params/日志/事件 → 泄漏（test_redaction：env 密钥值、sk-、Bearer、key= 模式全掩码；model_call.error 与 event.payload 落库前脱敏）
4. MockStoryboard 结构性约束被破坏（ui_visible+ai_generated / real 无 asset_id / gen_prompt 缺负向约束）→ 反目标（test_mock_llm：Storyboard.model_validate 通过 + 注入违规可开关）
5. 重试计数/退避错误、超时后不记录 error 行、缓存命中仍计费用 → 观测失真（test_runtime：attempts=max、每次 attempt 一行、命中 cost=0 且 cache_hit=1）

---

### Task 1: 提示词管理器 + 模板 + 静态扫描

**Files:**
- Create: `app/core/prompts.py`、`prompts/common/system/v1.md`、`prompts/s2/script/v1.md`、`prompts/s3/storyboard/v1.md`、`prompts/s3/ui_negative/v1.md`
- Modify: `pyproject.toml`（uv add jinja2）、`app/core/errors.py`（PromptError）
- Test: `tests/test_prompts/test_prompts.py`、`tests/test_prompts/test_static_scan.py`

**Interfaces:**
- `PromptError(PipelineError)`
- `RenderedPrompt`（frozen dataclass）：`template_id: str, template_version: str, template_hash: str, text: str, prompt_hash: str`（template_hash=文件 bytes sha256；prompt_hash=渲染文本 sha256）
- `PromptManager(prompts_dir: Path)`：`.load(template_id: str, version: str) -> PromptTemplate`；`.render(template_id: str, version: str, variables: dict[str, Any]) -> RenderedPrompt`
- 模板路径约定：id=`<stage>.<name>` → `prompts/<stage>/<name>/<version>.md`；front matter 必含 `id/version/variables`（variables 为列表，可空）；正文 Jinja2 StrictUndefined。
- 变量规则：声明变量必须全部提供、不允许多余变量，违反 → PromptError；未定义变量渲染 → PromptError（包装 jinja2 UndefinedError）。
- 模板内容：s2/script 与 s3/storyboard 正文末尾各含一个 ```json 围栏块，内容=`{{ context_json }}`（唯一变量）；s3/ui_negative 无变量，正文=「禁止出现任何 APP 界面/屏幕/UI 文字。」；common/system 变量=[product_name]。

**Steps:**
- [ ] 写失败测试：render 渲染含变量文本且 hash 正确（sha256 重算比对）；缺变量/多变量/模板不存在/front matter 缺字段 → PromptError；StrictUndefined（模板引用未声明变量）→ PromptError；ui_negative 渲染文本精确等于模板正文 strip。
- [ ] 静态扫描测试：ast 遍历 app/**/*.py 字符串常量，断言不含提示词标记 ["你是", "你的任务", "根据以下资料", "请输出", "禁止出现任何", "You are", "Your task"]；并断言 4 个模板文件存在且 front matter 合法。
- [ ] `uv run pytest tests/test_prompts -x` → FAIL（模块不存在）
- [ ] `uv add jinja2`；实现 PromptManager（yaml front matter 手工切分 `---`）；写 4 个模板
- [ ] `uv run pytest tests/test_prompts` → 全绿

### Task 2: 阶段输出模型 + schemas 导出

**Files:**
- Create: `app/stages/__init__.py`、`app/stages/models.py`、`scripts/export_schemas.py`
- Test: `tests/test_providers/test_schemas.py`

**Interfaces:**
- `SourceRef{asset_id: str, asset_version: int, field: str}`
- `Hook{lines: list[str], subtitle: str, duration_s: float(≤3.0), source_ref: SourceRef|None}`
- `ScriptSegment{idx: int, lines: list[str], subtitle: str, duration_s: float(>0), selling_point_ref: str|None, source_ref: list[SourceRef], visual_hint: str}`
- `Cta{lines: list[str], subtitle: str, style_ref: str|None, source_ref: SourceRef|None}`
- `Script{hook: Hook, segments: list[ScriptSegment](≥1), cta: Cta, total_duration_s: float}`（validator：total 与 hook+segments+cta 估计和一致±0.01；segments idx 从 0 连续）
- `SourceSpan{start_s: float, end_s: float, speed: float=1.0}`；`ShotAudio{voiceover: bool=True, sfx_ref: str|None}`
- `Shot{id: str, order: int, duration_s: float(>0), description: str, shot_type: str, source_type: Literal["real_recording","ai_generated","template","stock"], ui_visible: bool, asset_id: str|None, source_span: SourceSpan|None, gen_prompt: str|None, transition: Literal["cut","crossfade","slide"]="cut", subtitle_segment_idx: int, audio: ShotAudio}`
- `Storyboard{shots: list[Shot](≥1), bgm_ref: str|None}`；model_validator：ui_visible⇒source_type∈{real_recording,template}；ai_generated⇒ui_visible=False 且 gen_prompt 非空；real_recording/stock⇒asset_id 非空；subtitle_segment_idx 覆盖 0..max 连续且顺序不减。
- `EXPORT_MODELS: dict[str, type[BaseModel]]`（app/stages/models.py）：script/storyboard + assetlib 6 模型（product_profile/brand_kit/media_asset/user_review/audience_scene/compliance_rules）。
- `export_schemas(out_dir: Path) -> list[Path]`（scripts/export_schemas.py，可 import；`__main__` 用 load_settings().paths.schemas_dir）；文件=`<name>.json`，内容=model_json_schema() 经 sort_keys+indent=2+ensure_ascii=False。
- 注：模型放 app/stages/ 仅为数据定义（§12 阶段声明 Schema），不含任何阶段逻辑（M2/M3 范围）。

**Steps:**
- [ ] 失败测试：合法 Script/Storyboard round-trip；ui_visible+ai_generated 拒绝；ai_generated 缺 gen_prompt 拒绝；real_recording 缺 asset_id 拒绝；hook>3s 拒绝；export_schemas(tmp) 产出 8 个文件、script.json title=="Script"、storyboard.json 含 shots。
- [ ] `uv run pytest tests/test_providers/test_schemas.py -x` → FAIL
- [ ] 实现模型 + 导出脚本；`uv run python scripts/export_schemas.py` 生成 schemas/
- [ ] `uv run pytest tests/test_providers/test_schemas.py` → 绿

### Task 3: Provider 接口 + 结果模型 + 媒体工具

**Files:**
- Create: `app/providers/__init__.py`、`app/providers/base.py`、`app/core/media.py`
- Modify: `app/core/errors.py`（ProviderError/ProviderConfigError/ProviderTimeoutError/ProviderOutputError）
- Test: `tests/test_providers/test_base.py`

**Interfaces:**
- 结果模型（pydantic，base.py）：`LLMResponse{text: str, parsed: dict|None, usage: dict[str,Any], cost_cny: float=0.0, model_version: str|None, raw: dict|None, raw_ref: str|None}`；`VideoCandidate{path: Path, duration_s: float, resolution: tuple[int,int], seed: int}`；`AudioResult{path: Path, duration_s: float}`；`VLMIssue{t_s: float, desc: str}`；`VLMResult{score: float(0..1), issues: list[VLMIssue]}`；`TranscriptSegment{start_s: float, end_s: float, text: str}`；`Transcript{segments: list[TranscriptSegment]}`；`FrameText{t_s: float, texts: list[str], boxes: list[tuple[int,int,int,int]]}`
- Protocol（runtime_checkable）：每个含属性 `provider_name: str`、`model: str`、`impl_version: str`；方法：
  - `LLMProvider.complete(prompt: str, json_schema: dict|None = None, params: dict|None = None) -> LLMResponse`
  - `VideoGenProvider.generate(prompt: str, duration_s: float, resolution: tuple[int,int], seed: int, n: int) -> list[VideoCandidate]`
  - `TTSProvider.synthesize(text: str, voice: str, speed: float) -> AudioResult`
  - `VLMProvider.inspect(frame_paths: Sequence[Path], question: str, json_schema: dict|None = None) -> VLMResult`
  - `ASRProvider.transcribe(audio_path: Path) -> Transcript`
  - `OCRProvider.read(frame_paths: Sequence[Path]) -> list[FrameText]`
- `CAPABILITIES = ("llm","video_gen","tts","vlm","asr","ocr")`；`CAPABILITY_METHOD: dict[str,str]`（complete/generate/synthesize/inspect/transcribe/read）
- `app/core/media.py`：`probe_media(path: Path, ffprobe_binary: str="auto") -> MediaInfo{duration_s: float, width: int|None, height: int|None, codec: str|None}`（ffprobe -v error -show_format -show_streams -of json）；`extract_frame(video_path: Path, t_s: float, target: Path, ffmpeg_binary: str="auto") -> Path`（-ss t -frames:v 1）；`frame_timestamp(path: Path) -> float|None`（解析文件名 frame_1.500.png → 1.5，否则 None）。ffmpeg 非零退出 → ProviderError（stderr 截断 2000 字符）。

**Steps:**
- [ ] 失败测试：dummy 类实现 6 Protocol isinstance 通过；probe_media 对 ffmpeg lavfi 生成的 1s mp4 断言 duration≈1/width/height；extract_frame 产出真实 PNG（文件存在+魔数）；frame_timestamp 往返。
- [ ] `uv run pytest tests/test_providers/test_base.py -x` → FAIL；实现 → 绿

### Task 4: MockLLM

**Files:**
- Create: `app/providers/mock/__init__.py`、`app/providers/mock/llm.py`
- Test: `tests/test_providers/test_mock_llm.py`

**Interfaces:**
- `MockLLM(prompts: PromptManager, inject_violations: bool = False)`；provider_name="mock"、model="mock-llm"、impl_version="1"
- 确定性：seed = sha256(canonical_json({"prompt": prompt, "schema": json_schema, "params": params}))；同输入同输出（含 usage）。
- 上下文提取：prompt 中最后一个 ```json 围栏块 → dict；无则 {}。
- 分派：json_schema 的 `title`=="Script" → 脚本构造；=="Storyboard" → 分镜构造；其他/None → 按 schema required 属性类型确定性填充（string→"mock-"+seed[:8]，number→0，integer→0，boolean→False，array→[]，object→{}）。
- 脚本构造（context 键：brief{duration_target_s}、selling_points[{asset_id,asset_version,id,description,claimable,forbidden_phrases}]、compliance{banned_words}）：hook≤3s；每个 claimable 卖点一段（轮转），lines=[description]，source_ref=[{asset_id,asset_version,field:"selling_points.<id>"}]，selling_point_ref=id；cta 用最后一个卖点；durations 按段数均分 brief 目标时长；total=各段和；输出经 Script.model_validate。
- inject_violations=True：首段 source_ref 指向 claimable=False 卖点（context 存在时），且首段 lines 追加首个 banned_word（存在时）。
- 分镜构造（context 键：script{segments}、media[{asset_id,asset_version,id,kind,duration_s,license_status}]、shot_min_s/shot_max_s）：每段≥1 镜头；有可用 media（license≠unknown）→ real_recording+ui_visible=True+asset_id+source_span；否则 ai_generated+ui_visible=False+gen_prompt=description+" "+prompts.render("s3.ui_negative","v1",{}).text.strip()；输出经 Storyboard.model_validate。
- usage={"input_tokens": len(prompt)//4, "output_tokens": len(text)//4}；cost_cny=0；text=canonical JSON；parsed=model_dump。

**Steps:**
- [ ] 失败测试：同输入两次 complete 全等、异输入不同；Script schema+context → parsed 过 Script 校验、每段 source_ref 指向 claimable 卖点且 asset_id/version 原样；Storyboard schema+media context → 过校验、real 镜头带 asset_id、ai 镜头 gen_prompt 含负向约束文本；无 media → 全 ai_generated；inject_violations → 存在指向非 claimable 的 ref 与 banned_word；无 schema → 确定性填充；无 json 块不崩。
- [ ] `uv run pytest tests/test_providers/test_mock_llm.py -x` → FAIL；实现 → 绿

### Task 5: MockVideoGen + MockTTS

**Files:**
- Create: `app/providers/mock/video.py`、`app/providers/mock/tts.py`
- Test: `tests/test_providers/test_mock_media.py`

**Interfaces:**
- `MockVideoGen(work_dir: Path, ffmpeg_binary: str="auto")`；model="mock-video"、impl_version="1"。generate：n 个候选，seed_i=seed+idx；颜色对由 sha256(seed_i) 派生（c0/c1 十六进制）；`-f lavfi -i gradients=s=<w>x<h>:c0=0x…:c1=0x…:d=<dur>:r=30 -t <dur> -c:v libx264 -pix_fmt yuv420p -movflags +faststart`；文件名 `mockgen_<seed>_<idx>.mp4`（work_dir 下，幂等覆盖）；无任何文字/UI 元素；subprocess timeout=600s。
- `MockTTS(work_dir: Path, ffmpeg_binary: str="auto")`；model="mock-tts"。synthesize：字数=非空白字符数；duration=max(0.5, 字数/(4.5*speed))；频率=300+int(sha256(voice),16)%300；`-f lavfi -i sine=frequency=<f>:duration=<dur> -af afade=t=in:d=0.05,afade=t=out:st=<dur-0.05>:d=0.05 -ar 44100 -ac 1 -c:a pcm_s16le` → `mocktts_<sha256(text|voice|speed)[:16]>.wav`；返回 AudioResult(path, duration)。

**Steps:**
- [ ] 失败测试（真实 ffmpeg+ffprobe）：generate(3s, (540,960), seed=7, n=2) → 2 个 mp4 存在、probe duration≈3±0.15、分辨率精确、两候选文件内容不同；同 seed 重跑字节一致（确定性）；synthesize("你好世界"×5, speed=1) → wav 存在、probe duration≈估算±0.1、speed=2 时长减半。
- [ ] `uv run pytest tests/test_providers/test_mock_media.py -x` → FAIL；实现 → 绿

### Task 6: MockASR + MockVLM + MockOCR

**Files:**
- Create: `app/providers/mock/asr.py`、`app/providers/mock/vlm.py`、`app/providers/mock/ocr.py`
- Test: `tests/test_providers/test_mock_av.py`

**Interfaces:**
- `MockASR(reference: Transcript|None=None, inject_errors: bool=False)`；model="mock-asr"。transcribe：有 reference → 原样返回（inject_errors → 首段 text 去尾字）；无 → ffprobe 时长均分 2 段，text="模拟转写段落一/二"（内容数据非提示词）；确定性 seed=音频文件 sha256。
- `MockVLM(inject_issues: bool=False)`；model="mock-vlm"。inspect：seed=sha256(question+各帧文件 sha256)；score=round(0.75+(int(seed[:8],16)%25)/100, 2)；issues：inject_issues 或 seed 偶 → 1 条 {t_s: frame_timestamp(首帧) or 0.0, desc:"模拟画面问题：轻微抖动"}；否则 []。
- `MockOCR(known_texts: list[str]|None=None, inject_garbled: bool=False)`；model="mock-ocr"。read：每帧 FrameText{t_s: frame_timestamp or idx, texts: known_texts or [], boxes: [(60,1600,960,120)]*len}；inject_garbled → texts 追加 "???"。

**Steps:**
- [ ] 失败测试：ASR reference 往返/注入缺字/无 reference 用真实 wav 时长；VLM 同输入同分、inject_issues 必有问题且 t_s 来自真实抽帧文件名；OCR known_texts 回显、空输入 []、乱码注入。
- [ ] `uv run pytest tests/test_providers/test_mock_av.py -x` → FAIL；实现 → 绿

### Task 7: 缓存

**Files:**
- Create: `app/storage/cache.py`
- Test: `tests/test_cache/test_cache.py`

**Interfaces:**
- `CacheKeyParts`（frozen dataclass）：`stage_key: str|None, provider: str, model: str, params: dict, prompt_template_id: str|None, prompt_template_hash: str|None, rendered_prompt_hash: str|None, input_shas: Sequence[str], asset_hashes: Sequence[str], provider_impl_version: str`
- `compute_cache_key(parts: CacheKeyParts) -> str`：sha256(canonical_json({…全部字段，input_shas/asset_hashes 排序后列表…}))；不含 artifact_id、不含模板 version 字符串（hash 已覆盖）。
- `CacheHit{blob_sha: str, payload_meta: dict}`；`CacheStore(db: Database, blobs: BlobStore)`：`.get(key) -> CacheHit|None`（命中 hit_count+1）、`.put(key, blob_sha, payload_meta) -> None`（重复 put 幂等不重置 hit_count）、`.blob_bytes(hit) -> bytes`。

**Steps:**
- [ ] 失败测试：同 parts 同键；input_shas 乱序同键；artifact_id 不同但 sha 同 → 同键；任一字段变 → 键变；params 键序无关；put/get 往返、hit_count 递增、miss None。
- [ ] `uv run pytest tests/test_cache -x` → FAIL；实现 → 绿

### Task 8: 密钥脱敏 + 日志 processor + 事件脱敏

**Files:**
- Create: `app/core/redaction.py`
- Modify: `app/core/logging.py`（processors 与 foreign_pre_chain 加 redact）、`app/storage/repositories.py`（EventRepo.append payload 脱敏）
- Test: `tests/test_providers/test_redaction.py`

**Interfaces:**
- `REDACTED = "***REDACTED***"`
- `redact_text(text: str) -> str`：掩码 ① env 中名含 KEY/TOKEN/SECRET/PASSWORD 且值长≥8 的实际值 ② `sk-[A-Za-z0-9_-]{8,}` ③ `Bearer <token>` ④ `(api[_-]?key|token|secret|password|authorization)\s*[=:]\s*<非空白串>`（保留键名，值→REDACTED；大小写不敏感）。
- `redact_obj(value: Any) -> Any`：递归 dict/list/tuple/str；其他原样。
- `redact_processor(logger, method_name, event_dict) -> dict`：structlog processor，对 event_dict 全值 redact_obj。
- EventRepo.append：payload=redact_obj(payload) 后落库。

**Steps:**
- [ ] 失败测试：四种模式逐一掩码；嵌套 dict/list 递归；env 密钥值替换（monkeypatch setenv）；正常文本不动；EventRepo 落库 payload 无密钥原文；configure_logging 后 logger.info 携带密钥 → app.jsonl 无原文。
- [ ] `uv run pytest tests/test_providers/test_redaction.py -x` → FAIL；实现 → 绿（含既有 test_core 日志测试回归）

### Task 9: 运行时包装 + ModelCallRepo

**Files:**
- Create: `app/providers/runtime.py`
- Modify: `app/storage/repositories.py`（ModelCallRepo）
- Test: `tests/test_providers/test_runtime.py`

**Interfaces:**
- `CallContext`（dataclass，全默认空）：`stage_key: str|None, run_id: str|None, stage_run_id: str|None, artifact_id: str|None, trace_id: str|None, input_shas: Sequence[str]=(), asset_hashes: Sequence[str]=(), prompt: RenderedPrompt|None=None`
- `ModelCallRepo(db)`：`.create(**fields) -> str`（§5.2 全字段）、`.list_for_stage(stage_run_id) -> list[Row]`、`.get(id) -> Row`
- `ProviderRuntime(settings: Settings, db: Database, blobs: BlobStore, cache: CacheStore, events: EventRecorder, work_dir: Path, pricing: PricingTable)`：`.invoke(capability: str, provider: Any, args: tuple, kwargs: dict, context: CallContext|None) -> Any`
- 包装协议：6 个薄包装类（WrappedLLM/WrappedVideoGen/WrappedTTS/WrappedVLM/WrappedASR/WrappedOCR），方法与 Protocol 同签名 + 可选 keyword `context: CallContext|None=None`，内部调 runtime.invoke。
- invoke 流程：算键（provider/model/impl_version + context + 方法 prompt 文本 hash）→ cache.get 命中 → 反序列化结果（LLM cost=0；媒体从 blob 物化到 work_dir）→ model_call(cache_hit=1, cost=0) + cache_hit 事件 → 返回；未命中 → ThreadPoolExecutor 超时执行（llm/video/tts 用各自 timeout，其余 aux_timeout_s=60 新增 RetryConfig 字段）→ 失败指数退避重试（delay=backoff_base_s*4**retry_index，max_attempts 次；ProviderConfigError 不重试）→ 每次 attempt 记一行 model_call（成功行含 usage/cost/duration/blob；失败行 error 脱敏）→ 成功写 cache + model_call 事件。
- 序列化：llm → blob=canonical_json({text,parsed,usage,model_version,raw})，raw_ref=blobs.put(raw)；video → 每候选文件入 blob，blob=canonical_json({"candidates":[{blob_sha,duration_s,resolution,seed}…]})；tts → 文件 blob + meta{duration_s}；asr/vlm/ocr → canonical_json(model_dump)。命中物化文件名 `cache_<key[:12]>_<idx>.<ext>`。
- usage 派生（非 LLM）：video {"candidates": n, "duration_s": Σ}；tts {"duration_s"}；asr {"segments"}；vlm/ocr {"frames"}；cost=pricing.estimate_cost_cny(model, usage)。
- 渲染提示词 blob：context.prompt.text 优先，否则方法 prompt/question 参数；有模板时记 id/version/hash。
- PricingTable 协议本任务先以 stub 注入（`.estimate_cost_cny(model: str, usage: dict) -> float`），Task 10 提供实现。

**Steps:**
- [ ] 失败测试（fake provider 计数/可控失败）：成功 → model_call 一行全字段（模板 id/version/hash、渲染 blob 可读回全文、usage/cost/duration>0、cache_hit=0）+ 事件；二次同 context 调用 → cache_hit=1、cost=0、provider 只被调 1 次、结果等值；input_shas 变 → 重调；失败 2 次后成功 → 3 行（前两行 error 非空且已脱敏）、退避 delay 序列 1×/4×（monkeypatch sleep 记录）；全失败 → 抛 ProviderError、attempts=max、无缓存写入；超时（sleep>timeout）→ ProviderTimeoutError + error 行；video fake 产真实小文件 → 命中后物化文件存在且字节一致；LLM 命中 raw_ref blob 存在。
- [ ] `uv run pytest tests/test_providers/test_runtime.py -x` → FAIL；实现 → 绿

### Task 10: 价格表 + 配置扩展 + 注册表

**Files:**
- Create: `app/core/pricing.py`、`app/providers/registry.py`
- Modify: `app/core/config.py`（ProvidersConfig.overrides/agy_cli、RetryConfig.aux_timeout_s、Settings.pricing）、`config.toml`
- Test: `tests/test_providers/test_registry.py`

**Interfaces:**
- `ModelPrice{input_cny_per_mtok: float=0, output_cny_per_mtok: float=0, cache_read_cny_per_mtok: float=0, per_call_cny: float=0, per_second_cny: float=0}`；`PricingConfig{models: dict[str, ModelPrice]}`；`PricingTable(config: PricingConfig)`：`.estimate_cost_cny(model: str, usage: dict) -> float`（input/output/cache_read_tokens→百万 token 单价；usage.seconds→per_second；否则 per_call；未知模型→0.0 并 warning 日志）。
- config 新增：`[providers.overrides.<stage>] <capability>="<name>"`；`[providers.agy_cli] model="claude-sonnet-4-6" binary="agy"`；`[pricing.models."mock-llm"]` 等 6 个 mock 全 0 + claude-sonnet-4-6 input=21.6/output=108.0/cache_read=2.16（CNY/百万 token，估算初值可改）。
- `register_provider(capability: str, name: str, factory: Callable[[ProviderContext], Any])`；`ProviderContext`（dataclass）：settings/prompts/work_dir/pricing。
- `ProviderRegistry(settings, db, blobs, work_dir, prompts: PromptManager|None=None)`：内部建 CacheStore/EventRecorder/PricingTable/ProviderRuntime；`.get(capability: str, stage_key: str|None=None) -> Wrapped*`；解析顺序 overrides[stage_key][capability] > providers.<capability>；未知 capability/name → ProviderConfigError；实例缓存 (capability,name)。
- 内置注册：mock 全 6 个（工厂在 registry.py 顶部注册；MockLLM 用 ProviderContext.prompts，缺省 PromptManager(settings.paths.prompts_dir)）；agy_cli 仅 llm（Task 11 注册）。

**Steps:**
- [ ] 失败测试：价格估算（token 用量×单价、cache_read、未知模型 0、per_second）；config 加载 overrides/agy_cli/pricing 默认与 toml 覆写；registry.get 六能力全 mock 且 isinstance 对应 Protocol；stage 覆写生效（S2 llm 覆写为自定义 fake 注册名）；未知 name 报错；同 name 复用实例。
- [ ] `uv run pytest tests/test_providers/test_registry.py -x` → FAIL；实现 → 绿

### Task 11: AgyCliLLMProvider

**Files:**
- Create: `app/providers/agy_cli/__init__.py`、`app/providers/agy_cli/provider.py`
- Modify: `app/providers/registry.py`（注册 agy_cli llm 工厂）
- Test: `tests/test_providers/test_agy_cli.py`

**Interfaces:**
- `AgyCliLLMProvider(model: str, pricing: PricingTable, binary: str="agy", timeout_s: float=120.0)`；provider_name="agy_cli"、impl_version="1"。
- complete：schema 写临时文件（tempfile，用后删）；argv=`[binary, "--input-format","stream-json","--output-format","stream-json","--json-schema",<file>,"--model",model,"--print-timeout",f"{ceil(timeout_s)}s","--print",""]`；params 支持 `effort`→`--effort <v>`（其余键仅入缓存键）；stdin=单行 NDJSON user 事件（勘察格式）+关闭；subprocess.run(timeout=timeout_s+10)。
- 解析：stdout 逐行 json；取最后一个 event=="result" 的 result；init 事件 model → model_version；status!="SUCCESS" 或 exit≠0 → ProviderError（redact_text(stderr/error)）；parsed=structured_output（缺失时尝试 json.loads(response)，失败 → ProviderOutputError）；usage=envelope.usage；cost=pricing.estimate_cost_cny(model, usage)；raw=envelope。
- 超时 → ProviderTimeoutError；binary 不存在 → ProviderConfigError（不重试）。

**Steps:**
- [ ] 失败测试（fake agy 可执行脚本写入 tmp_path：回显 canned NDJSON、记录 argv/stdin 到文件）：成功 → parsed/usage/cost/model_version/raw 正确、argv 含 stream-json 与 schema 文件路径且 schema 内容正确、stdin 含 prompt 全文、--print-timeout 带 s；ERROR envelope → ProviderError 且消息脱敏；exit≠0 → ProviderError；sleep 超时 → ProviderTimeoutError；binary 缺失 → ProviderConfigError；经 registry+runtime 集成：二次调用 cache_hit（fake 计数 1 次）。
- [ ] `uv run pytest tests/test_providers/test_agy_cli.py -x` → FAIL；实现 → 绿
- [ ] 真实 CLI 手工验证一次（claude-sonnet-4-6，小 schema），台账记录 envelope 与费用估算

### Task 12: CLI smoke + 接入文档 + 全量验证

**Files:**
- Modify: `app/cli/main.py`（provider 子命令）、`README.md`、`pyproject.toml`（optional extra tts=["edge-tts>=6.1"]，仅声明不实现）
- Create: `docs/provider-integration.md`
- Test: `tests/test_providers/test_smoke.py`

**Interfaces:**
- `vp provider smoke [--product flownote]`：全 Mock 走查——load_library 构造 context（asset_id=f"asset_demo_{id}"、version=1）→ PromptManager 渲染 s2.script → registry.get("llm").complete(schema=Script) → 渲染 s3.storyboard → complete(schema=Storyboard) → MockVideoGen.generate(3s, 配置分辨率, n=2) → MockTTS.synthesize(脚本 hook 台词) → extract_frame(mp4, 1.5s) → MockVLM.inspect + MockOCR.read → MockASR.transcribe(wav) → 重复首次 LLM 调用演示 cache_hit。产物落 `data/provider-smoke/`（script.json/storyboard.json/shot_cand_*.mp4/voiceover.wav/frame_1.500.png）；probe_media 断言 mp4/wav 可播放；打印各步行数/费用/缓存命中与文件清单；model_call/事件落库；失败 exit 1。
- 文档章节：agy CLI（实测旗标/envelope/价格表/如何换模型）、OpenAI 兼容 HTTP 实现清单（base_url/env Key/response_format=json_schema/重试映射）、其他 CLI harness 清单、视频生成/ASR/OCR/VLM 实现清单（实现哪个 Protocol+注册+配置+价格表）、edge-tts extra 说明。

**Steps:**
- [ ] 失败测试：CliRunner + tmp config（绝对路径）跑 smoke → exit 0、6 类产物存在、mp4 duration≈3、db model_call ≥7 行且含 cache_hit=1 行、全部 cost=0。
- [ ] `uv run pytest tests/test_providers/test_smoke.py -x` → FAIL；实现 → 绿
- [ ] `uv run pytest tests/test_providers tests/test_cache tests/test_prompts` 全绿；`uv run pytest` 全量回归；`uv run vp provider smoke` 实跑 + ffprobe 核验；台账记录

---

## Self-Review 结论

- 覆盖核对：交付物 1→T3；2→T4/5/6；3→T11；4→T1；5→T9；6→T7/T9；7→T8/9/10；8→T2；9→T12/T10；10→T12。
- 类型一致性：RenderedPrompt/CallContext/PricingTable/ProviderContext 跨任务签名已对齐；runtime 的 pricing 依赖在 T9 用 stub、T10 补实现（接口先定）。
- Review Focus 五项均已落到对应任务测试。
