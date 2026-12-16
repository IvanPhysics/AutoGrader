"""Turn an exported Gradescope submission PDF into page images for the grader.

Gradescope's "Export Submissions" PDFs have quirks this module handles:

* For graded assignments the first page(s) are a grade summary (scores and checked rubric items).
  These are detected and dropped so the AI never sees an existing grade.
* Each page carries a small overlay "Questions assigned to the following page: 4 and 5" (or
  "No questions assigned ..."). That is the student's page-to-question tagging, used to send only
  the relevant pages for each question.
* Trailing blank pages are dropped.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import pymupdf

TAG_RE = re.compile(r"Questions?\s+assigned\s+to\s+the\s+following\s+pages?\s*:\s*([^\n]+)", re.IGNORECASE)
NO_TAG_RE = re.compile(r"No\s+questions\s+assigned\s+to\s+the\s+following\s+page", re.IGNORECASE)
SCORE_RE = re.compile(r"\d+(?:\.\d+)?\s*/\s*\d+(?:\.\d+)?\s*pts", re.IGNORECASE)

CACHE_VERSION = 4  # 4: every page note is read (a page can carry several)


@dataclass
class PageInfo:
    number: int  # 1-based page number in the original PDF
    kind: str  # "content" | "cover" | "blank"
    tags: list[str] | None  # question numbers the student assigned; [] = explicitly none; None = unknown
    image: str | None = None  # path to the rendered JPEG (content pages only)
    width: int = 0
    height: int = 0
    auto_tags: list[str] | None = None  # questions found on the page by AutoGrader (untagged submissions)


def parse_tags(text: str) -> list[str] | None:
    """Questions a page is tagged with: a list ([] = tagged with none), or None if the page has no note.

    A page can carry several notes, e.g. "Question assigned to the following page: 4" and another
    for 5; all of them count.
    """
    found = TAG_RE.findall(text)
    if found:
        tags: list[str] = []
        for group in found:
            tags += [t for t in re.findall(r"\d+(?:\.\d+)*[a-z]?", group) if t not in tags]
        return tags
    if NO_TAG_RE.search(text):
        return []
    return None


def is_cover_page(text: str) -> bool:
    if TAG_RE.search(text) or NO_TAG_RE.search(text):
        return False
    return "Total Points" in text or bool(SCORE_RE.search(text))


def is_blank(page: pymupdf.Page) -> bool:
    if page.get_text().strip():
        return False
    pix = page.get_pixmap(dpi=24, colorspace=pymupdf.csGRAY)
    samples = pix.samples
    dark = sum(1 for b in samples if b < 200)
    return dark / max(len(samples), 1) < 0.002


def tag_matches(tag: str, question_id: str) -> bool:
    """A page tagged "5.2" belongs to question "5"; a page tagged "5" belongs to "5" and "5.x"."""
    return tag == question_id or tag.startswith(question_id + ".") or question_id.startswith(tag + ".")


def analyze_and_render(pdf_path: Path, out_dir: Path, max_px: int = 1568, quality: int = 80,
                       drop_cover: bool = True) -> list[PageInfo]:
    """Classify every page and render content pages to JPEG (cached in out_dir).

    ``drop_cover=False`` keeps leading pages that look like Gradescope's grade summary: a scanned
    exam's cover page can carry a score table ("1. ___ / 20 pts") and the student's name."""
    out_dir.mkdir(parents=True, exist_ok=True)
    index_file = out_dir / "pages.json"
    stamp = {"v": CACHE_VERSION, "pdf_size": pdf_path.stat().st_size, "max_px": max_px, "quality": quality}
    if not drop_cover:  # only then, so caches made before this option stay valid
        stamp["keep_cover"] = True
    if index_file.exists():
        cached = json.loads(index_file.read_text())
        if cached.get("stamp") == stamp and all(
            Path(p["image"]).exists() for p in cached["pages"] if p["image"]
        ):
            return [PageInfo(**p) for p in cached["pages"]]

    doc = pymupdf.open(pdf_path)
    pages: list[PageInfo] = []
    leading = True
    for i, page in enumerate(doc):
        text = page.get_text()
        if leading and drop_cover and is_cover_page(text):
            pages.append(PageInfo(i + 1, "cover", None))
            continue
        leading = False
        if is_blank(page):
            pages.append(PageInfo(i + 1, "blank", None))
            continue
        zoom = max_px / max(page.rect.width, page.rect.height)
        zoom = min(zoom, 4.0)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csRGB)
        img = out_dir / f"p{i + 1:03d}.jpg"
        pix.save(img, jpg_quality=quality)
        pages.append(PageInfo(i + 1, "content", parse_tags(text), str(img), pix.width, pix.height))
    doc.close()
    index_file.write_text(json.dumps({"stamp": stamp, "pages": [asdict(p) for p in pages]}, indent=1))
    return pages


def has_student_tags(pages: list[PageInfo]) -> bool:
    return any(p.tags for p in pages if p.kind == "content")


def save_auto_tags(out_dir: Path, tags: dict[int, list[str]]) -> None:
    index_file = out_dir / "pages.json"
    data = json.loads(index_file.read_text())
    for p in data["pages"]:
        if p["kind"] == "content":
            p["auto_tags"] = tags.get(p["number"], [])
    index_file.write_text(json.dumps(data, indent=1))


def page_tags(pages: list[PageInfo]) -> dict[int, list[str]]:
    """Student tags per content page, filling in pages that carry no note.

    Gradescope's export does not always print the "Question assigned to the following page" note:
    in some exports only the first page of a question's pages has it. A content page without a note
    therefore continues the most recent page that had one.
    """
    out: dict[int, list[str]] = {}
    last: list[str] | None = None
    for p in pages:
        if p.kind != "content":
            continue
        if p.tags is not None:
            last = p.tags
        if last is not None:
            out[p.number] = last
    return out


def select_pages(pages: list[PageInfo], question_id: str, routing: str = "assigned") -> tuple[list[PageInfo], str]:
    """Pages to show for one question, and the scope used ("assigned", "auto-tagged" or "all")."""
    content = [p for p in pages if p.kind == "content"]
    if routing == "assigned":
        tags = page_tags(pages)
        tagged = [p for p in content if any(tag_matches(t, question_id) for t in tags.get(p.number, []))]
        if tagged:
            return tagged, "assigned"
        if not has_student_tags(pages):
            auto = [p for p in content if p.auto_tags and any(tag_matches(t, question_id) for t in p.auto_tags)]
            if auto:
                return auto, "auto-tagged"
    return content, "all"


def estimate_image_tokens(p: PageInfo) -> int:
    return int(p.width * p.height / 750) + 1
