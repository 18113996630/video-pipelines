from __future__ import annotations

from app.assetlib.models import (
    ComplianceRules,
    ProductProfile,
)
from app.stages.models import (
    Brief,
    FactCheckIssue,
    FactCheckReport,
    Script,
)


def check_script_facts(
    script: Script,
    brief: Brief,
    product: ProductProfile,
    compliance: ComplianceRules,
    asset_versions: dict[str, int] | None = None,
) -> FactCheckReport:
    issues: list[FactCheckIssue] = []

    # 1. Compliance scan on all text components
    text_blocks: list[tuple[int | None, list[str]]] = [
        (None, script.hook.lines + [script.hook.subtitle]),
    ]
    for seg in script.segments:
        text_blocks.append((seg.idx, seg.lines + [seg.subtitle]))
    text_blocks.append((None, script.cta.lines + [script.cta.subtitle]))

    for seg_idx, lines in text_blocks:
        combined = " ".join(lines)
        for banned in compliance.banned_words:
            if banned and banned in combined:
                issues.append(
                    FactCheckIssue(
                        severity="error",
                        segment_idx=seg_idx,
                        rule_id="COMPLIANCE_BANNED_WORD",
                        message=f"Contains banned word '{banned}'",
                        evidence=banned,
                    )
                )
        for exag in compliance.exaggeration_words:
            if exag and exag in combined:
                issues.append(
                    FactCheckIssue(
                        severity="warn",
                        segment_idx=seg_idx,
                        rule_id="COMPLIANCE_EXAGGERATION_WORD",
                        message=f"Contains exaggeration word '{exag}'",
                        evidence=exag,
                    )
                )

    # 2. Selling point & source_ref validation
    sp_map = {sp.id: sp for sp in product.selling_points}
    for seg in script.segments:
        if not seg.selling_point_ref:
            continue

        sp_id = seg.selling_point_ref
        if sp_id not in sp_map:
            issues.append(
                FactCheckIssue(
                    severity="error",
                    segment_idx=seg.idx,
                    rule_id="FACT_SELLING_POINT_NOT_FOUND",
                    message=f"Selling point '{sp_id}' not found in product profile",
                )
            )
            continue

        sp = sp_map[sp_id]
        if not sp.claimable:
            issues.append(
                FactCheckIssue(
                    severity="error",
                    segment_idx=seg.idx,
                    rule_id="FACT_UNCLAIMABLE_SELLING_POINT",
                    message=f"Selling point '{sp.id}' is marked claimable=False and cannot be claimed",
                )
            )

        if not seg.source_ref:
            issues.append(
                FactCheckIssue(
                    severity="error",
                    segment_idx=seg.idx,
                    rule_id="FACT_INVALID_SOURCE_REF",
                    message=f"Claim segment {seg.idx} has empty source_ref",
                )
            )
        else:
            expected_field = f"selling_points.{sp_id}"
            for src in seg.source_ref:
                if src.field != expected_field:
                    issues.append(
                        FactCheckIssue(
                            severity="error",
                            segment_idx=seg.idx,
                            rule_id="FACT_INVALID_SOURCE_REF",
                            message=f"source_ref field '{src.field}' does not match expected '{expected_field}'",
                        )
                    )
                if asset_versions and src.asset_id in asset_versions:
                    curr_ver = asset_versions[src.asset_id]
                    if src.asset_version != curr_ver:
                        issues.append(
                            FactCheckIssue(
                                severity="warn",
                                segment_idx=seg.idx,
                                rule_id="FACT_STALE_SOURCE_REF_VERSION",
                                message=f"source_ref asset_version {src.asset_version} != current {curr_ver}",
                            )
                        )

        if not sp.evidence or not sp.evidence.strip():
            issues.append(
                FactCheckIssue(
                    severity="error",
                    segment_idx=seg.idx,
                    rule_id="FACT_MISSING_EVIDENCE",
                    message=f"Selling point '{sp.id}' lacks valid evidence support",
                )
            )

        combined_seg_text = " ".join(seg.lines + [seg.subtitle])
        for forbidden in sp.forbidden_phrases:
            if forbidden and forbidden in combined_seg_text:
                issues.append(
                    FactCheckIssue(
                        severity="error",
                        segment_idx=seg.idx,
                        rule_id="SELLING_POINT_FORBIDDEN_PHRASE",
                        message=f"Segment {seg.idx} contains forbidden phrase '{forbidden}' for selling point '{sp.id}'",
                        evidence=forbidden,
                    )
                )

    # 3. Duration deviation check
    if brief.duration_target_s > 0:
        dev = abs(script.total_duration_s - brief.duration_target_s) / brief.duration_target_s
        if dev > 0.10:
            issues.append(
                FactCheckIssue(
                    severity="warn",
                    segment_idx=None,
                    rule_id="DURATION_DEVIATION_EXCEEDED",
                    message=f"Script total duration {script.total_duration_s}s deviates from target {brief.duration_target_s}s by {dev:.1%}",
                )
            )

    return FactCheckReport(issues=issues)
