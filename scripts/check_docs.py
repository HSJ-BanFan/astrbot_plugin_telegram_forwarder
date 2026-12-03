"""Check the registered engineering references without imports or writes to product code."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re


def read_source(root: Path, relative: str) -> str:
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"repository path escapes root: {relative}")
    return path.read_text(encoding="utf-8")


def document_scope(lines: list[str], section: str | None) -> list[tuple[int, str]]:
    numbered = list(enumerate(lines, 1))
    if section is None:
        return numbered
    start = next((i for i, line in enumerate(lines) if line == section), None)
    if start is None:
        raise ValueError(f"missing section {section!r}; restore the registered heading")
    level = len(section) - len(section.lstrip("#"))
    end = len(lines)
    for i in range(start + 1, len(lines)):
        heading = re.match(r"^(#+) ", lines[i])
        if heading and len(heading[1]) <= level:
            end = i
            break
    return numbered[start:end]


def check(root: Path, catalog: dict, historical: bool) -> list[str]:
    errors = []

    def scope(document: str, section: str | None = None) -> list[tuple[int, str]]:
        try:
            return document_scope(read_source(root, document).splitlines(), section)
        except (OSError, ValueError) as exc:
            errors.append(f"{document}:1: {exc}; restore the required document or catalog scope")
            return []

    def paths(document: str, lines: list[tuple[int, str]], required: bool = False) -> None:
        for number, line in lines:
            targets = re.findall(r"`([^`\n]+\.md)`|\[[^\]]*\]\(([^)]+)\)", line)
            for code, link in targets:
                target = (code or link).split("#", 1)[0]
                if not target:
                    continue
                if "://" in target or target.startswith("mailto:"):
                    if required:
                        errors.append(
                            f"{document}:{number}: required reference {target!r} is not a repository path; "
                            "use a committed repository file"
                        )
                    continue
                path = (root / Path(document).parent / target).resolve()
                exists = path.is_file() if required else path.exists()
                if not path.is_relative_to(root) or not exists:
                    errors.append(
                        f"{document}:{number}: missing repository reference {target!r}; "
                        "fix the path or commit the required file"
                    )

    index = catalog["index"]
    if not historical:
        index_lines = scope(index["document"], index["section"])
        if index_lines and not any(re.search(r"\[[^\]]+\]\([^)]+\)", line) for _, line in index_lines):
            errors.append(f"{index['document']}:1: empty required index; restore required Markdown links")
        paths(index["document"], index_lines, required=True)
    for document in catalog["documents"]:
        paths(document, scope(document))

    for fact in catalog["facts"]:
        document = fact["document"]
        section = fact.get("historical_section") if historical else fact.get("section")
        if historical and section is None:
            section = fact.get("section")
        lines = scope(document, section)
        if not lines:
            continue
        try:
            source = read_source(root, fact["source"])
            if fact["kind"] == "metadata":
                value = re.search(rf"^{re.escape(fact['key'])}:\s*(.+)$", source, re.MULTILINE)
                if value is None:
                    raise ValueError(f"missing metadata key {fact['key']}")
                expected = {value[1].strip().strip('\"\'')}
            elif fact["kind"] == "class":
                tree = ast.parse(source)
                expected = {fact["name"]}
                if not any(isinstance(node, ast.ClassDef) and node.name == fact["name"] for node in tree.body):
                    raise ValueError(f"missing class declaration {fact['name']}")
            elif fact["kind"] == "choices":
                tree = ast.parse(source)
                owner, method = fact["key"].split(".")
                cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner)
                function = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == method)
                values = [ast.literal_eval(node) for node in ast.walk(function) if isinstance(node, ast.Set)]
                if len(values) != 1 or not all(isinstance(value, str) for value in values[0]):
                    raise ValueError(f"expected one string choice set in {fact['key']}")
                expected = values[0]
            else:
                raise ValueError(f"unknown fact kind {fact['kind']!r}")
        except (OSError, ValueError, SyntaxError, StopIteration) as exc:
            errors.append(
                f"{document}:{lines[0][0]}: cannot verify {fact['source']}: {exc}; "
                "restore the source declaration or update the registered reference"
            )
            continue
        matches = [(number, match[1]) for number, line in lines for match in re.finditer(fact["pattern"], line)]
        if not matches:
            errors.append(
                f"{document}:{lines[0][0]}: missing registered fact {fact.get('key', fact.get('name'))!r}; "
                f"restore the statement using {fact['source']} and its catalog pattern"
            )
        for number, observed in matches:
            if observed not in expected:
                errors.append(
                    f"{document}:{number}: documented {observed!r} disagrees with {fact['source']} "
                    f"{sorted(expected)!r}; update the current statement to match the source"
                )
        if fact["kind"] == "choices" and matches and {value for _, value in matches} != expected:
            errors.append(
                f"{document}:{matches[0][0]}: documented choices differ from {fact['source']} "
                f"{sorted(expected)!r}; document every supported choice"
            )
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--catalog", type=Path, default=Path(__file__).resolve().parents[1] / "docs/reference-checks.json")
    parser.add_argument("--historical", action="store_true", help="audit original ADR scopes and omit the new index")
    args = parser.parse_args()
    try:
        catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
        errors = check(args.root.resolve(), catalog, args.historical)
    except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
        line = exc.lineno if isinstance(exc, json.JSONDecodeError) else 1
        print(f"{args.catalog.name}:{line}: invalid documentation catalog: {exc}; fix the catalog")
        return 1
    for error in errors:
        print(error)
    if errors:
        print(f"Documentation references failed ({len(errors)} errors).")
        return 1
    print("Documentation references OK (read-only, offline).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
