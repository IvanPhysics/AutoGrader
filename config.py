"""Project configuration (``autograder.yaml``) and the on-disk layout of a homework project.

A *project* is one folder per homework assignment::

    <project>/
      autograder.yaml          settings (this module)
      inputs/problems/         problem statement(s)              (always provided)
      inputs/solutions/        instructor solution, if any        (optional)
      inputs/rubric/           instructor rubric, if any          (optional)
      materials/               problems.md, solution.md, rubric.md  -> reviewed by a human
      results/                 grades.json, grades.csv, report.html
      gradescope/              upload plans and journals
      .autograder/             approval record, rendered page images, API logs
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from autograder.providers import default_model, provider_of_model

CONFIG_NAME = "autograder.yaml"


class QuestionSpec(BaseModel):
    id: str
    title: str
    points: float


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

    @model_validator(mode="before")
    @classmethod
    def _model_matches_provider(cls, data):
        """No model, or one left over from another provider: use the provider's default model.
        A file written before providers existed has no provider: infer it from the model."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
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

    def material(self, name: str) -> Path:
        return self.materials_dir / f"{name}.md"

    def ensure_dirs(self) -> None:
        for d in (
            self.materials_dir,
            self.results_dir,
            self.gradescope_dir,
            self.state_dir,
            self.resolve(self.config.inputs.problems),
            self.resolve(self.config.inputs.solutions),
            self.resolve(self.config.inputs.rubric),
        ):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def title(self) -> str:
        return " ".join(x for x in (self.config.course, self.config.assignment) if x) or self.root.name
