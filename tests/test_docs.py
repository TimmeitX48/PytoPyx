"""Links between the documents, and the flags they describe."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from pytopyx.cli import build_arg_parser, build_cmd_parser, build_embed_parser

ROOT = Path(__file__).resolve().parent.parent
PAGES = [ROOT / "README.md", ROOT / "README_ru.md", *sorted((ROOT / "docs").glob("*.md"))]


def _text(page: Path) -> str:
    """*page* without its code blocks."""
    return re.sub(r"^```.*?^```", "", page.read_text(encoding="utf-8"), flags=re.M | re.S)


def _anchors(page: Path) -> "set[str]":
    """The anchors GitHub gives to the headings of *page*."""
    titles = re.findall(r"^#+ (.+)$", _text(page), re.M)
    return {re.sub(r"[^\w\- ]", "", t.strip().lower()).replace(" ", "-") for t in titles}


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_local_links_lead_somewhere(page):
    broken = []
    for link in re.findall(r"\]\(([^)\s]+)\)", _text(page)):
        if re.match(r"[a-z]+:", link):
            continue
        name, _, anchor = link.partition("#")
        target = page.parent / name if name else page
        if not target.exists() or anchor and anchor not in _anchors(target):
            broken.append(link)
    assert not broken


@pytest.mark.parametrize("name", ["commands.md", "commands_ru.md"])
@pytest.mark.parametrize("number, parser", [
    (1, build_arg_parser), (2, build_cmd_parser), (3, build_embed_parser)])
def test_every_flag_is_described(name, number, parser):
    """The second to fourth chapters are the translator, build and embed."""
    chapter = _text(ROOT / "docs" / name).split("\n## ")[number + 1]
    flags = {o for a in parser()._actions for o in a.option_strings if o.startswith("--")}
    missing = {f for f in flags - {"--help", "--version"}
               if not re.search(re.escape(f) + r"\b(?!-)", chapter)}
    assert not missing
