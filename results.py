"""``results/grades.json``: the single source of truth for grades.

Structure::

    {
      "assignment": "...", "updated_at": "...",
      "submissions": {
        "<submission id>": {
          "students": [{"name", "email", "sid"}], "sections": ["A"], "lateness_hours": 0.0,
          "questions": {
            "<question id>": {
              "status": "graded" | "error",
              "applied_item_ids": [...], "point_adjustment": 0, "adjustment_reason": "",
              "late_adjustment": 0, "late_comment": "", "score": 17.0, "max_points": 20,
              "comment": "...", "answer_found": true, "confidence": 0.9,
              "needs_review": false, "review_reason": "", "evidence": [...],
              "pages_used": [9, 10], "page_scope": "assigned", "model": "...", "graded_at": "...",
              "harshness": "harsh" | "standard" | "angelic" (missing in older grades: standard),
              "rubric_sha256": "...", "override": null | {applied_item_ids, point_adjustment, comment,
                                                          by, at}
            }
          }
        }
      },
      "usage": {...}
    }
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from autograder.rubric import Rubric, compute_score, normalize_applied


def now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


class GradeStore:
    def __init__(self, path: Path, assignment: str = ""):
        self.path = path
        self._lock = threading.Lock()
        if path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))
        else:
            self.data = {"assignment": assignment, "submissions": {}, "usage": {}}

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def _save_locked(self) -> None:
        self.data["updated_at"] = now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    @property
    def submissions(self) -> dict:
        return self.data["submissions"]

    def submission(self, sub) -> dict:
        """Get-or-create the record for a roster Submission."""
        rec = self.submissions.setdefault(sub.submission_id, {"questions": {}})
        rec["students"] = [{"name": s.name, "email": s.email, "sid": s.sid} for s in sub.students]
        rec["sections"] = list(sub.sections)
        rec["lateness_hours"] = round(sub.lateness_hours, 3)
        return rec

    def get(self, submission_id: str, question_id: str) -> dict | None:
        return self.submissions.get(submission_id, {}).get("questions", {}).get(question_id)

    def put(self, sub, question_id: str, result: dict) -> None:
        with self._lock:
            rec = self.submission(sub)
            old = rec["questions"].get(question_id)
            if old and old.get("override"):
                result["previous_override"] = old["override"]
            rec["questions"][question_id] = result
            self._save_locked()

    @contextmanager
    def editing(self):
        """Change ``self.data`` under the lock and save afterwards (safe while grading runs)."""
        with self._lock:
            yield self.data
            self._save_locked()

    def snapshot(self) -> "GradeStore":
        """A read-only copy that is safe to iterate while another thread writes grades."""
        snap = GradeStore.__new__(GradeStore)
        snap.path, snap._lock = self.path, threading.Lock()
        with self._lock:
            snap.data = copy.deepcopy(self.data)
        return snap

    def add_usage(self, model: str, usage: dict) -> None:
        with self._lock:
            u = self.data.setdefault("usage", {}).setdefault(model, {})
            for k, v in usage.items():
                u[k] = u.get(k, 0) + v
            self._save_locked()


def pending_review(q_result: dict) -> bool:
    """True if a human still has to look at this grade (failed, or flagged and not yet resolved)."""
    if q_result.get("status") != "graded":
        return True
    return bool(q_result.get("needs_review")) and not q_result.get("override") and not q_result.get("reviewed")


def other_harshness(data: dict, harshness: str) -> int:
    """How many AI grades (not changed by a person) were made with another grading harshness.
    Grades from before the setting existed were graded the standard way."""
    return sum(
        r.get("status") == "graded" and not r.get("override") and r.get("harshness", "standard") != harshness
        for rec in data.get("submissions", {}).values() for r in rec.get("questions", {}).values()
    )


def effective(q_result: dict, rubric: Rubric, question_id: str) -> dict:
    """The grade that counts: a human override if present, otherwise the AI grade."""
    q = rubric.question(question_id)
    ov = q_result.get("override")
    if ov:
        items = normalize_applied(q, ov.get("applied_item_ids", q_result.get("applied_item_ids", [])))
        adj = float(ov.get("point_adjustment", q_result.get("point_adjustment", 0.0)))
        comment = ov.get("comment", q_result.get("comment", ""))
        source = "override"
    else:
        items = q_result.get("applied_item_ids", [])
        adj = float(q_result.get("point_adjustment", 0.0))
        comment = q_result.get("comment", "")
        source = "ai"
    late = float(q_result.get("late_adjustment", 0.0))
    total_adj = adj + late
    comments = [c for c in (comment, q_result.get("late_comment", "") if late else "") if c]
    return {
        "applied_item_ids": items,
        "point_adjustment": round(total_adj, 4),
        "comment": " ".join(comments),
        "score": compute_score(q, items, total_adj) if q else q_result.get("score"),
        "source": source,
        "status": q_result.get("status"),
        "needs_review": pending_review(q_result),
    }
