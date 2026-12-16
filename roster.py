"""Join Gradescope's submission export with the grades CSV to get one record per submission,
including each student's section, and filter by section."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

from autograder.config import Project
from autograder.gradescope_export import (
    ScoreRow,
    Student,
    read_scores_csv,
    read_submission_metadata,
    split_sections,
)


@dataclass
class Submission:
    submission_id: str  # Gradescope assignment-submission id (= PDF file name)
    pdf_path: Path | None
    students: list[Student]
    sections: list[str] = field(default_factory=list)
    lateness_seconds: float = 0.0
    submission_time: str = ""
    status: str = ""
    # TA scores already on Gradescope (present when the assignment was graded before export).
    existing_scores: dict[str, float | None] = field(default_factory=dict)
    kind: str = "submission"  # "exam" in exam mode
    source: str = ""  # exam mode: the file (and pages) this exam came from

    @property
    def display_name(self) -> str:
        return ", ".join(s.name for s in self.students if s.name) or f"{self.kind} {self.submission_id}"

    @property
    def uids(self) -> list[str]:
        return [s.sid for s in self.students if s.sid]

    @property
    def emails(self) -> list[str]:
        return [s.email for s in self.students if s.email]

    @property
    def lateness_hours(self) -> float:
        return self.lateness_seconds / 3600.0


def read_sections_csv(path: Path) -> dict[str, list[str]]:
    """CSV with a column `email` (or `Email`) and a column `section` (or `Sections`)."""
    out: dict[str, list[str]] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            norm = {k.strip().lower(): (v or "") for k, v in row.items() if k}
            email = (norm.get("email") or "").strip().lower()
            sec = norm.get("section") or norm.get("sections") or ""
            if email:
                out[email] = split_sections(sec)
    return out


def build_roster(project: Project) -> tuple[list[Submission], list[ScoreRow]]:
    """Returns (submissions with a PDF, roster rows for students who did not submit). In exam mode:
    one submission per exam file, and the class-list students with no exam."""
    if project.is_exam:
        from autograder.exam import build_exam_roster

        return build_exam_roster(project)
    gs = project.config.gradescope
    scores_csv = project.resolve(gs.scores_csv)
    sub_dir = project.resolve(gs.submissions_dir)
    if not sub_dir or not sub_dir.exists():
        raise FileNotFoundError(f"submissions_dir not found: {gs.submissions_dir!r} (set it in autograder.yaml)")

    score_rows: list[ScoreRow] = []
    if scores_csv and scores_csv.exists():
        _, score_rows = read_scores_csv(scores_csv)
    by_sub = {r.submission_id: r for r in score_rows if r.submission_id}
    by_email = {r.email.lower(): r for r in score_rows if r.email}

    overrides = {}
    sec_csv = project.resolve(project.config.sections_csv)
    if sec_csv and sec_csv.exists():
        overrides = read_sections_csv(sec_csv)

    meta_file = sub_dir / "submission_metadata.yml"
    metas = read_submission_metadata(meta_file) if meta_file.exists() else {}
    if not metas:  # no metadata: fall back to PDFs named by submission id
        from autograder.gradescope_export import SubmissionMeta

        metas = {p.stem: SubmissionMeta(p.stem, p.name, []) for p in sorted(sub_dir.glob("*.pdf"))}

    submissions = []
    for sub_id, meta in metas.items():
        pdf = sub_dir / meta.pdf_name
        row = by_sub.get(sub_id)
        if row is None:
            for st in meta.students:
                row = by_email.get(st.email.lower())
                if row:
                    break
        # Sections: the override CSV wins; otherwise Gradescope's roster. For group submissions,
        # the union of the members' sections.
        sections: list[str] = []
        for st in meta.students:
            if overrides:
                sections += overrides.get(st.email.lower(), [])
            elif st.email.lower() in by_email:
                sections += by_email[st.email.lower()].sections
        if not sections and row and not overrides:
            sections = list(row.sections)
        submissions.append(
            Submission(
                submission_id=sub_id,
                pdf_path=pdf if pdf.exists() else None,
                students=meta.students or ([Student(row.name, row.email, row.sid)] if row else []),
                sections=sorted(set(sections)),
                lateness_seconds=row.lateness_seconds if row else 0.0,
                submission_time=row.submission_time if row else meta.created_at,
                status=row.status if row else "",
                existing_scores=dict(row.question_scores) if row else {},
            )
        )
    submissions.sort(key=lambda s: s.display_name.lower())
    submitted = {s.submission_id for s in submissions}
    missing = [r for r in score_rows if r.submission_id not in submitted and (r.status or "").lower() == "missing"]
    return submissions, missing


def filter_submissions(
    submissions: list[Submission],
    sections: list[str] | None = None,
    include_unassigned: bool = False,
    students: list[str] | None = None,
) -> list[Submission]:
    """Keep submissions in the given sections (case-insensitive). Students without a section are
    kept only with include_unassigned. `students` filters by email, name or submission id."""
    out = submissions
    if sections:
        wanted = {s.strip().lower() for s in sections}
        out = [
            s
            for s in out
            if any(sec.lower() in wanted for sec in s.sections) or (include_unassigned and not s.sections)
        ]
    if students:
        keys = {k.strip().lower() for k in students}
        out = [
            s
            for s in out
            if s.submission_id in keys
            or any(st.email.lower() in keys or st.name.lower() in keys for st in s.students)
        ]
    return out


def section_counts(submissions: list[Submission]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in submissions:
        for sec in s.sections or ["(none)"]:
            counts[sec] = counts.get(sec, 0) + 1
    return dict(sorted(counts.items()))
