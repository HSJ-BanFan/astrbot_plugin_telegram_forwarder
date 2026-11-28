"""Execute draft navigation and save behavior in both shipped frontends."""

import os
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("frontend", ["web", "scripts/dashboard_overrides", "pages/dashboard"])
def test_actual_html_has_accessible_draft_and_toast_slots(frontend):
    class Slots(HTMLParser):
        def __init__(self):
            super().__init__()
            self.in_main = False
            self.slots = {}

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "main" and "content" in attrs.get("class", "").split():
                self.in_main = True
            if attrs.get("id") in {"toast", "configDirtyIndicator"}:
                assert attrs["id"] not in self.slots
                self.slots[attrs["id"]] = (self.in_main, attrs)

        def handle_endtag(self, tag):
            if tag == "main":
                self.in_main = False

    parser = Slots()
    parser.feed((ROOT / frontend / "index.html").read_text(encoding="utf-8"))
    assert set(parser.slots) == {"toast", "configDirtyIndicator"}
    for in_main, attrs in parser.slots.values():
        assert in_main
        assert attrs["role"] == "status"
    toast = parser.slots["toast"][1]
    assert toast["aria-live"] == "polite"
    assert toast["aria-atomic"] == "true"
    assert "hidden" in parser.slots["configDirtyIndicator"][1]


@pytest.mark.parametrize("frontend", ["web", "pages/dashboard"])
def test_draft_navigation_and_save_behavior(frontend, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    assets = tmp_path / "assets"
    shutil.copytree(ROOT / frontend / "assets", assets)
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    result = subprocess.run(
        [node, "--test", str(ROOT / "tests/frontend/drafts.mjs")],
        env={**os.environ, "MERGE_ASSETS": assets.as_uri()},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
