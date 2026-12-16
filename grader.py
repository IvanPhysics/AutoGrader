"""Step 2-3: grade the selected submissions question by question and record the results."""

from __future__ import annotations

import concurrent.futures as cf
from dataclasses import dataclass
from typing import Callable

from autograder import prompts
from autograder.config import LatePolicy, Project
from autograder.llm import LLMBase, LLMError, Usage, image_block
from autograder.materials import course_desc, outline_text, words
from autograder.pdf import (
    PageInfo,
    analyze_and_render,
    estimate_image_tokens,
    has_student_tags,
    save_auto_tags,
    select_pages,
)
from autograder.results import GradeStore, now
from autograder.roster import Submission
from autograder.rubric import (
    Rubric,
    RubricQuestion,
    compute_score,
    fmt_pts,
    full_score_grade,
    normalize_applied,
    sha256_file,
)

MAX_IMAGES_PER_REQUEST = 100


@dataclass
class Job:
    submission: Submission
    question: RubricQuestion


def late_adjustment(policy: LatePolicy, lateness_hours: float, points: float) -> tuple[float, str]:
    if not policy.enabled or lateness_hours <= 0:
        return 0.0, ""
    rule = None
    for r in sorted(policy.rules, key=lambda r: r.after_hours):
        if lateness_hours > r.after_hours:
            rule = r
    if rule is None:
        return 0.0, ""
    return -round(rule.penalty_fraction * points, 2), rule.comment


def build_system(project: Project, rubric: Rubric) -> list[dict]:
    scoring = {q.scoring for q in rubric.questions}
    if scoring == {"negative"}:
        sentence = "Scoring is negative: the student starts at full points and each applied item deducts its points."
    elif scoring == {"positive"}:
        sentence = "Scoring is positive: the student earns the points of each applied item."
    else:
        sentence = "Each question states whether its scoring is negative (deductions) or positive (credit)."
    text = prompts.GRADER_SYSTEM.format(
        course_desc=course_desc(project),
        mode_note=words(project)["mode_note"],
        scoring_sentence=sentence,
        harshness_rules=prompts.HARSHNESS_RULES[project.config.grading.harshness],
        problems=project.material("problems").read_text(encoding="utf-8"),
        solution=project.material("solution").read_text(encoding="utf-8"),
        rubric=project.material("rubric").read_text(encoding="utf-8"),
    )
    # Stable prefix shared by every request -> cache it.
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def page_label(p: PageInfo) -> str:
    if p.tags:
        tags = "student tagged question(s) " + ", ".join(p.tags)
    elif p.auto_tags:
        tags = "AutoGrader found question(s) " + ", ".join(p.auto_tags)
    elif p.tags is None:
        tags = "no tag information"
    else:
        tags = "student tagged no question"
    return f"[Page {p.number} - {tags}]"


def build_content(job: Job, pages: list[PageInfo], scope: str, max_images: int = MAX_IMAGES_PER_REQUEST) -> list[dict]:
    q = job.question
    where = {
        "assigned": "These are the pages the student tagged for this question on Gradescope.",
        "auto-tagged": "These are the pages on which AutoGrader found work for this question (the student did not tag pages).",
    }.get(scope, "These are all pages of the submission (page tags for this question were missing or unreliable).")
    blocks: list[dict] = [
        {
            "type": "text",
            "text": f"Submission {submission_label(job.submission)}. {where}",
        }
    ]
    for p in pages[:max_images]:
        blocks.append({"type": "text", "text": page_label(p)})
        blocks.append(image_block(p.image))
    blocks.append(
        {
            "type": "text",
            "text": (
                f"Grade Question {q.id} ({q.title}, {fmt_pts(q.points)} pts, {q.scoring} scoring) only.\n"
                f"Its rubric items:\n{q.describe()}\n"
                "Return the JSON result."
            ),
        }
    )
    return blocks


def grade_job(
    job: Job,
    pages: list[PageInfo],
    llm: LLMBase,
    system: list[dict],
    schema: dict,
    project: Project,
    rubric_hash: str,
) -> tuple[dict, Usage]:
    q = job.question
    cfg = project.config
    selected, scope = select_pages(pages, q.id, cfg.grading.page_routing)
    if not selected:
        return {
            "status": "error",
            "error": "no readable pages in the submission",
            "needs_review": True,
            "review_reason": "no readable pages",
            "graded_at": now(),
        }, Usage()

    total_usage = Usage()
    tag = f"grade_{job.submission.submission_id}_Q{q.id}"
    limit = min(MAX_IMAGES_PER_REQUEST, getattr(llm, "max_images", MAX_IMAGES_PER_REQUEST))
    data, usage = llm.json(system, build_content(job, selected, scope, limit), schema, max_tokens=64000, tag=tag)
    total_usage.add(usage)
    reasons: list[str] = []

    not_found = not data.get("answer_found", True)
    if (not_found or data.get("more_pages_needed")) and scope != "all":
        # Wrong or incomplete page tags: look at everything.
        all_pages, _ = select_pages(pages, q.id, "all")
        if len(all_pages) > len(selected):
            why = "answer not on" if not_found else "answer continued past"
            reasons.append(f"{why} the {scope} pages; graded from all pages")
            selected, scope = all_pages, "all"
            data, usage = llm.json(system, build_content(job, selected, scope, limit), schema, max_tokens=64000, tag=tag + "_all")
            total_usage.add(usage)

    raw_ids = list(data.get("applied_item_ids", []))
    ids = normalize_applied(q, raw_ids)
    foreign = [i for i in raw_ids if q.item(i) is None]
    if foreign:
        reasons.append(f"model chose items from another question ({', '.join(foreign)}); ignored")

    adj = float(data.get("point_adjustment") or 0.0)
    adj = max(-q.points, min(q.points, adj))
    adjustment_reason = data.get("adjustment_reason", "")
    late_adj, late_comment = late_adjustment(cfg.late_policy, job.submission.lateness_hours, q.points)
    confidence = max(0.0, min(1.0, float(data.get("confidence") or 0.0)))
    answer_found = bool(data.get("answer_found", True))

    if data.get("needs_human_review"):
        reasons.append(data.get("review_reason") or "flagged by the grader")
    if confidence < cfg.grading.review_confidence_threshold:
        reasons.append(f"low confidence ({confidence:.2f})")
    if not answer_found:
        # No answer is worth nothing. Under negative scoring "no deductions" would mean full marks.
        reasons.append("answer not found in the submission")
        ids = []
        adj = -q.points if q.scoring == "negative" else 0.0
        adjustment_reason = "No answer to this question was found in the submission."
    elif cfg.grading.harshness == "angelic" and data.get("final_answers_correct"):
        # Angelic: a correct answer is worth full points, whatever else the model ticked.
        if compute_score(q, ids, adj) < q.points - 1e-9:
            reasons.append("every final answer is correct, so full points (Angelic), but the AI had also taken points off")
        ids, adj = full_score_grade(q)
        adjustment_reason = "Every final answer is correct (Angelic grading)." if adj else ""
    if not ids and abs(adj) < 1e-9 and answer_found:
        reasons.append("no rubric item applied")
    if abs(adj) > 1e-9 and answer_found:
        reasons.append(f"point adjustment {adj:+g}: {adjustment_reason}".strip())

    result = {
        "status": "graded",
        "applied_item_ids": ids,
        "point_adjustment": adj,
        "adjustment_reason": adjustment_reason,
        "late_adjustment": late_adj,
        "late_comment": late_comment,
        "score": compute_score(q, ids, adj + late_adj),
        "max_points": q.points,
        "comment": (data.get("comment_to_student") or "").strip(),
        "answer_found": answer_found,
        "confidence": round(confidence, 3),
        "needs_review": bool(reasons),
        "review_reason": "; ".join(dict.fromkeys(r for r in reasons if r)),
        "evidence": data.get("evidence", []),
        "pages_used": [p.number for p in selected],
        "page_scope": scope,
        "model": llm.model,
        "harshness": cfg.grading.harshness,
        "graded_at": now(),
        "rubric_sha256": rubric_hash,
        "override": None,
        "usage": total_usage.to_dict(),
    }
    return result, total_usage


def plan_jobs(
    project: Project,
    rubric: Rubric,
    submissions: list[Submission],
    question_ids: list[str] | None,
    store: GradeStore,
    force: bool,
) -> tuple[list[Job], list[str]]:
    questions = [q for q in rubric.questions if not question_ids or q.id in question_ids]
    unknown = sorted(set(question_ids or []) - {q.id for q in rubric.questions})
    if unknown:
        raise ValueError(f"unknown question id(s): {', '.join(unknown)}")
    jobs, skipped = [], []
    for sub in submissions:
        if sub.pdf_path is None:
            skipped.append(f"{sub.display_name}: no PDF in the export")
            continue
        for q in questions:
            prev = store.get(sub.submission_id, q.id)
            if prev and prev.get("status") == "graded" and not force:
                continue
            jobs.append(Job(sub, q))
    return jobs, skipped


def prepare_pages(project: Project, sub: Submission) -> list[PageInfo]:
    from autograder.exam import drops_cover

    g = project.config.grading
    return analyze_and_render(sub.pdf_path, project.pages_dir / sub.submission_id, g.max_image_px, g.jpeg_quality,
                              drop_cover=drops_cover(project))


def needs_auto_tags(project: Project, pages: list[PageInfo]) -> bool:
    return (
        project.config.grading.page_routing == "assigned"
        and not has_student_tags(pages)
        and not any(p.auto_tags is not None for p in pages if p.kind == "content")
    )


def submission_label(sub: Submission) -> str:
    """The submission as named in a grading request: Gradescope's number, or an exam's anonymous token."""
    if sub.kind == "exam":
        from autograder.exam import anon_label

        return anon_label(sub.submission_id)
    return sub.submission_id


def auto_tag(project: Project, sub: Submission, pages: list[PageInfo], llm: LLMBase) -> tuple[list[PageInfo], Usage]:
    """One low-resolution pass that maps pages to questions for a submission without page tags."""
    from autograder.exam import drops_cover

    small = analyze_and_render(sub.pdf_path, project.pages_dir / sub.submission_id / "small", 900, 70,
                               drop_cover=drops_cover(project))
    limit = min(MAX_IMAGES_PER_REQUEST, getattr(llm, "max_images", MAX_IMAGES_PER_REQUEST))
    content = [p for p in small if p.kind == "content"][:limit]
    blocks: list[dict] = []
    for p in content:
        blocks += [{"type": "text", "text": f"[Page {p.number}]"}, image_block(p.image)]
    blocks.append({"type": "text", "text": "List the questions on each page."})
    w = words(project)
    system = prompts.TAG_PAGES.format(course_desc=course_desc(project), outline=outline_text(project),
                                      work=w["work"], untagged=w["untagged"])
    data, usage = llm.json(system, blocks, prompts.TAG_SCHEMA, max_tokens=8000, effort="low",
                           tag=f"tag_{sub.submission_id}")
    valid = {q.id for q in project.config.questions}
    tags = {int(e["page"]): [q for q in e.get("questions", []) if not valid or q in valid] for e in data.get("pages", [])}
    save_auto_tags(project.pages_dir / sub.submission_id, tags)
    return prepare_pages(project, sub), usage


def estimate(project: Project, jobs: list[Job]) -> dict:
    """Rough token/cost estimate without calling the API."""
    from autograder.llm import PRICES

    pages_cache: dict[str, list[PageInfo]] = {}
    tagged: set[str] = set()
    image_tokens = 0
    for job in jobs:
        sid = job.submission.submission_id
        if sid not in pages_cache:
            pages_cache[sid] = prepare_pages(project, job.submission)
        pages = pages_cache[sid]
        if needs_auto_tags(project, pages):
            # before tagging every page would be sent; assume about 1.5 questions' worth of pages each
            content = [p for p in pages if p.kind == "content"]
            share = 1.5 / max(len(project.config.questions), 1)
            image_tokens += int(sum(estimate_image_tokens(p) for p in content) * share)
            if sid not in tagged:
                tagged.add(sid)
                image_tokens += len(content) * 900 * 700 // 750
            continue
        sel, _ = select_pages(pages, job.question.id, project.config.grading.page_routing)
        image_tokens += sum(estimate_image_tokens(p) for p in sel)
    system_tokens = sum(
        len(project.material(n).read_text(encoding="utf-8")) for n in ("problems", "solution", "rubric")
    ) // 3 + 1500
    out_tokens = 3000 * len(jobs)  # adaptive thinking + JSON answer; a rough guess
    model = project.config.grading.model
    p = PRICES.get(model)
    input_cost = output_cost = None
    if p:
        input_cost = (image_tokens * p[0] + system_tokens * (p[2] + p[3] * max(len(jobs) - 1, 0))) / 1e6
        output_cost = out_tokens * p[1] / 1e6
    return {
        "jobs": len(jobs),
        "submissions": len(pages_cache),
        "image_tokens": image_tokens,
        "output_tokens_guess": out_tokens,
        "input_cost_usd": input_cost,
        "output_cost_usd": output_cost,
        "estimated_cost_usd": None if p is None else input_cost + output_cost,
    }


def run_grading(
    project: Project,
    rubric: Rubric,
    jobs: list[Job],
    llm: LLMBase,
    store: GradeStore,
    workers: int = 4,
    progress: Callable[[str], None] = print,
    cancel=None,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict:
    """Grade `jobs`. `cancel` (a threading.Event) stops before the next question; finished grades
    are kept. `on_progress(done, total)` is called after every question."""
    system = build_system(project, rubric)
    schema = prompts.grading_schema(rubric.all_item_ids, project.config.grading.harshness)
    rubric_hash = sha256_file(project.material("rubric"))
    pages_cache: dict[str, list[PageInfo]] = {}

    # Render pages up front (single-threaded, cached on disk).
    for job in jobs:
        sid = job.submission.submission_id
        if sid not in pages_cache:
            pages_cache[sid] = prepare_pages(project, job.submission)

    # Submissions whose pages the student never tagged: find the questions on each page first.
    subs_by_id = {job.submission.submission_id: job.submission for job in jobs}
    for sid, sub in subs_by_id.items():
        if cancel is not None and cancel.is_set():
            break
        if needs_auto_tags(project, pages_cache[sid]):
            progress(f"{sub.display_name}: no page tags on Gradescope; locating the questions on each page ...")
            try:
                pages_cache[sid], usage = auto_tag(project, sub, pages_cache[sid], llm)
                store.add_usage(llm.model, usage.to_dict())
            except LLMError as e:  # not saved, so the next run tries again
                progress(f"  could not tag pages ({e}); every page will be sent for each question")

    counts = {"graded": 0, "errors": 0, "flagged": 0, "cancelled": 0}
    progress(f"Grading harshness: {project.config.grading.harshness.capitalize()}")

    def work(job: Job):
        if cancel is not None and cancel.is_set():
            return job, None, Usage()
        try:
            res, usage = grade_job(
                job, pages_cache[job.submission.submission_id], llm, system, schema, project, rubric_hash
            )
        except LLMError as e:
            res, usage = {
                "status": "error",
                "error": str(e),
                "needs_review": True,
                "review_reason": f"grading failed: {e}",
                "graded_at": now(),
            }, Usage()
        return job, res, usage

    total = len(jobs)
    done = 0
    # Grade the first job alone so the shared system prompt is cached before the parallel burst.
    ordered = list(jobs)
    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = []
        if ordered:
            first = ordered.pop(0)
            futures.append(pool.submit(work, first))
            cf.wait(futures)
        futures += [pool.submit(work, j) for j in ordered]
        for fut in cf.as_completed(futures):
            job, res, usage = fut.result()
            done += 1
            if on_progress:
                on_progress(done, total)
            if res is None:
                counts["cancelled"] += 1
                continue
            store.put(job.submission, job.question.id, res)
            if usage.requests:
                store.add_usage(llm.model, usage.to_dict())
            if res["status"] == "graded":
                counts["graded"] += 1
                flag = "  [REVIEW: " + res["review_reason"] + "]" if res.get("needs_review") else ""
                counts["flagged"] += bool(res.get("needs_review"))
                progress(
                    f"[{done}/{total}] {job.submission.display_name} Q{job.question.id}: "
                    f"{fmt_pts(res['score'])}/{fmt_pts(job.question.points)}{flag}"
                )
            else:
                counts["errors"] += 1
                progress(f"[{done}/{total}] {job.submission.display_name} Q{job.question.id}: ERROR {res.get('error')}")
    return counts
