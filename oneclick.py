"""One-Click Grading: every step in one run, with no human review in between.

    1. Materials  create whatever is missing of problems.md, solution.md and rubric.md
    2. Grade      grade the selected submissions (resumable: grades already made are kept)
    3. Review     skipped: grades the AI flagged stay marked for later review, but are used
    4. Report     results/grades.csv and results/report.html
    5. Upload     (optional) create missing rubric items on Gradescope, then write and verify grades

Each step is the same code the step-by-step commands and tabs use, so everything can be looked at,
changed and re-uploaded afterwards. Stopping keeps the work finished so far.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from autograder.config import Project

STEPS = ("materials", "grade", "review", "report", "upload")


class OneClickError(RuntimeError):
    pass


@dataclass
class OneClickOptions:
    sections: list[str] | None = None  # None = the default sections in autograder.yaml (empty there = all)
    include_unassigned: bool = False
    students: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    workers: int | None = None
    upload: bool = True
    upload_comments: bool | None = None  # None = gradescope.upload_comments
    overwrite: bool = False  # replace grades that already exist on Gradescope
    create_rubric_items: bool = True  # add rubric.md items that Gradescope does not have yet
    adjustment_only: bool = False


def select(project: Project, opts: OneClickOptions):
    from autograder.roster import build_roster, filter_submissions

    subs, _ = build_roster(project)
    sections = project.config.grading.sections if opts.sections is None else opts.sections
    selected = filter_submissions(subs, sections=sections, include_unassigned=opts.include_unassigned,
                                  students=opts.students)
    return subs, selected


def run_one_click(
    project: Project,
    llm,
    opts: OneClickOptions,
    *,
    gs_client=None,
    store=None,
    log: Callable[[str], None] = print,
    cancel=None,
    on_progress: Callable[[int, int], None] | None = None,
    on_step: Callable[[str], None] | None = None,
    prepare_llm=None,
) -> dict:
    from autograder.grader import plan_jobs, run_grading
    from autograder.materials import check_materials, grading_gate, prepare
    from autograder.report import collect, write_csv, write_html
    from autograder.results import GradeStore, pending_review
    from autograder.rubric import Rubric, RubricError

    out: dict = {"steps": {}, "stopped": False}
    stopped = lambda: cancel is not None and cancel.is_set()  # noqa: E731

    def step(name: str, n: int, title: str) -> None:
        if on_step:
            on_step(name)
        log("")
        log(f"── Step {n}/5 · {title} ──")

    prep = prepare_llm or llm  # the materials can use another (e.g. a stronger) model

    def finish(reason: str | None = None) -> dict:
        if reason:
            out["stopped"] = True
            log(reason)
        used = [x for x in dict.fromkeys((prep, llm)) if x.usage.requests]
        costs = [x.cost() for x in used]
        c = None if any(x is None for x in costs) else sum(costs)
        out["cost"] = c
        if used:
            log(f"API usage: {sum(x.usage.requests for x in used)} requests"
                + (f", about ${c:.2f}" if c is not None else ""))
        return out

    if opts.upload:
        from autograder.points import GRADESCOPE_FIX, describe_mismatches, mismatches

        diff = mismatches(project)
        if diff:
            log(f"Note: {describe_mismatches(diff)} (from the grades CSV). {GRADESCOPE_FIX} Grading goes ahead; "
                "those questions are uploaded once the values match (run One-Click again: nothing is regraded).")

    # 1. materials ------------------------------------------------------------------------------
    step("materials", 1, "Materials")
    done = prepare(project, prep, log=log, cancel=cancel)
    for k, v in done.items():
        log(f"materials/{k}.md: {v}")
    if not done:
        log("All three materials already exist; using them as they are.")
    out["steps"]["materials"] = done
    _, warnings = check_materials(project)
    for w in warnings:
        log(f"warning: {w}")
    ok, reasons = grading_gate(project)
    if not ok:
        raise OneClickError("Cannot grade: " + "; ".join(reasons))
    try:
        rubric = Rubric.load(project.material("rubric"))
        rubric.validate()
    except RubricError as e:
        raise OneClickError(f"materials/rubric.md: {e}") from e
    if stopped():
        return finish("Stopped after the materials.")

    # 2. grade ----------------------------------------------------------------------------------
    step("grade", 2, "Grade")
    subs, selected = select(project, opts)
    if not selected:
        raise OneClickError("No submissions match the selection.")
    store = store if store is not None else GradeStore(project.grades_path, project.title)
    jobs, skipped = plan_jobs(project, rubric, selected, opts.questions or None, store, force=False)
    for s in skipped:
        log(f"skip: {s}")
    if jobs:
        log(f"Grading {len(jobs)} question(s) for {len(selected)} submission(s) with {llm.model} …")
        if on_progress:
            on_progress(0, len(jobs))
        counts = run_grading(project, rubric, jobs, llm, store, workers=opts.workers or project.config.grading.workers,
                             progress=log, cancel=cancel, on_progress=on_progress)
        log(f"Graded {counts['graded']}, flagged {counts['flagged']}, errors {counts['errors']}"
            + (f", {counts['cancelled']} not started" if counts.get("cancelled") else "") + ".")
    else:
        counts = {"graded": 0, "errors": 0, "flagged": 0, "cancelled": 0}
        log("Every selected question already has a grade; using those (regrade on the Grade tab to redo).")
    out["steps"]["grade"] = counts
    if stopped():
        return finish("Stopped during grading. The grades made so far are saved.")

    # 3. review (skipped) -----------------------------------------------------------------------
    step("review", 3, "Review (skipped)")
    wanted = {s.submission_id for s in selected}
    qids = set(opts.questions or [q.id for q in rubric.questions])
    flagged = failed = 0
    for sid, rec in store.snapshot().submissions.items():
        if sid not in wanted:
            continue
        for qid, r in rec.get("questions", {}).items():
            if qid not in qids:
                continue
            failed += r.get("status") != "graded"
            flagged += r.get("status") == "graded" and pending_review(r)
    log(f"No human review in One-Click mode. {flagged} grade(s) the AI flagged are used as they are; they stay "
        "marked in the Review tab so you can check them later.")
    if failed:
        log(f"{failed} question(s) could not be graded; they are left out (regrade them on the Review tab).")
    out["steps"]["review"] = {"flagged": flagged, "failed": failed}

    # 4. report ---------------------------------------------------------------------------------
    step("report", 4, "Report")
    snap = store.snapshot()
    rows = collect(project, rubric, snap, selected)
    csv_path, html_path = project.results_dir / "grades.csv", project.results_dir / "report.html"
    write_csv(project, rubric, rows, csv_path)
    write_html(project, rubric, snap, rows, html_path)
    log(f"Wrote {csv_path.name} and {html_path.name} in results/.")
    out["steps"]["report"] = {"csv": str(csv_path), "html": str(html_path)}

    # 5. upload ---------------------------------------------------------------------------------
    step("upload", 5, "Upload to Gradescope")
    if not opts.upload:
        log("Upload is off: nothing is written to Gradescope. Upload later from the Upload tab.")
        out["steps"]["upload"] = None
        return finish()
    if stopped():
        return finish("Stopped before uploading.")
    from autograder.upload import build_plan, execute_plan, push_rubric, save_plan

    if gs_client is None or not gs_client.is_logged_in():
        raise OneClickError("Not logged in to Gradescope (the session may have expired). The grades are saved; "
                            "log in on the Upload tab and upload from there.")
    if opts.create_rubric_items and not opts.adjustment_only:
        log("Checking the rubric items on Gradescope …")
        actions = push_rubric(project, gs_client, rubric, snap, selected, commit=True, log=log)
        created = [a for a in actions if a.endswith("(created)")]
        for a in actions:
            log(f"  {a}")
        if not actions:
            log("  Gradescope already has every rubric item.")
        out["steps"]["rubric_items_created"] = len(created)
    log(f"Reading Gradescope for {len(selected)} submission(s) …")
    plan = build_plan(project, gs_client, rubric, store.snapshot(), selected, question_ids=opts.questions or None,
                      overwrite=opts.overwrite, include_flagged=True, adjustment_only=opts.adjustment_only,
                      upload_comments=opts.upload_comments, log=log)
    path = save_plan(project, plan)
    n = {a: sum(r.action == a for r in plan) for a in ("write", "skip", "error")}
    log(f"Plan: {n['write']} to write, {n['skip']} skipped, {n['error']} not uploadable (plan saved to {path.name}).")
    groups: dict[tuple[str, str, str], list[str]] = {}
    for r in plan:
        if r.action != "write":
            groups.setdefault((r.action, r.question_id, r.reason), []).append(r.student)
    for (action, qid, reason), students in groups.items():
        who = students[0] if len(students) == 1 else f"{len(students)} students"
        log(f"  {action}: {who} Q{qid}: {reason}")
    if on_progress:
        on_progress(0, max(n["write"], 1))
    up = execute_plan(project, gs_client, plan, log=log, cancel=cancel, on_progress=on_progress) if n["write"] else \
        {"written": 0, "verified": 0, "failed": 0}
    if on_progress and n["write"]:
        on_progress(up.get("written", 0), n["write"])
    log(f"Written: {up['written']}, verified: {up['verified']}, problems: {up['failed']}.")
    out["steps"]["upload"] = {"plan": n, **up}
    return finish("Stopped during the upload. Grades written so far are on Gradescope." if stopped() else None)
