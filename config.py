"""Project configuration (``autograder.yaml``) and the on-disk layout of a homework project.

A *project* is one folder per homework assignment::

    <project>/
      autograder.yaml          settings (this module)
      inputs/problems/         problem statement(s)              (always provided)
      inputs/solutions/        instructor solution, if any        (optional)
      inputs/rubric/           instructor rubric, if any          (optional)
      inputs/students/         class list (exam mode only)        (optional)
      materials/               problems.md, solution.md, rubric.md  -> reviewed by a human
                               (+ students.csv in exam mode: whose exam each file is)
      results/                 grades.json, grades.csv, report.html
      gradescope/              upload plans and journals
      .autograder/             approval record, rendered page images, API logs

``mode`` is ``homework`` (Gradescope in, Gradescope out) or ``exam`` (scanned exams in,
``results/exam_scores.csv`` out; see :mod:`autograder.exam`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from autograder.providers import default_model, provider_of_model

CONFIG_NAME = "autograder.yaml"

# How strictly the AI applies the rubric; the wording is prompts.HARSHNESS_RULES.
Harshness = Literal["harsh", "standard", "angelic"]


class QuestionSpec(BaseModel):
    id: str
    title: str
    points: float
    # Where the points come from. "default" = nobody decided them yet: ``points`` is only a
    # placeholder until you set them or One-Click Grading has the AI choose. None = a file from
    # before this was recorded (the points count as decided).
    points_from: Literal["gradescope", "problems", "rubric", "solution", "ai", "you", "default"] | None = None


class GradescopeConfig(BaseModel):
    base_url: str = "https://www.gradescope.com"
    course_id: int | None = None
    assignment_id: int | None = None
    # "Download Grades" CSV of the assignment (roster, sections, lateness, question point values).
    scores_csv: str | None = None
    # Unzipped "Export Submissions" folder (PDFs + submission_metadata.yml).
    submissions_dir: str | None = None
    # Unzipped "Export Evaluations" folder (one CSV per question). Optional; gives question-submission
    # IDs for uploading and the existing Gradescope rubric.
    evaluations_dir: str | None = None
    # Optional manual map from AutoGrader question id -> Gradescope question id.
    question_ids: dict[str, int] = Field(default_factory=dict)
    # Seconds to wait between write requests to Gradescope.
    request_delay: float = 0.5
    # Post the comment for each question (the AI's or yours, plus any late-penalty note) to the
    # student on Gradescope. Off: only rubric items and points are written; comments already on
    # Gradescope are left as they are.
    upload_comments: bool = True


class InputsConfig(BaseModel):
    problems: str = "inputs/problems"
    solutions: str = "inputs/solutions"
    rubric: str = "inputs/rubric"
    # Exam mode: the class list (CSV with name, UID, section; optional).
    students: str = "inputs/students"


class ExamConfig(BaseModel):
    """Exam mode only (``mode: exam``)."""

    # The students' answers: a folder with one PDF per student (sub-folders are searched too), or
    # one PDF with every student's exam scanned back to back (then set pages_per_exam).
    answers: str | None = None
    # For one combined PDF: how many pages each student's exam has. Empty: the PDF is one exam.
    pages_per_exam: int | None = None
    # Points for every problem whose points the exam does not print. Empty: you set them after the
    # materials are made, or One-Click Grading has the AI choose them.
    default_points: float | None = None


class RubricConfig(BaseModel):
    # negative = start from full credit and deduct (Gradescope's default); positive = earn credit per item.
    scoring: Literal["negative", "positive"] = "negative"


class GradingConfig(BaseModel):
    # Which AI does the work: anthropic (Claude), openai, gemini or muse (Meta).
    provider: Literal["anthropic", "openai", "gemini", "muse"] = "anthropic"
    # The model that grades. Empty = the provider's default model.
    model: str = "claude-opus-5-5"
    # The model that writes the materials (transcribes the problems, solves them, drafts the rubric).
    # Empty = the grading model. Must be from the same provider.
    prepare_model: str | None = None
    # Optional: a different API address for the provider (a proxy or a compatible gateway).
    base_url: str | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    prepare_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    # harsh = every flaw costs points and a correct answer needs the work that supports it;
    # standard = apply the rubric as written; angelic = only the final answers count: when they are
    # all correct the question gets full points, whatever the work looks like.
    harshness: Harshness = "angelic"
    workers: int = 4
    max_image_px: int = 1568
    jpeg_quality: int = 80
    # assigned = only the pages the student tagged for the question on Gradescope (falls back to all
    # pages when the student tagged none, or when the answer is not found on the tagged pages).
    page_routing: Literal["assigned", "all"] = "assigned"
    review_confidence_threshold: float = 0.75
    # Sections graded when `autograder grade` is run without --sections. Empty = every section.
    sections: list[str] = Field(default_factory=list)
    # Server-side refusal fallback (Claude API beta; Claude Fable, Opus and Sonnet only, Haiku has
    # none). Turn off if your organization cannot use it.
    use_fallbacks: bool = True
    # Human review of the materials is optional. Turn this on to lock grading until problems.md,
    # solution.md and rubric.md are approved (and unchanged since).
    require_approval: bool = False
    # Prepended to every comment posted to Gradescope, e.g. "[AI-assisted grading] ".
    comment_prefix: str = ""
    # One-Click Grading, for a question where the AI found no answer in the student's pages:
    # full = give it full score (saved as a grade by "One-Click"; change it on the Review tab),
    # hold = leave it for you to grade; it is not uploaded until you do.
    one_click_no_answer: Literal["full", "hold"] = "full"

    @model_validator(mode="before")
    @classmethod
    def _model_matches_provider(cls, data):
        """No model, or one left over from another provider: use the provider's default model.
        A file written before providers existed has no provider: infer it from the model."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if isinstance(data.get("harshness"), str):
            data["harshness"] = data["harshness"].strip().lower()  # "Angelic" typed by hand
        model = str(data.get("model") or "").strip()
        provider = data.get("provider")
        if not provider:
            provider = provider_of_model(model) or "anthropic"
            data["provider"] = provider
        owner = provider_of_model(model)
        if not model or (owner and owner != provider):
            data["model"] = default_model(provider)
        prep = str(data.get("prepare_model") or "").strip()
        prep_owner = provider_of_model(prep)
        if not prep or prep == data["model"] or (prep_owner and prep_owner != provider):
            data["prepare_model"] = None  # same as the grading model
        else:
            data["prepare_model"] = prep
        return data


class LateRule(BaseModel):
    after_hours: float = 0.0  # the rule applies when the submission is more than this many hours late
    penalty_fraction: float  # fraction of each question's points deducted
    comment: str = "Late reduction."


class LatePolicy(BaseModel):
    enabled: bool = False
    rules: list[LateRule] = Field(default_factory=list)


class ProjectConfig(BaseModel):
    # homework: grade a Gradescope assignment and upload the grades. exam: grade scanned exams and
    # write results/exam_scores.csv (nothing goes to Gradescope).
    mode: Literal["homework", "exam"] = "homework"
    course: str = ""
    assignment: str = ""
    level: Literal["undergraduate", "graduate"] = "graduate"
    # Optional CSV with columns `email,section` that overrides the sections from Gradescope.
    sections_csv: str | None = None
    questions: list[QuestionSpec] = Field(default_factory=list)
    gradescope: GradescopeConfig = Field(default_factory=GradescopeConfig)
    inputs: InputsConfig = Field(default_factory=InputsConfig)
    rubric: RubricConfig = Field(default_factory=RubricConfig)
    grading: GradingConfig = Field(default_factory=GradingConfig)
    late_policy: LatePolicy = Field(default_factory=LatePolicy)
    exam: ExamConfig = Field(default_factory=ExamConfig)


class Project:
    """A homework project folder plus its parsed configuration."""

    def __init__(self, root: Path, config: ProjectConfig):
        self.root = root.resolve()
        self.config = config

    # ----------------------------------------------------------------- loading / saving
    @classmethod
    def load(cls, path: str | Path = ".") -> "Project":
        path = Path(path)
        cfg_file = path if path.is_file() else path / CONFIG_NAME
        if not cfg_file.exists():
            raise FileNotFoundError(
                f"No {CONFIG_NAME} found at {cfg_file}. Run `autograder init` first or pass --project."
            )
        data = yaml.safe_load(cfg_file.read_text()) or {}
        return cls(cfg_file.parent, ProjectConfig.model_validate(data))

    def save(self) -> None:
        data = self.config.model_dump(mode="json")
        (self.root / CONFIG_NAME).write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))

    def save_questions(self) -> None:
        """Save only the problems and their points. Choices made for one run (``--model``) and settings
        changed in the app while a job runs stay as they are in the file."""
        cfg_file = self.root / CONFIG_NAME
        if not cfg_file.exists():
            return self.save()
        data = yaml.safe_load(cfg_file.read_text()) or {}
        data["questions"] = [q.model_dump(mode="json") for q in self.config.questions]
        cfg_file.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))

    # ----------------------------------------------------------------- paths
    def resolve(self, p: str | None) -> Path | None:
        if not p:
            return None
        path = Path(p).expanduser()
        return path if path.is_absolute() else (self.root / path).resolve()

    @property
    def materials_dir(self) -> Path:
        return self.root / "materials"

    @property
    def results_dir(self) -> Path:
        return self.root / "results"

    @property
    def gradescope_dir(self) -> Path:
        return self.root / "gradescope"

    @property
    def state_dir(self) -> Path:
        return self.root / ".autograder"

    @property
    def pages_dir(self) -> Path:
        return self.state_dir / "pages"

    @property
    def llm_log_dir(self) -> Path:
        return self.state_dir / "llm_logs"

    @property
    def grades_path(self) -> Path:
        return self.results_dir / "grades.json"

    @property
    def is_exam(self) -> bool:
        return self.config.mode == "exam"

    def material(self, name: str) -> Path:
        # students.csv (exam mode) is a table; the other materials are Markdown.
        return self.materials_dir / (f"{name}.csv" if name == "students" else f"{name}.md")

    def ensure_dirs(self) -> None:
        dirs = [
            self.materials_dir,
            self.results_dir,
            self.state_dir,
            self.resolve(self.config.inputs.problems),
            self.resolve(self.config.inputs.solutions),
            self.resolve(self.config.inputs.rubric),
        ]
        dirs += [self.resolve(self.config.inputs.students)] if self.is_exam else [self.gradescope_dir]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

    @property
    def title(self) -> str:
        return " ".join(x for x in (self.config.course, self.config.assignment) if x) or self.root.name
