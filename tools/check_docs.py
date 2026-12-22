"""Verify public documentation links and example JSON files."""

import json
from pathlib import Path
import re


root = Path(__file__).resolve().parents[1]
documents = [root / "README.md", root / "README.zh-CN.md", *sorted((root / "docs").glob("*.md")), root / "examples" / "README.md"]
for document in documents:
    for link in re.findall(r"\]\(([^)]+)\)", document.read_text(encoding="utf-8")):
        if link.startswith(("https://", "http://", "#")):
            continue
        target = (document.parent / link.split("#", 1)[0]).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise SystemExit(f"Broken local link: {document.name} -> {link}")
fixtures = list((root / "examples").rglob("*.json"))
for path in fixtures:
    json.loads(path.read_text(encoding="utf-8"))
for path in (root / "examples").rglob("*.jsonl"):
    for line in path.read_text(encoding="utf-8").splitlines():
        json.loads(line)
print(f"OK: {len(documents)} public documents, {len(fixtures)} JSON fixtures")
