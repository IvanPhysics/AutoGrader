"""Command-line interface. Run `autograder --help` (or `python -m autograder --help`)."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path
from typing import get_args

from autograder.config import CONFIG_NAME, Harshness, Project
from autograder.rubric import Rubric, RubricError, fmt_pts


def _csv_list(s: str | None) -> list[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def _project(args) -> Project:
    return Project.load(args.project)


def _llm(project: Project, effort: str | None = None, purpose: str = "grade"):
    from autograder.llm import LLMError, llm_for_project

    try:
        return llm_for_project(project, effort, purpose)
    except LLMError as e:
        raise SystemExit(f"Error: {e}")


def _rubric(project: Project) -> Rubric:
    path = project.material("rubric")
    if not path.exists():
        raise SystemExit("materials/rubric.md does not exist yet. Run `autograder prepare`.")
    try:
        return Rubric.load(path)
    except RubricError as e:
        raise SystemExit(f"materials/rubric.md: {e}")


def _selection(project: Project, args):
    from autograder.roster import build_roster, filter_submissions

    subs, missing = build_roster(project)
    sections = _csv_list(getattr(args, "sections", None)) or project.config.grading.sections
    selected = filter_submissions(
        subs,
        sections=sections,
        include_unassigned=getattr(args, "include_unassigned", False),
        students=_csv_list(getattr(args, "students", None)),
    )
    return subs, selected, missing, sections


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


# ---------------------------------------------------------------------------------------- init
def cmd_init(args) -> int:
    from autograder.project_init import init_project

    try:
        project = init_project(
            Path(args.dir), course=args.course or "", assignment=args.assignment or "", level=args.level,
            scoring=args.scoring, scores_csv=args.scores_csv, submissions_dir=args.submissions_dir,
            evaluations_dir=args.evaluations_dir, course_id=args.course_id, assignment_id=args.assignment_id,
            problems=args.problems, solutions=args.solutions, rubric=args.rubric, force=args.force,
            default_points=args.points,
        )
    except FileExistsError as e:
        print(f"{e} (use --force to overwrite).")
        return 1
    from autograder.points import describe_mismatches, mismatches, undecided

    if args.model:
        try:
            _set_model(project, args.model)
        except ValueError as e:
            print(f"Error: {e} (the homework was created with the default model)")
            return 1
        project.save()
    cfg = project.config
    print(f"Created {project.root / CONFIG_NAME} (grading model: {cfg.grading.model}; change it with `autograder model`)")
    if cfg.questions:
        print("Questions (from the Gradescope grades CSV):")
        for q in cfg.questions:
            print(f"  {_question_line(q)}")
        if undecided(project):
            print("Gradescope set no point values (every question is 1 pt there). After `autograder prepare`, give each "
                  "problem its points with `autograder points 1=25 2=15`; `autograder run` has the AI choose the ones your "
                  "rubric and solution don't state.")
        diff = mismatches(project)
        if diff:
            print(f"Before uploading, set the same values in Gradescope (Edit Outline): {describe_mismatches(diff)}.")
    print(f"\nNext: put the problem statement in {project.resolve(cfg.inputs.problems)} (and the solution /"
          " rubric if you have them), then run `autograder prepare`.")
    return 0


def cmd_init_exam(args) -> int:
    from autograder.exam import ExamError, list_exams
    from autograder.project_init import init_exam_project

    try:
        project = init_exam_project(
            Path(args.dir), answers=args.answers, exam_files=args.exam, pages_per_exam=args.pages_per_exam,
            course=args.course or "", exam=args.name or "", level=args.level, scoring=args.scoring,
            solutions=args.solutions, rubric=args.rubric, students=args.students, force=args.force,
            default_points=args.points,
        )
    except FileExistsError as e:
        print(f"{e} (use --force to overwrite).")
        return 1
    except ValueError as e:
        print(f"Error: {e}")
        return 1
    if args.model:
        try:
            _set_model(project, args.model)
        except ValueError as e:
            print(f"Error: {e} (the exam was created with the default model)")
            return 1
        project.save()
    print(f"Created exam {project.title} in {project.root} (grading model: {project.config.grading.model})")
    try:
        exams = list_exams(project)
        print(f"Student answers: {len(exams)} exam(s) found in {project.config.exam.answers}"
              + (f" ({project.config.exam.pages_per_exam} pages each)" if project.config.exam.pages_per_exam else ""))
    except (ExamError, FileNotFoundError) as e:
        print(f"warning: {e}")
    print("\nNext: `autograder prepare` (reads the problems and points from the exam, writes whatever solution or rubric "
          "is missing, and reads each student's name and UID into materials/students.csv), then `autograder grade` "
          "and `autograder report` (results/exam_scores.csv). Or all at once: `autograder run`.")
    return 0


def _no_gradescope_for_exams(project: Project) -> bool:
    if project.is_exam:
        print("This is an exam: its scores go to results/exam_scores.csv (`autograder report`), not to Gradescope.")
        return True
    return False


# -------------------------------------------------------------------------------------- points
def _question_line(q) -> str:
    """'Q1: Title (25 pts, chosen by AI)'"""
    from autograder.points import SOURCE_WORDS

    if q.points_from == "default":
        return f"Q{q.id}: {q.title} (points not set yet)"
    return f"Q{q.id}: {q.title} ({fmt_pts(q.points)} pts" + (f", {SOURCE_WORDS[q.points_from]}" if q.points_from else "") + ")"


def cmd_points(args) -> int:
    """Show the problems' points, or set them (rescaling rubric.md and the grades)."""
    from autograder.points import describe_mismatches, mismatches, parse_assignments, set_points, summary_lines, undecided

    project = _project(args)
    qs = project.config.questions
    if not qs:
        print("No problems in autograder.yaml (questions:). Add them there first.")
        return 1
    if args.values:
        try:
            res = set_points(project, parse_assignments(args.values, qs))
        except ValueError as e:
            print(f"Error: {e}")
            return 1
        if not (res["changed"] or res["rubric"] or res["grades"]):
            print("Nothing changed.")
        for line in summary_lines(res):
            print(line)
        if res["changed"]:
            print()
    for q in qs:
        print(f"  {_question_line(q)}")
    open_points = undecided(project)
    if open_points:
        print(f"  Each problem without points counts {fmt_pts(open_points[0].points)} pts until you set them.")
    else:
        print(f"  Total: {fmt_pts(sum(q.points for q in qs))} pts")
    diff = mismatches(project)
    if diff and not args.values:
        print(f"\nGradescope differs: {describe_mismatches(diff)}. Set the values in Gradescope's Edit Outline "
              "before uploading (or change them here).")
    return 0


# --------------------------------------------------------------------------------------- model
def _use_model(project: Project, name: str | None, purpose: str = "grade") -> None:
    """Point the project at a model for this run (not saved). purpose: grade or prepare."""
    if not name:
        return
    try:
        _set_model(project, name, purpose)
    except ValueError as e:
        raise SystemExit(f"Error: {e}")


def _set_model(project: Project, name: str, purpose: str = "grade") -> None:
    from autograder.config import ProjectConfig
    from autograder.providers import PROVIDERS, resolve_model

    g = project.config.grading
    if purpose == "prepare" and name.strip().lower() in ("same", "none", "default"):
        g.prepare_model = None
    else:
        provider, model = resolve_model(name)
        if purpose == "prepare":
            if provider != g.provider:
                raise ValueError(
                    f"{model} is from {PROVIDERS[provider]['label']}, but this homework grades with "
                    f"{PROVIDERS[g.provider]['label']}. The materials model must be from the same provider.")
            g.prepare_model = model
        else:
            if provider != g.provider:
                g.base_url = None  # an API address belongs to one provider
            g.provider, g.model = provider, model
    project.config = ProjectConfig.model_validate(project.config.model_dump(mode="json"))


def _add_harshness(sp) -> None:
    sp.add_argument("--harshness", choices=get_args(Harshness),
                    help="how strictly to grade, for this run only: harsh, standard, or angelic (a correct final answer "
                         "gets full points); default: grading.harshness in autograder.yaml (angelic)")


def _price(p) -> str:
    return f"${p[0]:g} / ${p[1]:g}" if p else "?"


def cmd_model(args) -> int:
    """Show the models (by provider and tier) and which ones the homework uses; or set them."""
    from autograder.providers import CATALOG, PRICES, PROVIDERS, TIER_LABELS, model_name

    project = None
    try:
        project = Project.load(args.project)
    except FileNotFoundError:
        if args.name or args.materials:
            print(f"No homework here ({Path(args.project).resolve()}). Use -p <homework folder>.")
            return 1
    if project and (args.name or args.materials):
        try:
            if args.name:
                _set_model(project, args.name, "grade")
            if args.materials:
                _set_model(project, args.materials, "prepare")
        except ValueError as e:
            print(f"Error: {e}")
            return 1
        project.save()
        print("Saved to autograder.yaml.")
    g = project.config.grading if project else None
    if g:
        print(f"Grading:   {model_name(g.model)} ({g.model}), {g.effort} effort, "
              f"{_price(PRICES.get(g.model))} per M tokens in / out")
        pm = g.prepare_model or g.model
        print(f"Materials: {model_name(pm)} ({pm}), {g.prepare_effort} effort"
              + ("" if g.prepare_model else " (same as grading)"))
        print()
    for pid, models in CATALOG.items():
        info = PROVIDERS[pid]
        print(f"{info['label']}  (API key: {', '.join(info['env'])})")
        for m in models:
            tags = []
            if g and m["id"] == g.model:
                tags.append("grading")
            if g and m["id"] == (g.prepare_model or g.model):
                tags.append("materials")
            mark = f"  <- {' + '.join(tags)}" if tags else ""
            print(f"  {m['id']:<18} {TIER_LABELS[m['tier']]:<14} {_price(PRICES.get(m['id'])):>13}  {m['blurb']}{mark}")
        print()
    print("Prices: USD per million input / output tokens (approximate; Claude Haiku 5.5 costs 5x more for prompts\n"
          "over 100K tokens). Set a model: `autograder model sonnet`, `autograder model --materials opus`\n"
          "(`--materials same` to use the grading model), or for one run: `autograder grade --model haiku`.\n"
          "Any other id works as provider:model-id, e.g. `autograder model anthropic:claude-opus-4-8`.")
    return 0


# ------------------------------------------------------------------------------------- prepare
def cmd_prepare(args) -> int:
    from autograder.materials import check_materials, material_label, prepare

    project = _project(args)
    _use_model(project, args.model, "prepare")
    force = _csv_list(args.regenerate)
    llm = None
    try:
        llm = _llm(project, purpose="prepare")
        done = prepare(project, llm, force=force)
    except (FileNotFoundError, RuntimeError) as e:
        print(f"Error: {e}")
        if llm is not None and llm.usage.requests:  # failed requests are billed too
            c = llm.cost()
            print(f"API usage: {llm.usage.requests} requests" + (f", about ${c:.2f}" if c is not None else ""))
        return 1
    for k, v in done.items():
        print(f"{material_label(project, k)}: {v}")
    if not done:
        print("All materials already exist (use --regenerate problems,solution,rubric"
              + (",students" if project.is_exam else "") + " to redo some).")
    if done and llm.usage.requests:
        c = llm.cost()
        print(f"API usage: {llm.usage.requests} requests" + (f", about ${c:.2f}" if c is not None else ""))
    errors, warnings = check_materials(project)
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    print(f"\nYou can review and edit the files in {project.materials_dir} (optional; `autograder approve` records "
          "that you did), or go straight to `autograder grade`.")
    return 0


def cmd_import_rubric(args) -> int:
    from autograder.materials import banner, rubric_from_gradescope_export

    project = _project(args)
    src = Path(args.evaluations_dir) if args.evaluations_dir else project.resolve(project.config.gradescope.evaluations_dir)
    if not src or not src.exists():
        print("Give the unzipped Gradescope 'Export Evaluations' folder (or set gradescope.evaluations_dir).")
        return 1
    rub = rubric_from_gradescope_export(project, src)
    dest = Path(args.output) if args.output else project.material("rubric")
    if dest.exists() and not args.force:
        print(f"{dest} exists; use --force to overwrite.")
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(banner(f"imported from the Gradescope rubric in {src.name}") + rub.to_markdown(), encoding="utf-8")
    print(f"Wrote {dest} ({len(rub.questions)} questions, {len(rub.all_item_ids)} rubric items).")
    return 0


# ------------------------------------------------------------------------------ status/approve
def cmd_status(args) -> int:
    from autograder.materials import approval_file, approval_status, check_materials, material_label, materials_for

    project = _project(args)
    print(f"Project: {project.title}  ({project.root})" + ("  [exam]" if project.is_exam else ""))
    for name in materials_for(project):
        p = project.material(name)
        print(f"  {material_label(project, name)}: {'present' if p.exists() else 'MISSING'}")
    errors, warnings = check_materials(project)
    for e in errors:
        print(f"  error: {e}")
    for w in warnings:
        print(f"  warning: {w}")
    ok, reasons = approval_status(project)
    if ok:
        import json

        rec = json.loads(approval_file(project).read_text())
        print(f"  approved by {rec['reviewer']} at {rec['approved_at']}")
    elif project.config.grading.require_approval:
        for r in reasons:
            print(f"  not approved (required before grading): {r}")
    else:
        print("  not approved (optional; grading does not need it)")
    g = project.config.grading
    print(f"  AI model: {g.provider} / {g.model} (effort {g.effort})")
    print(f"  grading harshness: {g.harshness}")
    if project.grades_path.exists():
        from autograder.results import GradeStore

        store = GradeStore(project.grades_path)
        n = sum(len(s["questions"]) for s in store.submissions.values())
        from autograder.results import other_harshness, pending_review

        flagged = sum(1 for s in store.submissions.values() for q in s["questions"].values() if pending_review(q))
        print(f"  grades: {len(store.submissions)} submissions, {n} question grades, {flagged} awaiting review")
        other = other_harshness(store.data, g.harshness)
        if other:
            print(f"  {other} of them were graded with another harshness; `autograder grade --force` regrades")
    return 0


def cmd_approve(args) -> int:
    from autograder.materials import approve

    project = _project(args)
    reviewer = args.reviewer or getpass.getuser()
    rub = _rubric(project)
    print(f"Rubric: {len(rub.questions)} questions, {len(rub.all_item_ids)} items, {fmt_pts(rub.total_points)} pts total")
    for w in rub.warnings(project.config.questions):
        print(f"warning: {w}")
    if not args.yes and not _confirm(f"Approve problems.md, solution.md and rubric.md as reviewed by {reviewer}? [y/N] "):
        print("Not approved.")
        return 1
    try:
        approve(project, reviewer)
    except RuntimeError as e:
        print(e)
        return 1
    print("Approved. Grading is unlocked until any of these files changes.")
    return 0


# -------------------------------------------------------------------------------------- roster
def cmd_roster(args) -> int:
    from autograder.roster import section_counts

    project = _project(args)
    subs, selected, missing, sections = _selection(project, args)
    what = "exams" if project.is_exam else "submissions"
    print(f"{what.capitalize()} per section: " + ", ".join(f"{k}: {v}" for k, v in section_counts(subs).items()))
    if sections:
        print(f"Selected sections: {', '.join(sections)}" + (" (+ students without a section)" if args.include_unassigned else ""))
    if project.is_exam:
        if not project.material("students").exists():
            print("materials/students.csv does not exist yet: `autograder prepare` reads the names from the exams.")
        print(f"\n{'Student':34} {'Section':8} {'UID':12}  Exam file")
        for s in selected:
            print(f"{s.display_name[:34]:34} {','.join(s.sections) or '-':8} {','.join(s.uids)[:12] or '-':12}  {s.source}")
    else:
        print(f"\n{'Student':34} {'Section':8} {'Submission':11} {'Late (h)':>8}  PDF")
        for s in selected:
            late = f"{s.lateness_hours:.1f}" if s.lateness_seconds else ""
            print(f"{s.display_name[:34]:34} {','.join(s.sections) or '-':8} {s.submission_id:11} {late:>8}  {'yes' if s.pdf_path else 'MISSING'}")
    print(f"\n{len(selected)} of {len(subs)} {what} selected.")
    if missing:
        print(("No exam: " if project.is_exam else "No submission: ")
              + ", ".join(f"{m.name} ({','.join(m.sections) or '-'})" for m in missing))
    return 0


# --------------------------------------------------------------------------------------- grade
def cmd_grade(args) -> int:
    from autograder.grader import estimate, plan_jobs, run_grading
    from autograder.materials import grading_gate
    from autograder.results import GradeStore

    project = _project(args)
    _use_model(project, args.model)
    if args.harshness:
        project.config.grading.harshness = args.harshness
    ok, reasons = grading_gate(project)
    if not ok:
        print("Cannot grade yet:")
        for r in reasons:
            print(f"  - {r}")
        return 1
    rubric = _rubric(project)
    subs, selected, _, sections = _selection(project, args)
    if not selected:
        print("No submissions match the selection.")
        return 1
    store = GradeStore(project.grades_path, project.title)
    jobs, skipped = plan_jobs(project, rubric, selected, _csv_list(args.questions), store, args.force)
    for s in skipped:
        print(f"skip: {s}")
    print(f"{len(selected)} submissions selected" + (f" (sections {', '.join(sections)})" if sections else "")
          + f"; {len(jobs)} question grades to do. Harshness: {project.config.grading.harshness}.")
    if not jobs:
        print("Nothing to grade (already graded; use --force to regrade).")
        return 0
    est = estimate(project, jobs)
    if est["estimated_cost_usd"] is not None:
        print(f"Estimate with {project.config.grading.model} ({project.config.grading.effort} effort): input ~${est['input_cost_usd']:.2f} "
              f"({est['image_tokens']:,} image tokens) + output ~${est['output_cost_usd']:.2f} "
              f"(guessing ~3,000 thinking/answer tokens per question) = ~${est['estimated_cost_usd']:.2f}. "
              "Actual output varies a lot; the report shows the real cost.")
    if args.dry_run:
        return 0
    if not args.yes and not _confirm("Start grading? [y/N] "):
        return 1
    llm = _llm(project)
    counts = run_grading(project, rubric, jobs, llm, store, workers=args.workers or project.config.grading.workers)
    c = llm.cost()
    print(f"\nDone: {counts['graded']} graded, {counts['flagged']} flagged for review, {counts['errors']} errors."
          + (f" API cost about ${c:.2f}." if c is not None else ""))
    if project.is_exam:
        print("Run `autograder report` to write results/exam_scores.csv and report.html (reviewing the flagged "
              "grades first is optional).")
    else:
        print("Run `autograder report` to look at the grades (reviewing the flagged ones is optional) and "
              "`autograder gradescope upload` to put them on Gradescope.")
    return 0 if counts["errors"] == 0 else 2


# -------------------------------------------------------------------------------------- report
def cmd_report(args) -> int:
    from autograder.report import collect, comparison, write_reports
    from autograder.results import GradeStore

    project = _project(args)
    rubric = _rubric(project)
    if not project.grades_path.exists():
        print("No grades yet. Run `autograder grade`.")
        return 1
    store = GradeStore(project.grades_path)
    subs, selected, _, _ = _selection(project, args)
    rows = collect(project, rubric, store, selected)
    csv_path, html_path = write_reports(project, rubric, store, rows)
    print(f"Wrote {csv_path}\nWrote {html_path}")
    if project.is_exam:
        from autograder.report import exam_table

        table = exam_table(rubric, collect(project, rubric, store, subs), subs)
        incomplete = table["incomplete"]
        print(f"{len(table['rows'])} exam(s) in the score sheet." + (
            f" Not every problem is graded for {len(incomplete)} of them ({', '.join(incomplete[:5])}"
            f"{' …' if len(incomplete) > 5 else ''}); their total is left empty." if incomplete else ""))
    comp = comparison(rubric, rows)
    if comp and comp["total"]:
        t = comp["total"]
        print(f"Compared with scores already on Gradescope: {t['exact']}/{t['n']} totals identical, "
              f"mean |difference| {t['mae']:.2f} pts.")
    return 0


# ----------------------------------------------------------------------------- override/accept
def _find_submission(store, key: str) -> str | None:
    key = key.strip().lower()
    for sid, rec in store.submissions.items():
        if sid == key or any(key in (s.get("email", "").lower(), s.get("name", "").lower()) for s in rec.get("students", [])):
            return sid
    return None


def cmd_override(args) -> int:
    from autograder.results import GradeStore, now

    project = _project(args)
    rubric = _rubric(project)
    store = GradeStore(project.grades_path)
    sid = _find_submission(store, args.student)
    if not sid:
        print(f"No graded submission for {args.student!r}.")
        return 1
    q = rubric.question(args.question)
    if not q:
        print(f"No question {args.question!r} in the rubric.")
        return 1
    res = store.submissions[sid]["questions"].setdefault(args.question, {"status": "graded", "max_points": q.points})
    res["status"] = "graded"
    ov = {"by": args.by or getpass.getuser(), "at": now()}
    if args.items is not None:
        ids = _csv_list(args.items)
        bad = [i for i in ids if q.item(i) is None]
        if bad:
            print(f"Unknown item(s) for Q{q.id}: {', '.join(bad)}. Valid: {', '.join(i.id for i in q.items)}")
            return 1
        ov["applied_item_ids"] = ids
    if args.adjust is not None:
        ov["point_adjustment"] = args.adjust
    if args.comment is not None:
        ov["comment"] = args.comment
    res["override"] = ov
    res["reviewed"] = True
    store.save()
    from autograder.results import effective

    e = effective(res, rubric, q.id)
    print(f"Q{q.id} for submission {sid} is now {fmt_pts(e['score'])}/{fmt_pts(q.points)} (human override).")
    return 0


def cmd_accept(args) -> int:
    from autograder.results import GradeStore, now

    project = _project(args)
    store = GradeStore(project.grades_path)
    sid = _find_submission(store, args.student)
    if not sid:
        print(f"No graded submission for {args.student!r}.")
        return 1
    qids = _csv_list(args.questions) or list(store.submissions[sid]["questions"])
    for qid in qids:
        r = store.submissions[sid]["questions"].get(qid)
        if r:
            r["reviewed"] = True
            r["reviewed_at"] = now()
    store.save()
    print(f"Marked {', '.join('Q' + q for q in qids)} of submission {sid} as reviewed.")
    return 0


# ---------------------------------------------------------------------------------- gradescope
def _gs_client(project: Project):
    from autograder.gradescope import GradescopeClient

    g = project.config.gradescope
    return GradescopeClient(g.base_url, delay=g.request_delay)


def cmd_gs_login(args) -> int:
    from autograder.gradescope import GradescopeError

    project = _project(args)
    client = _gs_client(project)
    try:
        if args.browser:
            client.login_browser()
        else:
            email = os.environ.get("GRADESCOPE_EMAIL") or input("Gradescope email: ").strip()
            password = os.environ.get("GRADESCOPE_PASSWORD") or getpass.getpass("Gradescope password (not stored): ")
            client.login_password(email, password)
    except GradescopeError as e:
        print(f"Login failed: {e}")
        return 1
    print("Logged in." if client.is_logged_in() else "Login finished but Gradescope does not show a session.")
    return 0


def cmd_gs_logout(args) -> int:
    project = _project(args)
    _gs_client(project).logout_local()
    print("Removed the saved Gradescope session.")
    return 0


def cmd_gs_upload(args) -> int:
    from autograder.gradescope import GradescopeError
    from autograder.results import GradeStore
    from autograder.upload import build_plan, execute_plan, save_plan

    project = _project(args)
    if _no_gradescope_for_exams(project):
        return 1
    rubric = _rubric(project)
    store = GradeStore(project.grades_path)
    _, selected, _, sections = _selection(project, args)
    client = _gs_client(project)
    if not client.is_logged_in():
        print("Not logged in to Gradescope. Run `autograder gradescope login` first.")
        return 1
    try:
        rows = build_plan(
            project, client, rubric, store, selected,
            question_ids=_csv_list(args.questions), overwrite=args.overwrite,
            include_flagged=not args.skip_flagged, adjustment_only=args.adjustment_only,
            upload_comments=args.comments,
        )
    except GradescopeError as e:
        print(f"Error: {e}")
        return 1
    plan_path = save_plan(project, rows)
    write = [r for r in rows if r.action == "write"]
    for r in rows:
        if r.action != "write":
            print(f"{r.action:5} {r.student[:30]:30} Q{r.question_id}: {r.reason}")
    print(f"\nPlan: {len(write)} to write, {sum(r.action == 'skip' for r in rows)} skipped, "
          f"{sum(r.action == 'error' for r in rows)} errors. Saved to {plan_path}")
    for r in write[:10]:
        print(f"  write {r.student[:30]:30} Q{r.question_id}: {fmt_pts(r.score)} (Gradescope now: {r.previous_gs_score})")
    if len(write) > 10:
        print(f"  ... and {len(write) - 10} more (see the plan file)")
    if not args.commit:
        print("\nDry run only. Re-run with --commit to write these grades to Gradescope.")
        return 0
    if not write:
        return 0
    if not args.yes and not _confirm(f"Write {len(write)} grades to Gradescope now? [y/N] "):
        return 1
    try:
        counts = execute_plan(project, client, rows)
    except GradescopeError as e:
        print(f"Stopped: {e}")
        return 1
    print(f"\nWritten: {counts['written']}, verified: {counts['verified']}, problems: {counts['failed']}. "
          f"Journal: {project.gradescope_dir / 'upload_journal.jsonl'}")
    return 0 if counts["failed"] == 0 else 2


def cmd_gs_push_rubric(args) -> int:
    from autograder.gradescope import GradescopeError
    from autograder.results import GradeStore
    from autograder.roster import build_roster
    from autograder.upload import push_rubric

    project = _project(args)
    if _no_gradescope_for_exams(project):
        return 1
    rubric = _rubric(project)
    client = _gs_client(project)
    if not client.is_logged_in():
        print("Not logged in to Gradescope. Run `autograder gradescope login` first.")
        return 1
    subs, _ = build_roster(project)
    if args.commit and not args.yes and not _confirm("Create the missing rubric items on Gradescope? [y/N] "):
        return 1
    try:
        actions = push_rubric(project, client, rubric, GradeStore(project.grades_path), subs, commit=args.commit)
    except GradescopeError as e:
        print(f"Error: {e}")
        return 1
    for a in actions or ["Gradescope already has every rubric item."]:
        print(a)
    if not args.commit and actions:
        print("\nDry run only. Re-run with --commit to create these items.")
    return 0


# ------------------------------------------------------------------------------------ one-click
def cmd_run(args) -> int:
    """One-Click Grading: materials -> grade -> report -> upload, without human review."""
    from autograder.gradescope import GradescopeError
    from autograder.llm import LLMError
    from autograder.oneclick import OneClickError, OneClickOptions, run_one_click, select

    project = _project(args)
    _use_model(project, args.model)
    _use_model(project, args.materials_model, "prepare")
    if args.harshness:
        project.config.grading.harshness = args.harshness
    if project.is_exam:
        args.no_upload = True
    opts = OneClickOptions(
        sections=_csv_list(args.sections) if args.sections else None, include_unassigned=args.include_unassigned,
        students=_csv_list(args.students), questions=_csv_list(args.questions), workers=args.workers,
        upload=not args.no_upload, upload_comments=args.comments, overwrite=args.overwrite,
        create_rubric_items=not args.no_create_rubric_items, adjustment_only=args.adjustment_only,
        no_answer=args.no_answer,
    )
    try:
        _, selected = select(project, opts)
    except ValueError as e:  # exam: no answers yet
        print(f"Error: {e}")
        return 1
    if not selected:
        print("No submissions match the selection.")
        return 1
    client = None
    if opts.upload:
        if not project.config.gradescope.course_id:
            print("Uploading needs gradescope.course_id in autograder.yaml. Set it, or add --no-upload.")
            return 1
        client = _gs_client(project)
        if not client.is_logged_in():
            print("Not logged in to Gradescope. Run `autograder gradescope login` first, or add --no-upload.")
            return 1
    g = project.config.grading
    print(f"One-Click Grading: {len(selected)} {'exam' if project.is_exam else 'submission'}(s), graded by {g.model}, harshness {g.harshness}"
          + (f"; materials written by {g.prepare_model}." if g.prepare_model else "."))
    if project.is_exam:
        print("Materials that are missing are created (with the students' names), every selected problem is graded, "
              "nothing is reviewed by a human, and the scores are written to results/exam_scores.csv.")
    else:
        print("Materials that are missing are created, every selected question is graded, nothing is reviewed by a "
              "human" + (", and the grades are written to Gradescope." if opts.upload else ". Nothing is uploaded."))
    if not args.yes and not _confirm("Start? [y/N] "):
        return 1
    llm = _llm(project)
    prep_llm = _llm(project, purpose="prepare") if project.config.grading.prepare_model else None
    try:
        res = run_one_click(project, llm, opts, gs_client=client, prepare_llm=prep_llm)
    except (OneClickError, LLMError, GradescopeError, RuntimeError) as e:
        print(f"Error: {e}")
        for x in [x for x in (prep_llm, llm) if x is not None and x.usage.requests]:
            c = x.cost()
            print(f"API usage ({x.model}): {x.usage.requests} requests" + (f", about ${c:.2f}" if c is not None else ""))
        return 1
    up = res["steps"].get("upload")
    if project.is_exam and res["steps"].get("report"):
        print(f"Scores: {res['steps']['report']['csv']}")
    return 0 if not up or up.get("failed", 0) == 0 else 2


# ----------------------------------------------------------------------------------------- gui
def cmd_gui(args) -> int:
    from autograder.gui import serve

    return serve(workspace=args.workspace, port=args.port, open_browser=not args.no_browser)


# ---------------------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="autograder", description="AI-assisted grading of Gradescope homework and scanned exams.")
    p.add_argument("-p", "--project", default=".", help="project folder (default: current folder)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_selection(sp, students=True):
        sp.add_argument("--sections", help="comma-separated sections to include, e.g. A,C")
        sp.add_argument("--include-unassigned", action="store_true", help="also include students without a section")
        if students:
            sp.add_argument("--students", help="comma-separated emails, names or submission ids")

    sp = sub.add_parser("init", help="create a project for one assignment")
    sp.add_argument("dir")
    sp.add_argument("--scores-csv", help="Gradescope 'Download Grades' CSV")
    sp.add_argument("--submissions-dir", help="Gradescope 'Export Submissions' folder or .zip")
    sp.add_argument("--evaluations-dir", help="Gradescope 'Export Evaluations' folder or .zip (optional)")
    sp.add_argument("--course-id", type=int, help="Gradescope course id (from the course URL)")
    sp.add_argument("--assignment-id", type=int)
    sp.add_argument("--course", help='e.g. "PHYS 580"')
    sp.add_argument("--assignment", help='e.g. "Homework 3"')
    sp.add_argument("--level", choices=["undergraduate", "graduate"], default="graduate")
    sp.add_argument("--scoring", choices=["negative", "positive"], default="negative")
    sp.add_argument("--problems", nargs="*", help="problem statement file(s)")
    sp.add_argument("--solutions", nargs="*", help="solution file(s), optional")
    sp.add_argument("--rubric", nargs="*", help="rubric file(s), optional")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--model", help="grading model (id or short name, e.g. opus, sonnet, astra); default Claude Opus 5.5")
    sp.add_argument("--points", type=float, default=None,
                    help="points for every problem when Gradescope set none; default: set them after `prepare`")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("init-exam", help="create an exam project: scanned answers in, exam_scores.csv out",
                        description="Exam mode: grade scanned exams like homework, but write the scores to "
                                    "results/exam_scores.csv (name, section, UID, each problem, total) instead of "
                                    "uploading them to Gradescope. Only --exam and --answers are needed.")
    sp.add_argument("dir")
    sp.add_argument("--exam", nargs="+", required=True, help="the exam itself (PDF, images, LaTeX, Markdown or text)")
    sp.add_argument("--answers", required=True,
                    help="the students' answers: a folder or .zip with one PDF per student, or one PDF of every exam "
                         "(then give --pages-per-exam)")
    sp.add_argument("--pages-per-exam", type=int, help="pages per student when --answers is one combined PDF")
    sp.add_argument("--students", nargs="*", help="class list CSV (name, UID, section), optional")
    sp.add_argument("--solutions", nargs="*", help="solution file(s), optional")
    sp.add_argument("--rubric", nargs="*", help="rubric file(s), optional")
    sp.add_argument("--course", help='e.g. "PHYS 580"')
    sp.add_argument("--name", help='the exam\'s name, e.g. "Midterm 1"')
    sp.add_argument("--level", choices=["undergraduate", "graduate"], default="graduate")
    sp.add_argument("--scoring", choices=["negative", "positive"], default="negative")
    sp.add_argument("--points", type=float, default=None, help="points for every problem whose points the exam does not print; default: set them after `prepare`")
    sp.add_argument("--model", help="grading model (id or short name); default Claude Opus 5.5")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_init_exam)

    sp = sub.add_parser("points", help="show or set how many points each problem is worth",
                        description="Show the problems' points, or set them: `autograder points 20` (every problem) "
                                    "or `autograder points 1=25 2=15`. rubric.md and the existing grades are rescaled "
                                    "to match. Set the same values in Gradescope's Edit Outline before uploading.")
    sp.add_argument("values", nargs="*", help="N for every problem, or <id>=<points> for one")
    sp.set_defaults(func=cmd_points)

    sp = sub.add_parser("model", aliases=["models"], help="list the AI models by tier; show or set the ones this homework uses",
                        description="Without arguments: the models of each provider from the most capable tier to "
                                    "the cheapest, with prices, and which ones this homework uses. `autograder model "
                                    "sonnet` sets the grading model; `--materials fable` the model that writes the "
                                    "materials (`--materials same` = the grading model).")
    sp.add_argument("name", nargs="?", help="grading model: an id or a short name (opus, sonnet, haiku, astra, neon, spark, ...)")
    sp.add_argument("--materials", help="model that writes problems/solution/rubric (same = the grading model)")
    sp.set_defaults(func=cmd_model)

    sp = sub.add_parser("prepare", help="create problems.md, solution.md and rubric.md (AI fills in what is missing)")
    sp.add_argument("--regenerate", help="comma-separated materials to redo: problems,solution,rubric (exams: also students)")
    sp.add_argument("--model", help="model for this run only (id or short name, e.g. fable); default: the materials model")
    sp.set_defaults(func=cmd_prepare)

    sp = sub.add_parser("import-rubric", help="turn Gradescope's existing rubric (Export Evaluations) into rubric.md")
    sp.add_argument("evaluations_dir", nargs="?")
    sp.add_argument("-o", "--output", help="where to write (default materials/rubric.md)")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_import_rubric)

    sub.add_parser("status", help="show materials, approval and grading progress").set_defaults(func=cmd_status)

    sp = sub.add_parser("approve", help="record that a human reviewed the materials (optional, unless grading.require_approval)")
    sp.add_argument("--reviewer")
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(func=cmd_approve)

    sp = sub.add_parser("roster", help="list submissions and sections")
    add_selection(sp)
    sp.set_defaults(func=cmd_roster)

    sp = sub.add_parser("grade", help="grade the selected submissions with the AI")
    add_selection(sp)
    sp.add_argument("--questions", help="comma-separated question ids (default: all)")
    sp.add_argument("--force", action="store_true", help="regrade questions that already have a grade")
    sp.add_argument("--workers", type=int)
    sp.add_argument("--dry-run", action="store_true", help="show what would be graded and a cost estimate")
    sp.add_argument("--model", help="model for this run only (id or short name, e.g. sonnet); default: the grading model")
    _add_harshness(sp)
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(func=cmd_grade)

    sp = sub.add_parser("report", help="write results/grades.csv and results/report.html")
    add_selection(sp)
    sp.set_defaults(func=cmd_report)

    sp = sub.add_parser("override", help="set a grade by hand (replaces the AI's choice)")
    sp.add_argument("student", help="email, name or submission id")
    sp.add_argument("question")
    sp.add_argument("--items", help="comma-separated rubric item ids to apply (empty string = none)")
    sp.add_argument("--adjust", type=float, help="point adjustment")
    sp.add_argument("--comment")
    sp.add_argument("--by")
    sp.set_defaults(func=cmd_override)

    sp = sub.add_parser("accept", help="mark flagged AI grades as reviewed and OK to upload")
    sp.add_argument("student", help="email, name or submission id")
    sp.add_argument("--questions", help="comma-separated question ids (default: all)")
    sp.set_defaults(func=cmd_accept)

    sp = sub.add_parser("run", help="One-Click Grading: create materials, grade, report and upload, with no review")
    add_selection(sp)
    sp.add_argument("--questions", help="comma-separated question ids (default: all)")
    sp.add_argument("--workers", type=int)
    sp.add_argument("--no-upload", action="store_true", help="stop after the report; write nothing to Gradescope")
    sp.add_argument("--overwrite", action="store_true", help="replace grades that already exist on Gradescope")
    sp.add_argument("--no-create-rubric-items", action="store_true",
                    help="do not add rubric.md items that are missing on Gradescope (those grades are then not uploaded)")
    sp.add_argument("--adjustment-only", action="store_true", help="use point adjustments + comments instead of rubric items")
    sp.add_argument("--no-answer", choices=["full", "hold"],
                    help="where the AI found no answer: full = give full score, hold = leave it for you (not uploaded); "
                         "default: grading.one_click_no_answer (full)")
    sp.add_argument("--model", help="grading model for this run only (id or short name)")
    _add_harshness(sp)
    sp.add_argument("--materials-model", help="model that writes missing materials, for this run only")
    sp.add_argument("--comments", dest="comments", action="store_true", default=None, help="post comments to students")
    sp.add_argument("--no-comments", dest="comments", action="store_false", help="do not post comments")
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("gui", help="open the graphical interface in your web browser")
    sp.add_argument("--workspace", help="folder that holds your homework projects (default: ./homeworks next to AutoGrader)")
    sp.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: a free one)")
    sp.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    sp.set_defaults(func=cmd_gui)

    gs = sub.add_parser("gradescope", help="Gradescope login and upload").add_subparsers(dest="gs_cmd", required=True)
    sp = gs.add_parser("login", help="log in and keep the session cookie")
    sp.add_argument("--browser", action="store_true", help="log in through a browser window (school SSO)")
    sp.set_defaults(func=cmd_gs_login)
    gs.add_parser("logout", help="forget the saved session").set_defaults(func=cmd_gs_logout)
    sp = gs.add_parser("upload", help="upload grades (dry run unless --commit)")
    add_selection(sp)
    sp.add_argument("--questions")
    sp.add_argument("--commit", action="store_true", help="actually write to Gradescope")
    sp.add_argument("--overwrite", action="store_true", help="replace grades that already exist on Gradescope")
    sp.add_argument("--skip-flagged", action="store_true",
                    help="leave out grades the AI flagged for review and nobody has accepted or changed yet")
    sp.add_argument("--include-flagged", action="store_true", help=argparse.SUPPRESS)  # the default now
    sp.add_argument("--comments", dest="comments", action="store_true", default=None,
                    help="post the comments to students (default: gradescope.upload_comments in autograder.yaml)")
    sp.add_argument("--no-comments", dest="comments", action="store_false",
                    help="do not post comments; comments already on Gradescope are left as they are")
    sp.add_argument("--adjustment-only", action="store_true", help="use point adjustments + comments instead of rubric items")
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(func=cmd_gs_upload)
    sp = gs.add_parser("push-rubric", help="create rubric.md items that are missing on Gradescope (dry run unless --commit)")
    sp.add_argument("--commit", action="store_true")
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(func=cmd_gs_push_rubric)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except FileNotFoundError as e:
        print(f"Error: {e}")
        return 1
    except ValueError as e:  # e.g. an exam whose answers are not set or not readable
        from autograder.exam import ExamError

        if not isinstance(e, ExamError):
            raise
        print(f"Error: {e}")
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted. Progress so far is saved; re-run the same command to continue.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
