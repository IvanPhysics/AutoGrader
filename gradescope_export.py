"""Readers for the files Gradescope lets instructors download.

* "Download Grades" CSV  -> roster, sections, lateness, question titles and point values
* "Export Submissions"   -> PDFs + ``submission_metadata.yml``
* "Export Evaluations"   -> one CSV per question: question-submission IDs, rubric items, TA grades
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from autograder.config import QuestionSpec

QUESTION_HEADER_RE = re.compile(r"^(?P<id>\d+(?:\.\d+)*[a-z]?):\s*(?P<title>.*?)\s*\((?P<pts>\d+(?:\.\d+)?)\s*pts?\)\s*$")


@dataclass
class Student:
    name: str
    email: str = ""
    sid: str = ""

    @property
    def key(self) -> str:
        return (self.email or self.name).strip().lower()


@dataclass
class ScoreRow:
    name: str
    sid: str
    email: str
    sections: list[str]
    status: str
    submission_id: str
    submission_time: str
    lateness_seconds: float
    total_score: float | None
    question_scores: dict[str, float | None] = field(default_factory=dict)


def _float(s: str | None) -> float | None:
    s = (s or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_lateness(s: str | None) -> float:
    """'28:07:09' -> seconds. Blank -> 0."""
    s = (s or "").strip()
    if not s:
        return 0.0
    parts = [float(p) for p in s.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, sec = parts[-3:]
    return h * 3600 + m * 60 + sec


def split_sections(s: str | None) -> list[str]:
    return [x.strip() for x in re.split(r"[;,]", s or "") if x.strip()]


def read_scores_csv(path: Path) -> tuple[list[QuestionSpec], list[ScoreRow]]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        headers = reader.fieldnames or []
        questions: list[QuestionSpec] = []
        qcols: dict[str, str] = {}
        for h in headers:
            m = QUESTION_HEADER_RE.match(h.strip())
            if m:
                questions.append(QuestionSpec(id=m["id"], title=m["title"], points=float(m["pts"])))
                qcols[m["id"]] = h
        rows = []
        for r in reader:
            if not (r.get("Name") or r.get("Email")):
                continue
            rows.append(
                ScoreRow(
                    name=(r.get("Name") or "").strip(),
                    sid=(r.get("SID") or "").strip(),
                    email=(r.get("Email") or "").strip(),
                    sections=split_sections(r.get("Sections")),
                    status=(r.get("Status") or "").strip(),
                    submission_id=(r.get("Submission ID") or "").strip(),
                    submission_time=(r.get("Submission Time") or "").strip(),
                    lateness_seconds=parse_lateness(r.get("Lateness (H:M:S)")),
                    total_score=_float(r.get("Total Score")),
                    question_scores={qid: _float(r.get(col)) for qid, col in qcols.items()},
                )
            )
    return questions, rows


@dataclass
class SubmissionMeta:
    submission_id: str
    pdf_name: str
    students: list[Student]
    created_at: str = ""


def read_submission_metadata(path: Path) -> dict[str, SubmissionMeta]:
    """Parse ``submission_metadata.yml`` (Ruby-symbol keys such as ``:submitters:``)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    def get(d: dict, key: str):
        for k in (key, f":{key}", key.lstrip(":")):
            if k in d:
                return d[k]
        return None

    out: dict[str, SubmissionMeta] = {}
    for pdf_name, info in data.items():
        info = info or {}
        students = [
            Student(
                name=str(get(s, "name") or "").strip(),
                email=str(get(s, "email") or "").strip(),
                sid=str(get(s, "sid") or "").strip(),
            )
            for s in (get(info, "submitters") or [])
        ]
        sub_id = Path(str(pdf_name)).stem
        out[sub_id] = SubmissionMeta(
            submission_id=sub_id,
            pdf_name=str(pdf_name),
            students=students,
            created_at=str(get(info, "created_at") or ""),
        )
    return out


# --------------------------------------------------------------------------- evaluations export


@dataclass
class EvalRubricItem:
    number: str  # e.g. "5.2"
    description: str
    weight: float


@dataclass
class EvalRow:
    assignment_submission_id: str
    question_submission_id: str
    name: str
    email: str
    score: float | None
    applied: list[str]  # rubric item numbers that were applied
    adjustment: float | None
    comments: str


@dataclass
class QuestionEvaluations:
    question_id: str
    title: str
    max_points: float | None
    scoring: str  # "negative" | "positive"
    items: list[EvalRubricItem]
    rows: dict[str, EvalRow]  # keyed by assignment submission id


_FIXED_BEFORE = "Submission Time"
_FIXED_AFTER = ("Adjustment", "Comments", "Grader", "Tags")


def read_evaluation_csv(path: Path) -> QuestionEvaluations:
    m = re.match(r"^(?P<id>\d+(?:\.\d+)*[a-z]?)_(?P<title>.*)$", path.stem)
    qid = m["id"] if m else path.stem
    title = (m["title"] if m else path.stem).replace("_", " ")

    with open(path, newline="", encoding="utf-8-sig") as f:
        all_rows = list(csv.reader(f))
    header = all_rows[0]
    start = header.index(_FIXED_BEFORE) + 1
    end = header.index("Adjustment") if "Adjustment" in header else len(header)
    item_names = header[start:end]

    data_rows, point_values, numbers, scoring = [], [], [], "negative"
    for row in all_rows[1:]:
        if not row or not any(c.strip() for c in row):
            continue
        tag = row[0].strip()
        if tag == "Point Values":
            point_values = row
        elif tag == "Rubric Numbers":
            numbers = row
        elif tag == "Scoring Method":
            scoring = (row[1] if len(row) > 1 else "negative").strip().lower() or "negative"
        else:
            data_rows.append(row)

    # Footer rows are not column-aligned: index 4 holds the question's max points and the item
    # values/numbers follow from index 5 in the same order as the item columns.
    max_points = _float(point_values[4]) if len(point_values) > 4 else None
    items = []
    for i, name in enumerate(item_names):
        weight = _float(point_values[5 + i]) if len(point_values) > 5 + i else 0.0
        number = numbers[5 + i].strip() if len(numbers) > 5 + i and numbers[5 + i].strip() else f"{qid}.{i + 1}"
        items.append(EvalRubricItem(number=number, description=name.strip(), weight=weight or 0.0))

    idx = {h: i for i, h in enumerate(header)}
    rows: dict[str, EvalRow] = {}
    for row in data_rows:
        row = row + [""] * (len(header) - len(row))
        applied = [items[i].number for i in range(len(items)) if row[start + i].strip().lower() == "true"]
        asid = row[idx["Assignment Submission ID"]].strip()
        rows[asid] = EvalRow(
            assignment_submission_id=asid,
            question_submission_id=row[idx["Question Submission ID"]].strip(),
            name=row[idx["Name"]].strip(),
            email=row[idx["Email"]].strip(),
            score=_float(row[idx["Score"]]),
            applied=applied,
            adjustment=_float(row[idx["Adjustment"]]) if "Adjustment" in idx else None,
            comments=row[idx["Comments"]].strip() if "Comments" in idx else "",
        )
    return QuestionEvaluations(qid, title, max_points, scoring, items, rows)


def read_evaluations_dir(path: Path) -> dict[str, QuestionEvaluations]:
    out = {}
    for f in sorted(path.glob("*.csv")):
        try:
            q = read_evaluation_csv(f)
        except (ValueError, IndexError, KeyError):
            continue  # not an evaluation CSV
        out[q.question_id] = q
    return out
