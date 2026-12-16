"""Graphical interface: a small web app on 127.0.0.1 that opens in your browser.

Run ``autograder gui`` (or double-click ``AutoGrader.command``). Everything stays on this computer.
The server answers only requests whose Host is localhost and that carry the random token embedded in
the page it serves, so other web sites cannot drive it. Long tasks (preparing materials, grading,
uploading) run as background jobs that the page polls for log lines and progress.
"""

from __future__ import annotations

import errno
import getpass
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import get_args
from urllib.parse import parse_qs, unquote, urlparse

from autograder.config import CONFIG_NAME, Harshness, Project, ProjectConfig
from autograder.credentials import all_key_status, api_key_status, forget_api_key, save_api_key
from autograder.points import DEFAULT_POINTS
from autograder.providers import PROVIDERS, public_info
from autograder.rubric import Rubric, RubricError, fmt_pts

STATIC = Path(__file__).parent / "static"
SETTINGS_FILE = Path.home() / ".autograder" / "gui.json"
DEFAULT_WORKSPACE = Path(__file__).resolve().parents[1] / "homeworks"
MAX_BODY = 20 * 1024 * 1024
PLAN_TTL_S = 30 * 60
INPUT_KINDS = ("problems", "solutions", "rubric")
EXAM_INPUT_KINDS = INPUT_KINDS + ("students",)


def input_kinds(p: Project) -> tuple[str, ...]:
    """The inputs/ folders a project has: exams also have a class list (inputs/students)."""
    return EXAM_INPUT_KINDS if p.is_exam else INPUT_KINDS


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class FileResponse:
    def __init__(self, path: Path, content_type: str | None = None):
        self.path = path
        self.content_type = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"


# --------------------------------------------------------------------------------------- jobs
class Job:
    """A background task with a log the page polls."""

    def __init__(self, kind: str, title: str, project_id: str | None):
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.title, self.project_id = kind, title, project_id
        self.status = "running"  # running | done | error | cancelled
        self.lines: list[str] = []
        self.progress: list[int] | None = None
        self.result = None
        self.error: str | None = None
        self.cancel = threading.Event()
        self.started = time.time()
        self.finished: float | None = None
        self.step: str | None = None  # One-Click Grading: the step running now
        self.log_file: Path | None = None  # a copy of the log in the homework folder, kept after the app quits
        self._lock = threading.Lock()

    def log(self, msg="") -> None:
        lines = str(msg).splitlines() or [""]
        with self._lock:
            self.lines.extend(lines)
            if self.log_file is not None:
                try:
                    with open(self.log_file, "a", encoding="utf-8") as f:
                        f.write("".join(f"{time.strftime('%H:%M:%S')}  {x}\n" for x in lines))
                except OSError:
                    self.log_file = None  # the log stays on the page

    def set_progress(self, done: int, total: int) -> None:
        self.progress = [done, total]

    def to_dict(self, since: int = 0) -> dict:
        status = self.status  # read before the lines: a finished job has logged everything already
        with self._lock:
            lines = self.lines[since:]
            n = len(self.lines)
        return {
            "id": self.id, "kind": self.kind, "title": self.title, "project_id": self.project_id,
            "status": status, "lines": lines, "next": n, "progress": self.progress,
            "result": self.result if status != "running" else None, "error": self.error,
            "started": self.started, "finished": self.finished, "cancel_requested": self.cancel.is_set(),
            "step": self.step,
        }


# ---------------------------------------------------------------------------------------- app
def _pid(root: Path) -> str:
    return hashlib.sha1(str(root).encode()).hexdigest()[:10]


def _list(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return [str(x).strip() for x in v if str(x).strip()]


def _num(v, default=None):
    if v in (None, ""):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ApiError(400, f"not a number: {v!r}")


def _usage_cost(usage: dict) -> float | None:
    from autograder.llm import Usage

    total, known = 0.0, False
    for model, u in (usage or {}).items():
        c = Usage(**{k: int(v) for k, v in u.items() if k in Usage.__dataclass_fields__}).cost(model)
        if c is not None:
            total, known = total + c, True
    return total if known else None


class App:
    def __init__(self, workspace: str | Path | None = None, settings_file: Path = SETTINGS_FILE):
        self.settings_file = settings_file
        self.settings = self._load_settings()
        ws = workspace or self.settings.get("workspace") or DEFAULT_WORKSPACE
        self.workspace = Path(ws).expanduser().resolve()
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.stores: dict[str, object] = {}
        self.plans: dict[str, dict] = {}
        self._roots: dict[str, Path] = {}
        # Where deleted homework goes. None: the macOS Trash, or (elsewhere, or if the Trash can't be
        # written) "deleted homework" next to the settings file. Tests point it at a temporary folder.
        self.trash_dir: Path | None = None

    # ---------------------------------------------------------------- settings / projects
    def _load_settings(self) -> dict:
        try:
            return json.loads(self.settings_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save_settings(self) -> None:
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(json.dumps(self.settings, indent=1))

    def project_roots(self) -> dict[str, Path]:
        roots: list[Path] = []
        if self.workspace.is_dir():
            for cfg in sorted(self.workspace.glob(f"*/{CONFIG_NAME}")) + sorted(self.workspace.glob(f"*/*/{CONFIG_NAME}")):
                roots.append(cfg.parent.resolve())
        for extra in self.settings.get("projects", []):
            p = Path(extra)
            if (p / CONFIG_NAME).exists():
                roots.append(p.resolve())
        out: dict[str, Path] = {}
        for r in roots:
            out.setdefault(_pid(r), r)
        with self.lock:
            self._roots.update(out)
        return out

    def project(self, pid: str) -> Project:
        root = self._roots.get(pid) or self.project_roots().get(pid)
        if root is None:
            raise ApiError(404, "unknown homework (was the folder moved?)")
        try:
            return Project.load(root)
        except Exception as e:
            raise ApiError(400, f"{root / CONFIG_NAME}: {e}")

    def busy_job(self, pid: str | None) -> Job | None:
        with self.lock:
            return next((j for j in self.jobs.values() if j.project_id == pid and j.status == "running"), None)

    # ---------------------------------------------------------------- grade store sharing
    def fresh_store(self, project: Project):
        from autograder.results import GradeStore

        st = GradeStore(project.grades_path, project.title)
        with self.lock:
            self.stores[str(project.root)] = st
        return st

    def store(self, project: Project):
        """While a job runs for the project, everyone shares its in-memory store (no lost writes);
        otherwise grades.json is read afresh, so changes made outside the GUI are picked up."""
        with self.lock:
            st = self.stores.get(str(project.root))
            if st is not None and self.busy_job(_pid(project.root)) is not None:
                return st
        return self.fresh_store(project)

    # ---------------------------------------------------------------- jobs
    def start_job(self, kind: str, title: str, pid: str | None, fn) -> dict:
        with self.lock:
            busy = self.busy_job(pid)
            if busy is not None:
                raise ApiError(409, f"“{busy.title}” is still running. Wait for it to finish or cancel it first.")
            job = Job(kind, title, pid)
            self.jobs[job.id] = job
            root = self._roots.get(pid) if pid else None
        if root is not None:
            try:
                folder = root / ".autograder" / "job_logs"
                folder.mkdir(parents=True, exist_ok=True)
                job.log_file = folder / f"{time.strftime('%Y%m%d-%H%M%S')}_{kind}.log"
                job.log_file.write_text(f"{title} — started {time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
            except OSError:
                job.log_file = None

        def run():
            try:
                job.result = fn(job)
                job.status = "cancelled" if job.cancel.is_set() else "done"
            except Exception as e:  # reported to the page
                if job.cancel.is_set():  # stopped by the user; the message says what was kept
                    job.log(str(e) or "Stopped.")
                    job.status = "cancelled"
                else:
                    job.error = str(e) or e.__class__.__name__
                    job.log(f"Error: {job.error}")
                    job.status = "error"
                    traceback.print_exc()
                    if job.log_file is not None:  # the details, for working out what went wrong later
                        try:
                            with open(job.log_file, "a", encoding="utf-8") as f:
                                f.write("\n" + traceback.format_exc())
                        except OSError:
                            pass
            finally:
                job.finished = time.time()
                if job.log_file is not None:
                    try:
                        with open(job.log_file, "a", encoding="utf-8") as f:
                            f.write(f"— {job.status}, {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                    except OSError:
                        pass

        threading.Thread(target=run, name=f"job-{kind}", daemon=True).start()
        return {"job": job.to_dict()}

    # ---------------------------------------------------------------- helpers
    def _llm(self, project: Project, effort: str | None = None, purpose: str = "grade"):
        from autograder.llm import LLMError, llm_for_project

        provider = project.config.grading.provider
        if not api_key_status(provider=provider)["set"]:
            raise ApiError(400, f"No {PROVIDERS[provider]['label']} API key yet. Add one under Settings (top right).")
        try:
            return llm_for_project(project, effort, purpose)
        except LLMError as e:
            raise ApiError(400, str(e))

    def _rubric(self, project: Project) -> Rubric:
        path = project.material("rubric")
        if not path.exists():
            raise ApiError(400, "materials/rubric.md does not exist yet. Prepare the materials first.")
        try:
            rub = Rubric.load(path)
            rub.validate()
            return rub
        except RubricError as e:
            raise ApiError(400, f"materials/rubric.md: {e}")

    def _selection(self, project: Project, body: dict):
        from autograder.roster import build_roster, filter_submissions

        subs, missing = build_roster(project)
        sections = _list(body.get("sections"))
        selected = filter_submissions(
            subs, sections=sections, include_unassigned=bool(body.get("include_unassigned")),
            students=_list(body.get("students")),
        )
        return subs, selected, missing

    def _gs_client(self, project: Project | None = None):
        from autograder.gradescope import GradescopeClient

        if project is None:
            return GradescopeClient()
        g = project.config.gradescope
        return GradescopeClient(g.base_url, delay=g.request_delay)

    def _inside(self, base: Path, path: Path) -> Path:
        base, path = base.resolve(), path.resolve()
        if path != base and base not in path.parents:
            raise ApiError(400, "path outside the homework folder")
        return path

    # ================================================================ endpoints: global
    def state(self, q, body):
        projects = [self._summary(pid, root) for pid, root in self.project_roots().items()]
        with self.lock:
            running = [j.to_dict(since=10**9) for j in self.jobs.values() if j.status == "running"]
        return {
            "workspace": str(self.workspace), "api_key": api_key_status(), "api_keys": all_key_status(),
            "providers": public_info(), "projects": projects,
            "last_model": self.settings.get("last_model"),
            "jobs": running, "user": getpass.getuser(), "platform": sys.platform,
            "can_pick": sys.platform == "darwin",
        }

    def _summary(self, pid: str, root: Path) -> dict:
        from autograder.materials import approval_status, materials_for
        from autograder.results import pending_review

        try:
            p = Project.load(root)
        except Exception as e:
            return {"id": pid, "path": str(root), "title": root.name, "error": str(e)}
        try:
            approved = approval_status(p)[0]
        except Exception:
            approved = False
        graded = pending = errors = subs = 0
        if p.grades_path.exists():
            try:
                data = json.loads(p.grades_path.read_text(encoding="utf-8"))
                for rec in data.get("submissions", {}).values():
                    subs += 1
                    for r in rec.get("questions", {}).values():
                        graded += r.get("status") == "graded"
                        errors += r.get("status") != "graded"
                        pending += pending_review(r)
            except (OSError, ValueError):
                pass
        return {
            "id": pid, "path": str(root), "title": p.title, "course": p.config.course, "mode": p.config.mode,
            "assignment": p.config.assignment, "approved": approved,
            "materials": {n: p.material(n).exists() for n in materials_for(p)},
            "grades": {"submissions": subs, "graded": graded, "pending": pending, "errors": errors},
            "outside_workspace": self.workspace not in root.parents,
        }

    @staticmethod
    def _provider(q, body) -> str:
        provider = body.get("provider") or (q.get("provider") or ["anthropic"])[0]
        if provider not in PROVIDERS:
            raise ApiError(400, f"unknown AI provider {provider!r}")
        return provider

    def save_key(self, q, body):
        provider = self._provider(q, body)
        key = (body.get("key") or "").strip()
        if not key:
            raise ApiError(400, "Paste an API key first.")
        save_api_key(key, provider=provider)
        return {"api_key": api_key_status(provider=provider), "api_keys": all_key_status()}

    def forget_key(self, q, body):
        provider = self._provider(q, body)
        forget_api_key(provider=provider)
        return {"api_key": api_key_status(provider=provider), "api_keys": all_key_status()}

    def set_workspace(self, q, body):
        p = Path(body.get("path") or "").expanduser()
        if not p.is_dir():
            raise ApiError(400, f"{p} is not a folder")
        self.workspace = p.resolve()
        self.settings["workspace"] = str(self.workspace)
        self._save_settings()
        return self.state(q, body)

    def pick(self, q, body):
        if sys.platform != "darwin":
            raise ApiError(501, "The file picker works on macOS only; type the path instead.")
        mode = body.get("mode", "file")
        prompt = re.sub(r'["\\]', "", str(body.get("prompt") or "Choose"))[:120]
        if mode == "folder":
            script = f'POSIX path of (choose folder with prompt "{prompt}")'
        elif mode == "files":
            script = (f'set fs to choose file with prompt "{prompt}" with multiple selections allowed\n'
                      'set out to ""\nrepeat with f in fs\nset out to out & POSIX path of f & linefeed\nend repeat\nreturn out')
        else:
            script = f'POSIX path of (choose file with prompt "{prompt}")'
        try:
            r = subprocess.run(["osascript", "-e", "activate", "-e", script], capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            return {"cancelled": True, "paths": []}
        if r.returncode != 0:
            return {"cancelled": True, "paths": []}
        paths = [ln for ln in r.stdout.splitlines() if ln.strip()]
        return {"cancelled": False, "paths": [p.rstrip("/") if len(p) > 1 else p for p in paths]}

    def create_project(self, q, body):
        from autograder.project_init import init_exam_project, init_project

        folder = (body.get("folder") or "").strip()
        if not folder:
            raise ApiError(400, "Give the new homework a folder name.")
        root = Path(folder).expanduser()
        if not root.is_absolute():
            if "/" in folder or folder.startswith("."):
                raise ApiError(400, "Use a plain folder name (or a full path).")
            root = self.workspace / folder
        course_id = body.get("course_id")
        provider, model = self._pick_model(body)
        harshness = body.get("harshness") or None
        if harshness and harshness not in get_args(Harshness):
            raise ApiError(400, "harshness must be harsh, standard or angelic")
        exam = body.get("mode") == "exam"
        pages = body.get("pages_per_exam")
        if exam and str(pages or "").strip():
            if not str(pages).strip().isdigit() or int(pages) < 1:
                raise ApiError(400, "Pages per exam must be a whole number (1 or more), or empty.")
        try:
            if exam:
                project = init_exam_project(
                    root, answers=(body.get("answers") or "").strip(), exam_files=_list(body.get("problems")),
                    pages_per_exam=int(pages) if str(pages or "").strip() else None,
                    course=body.get("course") or "", exam=body.get("assignment") or "",
                    level=body.get("level") or "graduate", scoring=body.get("scoring") or "negative",
                    solutions=_list(body.get("solutions")), rubric=_list(body.get("rubric")),
                    students=_list(body.get("students")),
                )
            else:
                project = init_project(
                root, course=body.get("course") or "", assignment=body.get("assignment") or "",
                level=body.get("level") or "graduate", scoring=body.get("scoring") or "negative",
                scores_csv=body.get("scores_csv") or None, submissions_dir=body.get("submissions_dir") or None,
                evaluations_dir=body.get("evaluations_dir") or None,
                course_id=int(course_id) if str(course_id or "").strip().isdigit() else None,
                problems=_list(body.get("problems")), solutions=_list(body.get("solutions")),
                rubric=_list(body.get("rubric")),
                )
        except FileExistsError as e:
            raise ApiError(409, f"{e}. Pick another folder name, or open the existing homework.")
        except (FileNotFoundError, ValueError) as e:
            raise ApiError(400, str(e))
        if harshness:
            project.config.grading.harshness = harshness
            project.save()
        if provider:
            project.config.grading.provider, project.config.grading.model = provider, model
            project.config = ProjectConfig.model_validate(project.config.model_dump(mode="json"))
            project.save()
            self._remember_model(provider, model)
        self._remember(project.root)
        return {"id": _pid(project.root), "state": self.state(q, body)}

    def _pick_model(self, body: dict) -> tuple[str | None, str | None]:
        """(provider, model) from a request body's "model" (id or short name) and optional "provider"."""
        from autograder.providers import resolve_model

        raw = str(body.get("model") or "").strip()
        if not raw:
            return None, None
        provider = body.get("provider")
        if provider and provider not in PROVIDERS:
            raise ApiError(400, f"unknown AI provider {provider!r}")
        try:
            owner, model = resolve_model(raw)
        except ValueError as e:
            if not provider:
                raise ApiError(400, str(e))
            owner, model = provider, raw  # any id the provider accepts
        if provider and owner != provider:
            raise ApiError(400, f"{model} is not from {PROVIDERS[provider]['label']}.")
        return owner, model

    def _remember_model(self, provider: str, model: str) -> None:
        """New homework starts with the AI model picked last."""
        if self.settings.get("last_model") != {"provider": provider, "model": model}:
            self.settings["last_model"] = {"provider": provider, "model": model}
            self._save_settings()

    def _remember(self, root: Path) -> None:
        """Projects more than two levels below the workspace are not found by the scan; list them."""
        try:
            if len(root.relative_to(self.workspace).parts) <= 2:
                return
        except ValueError:
            pass
        extra = self.settings.setdefault("projects", [])
        if str(root) not in extra:
            extra.append(str(root))
            self._save_settings()

    def open_project(self, q, body):
        p = Path(body.get("path") or "").expanduser()
        if p.is_file() and p.name == CONFIG_NAME:
            p = p.parent
        if not (p / CONFIG_NAME).exists():
            raise ApiError(400, f"{p} has no {CONFIG_NAME}. Create a new homework instead.")
        root = p.resolve()
        extra = self.settings.setdefault("projects", [])
        if str(root) not in extra and _pid(root) not in self.project_roots():
            extra.append(str(root))
            self._save_settings()
        return {"id": _pid(root), "state": self.state(q, body)}

    def forget_project(self, q, body):
        root = self._roots.get(body.get("id") or "")
        extra = self.settings.get("projects", [])
        if root is None or str(root) not in extra:
            raise ApiError(400, "Only homework folders opened from outside the workspace can be removed from the list.")
        if self.busy_job(body["id"]) is not None:
            raise ApiError(409, "This homework has a job running. Wait for it to finish or stop it first.")
        extra.remove(str(root))
        self._save_settings()
        self._drop(body["id"], root)
        return self.state(q, body)

    def delete_project(self, q, body, pid):
        """Move a homework folder to the Trash (recoverable: nothing is erased). Gradescope is not touched."""
        root = self._roots.get(pid) or self.project_roots().get(pid)
        if root is None or not (root / CONFIG_NAME).is_file():
            raise ApiError(404, "unknown homework (was the folder moved?)")
        with self.lock:
            if self.busy_job(pid) is not None:
                raise ApiError(409, "This homework has a job running. Wait for it to finish or stop it first.")
            protected = {Path.home().resolve(), self.workspace, Path(__file__).resolve().parents[1], Path("/")}
            if root in protected or any(root in x.parents for x in protected if x != Path("/")):
                raise ApiError(400, f"{root} holds other things besides this homework; move it by hand if you mean it.")
            dest, where = self._move_to_trash(root)
            extra = self.settings.get("projects", [])
            if str(root) in extra:
                extra.remove(str(root))
                self._save_settings()
            self._drop(pid, root)
        return {"moved_to": str(dest), "where": where, "state": self.state(q, body)}

    def _drop(self, pid: str, root: Path) -> None:
        with self.lock:
            self._roots.pop(pid, None)
            self.stores.pop(str(root), None)
            self.plans.pop(pid, None)

    def _move_to_trash(self, root: Path) -> tuple[Path, str]:
        if self.trash_dir is not None:
            places = [(self.trash_dir, str(self.trash_dir))]
        else:
            places = [(self.settings_file.parent / "deleted homework", str(self.settings_file.parent / "deleted homework"))]
            if sys.platform == "darwin":
                places.insert(0, (Path.home() / ".Trash", "the Trash"))
        last = None
        for folder, where in places:
            dest = folder / root.name
            if dest.exists():
                dest = folder / f"{root.name} {time.strftime('%Y-%m-%d %H.%M.%S')}"
            try:
                folder.mkdir(parents=True, exist_ok=True)
                try:
                    os.rename(root, dest)
                except OSError as e:
                    if e.errno != errno.EXDEV:
                        raise
                    # another disk: copy everything first, and remove the original only then
                    shutil.copytree(root, dest, symlinks=True)
                    try:
                        shutil.rmtree(root)
                    except OSError as e2:
                        raise ApiError(500, f"Copied the homework to {dest}, but could not remove all of {root} "
                                            f"({e2}). Delete what is left there by hand.")
                return dest, where
            except OSError as e:
                last = e  # e.g. no permission for the Trash: try the next place
        raise ApiError(500, f"Could not move {root} to the Trash: {last}")

    def job(self, q, body, jid):
        job = self.jobs.get(jid)
        if job is None:
            raise ApiError(404, "unknown job")
        return job.to_dict(since=int((q.get("since") or ["0"])[0] or 0))

    def cancel_job(self, q, body, jid):
        job = self.jobs.get(jid)
        if job is None:
            raise ApiError(404, "unknown job")
        job.cancel.set()
        job.log("Stopping after the requests already in flight …")
        return job.to_dict(since=10**9)

    # ---------------------------------------------------------------- Gradescope session
    def gs_status(self, q, body):
        pid = (q.get("project") or [None])[0]
        client = self._gs_client(self.project(pid) if pid else None)
        has_cookie = client.cookie_file.exists()
        return {"logged_in": bool(has_cookie and client.is_logged_in()), "has_saved_session": has_cookie}

    def gs_login(self, q, body):
        from autograder.gradescope import GradescopeError

        pid = body.get("project")
        client = self._gs_client(self.project(pid) if pid else None)
        email, password = (body.get("email") or "").strip(), body.get("password") or ""
        if not email or not password:
            raise ApiError(400, "Enter your Gradescope email and password.")
        try:
            client.login_password(email, password)
        except GradescopeError as e:
            raise ApiError(400, str(e))
        return {"logged_in": client.is_logged_in()}

    def gs_login_browser(self, q, body):
        pid = body.get("project")
        client = self._gs_client(self.project(pid) if pid else None)

        def fn(job):
            job.log("A browser window opens. Log in to Gradescope there (school SSO works); it closes by itself.")
            client.login_browser()
            ok = client.is_logged_in()
            job.log("Logged in." if ok else "The window closed but Gradescope shows no session.")
            return {"logged_in": ok}

        return self.start_job("gs-login", "Gradescope browser login", None, fn)

    def gs_logout(self, q, body):
        self._gs_client().logout_local()
        return {"logged_in": False}

    # ================================================================ endpoints: one homework
    def overview(self, q, body, pid):
        from autograder.materials import approval_file, approval_status, check_materials, grading_gate, input_files, materials_for
        from autograder.report import csv_path
        from autograder.results import other_harshness, pending_review

        p = self.project(pid)
        errors, warnings = check_materials(p)
        ok, reasons = approval_status(p)
        gate_ok, gate_reasons = grading_gate(p)
        rec = None
        if approval_file(p).exists():
            try:
                rec = json.loads(approval_file(p).read_text())
            except ValueError:
                rec = None
        inputs = {}
        for kind in input_kinds(p):
            folder = p.resolve(getattr(p.config.inputs, kind))
            if kind == "students":  # the class list: CSV files, read here and never sent to the AI
                from autograder.exam import class_list_files

                files = class_list_files(p)
            else:
                files = input_files(folder) if folder else []
            inputs[kind] = {
                "folder": str(folder) if folder else None,
                "files": [{"name": f.name, "size": f.stat().st_size} for f in files],
            }
        gs = p.config.gradescope
        sources = {}
        for key in ("scores_csv", "submissions_dir", "evaluations_dir"):
            path = p.resolve(getattr(gs, key))
            sources[key] = {"path": str(path) if path else None, "exists": bool(path and path.exists())}
        mats = {}
        for n in materials_for(p):
            f = p.material(n)
            mats[n] = {"exists": f.exists(), "size": f.stat().st_size if f.exists() else 0,
                       "modified": f.stat().st_mtime if f.exists() else None}
        rub = None
        if p.material("rubric").exists():
            try:
                r = Rubric.load(p.material("rubric"))
                rub = {"questions": len(r.questions), "items": len(r.all_item_ids), "points": r.total_points}
            except RubricError:
                pass
        store = self.store(p).snapshot()
        counts = {"submissions": 0, "graded": 0, "pending": 0, "errors": 0, "overrides": 0}
        for s in store.submissions.values():
            counts["submissions"] += 1
            for r in s.get("questions", {}).values():
                counts["graded"] += r.get("status") == "graded"
                counts["errors"] += r.get("status") != "graded"
                counts["pending"] += pending_review(r)
                counts["overrides"] += bool(r.get("override"))
        counts["other_harshness"] = other_harshness(store.data, p.config.grading.harshness)
        busy = self.busy_job(pid)
        from autograder.points import SOURCE_WORDS, describe_mismatches, gradescope_points, mismatches, undecided

        gs_pts = {} if p.is_exam else gradescope_points(p)
        diff = mismatches(p)
        points = {
            "questions": [{"id": x.id, "title": x.title, "points": x.points, "gradescope": gs_pts.get(x.id),
                           "from": x.points_from, "source": SOURCE_WORDS.get(x.points_from, "")}
                          for x in p.config.questions],
            "total": sum(x.points for x in p.config.questions),
            "gradescope_mismatch": diff, "mismatch_text": describe_mismatches(diff) if diff else "",
            "gradescope_unset": bool(gs_pts) and all(abs(v - 1.0) < 1e-9 for v in gs_pts.values()),
            "unset": [x.id for x in undecided(p)], "default": DEFAULT_POINTS,
        }
        return {
            "id": pid, "title": p.title, "root": str(p.root), "config": p.config.model_dump(mode="json"),
            "mode": p.config.mode, "exam": self._exam_info(p) if p.is_exam else None,
            "points": points,
            "materials": mats, "check": {"errors": errors, "warnings": warnings},
            "approval": {"ok": ok, "reasons": reasons, "record": rec}, "inputs": inputs, "sources": sources,
            "gate": {"ok": gate_ok, "reasons": gate_reasons, "require_approval": p.config.grading.require_approval},
            "rubric": rub, "grades": counts, "cost": _usage_cost(store.data.get("usage", {})),
            "running_job": busy.to_dict(since=10**9) if busy else None,
            "report": {"html": (p.results_dir / "report.html").exists(), "csv": csv_path(p).exists(),
                       "csv_name": csv_path(p).name},
        }

    def _exam_info(self, p: Project) -> dict:
        """Where the answers are and what was found there (exam mode)."""
        from autograder.exam import answers_path, class_list_files, from_gradescope, list_exams, read_class_list, read_students_file

        src = answers_path(p)
        info = {"answers": str(src) if src else None, "exists": bool(src and src.exists()),
                "is_file": bool(src and src.is_file()), "pages_per_exam": p.config.exam.pages_per_exam,
                "from_gradescope": from_gradescope(p), "exams": None, "error": None,
                "class_list": [f.name for f in class_list_files(p)], "class_size": None, "listed": 0}
        try:
            info["exams"] = len(list_exams(p))
        except Exception as e:  # shown on the page
            info["error"] = str(e)
        try:
            info["class_size"] = len(read_class_list(p)) if info["class_list"] else None
        except Exception as e:
            info["error"] = info["error"] or str(e)
        info["listed"] = len(read_students_file(p))
        return info

    def save_config(self, q, body, pid):
        p = self.project(pid)
        try:
            cfg = ProjectConfig.model_validate(body.get("config") or {})
        except Exception as e:
            raise ApiError(400, f"Settings not saved: {e}")
        cfg_file = p.root / CONFIG_NAME
        backup = p.root / (CONFIG_NAME + ".bak")
        if "#" in cfg_file.read_text() and not backup.exists():
            shutil.copy2(cfg_file, backup)  # keep the hand-written comments somewhere
        old = {x.id: x.points for x in p.config.questions}
        changed = [x.id for x in cfg.questions if x.id in old and abs(old[x.id] - x.points) > 1e-9]
        g_old, g_new = p.config.grading, cfg.grading
        if (g_old.provider, g_old.model) != (g_new.provider, g_new.model):
            self._remember_model(g_new.provider, g_new.model)
        if changed and self.busy_job(pid):
            raise ApiError(409, "A task is running for this homework. Change the points when it finishes.")
        if any(not x.points > 0 for x in cfg.questions):
            raise ApiError(400, "Settings not saved: every problem needs more than 0 points.")
        for x in cfg.questions:
            if x.id in changed:
                x.points_from = "you"
        p.config = cfg
        p.save()
        out = {"config": p.config.model_dump(mode="json")}
        if changed:
            from autograder.points import mismatches, rescale_to_points, summary_lines

            res = {"changed": [{"id": i, "from": old[i], "to": next(x.points for x in cfg.questions if x.id == i)} for i in changed],
                   **rescale_to_points(p, changed, store=self.store(p)), "gradescope": mismatches(p)}
            out["points"] = {**res, "lines": summary_lines(res)}
        return out

    def set_model(self, q, body, pid):
        """Body: {"purpose": "grade"|"prepare", "model": id or short name, "provider": optional}.
        For "prepare" an empty model means: the same as the grading model."""
        p = self.project(pid)
        g = p.config.grading
        purpose = body.get("purpose") or "grade"
        if purpose == "prepare":
            if not str(body.get("model") or "").strip():
                g.prepare_model = None
            else:
                _, g.prepare_model = self._pick_model({"model": body.get("model"), "provider": g.provider})
        elif purpose == "grade":
            provider, model = self._pick_model(body)
            if not provider:
                raise ApiError(400, "No model given.")
            if provider != g.provider:
                g.base_url = None  # an API address belongs to one provider
            g.provider, g.model = provider, model
            self._remember_model(provider, model)
        else:
            raise ApiError(400, "purpose must be grade or prepare")
        self._backup_config(p)
        p.config = ProjectConfig.model_validate(p.config.model_dump(mode="json"))
        p.save()
        g = p.config.grading
        return {"config": p.config.model_dump(mode="json"), "provider": g.provider, "model": g.model,
                "prepare_model": g.prepare_model, "key": api_key_status(provider=g.provider)}

    def set_harshness(self, q, body, pid):
        """Body: {"harshness": "harsh"|"standard"|"angelic"}. Grades already made stay as they are."""
        p = self.project(pid)
        value = body.get("harshness")
        if value not in get_args(Harshness):
            raise ApiError(400, "harshness must be harsh, standard or angelic")
        self._backup_config(p)
        p.config.grading.harshness = value
        p.save()
        return {"config": p.config.model_dump(mode="json")}

    def _backup_config(self, p: Project) -> None:
        cfg_file, backup = p.root / CONFIG_NAME, p.root / (CONFIG_NAME + ".bak")
        if cfg_file.exists() and "#" in cfg_file.read_text() and not backup.exists():
            shutil.copy2(cfg_file, backup)  # keep the hand-written comments somewhere

    def set_points(self, q, body, pid):
        """Body: {"points": {"<question id>": <points>, ...}}. Rescales rubric.md and the grades."""
        from autograder.points import set_points, summary_lines

        p = self.project(pid)
        if self.busy_job(pid):
            raise ApiError(409, "A task is running for this homework. Change the points when it finishes.")
        values = body.get("points")
        if not isinstance(values, dict) or not values:
            raise ApiError(400, "No points given.")
        try:
            res = set_points(p, {str(k): v for k, v in values.items()}, store=self.store(p))
        except ValueError as e:
            raise ApiError(400, str(e))
        return {**res, "lines": summary_lines(res), "config": p.config.model_dump(mode="json")}

    def _material_name(self, name: str, p: Project | None = None) -> str:
        from autograder.materials import EXAM_MATERIALS, materials_for

        if name not in (materials_for(p) if p is not None else EXAM_MATERIALS):
            raise ApiError(404, "unknown material")
        return name

    def get_material(self, q, body, pid, name):
        p = self.project(pid)
        f = p.material(self._material_name(name, p))
        return {"name": name, "file": f.name, "exists": f.exists(), "text": f.read_text(encoding="utf-8") if f.exists() else ""}

    def put_material(self, q, body, pid, name):
        p = self.project(pid)
        f = p.material(self._material_name(name, p))
        text = body.get("text")
        if not isinstance(text, str):
            raise ApiError(400, "missing text")
        if name == "students":
            from autograder.exam import students_csv_error

            err = students_csv_error(text)
            if err:
                raise ApiError(400, f"students.csv not saved: {err}.")
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, f)
        out = {"saved": True, "points": None}
        if name == "rubric" and not self.busy_job(pid):  # points typed into a heading count for a problem without points
            from autograder.points import decide_points

            out["points"] = decide_points(p, None, store=self.store(p), log=lambda m: None)
        return out

    def validate_rubric(self, q, body, pid):
        p = self.project(pid)
        text = body.get("text")
        if text is None:
            f = p.material("rubric")
            text = f.read_text(encoding="utf-8") if f.exists() else ""
        try:
            rub = Rubric.from_markdown(text)
            rub.validate()
        except RubricError as e:
            return {"ok": False, "error": str(e)}
        return {
            "ok": True, "warnings": rub.warnings(p.config.questions),
            "questions": [{"id": x.id, "title": x.title, "points": x.points, "scoring": x.scoring,
                           "items": len(x.items)} for x in rub.questions],
            "items": len(rub.all_item_ids), "points": rub.total_points,
        }

    def add_inputs(self, q, body, pid, kind):
        p = self.project(pid)
        if kind not in input_kinds(p):
            raise ApiError(404, "unknown input kind")
        dest = p.resolve(getattr(p.config.inputs, kind))
        dest.mkdir(parents=True, exist_ok=True)
        added = []
        paths = [Path(src).expanduser() for src in _list(body.get("paths"))]
        for s in paths:
            if not s.is_file():
                raise ApiError(400, f"{s} is not a file")
            if kind == "students":
                from autograder.exam import CLASS_LIST_EXT

                if s.suffix.lower() not in CLASS_LIST_EXT:
                    raise ApiError(400, f"{s.name}: the class list must be a CSV file (.csv, .tsv or .txt); "
                                        "export it from your spreadsheet or Canvas as CSV.")
        for s in paths:
            shutil.copy2(s, dest / s.name)
            added.append(s.name)
        return {"added": added}

    def remove_input(self, q, body, pid, kind, fname):
        p = self.project(pid)
        if kind not in input_kinds(p) or "/" in fname or fname.startswith("."):
            raise ApiError(400, "bad file name")
        folder = p.resolve(getattr(p.config.inputs, kind))
        f = self._inside(folder, folder / fname)
        if not f.is_file():
            raise ApiError(404, "no such file")
        trash = p.state_dir / "removed_inputs"
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), trash / f"{int(time.time())}_{f.name}")  # recoverable, not deleted
        return {"removed": fname}

    def prepare(self, q, body, pid):
        from autograder.materials import check_materials, material_label, materials_for, prepare

        p = self.project(pid)
        force = [x for x in _list(body.get("regenerate")) if x in materials_for(p)]
        llm = self._llm(p, purpose="prepare")

        def usage_line(job):
            c = llm.cost()
            if llm.usage.requests:
                job.log(f"API usage: {llm.usage.requests} requests" + (f", about ${c:.2f}" if c is not None else ""))
            return c

        def fn(job):
            job.log("Preparing materials" + (f" (regenerating {', '.join(force)})" if force else "") + " …")
            try:
                done = prepare(p, llm, force=force, log=job.log, cancel=job.cancel, store=self.store(p))
            except BaseException:
                usage_line(job)  # failed requests are billed too; show what was spent
                raise
            for k, v in done.items():
                job.log(f"{material_label(p, k)}: {v}")
            if not done:
                job.log("All materials already exist. Tick ‘regenerate’ to redo one.")
            c = usage_line(job)
            errors, warnings = check_materials(p)
            for w in warnings:
                job.log(f"warning: {w}")
            for e in errors:
                job.log(f"error: {e}")
            job.log("You can read and edit the files now (optional), or go straight to grading.")
            return {"done": done, "cost": c}

        return self.start_job("prepare", "Prepare materials", pid, fn)

    def import_rubric(self, q, body, pid):
        from autograder.materials import banner, rubric_from_gradescope_export

        p = self.project(pid)
        src = Path(body["evaluations_dir"]).expanduser() if body.get("evaluations_dir") else p.resolve(p.config.gradescope.evaluations_dir)
        if not src or not src.exists():
            raise ApiError(400, "Set the Gradescope ‘Export Evaluations’ folder in Settings first.")
        dest = p.material("rubric")
        if dest.exists() and not body.get("force"):
            raise ApiError(409, "materials/rubric.md already exists.")
        rub = rubric_from_gradescope_export(p, src)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(banner(f"imported from the Gradescope rubric in {src.name}") + rub.to_markdown(), encoding="utf-8")
        return {"questions": len(rub.questions), "items": len(rub.all_item_ids)}

    def approve(self, q, body, pid):
        from autograder.materials import approve

        p = self.project(pid)
        reviewer = (body.get("reviewer") or "").strip() or getpass.getuser()
        try:
            rec = approve(p, reviewer)
        except RuntimeError as e:
            raise ApiError(400, str(e))
        return {"record": rec}

    def roster(self, q, body, pid):
        from autograder.results import pending_review
        from autograder.roster import build_roster, section_counts

        p = self.project(pid)
        try:
            subs, missing = build_roster(p)
        except FileNotFoundError as e:
            raise ApiError(400, f"{e}." if p.is_exam else f"{e}. Check the Gradescope export paths in Settings.")
        except ValueError as e:  # exam: no or unreadable answers
            raise ApiError(400, str(e))
        store = self.store(p).snapshot()
        try:
            questions = [{"id": x.id, "title": x.title, "points": x.points} for x in Rubric.load(p.material("rubric")).questions]
        except (OSError, RubricError):
            questions = [{"id": x.id, "title": x.title, "points": x.points} for x in p.config.questions]
        rows = []
        for s in subs:
            qs = store.submissions.get(s.submission_id, {}).get("questions", {})
            rows.append({
                "id": s.submission_id, "name": s.display_name, "emails": s.emails, "sections": s.sections,
                "uids": s.uids, "source": s.source,
                "late_hours": round(s.lateness_hours, 2), "pdf": s.pdf_path is not None,
                "graded": sorted(k for k, r in qs.items() if r.get("status") == "graded"),
                "pending": sum(pending_review(r) for r in qs.values()),
            })
        return {
            "sections": section_counts(subs), "default_sections": p.config.grading.sections,
            "submissions": rows, "questions": questions,
            "missing": [{"name": m.name, "email": m.email, "uid": m.sid, "sections": m.sections} for m in missing],
            "mode": p.config.mode,
        }

    def _plan(self, p: Project, body: dict):
        from autograder.grader import plan_jobs

        rubric = self._rubric(p)
        subs, selected, _ = self._selection(p, body)
        if not selected:
            raise ApiError(400, "No submissions match the selection.")
        try:
            jobs, skipped = plan_jobs(p, rubric, selected, _list(body.get("questions")), self.store(p), bool(body.get("force")))
        except ValueError as e:
            raise ApiError(400, str(e))
        return rubric, selected, jobs, skipped

    def estimate(self, q, body, pid):
        from autograder.grader import estimate

        p = self.project(pid)
        if self.busy_job(pid):
            raise ApiError(409, "A task is running for this homework; estimate when it finishes.")
        _, selected, jobs, skipped = self._plan(p, body)
        est = estimate(p, jobs) if jobs else None
        return {"submissions": len(selected), "jobs": len(jobs), "skipped": skipped, "estimate": est,
                "model": p.config.grading.model}

    def grade(self, q, body, pid):
        from autograder.grader import run_grading
        from autograder.materials import check_materials, grading_gate

        p = self.project(pid)
        ok, reasons = grading_gate(p)
        if not ok:
            if check_materials(p)[0]:
                raise ApiError(400, "Grading needs the materials first: " + "; ".join(reasons))
            raise ApiError(400, "Grading is locked until the materials are approved (you turned on "
                                "“Require approval” in Settings): " + "; ".join(reasons))
        rubric, selected, jobs, skipped = self._plan(p, body)
        if not jobs:
            raise ApiError(400, "Nothing to grade: everything selected already has a grade (tick ‘regrade’ to redo).")
        llm = self._llm(p)
        workers = int(_num(body.get("workers"), p.config.grading.workers))

        def fn(job):
            store = self.store(p)  # the instance _plan loaded; shared with review edits while grading
            for s in skipped:
                job.log(f"skip: {s}")
            job.log(f"Grading {len(jobs)} question(s) for {len(selected)} {'exam' if p.is_exam else 'submission'}(s) with {llm.model} …")
            job.set_progress(0, len(jobs))
            counts = run_grading(p, rubric, jobs, llm, store, workers=workers, progress=job.log,
                                 cancel=job.cancel, on_progress=job.set_progress)
            c = llm.cost()
            job.log(f"Done: {counts['graded']} graded, {counts['flagged']} flagged for review, {counts['errors']} errors"
                    + (f", {counts['cancelled']} not started (cancelled)" if counts.get("cancelled") else "")
                    + (f". API cost about ${c:.2f}." if c is not None else "."))
            return {"counts": counts, "cost": c}

        return self.start_job("grade", f"Grading {len(jobs)} question(s)", pid, fn)

    def grades(self, q, body, pid):
        from autograder.report import collect, comparison
        from autograder.results import pending_review
        from autograder.roster import build_roster

        p = self.project(pid)
        rubric = self._rubric(p)
        store = self.store(p).snapshot()
        subs, _ = build_roster(p)
        rows = collect(p, rubric, store, subs)
        out = []
        for r in rows:
            sub = r["sub"]
            cells = {}
            for qid, v in r["q"].items():
                raw, eff = v["raw"], v["eff"]
                cells[qid] = {
                    "status": raw.get("status"), "score": eff["score"] if eff else None,
                    "source": eff["source"] if eff else None, "pending": pending_review(raw),
                    "reviewed": bool(raw.get("reviewed")), "confidence": raw.get("confidence"),
                    "reason": raw.get("review_reason") or raw.get("error") or "",
                    "gs": sub.existing_scores.get(qid),
                }
            ex = [sub.existing_scores.get(x.id) for x in rubric.questions]
            out.append({
                "id": sub.submission_id, "name": sub.display_name, "emails": sub.emails, "sections": sub.sections,
                "uids": sub.uids, "source": sub.source,
                "late_hours": round(sub.lateness_hours, 2), "total": r["total"], "complete": r["complete"],
                "pending": r["flagged"], "cells": cells,
                "gs_total": sum(ex) if ex and all(v is not None for v in ex) else None,
            })
        graded_ids = {r["id"] for r in out}
        return {
            "questions": [{"id": x.id, "title": x.title, "points": x.points} for x in rubric.questions],
            "total_points": rubric.total_points, "rows": out, "comparison": comparison(rubric, rows),
            "ungraded": [{"id": s.submission_id, "name": s.display_name} for s in subs if s.submission_id not in graded_ids],
            "cost": _usage_cost(store.data.get("usage", {})),
        }

    def _find_sub(self, p: Project, sid: str):
        from autograder.roster import build_roster

        subs, _ = build_roster(p)
        return next((s for s in subs if s.submission_id == sid), None)

    def detail(self, q, body, pid, sid, qid):
        from autograder.grader import prepare_pages
        from autograder.pdf import select_pages
        from autograder.results import effective, pending_review

        p = self.project(pid)
        rubric = self._rubric(p)
        rq = rubric.question(qid)
        if rq is None:
            raise ApiError(404, f"no question {qid} in the rubric")
        raw = self.store(p).snapshot().get(sid, qid)
        sub = self._find_sub(p, sid)
        if raw is None and sub is None:
            raise ApiError(404, "no such submission")
        pages = []
        if sub is not None and sub.pdf_path is not None:
            infos = prepare_pages(p, sub)
            sel, scope = select_pages(infos, qid, p.config.grading.page_routing)
            used = set((raw or {}).get("pages_used") or [x.number for x in sel])
            for x in infos:
                if x.kind != "content" or not x.image:
                    continue
                pages.append({
                    "number": x.number, "tags": x.tags, "auto_tags": x.auto_tags, "used": x.number in used,
                    "url": f"/api/p/{pid}/page/{sid}/{Path(x.image).name}",
                })
        graded = bool(raw) and raw.get("status") == "graded"
        return {
            "submission_id": sid, "student": sub.display_name if sub else sid,
            "emails": sub.emails if sub else [], "sections": sub.sections if sub else [],
            "uids": sub.uids if sub else [], "source": sub.source if sub else "",
            "late_hours": round(sub.lateness_hours, 2) if sub else None,
            "question": {
                "id": rq.id, "title": rq.title, "points": rq.points, "scoring": rq.scoring, "notes": rq.notes,
                "items": [{"id": i.id, "description": i.description, "weight": i.weight, "signed": i.signed(rq.scoring)}
                          for i in rq.items],
            },
            "raw": raw, "effective": effective(raw, rubric, qid) if graded else None,
            "pending": pending_review(raw) if raw else False,
            "existing_gs": sub.existing_scores.get(qid) if sub else None, "pages": pages,
        }

    def _edit_grade(self, p: Project, sid: str, qid: str):
        store = self.store(p)
        if sid not in store.submissions or qid not in store.submissions[sid].get("questions", {}):
            raise ApiError(404, "no grade for this question yet")
        return store

    def override(self, q, body, pid, sid, qid):
        from autograder.grader import late_adjustment
        from autograder.results import now

        p = self.project(pid)
        rq = self._rubric(p).question(qid)
        if rq is None:
            raise ApiError(404, f"no question {qid}")
        ids = _list(body.get("applied_item_ids"))
        bad = [i for i in ids if rq.item(i) is None]
        if bad:
            raise ApiError(400, f"unknown rubric item(s) for Q{qid}: {', '.join(bad)}")
        adj = _num(body.get("point_adjustment"), 0.0)
        ov = {"by": (body.get("by") or "").strip() or getpass.getuser(), "at": now(),
              "applied_item_ids": ids, "point_adjustment": adj, "comment": str(body.get("comment") or "")}
        store = self._edit_grade(p, sid, qid)
        with store.editing() as data:
            rec = data["submissions"][sid]
            res = rec["questions"][qid]
            if res.get("status") != "graded" and "late_adjustment" not in res:
                la, lc = late_adjustment(p.config.late_policy, float(rec.get("lateness_hours") or 0), rq.points)
                res["late_adjustment"], res["late_comment"] = la, lc
            res.setdefault("max_points", rq.points)
            res["status"] = "graded"
            res["override"] = ov
            res["reviewed"] = True
        return self.detail(q, body, pid, sid, qid)

    def accept(self, q, body, pid, sid, qid):
        from autograder.results import now

        p = self.project(pid)
        store = self._edit_grade(p, sid, qid)
        with store.editing() as data:
            res = data["submissions"][sid]["questions"][qid]
            if res.get("status") != "graded":
                raise ApiError(400, "This question failed to grade; regrade it or set the grade by hand.")
            res["reviewed"], res["reviewed_at"] = True, now()
        return self.detail(q, body, pid, sid, qid)

    def clear_override(self, q, body, pid, sid, qid):
        p = self.project(pid)
        store = self._edit_grade(p, sid, qid)
        with store.editing() as data:
            res = data["submissions"][sid]["questions"][qid]
            if res.get("override"):
                res["previous_override"] = res.pop("override")
            res["reviewed"] = False
            res.pop("reviewed_at", None)
        return self.detail(q, body, pid, sid, qid)

    def regrade(self, q, body, pid, sid, qid):
        return self.grade(q, {"students": [sid], "questions": [qid], "force": True, "workers": 1}, pid)

    def page_image(self, q, body, pid, sid, fname):
        p = self.project(pid)
        f = self._inside(p.pages_dir, p.pages_dir / sid / fname)
        if not f.is_file():
            raise ApiError(404, "page not rendered")
        return FileResponse(f, "image/jpeg")

    def report(self, q, body, pid):
        from autograder.report import collect, write_reports
        from autograder.roster import build_roster

        p = self.project(pid)
        rubric = self._rubric(p)
        if not p.grades_path.exists():
            raise ApiError(400, "No grades yet.")
        store = self.store(p).snapshot()
        subs, _ = build_roster(p)
        rows = collect(p, rubric, store, subs)
        csv_path, html_path = write_reports(p, rubric, store, rows)
        if body.get("open"):
            self._open(html_path)
        return {"csv": str(csv_path), "html": str(html_path)}

    def exam_scores(self, q, body, pid):
        """The exam score sheet as it would be written to results/exam_scores.csv (exam mode)."""
        from autograder.report import collect, csv_path, exam_table
        from autograder.roster import build_roster

        p = self.project(pid)
        if not p.is_exam:
            raise ApiError(400, "Only exams have a score sheet; homework grades go to Gradescope.")
        rubric = self._rubric(p)
        store = self.store(p).snapshot()
        try:
            subs, missing = build_roster(p)
        except (FileNotFoundError, ValueError) as e:
            raise ApiError(400, str(e))
        rows = collect(p, rubric, store, subs)
        table = exam_table(rubric, rows, subs)
        graded = {r["sub"].submission_id for r in rows}
        f = csv_path(p)
        return {
            **table, "csv": str(f), "csv_exists": f.exists(), "csv_modified": f.stat().st_mtime if f.exists() else None,
            "graded_after_csv": bool(f.exists() and p.grades_path.exists() and p.grades_path.stat().st_mtime > f.stat().st_mtime),
            "exams": len(subs), "ungraded": [s.display_name for s in subs if s.submission_id not in graded],
            "flagged": sum(1 for r in rows if r["flagged"]),
            "no_exam": [m.name or m.sid for m in missing],
        }

    def _open(self, path: Path, reveal: bool = False) -> None:
        if sys.platform == "darwin":
            subprocess.run(["open", "-R", str(path)] if reveal else ["open", str(path)], check=False)
        elif reveal:
            webbrowser.open(path.parent.as_uri())
        else:
            webbrowser.open(path.as_uri())

    def reveal(self, q, body, pid):
        p = self.project(pid)
        from autograder.report import csv_path

        targets = {
            "project": (p.root, False), "materials": (p.materials_dir, False), "results": (p.results_dir, False),
            "report": (p.results_dir / "report.html", False), "csv": (csv_path(p), True),
            "grades": (p.grades_path, True), "config": (p.root / CONFIG_NAME, True),
        }
        if p.is_exam:
            from autograder.exam import answers_path

            src = answers_path(p)
            if src:
                targets["answers"] = (src, src.is_file())
            targets["open-csv"] = (csv_path(p), False)
        for kind in input_kinds(p):
            targets[f"inputs:{kind}"] = (p.resolve(getattr(p.config.inputs, kind)), False)
        t = targets.get(body.get("target") or "")
        if t is None:
            raise ApiError(400, "unknown target")
        path, reveal = t
        if not path.exists():
            raise ApiError(404, f"{path.name} does not exist yet")
        self._open(path, reveal)
        return {"opened": str(path)}

    # ---------------------------------------------------------------- upload
    @staticmethod
    def _not_exam(p: Project) -> None:
        if p.is_exam:
            raise ApiError(400, "This is an exam: its scores go to results/exam_scores.csv (Scores tab), not to Gradescope.")

    def upload_plan(self, q, body, pid):
        from autograder.gradescope import GradescopeError
        from autograder.upload import build_plan, save_plan

        p = self.project(pid)
        self._not_exam(p)
        rubric = self._rubric(p)
        if not p.grades_path.exists():
            raise ApiError(400, "No grades yet.")
        if not p.config.gradescope.course_id:
            raise ApiError(400, "Enter the Gradescope course ID first (the number in gradescope.com/courses/<id>).")
        _, selected, _ = self._selection(p, body)
        client = self._gs_client(p)
        opts = {k: bool(body.get(k)) for k in ("overwrite", "include_flagged", "adjustment_only")}
        opts["upload_comments"] = bool(body["upload_comments"]) if "upload_comments" in body else None
        qids = _list(body.get("questions"))

        def fn(job):
            if not client.is_logged_in():
                raise GradescopeError("Not logged in to Gradescope. Log in at the top of this page first.")
            job.log(f"Reading Gradescope for {len(selected)} submission(s) …")
            # read grades.json afresh: it may have changed outside the GUI (e.g. the command line)
            rows = build_plan(p, client, rubric, self.fresh_store(p).snapshot(), selected, question_ids=qids, log=job.log, **opts)
            path = save_plan(p, rows)
            plan_id = uuid.uuid4().hex[:10]
            with self.lock:
                self.plans[pid] = {"id": plan_id, "rows": rows, "created": time.time()}
            n = {a: sum(r.action == a for r in rows) for a in ("write", "skip", "error")}
            job.log(f"Plan: {n['write']} to write, {n['skip']} skipped, {n['error']} errors. Saved to {path}")
            return {"plan_id": plan_id, "counts": n, "rows": [_plan_row(r) for r in rows]}

        return self.start_job("upload-plan", "Preview upload", pid, fn)

    def upload_commit(self, q, body, pid):
        from autograder.upload import execute_plan

        p = self.project(pid)
        self._not_exam(p)
        with self.lock:
            plan = self.plans.get(pid)
        if not plan or plan["id"] != body.get("plan_id"):
            raise ApiError(409, "This preview is out of date. Preview the upload again.")
        if time.time() - plan["created"] > PLAN_TTL_S:
            raise ApiError(409, "The preview is more than 30 minutes old. Preview the upload again.")
        todo = [r for r in plan["rows"] if r.action == "write"]
        if not todo:
            raise ApiError(400, "Nothing to write.")
        client = self._gs_client(p)

        def fn(job):
            with self.lock:
                self.plans.pop(pid, None)  # a plan is used once
            job.set_progress(0, len(todo))
            counts = execute_plan(p, client, plan["rows"], log=job.log, cancel=job.cancel, on_progress=job.set_progress)
            job.set_progress(counts.get("written", 0), len(todo))
            job.log(f"Written: {counts['written']}, verified: {counts['verified']}, problems: {counts['failed']}. "
                    f"Journal: {p.gradescope_dir / 'upload_journal.jsonl'}")
            return {"counts": counts}

        return self.start_job("upload", f"Writing {len(todo)} grade(s) to Gradescope", pid, fn)

    def one_click(self, q, body, pid):
        """Materials -> grade -> (no review) -> report -> upload, as one background job."""
        from autograder.oneclick import OneClickOptions, run_one_click, select

        p = self.project(pid)
        if self.busy_job(pid):
            raise ApiError(409, "A task is running for this homework. Wait for it to finish or stop it first.")
        from autograder.materials import input_files

        if not p.material("problems").exists() and not input_files(p.resolve(p.config.inputs.problems)):
            raise ApiError(400, "Add the exam first (Materials tab → Your files)." if p.is_exam else
                           "Add the problem statement first (Materials tab → Your files).")
        opts = OneClickOptions(
            sections=_list(body.get("sections")) if "sections" in body else None,
            include_unassigned=bool(body.get("include_unassigned")), students=_list(body.get("students")),
            questions=_list(body.get("questions")), workers=int(_num(body.get("workers"), 0)) or None,
            upload=bool(body.get("upload", True)),
            upload_comments=bool(body["upload_comments"]) if "upload_comments" in body else None,
            overwrite=bool(body.get("overwrite")), create_rubric_items=bool(body.get("create_rubric_items", True)),
            adjustment_only=bool(body.get("adjustment_only")),
            no_answer=body.get("no_answer") if body.get("no_answer") in ("full", "hold") else None,
        )
        if p.is_exam:
            opts.upload = False
        try:
            _, selected = select(p, opts)
        except FileNotFoundError as e:
            raise ApiError(400, f"{e}." if p.is_exam else f"{e}. Check the Gradescope export paths in Settings.")
        except ValueError as e:
            raise ApiError(400, str(e))
        if not selected:
            raise ApiError(400, "No exams match the selection." if p.is_exam else "No submissions match the selection.")
        client = None
        if opts.upload:  # check before any money is spent
            if not p.config.gradescope.course_id:
                raise ApiError(400, "Uploading needs the Gradescope course ID (Upload tab). Enter it, or turn upload off.")
            client = self._gs_client(p)
            if not client.is_logged_in():
                raise ApiError(400, "Log in to Gradescope first (Upload tab), or turn upload off.")
        llm = self._llm(p)
        prep_llm = self._llm(p, purpose="prepare") if p.config.grading.prepare_model else None

        def fn(job):
            store = self.fresh_store(p)  # shared with review edits while the job runs
            job.log(f"One-Click Grading of {len(selected)} {'exam' if p.is_exam else 'submission'}(s): grading with {llm.label} ({llm.model})"
                    + (f", materials with {prep_llm.model}." if prep_llm else "."))
            res = run_one_click(p, llm, opts, gs_client=client, store=store, log=job.log, cancel=job.cancel,
                                on_progress=job.set_progress, on_step=lambda s: setattr(job, "step", s),
                                prepare_llm=prep_llm)
            job.log("")
            job.log("Stopped. Everything finished so far is saved." if res.get("stopped") else
                    "One-Click Grading finished. The scores are on the Scores tab (results/exam_scores.csv); change any "
                    "grade on the Review tab, then save the CSV again." if p.is_exam else
                    "One-Click Grading finished. Look at any grade on the Review tab; you can change it and upload again.")
            return res

        return self.start_job("oneclick", "One-Click Grading", pid, fn)

    def push_rubric(self, q, body, pid):
        from autograder.gradescope import GradescopeError
        from autograder.roster import build_roster
        from autograder.upload import push_rubric

        p = self.project(pid)
        self._not_exam(p)
        rubric = self._rubric(p)
        if not p.config.gradescope.course_id:
            raise ApiError(400, "Enter the Gradescope course ID first.")
        commit = bool(body.get("commit"))
        client = self._gs_client(p)

        def fn(job):
            if not client.is_logged_in():
                raise GradescopeError("Not logged in to Gradescope.")
            subs, _ = build_roster(p)
            actions = push_rubric(p, client, rubric, self.fresh_store(p).snapshot(), subs, commit=commit, log=job.log,
                                  cancel=job.cancel)
            for a in actions or ["Gradescope already has every rubric item."]:
                job.log(a)
            failed = [a for a in actions if "(NOT CREATED" in a]
            if failed:
                raise GradescopeError(f"{len(failed)} rubric item(s) could not be created (see above). Click “Create "
                                      "missing items” again in a minute; items already created are not added twice.")
            return {"actions": actions, "commit": commit}

        return self.start_job("push-rubric", "Create rubric items on Gradescope" if commit else "Compare rubric with Gradescope", pid, fn)


def _plan_row(r) -> dict:
    d = asdict(r)
    d.pop("gs_rubric_states", None)
    d["score_text"] = fmt_pts(r.score) if r.score is not None else ""
    return d


# --------------------------------------------------------------------------------------- HTTP
ROUTES: list[tuple[str, re.Pattern, str]] = [
    (m, re.compile("^" + rx + "$"), name)
    for m, rx, name in [
        ("GET", r"/api/state", "state"),
        ("POST", r"/api/settings/api-key", "save_key"),
        ("DELETE", r"/api/settings/api-key", "forget_key"),
        ("POST", r"/api/workspace", "set_workspace"),
        ("POST", r"/api/pick", "pick"),
        ("POST", r"/api/projects", "create_project"),
        ("POST", r"/api/projects/open", "open_project"),
        ("POST", r"/api/projects/forget", "forget_project"),
        ("POST", r"/api/p/(?P<pid>\w+)/delete", "delete_project"),
        ("GET", r"/api/jobs/(?P<jid>\w+)", "job"),
        ("POST", r"/api/jobs/(?P<jid>\w+)/cancel", "cancel_job"),
        ("GET", r"/api/gradescope/status", "gs_status"),
        ("POST", r"/api/gradescope/login", "gs_login"),
        ("POST", r"/api/gradescope/login-browser", "gs_login_browser"),
        ("POST", r"/api/gradescope/logout", "gs_logout"),
        ("GET", r"/api/p/(?P<pid>\w+)", "overview"),
        ("PUT", r"/api/p/(?P<pid>\w+)/config", "save_config"),
        ("POST", r"/api/p/(?P<pid>\w+)/points", "set_points"),
        ("POST", r"/api/p/(?P<pid>\w+)/model", "set_model"),
        ("POST", r"/api/p/(?P<pid>\w+)/harshness", "set_harshness"),
        ("GET", r"/api/p/(?P<pid>\w+)/material/(?P<name>\w+)", "get_material"),
        ("PUT", r"/api/p/(?P<pid>\w+)/material/(?P<name>\w+)", "put_material"),
        ("POST", r"/api/p/(?P<pid>\w+)/rubric/validate", "validate_rubric"),
        ("POST", r"/api/p/(?P<pid>\w+)/inputs/(?P<kind>\w+)", "add_inputs"),
        ("DELETE", r"/api/p/(?P<pid>\w+)/inputs/(?P<kind>\w+)/(?P<fname>[^/]+)", "remove_input"),
        ("POST", r"/api/p/(?P<pid>\w+)/prepare", "prepare"),
        ("POST", r"/api/p/(?P<pid>\w+)/import-rubric", "import_rubric"),
        ("POST", r"/api/p/(?P<pid>\w+)/approve", "approve"),
        ("GET", r"/api/p/(?P<pid>\w+)/roster", "roster"),
        ("POST", r"/api/p/(?P<pid>\w+)/estimate", "estimate"),
        ("POST", r"/api/p/(?P<pid>\w+)/grade", "grade"),
        ("GET", r"/api/p/(?P<pid>\w+)/grades", "grades"),
        ("GET", r"/api/p/(?P<pid>\w+)/grades/(?P<sid>[\w-]+)/(?P<qid>[\w.]+)", "detail"),
        ("POST", r"/api/p/(?P<pid>\w+)/grades/(?P<sid>[\w-]+)/(?P<qid>[\w.]+)/override", "override"),
        ("POST", r"/api/p/(?P<pid>\w+)/grades/(?P<sid>[\w-]+)/(?P<qid>[\w.]+)/accept", "accept"),
        ("POST", r"/api/p/(?P<pid>\w+)/grades/(?P<sid>[\w-]+)/(?P<qid>[\w.]+)/clear-override", "clear_override"),
        ("POST", r"/api/p/(?P<pid>\w+)/grades/(?P<sid>[\w-]+)/(?P<qid>[\w.]+)/regrade", "regrade"),
        ("GET", r"/api/p/(?P<pid>\w+)/page/(?P<sid>[\w-]+)/(?P<fname>p\d+\.jpg)", "page_image"),
        ("POST", r"/api/p/(?P<pid>\w+)/report", "report"),
        ("GET", r"/api/p/(?P<pid>\w+)/exam-scores", "exam_scores"),
        ("POST", r"/api/p/(?P<pid>\w+)/reveal", "reveal"),
        ("POST", r"/api/p/(?P<pid>\w+)/upload/plan", "upload_plan"),
        ("POST", r"/api/p/(?P<pid>\w+)/upload/commit", "upload_commit"),
        ("POST", r"/api/p/(?P<pid>\w+)/push-rubric", "push_rubric"),
        ("POST", r"/api/p/(?P<pid>\w+)/oneclick", "one_click"),
    ]
]

CSP = (
    "default-src 'self'; script-src 'self' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'none'"
)


class Handler(BaseHTTPRequestHandler):
    server_version = "AutoGrader"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # quiet; errors are printed separately
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    # ------------------------------------------------------------------
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, default=str).encode(), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _dispatch(self, method: str) -> None:
        if not self._host_ok():
            return self._send(403, b"Forbidden", "text/plain")
        url = urlparse(self.path)
        path = url.path
        if method == "GET" and path in ("/", "/index.html"):
            html = (STATIC / "index.html").read_text(encoding="utf-8").replace("{{TOKEN}}", self.app.token)
            return self._send(200, html.encode(), "text/html; charset=utf-8", {"Content-Security-Policy": CSP})
        if method == "GET" and path.startswith("/static/"):
            f = (STATIC / path[len("/static/"):]).resolve()
            if STATIC.resolve() not in f.parents or not f.is_file():
                return self._send(404, b"Not found", "text/plain")
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            return self._send(200, f.read_bytes(), ctype)
        if method == "GET" and path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if not path.startswith("/api/"):
            return self._send(404, b"Not found", "text/plain")

        q = parse_qs(url.query)
        token = self.headers.get("X-AutoGrader-Token") or (q.get("t") or [""])[0]
        if not secrets.compare_digest(token.encode(), self.app.token.encode()):
            return self._json(403, {"error": "Bad or missing token. Reload the page."})
        body: dict = {}
        if method in ("POST", "PUT", "DELETE"):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self._json(413, {"error": "request too large"})
            raw = self.rfile.read(n) if n else b""
            if raw:
                if "application/json" not in (self.headers.get("Content-Type") or ""):
                    return self._json(415, {"error": "expected JSON"})
                try:
                    body = json.loads(raw)
                except ValueError:
                    return self._json(400, {"error": "invalid JSON"})
                if not isinstance(body, dict):
                    return self._json(400, {"error": "expected a JSON object"})
        for m, rx, name in ROUTES:
            if m != method:
                continue
            mt = rx.match(path)
            if not mt:
                continue
            kwargs = {k: unquote(v) for k, v in mt.groupdict().items()}
            try:
                result = getattr(self.app, name)(q, body, **kwargs)
            except ApiError as e:
                return self._json(e.status, {"error": e.message})
            except FileNotFoundError as e:
                return self._json(400, {"error": str(e)})
            except ValueError as e:
                from autograder.exam import ExamError  # e.g. an exam whose answers are not set

                if not isinstance(e, ExamError):
                    traceback.print_exc()
                    return self._json(500, {"error": f"{e.__class__.__name__}: {e}"})
                return self._json(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                return self._json(500, {"error": f"{e.__class__.__name__}: {e}"})
            if isinstance(result, FileResponse):
                return self._send(200, result.path.read_bytes(), result.content_type, {"Cache-Control": "private, max-age=3600"})
            return self._json(200, result)
        return self._json(404, {"error": f"no endpoint {method} {path}"})


def make_server(app: App, port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.app = app  # type: ignore[attr-defined]
    return server


def serve(workspace: str | None = None, port: int = 0, open_browser: bool = True) -> int:
    app = App(workspace)
    try:
        server = make_server(app, port)
    except OSError as e:
        print(f"Could not start the GUI on port {port}: {e}")
        return 1
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"AutoGrader is running at {url}")
    print(f"Homework folder: {app.workspace}")
    print("Keep this window open while you use AutoGrader. Press Ctrl+C (or close the window) to quit.")
    if open_browser:
        threading.Timer(0.4, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
