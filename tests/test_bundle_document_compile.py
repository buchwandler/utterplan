from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import tomlkit

from utterplan import compile_document
from utterplan._document_service import (
    DocumentCompileStart,
    _compile_document_service,
    _DocumentBundleServiceError,
)
from utterplan.config import LinguisticsConfig, PlannerConfig
from utterplan.model import FlowPlan

FIXTURE = Path(__file__).parent / "fixtures/document-bundle-v1/story.ssmd-bundle"


def _ssmd(text: str, *, language: str | None = "en-US") -> str:
    header = '---\nssmd_version: "0.9"\n'
    if language is not None:
        header += f"language: {language}\n"
    return f"{header}---\n\n{text}\n"


def _workspace(
    tmp_path: Path, name: str = "story.ssmd-bundle", *, text: str = "Original content."
) -> Path:
    root = tmp_path / name
    shutil.copytree(FIXTURE, root)
    (root / "document.ssmd.md").write_text(_ssmd(text), encoding="utf-8")
    return root


def _config() -> PlannerConfig:
    return PlannerConfig(
        language="en-US",
        text_preparation="identity",
        linguistics=LinguisticsConfig(use_spacy=False),
    )


def _report(path: Path) -> dict[str, object]:
    return dict(tomlkit.parse(path.read_text(encoding="utf-8")))


def _plan_text(path: Path) -> str:
    plan = FlowPlan.load(path)
    return " ".join(segment.text for unit in plan.flow for segment in unit.segments)


def _flow_signature(plan: FlowPlan) -> tuple[tuple[object, ...], ...]:
    return tuple(
        (
            segment.text,
            segment.language.casefold(),
            tuple(
                (token.start, token.end, token.surface(segment.text), token.lemma)
                for token in segment.tokens
            ),
            segment.directives,
            tuple(
                (item.start, item.end, item.source, item.kind, item.rule)
                for item in segment.replacements
            ),
        )
        for unit in plan.flow
        for segment in unit.segments
    )


def test_authored_id_and_art_overrides_match_direct_ssmd_compilation(tmp_path: Path) -> None:
    source_text = (
        'Because [ID]{sub="I D"} and [ART]{sub="A R T"} then [bonjour]{lang="fr"} finally.'
    )
    config = replace(_config(), text_preparation="ssmd")
    root = _workspace(tmp_path, text=source_text)

    direct = compile_document(_ssmd(source_text), input_format="ssmd", config=config).plan
    result = _compile_document_service(root, planner_config=config)

    assert result.exit_code == 0
    bundled = FlowPlan.load(result.plan_path)
    assert _flow_signature(bundled) == _flow_signature(direct)
    speech_text = " ".join(segment.text for unit in bundled.flow for segment in unit.segments)
    assert "I D" in speech_text
    assert "A R T" in speech_text
    spelled = [
        segment
        for unit in bundled.flow
        for segment in unit.segments
        if segment.text in {"I D", "A R T"}
    ]
    assert len(spelled) == 2
    assert all(segment.directives.say_as is not None for segment in spelled)
    assert all(segment.directives.say_as.interpret_as == "characters" for segment in spelled)
    assert any(segment.language.casefold() == "fr" for segment in bundled.flow[0].segments)
    assert all(
        replacement.surface(segment.text) == segment.text
        for segment in spelled
        for replacement in segment.replacements
    )


def test_compile_document_bundle_writes_default_plan_and_one_item_report_without_source_changes(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    manifest = root / "manifest.json"
    source = root / "document.ssmd.md"
    manifest_before = manifest.read_bytes()
    source_before = source.read_bytes()
    starts: list[DocumentCompileStart] = []
    progress = []

    result = _compile_document_service(
        root,
        planner_config=_config(),
        on_start=starts.append,
        on_progress=progress.append,
    )

    output_dir = root / "utterplan"
    assert result.exit_code == 0
    assert result.failed == 0
    assert result.document_id == "document-0001"
    assert result.plan_path == output_dir / "document.utterplan.toml"
    assert result.report_path == output_dir / "compile-report.toml"
    assert result.plan_path.is_file()
    assert result.report_path.is_file()
    assert "Original content." in _plan_text(result.plan_path)
    assert manifest.read_bytes() == manifest_before
    assert source.read_bytes() == source_before
    assert len(starts) == 1 and starts[0].document_id == "document-0001"
    assert starts[0].dirty is None
    assert len(progress) == 1 and progress[0].status == "written"
    report = _report(result.report_path)
    assert report["requested"] == 1
    assert report["written"] == 1
    assert report["failed"] == 0
    assert report["item"][0]["id"] == "document-0001"
    assert report["item"][0]["source"] == str(source)


def test_compile_document_bundle_uses_edited_content_with_stale_digest(tmp_path: Path) -> None:
    root = _workspace(tmp_path, text="Original content.")
    manifest = root / "manifest.json"
    manifest_before = manifest.read_bytes()
    source = root / "document.ssmd.md"
    source.write_text(_ssmd("Edited current content."), encoding="utf-8")
    source_before = source.read_bytes()

    result = _compile_document_service(root, planner_config=_config())

    assert result.exit_code == 0
    assert "Edited current content." in _plan_text(result.plan_path)
    assert manifest.read_bytes() == manifest_before
    assert source.read_bytes() == source_before


def test_missing_document_fails_before_creating_derived_outputs(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / "document.ssmd.md").unlink()

    with pytest.raises(_DocumentBundleServiceError, match="bundle item is missing"):
        _compile_document_service(root, planner_config=_config())

    assert not (root / "utterplan").exists()


def test_invalid_ssmd_is_a_reported_compile_failure_without_plan(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    source = root / "document.ssmd.md"
    source.write_text('---\nssmd_version: "0.8"\n---\n\nBad dialect.\n', encoding="utf-8")

    result = _compile_document_service(root, planner_config=_config())

    assert result.exit_code == 1
    assert not result.plan_path.exists()
    item = _report(result.report_path)["item"][0]
    assert item["status"] == "failed"
    assert item["stage"] == "compile"


def test_existing_plan_is_protected_unless_force_is_used(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    output = root / "utterplan" / "document.utterplan.toml"
    output.parent.mkdir(parents=True)
    output.write_text("sentinel", encoding="utf-8")

    protected = _compile_document_service(root, planner_config=_config())

    assert protected.exit_code == 1
    assert output.read_text(encoding="utf-8") == "sentinel"
    assert _report(protected.report_path)["item"][0]["status"] == "failed"

    forced = _compile_document_service(root, planner_config=_config(), force=True)

    assert forced.exit_code == 0
    assert "Original content." in _plan_text(output)


def test_output_override_and_report_override_do_not_create_default_layout(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    output_dir = tmp_path / "build" / "plans"
    report = tmp_path / "reports" / "document.toml"

    result = _compile_document_service(
        root,
        output_dir=output_dir,
        report=report,
        planner_config=_config(),
    )

    assert result.exit_code == 0
    assert result.output_dir == output_dir
    assert result.report_path == report
    assert result.plan_path.is_file()
    assert result.plan_path == output_dir / "document.utterplan.toml"
    assert report.is_file()
    assert not (root / "utterplan").exists()


def test_output_collisions_are_rejected_before_creating_directories(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    output_dir = tmp_path / "collision-plans"
    plan_path = output_dir / "document.utterplan.toml"

    with pytest.raises(_DocumentBundleServiceError, match="report path collides"):
        _compile_document_service(
            root,
            output_dir=output_dir,
            report=plan_path,
            planner_config=_config(),
        )
    assert not output_dir.exists()

    with pytest.raises(_DocumentBundleServiceError, match="overwrite source workspace"):
        _compile_document_service(
            root,
            output_dir=output_dir,
            report=root / "manifest.json",
            planner_config=_config(),
        )
    assert not output_dir.exists()

    with pytest.raises(_DocumentBundleServiceError, match="overwrite source workspace"):
        _compile_document_service(
            root,
            output_dir=output_dir,
            report=root / "document.ssmd.md",
            planner_config=_config(),
        )
    assert not output_dir.exists()
    source = root / "document.ssmd.md"
    for unsafe_output_dir in (source, source / "nested"):
        with pytest.raises(_DocumentBundleServiceError, match="output directory overlaps"):
            _compile_document_service(
                root,
                output_dir=unsafe_output_dir,
                planner_config=_config(),
            )
    assert not (root / "utterplan").exists()


def test_invalid_manifest_is_rejected_before_output_creation(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    manifest = root / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["format"] = "ssmdconvert.book"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    output_dir = tmp_path / "invalid-plans"

    with pytest.raises(
        _DocumentBundleServiceError, match="bundle manifest chapters must be an array"
    ):
        _compile_document_service(root, output_dir=output_dir, planner_config=_config())
    assert not output_dir.exists()


def test_ssmd_language_is_authority_and_manifest_language_is_not_fallback(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    result = _compile_document_service(root, planner_config=_config())
    assert result.exit_code == 0

    no_header_language = _workspace(tmp_path, "no-language.ssmd-bundle")
    source = no_header_language / "document.ssmd.md"
    source.write_text(_ssmd("No declared language.", language=None), encoding="utf-8")
    missing_fallback = _compile_document_service(no_header_language, planner_config=_config())
    assert missing_fallback.exit_code == 1
    assert _report(missing_fallback.report_path)["item"][0]["code"] == "input.language_required"

    with_fallback = _compile_document_service(
        no_header_language,
        language="en-US",
        planner_config=_config(),
        force=True,
    )
    assert with_fallback.exit_code == 0


def test_document_file_path_is_rejected_by_service(tmp_path: Path) -> None:
    root = _workspace(tmp_path)

    with pytest.raises(_DocumentBundleServiceError, match="canonical SSMD bundle root"):
        _compile_document_service(root / "document.ssmd.md", planner_config=_config())

    assert not (root / "utterplan").exists()
