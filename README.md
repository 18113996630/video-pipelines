# video-pipelines

APP 推广视频 AI 生产流水线 · 阶段一（半自动）。设计文档：`docs/phase1-design.md`。

## 当前状态

M0 骨架 + M1 适配层：6 个 Provider 接口、全离线 Mock、agy CLI 真实 LLM 示例、版本化提示词、model_call 记录、幂等缓存、schemas 导出（163 tests，三轮独立评审收口）。进度明细见 `docs/progress.md`；M2–M6 见设计文档 §13。

## 安装与运行

```bash
brew install uv ffmpeg-full
uv sync
uv run python scripts/make_placeholder_assets.py
uv run vp init
uv run vp assets validate --product flownote
uv run vp assets import --product flownote
uv run python scripts/export_schemas.py
uv run vp provider smoke
uv run pytest
```

接真实模型/其他服务商：`docs/provider-integration.md`。完整文档（新增阶段/质检项等）在 M6 补全。
