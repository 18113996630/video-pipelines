from __future__ import annotations

import difflib
import json
import shutil
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Optional

import typer

from app.assetlib.loader import import_library, load_library, validate_library
from app.assetlib.models import AssetLibrary
from app.core.config import Settings, load_settings
from app.core.errors import AssetValidationError, NotFoundError, PipelineError
from app.core.events import EventRecorder, EventType
from app.core.ids import new_trace_id
from app.core.logging import configure_logging, get_logger
from app.core.media import extract_frame, probe_media
from app.core.prompts import PromptManager
from app.core.state_machine import RejectReasonCode, StageStatus
from app.core.util import canonical_json_bytes
from app.providers.registry import ProviderRegistry
from app.providers.runtime import CallContext
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.services.s4_assets import AssetBundleService
from app.stages.models import Script, Storyboard
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ProjectRepo, RunRepo, StageRunRepo

app = typer.Typer(help="APP 推广视频 AI 生产流水线 CLI", no_args_is_help=True, add_completion=False)
assets_app = typer.Typer(help="事实源资产库操作", no_args_is_help=True)
app.add_typer(assets_app, name="assets")
provider_app = typer.Typer(help="适配层操作", no_args_is_help=True)
app.add_typer(provider_app, name="provider")
run_app = typer.Typer(help="流水线 Run 操作", no_args_is_help=True)
app.add_typer(run_app, name="run")
stage_app = typer.Typer(help="流水线 Stage 操作", no_args_is_help=True)
app.add_typer(stage_app, name="stage")
review_app = typer.Typer(help="人工审核操作", no_args_is_help=True)
app.add_typer(review_app, name="review")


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


def _services(
    settings: Settings, database: Database
) -> tuple[ArtifactStore, BlobStore, LineageService, ReviewService, PipelineOrchestrator]:
    blobs = BlobStore(settings.data_path("blobs"))
    store = ArtifactStore(database, settings.data_path("artifacts"), blobs)
    lineage = LineageService(database, store)
    review = ReviewService(db=database, artifact_store=store, lineage=lineage, actor=settings.actor)
    orchestrator = PipelineOrchestrator(
        settings=settings,
        db=database,
        artifact_store=store,
        blobs=blobs,
        review=review,
        lineage=lineage,
        actor=settings.actor,
    )
    return store, blobs, lineage, review, orchestrator


def _asset_bundle_service(
    settings: Settings, database: Database, store: ArtifactStore, blobs: BlobStore
) -> AssetBundleService:
    return AssetBundleService(
        settings=settings,
        db=database,
        artifact_store=store,
        blobs=blobs,
        actor=settings.actor,
    )


def _resolve_slot(database: Database, run_id: str, stage_key: str, slot: str | None) -> str:
    if slot:
        return slot
    try:
        st_def = StageRegistry.get(stage_key)
        if st_def.output_slots:
            return st_def.output_slots[0]
    except NotFoundError:
        pass
    row = database.query_one(
        "SELECT slot FROM artifact WHERE run_id = ? AND stage_key = ? ORDER BY id LIMIT 1",
        (run_id, stage_key),
    )
    if row and row["slot"]:
        return str(row["slot"])
    return "primary"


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
            "s2.script",
            "v1",
            {
                "context_json": canonical_json_bytes(_smoke_script_context(settings, library)).decode("utf-8"),
                "feedback_text": "",
            },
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
            {
                "context_json": canonical_json_bytes(_smoke_storyboard_context(settings, library, script)).decode("utf-8"),
                "feedback_text": "",
            },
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


@run_app.command("create")
def run_create(
    ctx: typer.Context,
    project: str = typer.Option(..., "--project", help="项目名称或 ID"),
    brief: Path = typer.Option(..., "--brief", help="Brief JSON 文件路径"),
    auto_advance: bool = typer.Option(True, "--auto-advance/--no-auto-advance", help="是否自动推进流水线"),
) -> None:
    settings = _settings(ctx)
    if not brief.is_file():
        typer.echo(f"Brief 文件不存在: {brief}", err=True)
        raise typer.Exit(code=1)
    try:
        brief_data = json.loads(brief.read_text(encoding="utf-8"))
    except Exception as exc:
        typer.echo(f"Brief JSON 解析失败: {exc}", err=True)
        raise typer.Exit(code=1)
    if not isinstance(brief_data, dict):
        typer.echo("Brief JSON 格式错误: 顶层必须为 JSON 对象", err=True)
        raise typer.Exit(code=1)

    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        project_repo = ProjectRepo(database)
        proj_row = project_repo.get_by_name(project)
        if proj_row is None:
            try:
                proj_row = project_repo.get(project)
            except NotFoundError:
                typer.echo(f"项目不存在: {project}", err=True)
                raise typer.Exit(code=1)
        project_id = proj_row["id"]

        store, blobs, lineage, review, orchestrator = _services(settings, database)
        run_id = orchestrator.create_run(project_id, brief_data, auto_advance=auto_advance)

        sr_repo = StageRunRepo(database)
        stage_runs = sr_repo.list_for_run(run_id)
        executed_stages = [
            sr["stage_key"]
            for sr in stage_runs
            if sr["status"] in (StageStatus.APPROVED.value, StageStatus.AWAITING_REVIEW.value, StageStatus.FAILED.value)
        ]
        typer.echo(f"run created: {run_id} (project={project_id}, auto_advance={auto_advance})")
        if executed_stages:
            typer.echo(f"executed stages: {', '.join(executed_stages)}")
    except PipelineError as exc:
        typer.echo(f"创建 Run 失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@run_app.command("list")
def run_list(
    ctx: typer.Context,
    limit: int = typer.Option(50, "--limit", help="返回数量限制"),
) -> None:
    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        run_repo = RunRepo(database)
        runs = run_repo.list(limit=limit)
        if not runs:
            typer.echo("没有找到任何 Run 记录")
            return

        header = f"{'RUN ID':<26} {'PROJECT ID':<26} {'STATUS':<15} {'CREATED AT'}"
        typer.echo(header)
        typer.echo("-" * len(header))
        for r in runs:
            typer.echo(f"{r['id']:<26} {r['project_id']:<26} {r['status']:<15} {r['created_at']}")
    finally:
        database.close()


@run_app.command("status")
def run_status(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
) -> None:
    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        run_repo = RunRepo(database)
        try:
            run = run_repo.get(run_id)
        except NotFoundError:
            typer.echo(f"Run 不存在: {run_id}", err=True)
            raise typer.Exit(code=1)

        typer.echo(f"Run: {run['id']}")
        typer.echo(f"Project ID:    {run['project_id']}")
        typer.echo(f"Status:        {run['status']}")
        typer.echo(f"Auto Advance:  {bool(run['auto_advance'])}")
        typer.echo(f"Created At:    {run['created_at']}")
        typer.echo("")

        sr_repo = StageRunRepo(database)
        stages = StageRegistry.list_pipeline()

        header = f"{'STAGE':<8} {'NAME':<18} {'ATTEMPT':<10} {'STATUS':<18} {'ACTIVE_VER':<12} {'IS_STALE':<8}"
        typer.echo(header)
        typer.echo("-" * len(header))

        for st in stages:
            latest_sr = sr_repo.get_latest(run_id, st.key)
            attempt_str = str(latest_sr["attempt"]) if latest_sr else "-"
            status_str = latest_sr["status"] if latest_sr else "pending"

            art_row = database.query_one(
                "SELECT MAX(active_version) AS active_version, MAX(is_stale) AS is_stale FROM artifact WHERE run_id = ? AND stage_key = ?",
                (run_id, st.key),
            )
            if art_row and art_row["active_version"] is not None and int(art_row["active_version"]) > 0:
                ver_str = f"v{art_row['active_version']}"
                stale_str = "yes" if art_row["is_stale"] else "no"
            else:
                ver_str = "-"
                stale_str = "-"

            typer.echo(
                f"{st.key:<8} {st.name:<18} {attempt_str:<10} {status_str:<18} {ver_str:<12} {stale_str:<8}"
            )
    finally:
        database.close()


@stage_app.command("run")
def stage_run(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key"),
) -> None:
    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        run_repo = RunRepo(database)
        try:
            run = run_repo.get(run_id)
        except NotFoundError:
            typer.echo(f"Run 不存在: {run_id}", err=True)
            raise typer.Exit(code=1)

        store, blobs, lineage, review, orchestrator = _services(settings, database)
        sr_id = orchestrator.run_stage(run_id, stage_key)
        sr = StageRunRepo(database).get(sr_id)

        advanced: list[str] = []
        if bool(run["auto_advance"]) and sr["status"] == StageStatus.APPROVED.value:
            advanced = orchestrator.advance_run(run_id)

        typer.echo(f"stage {stage_key} run finished: status={sr['status']}, stage_run_id={sr_id}")
        if advanced:
            typer.echo(f"auto advanced stages: {', '.join(advanced)}")
    except typer.Exit:
        raise
    except (PipelineError, Exception) as exc:
        typer.echo(f"运行 Stage 失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@stage_app.command("show")
def stage_show(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key"),
    slot: str = typer.Option(None, "--slot", help="产物槽位名称"),
) -> None:
    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        target_slot = _resolve_slot(database, run_id, stage_key, slot)
        row = database.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, target_slot),
        )
        if row is None or int(row["active_version"]) == 0:
            typer.echo(f"未找到有效产物: run_id={run_id}, stage={stage_key}, slot={target_slot}", err=True)
            raise typer.Exit(code=1)

        store = ArtifactStore(database, settings.data_path("artifacts"), BlobStore(settings.data_path("blobs")))
        try:
            payload = store.read_json(row["id"], int(row["active_version"]))
        except Exception as exc:
            typer.echo(f"读取产物失败: {exc}", err=True)
            raise typer.Exit(code=1)
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    except typer.Exit:
        raise
    except (PipelineError, Exception) as exc:
        typer.echo(f"读取产物失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@stage_app.command("diff")
def stage_diff(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key"),
    slot: str = typer.Option(None, "--slot", help="产物槽位名称"),
    v1: int = typer.Option(None, "--v1", help="基准版本号"),
    v2: int = typer.Option(None, "--v2", help="目标版本号"),
) -> None:
    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        target_slot = _resolve_slot(database, run_id, stage_key, slot)
        row = database.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, target_slot),
        )
        if row is None or int(row["active_version"]) == 0:
            typer.echo(f"未找到有效产物: run_id={run_id}, stage={stage_key}, slot={target_slot}", err=True)
            raise typer.Exit(code=1)

        artifact_id = row["id"]
        ver2 = v2 if v2 is not None else int(row["active_version"])
        ver1 = v1 if v1 is not None else (ver2 - 1)

        if ver1 < 1:
            typer.echo(f"基准版本号无效 (v1={ver1})，无法进行对比", err=True)
            raise typer.Exit(code=1)

        store = ArtifactStore(database, settings.data_path("artifacts"), BlobStore(settings.data_path("blobs")))
        try:
            payload1 = store.read_json(artifact_id, ver1)
            payload2 = store.read_json(artifact_id, ver2)
        except Exception as exc:
            typer.echo(f"读取版本数据失败: {exc}", err=True)
            raise typer.Exit(code=1)

        lines1 = json.dumps(payload1, ensure_ascii=False, indent=2).splitlines(keepends=True)
        lines2 = json.dumps(payload2, ensure_ascii=False, indent=2).splitlines(keepends=True)

        diff = list(
            difflib.unified_diff(
                lines1,
                lines2,
                fromfile=f"v{ver1}",
                tofile=f"v{ver2}",
            )
        )
        if diff:
            typer.echo("".join(diff), nl=False)
        else:
            typer.echo(f"v{ver1} and v{ver2} are identical")
    except PipelineError as exc:
        typer.echo(f"对比失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@review_app.command("approve")
def review_approve(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key"),
    note: str = typer.Option("", "--note", help="审核备注"),
) -> None:
    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        sr_repo = StageRunRepo(database)
        latest_sr = sr_repo.get_latest(run_id, stage_key)
        if latest_sr is None:
            typer.echo(f"未找到 StageRun: run_id={run_id}, stage={stage_key}", err=True)
            raise typer.Exit(code=1)

        store, blobs, lineage, review, orchestrator = _services(settings, database)
        review.approve(latest_sr["id"], note=note)

        run = RunRepo(database).get(run_id)
        advanced: list[str] = []
        if bool(run["auto_advance"]):
            advanced = orchestrator.advance_run(run_id)

        typer.echo(f"approved stage {stage_key} (stage_run_id={latest_sr['id']})")
        if advanced:
            typer.echo(f"auto advanced stages: {', '.join(advanced)}")
    except PipelineError as exc:
        typer.echo(f"审核批准失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@review_app.command("reject")
def review_reject(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key"),
    rollback_to: str = typer.Option(..., "--rollback-to", help="回滚目标 Stage"),
    reason_code: str = typer.Option(..., "--reason-code", help="拒绝原因代码"),
    reason: str = typer.Option(..., "--reason", help="拒绝原因说明"),
) -> None:
    settings = _settings(ctx)
    try:
        code_enum = RejectReasonCode(reason_code)
    except ValueError:
        valid_codes = ", ".join(c.value for c in RejectReasonCode)
        typer.echo(f"无效的原因代码: '{reason_code}'. 可选值: {valid_codes}", err=True)
        raise typer.Exit(code=1)

    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        sr_repo = StageRunRepo(database)
        latest_sr = sr_repo.get_latest(run_id, stage_key)
        if latest_sr is None:
            typer.echo(f"未找到 StageRun: run_id={run_id}, stage={stage_key}", err=True)
            raise typer.Exit(code=1)

        store, blobs, lineage, review, orchestrator = _services(settings, database)
        res = review.reject(
            stage_run_id=latest_sr["id"],
            rollback_to=rollback_to,
            reason_code=code_enum,
            reason_text=reason,
        )
        typer.echo(
            f"rejected stage {stage_key}: rollback to {rollback_to}, new pending stage_run_id={res.new_stage_run_id}"
        )
    except PipelineError as exc:
        typer.echo(f"审核拒绝失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@review_app.command("edit")
def review_edit(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key"),
    file: Path = typer.Option(..., "--file", help="修改后的 JSON 产物文件路径"),
    slot: str = typer.Option(None, "--slot", help="产物槽位名称"),
    note: str = typer.Option("", "--note", help="编辑说明备注"),
) -> None:
    settings = _settings(ctx)
    if not file.is_file():
        typer.echo(f"产物文件不存在: {file}", err=True)
        raise typer.Exit(code=1)

    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        target_slot = _resolve_slot(database, run_id, stage_key, slot)
        sr_repo = StageRunRepo(database)
        latest_sr = sr_repo.get_latest(run_id, stage_key)
        if latest_sr is None:
            typer.echo(f"未找到 StageRun: run_id={run_id}, stage={stage_key}", err=True)
            raise typer.Exit(code=1)

        store, blobs, lineage, review, orchestrator = _services(settings, database)
        res = review.edit(
            stage_run_id=latest_sr["id"],
            slot=target_slot,
            new_payload_path=file,
            note=note,
        )
        typer.echo(
            f"edited stage {stage_key} slot {target_slot}: new active version v{res.new_version}"
        )
    except PipelineError as exc:
        typer.echo(f"编辑产物失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@review_app.command("regenerate")
def review_regenerate(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key"),
    feedback: Optional[str] = typer.Option(None, "--feedback", help="重新生成反馈意见"),
    shot: Optional[str] = typer.Option(None, "--shot", help="S4 局部重生成目标镜头 ID"),
    voiceover: bool = typer.Option(False, "--voiceover", help="S4 局部重生成配音"),
    voice: Optional[str] = typer.Option(None, "--voice", help="S4 配音重生成音色（仅与 --voiceover 联用）"),
    speed: Optional[float] = typer.Option(None, "--speed", help="S4 配音重生成语速（仅与 --voiceover 联用）"),
) -> None:
    is_local_s4 = shot is not None or voiceover
    if stage_key != "S4":
        if is_local_s4 or voice is not None or speed is not None:
            typer.echo(f"--shot/--voiceover/--voice/--speed 仅适用于 S4 阶段，当前为 {stage_key}", err=True)
            raise typer.Exit(code=1)
        if feedback is None:
            typer.echo("全阶段重新生成需要提供 --feedback 参数", err=True)
            raise typer.Exit(code=1)
    else:
        if shot is not None and voiceover:
            typer.echo("请勿同时指定 --shot 与 --voiceover", err=True)
            raise typer.Exit(code=1)
        if shot is not None:
            if not shot.strip():
                typer.echo("--shot 不能为空", err=True)
                raise typer.Exit(code=1)
            if voice is not None or speed is not None:
                typer.echo("--voice/--speed 仅可与 --voiceover 联用，不能用于 --shot", err=True)
                raise typer.Exit(code=1)
        elif voiceover:
            if speed is not None and speed <= 0:
                typer.echo("--speed 必须大于 0", err=True)
                raise typer.Exit(code=1)
        else:
            if voice is not None or speed is not None:
                typer.echo("--voice/--speed 仅可与 --voiceover 联用", err=True)
                raise typer.Exit(code=1)
            if feedback is None:
                typer.echo("全阶段重新生成需要提供 --feedback 参数（或使用 --shot / --voiceover 局部重生成）", err=True)
                raise typer.Exit(code=1)

    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        sr_repo = StageRunRepo(database)
        latest_sr = sr_repo.get_latest(run_id, stage_key)
        if latest_sr is None:
            typer.echo(f"未找到 StageRun: run_id={run_id}, stage={stage_key}", err=True)
            raise typer.Exit(code=1)

        store, blobs, lineage, review, orchestrator = _services(settings, database)

        if stage_key == "S4" and shot is not None:
            shot_id = shot.strip()
            asset_svc = _asset_bundle_service(settings, database, store, blobs)
            bundle = asset_svc.regen_shot(run_id, shot_id, feedback_text=feedback or "")
            if shot_id in bundle.shot_errors:
                typer.echo(
                    f"镜头 {shot_id} 局部重生成失败: {bundle.shot_errors[shot_id]}",
                    err=True,
                )
                raise typer.Exit(code=1)
            typer.echo(f"regenerated shot {shot_id} for run {run_id} (stage S4)")
            return

        if stage_key == "S4" and voiceover:
            asset_svc = _asset_bundle_service(settings, database, store, blobs)
            bundle = asset_svc.regen_voiceover(run_id, voice=voice, speed=speed)
            if bundle.voiceover_error:
                typer.echo(
                    f"配音局部重生成失败: {bundle.voiceover_error}",
                    err=True,
                )
                raise typer.Exit(code=1)
            typer.echo(f"regenerated voiceover for run {run_id} (stage S4)")
            return

        assert feedback is not None
        res = review.regenerate(latest_sr["id"], feedback_text=feedback)

        run = RunRepo(database).get(run_id)
        advanced: list[str] = []
        if bool(run["auto_advance"]):
            advanced = orchestrator.advance_run(run_id)

        typer.echo(
            f"regenerate requested for stage {stage_key}: new pending stage_run_id={res.new_stage_run_id}"
        )
        if advanced:
            typer.echo(f"auto advanced stages: {', '.join(advanced)}")
    except (PipelineError, ValueError) as exc:
        typer.echo(f"请求重新生成失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


def _parse_s4_picks(
    shot: Optional[str],
    candidate: Optional[int],
    pick: Optional[list[str]],
) -> list[tuple[str, int]]:
    if pick and (shot is not None or candidate is not None):
        raise ValueError("请勿同时混用 --shot/--candidate 与 --pick")
    if shot is not None or candidate is not None:
        if shot is None or candidate is None:
            raise ValueError("S4 选片需同时提供 --shot 和 --candidate")
        shot_id = shot.strip()
        if not shot_id:
            raise ValueError("--shot 不能为空")
        if candidate < 0:
            raise ValueError(f"候选索引不能为负数: {candidate}")
        return [(shot_id, candidate)]
    if not pick:
        raise ValueError("S4 选片请提供 --shot <shot_id> --candidate <idx> 或 --pick <shot_id>=<idx>")

    parsed: list[tuple[str, int]] = []
    seen_shots: set[str] = set()
    for raw_pick in pick:
        if "=" not in raw_pick:
            raise ValueError(f"无效的 --pick 格式: '{raw_pick}'，应为 <shot_id>=<idx>")
        shot_part, idx_part = raw_pick.split("=", 1)
        shot_id = shot_part.strip()
        idx_str = idx_part.strip()
        if not shot_id or not idx_str:
            raise ValueError(f"无效的 --pick 格式: '{raw_pick}'，应为 <shot_id>=<idx>")
        try:
            idx = int(idx_str)
        except ValueError as exc:
            raise ValueError(f"无效的候选索引: '{raw_pick}'，索引必须为整数") from exc
        if idx < 0:
            raise ValueError(f"候选索引不能为负数: '{raw_pick}'")
        if shot_id in seen_shots:
            raise ValueError(f"重复指定了镜头 '{shot_id}'")
        seen_shots.add(shot_id)
        parsed.append((shot_id, idx))
    return parsed


@review_app.command("select")
def review_select(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key (S1 或 S4)"),
    option: Optional[list[str]] = typer.Option(None, "--option", "-o", help="选定的创意方向 ID (S1 适用，最多选2个)"),
    shot: Optional[str] = typer.Option(None, "--shot", help="S4 选片镜头 ID"),
    candidate: Optional[int] = typer.Option(None, "--candidate", help="S4 选片候选索引"),
    pick: Optional[list[str]] = typer.Option(None, "--pick", help="S4 批量选片，格式 <shot_id>=<idx>，可重复"),
) -> None:
    if stage_key == "S1":
        if shot is not None or candidate is not None or pick:
            typer.echo("S1 阶段仅支持 --option/-o 选择创意方向，不支持 --shot/--candidate/--pick", err=True)
            raise typer.Exit(code=1)
        if not option:
            typer.echo("S1 阶段需要通过 --option/-o 指定至少 1 个创意方向 ID", err=True)
            raise typer.Exit(code=1)
    elif stage_key == "S4":
        if option:
            typer.echo("S4 阶段仅支持 --shot/--candidate 或 --pick，不支持 --option/-o", err=True)
            raise typer.Exit(code=1)
        try:
            s4_picks = _parse_s4_picks(shot, candidate, pick)
        except ValueError as exc:
            typer.echo(f"选片参数错误: {exc}", err=True)
            raise typer.Exit(code=1)
    else:
        typer.echo(f"select 命令仅适用于 S1（创意方向）或 S4（素材选片），当前为 {stage_key}", err=True)
        raise typer.Exit(code=1)

    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        store, blobs, lineage, review, orchestrator = _services(settings, database)
        if stage_key == "S4":
            asset_svc = _asset_bundle_service(settings, database, store, blobs)
            for shot_id, idx in s4_picks:
                asset_svc.select_shot(run_id, shot_id, idx)
                typer.echo(f"selected candidate {idx} for shot {shot_id} (run {run_id})")
            return

        assert option is not None
        run_ids = review.select_creative_option(run_id, option)
        if len(run_ids) == 1:
            typer.echo(f"selected option {option[0]} for run {run_id}")
            run = RunRepo(database).get(run_id)
            if bool(run["auto_advance"]):
                advanced = orchestrator.advance_run(run_id)
                if advanced:
                    typer.echo(f"auto advanced stages: {', '.join(advanced)}")
        else:
            typer.echo(
                f"selected option {option[0]} for run {run_ids[0]}, branched variant run {run_ids[1]} with option {option[1]}"
            )
            for rid in run_ids:
                run = RunRepo(database).get(rid)
                if bool(run["auto_advance"]):
                    advanced = orchestrator.advance_run(rid)
                    if advanced:
                        typer.echo(f"run {rid} auto advanced stages: {', '.join(advanced)}")
    except (PipelineError, ValueError) as exc:
        label = "选片失败" if stage_key == "S4" else "选择创意方向失败"
        typer.echo(f"{label}: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@review_app.command("upload")
def review_upload(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    stage_key: str = typer.Argument(..., help="Stage Key (必须为 S4)"),
    shot: str = typer.Option(..., "--shot", help="目标镜头 ID"),
    file: Path = typer.Option(..., "--file", help="本地替换素材文件路径"),
    note: str = typer.Option("", "--note", help="替换说明备注"),
) -> None:
    if stage_key != "S4":
        typer.echo(f"upload 命令仅适用于 S4 阶段镜头素材替换，当前为 {stage_key}", err=True)
        raise typer.Exit(code=1)
    shot_id = shot.strip()
    if not shot_id:
        typer.echo("--shot 不能为空", err=True)
        raise typer.Exit(code=1)
    if not file.is_file():
        typer.echo(f"素材文件不存在: {file}", err=True)
        raise typer.Exit(code=1)

    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        store, blobs, _, _, _ = _services(settings, database)
        asset_svc = _asset_bundle_service(settings, database, store, blobs)
        bundle = asset_svc.upload_shot(run_id, shot_id, file, note=note)
        sel = bundle.selections[shot_id]
        typer.echo(f"uploaded shot {shot_id} for run {run_id}: {sel.media_path}")
    except (PipelineError, ValueError) as exc:
        typer.echo(f"上传替换素材失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()


@app.command("rerun")
def rerun_cmd(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID"),
    from_stage: str = typer.Option(..., "--from", help="重跑起始 Stage Key"),
) -> None:
    settings = _settings(ctx)
    try:
        database = _database(settings)
    except PipelineError as exc:
        typer.echo(f"初始化数据库失败: {exc}", err=True)
        raise typer.Exit(code=1)

    try:
        try:
            RunRepo(database).get(run_id)
        except NotFoundError:
            typer.echo(f"Run 不存在: {run_id}", err=True)
            raise typer.Exit(code=1)

        try:
            StageRegistry.get(from_stage)
        except NotFoundError:
            typer.echo(f"Stage 不存在: {from_stage}", err=True)
            raise typer.Exit(code=1)

        store, blobs, lineage, review, orchestrator = _services(settings, database)
        advanced = orchestrator.rerun_from(run_id, from_stage, actor=settings.actor)
        typer.echo(f"rerun initiated for run {run_id} from stage {from_stage}")
        if advanced:
            typer.echo(f"auto advanced stages: {', '.join(advanced)}")
    except PipelineError as exc:
        typer.echo(f"重跑失败: {exc}", err=True)
        raise typer.Exit(code=1)
    finally:
        database.close()
