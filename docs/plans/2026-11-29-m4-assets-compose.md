# M4 素材准备与音视频合成（S4 与 S5）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 S4（素材生成、录屏裁剪预览、分段 TTS 配音、单镜头重生成、人工选片/上传替换与审批守卫）和 S5（确定性 FFmpeg 合成引擎：时间轴向配音对齐、手机框/Logo/安全区 CTA 叠加、ASS 硬字幕烧录、BGM sidechain ducking + loudnorm、双版本输出与 ffprobe 规格实测），并补充可选 `EdgeTTSProvider` 真实配音适配器与 CLI 交互。

**Architecture:** 基于 M1 Provider 运行时与 M2/M3 状态机及不可变产物存储，在服务层引入 `JobRepo`（真实读写 SQLite `job` 表镜头级/配音子任务）与 `AssetBundleService`（统一承载全量执行与单镜头增量重生成/选片/上传/换音色重配音，保留已有 `selections` 与 `StageRun.attempt`）；在合成层构建纯确定性无副作用的 `ComposePlanner` + `ASS` 字幕生成器 + `FFmpegBuilder`，将 `AssetBundle` 与 `BrandKit` 编译为 `ComposePlan` 与可审计的 `filter_complex` 命令输出 `preview.mp4`（水印/CRF 28）与 `final.mp4`（无水印无可见 AI 角标/CRF 20）。

**Tech Stack:** Python 3.12 + uv；pydantic v2、sqlite3（WAL）、ffmpeg-full（libass / freetype / sidechaincompress / loudnorm）+ ffprobe、typer、edge-tts（可选 extra）、pytest。

**Spec:** `docs/phase1-design.md`（§2.2、§5.2–5.3、§6、§7 S4/S5、时间轴与镜头映射规则、§9.2、§11、§13 M4、§16）

---

## Global Constraints

- Python >= 3.12；严格类型注解；禁止在 `app/**/*.py` 中硬编码提示词标记字符（`tests/test_prompts/test_static_scan.py` 必须持续通过）。
- **无 Key 全离线可跑**：默认配置（`MockVideoGen` + `MockTTS`）无需任何 API Key 或联网即可跑通 S4→S5 并产出真实可播放视频；`edge-tts` 为可选 extra（`pyproject.toml` 已声明 `tts = ["edge-tts>=6.1"]`），采用延迟导入，未安装时不影响离线流程。
- **产物槽位收口**：S4 `output_slots = ["asset_bundle"]`，S5 `output_slots = ["composed_video"]`；所有版本写入遵循 `artifact_version` 不可变与血缘规则。
- **S4 选片严格人工关卡**：`real_recording` / `stock` / `template` 镜头在 S4 执行时自动写入默认 `selection`；`ai_generated` 镜头初始不自动预选，必须经 `select` 或 `upload` 明确挑选后才能 `approve`，存在 `failed` 或未挑选镜头或缺失配音时 `approve` 拦截报错。
- **S4 局部增量原则**：单镜头重生成、选片、上传替换、重配音均在当前 `StageRun` 下生成新的不可变 `AssetBundle` 版本，不新建 `StageRun.attempt`，保留其余镜头已有 `selections`；人工上传替换不回写 S3 `Storyboard`，由 `selections` 记录 `resolved_source_type` 供 S5 消费。
- **配音与时间轴规则**：S4 按 `script.segments[0..n-1]` 逐段合成配音并拼接，实测每段时长作为权威 `segment_timings`；`cta` 在 S5 中仅作为末尾安全区视觉叠加呈现，不额外占用配音段。
- **合规与画质规范**：`final.mp4` 无水印且**无可见「AI生成」角标**（CRF 20，AI 声明写入元数据 `ai_label_declared=true` 与 `ComposedVideo` 模型）；`preview.mp4` 带预览水印（CRF 28）。
- 遵循 TDD：`Step 1 (编写失败测试) -> Step 2 (验证失败) -> Step 3 (最小实现) -> Step 4 (验证通过) -> Step 5 (提交)`。

---

## File Structure

```text
config.toml                                   # 新增 [providers.edge_tts], [compose], [pricing.models."edge-tts"]
templates/
└── compose/
    └── vertical_9x16.json                    # 9:16 竖屏合成布局模板
schemas/
├── asset_bundle.json                         # 导出的 AssetBundle JSON Schema
└── composed_video.json                       # 导出的 ComposedVideo JSON Schema
app/
├── core/
│   ├── config.py                             # 新增 EdgeTtsConfig, ComposeConfig
│   ├── events.py                             # 新增 EventType.SUBJOB_FAILED / SHOT_SELECTED / ASSET_UPLOADED / COMPOSE_EXECUTED
│   └── media.py                              # 新增 VideoSpecs 探测函数 probe_video_specs
├── storage/
│   └── repositories.py                       # 新增 JobRepo
├── providers/
│   ├── edge_tts/
│   │   ├── __init__.py
│   │   └── provider.py                       # EdgeTTSProvider（延迟导入 edge_tts + ffmpeg 转码 WAV）
│   └── registry.py                           # 注册 tts="edge_tts"
├── stages/
│   ├── models.py                             # 新增 AssetBundle, ShotCandidate, RecordingClip, SegmentTiming, VoiceoverTrack, ShotSelection, ComposePlan, TimelineItem, OverlaySpec, AudioMixSpec, VideoSpecs, ComposedVideo
│   ├── base.py                               # StageContext 新增 get_project_asset_dir()
│   ├── s4_assets.py                          # S4 Runner（委托 AssetBundleService）
│   ├── s5_compose.py                         # S5 Runner（委托 ComposePlanner + ASS + FFmpegBuilder + probe_video_specs）
│   └── builtins.py                           # 注册 S4/S5 Runner 并更新 output_slots
├── compose/
│   ├── __init__.py
│   ├── templates.py                          # ComposeTemplate 模型与加载器
│   ├── subtitles.py                          # ASS 字幕生成器（BrandKit.subtitle_style + 自动换行）
│   ├── planner.py                            # ComposePlanner（时间轴对齐算法 + 叠加/音频计划）
│   └── ffmpeg_builder.py                     # FFmpegBuilder（filter_complex 构建与执行）
├── services/
│   ├── s4_assets.py                          # AssetBundleService（全量子任务、单镜头重生成、选片、上传替换、重配音）
│   └── review.py                             # ReviewService 新增 S4 approve 守卫、select_s4_shot、upload_s4_shot
└── cli/
    └── main.py                               # 扩展 vp review select/upload/regenerate 支持 S4 细粒度操作
tests/
├── test_providers/
│   ├── test_schemas.py                       # 增补 AssetBundle / ComposedVideo Schema 测试
│   └── test_edge_tts.py                      # EdgeTTSProvider 单元测试（含缺失报错与 mock 合成）
├── test_job_repo.py                          # JobRepo 状态流转单测
├── test_s4_assets.py                         # S4 子任务、失败隔离、单镜头重生成、选片、上传替换、approve 守卫测试
├── test_compose.py                           # ComposePlanner、ASS 字幕、FFmpegBuilder 命令与真实 ffmpeg/ffprobe 规格断言
├── test_e2e_m4_assets_compose.py             # S0->S5 离线全 Mock 端到端出片测试
├── test_stage_registry.py                    # 更新 S4/S5 output_slots 断言
└── test_e2e_orchestration.py                 # 适配 S4 选片守卫与 templates_dir 配置
```

---

### Task 1: 数据模型、Schema 导出、配置与合成模板

**Files:**
- Modify: `app/stages/models.py`
- Modify: `app/core/config.py`
- Modify: `app/core/events.py`
- Modify: `app/core/media.py`
- Modify: `config.toml`
- Create: `templates/compose/vertical_9x16.json`
- Modify: `tests/test_providers/test_schemas.py`

**Interfaces:**
- Produces in `app/stages/models.py`:
  - `ShotCandidate(candidate_idx: int, provider: str, model: str, params: dict[str, Any], seed: int, blob_sha: str, video_path: str, duration_s: float, resolution: tuple[int, int], cost_cny: float = 0.0)`
  - `RecordingClip(shot_id: str, source_type: SourceType, asset_id: str | None = None, span: SourceSpan | None = None, blob_sha: str, preview_path: str, duration_s: float, resolution: tuple[int, int])`
  - `SegmentTiming(segment_idx: int, text: str, start_s: float, end_s: float, duration_s: float, audio_path: str)`
  - `VoiceoverTrack(script_version_ref: int, voice: str, speed: float, provider: str, blob_sha: str, audio_path: str, duration_s: float, segment_timings: list[SegmentTiming])`
  - `ShotSelection(shot_id: str, resolved_source_type: Literal["real_recording", "ai_generated", "template", "stock", "manual_upload"], candidate_idx: int | None = None, asset_ref: str | None = None, blob_sha: str, media_path: str, duration_s: float, is_manual_upload: bool = False)`
  - `AssetBundle(candidates: dict[str, list[ShotCandidate]] = {}, clips: dict[str, RecordingClip] = {}, voiceover: VoiceoverTrack | None = None, selections: dict[str, ShotSelection] = {}, shot_errors: dict[str, str] = {}, voiceover_error: str | None = None)`
  - `TimelineItem(shot_id: str, segment_idx: int, source_path: str, resolved_source_type: str, ui_visible: bool, source_duration_s: float, target_duration_s: float, fit_mode: Literal["trim", "slow", "loop", "freeze"], transition: Literal["cut", "crossfade", "slide"], start_s: float, end_s: float)`
  - `OverlaySpec(kind: Literal["phone_frame", "logo", "cta", "watermark"], asset_path: str | None = None, text: str | None = None, x: int, y: int, width: int | None = None, height: int | None = None, start_s: float = 0.0, end_s: float | None = None, style: dict[str, Any] = {})`
  - `AudioMixSpec(voiceover_path: str, bgm_path: str | None = None, bgm_volume: float = 0.25, ducking_threshold: float = 0.03, ducking_ratio: float = 6.0, ducking_attack_ms: int = 20, ducking_release_ms: int = 250, loudnorm_i: float = -16.0)`
  - `ComposePlan(template_id: str, template_version: str, width: int, height: int, fps: int, total_duration_s: float, timeline: list[TimelineItem], subtitle_ass_path: str, overlays: list[OverlaySpec] = [], audio_mix: AudioMixSpec, ai_label_declared: bool = True)`
  - `VideoSpecs(width: int, height: int, fps: float, duration_s: float, bitrate_kbps: float, size_bytes: int, video_codec: str, audio_codec: str | None = None)`
  - `ComposedVideo(compose_plan: ComposePlan, preview_path: str, preview_blob_sha: str, final_path: str, final_blob_sha: str, specs: VideoSpecs)`
  - `EXPORT_MODELS` 新增 `"asset_bundle": AssetBundle` 与 `"composed_video": ComposedVideo`。
- Produces in `app/core/config.py`:
  - `EdgeTtsConfig(voice: str = "zh-CN-XiaoxiaoNeural", rate: str = "+0%", volume: str = "+0%")`
  - `ComposeConfig(template: str = "vertical_9x16", bgm_volume: float = 0.25, ducking_threshold: float = 0.03, ducking_ratio: float = 6.0, ducking_attack_ms: int = 20, ducking_release_ms: int = 250, loudnorm_i: float = -16.0, xfade_duration_s: float = 0.3, preview_watermark_text: str = "预览 PREVIEW", cta_duration_s: float = 3.0)`
  - `ProvidersConfig.edge_tts: EdgeTtsConfig`、`Settings.compose: ComposeConfig`
- Produces in `app/core/events.py`:
  - `EventType.SUBJOB_FAILED = "subjob_failed"`
  - `EventType.SHOT_SELECTED = "shot_selected"`
  - `EventType.ASSET_UPLOADED = "asset_uploaded"`
  - `EventType.COMPOSE_EXECUTED = "compose_executed"`
- Produces in `app/core/media.py`:
  - `probe_video_specs(path: Path, ffprobe_binary: str = "auto") -> VideoSpecs`

- [ ] **Step 1: 编写新增模型与 Schema 导出测试用例**

在 `tests/test_providers/test_schemas.py` 末尾追加测试，并同步更新 `test_export_schemas_writes_all_models` 中的预期模型集合：

```python
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    ComposedVideo,
    ComposePlan,
    OverlaySpec,
    RecordingClip,
    SegmentTiming,
    ShotCandidate,
    ShotSelection,
    TimelineItem,
    VideoSpecs,
    VoiceoverTrack,
)


def test_asset_bundle_and_composed_video_round_trip() -> None:
    bundle = AssetBundle(
        candidates={
            "shot_02": [
                ShotCandidate(
                    candidate_idx=0,
                    provider="mock",
                    model="mock-video",
                    params={"seed": 100},
                    seed=100,
                    blob_sha="a" * 64,
                    video_path="/tmp/cand_0.mp4",
                    duration_s=3.0,
                    resolution=(1080, 1920),
                    cost_cny=0.0,
                )
            ]
        },
        clips={
            "shot_01": RecordingClip(
                shot_id="shot_01",
                source_type="real_recording",
                asset_id="rec_quick_capture",
                blob_sha="b" * 64,
                preview_path="/tmp/clip_01.mp4",
                duration_s=3.0,
                resolution=(1080, 1920),
            )
        },
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="mock-zh-female",
            speed=1.0,
            provider="mock",
            blob_sha="c" * 64,
            audio_path="/tmp/vo.wav",
            duration_s=6.0,
            segment_timings=[
                SegmentTiming(
                    segment_idx=0,
                    text="3 秒快速记录",
                    start_s=0.0,
                    end_s=3.0,
                    duration_s=3.0,
                    audio_path="/tmp/vo_0.wav",
                ),
                SegmentTiming(
                    segment_idx=1,
                    text="AI 自动整理",
                    start_s=3.0,
                    end_s=6.0,
                    duration_s=3.0,
                    audio_path="/tmp/vo_1.wav",
                ),
            ],
        ),
        selections={
            "shot_01": ShotSelection(
                shot_id="shot_01",
                resolved_source_type="real_recording",
                asset_ref="rec_quick_capture",
                blob_sha="b" * 64,
                media_path="/tmp/clip_01.mp4",
                duration_s=3.0,
            )
        },
    )
    restored_bundle = AssetBundle.model_validate(json.loads(bundle.model_dump_json()))
    assert restored_bundle == bundle

    composed = ComposedVideo(
        compose_plan=ComposePlan(
            template_id="vertical_9x16",
            template_version="v1",
            width=1080,
            height=1920,
            fps=30,
            total_duration_s=6.0,
            timeline=[
                TimelineItem(
                    shot_id="shot_01",
                    segment_idx=0,
                    source_path="/tmp/clip_01.mp4",
                    resolved_source_type="real_recording",
                    ui_visible=True,
                    source_duration_s=3.0,
                    target_duration_s=3.0,
                    fit_mode="trim",
                    transition="cut",
                    start_s=0.0,
                    end_s=3.0,
                )
            ],
            subtitle_ass_path="/tmp/subtitles.ass",
            overlays=[OverlaySpec(kind="logo", asset_path="/tmp/logo.png", x=60, y=120, width=120, height=120)],
            audio_mix=AudioMixSpec(voiceover_path="/tmp/vo.wav"),
            ai_label_declared=True,
        ),
        preview_path="/tmp/preview.mp4",
        preview_blob_sha="d" * 64,
        final_path="/tmp/final.mp4",
        final_blob_sha="e" * 64,
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=6.0,
            bitrate_kbps=6500.0,
            size_bytes=4800000,
            video_codec="h264",
            audio_codec="aac",
        ),
    )
    restored_composed = ComposedVideo.model_validate(json.loads(composed.model_dump_json()))
    assert restored_composed == composed
```

并将 `test_export_schemas_writes_all_models` 中的集合加入 `"asset_bundle"` 和 `"composed_video"`。

- [ ] **Step 2: 运行测试验证失败**

Run: `uv run pytest tests/test_providers/test_schemas.py`
Expected: FAIL (`ImportError: cannot import name 'AssetBundle' from 'app.stages.models'`).

- [ ] **Step 3: 实现模型、配置、事件常量、视频规格探测与模板文件**

1. 在 `app/stages/models.py` 添加上述 Pydantic V2 模型（包含对 `SegmentTiming` `end_s > start_s` 与 `AssetBundle` / `ComposedVideo` 的基础字段校验），并将其加入 `EXPORT_MODELS`。
2. 在 `app/core/config.py` 添加 `EdgeTtsConfig`（挂载在 `ProvidersConfig.edge_tts`）与 `ComposeConfig`（挂载在 `Settings.compose`）。
3. 在 `app/core/events.py` 添加 `SUBJOB_FAILED`、`SHOT_SELECTED`、`ASSET_UPLOADED`、`COMPOSE_EXECUTED`。
4. 在 `app/core/media.py` 添加 `probe_video_specs(path: Path, ffprobe_binary: str = "auto") -> VideoSpecs`：执行 `ffprobe -v error -show_format -show_streams -of json`，解析 `width`、`height`、`r_frame_rate`（分数转 `float`）、`format.duration`、`format.bit_rate / 1000.0`、`path.stat().st_size`、`video_stream.codec_name`、`audio_stream.codec_name`。
5. 在 `config.toml` 添加 `[providers.edge_tts]`、`[compose]` 及 `[pricing.models."edge-tts"]`。
6. 创建 `templates/compose/vertical_9x16.json`：

```json
{
  "id": "vertical_9x16",
  "version": "v1",
  "canvas": {"width": 1080, "height": 1920, "bg_color": "#0B1220"},
  "phone_frame": {
    "enabled": true,
    "asset_kind": "frame_overlay",
    "box_width": 860,
    "box_height": 1500,
    "screen_width": 816,
    "screen_height": 1456,
    "x": 110,
    "y": 150
  },
  "logo": {"width": 120, "height": 120, "margin_x": 0, "margin_y": 0},
  "cta": {"height": 128, "padding_x": 48, "font_size": 44, "bottom_offset": 180},
  "watermark": {"font_size": 36, "x": 60, "y": 260, "alpha": 0.45}
}
```

- [ ] **Step 4: 导出 Schemas 并运行测试验证通过**

Run:
`uv run python scripts/export_schemas.py`
`uv run pytest tests/test_providers/test_schemas.py`
Expected: `schemas/asset_bundle.json` 与 `schemas/composed_video.json` 生成成功，测试全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add app/stages/models.py app/core/config.py app/core/events.py app/core/media.py config.toml templates/compose/vertical_9x16.json schemas/asset_bundle.json schemas/composed_video.json tests/test_providers/test_schemas.py
git commit -m "feat(m4): add S4/S5 models, schemas, compose config, and vertical template"
```

---

### Task 2: `JobRepo` 仓储与 `EdgeTTSProvider` 可选适配器

**Files:**
- Modify: `app/storage/repositories.py`
- Create: `app/providers/edge_tts/__init__.py`
- Create: `app/providers/edge_tts/provider.py`
- Modify: `app/providers/registry.py`
- Create: `tests/test_job_repo.py`
- Create: `tests/test_providers/test_edge_tts.py`

**Interfaces:**
- Produces in `app/storage/repositories.py`:
  - `JobRepo(db: Database)`:
    - `enqueue(stage_run_id: str, sub_key: str | None = None) -> str`
    - `lease(job_id: str) -> sqlite3.Row` (`state -> 'leased'`, `attempts += 1`)
    - `mark_done(job_id: str) -> None` (`state -> 'done'`)
    - `mark_failed(job_id: str, available_at: str | None = None) -> None` (`state -> 'failed'`)
    - `get(job_id: str) -> sqlite3.Row`
    - `list_for_stage_run(stage_run_id: str) -> list[sqlite3.Row]`
    - `get_latest_by_sub_key(stage_run_id: str, sub_key: str) -> sqlite3.Row | None`
- Produces in `app/providers/edge_tts/provider.py`:
  - `EdgeTTSProvider(work_dir: Path, default_voice: str = "zh-CN-XiaoxiaoNeural", rate: str = "+0%", volume: str = "+0%", ffmpeg_binary: str = "auto")`:
    - `provider_name = "edge_tts"`, `model = "edge-tts"`, `impl_version = "1"`
    - `synthesize(text: str, voice: str, speed: float) -> AudioResult`（延迟导入 `edge_tts`；缺包抛 `ProviderConfigError("edge-tts is not installed; run: uv sync --extra tts")`；生成临时 mp3 后经 ffmpeg 转为 44100Hz 单声道 `pcm_s16le` WAV，再用 `probe_media` 返回实测 `duration_s`）

- [ ] **Step 1: 编写 `JobRepo` 与 `EdgeTTSProvider` 失败测试**

创建 `tests/test_job_repo.py` 与 `tests/test_providers/test_edge_tts.py`：
1. `tests/test_job_repo.py`：
   - 创建 Run 与 StageRun 后，测试 `enqueue` 写入 `state='queued'` 与 `sub_key='shot:shot_01'`；
   - 测试 `lease` 将 `state` 更新为 `'leased'` 且 `attempts == 1`；
   - 测试 `mark_done` -> `'done'`，`mark_failed` -> `'failed'`，以及 `list_for_stage_run` 与 `get_latest_by_sub_key` 查询正确。
2. `tests/test_providers/test_edge_tts.py`：
   - 当 `edge_tts` 模块不可导入时（monkeypatch `__import__` 抛 `ImportError`），调用 `synthesize` 抛出 `ProviderConfigError` 且提示 `uv sync --extra tts`；
   - 当通过 `sys.modules["edge_tts"]` 注入假 `Communicate` 类并 mock `run_media_tool` / `probe_media` 时，验证生成标准化 `.wav` 路径、正确计算 `rate` 字符串（如 `speed=1.2` -> `"+20%"`，`speed=0.8` -> `"-20%"`）、并返回实测 `AudioResult`；
   - 验证在默认 `config.toml`（`providers.tts = "mock"`）下即使没有安装 `edge_tts`，`ProviderRegistry.get("tts")` 仍正常返回 `MockTTS`，而配置 `tts = "edge_tts"` 时解析到 `EdgeTTSProvider`。

- [ ] **Step 2: 运行测试验证失败**

Run: `uv run pytest tests/test_job_repo.py tests/test_providers/test_edge_tts.py`
Expected: FAIL (`JobRepo` 与 `EdgeTTSProvider` 尚未定义).

- [ ] **Step 3: 实现 `JobRepo`、`EdgeTTSProvider` 并注册到 `ProviderRegistry`**

1. 在 `app/storage/repositories.py` 实现 `JobRepo`，ID 前缀使用 `new_id("job")`。
2. 在 `app/providers/edge_tts/provider.py` 实现 `EdgeTTSProvider`：
   - `speed` 转换为 `edge-tts` 的 `rate` 百分比字符串（若 `speed == 1.0` 使用配置 `rate`，否则 `f"{round((speed - 1.0) * 100):+d}%"`）。
   - 使用 `asyncio.run(...)` 执行 `edge_tts.Communicate(text=text, voice=target_voice, rate=effective_rate, volume=self._volume).save(str(mp3_path))`（因 `ProviderRuntime._call_with_timeout` 在新建守护线程中执行，线程内无运行中的事件循环，`asyncio.run` 可安全调用）。
   - 通过 `run_media_tool([resolve_ffmpeg(self._ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-i", str(mp3_path), "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", "-map_metadata", "-1", str(wav_path)], timeout_s=60.0)` 转码为统一 WAV，再用 `probe_media(wav_path, self._ffmpeg)` 获取准确 `duration_s`。
3. 在 `app/providers/registry.py` 注册 `register_provider("tts", "edge_tts", _edge_tts_factory)`。

- [ ] **Step 4: 运行测试验证通过**

Run: `uv run pytest tests/test_job_repo.py tests/test_providers/test_edge_tts.py`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add app/storage/repositories.py app/providers/edge_tts app/providers/registry.py tests/test_job_repo.py tests/test_providers/test_edge_tts.py
git commit -m "feat(m4): add JobRepo and optional EdgeTTSProvider"
```

---

### Task 3: S4 素材服务（`AssetBundleService`）、`s4_assets_runner` 与 `ReviewService` 选片/上传/守卫

**Files:**
- Modify: `app/stages/base.py`
- Create: `app/services/s4_assets.py`
- Create: `app/stages/s4_assets.py`
- Modify: `app/stages/builtins.py`
- Modify: `app/services/review.py`
- Create: `tests/test_s4_assets.py`

**Interfaces:**
- Produces in `app/stages/base.py`:
  - `StageContext.get_project_asset_dir(self) -> Path`（复用现有产品目录查找逻辑并返回 `Path`；`get_project_asset_library()` 内部复用该方法避免重复查找代码）。
- Produces in `app/services/s4_assets.py`:
  - `AssetBundleService(settings: Settings, db: Database, artifact_store: ArtifactStore, blobs: BlobStore, actor: str = "owner")`:
    - `run_full(ctx: StageContext, storyboard: Storyboard, script: Script, library: AssetLibrary, product_dir: Path) -> AssetBundle`
    - `regen_shot(run_id: str, shot_id: str, feedback_text: str = "") -> AssetBundle`
    - `regen_voiceover(run_id: str, voice: str | None = None, speed: float | None = None) -> AssetBundle`
    - `select_shot(run_id: str, shot_id: str, candidate_idx: int) -> AssetBundle`
    - `upload_shot(run_id: str, shot_id: str, file_path: Path, note: str = "") -> AssetBundle`
- Produces in `app/stages/s4_assets.py`:
  - `s4_assets_runner(ctx: StageContext) -> StageResult`（返回 `output_payloads={"asset_bundle": bundle.model_dump(mode="json")}`）
- Produces in `app/services/review.py`:
  - `ReviewService.approve`: 当 `sr["stage_key"] == "S4"` 时执行守卫校验（`voiceover` 存在且无 `voiceover_error`、`shot_errors` 为空、所有 `Storyboard.shots` 均有 `selections` 且对应文件存在），不满足抛出 `IllegalTransitionError` 并记录 `EventType.ILLEGAL_TRANSITION`。
- Modifies in `app/stages/builtins.py`:
  - S4 更新为 `output_slots=["asset_bundle"]`, `runner=s4_assets_runner`。

- [ ] **Step 1: 编写 S4 服务、单镜头失败隔离、单镜头重生成、选片、上传替换与 approve 守卫测试**

创建 `tests/test_s4_assets.py`：
1. **全量执行测试**（使用真实 `MockLLM` 到 S3 + monkeypatch 或真实 `ffmpeg` 验证）：
   - `ai_generated` 镜头生成 `K=2` 个 `ShotCandidate`（不同 `seed`），且初始 `selections` 不包含该 `shot_id`；
   - `real_recording` 镜头执行剪辑生成 `RecordingClip`，并自动写入 `selections[shot_id]`（`resolved_source_type="real_recording"`）；
   - `voiceover` 按 `script.segments` 逐段合成并拼接为统一音频，产出实测 `segment_timings`（长度等于 `len(script.segments)` 且首尾衔接连续）；
   - SQLite `job` 表为每个镜头（`sub_key="shot:<shot_id>"`）与配音（`sub_key="voiceover"`）生成真实记录且最终均为 `done`。
2. **单镜头失败隔离测试**：
   - 让某个 `ai_generated` 镜头调用 `VideoGenProvider.generate` 抛错；验证其余镜头与 `voiceover` 照常完成，该镜头 `job.state == "failed"`，`AssetBundle.shot_errors[shot_id]` 非空，StageRun 仍落地 `awaiting_review`。
   - 此时调用 `ReviewService.approve` 必须抛 `IllegalTransitionError` 并写 `ILLEGAL_TRANSITION` 事件。
3. **单镜头重生成保留已有 selections 测试**：
   - 先对镜头 A 执行 `select_shot`；再对失败或需要重做的镜头 B 执行 `regen_shot`；验证 `StageRun.attempt` 不变、镜头 A 的 `selections` 原样保留、镜头 B 生成新 `job` 并更新候选与新 `artifact_version`。
4. **选片与上传替换测试**：
   - 未选片直接 `approve` S4 被拦截；
   - 对 `ai_generated` 镜头执行 `select_shot(..., candidate_idx=1)` 后，`selections` 更新且生成新 `artifact_version`；
   - 对另一 `ai_generated` 镜头执行 `upload_shot` 替换为本地 mp4 后，`selections[shot_id].resolved_source_type == "manual_upload"`、`is_manual_upload is True`，且 S3 `Storyboard` 产物与版本号完全不变（不触发 S3 修改或循环 stale）；
   - 所有镜头都有 `selection` 且无错误后，`ReviewService.approve` 成功通过。

- [ ] **Step 2: 运行测试验证失败**

Run: `uv run pytest tests/test_s4_assets.py`
Expected: FAIL (`app/services/s4_assets.py` 与 `app/stages/s4_assets.py` 不存在).

- [ ] **Step 3: 实现 `StageContext.get_project_asset_dir`、`AssetBundleService`、`s4_assets_runner` 与 `ReviewService` 守卫**

1. 在 `app/stages/base.py` 新增 `get_project_asset_dir(self) -> Path`。
2. 在 `app/services/s4_assets.py` 实现 `AssetBundleService`：
   - 媒体输出落盘目录：`settings.data_path("media", run_id, "s4")`，同时每份产出文件均写入 `BlobStore` 记录 `blob_sha`（便于校验与去重）。
   - 录屏裁剪命令（`_clip_recording`）：根据 `shot.source_span`（缺失时使用 `start_s=0.0, end_s=min(shot.duration_s, media_duration), speed=1.0`）构造 `ffmpeg -ss <start> -t <span_dur> -i <src> -vf "setpts=PTS/<speed>,scale=<W>:<H>:force_original_aspect_ratio=decrease,pad=<W>:<H>:(ow-iw)/2:(oh-ih)/2:color=black,fps=<fps>,format=yuv420p" -an -c:v libx264 -movflags +faststart <target>`，再 `probe_media` 读取实际 `duration_s` 与分辨率。
   - 配音合成与拼接（`_build_voiceover`）：按 `script.segments` 逐段调 `tts.synthesize(" ".join(seg.lines), voice, speed, context=call_ctx)`，对每段音频运行 `probe_media` 拿到实测 `duration_s`，使用 `ffmpeg` concat 列表文件合并为 `voiceover_v<n>.wav`（`pcm_s16le 44100Hz mono`），生成准确连续的 `segment_timings` 与 `VoiceoverTrack`。
   - 增量操作（`select_shot`、`upload_shot`、`regen_shot`、`regen_voiceover`）统一通过私有辅助 `_save_bundle_version(...)` 读取现有 `AssetBundle` 的直接上游 `lineage_edge` 并写入新不可变 `artifact_version` + 触发下游 `cascade_stale` + 记录审计 `review` 与 `event`（与 `ReviewService.edit` 一致，禁止跨事务竞态）。
3. 在 `app/stages/s4_assets.py` 实现 `s4_assets_runner(ctx)`，在 `app/stages/builtins.py` 注册并更新 `output_slots=["asset_bundle"]`。
4. 在 `app/services/review.py` 的 `approve` 方法中添加 S4 守卫逻辑 `_validate_s4_ready(sr)`。

- [ ] **Step 4: 运行测试验证通过**

Run: `uv run pytest tests/test_s4_assets.py`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add app/stages/base.py app/services/s4_assets.py app/stages/s4_assets.py app/stages/builtins.py app/services/review.py tests/test_s4_assets.py
git commit -m "feat(m4): implement S4 AssetBundleService, sub-jobs, selection/upload, and approve guard"
```

---

### Task 4: S5 确定性合成引擎（`app/compose/`）与 `s5_compose_runner`

**Files:**
- Create: `app/compose/__init__.py`
- Create: `app/compose/templates.py`
- Create: `app/compose/subtitles.py`
- Create: `app/compose/planner.py`
- Create: `app/compose/ffmpeg_builder.py`
- Create: `app/stages/s5_compose.py`
- Modify: `app/stages/builtins.py`
- Create: `tests/test_compose.py`

**Interfaces:**
- Produces in `app/compose/templates.py`:
  - `ComposeTemplate(BaseModel)` & `load_compose_template(templates_dir: Path, name: str) -> ComposeTemplate`
- Produces in `app/compose/subtitles.py`:
  - `wrap_subtitle_lines(text: str, max_chars_per_line: int) -> str`
  - `hex_to_ass_color(hex_color: str) -> str`
  - `build_ass_subtitles(timings: list[SegmentTiming], style: SubtitleStyle, width: int, height: int) -> str`
- Produces in `app/compose/planner.py`:
  - `build_compose_plan(...) -> ComposePlan`（输入 `bundle: AssetBundle`, `storyboard: Storyboard`, `script: Script`, `library: AssetLibrary`, `product_dir: Path`, `template: ComposeTemplate`, `settings: Settings`, `subtitle_ass_path: Path`）
- Produces in `app/compose/ffmpeg_builder.py`:
  - `build_ffmpeg_args(plan: ComposePlan, output_path: Path, crf: int, watermark_text: str | None, settings: Settings) -> list[str]`
  - `execute_compose(plan: ComposePlan, preview_path: Path, final_path: Path, settings: Settings, events: EventRecorder | None = None, run_id: str | None = None, stage_run_id: str | None = None, trace_id: str | None = None) -> tuple[Path, Path]`
- Produces in `app/stages/s5_compose.py`:
  - `s5_compose_runner(ctx: StageContext) -> StageResult`（返回 `output_payloads={"composed_video": composed.model_dump(mode="json")}`）

- [ ] **Step 1: 编写 `ComposePlanner`、`ASS` 字幕、`FFmpegBuilder` 与真实合成规格断言测试**

创建 `tests/test_compose.py`：
1. **时间轴对齐纯单测**：
   - 验证同一脚本段被 2 个镜头（1:n）切分时，按计划时长占比精确分配该段真实 `segment_timings.duration_s`，且末镜头吸收舍入误差使段时长总和精确相等；
   - 验证 `fit_mode` 判定：源长 >= 目标长 -> `"trim"`；不足且比例 <= 1.5 -> `"slow"`；比例 > 1.5 -> `"loop"` 或 `"freeze"`。
2. **ASS 字幕生成单测**：
   - 验证 `BrandKit.subtitle_style` 字体、字号、`#RRGGBB` -> `&H00BBGGRR` 转换、描边、安全区 `margin_v` 与按 `max_chars_per_line` 自动 `\N` 折行；
   - 验证每条 `Dialogue` 起止时间与 `segment_timings` 完全对应。
3. **FFmpeg 命令与合规模态断言**：
   - 验证 `final` 版本命令不包含预览水印 `drawtext`、不包含任何可见「AI生成」角标文本，且带有 `-crf <crf_final>` 与 `-metadata comment=ai_label_declared=true`；
   - 验证 `preview` 版本命令包含预览水印与 `-crf <crf_preview>`；
   - 当提供 BGM 时包含 `sidechaincompress` + `loudnorm`；当遇到 `ui_visible=True` 且存在手机框时包含手机框 `overlay`；安全区 CTA 在末段叠加；缺失关键模板/素材文件时预检即抛出 `NotFoundError` / `PipelineError`。
4. **真实 FFmpeg/ffprobe 端到端集成测试**（生成微型测试素材，运行 `execute_compose` + `probe_video_specs`）：
   - 验证真实产出 `preview.mp4` 与 `final.mp4` 均存在且非空；
   - `ffprobe` 实测 `final.mp4` 满足 `width/height`、`video_codec == "h264"`、`audio_codec == "aac"`、总时长与 `voiceover.duration_s` 偏差 <= 0.5s、`preview.mp4` 与 `final.mp4` 可正常抽帧且大小合规。

- [ ] **Step 2: 运行测试验证失败**

Run: `uv run pytest tests/test_compose.py`
Expected: FAIL (`app.compose` 尚未实现).

- [ ] **Step 3: 实现 `app/compose/` 模块、`s5_compose_runner` 与 `builtins.py` 注册**

1. `app/compose/templates.py`：定义 `ComposeTemplate` 模型并从 `settings.paths.templates_dir / "compose" / f"{name}.json"` 加载校验。
2. `app/compose/subtitles.py`：实现 ASS 文本生成（`PlayResX`/`PlayResY`、`Style: Default`、安全区边距、中文按字符宽度自动换行、时间格式 `H:MM:SS.cs`）。
3. `app/compose/planner.py`：
   - 预检所有选中镜头文件、Logo 文件、手机框文件（当存在 `ui_visible=True` 镜头且模板启用 `phone_frame` 时）、BGM 文件是否存在；
   - 按 `segment_timings` 计算每镜头 `target_duration_s` 与 `fit_mode`，并计算在存在 `xfade` 转场时的累计起止时间（对 `xfade` 前后片段的渲染长度做重叠补偿，确保视频总长与配音总长对齐）；
   - 构建 `OverlaySpec`（`phone_frame` / `logo` / 安全区 `cta`）与 `AudioMixSpec`。
4. `app/compose/ffmpeg_builder.py`：
   - 为每个镜头构建输入参数（如 `fit_mode == "loop"` 加 `-stream_loop -1`）与片段级滤镜（`trim`/`setpts` 减速或 `tpad` 冻帧、`scale`/`pad`/`fps=FPS`/`setsar=1`/`format=yuv420p`；若需手机框则将录屏缩放入 `screen_width x screen_height` 后叠加到 `phone_frame.png` 再居中铺满画布）；
   - 用 `cut`（`concat`）或 `crossfade`/`slide`（`xfade`）串联全片视频流；
   - 串联 `ass=<escaped>` 硬字幕、Logo `overlay`、结尾时段安全区 CTA `drawbox` + `drawtext`、以及可选水印 `drawtext`；
   - 构建音频图：若有 BGM，循环 BGM 乘以 `bgm_volume`，以 `[vo]` 作为 sidechain 驱动 `sidechaincompress` 压低 BGM，再 `amix=inputs=2:duration=first:normalize=0` + `loudnorm`；无 BGM 则直接 `[vo]loudnorm`；
   - 执行 `final.mp4` 与 `preview.mp4` 两路编码（若 `drawtext`/`ass` 路径含特殊字符需做 FFmpeg filter 转义），并将完整命令写入 `EventType.COMPOSE_EXECUTED`。
5. `app/stages/s5_compose.py` 与 `app/stages/builtins.py`：实现 `s5_compose_runner`，写入媒体路径及 `BlobStore`，用 `probe_video_specs` 测出 `VideoSpecs` 返回 `ComposedVideo`。

- [ ] **Step 4: 运行测试验证通过**

Run: `uv run pytest tests/test_compose.py`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add app/compose app/stages/s5_compose.py app/stages/builtins.py tests/test_compose.py
git commit -m "feat(m4): implement deterministic S5 FFmpeg compose engine and runner"
```

---

### Task 5: CLI 交互扩展、既有测试同步与 M4 端到端出片验收

**Files:**
- Modify: `app/cli/main.py`
- Modify: `tests/test_stage_registry.py`
- Modify: `tests/test_e2e_orchestration.py`
- Create: `tests/test_e2e_m4_assets_compose.py`

**Interfaces:**
- Modifies in `app/cli/main.py`:
  - `vp review select <run_id> <stage_key>`:
    - `S1` 继续沿用 `--option/-o` 选创意方向；
    - `S4` 支持 `--shot <shot_id> --candidate <idx>`（或 `--pick shot_02=0` 可重复），调用 `AssetBundleService.select_shot`。
  - `vp review upload <run_id> <stage_key> --shot <shot_id> --file <path> [--note ...]`:
    - 调用 `AssetBundleService.upload_shot` 替换镜头素材。
  - `vp review regenerate <run_id> <stage_key>`:
    - 保留全阶段 `--feedback` 重生成；当 `stage_key == "S4"` 且传入 `--shot <shot_id>` 或 `--voiceover`（可选 `--voice`、`--speed`）时，走单镜头/配音局部重生成，不新建 `StageRun.attempt`、不自动 `advance_run`。

- [ ] **Step 1: 更新 `test_stage_registry.py` / `test_e2e_orchestration.py` 并编写 `tests/test_e2e_m4_assets_compose.py`**

1. 更新 `tests/test_stage_registry.py` 中 S4 `output_slots` 为 `["asset_bundle"]`、S5 为 `["composed_video"]`。
2. 更新 `tests/test_e2e_orchestration.py`：
   - 在 `cli_env` 测试配置中补齐 `templates_dir = "{REPO_ROOT / 'templates'}"`；
   - 在步骤 7 审批 S4 之前，读取 `vp stage show <run_id> S4` 找出所有需要选片的 `ai_generated` 镜头，逐个执行 `vp review select <run_id> S4 --shot <shot_id> --candidate 0`，然后再 `vp review approve <run_id> S4`。
3. 新建 `tests/test_e2e_m4_assets_compose.py`：
   - 离线全 Mock 从 `vp run create --project FlowNote --brief ...` 跑通 S0 → S1（select）→ S2（approve）→ S3（approve）→ S4：
     - 验证未选片时 `vp review approve <run_id> S4` 返回非零退出码并提示未选镜头；
     - 用 `vp review regenerate <run_id> S4 --shot ...` 验证单镜头重生成保留已选镜头且 `attempt` 仍为 1；
     - 用 `vp review select` 与 `vp review upload` 完成所有镜头挑选后，`vp review approve <run_id> S4` 自动推进 S5；
     - S5 产出 `ComposedVideo`，验证 `preview.mp4` 与 `final.mp4` 均存在，`ffprobe` 实测编码、分辨率、帧率、时长与 `specs` 一致，且完整血缘可从 S5 向上追溯到 S4/S3/S2/S1/S0。

- [ ] **Step 2: 运行测试验证当前按预期失败（CLI 与注册断言尚未改）**

Run: `uv run pytest tests/test_e2e_m4_assets_compose.py tests/test_stage_registry.py`
Expected: FAIL。

- [ ] **Step 3: 实现 CLI 扩展并调整 `test_stage_registry.py` / `test_e2e_orchestration.py`**

1. 在 `app/cli/main.py` 扩展 `review_select`、`review_upload`、`review_regenerate` 并做好参数校验与友好中文错误输出（`typer.Exit(code=1)`，不透传原始 traceback）。
2. 同步 `tests/test_stage_registry.py` 与 `tests/test_e2e_orchestration.py`。

- [ ] **Step 4: 运行全量验证与文档更新**

Run:
`uv run pytest`
`uv run pytest tests/test_prompts/test_static_scan.py`
Expected: 若本机已安装可运行的 arm64 `ffmpeg-full`，全量 `uv run pytest` 全绿；同时在 `docs/progress.md` 记录 M4 交付物与实测输出。

- [ ] **Step 5: 提交**

```bash
git add app/cli/main.py tests/test_stage_registry.py tests/test_e2e_orchestration.py tests/test_e2e_m4_assets_compose.py docs/progress.md
git commit -m "feat(m4): add S4 CLI commands, E2E compose test, and update progress"
```

---

## Execution Handoff

执行指引：
- 严格遵循 `Step 1 -> Step 2 -> Step 3 -> Step 4 -> Step 5` TDD 节拍。
- 所有 `app/**/*.py` 不得包含硬编码提示词标记；所有测试使用 `uv run pytest` 执行，纯离线（无外部 API Key、无 `edge-tts` 安装要求）必须全部通过。
- 注意：真实音视频生成与合成测试依赖可用的 `ffmpeg-full`（含 `libass` / `freetype`）；如在 Apple Silicon 环境遇到旧版 x86_64 ffmpeg 报 `Bad CPU type`，需先确保本机安装了原生 `ffmpeg-full`（`brew install ffmpeg-full`）。
