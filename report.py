"""Human review outputs: ``results/grades.csv`` and a self-contained ``results/report.html``.
If the Gradescope grades CSV already contains scores (e.g. a TA graded the assignment), the report
also compares AutoGrader with those scores.

Exam mode writes ``results/exam_scores.csv`` instead of grades.csv: Name, Section, UID, one column
per problem and the exam total (:func:`write_exam_csv`)."""

from __future__ import annotations

import csv
import html
import os
from pathlib import Path

from autograder.config import Project
from autograder.llm import Usage
from autograder.results import GradeStore, effective, pending_review
from autograder.roster import Submission
from autograder.rubric import Rubric, fmt_pts


def collect(project: Project, rubric: Rubric, store: GradeStore, submissions: list[Submission]) -> list[dict]:
    rows = []
    for sub in submissions:
        rec = store.submissions.get(sub.submission_id)
        if not rec:
            continue
        qs = {}
        for q in rubric.questions:
            r = rec["questions"].get(q.id)
            if r is None:
                continue
            e = effective(r, rubric, q.id) if r.get("status") == "graded" else None
            qs[q.id] = {"raw": r, "eff": e}
        if not qs:
            continue
        graded = [v["eff"] for v in qs.values() if v["eff"]]
        complete = len(graded) == len(rubric.questions)
        rows.append(
            {
                "sub": sub,
                "q": qs,
                "total": sum(e["score"] for e in graded) if graded else None,
                "complete": complete,
                "flagged": any(pending_review(v["raw"]) for v in qs.values()),
            }
        )
    return rows


def write_csv(project: Project, rubric: Rubric, rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            ["Name", "SID", "Email", "Sections", "Submission ID", "Total Score", "Max Points"]
            + [f"{q.id}: {q.title} ({fmt_pts(q.points)} pts)" for q in rubric.questions]
            + ["Needs Review", "Review Notes"]
        )
        for row in rows:
            sub: Submission = row["sub"]
            notes = [
                f"Q{qid}: {v['raw'].get('review_reason') or v['raw'].get('error')}"
                for qid, v in row["q"].items()
                if pending_review(v["raw"])
            ]
            for st in sub.students or [None]:
                w.writerow(
                    [
                        st.name if st else "",
                        st.sid if st else "",
                        st.email if st else "",
                        ";".join(sub.sections),
                        sub.submission_id,
                        fmt_pts(row["total"]) if row["total"] is not None else "",
                        fmt_pts(rubric.total_points),
                    ]
                    + [
                        fmt_pts(row["q"][q.id]["eff"]["score"]) if row["q"].get(q.id, {}).get("eff") else ""
                        for q in rubric.questions
                    ]
                    + ["yes" if row["flagged"] else "", " | ".join(notes)]
                )


def csv_path(project: Project) -> Path:
    """The CSV `report` writes: results/exam_scores.csv for an exam, results/grades.csv otherwise."""
    return project.results_dir / ("exam_scores.csv" if project.is_exam else "grades.csv")


def exam_table(rubric: Rubric, rows: list[dict], exams: list[Submission] | None = None) -> dict:
    """The exam score sheet: {"header": [...], "rows": [[...]], "incomplete": [names]}. One row per
    exam, ordered by section and then name. A problem without a usable grade is left empty, and so
    is the total of an exam that is not completely graded, so no partial sum passes for a score.
    ``exams``: every exam, so that those with no grade at all get a (blank) row too."""
    header = ["Name", "Section", "UID"] + [f"Q{q.id} ({fmt_pts(q.points)} pts)" for q in rubric.questions] \
        + [f"Total ({fmt_pts(rubric.total_points)} pts)"]
    seen = {row["sub"].submission_id for row in rows}
    rows = list(rows) + [{"sub": s, "q": {}, "total": None} for s in exams or [] if s.submission_id not in seen]
    out, incomplete = [], []
    for row in rows:
        sub: Submission = row["sub"]
        st = sub.students[0] if sub.students else None
        name = st.name if st and st.name else f"(unidentified: {sub.submission_id})"
        cells = [fmt_pts(row["q"][q.id]["eff"]["score"]) if row["q"].get(q.id, {}).get("eff") else "" for q in rubric.questions]
        complete = all(cells)
        if not complete:
            incomplete.append(name)
        out.append([name, ";".join(sub.sections), st.sid if st else ""] + cells
                   + [fmt_pts(row["total"]) if complete and row["total"] is not None else ""])
    out.sort(key=lambda r: (r[1] == "", r[1].lower(), r[0].startswith("(unidentified"), r[0].lower()))
    return {"header": header, "rows": out, "incomplete": incomplete}


def write_exam_csv(project: Project, rubric: Rubric, rows: list[dict], path: Path,
                   exams: list[Submission] | None = None) -> dict:
    table = exam_table(rubric, rows, exams)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(table["header"])
        w.writerows(table["rows"])
    return table


def write_reports(project: Project, rubric: Rubric, store: GradeStore, rows: list[dict]) -> tuple[Path, Path]:
    """The CSV (grades.csv, or exam_scores.csv for an exam) and report.html. Returns their paths.
    An exam's score sheet always lists every exam, whatever ``rows`` were selected for the report."""
    out_csv, out_html = csv_path(project), project.results_dir / "report.html"
    if project.is_exam:
        from autograder.roster import build_roster

        exams = build_roster(project)[0]
        write_exam_csv(project, rubric, collect(project, rubric, store, exams), out_csv, exams)
    else:
        write_csv(project, rubric, rows, out_csv)
    write_html(project, rubric, store, rows, out_html)
    return out_csv, out_html


def comparison(rubric: Rubric, rows: list[dict]) -> dict | None:
    """Agreement with scores already on Gradescope (only when they exist)."""
    per_q = {q.id: [] for q in rubric.questions}
    totals = []
    for row in rows:
        ex = row["sub"].existing_scores
        if not ex or all(v is None for v in ex.values()):
            continue
        tsum, asum, full = 0.0, 0.0, True
        for q in rubric.questions:
            e = row["q"].get(q.id, {}).get("eff")
            ta = ex.get(q.id)
            if e is None or ta is None:
                full = False
                continue
            per_q[q.id].append((e["score"], ta))
            tsum += ta
            asum += e["score"]
        if full:
            totals.append((asum, tsum))
    if not any(per_q.values()):
        return None

    def stats(pairs):
        if not pairs:
            return None
        diffs = [a - t for a, t in pairs]
        return {
            "n": len(pairs),
            "exact": sum(1 for d in diffs if abs(d) < 1e-6),
            "mae": sum(abs(d) for d in diffs) / len(diffs),
            "bias": sum(diffs) / len(diffs),
        }

    return {"questions": {qid: stats(p) for qid, p in per_q.items()}, "total": stats(totals)}


CSS = """
:root{--bg:#fff;--fg:#1d1d1f;--muted:#6b6b70;--line:#e3e3e6;--card:#f7f7f8;--warn:#b25000;--warnbg:#fff4e5;
--bad:#b3261e;--badbg:#fdecea;--good:#1b7f3b;--goodbg:#e8f5ec;--accent:#2457c5}
@media (prefers-color-scheme: dark){:root{--bg:#141416;--fg:#ececee;--muted:#a0a0a8;--line:#2c2c31;--card:#1c1c20;
--warn:#ffb15c;--warnbg:#3a2a12;--bad:#ff8a80;--badbg:#3b1c1a;--good:#7fd99a;--goodbg:#15301f;--accent:#8fb0ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,
"Segoe UI",Roboto,Helvetica,Arial,sans-serif}main{max-width:1200px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:32px 0 8px}.muted{color:var(--muted)}
.stats{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}.stat{background:var(--card);border:1px solid var(--line);
border-radius:8px;padding:10px 14px;min-width:120px}.stat b{display:block;font-size:20px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid var(--line);
padding:6px 8px;text-align:left;vertical-align:top}th{font-weight:600;white-space:nowrap}td.num,th.num{text-align:right;
font-variant-numeric:tabular-nums}td.flag{background:var(--warnbg);color:var(--warn)}td.err{background:var(--badbg);color:var(--bad)}
td.ov{background:var(--goodbg)}.diff{font-size:12px;color:var(--muted)}.diff.neq{color:var(--bad);font-weight:600}
details{background:var(--card);border:1px solid var(--line);border-radius:8px;margin:8px 0;padding:8px 12px}
summary{cursor:pointer;font-weight:600}.q{border-top:1px solid var(--line);padding:10px 0}.q:first-of-type{border-top:0}
.tag{display:inline-block;font-size:12px;border-radius:4px;padding:0 6px;margin-left:6px}
.tag.warn{background:var(--warnbg);color:var(--warn)}.tag.bad{background:var(--badbg);color:var(--bad)}
.tag.ok{background:var(--goodbg);color:var(--good)}ul{margin:4px 0 4px 18px;padding:0}a{color:var(--accent)}
code{font-size:12px}
"""


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""))


def write_html(project: Project, rubric: Rubric, store: GradeStore, rows: list[dict], path: Path) -> None:
    comp = comparison(rubric, rows)
    usage = Usage()
    for model, u in store.data.get("usage", {}).items():
        usage.add(Usage(**{k: u.get(k, 0) for k in Usage().to_dict()}))
    cost = None
    for model, u in store.data.get("usage", {}).items():
        c = Usage(**{k: u.get(k, 0) for k in Usage().to_dict()}).cost(model)
        cost = (cost or 0) + c if c is not None else cost
    flagged = sum(1 for r in rows if r["flagged"])
    totals = [r["total"] for r in rows if r["complete"] and r["total"] is not None]
    mean = sum(totals) / len(totals) if totals else None

    out = [
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>AutoGrader report</title><style>{CSS}</style></head><body><main>",
        f"<h1>{_e(project.title)} - AutoGrader report</h1>",
        f"<div class=muted>Generated {_e(store.data.get('updated_at', ''))}. Rubric: materials/rubric.md. "
        + ("Scores: results/exam_scores.csv. Flagged cells need a human look.</div>" if project.is_exam
           else "Flagged cells need a human look before uploading.</div>"),
        "<div class=stats>",
        f"<div class=stat><b>{len(rows)}</b>{'exams' if project.is_exam else 'submissions'} graded</div>",
        f"<div class=stat><b>{flagged}</b>need review</div>",
        f"<div class=stat><b>{fmt_pts(round(mean, 1)) if mean is not None else '-'}</b>mean / {fmt_pts(rubric.total_points)}</div>",
        f"<div class=stat><b>{'$%.2f' % cost if cost is not None else '-'}</b>API cost so far</div>",
        "</div>",
    ]

    if comp:
        out.append("<h2>Agreement with scores already on Gradescope</h2><div class=scroll><table><tr><th>Question</th>"
                   "<th class=num>compared</th><th class=num>exact match</th><th class=num>mean |diff|</th>"
                   "<th class=num>mean diff (AI - existing)</th></tr>")
        for q in rubric.questions:
            s = comp["questions"].get(q.id)
            if s:
                out.append(f"<tr><td>Q{_e(q.id)} {_e(q.title)}</td><td class=num>{s['n']}</td>"
                           f"<td class=num>{s['exact']}/{s['n']}</td><td class=num>{s['mae']:.2f}</td>"
                           f"<td class=num>{s['bias']:+.2f}</td></tr>")
        if comp["total"]:
            s = comp["total"]
            out.append(f"<tr><th>Total</th><th class=num>{s['n']}</th><th class=num>{s['exact']}/{s['n']}</th>"
                       f"<th class=num>{s['mae']:.2f}</th><th class=num>{s['bias']:+.2f}</th></tr>")
        out.append("</table></div>")

    out.append("<h2>Scores</h2><div class=scroll><table><tr><th>Student</th><th>Section</th>")
    out += [f"<th class=num title='{_e(q.title)}'>Q{_e(q.id)}<br><span class=muted>/{fmt_pts(q.points)}</span></th>" for q in rubric.questions]
    out.append(f"<th class=num>Total<br><span class=muted>/{fmt_pts(rubric.total_points)}</span></th></tr>")
    for row in rows:
        sub = row["sub"]
        out.append(f"<tr><td><a href='#s{_e(sub.submission_id)}'>{_e(sub.display_name)}</a></td><td>{_e(', '.join(sub.sections) or '-')}</td>")
        for q in rubric.questions:
            cell = row["q"].get(q.id)
            if not cell:
                out.append("<td class=num>-</td>")
                continue
            raw, eff = cell["raw"], cell["eff"]
            if eff is None:
                out.append("<td class='num err'>error</td>")
                continue
            cls = "ov" if eff["source"] == "override" else ("flag" if pending_review(raw) else "")
            ta = sub.existing_scores.get(q.id)
            diff = ""
            if ta is not None:
                neq = abs(ta - eff["score"]) > 1e-6
                diff = f"<div class='diff{' neq' if neq else ''}'>GS {fmt_pts(ta)}</div>"
            out.append(f"<td class='num {cls}'>{fmt_pts(eff['score'])}{diff}</td>")
        tot = fmt_pts(row["total"]) if row["total"] is not None else "-"
        out.append(f"<td class=num><b>{tot}</b></td></tr>")
    out.append("</table></div>")

    out.append("<h2>Details</h2>")
    for row in rows:
        sub = row["sub"]
        late = f" &middot; late {sub.lateness_hours:.1f} h" if sub.lateness_seconds > 0 else ""
        badge = "<span class='tag warn'>review</span>" if row["flagged"] else ""
        who = sub.emails or [f"UID {u}" for u in sub.uids]
        where = f"exam file {sub.source or sub.submission_id}" if project.is_exam else f"submission {sub.submission_id}"
        out.append(
            f"<details id='s{_e(sub.submission_id)}'><summary>{_e(sub.display_name)} "
            f"<span class=muted>({_e(', '.join(who) or '-')}; section {_e(', '.join(sub.sections) or '-')}; "
            f"{_e(where)}{late})</span>{badge}</summary>"
        )
        for q in rubric.questions:
            cell = row["q"].get(q.id)
            if not cell:
                continue
            raw, eff = cell["raw"], cell["eff"]
            out.append(f"<div class=q><b>Q{_e(q.id)}. {_e(q.title)}</b> ")
            if eff is None:
                out.append(f"<span class='tag bad'>error</span><div>{_e(raw.get('error'))}</div></div>")
                continue
            out.append(f"&mdash; <b>{fmt_pts(eff['score'])}</b> / {fmt_pts(q.points)}")
            if eff["source"] == "override":
                out.append("<span class='tag ok'>human override</span>")
            elif pending_review(raw):
                out.append(f"<span class='tag warn'>review: {_e(raw.get('review_reason'))}</span>")
            elif raw.get("reviewed"):
                out.append(f"<span class='tag ok'>reviewed</span> <span class=muted>(was flagged: {_e(raw.get('review_reason'))})</span>")
            out.append(f" <span class=muted>confidence {raw.get('confidence', 0):.2f}"
                       f"{', ' + _e(raw['harshness']) + ' grading' if raw.get('harshness') else ''}</span><ul>")
            for iid in eff["applied_item_ids"]:
                it = q.item(iid)
                out.append(f"<li><code>[{_e(iid)}]</code> {_e(it.signed(q.scoring))} pts: {_e(it.description)}</li>")
            if abs(raw.get("point_adjustment", 0)) > 1e-9 and eff["source"] == "ai":
                out.append(f"<li>adjustment {raw['point_adjustment']:+g}: {_e(raw.get('adjustment_reason'))}</li>")
            if raw.get("late_adjustment"):
                out.append(f"<li>late adjustment {raw['late_adjustment']:+g}: {_e(raw.get('late_comment'))}</li>")
            out.append("</ul>")
            if eff["comment"]:
                out.append(f"<div><i>Comment:</i> {_e(eff['comment'])}</div>")
            ev = raw.get("evidence") or []
            if ev:
                out.append("<div class=muted>Evidence: " + "; ".join(f"p.{_e(x.get('page'))}: {_e(x.get('note'))}" for x in ev) + "</div>")
            pages = raw.get("pages_used") or []
            if pages:
                links = []
                for n in pages:
                    img = project.pages_dir / sub.submission_id / f"p{int(n):03d}.jpg"
                    rel = os.path.relpath(img, path.parent)
                    links.append(f"<a href='{_e(rel)}' target=_blank>p{n}</a>")
                out.append(f"<div class=muted>Pages shown to the grader ({_e(raw.get('page_scope'))}): {' '.join(links)}</div>")
            out.append("</div>")
        out.append("</details>")
    out.append("</main></body></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out), encoding="utf-8")
