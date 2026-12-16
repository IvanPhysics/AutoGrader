"""Exam mode: grade scanned exams and write the scores to a CSV. Nothing goes to Gradescope.

An exam project needs only two inputs: the exam itself (``inputs/problems/``) and the students'
answers (``exam.answers`` in autograder.yaml), either

* a folder (or a .zip) with one PDF per student (sub-folders are searched too; a Gradescope
  "Export Submissions" folder works as well), or
* one PDF with every student's exam scanned back to back, plus ``exam.pages_per_exam``.

A solution, a rubric and a class list (``inputs/students/``: a CSV with name, UID and section) are
optional. Whatever is missing is made, as in homework mode:

* the problems and their points are read from the exam (``questions`` in autograder.yaml);
* the solution and the rubric are written by the AI (:func:`autograder.materials.prepare`);
* ``materials/students.csv`` says whose exam each file is: the AI reads the name, UID and section
  on each exam's cover page, and they are matched against the class list when there is one. The
  class list itself is never sent to the AI. Edit students.csv like the other materials.

Grading and review are the homework code paths. The result is ``results/exam_scores.csv``:
Name, Section, UID, one column per problem and the total (:func:`autograder.report.write_exam_csv`).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import shutil
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from autograder import prompts
from autograder.config import Project, QuestionSpec
from autograder.gradescope_export import ScoreRow, Student, read_submission_metadata, split_sections
from autograder.llm import LLMBase, LLMError, image_block
from autograder.points import DEFAULT_POINTS
from autograder.rubric import Rubric, RubricError, fmt_pts

STUDENT_COLUMNS = ["Exam", "Name", "UID", "Section", "Email", "Source", "Note"]
NOT_READ = "not read"  # Source of a row whose exam could not be read; the next run tries again
ID_PAGES = 2  # pages read to find the student's name (the cover page, and the next in case)
CLASS_LIST_EXT = {".csv", ".tsv", ".txt"}


class ExamError(ValueError):
    pass


# =========================================================================== the exam files


@dataclass
class ExamFile:
    exam_id: str  # a stable id made of [A-Za-z0-9_-] (used in file names and URLs)
    path: Path
    source: str  # what the instructor knows it by: the file name, or "<file> pages 5–8"
    pages: int | None = None  # pages in a part of a combined PDF


def anon_label(exam_id: str) -> str:
    """How an exam is named to the AI. Exam ids come from file names, which often hold the student's
    name (Smith_Jane.pdf), so the AI gets a stable token instead: "exam 3f2a9c1d"."""
    return "exam " + hashlib.sha256(exam_id.encode("utf-8")).hexdigest()[:8]


def safe_id(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:80] or "exam"


def answers_path(project: Project) -> Path | None:
    return project.resolve(project.config.exam.answers)


def from_gradescope(project: Project) -> bool:
    """The answers are a Gradescope "Export Submissions" folder (names come from its metadata)."""
    src = answers_path(project)
    return bool(src and src.is_dir() and (src / "submission_metadata.yml").is_file())


def drops_cover(project: Project) -> bool:
    """Drop leading pages that look like Gradescope's grade summary? Homework: yes. Exams: only when
    they come from Gradescope; a scanned exam's first page is its cover, with the student's name."""
    return not project.is_exam or from_gradescope(project)


def list_exams(project: Project) -> list[ExamFile]:
    src = answers_path(project)
    if not project.config.exam.answers:
        raise ExamError("No student answers yet: choose the folder (or PDF) with the scanned exams in Settings.")
    if not src or not src.exists():
        raise FileNotFoundError(f"Student answers not found: {src} (choose them in Settings)")
    if src.is_file():
        if src.suffix.lower() != ".pdf":
            raise ExamError(f"{src.name}: the student answers must be PDFs (or a folder of PDFs).")
        n = project.config.exam.pages_per_exam
        if n and n > 0:
            return split_pdf(project, src, int(n))
        return [ExamFile(safe_id(src.stem), src, src.name)]
    pdfs = sorted(
        (p for p in src.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf"
         and not any(part.startswith(".") or part == "__MACOSX" for part in p.relative_to(src).parts)),
        key=lambda p: str(p.relative_to(src)).lower(),
    )
    out, seen = [], set()
    for p in pdfs:
        base = safe_id(p.stem)
        eid, k = base, 2
        while eid in seen:
            eid, k = f"{base}_{k}", k + 1
        seen.add(eid)
        out.append(ExamFile(eid, p, str(p.relative_to(src))))
    return out


def split_pdf(project: Project, src: Path, per_exam: int) -> list[ExamFile]:
    """Cut one PDF of every exam scanned back to back into one PDF per student (cached)."""
    import pymupdf

    out_dir = project.state_dir / "exam_split"
    index = out_dir / "index.json"
    st = src.stat()
    stamp = {"src": str(src), "size": st.st_size, "mtime": int(st.st_mtime), "pages_per_exam": per_exam}
    if index.is_file():
        try:
            data = json.loads(index.read_text())
            if data.get("stamp") == stamp and all((out_dir / e["file"]).is_file() for e in data["exams"]):
                return [ExamFile(e["id"], out_dir / e["file"], e["source"], e["pages"]) for e in data["exams"]]
        except (ValueError, KeyError):
            pass
    doc = pymupdf.open(src)
    try:
        total = doc.page_count
        if total == 0:
            raise ExamError(f"{src.name} has no pages.")
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True)
        count = -(-total // per_exam)
        width = max(3, len(str(count)))
        base = safe_id(src.stem)
        entries = []
        for k, start in enumerate(range(0, total, per_exam), 1):
            end = min(start + per_exam, total)
            part = pymupdf.open()
            part.insert_pdf(doc, from_page=start, to_page=end - 1)
            eid = f"{base}_{k:0{width}d}"
            part.save(out_dir / f"{eid}.pdf")
            part.close()
            pages = f"page {start + 1}" if end - start == 1 else f"pages {start + 1}–{end}"
            entries.append({"id": eid, "file": f"{eid}.pdf", "source": f"{src.name} {pages}", "pages": end - start})
    finally:
        doc.close()
    index.write_text(json.dumps({"stamp": stamp, "exams": entries}, indent=1))
    return [ExamFile(e["id"], out_dir / e["file"], e["source"], e["pages"]) for e in entries]


# =========================================================================== the class list


@dataclass
class ClassStudent:
    name: str
    uid: str = ""
    section: str = ""
    email: str = ""


# Header names, most specific first. Canvas exports have both "ID" (Canvas's own) and "SIS User ID".
_NAME = ("name", "student name", "student", "full name", "fullname", "student_name")
_FIRST = ("first name", "firstname", "first", "given name", "preferred name")
_LAST = ("last name", "lastname", "last", "family name", "surname")
_UID = ("uid", "sid", "student id", "student_id", "studentid", "sis user id", "uin", "university id",
        "student number", "id number", "pid", "id")
_SECTION = ("section", "sections", "discussion section", "discussion", "lab section", "lab", "class section")
_EMAIL = ("email", "e-mail", "email address", "sis login id")


def _pick(norm: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        if k in norm:
            return norm[k]
    return ""


def class_list_files(project: Project) -> list[Path]:
    folder = project.resolve(project.config.inputs.students)
    if not folder or not folder.exists():
        return []
    files = [folder] if folder.is_file() else sorted(p for p in folder.iterdir() if p.is_file())
    return [p for p in files if p.suffix.lower() in CLASS_LIST_EXT and not p.name.startswith(".")]


def read_class_list(project: Project) -> list[ClassStudent]:
    """Every student in the class list file(s) in inputs/students (empty when there is none)."""
    out: list[ClassStudent] = []
    for f in class_list_files(project):
        text = f.read_text(encoding="utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;")
        except csv.Error:
            dialect = csv.excel_tab if f.suffix.lower() == ".tsv" else csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        headers = {(h or "").strip().lower() for h in reader.fieldnames or []}
        if not headers & set(_NAME + _FIRST + _LAST + _UID):
            raise ExamError(f"{f.name}: no name or UID column found. The class list needs a header row with "
                            "columns such as Name, UID and Section.")
        for row in reader:
            norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if k}
            name = _pick(norm, _NAME)
            first, last = _pick(norm, _FIRST), _pick(norm, _LAST)
            if not name and (first or last):
                name = f"{first} {last}".strip()
            uid = _pick(norm, _UID)
            if not (name or uid) or name.lower() in ("points possible", "test student", "student, test"):
                continue
            out.append(ClassStudent(name=name, uid=uid, section=_pick(norm, _SECTION), email=_pick(norm, _EMAIL)))
    return out


# =========================================================================== matching


def norm_uid(s: str | None) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", s or "").upper()


def name_tokens(s: str | None) -> list[str]:
    """'Smith, Jane A.' and 'Jane A Smith' -> ['jane', 'a', 'smith'] (accents dropped)."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    if s.count(",") == 1:
        last, first = s.split(",")
        s = f"{first} {last}"
    return re.findall(r"[a-z]+", s)


def _name_key(s: str | None) -> str:
    return " ".join(sorted(name_tokens(s)))


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, _name_key(a), _name_key(b)).ratio() if a and b else 0.0


def match_student(name: str, uid: str, roster: list[ClassStudent]) -> tuple[ClassStudent | None, str]:
    """The class-list student an exam belongs to, and how it was matched ("" when not matched):
    "UID", "name", "name (approximate)" or "UID (one character differs)"."""
    u = norm_uid(uid)
    if u:
        hits = [c for c in roster if norm_uid(c.uid) == u]
        if len(hits) == 1:
            return hits[0], "UID"
    toks = set(name_tokens(name))
    if toks:
        exact = [c for c in roster if set(name_tokens(c.name)) == toks]
        if len(exact) == 1:
            return exact[0], "name"
        if len(toks) >= 2:  # a middle name written on one side only
            part = [c for c in roster if len(set(name_tokens(c.name))) >= 2
                    and (toks <= set(name_tokens(c.name)) or set(name_tokens(c.name)) <= toks)]
            if len(part) == 1:
                return part[0], "name"
        scored = sorted(((_similar(name, c.name), i) for i, c in enumerate(roster)), reverse=True)
        if scored and scored[0][0] >= 0.85 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.08):
            return roster[scored[0][1]], "name (approximate)"
    if len(u) >= 5:  # one misread digit
        near = [c for c in roster if len(norm_uid(c.uid)) == len(u)
                and sum(a != b for a, b in zip(norm_uid(c.uid), u)) == 1]
        if len(near) == 1 and (not toks or _similar(name, near[0].name) >= 0.6):
            return near[0], "UID (one character differs)"
    return None, ""


def match_file_name(file_name: str, roster: list[ClassStudent]) -> ClassStudent | None:
    """A class-list student whose UID, or whole name, is in the exam's file name (one only)."""
    stem = Path(file_name).stem
    digits = set(re.findall(r"[0-9A-Za-z]{4,}", stem.upper()))
    words = set(name_tokens(re.sub(r"[_\-.]+", " ", stem)))
    hits = []
    for c in roster:
        u = norm_uid(c.uid)
        toks = set(name_tokens(c.name))
        if (len(u) >= 4 and u in digits) or (len(toks) >= 2 and toks <= words):
            hits.append(c)
    return hits[0] if len(hits) == 1 else None


# =========================================================================== students.csv


def read_students_file(project: Project) -> dict[str, dict]:
    """materials/students.csv as {exam id: row} ({} when it does not exist)."""
    path = project.material("students")
    if not path.is_file():
        return {}
    out: dict[str, dict] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if k}
            eid = norm.get("exam", "")
            if eid:
                out[eid] = {c: norm.get(c.lower(), "") for c in STUDENT_COLUMNS}
    return out


def students_csv_error(text: str) -> str | None:
    """Why the text cannot be used as students.csv, or None."""
    try:
        reader = csv.DictReader(io.StringIO(text))
        headers = {(h or "").strip().lower() for h in reader.fieldnames or []}
        if "exam" not in headers:
            return "the first line must be the header, with an Exam column (Exam,Name,UID,Section,Email,Source,Note)"
        list(reader)
    except csv.Error as e:
        return f"not a readable CSV: {e}"
    return None


def write_students_file(project: Project, rows: list[dict]) -> None:
    path = project.material("students")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=STUDENT_COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in STUDENT_COLUMNS})
    tmp.replace(path)


def identify(project: Project, llm: LLMBase, exam: ExamFile) -> dict:
    """The name, UID and section written on the exam's first pages (one AI request)."""
    from autograder.materials import course_desc
    from autograder.pdf import analyze_and_render

    g = project.config.grading
    pages = analyze_and_render(exam.path, project.pages_dir / exam.exam_id, g.max_image_px, g.jpeg_quality,
                               drop_cover=drops_cover(project))
    content = [p for p in pages if p.kind == "content" and p.image][:ID_PAGES]
    if not content:
        raise LLMError("the PDF has no readable pages")
    blocks: list[dict] = []
    for p in content:
        blocks += [{"type": "text", "text": f"[Page {p.number}]"}, image_block(p.image)]
    blocks.append({"type": "text", "text": "Read the student's name, UID and section."})
    data, _ = llm.json(prompts.IDENTIFY_STUDENT.format(course_desc=course_desc(project)), blocks,
                       prompts.IDENTIFY_SCHEMA, max_tokens=8000, effort="low", tag=f"identify_{exam.exam_id}")
    return data


def _row(**values) -> dict:
    return {c: "" for c in STUDENT_COLUMNS} | {k: v for k, v in values.items() if v is not None}


def _row_from_read(exam: ExamFile, data: dict, roster: list[ClassStudent], threshold: float) -> dict:
    name = " ".join(str(data.get("name") or "").split())
    uid = norm_uid(str(data.get("uid") or ""))
    section = str(data.get("section") or "").strip()
    conf = float(data.get("confidence") or 0.0)
    notes = [str(data.get("note") or "").strip()]
    row = _row(Exam=exam.exam_id, Name=name, UID=uid, Section=section, Source="read from the exam")
    if roster:
        c, how = match_student(name, uid, roster)
        if c:
            row.update(Name=c.name or name, UID=c.uid or uid, Section=c.section or section, Email=c.email,
                       Source=f"read from the exam, matched to the class list by {how.split(' (')[0]}")
            if how != "UID" and how != "name":
                notes.append(f"matched by {how}: exam reads “{name or '?'}”, UID “{uid or '?'}”")
            elif how == "UID" and name and _similar(name, c.name) < 0.5:
                notes.append(f"UID matches, but the name on the exam reads “{name}”")
        else:
            notes.append("not on the class list" if (name or uid) else "no name or UID found on the exam")
    elif not (name or uid):
        notes.append("no name or UID found on the exam")
    if (name or uid) and conf < threshold:
        notes.append(f"hard to read (confidence {conf:.2f})")
    row["Note"] = "; ".join(dict.fromkeys(n for n in notes if n))
    return row


def _mark_duplicates(rows: list[dict]) -> None:
    def key(r):
        return ("uid", norm_uid(r["UID"])) if norm_uid(r["UID"]) else ("name", _name_key(r["Name"])) if r["Name"] else None

    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        k = key(r)
        if k:
            groups.setdefault(k, []).append(r)
    for group in groups.values():
        if len(group) > 1:
            for r in group:
                others = ", ".join(o["Exam"] for o in group if o is not r)
                note = f"same student as exam {others}"
                if note not in r.get("Note", ""):
                    r["Note"] = "; ".join(x for x in (r.get("Note", ""), note) if x)


def prepare_students(project: Project, llm: LLMBase | None, *, force: bool = False, log=print, cancel=None) -> str | None:
    """Create or bring up to date materials/students.csv. Rows already there are kept (so your edits
    stay), except those whose exam could not be read before, which are tried again; exams not in the
    file yet are added; rows of exams that are gone are dropped. ``force``: read every exam again.
    Returns what was done, or None when the file was already complete."""
    exams = list_exams(project)
    if not exams:
        raise ExamError(f"No PDF found in {answers_path(project)}.")
    roster = read_class_list(project)
    existing = {} if force else read_students_file(project)
    rows: dict[str, dict] = {}
    todo: list[ExamFile] = []
    meta = {}
    if from_gradescope(project):
        meta = read_submission_metadata(answers_path(project) / "submission_metadata.yml")
    by_file = 0
    for ex in exams:
        old = existing.get(ex.exam_id)
        if old and old.get("Source") != NOT_READ:
            rows[ex.exam_id] = old
            continue
        m = meta.get(ex.path.stem)
        if m and m.students:
            st = m.students[0]
            c, how = match_student(st.name, st.sid, roster) if roster else (None, "")
            if c is None and roster and st.email:
                c = next((x for x in roster if x.email and x.email.lower() == st.email.lower()), None)
            rows[ex.exam_id] = _row(Exam=ex.exam_id, Name=st.name, UID=st.sid or (c.uid if c else ""),
                                    Section=c.section if c else "", Email=st.email, Source="Gradescope",
                                    Note="" if c or not roster else "not on the class list")
            continue
        c = match_file_name(ex.source, roster) if roster else None
        if c:
            rows[ex.exam_id] = _row(Exam=ex.exam_id, Name=c.name, UID=c.uid, Section=c.section, Email=c.email,
                                    Source="file name matched to the class list")
            by_file += 1
            continue
        todo.append(ex)

    failed = 0
    if todo:
        if llm is None:
            raise RuntimeError("Reading the students' names needs an AI model: add an API key in Settings "
                               "(or set its environment variable).")
        workers = max(1, min(project.config.grading.workers, len(todo)))
        log(f"Reading the name, UID and section on {len(todo)} exam(s) ({workers} at once) …")
        threshold = project.config.grading.review_confidence_threshold

        def one(ex: ExamFile):
            if cancel is not None and cancel.is_set():
                return None
            return identify(project, llm, ex)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(one, ex): ex for ex in todo}
            for fut in as_completed(futures):
                ex = futures[fut]
                try:
                    data = fut.result()
                except Exception as e:  # keep the others; this one is tried again next time
                    failed += 1
                    rows[ex.exam_id] = _row(Exam=ex.exam_id, Source=NOT_READ, Note=f"could not read: {e}")
                    log(f"  {ex.source}: could not read ({e})")
                    continue
                if data is None:
                    failed += 1
                    rows[ex.exam_id] = _row(Exam=ex.exam_id, Source=NOT_READ, Note="stopped before reading")
                    continue
                rows[ex.exam_id] = _row_from_read(ex, data, roster, threshold)
                r = rows[ex.exam_id]
                log(f"  {ex.source}: {r['Name'] or '(no name)'}"
                    + (f", UID {r['UID']}" if r["UID"] else "") + (f", section {r['Section']}" if r["Section"] else "")
                    + (f"  [{r['Note']}]" if r["Note"] else ""))

    ordered = [rows[ex.exam_id] for ex in exams]
    for r in ordered:  # duplicate notes are recomputed each time
        r["Note"] = "; ".join(n for n in (r.get("Note") or "").split("; ") if n and not n.startswith("same student as exam"))
    _mark_duplicates(ordered)
    changed = force or not project.material("students").exists() or set(existing) != {e.exam_id for e in exams} \
        or bool(todo) or any(existing.get(r["Exam"], {}).get("Note") != r.get("Note") for r in ordered)
    if not changed:
        return None
    write_students_file(project, ordered)
    new = len(todo) - failed
    bits = []
    if new:
        bits.append(f"{new} exam(s) read by AI")
    if by_file:
        bits.append(f"{by_file} matched by file name")
    if meta:
        bits.append("names from Gradescope")
    if failed:
        bits.append(f"{failed} could not be read (run again to retry, or fill them in)")
    look = sum(1 for r in ordered if r.get("Note"))
    if look:
        bits.append(f"{look} to check (see the Note column)")
    return ("; ".join(bits) or "updated") + (" — matched to your class list" if roster else "")


# =========================================================================== problems and points


def _clean_qid(raw: str, n: int) -> str:
    s = re.sub(r"^(problem|question|prob|q)\s*\.?\s*", "", str(raw).strip(), flags=re.I)
    s = re.sub(r"[^\w.]", "", s).strip(".")
    return s or str(n)


def outline_from_markdown(problems_md: str, default_points: float) -> list[QuestionSpec]:
    """'## Problem 2: Title (15 points)' headings, without the AI (when problems.md is your own)."""
    out = []
    for m in re.finditer(r"^#{1,3}\s*(?:Problem|Question|Q)\s*([\w.]+)\s*[:.)\-–—]?\s*(.*)$", problems_md, re.M | re.I):
        qid, title = m.group(1).strip("."), m.group(2).strip()
        pm = re.search(r"\(?\[?\s*(\d+(?:\.\d+)?)\s*(?:pts?|points?)\s*\]?\)?", title, re.I)
        pts = float(pm.group(1)) if pm and float(pm.group(1)) > 0 else None
        title = (title[: pm.start()] + title[pm.end():]).strip(" -–—:") if pm else title
        if qid and qid not in {q.id for q in out}:
            out.append(QuestionSpec(id=qid, title=title or f"Problem {qid}", points=pts or default_points,
                                    points_from="problems" if pts else "default"))
    return out


def ensure_outline(project: Project, llm: LLMBase | None, *, log=print) -> str | None:
    """Fill ``questions`` in autograder.yaml from the exam when it is empty. Returns how, or None."""
    from autograder.materials import _single_markdown, course_desc, input_files

    cfg = project.config
    if cfg.questions:
        return None
    default = float(cfg.exam.default_points or DEFAULT_POINTS)
    qs: list[QuestionSpec] = []
    how = ""
    rubric_files = [project.material("rubric")] if project.material("rubric").exists() else []
    md = _single_markdown(input_files(project.resolve(cfg.inputs.rubric)))
    rubric_files += [md] if md else []
    for f in rubric_files:  # a rubric in AutoGrader's format has the problems and points already
        try:
            rub = Rubric.load(f)
        except (RubricError, OSError):
            continue
        qs = [QuestionSpec(id=q.id, title=q.title, points=q.points, points_from="rubric") for q in rub.questions]
        how = f"from {f.name}"
        break
    problems_md = project.material("problems").read_text(encoding="utf-8") if project.material("problems").exists() else ""
    if not qs and llm is not None and problems_md.strip():
        log("Finding the problems and their points in the exam …")
        data, _ = llm.json("You read exams carefully.",
                           [{"type": "text", "text": prompts.EXAM_OUTLINE.format(course_desc=course_desc(project), problems=problems_md)}],
                           prompts.EXAM_OUTLINE_SCHEMA, max_tokens=16000, effort="low", tag="prepare_outline")
        seen: set[str] = set()
        for n, q in enumerate(data.get("questions", []), 1):
            qid = _clean_qid(q.get("id", ""), n)
            if qid in seen:
                continue
            seen.add(qid)
            pts = float(q.get("points") or 0)
            qs.append(QuestionSpec(id=qid, title=str(q.get("title") or f"Problem {qid}").strip(), points=pts if pts > 0 else default,
                                   points_from="problems" if pts > 0 else "default"))
        how = "read from the exam by AI"
    if not qs and problems_md.strip():
        qs = outline_from_markdown(problems_md, default)
        how = "from the headings in problems.md"
    if not qs:
        raise ExamError("Could not find the exam's problems. Add them under Settings → Questions "
                        "(or `questions:` in autograder.yaml), then create the materials again.")
    if cfg.exam.default_points:  # you chose the points for problems that print none
        for q in qs:
            if q.points_from == "default":
                q.points_from = "you"
    cfg.questions = qs
    project.save_questions()
    unset = [q.id for q in qs if q.points_from == "default"]
    if unset:
        shown = ", ".join(f"Q{q.id} {fmt_pts(q.points)} pts" for q in qs if q.points_from != "default")
        log(f"Problems: {len(qs)}. Points shown on the exam: {shown or 'none'}. Not shown: {', '.join('Q' + i for i in unset)}.")
        return f"{len(qs)} problem(s), {how}; points not shown for {', '.join('Q' + i for i in unset)}"
    log(f"Problems: {', '.join(f'Q{q.id} {fmt_pts(q.points)}' for q in qs)} = {fmt_pts(sum(q.points for q in qs))} pts.")
    return f"{len(qs)} problem(s), {fmt_pts(sum(q.points for q in qs))} pts, {how}"


# =========================================================================== roster


def build_exam_roster(project: Project):
    """One Submission per exam file (with the student from materials/students.csv), and the class-list
    students that have no exam (as ScoreRow, like the homework roster's "no submission")."""
    from autograder.roster import Submission

    exams = list_exams(project)
    listed = read_students_file(project)
    subs = []
    for ex in exams:
        r = listed.get(ex.exam_id) or {}
        students = [Student(r["Name"], r.get("Email", ""), r.get("UID", ""))] if r.get("Name") or r.get("UID") else []
        subs.append(Submission(submission_id=ex.exam_id, pdf_path=ex.path, students=students,
                               sections=split_sections(r.get("Section")), kind="exam", source=ex.source))
    subs.sort(key=lambda s: (s.students[0].name.lower() if s.students and s.students[0].name else "~", s.submission_id))
    missing = []
    roster = read_class_list(project)
    if roster and listed:
        have_uid = {norm_uid(r["UID"]) for r in listed.values() if r.get("UID")}
        have_name = {_name_key(r["Name"]) for r in listed.values() if r.get("Name")}
        for c in roster:
            if (c.uid and norm_uid(c.uid) in have_uid) or (c.name and _name_key(c.name) in have_name):
                continue
            missing.append(ScoreRow(name=c.name, sid=c.uid, email=c.email, sections=split_sections(c.section),
                                    status="Missing", submission_id="", submission_time="", lateness_seconds=0.0,
                                    total_score=None))
    return subs, missing


def exam_checks(project: Project) -> tuple[list[str], list[str]]:
    """(errors, warnings) about the answers, the class list and students.csv."""
    errors, warnings = [], []
    try:
        exams = list_exams(project)
    except (ExamError, FileNotFoundError, RuntimeError) as e:
        return [str(e)], []
    except Exception as e:  # a damaged PDF
        return [f"Cannot read the student answers: {e}"], []
    if not exams:
        return [f"No PDF found in the student answers ({answers_path(project)})."], []
    n = project.config.exam.pages_per_exam
    if n and exams[-1].pages is not None and exams[-1].pages < n:
        warnings.append(f"The last exam ({exams[-1].source}) has only {exams[-1].pages} of {n} pages: "
                        "check “pages per exam” in Settings.")
    try:
        roster = read_class_list(project)
    except ExamError as e:
        warnings.append(str(e))
        roster = []
    listed = read_students_file(project)
    if not project.material("students").exists():
        return errors, warnings  # "missing" is reported with the other materials
    unlisted = [e.exam_id for e in exams if e.exam_id not in listed]
    if unlisted:
        errors.append(f"materials/students.csv does not list {len(unlisted)} exam(s) yet ({', '.join(unlisted[:5])}"
                      f"{' …' if len(unlisted) > 5 else ''}): create the materials again to read their names")
    rows = [listed[e.exam_id] for e in exams if e.exam_id in listed]
    unread = [r["Exam"] for r in rows if r.get("Source") == NOT_READ]
    if unread:
        warnings.append(f"{len(unread)} exam(s) could not be read ({', '.join(unread[:5])}): create the materials "
                        "again to retry, or type the names into students.csv")
    anon = [r["Exam"] for r in rows if not (r.get("Name") or r.get("UID")) and r.get("Source") != NOT_READ]
    if anon:
        warnings.append(f"No name or UID for exam(s) {', '.join(anon[:8])}: fill them in students.csv")
    flagged = [r["Exam"] for r in rows if r.get("Note")]
    if flagged:
        warnings.append(f"{len(flagged)} row(s) of students.csv have a note to check (clear the note once checked)")
    if roster:
        have_uid = {norm_uid(r["UID"]) for r in rows if r.get("UID")}
        have_name = {_name_key(r["Name"]) for r in rows if r.get("Name")}
        absent = [c.name or c.uid for c in roster
                  if not ((c.uid and norm_uid(c.uid) in have_uid) or (c.name and _name_key(c.name) in have_name))]
        if absent:
            warnings.append(f"{len(absent)} student(s) on the class list have no exam: {', '.join(absent[:8])}"
                            f"{' …' if len(absent) > 8 else ''}")
    return errors, warnings
