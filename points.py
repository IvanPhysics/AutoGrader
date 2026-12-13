"""How many points each problem is worth.

AutoGrader takes the points from Gradescope's grades CSV ("1: Title (20.0 pts)"). When nobody set
point values in Gradescope's outline, Gradescope lists every question at 1.0 pt; AutoGrader then
gives each problem ``DEFAULT_POINTS`` (20) instead. Either way you can set each problem's points
yourself (the app's Materials tab, ``autograder points``, or ``questions`` in autograder.yaml).

Changing a problem's points rescales what was built on the old value, so nothing has to be redone:

* ``materials/rubric.md``: the question's heading and every rubric item, times new/old;
* ``results/grades.json``: each grade's score, point adjustment, late adjustment and your own
  changes, times new/old (the rubric items that apply stay the same).

Gradescope's own point values can't be changed from here (Gradescope has no way to do that
outside its outline editor): set them in the assignment's **Edit Outline** page.
:func:`mismatches` compares the two, using the grades CSV.
"""

from __future__ import annotations

import re

from autograder.config import Project, QuestionSpec
from autograder.rubric import ITEM_RE, Q_RE, fmt_pts

DEFAULT_POINTS = 20.0


def points_unset(questions: list[QuestionSpec]) -> bool:
    """True when every question is worth exactly 1 pt: Gradescope's value when no points were set."""
    return bool(questions) and all(abs(q.points - 1.0) < 1e-9 for q in questions)


def with_default_points(questions: list[QuestionSpec], default: float | None = DEFAULT_POINTS) -> tuple[list[QuestionSpec], bool]:
    """The questions, with ``default`` points each if Gradescope set none. Second value: replaced?"""
    if default and default > 0 and abs(default - 1.0) > 1e-9 and points_unset(questions):
        return [q.model_copy(update={"points": float(default)}) for q in questions], True
    return questions, False


def gradescope_points(project: Project) -> dict[str, float]:
    """Question points as Gradescope's grades CSV lists them ({} when there is no readable CSV)."""
    from autograder.gradescope_export import read_scores_csv

    path = project.resolve(project.config.gradescope.scores_csv)
    if not path or not path.is_file():
        return {}
    try:
        qs, _ = read_scores_csv(path)
    except (OSError, ValueError):
        return {}
    return {q.id: q.points for q in qs}


def mismatches(project: Project) -> list[dict]:
    """Problems whose points differ from Gradescope's (as of the grades CSV)."""
    gs = gradescope_points(project)
    return [
        {"id": q.id, "title": q.title, "points": q.points, "gradescope": gs[q.id]}
        for q in project.config.questions
        if q.id in gs and abs(gs[q.id] - q.points) > 1e-9
    ]


def _pts(x: float) -> str:
    return f"{fmt_pts(x)} pt" + ("" if abs(x - 1) < 1e-9 else "s")


def describe_mismatches(rows: list[dict]) -> str:
    """'Q1–Q6 are 1 pt on Gradescope but 20 pts here' (grouped by value pair)."""
    groups: dict[tuple[float, float], list[str]] = {}
    for r in rows:
        groups.setdefault((r["gradescope"], r["points"]), []).append(r["id"])
    parts = []
    for (gs, ours), ids in groups.items():
        names = f"Q{ids[0]}–Q{ids[-1]}" if len(ids) > 2 else " and ".join(f"Q{i}" for i in ids)
        verb = "is" if len(ids) == 1 else "are"
        parts.append(f"{names} {verb} {_pts(gs)} on Gradescope but {_pts(ours)} here")
    return "; ".join(parts)


GRADESCOPE_FIX = ("Set the point values in Gradescope (the assignment's Edit Outline page) to match, "
                  "or change the points here.")


def _scaled(x: float, f: float, digits: int = 2) -> float:
    return round(x * f, digits) + 0.0  # + 0.0 turns -0.0 into 0.0


def rescale_rubric_text(text: str, targets: dict[str, float]) -> tuple[str, list[dict]]:
    """Rescale the questions in ``targets`` (id -> new points) of a rubric.md text.

    Works line by line, so everything else in the file (guidance text, comments, formatting) stays
    as it is. Returns the new text and [{"id", "from", "to"}] for each question it changed."""
    out, changed = [], []
    factor = None
    in_comment = False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if in_comment:
            in_comment = "-->" not in body
            out.append(line)
            continue
        if body.strip().startswith("<!--"):
            in_comment = "-->" not in body
            out.append(line)
            continue
        m = Q_RE.match(body)
        if m:
            factor = None
            new = targets.get(m["id"])
            old = float(m["pts"])
            if new is not None and old > 0 and abs(new - old) > 1e-9:
                factor = new / old
                changed.append({"id": m["id"], "from": old, "to": float(new)})
                line = body[: m.start("pts")] + fmt_pts(float(new)) + body[m.end("pts"):] + line[len(body):]
            out.append(line)
            continue
        if body.startswith("## "):
            factor = None
        mi = ITEM_RE.match(body) if factor is not None else None
        if mi:
            v = _scaled(float(mi["pts"]), factor)
            line = body[: mi.start("pts")] + fmt_pts(v) + body[mi.end("pts"):] + line[len(body):]
        out.append(line)
    return "".join(out), changed


def rescale_grades(data: dict, targets: dict[str, float], fallback_old: dict[str, float]) -> int:
    """Rescale stored grades (grades.json data, changed in place) to the new points. Returns how many."""
    n = 0
    for rec in data.get("submissions", {}).values():
        for qid, r in rec.get("questions", {}).items():
            new = targets.get(qid)
            if new is None or r.get("status") != "graded":
                continue
            old = float(r.get("max_points") or fallback_old.get(qid) or 0)
            if old <= 0 or abs(old - new) < 1e-9:
                continue
            f = new / old
            for key in ("score", "point_adjustment", "late_adjustment"):
                if isinstance(r.get(key), (int, float)):
                    r[key] = _scaled(r[key], f, 4)
            for key in ("override", "previous_override"):
                ov = r.get(key)
                if isinstance(ov, dict) and isinstance(ov.get("point_adjustment"), (int, float)):
                    ov["point_adjustment"] = _scaled(ov["point_adjustment"], f, 4)
            r["max_points"] = float(new)
            r.setdefault("rescaled", []).append({"from": old, "to": float(new)})
            n += 1
    return n


def rescale_to_points(project: Project, question_ids: list[str] | None = None, store=None) -> dict:
    """Bring rubric.md and the stored grades to the points in autograder.yaml.

    ``store`` is the GradeStore to change (default: results/grades.json read afresh)."""
    from autograder.results import GradeStore

    targets = {q.id: q.points for q in project.config.questions if not question_ids or q.id in question_ids}
    summary = {"rubric": [], "grades": 0}
    if not targets:
        return summary
    old_rubric: dict[str, float] = {}
    rub = project.material("rubric")
    if rub.exists():
        text = rub.read_text(encoding="utf-8")
        for line in text.splitlines():
            m = Q_RE.match(line)
            if m:
                old_rubric[m["id"]] = float(m["pts"])
        new_text, changed = rescale_rubric_text(text, targets)
        if changed:
            tmp = rub.with_suffix(".md.tmp")
            tmp.write_text(new_text, encoding="utf-8")
            tmp.replace(rub)
        summary["rubric"] = changed
    if store is None and project.grades_path.exists():
        store = GradeStore(project.grades_path, project.title)
    if store is not None:
        with store.editing() as data:
            summary["grades"] = rescale_grades(data, targets, old_rubric)
    return summary


def set_points(project: Project, points: dict[str, float], store=None) -> dict:
    """Give problems new point values, save autograder.yaml, and rescale the rubric and grades.

    Returns {"changed": [{"id", "from", "to"}], "rubric": [...], "grades": n, "gradescope": [...]}."""
    by_id = {q.id: q for q in project.config.questions}
    unknown = [k for k in points if k not in by_id]
    if unknown:
        raise ValueError(f"unknown problem(s): {', '.join(unknown)}")
    changed = []
    for qid, value in points.items():
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Q{qid}: points must be a number") from None
        if not value > 0 or value != value or value > 10000:
            raise ValueError(f"Q{qid}: points must be more than 0")
        q = by_id[qid]
        if abs(q.points - value) > 1e-9:
            changed.append({"id": qid, "from": q.points, "to": value})
            q.points = value
    if changed:
        project.save()
    # every problem given, not only the changed ones: this also repairs a rubric.md (or grades) that
    # was left at other points
    summary = rescale_to_points(project, list(points), store=store)
    return {"changed": changed, **summary, "gradescope": mismatches(project)}


def summary_lines(res: dict) -> list[str]:
    """Plain-language lines for a set_points / rescale_to_points result."""
    lines = []
    if res.get("changed"):
        lines.append("Points: " + ", ".join(f"Q{c['id']} {fmt_pts(c['from'])} → {fmt_pts(c['to'])}" for c in res["changed"]) + ".")
    if res.get("rubric"):
        lines.append("rubric.md rescaled: " + ", ".join(f"Q{c['id']} ×{fmt_pts(round(c['to'] / c['from'], 4))}" for c in res["rubric"])
                     + " (headings and every item; numbers written in the guidance text are not changed).")
    if res.get("grades"):
        lines.append(f"{res['grades']} existing grade(s) rescaled the same way; the rubric items that apply stay the same.")
    if res.get("gradescope"):
        lines.append(f"Gradescope differs: {describe_mismatches(res['gradescope'])}. {GRADESCOPE_FIX}")
    return lines


_QID = re.compile(r"^[\w.]+$")


def parse_assignments(args: list[str], questions: list[QuestionSpec]) -> dict[str, float]:
    """``["20"]`` (every problem) or ``["1=25", "2=15"]`` / ``["1=25,2=15"]`` -> {id: points}."""
    out: dict[str, float] = {}
    for a in ",".join(args).split(","):
        a = a.strip()
        if not a:
            continue
        if "=" in a:
            k, v = (x.strip() for x in a.split("=", 1))
            k = k.lstrip("Qq")
            if not _QID.match(k):
                raise ValueError(f"not a problem id: {k!r}")
            out[k] = float(v)
        else:
            for q in questions:
                out[q.id] = float(a)
    return out
