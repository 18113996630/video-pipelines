import pytest

from app.assetlib.models import (
    ComplianceRules,
    ProductProfile,
    SellingPoint,
)
from app.stages.fact_check import check_script_facts
from app.stages.models import (
    Brief,
    Cta,
    Hook,
    Script,
    ScriptSegment,
    SourceRef,
)


@pytest.fixture()
def sample_product() -> ProductProfile:
    return ProductProfile(
        name="FlowNote",
        tagline="极致流畅的笔记工具",
        audience_desc="知识工作者与学生",
        selling_points=[
            SellingPoint(
                id="sp_quick_capture",
                description="3秒闪念胶囊快速记录",
                evidence="实验室实测从冷启到保存平均 2.8 秒",
                evidence_source="benchmark_v1",
                claimable=True,
                forbidden_phrases=["天下第一快", "秒杀所有软件"],
            ),
            SellingPoint(
                id="sp_ai_organize",
                description="AI 智能整理分类",
                evidence="本地模型自动打标准确率 94%",
                evidence_source="model_eval_report",
                claimable=True,
                forbidden_phrases=["百分之百正确"],
            ),
            SellingPoint(
                id="sp_unclaimable",
                description="未经认证的医疗辅助功能",
                evidence="尚未通过国家医疗器械认证",
                evidence_source="internal_note",
                claimable=False,
                forbidden_phrases=[],
            ),
        ],
    )


@pytest.fixture()
def sample_compliance() -> ComplianceRules:
    return ComplianceRules(
        banned_words=["国家级", "最顶级", "绝对安全"],
        exaggeration_words=["暴爽", "炸裂", "史诗级"],
    )


@pytest.fixture()
def sample_brief() -> Brief:
    return Brief(
        goal="conversion",
        audience_ref="aud_pro",
        primary_selling_point_refs=["sp_quick_capture"],
        duration_target_s=30.0,
    )


def make_valid_script() -> Script:
    return Script(
        hook=Hook(lines=["灵感一闪而过？"], subtitle="灵感一闪而过？", duration_s=2.5),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["3秒快速记录每一次闪念"],
                subtitle="3秒快速记录闪念",
                duration_s=13.0,
                selling_point_ref="sp_quick_capture",
                source_ref=[
                    SourceRef(
                        asset_id="asset_demo_product",
                        asset_version=1,
                        field="selling_points.sp_quick_capture",
                    )
                ],
                visual_hint="展示快速输入界面",
            ),
            ScriptSegment(
                idx=1,
                lines=["AI 自动整理分类笔记"],
                subtitle="AI 自动整理归纳",
                duration_s=12.0,
                selling_point_ref="sp_ai_organize",
                source_ref=[
                    SourceRef(
                        asset_id="asset_demo_product",
                        asset_version=1,
                        field="selling_points.sp_ai_organize",
                    )
                ],
                visual_hint="展示分类标签生成",
            ),
        ],
        cta=Cta(lines=["点击立即免费体验 FlowNote"], subtitle="点击立即免费体验", duration_s=2.5),
        total_duration_s=30.0,
    )


def test_fact_check_valid_script_passes(
    sample_product: ProductProfile, sample_compliance: ComplianceRules, sample_brief: Brief
) -> None:
    script = make_valid_script()
    report = check_script_facts(script, sample_brief, sample_product, sample_compliance)
    assert report.passed is True
    assert report.total_errors == 0
    assert report.total_warnings == 0
    assert report.issues == []


def test_fact_check_unclaimable_selling_point_raises_error(
    sample_product: ProductProfile, sample_compliance: ComplianceRules, sample_brief: Brief
) -> None:
    script = make_valid_script()
    script.segments[0].selling_point_ref = "sp_unclaimable"
    script.segments[0].source_ref = [
        SourceRef(
            asset_id="asset_demo_product",
            asset_version=1,
            field="selling_points.sp_unclaimable",
        )
    ]
    report = check_script_facts(script, sample_brief, sample_product, sample_compliance)
    assert report.passed is False
    assert report.total_errors >= 1
    unclaimable_issues = [i for i in report.issues if i.rule_id == "FACT_UNCLAIMABLE_SELLING_POINT"]
    assert len(unclaimable_issues) == 1
    assert unclaimable_issues[0].severity == "error"
    assert unclaimable_issues[0].segment_idx == 0


def test_fact_check_invalid_source_ref(
    sample_product: ProductProfile, sample_compliance: ComplianceRules, sample_brief: Brief
) -> None:
    # 1. Missing source_ref on claim segment
    script = make_valid_script()
    script.segments[0].source_ref = []
    report = check_script_facts(script, sample_brief, sample_product, sample_compliance)
    assert report.passed is False
    assert any(i.rule_id == "FACT_INVALID_SOURCE_REF" for i in report.issues)

    # 2. Pointing to wrong field
    script2 = make_valid_script()
    script2.segments[0].source_ref = [
        SourceRef(
            asset_id="asset_demo_product",
            asset_version=1,
            field="selling_points.sp_wrong_id",
        )
    ]
    report2 = check_script_facts(script2, sample_brief, sample_product, sample_compliance)
    assert report2.passed is False
    assert any(i.rule_id == "FACT_INVALID_SOURCE_REF" for i in report2.issues)


def test_fact_check_banned_and_exaggeration_words(
    sample_product: ProductProfile, sample_compliance: ComplianceRules, sample_brief: Brief
) -> None:
    script = make_valid_script()
    script.hook.lines = ["国家级极致体验"]  # Banned word
    script.segments[0].lines = ["暴爽快速记录"]  # Exaggeration word
    report = check_script_facts(script, sample_brief, sample_product, sample_compliance)
    assert report.passed is False
    assert report.total_errors >= 1
    assert report.total_warnings >= 1
    assert any(i.rule_id == "COMPLIANCE_BANNED_WORD" for i in report.issues)
    assert any(i.rule_id == "COMPLIANCE_EXAGGERATION_WORD" for i in report.issues)


def test_fact_check_forbidden_phrases(
    sample_product: ProductProfile, sample_compliance: ComplianceRules, sample_brief: Brief
) -> None:
    script = make_valid_script()
    script.segments[0].lines = ["天下第一快 记录工具"]
    report = check_script_facts(script, sample_brief, sample_product, sample_compliance)
    assert report.passed is False
    assert any(i.rule_id == "SELLING_POINT_FORBIDDEN_PHRASE" for i in report.issues)


def test_fact_check_duration_deviation(
    sample_product: ProductProfile, sample_compliance: ComplianceRules, sample_brief: Brief
) -> None:
    script = make_valid_script()
    # 30s target, 35s total is > 10% deviation (16.7%)
    script.total_duration_s = 35.0
    report = check_script_facts(script, sample_brief, sample_product, sample_compliance)
    assert report.passed is True  # Warning does not fail passed status
    assert report.total_warnings >= 1
    assert any(i.rule_id == "DURATION_DEVIATION_EXCEEDED" for i in report.issues)
