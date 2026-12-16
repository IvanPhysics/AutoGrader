"""Step 4: put AutoGrader's grades on Gradescope.

The upload is planned first (read-only: it opens each grading page, matches rubric items, and
computes the score Gradescope will show). Nothing is written unless you pass --commit and confirm.
Every write is read back from Gradescope and compared with the plan.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from autograder.config import Project
from autograder.gradescope import (
    GradescopeClient,
    GradescopeError,
    GradingContext,
    NotLoggedIn,
    item_description,
    item_weight,
)
from autograder.gradescope_export import read_evaluations_dir
from autograder.results import GradeStore, effective
from autograder.roster import Submission
from autograder.rubric import Rubric, RubricQuestion, fmt_pts, is_correct_marker


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s()+\-]", "", s.lower())).strip().rstrip(".")


def norm_name(s: str) -> str:
    return re.sub(r"[^a-z]", "", s.lower())


@dataclass
class PlanRow:
    submission_id: str
    student: str
    question_id: str
    gs_question_id: int | None = None
    question_submission_id: str | None = None
    action: str = "write"  # write | skip | error
    reason: str = ""
    score: float | None = None
    projected_gs_score: float | None = None
    applied_item_ids: list[str] = field(default_factory=list)
    gs_rubric_states: dict[str, bool] = field(default_factory=dict)
    points: float | None = None
    comments: str | None = None
    previous_gs_score: float | None = None
    # False when comments are not being uploaded: `comments` then repeats what Gradescope already
    # has, so the save leaves the student's comment untouched.
    comment_posted: bool = True


def resolve_question_ids(project: Project, client: GradescopeClient, rubric: Rubric, log) -> dict[str, int]:
    gs = project.config.gradescope
    mapping = {k: int(v) for k, v in gs.question_ids.items()}
    missing = [q for q in rubric.questions if q.id not in mapping]
    if not missing:
        return mapping
    gs_questions = client.assignment_questions(gs.course_id, gs.assignment_id)
    by_title = {norm(q.get("title") or ""): q for q in gs_questions if not q["has_children"]}
    by_number = {q["number"]: q for q in gs_questions}
    for q in missing:
        hit = by_number.get(q.id)
        if hit and not hit["has_children"]:
            if norm(hit.get("title") or "") != norm(q.title):
                log(f"  note: Q{q.id} matched Gradescope question #{hit['number']} {hit.get('title')!r} by number")
            mapping[q.id] = int(hit["id"])
        elif norm(q.title) in by_title:
            mapping[q.id] = int(by_title[norm(q.title)]["id"])
    unresolved = [q.id for q in rubric.questions if q.id not in mapping]
    if unresolved:
        raise GradescopeError(
            "Could not find these questions on Gradescope: "
            + ", ".join(unresolved)
            + ". Add them under gradescope.question_ids in autograder.yaml (the id is in the URL "
            "/courses/<course>/questions/<question id>/...)."
        )
    return mapping


def resolve_question_submissions(
    project: Project, client: GradescopeClient, qmap: dict[str, int], submissions: list[Submission], log
) -> dict[tuple[str, str], str]:
    """(assignment submission id, question id) -> question submission id."""
    out: dict[tuple[str, str], str] = {}
    ev_dir = project.resolve(project.config.gradescope.evaluations_dir)
    if ev_dir and ev_dir.exists():
        for qid, ev in read_evaluations_dir(ev_dir).items():
            for asid, row in ev.rows.items():
                if row.question_submission_id:
                    out[(asid, qid)] = row.question_submission_id
    wanted = {s.submission_id for s in submissions}
    for qid, gs_qid in qmap.items():
        if all((sid, qid) in out for sid in wanted):
            continue
        log(f"  reading the submission list of Q{qid} from Gradescope ...")
        links = client.question_submission_links(project.config.gradescope.course_id, gs_qid)
        for sub in submissions:
            if (sub.submission_id, qid) in out:
                continue
            names = [norm_name(s.name) for s in sub.students]
            emails = [s.email.lower() for s in sub.students if s.email]
            for qsid, text in links:
                t = text.lower()
                if any(e in t for e in emails) or any(n and n in norm_name(text) for n in names):
                    out[(sub.submission_id, qid)] = qsid
                    break
    return out


def match_items(q: RubricQuestion, ctx: GradingContext) -> tuple[dict[str, str], list[str]]:
    """our item id -> Gradescope rubric item id, plus problems."""
    gs_items = ctx.rubric_items
    mapping, problems = {}, []
    for it in q.items:
        cands = [g for g in gs_items if norm(item_description(g)) == norm(it.description)]
        exact = [g for g in cands if abs(item_weight(g) - it.weight) < 1e-6]
        if exact:
            mapping[it.id] = str(exact[0]["id"])
        elif cands:
            problems.append(
                f"[{it.id}] {it.description!r}: weight {fmt_pts(it.weight)} here but "
                f"{fmt_pts(item_weight(cands[0]))} on Gradescope"
            )
        else:
            problems.append(f"[{it.id}] {it.description!r} does not exist on Gradescope")
    return mapping, problems


def _score_bound(value, default: float) -> float | None:
    """Gradescope sends a question's score bounds as on/off flags (``"floor": true`` = never below 0,
    ``"ceiling": true`` = never above the maximum). Returns the bound, or None for no bound."""
    if value is None:
        return default
    if isinstance(value, bool):  # check before numbers: True is also the number 1
        return default if value else None
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "yes"):
            return default
        if v in ("false", "no", ""):
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def gradescope_weight(ctx: GradingContext) -> float | None:
    """The question's point value on Gradescope (None when the page doesn't say)."""
    try:
        w = ctx.question.get("weight")
        return None if w is None or w == "" else float(w)
    except (TypeError, ValueError):
        return None


def points_differ_reason(q: RubricQuestion, weight: float) -> str:
    return (f"Q{q.id} is worth {fmt_pts(weight)} pts on Gradescope but {fmt_pts(q.points)} pts in AutoGrader. "
            f"Set it to {fmt_pts(q.points)} in Gradescope (the assignment's Edit Outline page), or change the "
            f"points in AutoGrader, then preview again")


def projected_score(ctx: GradingContext, applied_gs_ids: set[str], adjustment: float) -> float:
    q = ctx.question
    weight = float(q.get("weight") or 0)
    scoring = ctx.scoring_type or "negative"
    s = sum(item_weight(i) for i in ctx.rubric_items if str(i["id"]) in applied_gs_ids)
    raw = (weight - s if scoring == "negative" else s) + adjustment
    lo = _score_bound(q.get("floor"), 0.0)
    hi = _score_bound(q.get("ceiling"), weight)
    if lo is not None:
        raw = max(raw, lo)
    if hi is not None:
        raw = min(raw, hi)
    return round(raw, 4)


def build_plan(
    project: Project,
    client: GradescopeClient,
    rubric: Rubric,
    store: GradeStore,
    submissions: list[Submission],
    *,
    question_ids: list[str] | None = None,
    overwrite: bool = False,
    include_flagged: bool = False,
    adjustment_only: bool = False,
    upload_comments: bool | None = None,
    log: Callable[[str], None] = print,
) -> list[PlanRow]:
    """Read Gradescope and decide, per question grade, what to write. Nothing is written here.

    ``upload_comments`` (default: ``gradescope.upload_comments`` in autograder.yaml) decides whether the
    comment to the student is posted. When it is off, the comment Gradescope already shows is kept."""
    gs = project.config.gradescope
    if upload_comments is None:
        upload_comments = gs.upload_comments
    if not gs.course_id:
        raise GradescopeError("Set gradescope.course_id in autograder.yaml (the number in /courses/<id>/ URLs).")
    questions = [q for q in rubric.questions if not question_ids or q.id in question_ids]
    qmap = resolve_question_ids(project, client, rubric, log)
    qsubs = resolve_question_submissions(project, client, qmap, submissions, log)
    prefix = project.config.grading.comment_prefix

    rows: list[PlanRow] = []
    for sub in submissions:
        rec = store.submissions.get(sub.submission_id)
        if not rec:
            continue
        for q in questions:
            raw = rec["questions"].get(q.id)
            if not raw:
                continue
            row = PlanRow(sub.submission_id, sub.display_name, q.id, qmap.get(q.id))
            rows.append(row)
            if raw.get("status") != "graded":
                row.action, row.reason = "skip", f"not graded ({raw.get('error')})"
                continue
            eff = effective(raw, rubric, q.id)
            row.score, row.applied_item_ids = eff["score"], eff["applied_item_ids"]
            if eff["needs_review"] and not include_flagged:
                row.action, row.reason = "skip", f"needs review: {raw.get('review_reason')}"
                continue
            if eff["source"] == "ai" and raw.get("answer_found") is False:
                row.action = "error"
                row.reason = ("the AI found no answer to this question, so it is not uploaded as a 0. Check the "
                              "pages in the Review tab and save your grade to upload it.")
                continue
            qsid = qsubs.get((sub.submission_id, q.id))
            if not qsid:
                row.action, row.reason = "error", "question submission id not found"
                continue
            row.question_submission_id = qsid
            try:
                ctx = client.grading_context(gs.course_id, qmap[q.id], qsid)
            except GradescopeError as e:
                row.action, row.reason = "error", str(e)
                continue
            row.previous_gs_score = ctx.submission.get("score")

            owners = [norm_name(n) for n in ctx.owner_names]
            ours = [norm_name(s.name) for s in sub.students]
            if owners and not set(owners) & set(ours):
                row.action, row.reason = "error", f"Gradescope says this belongs to {ctx.owner_names}, expected {sub.display_name}"
                continue
            if ctx.scoring_type and ctx.scoring_type != q.scoring:
                row.action, row.reason = "error", f"Gradescope uses {ctx.scoring_type} scoring, rubric.md says {q.scoring}"
                continue
            if ctx.is_graded and not overwrite:
                row.action, row.reason = "skip", f"already graded on Gradescope ({row.previous_gs_score}); use --overwrite"
                continue
            weight = gradescope_weight(ctx)
            if weight is not None and abs(weight - q.points) > 1e-6:
                row.action, row.reason = "error", points_differ_reason(q, weight)
                continue

            comment = eff["comment"]
            if comment and prefix:
                comment = prefix + comment
            if adjustment_only:
                states = {str(i["id"]): False for i in ctx.rubric_items}
                weight = float(ctx.question.get("weight") or q.points)
                adj = eff["score"] - (weight if q.scoring == "negative" else 0.0)
                details = "; ".join(f"{q.item(i).signed(q.scoring)}: {q.item(i).description}" for i in eff["applied_item_ids"])
                comment = " ".join(x for x in (details, comment) if x)
            else:
                mapping, problems = match_items(q, ctx)
                if not eff["applied_item_ids"]:
                    # Gradescope only counts a question as graded when a rubric item is applied.
                    marker = next((i for i in q.items if is_correct_marker(i)), None)
                    full = q.scoring == "negative" and abs(eff["score"] - q.points) < 1e-9
                    if not (full and marker):
                        row.action = "error"
                        row.reason = ("no rubric item applied, so Gradescope would leave this question ungraded. "
                                      "Tick the rubric items in the Review tab and save.")
                        continue
                    eff = {**eff, "applied_item_ids": [marker.id]}  # full marks: tick the 0-pt "Correct" item
                    row.applied_item_ids = [marker.id]
                needed = [i for i in eff["applied_item_ids"] if i not in mapping]
                if needed:
                    row.action = "error"
                    row.reason = (
                        "rubric item(s) missing on Gradescope: " + "; ".join(p for p in problems if any(p.startswith(f"[{n}]") for n in needed))
                        + " (run `autograder gradescope push-rubric`, or upload with --adjustment-only)"
                    )
                    continue
                applied_gs = {mapping[i] for i in eff["applied_item_ids"]}
                states = {str(i["id"]): str(i["id"]) in applied_gs for i in ctx.rubric_items}
                adj = eff["point_adjustment"]
            existing_points = ctx.evaluation.get("points")
            row.points = round(adj, 4) if abs(adj) > 1e-9 or existing_points not in (None, 0, 0.0, "0") else None
            if upload_comments:
                row.comments = comment if comment else ("" if ctx.evaluation.get("comments") else None)
            else:  # send back what is already there, so nothing changes for the student
                row.comments = ctx.evaluation.get("comments") or None
                row.comment_posted = False
            row.gs_rubric_states = states
            row.projected_gs_score = projected_score(ctx, {k for k, v in states.items() if v}, adj)
            if row.score is not None and abs(row.projected_gs_score - row.score) > 1e-6:
                row.action = "error"
                row.reason = (
                    f"Gradescope would compute {fmt_pts(row.projected_gs_score)} but AutoGrader has "
                    f"{fmt_pts(row.score)} (rubric weights or score bounds differ)"
                )
    return rows


def save_plan(project: Project, rows: list[PlanRow]) -> Path:
    project.gradescope_dir.mkdir(parents=True, exist_ok=True)
    path = project.gradescope_dir / "upload_plan.json"
    path.write_text(json.dumps([asdict(r) for r in rows], indent=1))
    return path


def execute_plan(
    project: Project,
    client: GradescopeClient,
    rows: list[PlanRow],
    log: Callable[[str], None] = print,
    cancel=None,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict:
    gs = project.config.gradescope
    journal = project.gradescope_dir / "upload_journal.jsonl"
    counts = {"written": 0, "verified": 0, "failed": 0}
    todo = [r for r in rows if r.action == "write"]
    for n, row in enumerate(todo, 1):
        if cancel is not None and cancel.is_set():
            log(f"Stopped after {n - 1} of {len(todo)} grades.")
            break
        if on_progress:
            on_progress(n - 1, len(todo))
        entry = {"at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), **asdict(row)}
        try:
            ctx = client.grading_context(gs.course_id, row.gs_question_id, row.question_submission_id)
            client.save_grade(ctx, row.gs_rubric_states, row.points, row.comments)
            counts["written"] += 1
            back = client.grading_context(gs.course_id, row.gs_question_id, row.question_submission_id)
            problems = []
            want = {k for k, v in row.gs_rubric_states.items() if v}
            if back.applied_ids != want:
                problems.append(f"applied items {sorted(back.applied_ids)} != {sorted(want)}")
            got = back.submission.get("score")
            if got is not None and row.projected_gs_score is not None and abs(float(got) - row.projected_gs_score) > 1e-6:
                problems.append(f"score {got} != {row.projected_gs_score}")
            if not back.is_graded:
                problems.append("Gradescope does not show the question as graded")
            if problems:
                entry["status"], entry["problems"] = "mismatch", problems
                counts["failed"] += 1
                log(f"[{n}/{len(todo)}] {row.student} Q{row.question_id}: WRITTEN BUT CHECK: {'; '.join(problems)}")
            else:
                entry["status"] = "ok"
                counts["verified"] += 1
                log(f"[{n}/{len(todo)}] {row.student} Q{row.question_id}: {fmt_pts(row.score)} ok")
        except GradescopeError as e:
            entry["status"], entry["error"] = "error", str(e)
            counts["failed"] += 1
            log(f"[{n}/{len(todo)}] {row.student} Q{row.question_id}: ERROR {e}")
            if isinstance(e, NotLoggedIn):
                with open(journal, "a") as f:
                    f.write(json.dumps(entry) + "\n")
                raise
        with open(journal, "a") as f:
            f.write(json.dumps(entry) + "\n")
    return counts


def push_rubric(
    project: Project,
    client: GradescopeClient,
    rubric: Rubric,
    store: GradeStore,
    submissions: list[Submission],
    *,
    commit: bool,
    log: Callable[[str], None] = print,
    cancel=None,
) -> list[str]:
    """Create rubric items that exist in rubric.md but not on Gradescope.

    An item Gradescope does not accept is checked again and tried once more; if it still fails, its
    line says NOT CREATED and the other items are still created (grades that need it are then not
    uploaded until it exists)."""
    gs = project.config.gradescope
    qmap = resolve_question_ids(project, client, rubric, log)
    qsubs = resolve_question_submissions(project, client, qmap, submissions, log)
    actions = []
    for q in rubric.questions:
        if cancel is not None and cancel.is_set():
            actions.append("Stopped: the remaining questions' rubric items were not checked.")
            break
        qsid = next((v for (sid, qid), v in qsubs.items() if qid == q.id), None)
        if not qsid:
            actions.append(f"Q{q.id}: no submission found to read the Gradescope rubric from; skipped")
            continue
        ctx = client.grading_context(gs.course_id, qmap[q.id], qsid)
        if ctx.scoring_type and ctx.scoring_type != q.scoring:
            actions.append(f"Q{q.id}: Gradescope uses {ctx.scoring_type} scoring but rubric.md says {q.scoring}; change one first")
            continue
        weight = gradescope_weight(ctx)
        if weight is not None and abs(weight - q.points) > 1e-6:
            actions.append(f"{points_differ_reason(q, weight)}. No rubric items created for Q{q.id}.")
            continue
        mapping, _ = match_items(q, ctx)
        for it in q.items:
            if it.id in mapping:
                continue
            desc_taken = [g for g in ctx.rubric_items if norm(item_description(g)) == norm(it.description)]
            if desc_taken:
                actions.append(f"Q{q.id} [{it.id}] {it.description!r}: exists on Gradescope with a different weight; fix by hand")
                continue
            msg = f"Q{q.id}: create [{it.id}] {it.signed(q.scoring)} pts: {it.description}"
            if commit:
                ctx, result = _create_item(client, gs.course_id, qmap[q.id], qsid, ctx, it, log)
                msg += f"  ({result})"
            actions.append(msg)
    return actions


def _create_item(client: GradescopeClient, course_id: int, gs_qid: int, qsid, ctx, it, log) -> tuple[object, str]:
    """Create one rubric item. When Gradescope's answer is an error (or none), the request may still have
    worked: read the rubric again before trying once more, so the item is never added twice.
    Returns the (possibly re-read) grading context and "created" or "NOT CREATED: <why>"."""
    try:
        client.create_rubric_item(course_id, gs_qid, ctx.csrf, it.description, it.weight)
        return ctx, "created"
    except NotLoggedIn:
        raise
    except GradescopeError as e:
        log(f"  [{it.id}]: Gradescope did not confirm ({e}); checking its rubric before trying again …")
    try:
        time.sleep(client.retry_waits[0] if client.retry_waits else 0)
        ctx = client.grading_context(course_id, gs_qid, qsid)  # fresh rubric and CSRF token
        if any(norm(item_description(g)) == norm(it.description) for g in ctx.rubric_items):
            return ctx, "created"
        client.create_rubric_item(course_id, gs_qid, ctx.csrf, it.description, it.weight)
        return ctx, "created"
    except NotLoggedIn:
        raise
    except GradescopeError as e:
        return ctx, f"NOT CREATED: {e}"
