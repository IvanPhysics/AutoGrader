"""How many points each problem is worth.

In this order: Gradescope's grades CSV ("1: Title (20.0 pts)"), or the points an exam prints; the
instructor's rubric, solution or problem statement, when one of them states points; and you (the
app's Materials tab, ``autograder points``, or ``questions`` in autograder.yaml). When nobody set
point values in Gradescope's outline, Gradescope lists every question at 1.0 pt, which counts as
"not set".

Until a problem's points are decided (``points_from: default``) it counts ``DEFAULT_POINTS`` (20) as
a placeholder. :func:`decide_points` reads the points the documents state; One-Click Grading also has
the AI choose the rest.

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
from autograder.rubric import ITEM_RE, Q_RE, Rubric, RubricError, fmt_pts

DEFAULT_POINTS = 20.0


def points_unset(questions: list[QuestionSpec]) -> bool:
    """True when every question is worth exactly 1 pt: Gradescope's value when no points were set."""
    return bool(questions) and all(abs(q.points - 1.0) < 1e-9 for q in questions)


def initial_points(questions: list[QuestionSpec], given: float | None = None) -> list[QuestionSpec]:
    """The questions of a new homework: Gradescope's points, or when it set none ``given`` points each
    (``autograder init --points``), else the placeholder."""
    if not points_unset(questions):
        return [q.model_copy(update={"points_from": "gradescope"}) for q in questions]
    new = {"points": float(given), "points_from": "you"} if given else {"points": DEFAULT_POINTS, "points_from": "default"}
    return [q.model_copy(update=new) for q in questions]


def undecided(project: Project) -> list[QuestionSpec]:
    """The problems whose points nobody decided yet (they count the placeholder for now)."""
    return [q for q in project.config.questions if q.points_from == "default"]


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
    """Problems whose points differ from Gradescope's (as of the grades CSV). Undecided ones are left out."""
    gs = gradescope_points(project)
    return [
        {"id": q.id, "title": q.title, "points": q.points, "gradescope": gs[q.id]}
        for q in project.config.questions
        if q.id in gs and q.points_from != "default" and abs(gs[q.id] - q.points) > 1e-9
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
    if store is not None and store.submissions:
        with store.editing() as data:
            summary["grades"] = rescale_grades(data, targets, old_rubric)
    return summary


def set_points(project: Project, points: dict[str, float], store=None, source: str | dict[str, str] = "you") -> dict:
    """Give problems new point values, save autograder.yaml, and rescale the rubric and grades.
    ``source``: who decided them (``points_from``), for all of them or per problem.

    Returns {"changed": [{"id", "from", "to"}], "rubric": [...], "grades": n, "gradescope": [...]}."""
    by_id = {q.id: q for q in project.config.questions}
    unknown = [k for k in points if k not in by_id]
    if unknown:
        raise ValueError(f"unknown problem(s): {', '.join(unknown)}")
    changed = []
    decided = False
    for qid, value in points.items():
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"Q{qid}: points must be a number") from None
        if not value > 0 or value != value or value > 10000:
            raise ValueError(f"Q{qid}: points must be more than 0")
        q = by_id[qid]
        differs = abs(q.points - value) > 1e-9
        if differs:
            changed.append({"id": qid, "from": q.points, "to": value})
            q.points = value
        if differs or q.points_from == "default":  # also when the placeholder is kept on purpose
            q.points_from = source if isinstance(source, str) else source[qid]
            decided = True
    if decided:
        project.save_questions()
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


# ------------------------------------------------------------------------- who decides the points

SOURCE_WORDS = {"gradescope": "from Gradescope", "problems": "from the problem statement", "rubric": "from the rubric",
                "solution": "from the solution", "ai": "chosen by AI", "you": "set by you", "default": "not set yet"}
_STATES_POINTS = re.compile(r"\d\s*-?\s*(?:pts?|points?|marks?)\b|\b(?:pts?|points?|marks?)\s*[:=]\s*\d", re.I)


def _instructor_solution(project: Project) -> bool:
    """Is solution.md the instructor's (so that points written in it count), not the AI's?"""
    from autograder.materials import AI_SOLUTION, input_files

    if input_files(project.resolve(project.config.inputs.solutions)):
        return True
    f = project.material("solution")
    return f.exists() and AI_SOLUTION not in f.read_text(encoding="utf-8")[:500]


def _points_in_rubric_file(project: Project) -> dict[str, float]:
    """Undecided problems whose points a rubric in AutoGrader's format gives: the one you provided, or
    rubric.md after you edited a heading (the AI writes the placeholder there)."""
    from autograder.materials import BANNER_START, _single_markdown, input_files

    f = project.material("rubric")
    if not f.exists():
        f = _single_markdown(input_files(project.resolve(project.config.inputs.rubric)))
    if f is None:
        return {}
    try:
        text = f.read_text(encoding="utf-8")
        rub = Rubric.from_markdown(text)
    except (RubricError, OSError):
        return {}
    generated = text.lstrip().startswith(BANNER_START)
    points = {q.id: q.points for q in rub.questions if q.points > 0}
    return {q.id: points[q.id] for q in undecided(project)
            if q.id in points and not (generated and abs(points[q.id] - q.points) < 1e-9)}


def _documents_may_state_points(project: Project) -> bool:
    """Worth asking the AI to look for points? (An exam's own points were read with its problems.)"""
    from autograder.materials import TEXT_EXT, input_files

    texts = [] if project.is_exam else [project.material("problems")]
    if _instructor_solution(project):
        texts.append(project.material("solution"))
    for f in input_files(project.resolve(project.config.inputs.rubric)):
        if f.suffix.lower() not in TEXT_EXT:
            return True
        texts.append(f)
    return any(_STATES_POINTS.search(f.read_text(encoding="utf-8")) for f in texts if f.exists())


def _ask_for_points(project: Project, llm, choose: bool, log) -> dict[str, tuple[float, str]]:
    """{problem id: (points, source)} for the undecided problems, from one AI request: the points the
    documents state and, with ``choose``, the AI's own choice for the rest (source "ai")."""
    from autograder import prompts
    from autograder.materials import course_desc, files_to_blocks, input_files

    todo = {q.id for q in undecided(project)}
    own_solution = _instructor_solution(project)
    rubric_files = input_files(project.resolve(project.config.inputs.rubric))
    outline = "\n".join(f"- Question {q.id}: {q.title} ({'to decide' if q.id in todo else fmt_pts(q.points) + ' pts'})"
                        for q in project.config.questions)
    text = prompts.ASSIGN_POINTS.format(
        course_desc=course_desc(project), outline=outline,
        rubric_note=prompts.POINTS_RUBRIC_ATTACHED if rubric_files else prompts.POINTS_NO_RUBRIC,
        problems=project.material("problems").read_text(encoding="utf-8"),
        solution_tag="instructor_solution" if own_solution else "ai_solution",
        solution=project.material("solution").read_text(encoding="utf-8"),
    )
    data, _ = llm.json("You are an experienced physics instructor.", files_to_blocks(rubric_files) + [{"type": "text", "text": text}],
                       prompts.POINTS_SCHEMA, max_tokens=32000, effort="medium" if choose else "low", tag="prepare_points")
    stated = {"problems"} | ({"solution"} if own_solution else set()) | ({"rubric"} if rubric_files else set())
    out: dict[str, tuple[float, str]] = {}
    for r in data.get("questions", []):
        qid = re.sub(r"^(?:question|problem|q)\s*\.?\s*", "", str(r.get("id", "")).strip(), flags=re.I)
        value = float(r.get("points") or 0)
        source = r.get("stated_in") if r.get("stated_in") in stated else "ai"
        if qid not in todo or qid in out or not 0 < value <= 1000 or (source == "ai" and not choose):
            continue
        if source == "ai":
            value = float(max(1, round(value)))
        out[qid] = (value, source)
        reason = str(r.get("reason") or "").strip()
        log(f"  Q{qid}: {_pts(value)}, {SOURCE_WORDS[source]}" + (f" ({reason.rstrip('.')})" if reason else ""))
    return out


def decide_points(project: Project, llm, *, choose: bool = False, store=None, log=print) -> str | None:
    """Give the undecided problems the points stated in the instructor's rubric, solution or problem
    statement. ``choose`` (One-Click Grading): the AI chooses the others. Needs problems.md and
    solution.md. rubric.md and grades made with the placeholder are rescaled. Returns what was decided."""
    before = [q.id for q in undecided(project)]
    if not before:
        return None
    given = _points_in_rubric_file(project)
    if given:
        set_points(project, given, store=store, source="rubric")
    if undecided(project) and (choose or (llm is not None and _documents_may_state_points(project))):
        if llm is None:
            raise RuntimeError("Choosing the points needs an AI model: add an API key in Settings (or set its environment variable).")
        log("Giving each problem its points …" if choose else "Looking for the problems' points in your files …")
        found = _ask_for_points(project, llm, choose, log)
        if found:
            set_points(project, {k: v for k, (v, _) in found.items()}, store=store, source={k: s for k, (_, s) in found.items()})
    done = [q for q in project.config.questions if q.id in before and q.points_from != "default"]
    return ", ".join(f"Q{q.id} {fmt_pts(q.points)} pts ({SOURCE_WORDS[q.points_from]})" for q in done) or None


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
