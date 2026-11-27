from __future__ import annotations

import json
import shutil
from importlib.metadata import version as package_version
from pathlib import Path

import typer

from app.assetlib.loader import import_library, load_library, validate_library
from app.assetlib.models import AssetLibrary
from app.core.config import Settings, load_settings
from app.core.errors import AssetValidationError, PipelineError
from app.core.events import EventRecorder, EventType
from app.core.ids import new_trace_id
from app.core.logging import configure_logging, get_logger
from app.core.media import extract_frame, probe_media
from app.core.prompts import PromptManager
from app.core.util import canonical_json_bytes
from app.providers.registry import ProviderRegistry
from app.providers.runtime import CallContext
from app.stages.models import Script, Storyboard
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ProjectRepo

app = typer.Typer(help="APP 推广视频 AI 生产流水线 CLI", no_args_is_help=True, add_completion=False)
assets_app = typer.Typer(help="事实源资产库操作", no_args_is_help=True)
app.add_typer(assets_app, name="assets")
provider_app = typer.Typer(help="适配层操作", no_args_is_help=True)
app.add_typer(provider_app, name="provider")


@app.callback()
def main(
    ctx: typer.Context,
    config: Path = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    try:
        ctx.obj = load_settings(config)
    except PipelineError as exc:
        typer.echo(f"配置错误: {exc}", err=True)
        raise typer.Exit(code=1)


def _settings(ctx: typer.Context) -> Settings:
    return ctx.obj


def _database(settings: Settings) -> Database:
    database = Database(settings.data_path("pipeline.db"))
    database.migrate()
    return database


def _load_or_exit(product_dir: Path) -> AssetLibrary:
    try:
        return load_library(product_dir)
    except AssetValidationError as exc:
        typer.echo(f"资产库加载失败: {exc}", err=True)
        raise typer.Exit(code=1)


@app.command()
def version() -> None:
    typer.echo(f"vp {package_version('video-pipelines')}")


@app.command()
def init(ctx: typer.Context) -> None:
    settings = _settings(ctx)
    for sub in ("", "artifacts", "blobs", "logs", "exports"):
        settings.data_path(sub).mkdir(parents=True, exist_ok=True)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化失败: {exc}", err=True)
        raise typer.Exit(code=1)
    try:
        configure_logging(settings.data_path("logs"), settings.logging.level)
        EventRecorder(database, settings.actor).record(
            EventType.INIT, payload={"data_dir": str(settings.paths.data_dir)}
        )
        get_logger("cli").info("workspace initialized", data_dir=str(settings.paths.data_dir))
    finally:
        database.close()
    typer.echo(f"initialized: {settings.paths.data_dir}/ (pipeline.db migrated)")


@assets_app.command("validate")
def assets_validate(
    ctx: typer.Context,
    product: str = typer.Option("flownote", "--product", help="assets/ 下的产品目录名"),
) -> None:
    settings = _settings(ctx)
    product_dir = settings.paths.assets_dir / product
    library = _load_or_exit(product_dir)
    issues = validate_library(library, product_dir)
    errors = [issue for issue in issues if issue.severity == "error"]
    for issue in issues:
        typer.echo(f"[{issue.severity.upper()}] {issue.code} @ {issue.location}: {issue.message}")
    typer.echo(
        f"{product}: {len(library.media)} 素材 / {len(library.product.selling_points)} 卖点 / "
        f"{len(errors)} 错误 / {len(issues) - len(errors)} 警告"
    )
    if errors:
        raise typer.Exit(code=1)


@assets_app.command("import")
def assets_import(
    ctx: typer.Context,
    product: str = typer.Option("flownote", "--product", help="assets/ 下的产品目录名"),
    project_name: str = typer.Option(None, "--project-name", help="项目名（默认取产品名）"),
) -> None:
    settings = _settings(ctx)
    product_dir = settings.paths.assets_dir / product
    library = _load_or_exit(product_dir)
    issues = validate_library(library, product_dir)
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        for issue in errors:
            typer.echo(f"[ERROR] {issue.code} @ {issue.location}: {issue.message}", err=True)
        raise typer.Exit(code=1)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"导入失败: {exc}", err=True)
        raise typer.Exit(code=1)
    try:
        projects = ProjectRepo(database)
        name = project_name or library.product.name
        existing = projects.get_by_name(name)
        project_id = (
            existing["id"]
            if existing is not None
            else projects.create(name, "asset:product:profile", "asset:brand:brand")
        )
        blobs = BlobStore(settings.data_path("blobs"))
        result = import_library(database, project_id, library, product_dir, blobs)
        EventRecorder(database, settings.actor).record(
            EventType.ASSET_IMPORTED,
            payload={
                "project_id": project_id,
                "total": result.total,
                "new_versions": result.new_versions,
                "unchanged": result.unchanged,
            },
        )
    except PipelineError as exc:
        typer.echo(f"导入失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()
    typer.echo(
        f"imported {result.total} assets → {name} ({project_id}): "
        f"{result.new_assets} 新建 / {result.new_versions} 新版本 / {result.unchanged} 未变"
    )


def _smoke_script_context(settings: Settings, library: AssetLibrary) -> dict:
    return {
        "product": {"name": library.product.name},
        "brief": {"duration_target_s": settings.output.target_duration_s},
        "audience": {"pains": library.audiences[0].pains if library.audiences else []},
        "selling_points": [
            {
                "asset_id": "asset_demo_product",
                "asset_version": 1,
                "id": point.id,
                "description": point.description,
                "claimable": point.claimable,
                "forbidden_phrases": point.forbidden_phrases,
            }
            for point in library.product.selling_points
        ],
        "compliance": {"banned_words": library.compliance.banned_words},
    }


def _smoke_storyboard_context(settings: Settings, library: AssetLibrary, script: Script) -> dict:
    return {
        "script": script.model_dump(mode="json"),
        "media": [
            {
                "asset_id": f"asset_demo_{item.id}",
                "asset_version": 1,
                "id": item.id,
                "kind": item.kind,
                "duration_s": item.duration_s,
                "license_status": item.license_status,
            }
            for item in library.media
        ],
        "shot_min_s": settings.generation.shot_min_s,
        "shot_max_s": settings.generation.shot_max_s,
    }


@provider_app.command("smoke")
def provider_smoke(
    ctx: typer.Context,
    product: str = typer.Option("flownote", "--product", help="assets/ 下的产品目录名"),
) -> None:
    """全 Mock 走查适配层：脚本/分镜/视频/配音/抽帧/VLM/OCR/ASR + 缓存命中演示。"""
    settings = _settings(ctx)
    library = _load_or_exit(settings.paths.assets_dir / product)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化失败: {exc}", err=True)
        raise typer.Exit(code=1)
    try:
        configure_logging(settings.data_path("logs"), settings.logging.level)
        smoke_dir = settings.data_path("provider-smoke")
        smoke_dir.mkdir(parents=True, exist_ok=True)
        blobs = BlobStore(settings.data_path("blobs"))
        registry = ProviderRegistry(settings, database, blobs, work_dir=smoke_dir / "work")
        prompts = PromptManager(settings.paths.prompts_dir)
        trace_id = new_trace_id()
        start_rowid = database.query_one("SELECT COALESCE(MAX(rowid), 0) AS mark FROM model_call")["mark"]

        script_prompt = prompts.render(
            "s2.script", "v1", {"context_json": canonical_json_bytes(_smoke_script_context(settings, library)).decode("utf-8")}
        )
        llm = registry.get("llm")
        script_context = CallContext(stage_key="SMOKE", trace_id=trace_id, prompt=script_prompt)
        script_response = llm.complete(script_prompt.text, Script.model_json_schema(), context=script_context)
        script = Script.model_validate(script_response.parsed)
        (smoke_dir / "script.json").write_text(
            json.dumps(script.model_dump(mode="json"), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        typer.echo(f"[1/8] MockLLM 脚本: {len(script.segments)} 段 / {script.total_duration_s}s")

        storyboard_prompt = prompts.render(
            "s3.storyboard",
            "v1",
            {"context_json": canonical_json_bytes(_smoke_storyboard_context(settings, library, script)).decode("utf-8")},
        )
        storyboard_response = llm.complete(
            storyboard_prompt.text,
            Storyboard.model_json_schema(),
            context=CallContext(stage_key="SMOKE", trace_id=trace_id, prompt=storyboard_prompt),
        )
        storyboard = Storyboard.model_validate(storyboard_response.parsed)
        (smoke_dir / "storyboard.json").write_text(
            json.dumps(storyboard.model_dump(mode="json"), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        typer.echo(f"[2/8] MockLLM 分镜: {len(storyboard.shots)} 镜头")

        ai_shots = [shot for shot in storyboard.shots if shot.source_type == "ai_generated"]
        gen_prompt = ai_shots[0].gen_prompt if ai_shots else storyboard.shots[0].description
        video = registry.get("video_gen")
        candidates = video.generate(
            gen_prompt,
            duration_s=3.0,
            resolution=(settings.output.width, settings.output.height),
            seed=42,
            count=2,
            context=CallContext(stage_key="SMOKE", trace_id=trace_id),
        )
        for position, candidate in enumerate(candidates):
            shutil.copyfile(candidate.path, smoke_dir / f"shot_cand_{position}.mp4")
        typer.echo(f"[3/8] MockVideoGen: {len(candidates)} 候选 mp4（{settings.output.width}x{settings.output.height}）")

        tts = registry.get("tts")
        audio = tts.synthesize(
            "".join(script.hook.lines),
            voice="zh-CN-female",
            speed=1.0,
            context=CallContext(stage_key="SMOKE", trace_id=trace_id),
        )
        shutil.copyfile(audio.path, smoke_dir / "voiceover.wav")
        typer.echo(f"[4/8] MockTTS: voiceover.wav {audio.duration_s}s")

        frame_path = extract_frame(candidates[0].path, 1.5, smoke_dir / "frame_1.500.png", settings.ffmpeg.binary)
        typer.echo(f"[5/8] ffmpeg 真实抽帧: {frame_path.name}")

        vlm_prompt = prompts.render("common.vlm_question", "v1", {})
        vlm = registry.get("vlm")
        vlm_result = vlm.inspect(
            [frame_path],
            vlm_prompt.text,
            context=CallContext(stage_key="SMOKE", trace_id=trace_id, prompt=vlm_prompt),
        )
        typer.echo(f"[6/8] MockVLM: score={vlm_result.score} issues={len(vlm_result.issues)}")

        ocr = registry.get("ocr")
        frame_texts = ocr.read([frame_path], context=CallContext(stage_key="SMOKE", trace_id=trace_id))
        asr = registry.get("asr")
        transcript = asr.transcribe(audio.path, context=CallContext(stage_key="SMOKE", trace_id=trace_id))
        typer.echo(f"[7/8] MockOCR: {len(frame_texts)} 帧 / MockASR: {len(transcript.segments)} 段")

        cached_response = llm.complete(script_prompt.text, Script.model_json_schema(), context=script_context)
        typer.echo(f"[8/8] 缓存命中演示: cost_cny={cached_response.cost_cny}（应为 0）")

        for name in ("shot_cand_0.mp4", "voiceover.wav"):
            info = probe_media(smoke_dir / name, settings.ffmpeg.probe_binary)
            if info.duration_s <= 0:
                raise PipelineError(f"smoke 产物不可播放: {name}")
        rows = database.query(
            "SELECT cache_hit, cost_cny FROM model_call WHERE rowid > ?", (start_rowid,)
        )
        hits = sum(row["cache_hit"] for row in rows)
        total_cost = sum(row["cost_cny"] for row in rows)
        EventRecorder(database, settings.actor).record(
            EventType.MODEL_CALL, trace_id=trace_id, payload={"smoke": True, "calls": len(rows)}
        )
        typer.echo(
            f"smoke 完成: {len(rows)} 次 model_call / 缓存命中 {hits} / 总费用 ¥{total_cost:.4f}\n"
            f"产物目录: {smoke_dir}"
        )
    except PipelineError as exc:
        typer.echo(f"smoke 失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()
