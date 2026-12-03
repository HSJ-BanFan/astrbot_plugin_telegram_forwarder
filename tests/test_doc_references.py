"""Behavioral controls for the offline documentation check."""

import json
from pathlib import Path
import re
import shutil

import pytest

from scripts.check_docs import check


@pytest.fixture
def documentation(tmp_path):
    checkout = Path(__file__).resolve().parents[1]
    catalog = json.loads((checkout / "docs/reference-checks.json").read_text(encoding="utf-8"))
    documents = {catalog["index"]["document"], *catalog["documents"]}
    sources = {fact["source"] for fact in catalog["facts"]}
    documents.update(fact["document"] for fact in catalog["facts"])
    for relative in documents | sources:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(checkout / relative, target)
    for relative in (
        ".agents/skills/verify-telegram-forwarder/SKILL.md",
        ".agents/skills/verify-telegram-forwarder/features/README.md",
        "core/CLAUDE.md", "core/senders/CLAUDE.md", "core/filters/CLAUDE.md",
        "core/mergers/CLAUDE.md", "common/CLAUDE.md", "web/CLAUDE.md",
        ".github/workflows/python-ci.yml", "docs/reference-checks.json",
        "docs/specs/auto-recall-spec.md", "docs/adr/ADR-004-web-editor-bootstrap.md",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixture reference\n", encoding="utf-8")
    return tmp_path, catalog


def test_current_references_pass(documentation):
    root, catalog = documentation
    assert check(root, catalog, historical=False) == []


@pytest.mark.parametrize(
    ("document", "old", "new", "diagnostic"),
    [
        ("AGENTS.md", "(CLAUDE.md)", "(missing-required.md)", "missing repository reference 'missing-required.md'"),
        ("AGENTS.md", "(CLAUDE.md)", "(https://example.invalid/guide)", "is not a repository path"),
        ("docs/agents/domain.md", "`QQSender`", "`QQOneBotSender`", "documented 'QQOneBotSender' disagrees"),
        ("docs/adr/ADR-001-auto-recall-lifecycle.md", "仅接受 `log`", "仅接受 `keep`", "documented 'keep' disagrees"),
    ],
)
def test_drift_reports_document_and_line(documentation, document, old, new, diagnostic):
    root, catalog = documentation
    path = root / document
    original = path.read_text(encoding="utf-8")
    assert old in original
    number = original[:original.index(old)].count("\n") + 1
    path.write_text(original.replace(old, new, 1), encoding="utf-8")
    errors = check(root, catalog, historical=False)
    assert any(error.startswith(f"{document}:{number}: ") and diagnostic in error for error in errors)


@pytest.mark.parametrize("key", ["astrbot_version", "version"])
def test_metadata_drift_uses_the_source_value(documentation, key):
    root, catalog = documentation
    fact = next(fact for fact in catalog["facts"] if fact.get("key") == key)
    path = root / fact["document"]
    original = path.read_text(encoding="utf-8")
    match = re.search(fact["pattern"], original)
    assert match is not None
    number = original[:match.start(1)].count("\n") + 1
    changed = original[:match.start(1)] + "0.0.0" + original[match.end(1):]
    path.write_text(changed, encoding="utf-8")
    errors = check(root, catalog, historical=False)
    assert any(
        error.startswith(f"{fact['document']}:{number}: ")
        and "documented '0.0.0' disagrees with metadata.yaml" in error
        for error in errors
    )


def test_source_declaration_is_required(documentation):
    root, catalog = documentation
    source = root / "core/senders/qq.py"
    source.write_text("class OtherSender: pass\n", encoding="utf-8")
    errors = check(root, catalog, historical=False)
    assert any("missing class declaration QQSender" in error for error in errors)


def test_historical_adr_body_is_not_a_current_contract(documentation):
    root, catalog = documentation
    path = root / "docs/adr/ADR-001-auto-recall-lifecycle.md"
    original = path.read_text(encoding="utf-8")
    assert "`AutoRecallManager`" in original
    path.write_text(original.replace("`AutoRecallManager`", "`NotARealClass`", 1), encoding="utf-8")
    assert check(root, catalog, historical=False) == []
