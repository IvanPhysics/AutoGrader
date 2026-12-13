"""Create a project folder for one assignment (used by `autograder init` and the GUI)."""

from __future__ import annotations

import os
import re
import shutil
import zipfile
from pathlib import Path

from autograder.config import CONFIG_NAME, Project, ProjectConfig


def safe_extract(zip_path: Path, dest: Path) -> Path:
    """Unzip into `dest` (refusing paths that escape it) and return the folder holding the export:
    the single top-level folder if the zip has one, else `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("__MACOSX/") or name.endswith(".DS_Store"):
                continue
            target = (root / name).resolve()
            if target != root and root not in target.parents:
                raise ValueError(f"{zip_path.name}: refusing to extract {name!r} outside the folder")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    entries = [p for p in root.iterdir() if p.name not in ("__MACOSX", ".DS_Store")]
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else root


def find_export_dir(path: Path, marker: str | None = None) -> Path:
    """The folder inside `path` that contains `marker` (e.g. submission_metadata.yml), if nested."""
    if marker is None or (path / marker).exists():
        return path
    hits = sorted(path.rglob(marker))
    return hits[0].parent if hits else path


def materialize_export(src: str | None, root: Path, marker: str | None) -> str | None:
    """Accept a folder or a .zip of a Gradescope export; zips are unpacked into <project>/exports/."""
    if not src:
        return None
    p = Path(src).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"{p} does not exist")
    if p.is_file() and p.suffix.lower() == ".zip":
        out = root / "exports" / re.sub(r"[^\w.-]+", "_", p.stem)
        p = safe_extract(p, out)
    return str(find_export_dir(p.resolve(), marker))


def init_project(
    root: Path,
    *,
    course: str = "",
    assignment: str = "",
    level: str = "graduate",
    scoring: str = "negative",
    scores_csv: str | None = None,
    submissions_dir: str | None = None,
    evaluations_dir: str | None = None,
    course_id: int | None = None,
    assignment_id: int | None = None,
    problems: list[str] | None = None,
    solutions: list[str] | None = None,
    rubric: list[str] | None = None,
    force: bool = False,
    default_points: float | None = None,
) -> Project:
    """``default_points``: each problem's points when the grades CSV has none (Gradescope lists every
    question at 1 pt then). Default: :data:`autograder.points.DEFAULT_POINTS` (20)."""
    from autograder.gradescope_export import read_scores_csv
    from autograder.points import DEFAULT_POINTS, with_default_points

    root = Path(root).expanduser().resolve()
    if (root / CONFIG_NAME).exists() and not force:
        raise FileExistsError(f"{root / CONFIG_NAME} already exists")
    root.mkdir(parents=True, exist_ok=True)
    submissions_dir = materialize_export(submissions_dir, root, "submission_metadata.yml")
    evaluations_dir = materialize_export(evaluations_dir, root, None)

    cfg = ProjectConfig(course=course or "", assignment=assignment or "", level=level)

    def rel(p: str | None) -> str | None:
        """Relative inside the project folder (so it can be moved), absolute elsewhere (readable)."""
        if not p:
            return None
        path = Path(p).expanduser().resolve()
        return os.path.relpath(path, root) if root in path.parents else str(path)

    gs = cfg.gradescope
    gs.scores_csv = rel(scores_csv)
    gs.submissions_dir = rel(submissions_dir)
    gs.evaluations_dir = rel(evaluations_dir)
    gs.course_id = course_id
    gs.assignment_id = assignment_id
    if submissions_dir and not gs.assignment_id:
        m = re.search(r"assignment_(\d+)_export", str(submissions_dir))
        if m:
            gs.assignment_id = int(m.group(1))
    if scores_csv:
        questions, _ = read_scores_csv(Path(scores_csv).expanduser())
        cfg.questions, _ = with_default_points(questions, DEFAULT_POINTS if default_points is None else default_points)
        if not cfg.assignment:
            cfg.assignment = Path(scores_csv).stem.replace("_scores", "").replace("_", " ")
    cfg.rubric.scoring = scoring
    project = Project(root, cfg)
    project.ensure_dirs()
    for kind, files in (("problems", problems), ("solutions", solutions), ("rubric", rubric)):
        dest = project.resolve(getattr(cfg.inputs, kind))
        for f in files or []:
            shutil.copy2(Path(f).expanduser(), dest / Path(f).name)
    project.save()
    return project
