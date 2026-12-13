"""Minimal Gradescope web client.

Gradescope has no public grading API. This client talks to the same endpoints Gradescope's own
grading page uses (as also done by the open-source gradescope-mcp project):

* ``GET  /courses/{c}/questions/{q}/submissions/{qs}/grade`` - the grading page. Its
  ``data-react-class="SubmissionGrader"`` element carries JSON props (rubric items, current
  evaluation, owner names, save URL) and ``<meta name="csrf-token">`` carries the CSRF token.
* ``POST {props.urls.save_grade}`` - JSON body
  ``{"rubric_items": {"<id>": {"score": "true"|"false"}}, "question_submission_evaluation": {"points": adj, "comments": text}}``
* ``POST /courses/{c}/questions/{q}/rubric_items`` - create a rubric item (form fields
  ``rubric_item[description]``, ``rubric_item[weight]``).
* ``GET  /courses/{c}/assignments/{a}/grade.json`` - question list of an assignment.

Because these are internal endpoints they can change without notice; every write is read back
and verified. Credentials are never stored - only the session cookies, in a file readable only by
you (``~/.autograder/gradescope_session.json``).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from bs4 import BeautifulSoup

DEFAULT_COOKIE_FILE = Path.home() / ".autograder" / "gradescope_session.json"
USER_AGENT = "AutoGrader/0.1 (+python-requests)"
# Answers that mean "try again in a moment": rate limited, or a passing server problem.
TRANSIENT_STATUS = {429, 500, 502, 503, 504}


class GradescopeError(RuntimeError):
    pass


class NotLoggedIn(GradescopeError):
    pass


@dataclass
class GradingContext:
    url: str
    props: dict
    csrf: str

    @property
    def rubric_items(self) -> list[dict]:
        items = self.props.get("rubric_items")
        if items is None:
            items = (self.props.get("question") or {}).get("rubric") or []
        return [i for i in items if i.get("id") is not None]

    @property
    def applied_ids(self) -> set[str]:
        return {
            str(e.get("rubric_item_id"))
            for e in self.props.get("rubric_item_evaluations") or []
            if e.get("present") in (True, "true")
        }

    @property
    def evaluation(self) -> dict:
        return self.props.get("evaluation") or {}

    @property
    def submission(self) -> dict:
        return self.props.get("submission") or {}

    @property
    def question(self) -> dict:
        return self.props.get("question") or {}

    @property
    def save_url(self) -> str | None:
        return (self.props.get("urls") or {}).get("save_grade")

    @property
    def owner_names(self) -> list[str]:
        names = self.submission.get("owner_names") or self.submission.get("owners") or []
        if isinstance(names, str):
            names = re.split(r",| and ", names)
        out = []
        for n in names:
            if isinstance(n, dict):
                n = n.get("name", "")
            if str(n).strip():
                out.append(str(n).strip())
        return out

    @property
    def is_graded(self) -> bool:
        return bool(self.submission.get("graded"))

    @property
    def scoring_type(self) -> str | None:
        st = self.question.get("scoring_type")
        return str(st).lower() if st else None


def item_weight(item: dict) -> float:
    for k in ("weight", "points", "score"):
        if item.get(k) is not None:
            try:
                return float(item[k])
            except (TypeError, ValueError):
                pass
    return 0.0


def item_description(item: dict) -> str:
    return str(item.get("description") or item.get("text") or item.get("title") or "")


class GradescopeClient:
    def __init__(self, base_url: str = "https://www.gradescope.com", cookie_file: Path | None = None, delay: float = 0.5):
        self.base_url = base_url.rstrip("/")
        self.cookie_file = cookie_file or DEFAULT_COOKIE_FILE
        self.delay = delay
        # Pauses (seconds) before each retry of a request Gradescope did not answer properly.
        self.retry_waits: tuple[float, ...] = (3.0, 10.0, 30.0)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self._load_cookies()

    # ------------------------------------------------------------------ cookies
    def _load_cookies(self) -> None:
        if not self.cookie_file.exists():
            return
        try:
            for c in json.loads(self.cookie_file.read_text()):
                self.session.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
        except (ValueError, KeyError):
            pass

    def save_cookies(self) -> None:
        self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
        data = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in self.session.cookies]
        fd = os.open(self.cookie_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)

    def logout_local(self) -> None:
        if self.cookie_file.exists():
            self.cookie_file.unlink()
        self.session.cookies.clear()

    # ------------------------------------------------------------------ login
    def login_password(self, email: str, password: str) -> None:
        """Gradescope email/password login (not school SSO)."""
        r = self.session.get(self.base_url + "/", timeout=30)
        soup = BeautifulSoup(r.text, "html.parser")
        tok = soup.select_one('form[action="/login"] input[name="authenticity_token"]')
        if tok is None or not tok.get("value"):
            raise GradescopeError(f"could not find Gradescope's login form (HTTP {r.status_code})")
        form = {
            "utf8": "✓",
            "authenticity_token": tok["value"],
            "session[email]": email,
            "session[password]": password,
            "session[remember_me]": "0",
            "commit": "Log In",
            "session[remember_me_sso]": "0",
        }
        r = self.session.post(self.base_url + "/login", data=form, timeout=30)
        path = requests.utils.urlparse(r.url).path
        if not r.history or path in ("/login", "/account/auth") or 'name="session[password]"' in r.text:
            raise GradescopeError("Gradescope login failed (wrong email/password, or your school uses SSO: use --browser)")
        self.save_cookies()

    def login_browser(self, timeout_s: int = 600) -> None:
        """Open a real browser window; you log in (school SSO, Duo, ...); cookies are kept."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise GradescopeError(
                "Browser login needs Playwright: pip install playwright && python -m playwright install chromium"
            ) from e
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)
            ctx = browser.new_context()
            page = ctx.new_page()
            page.goto(self.base_url + "/login")
            print("A browser window opened. Log in to Gradescope there; it closes by itself afterwards.")
            page.wait_for_url(re.compile(r".*/(account|courses)(/.*)?$"), timeout=timeout_s * 1000)
            for c in ctx.cookies():
                if "gradescope" in c.get("domain", ""):
                    self.session.cookies.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
            browser.close()
        self.save_cookies()

    def is_logged_in(self) -> bool:
        try:
            r = self.session.get(self.base_url + "/account", timeout=30)
        except requests.RequestException:
            return False
        path = requests.utils.urlparse(r.url).path
        return r.status_code == 200 and not path.startswith("/login") and "session[password]" not in r.text

    # ------------------------------------------------------------------ requests
    def _request(self, method: str, url: str, *, repeatable: bool, **kw) -> requests.Response:
        """Send a request, retrying after a pause when Gradescope is busy or briefly unreachable.

        `repeatable`: sending it twice does no harm (reads; saving a grade sets the same state again).
        Otherwise only a 429 (refused before anything was done) is retried; the caller checks the rest."""
        path = requests.utils.urlparse(url).path
        for attempt in range(len(self.retry_waits) + 1):
            last = attempt == len(self.retry_waits)
            try:
                r = self.session.request(method, url, **kw)
            except requests.RequestException as e:
                if last or not repeatable:
                    raise GradescopeError(f"{method} {path}: no answer from Gradescope ({e.__class__.__name__}: {e})") from e
                self._pause(None, attempt)
                continue
            if r.status_code in TRANSIENT_STATUS and not last and (repeatable or r.status_code == 429):
                self._pause(r, attempt)
                continue
            return r
        raise AssertionError("unreachable")

    def _pause(self, r: requests.Response | None, attempt: int) -> None:
        wait = self.retry_waits[attempt]
        if r is not None and (r.headers.get("Retry-After") or "").strip().isdigit():
            wait = min(float(r.headers["Retry-After"]), 120.0)
        time.sleep(wait)

    # ------------------------------------------------------------------ reads
    def _get(self, path: str, **kw) -> requests.Response:
        r = self._request("GET", self.base_url + path, repeatable=True, timeout=60, **kw)
        if requests.utils.urlparse(r.url).path.startswith("/login"):
            raise NotLoggedIn("Gradescope session expired. Run `autograder gradescope login`.")
        if r.status_code == 404:
            raise GradescopeError(f"not found: {path}")
        if r.status_code >= 400:
            raise GradescopeError(f"GET {path} -> HTTP {r.status_code}")
        return r

    def assignment_questions(self, course_id: int, assignment_id: int) -> list[dict]:
        """Questions of an assignment with a computed dotted number ("1", "2", "2.1", ...)."""
        r = self._get(f"/courses/{course_id}/assignments/{assignment_id}/grade.json")
        try:
            data = r.json()
        except ValueError as e:
            raise GradescopeError("grade.json did not return JSON (are you staff on this course?)") from e
        assignments = data.get("assignments")
        if isinstance(assignments, dict):
            a = assignments.get(str(assignment_id)) or next(iter(assignments.values()), {})
        elif isinstance(assignments, list):
            a = next((x for x in assignments if str(x.get("id")) == str(assignment_id)), assignments[0] if assignments else {})
        else:
            a = data
        qs = a.get("questions") or data.get("questions") or []
        if isinstance(qs, dict):
            qs = list(qs.values())
        qs = [q for q in qs if q.get("id") is not None]
        by_parent: dict = {}
        for q in qs:
            by_parent.setdefault(q.get("parent_id"), []).append(q)
        for kids in by_parent.values():
            kids.sort(key=lambda q: (q.get("index") if isinstance(q.get("index"), (int, float)) else 0, q["id"]))

        out: list[dict] = []

        def walk(parent, prefix):
            for n, q in enumerate(by_parent.get(parent, []), 1):
                num = f"{prefix}{n}"
                out.append({**q, "number": num, "has_children": bool(by_parent.get(q["id"]))})
                walk(q["id"], num + ".")

        roots = [k for k in by_parent if k is None or k not in {q["id"] for q in qs}]
        for root in roots:
            walk(root, "")
        return out

    def grading_context(self, course_id: int, question_id: int, qsub_id: int | str) -> GradingContext:
        path = f"/courses/{course_id}/questions/{question_id}/submissions/{qsub_id}/grade"
        r = self._get(path)
        soup = BeautifulSoup(r.text, "html.parser")
        el = soup.find(attrs={"data-react-class": "SubmissionGrader"})
        if el is None or not el.get("data-react-props"):
            raise GradescopeError(f"{path}: grading data not found (page layout changed, or not a staff account)")
        props = json.loads(el["data-react-props"])
        meta = soup.find("meta", attrs={"name": "csrf-token"})
        return GradingContext(url=path, props=props, csrf=meta.get("content", "") if meta else "")

    def question_submission_links(self, course_id: int, question_id: int) -> list[tuple[str, str]]:
        """(question submission id, row text) from the question's submissions list (best effort)."""
        r = self._get(f"/courses/{course_id}/questions/{question_id}/submissions")
        soup = BeautifulSoup(r.text, "html.parser")
        out = []
        for a in soup.find_all("a", href=re.compile(r"/submissions/(\d+)/grade")):
            m = re.search(r"/submissions/(\d+)/grade", a["href"])
            row = a.find_parent("tr")
            out.append((m.group(1), (row or a).get_text(" ", strip=True)))
        return out

    # ------------------------------------------------------------------ writes
    def _write_headers(self, csrf: str, json_body: bool) -> dict:
        h = {
            "X-CSRF-Token": csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def save_grade(self, ctx: GradingContext, rubric_states: dict[str, bool], points: float | None, comments: str | None) -> None:
        if not ctx.save_url:
            raise GradescopeError(f"{ctx.url}: no save URL on the grading page")
        if not re.search(r"/questions/\d+/submissions/\d+/save_(many_)?grade", ctx.save_url):
            raise GradescopeError(f"unexpected save URL {ctx.save_url!r}; refusing to write")
        payload = {
            "rubric_items": {str(k): {"score": "true" if v else "false"} for k, v in rubric_states.items()},
            "question_submission_evaluation": {"points": points, "comments": comments},
        }
        time.sleep(self.delay)
        r = self._request("POST", self.base_url + ctx.save_url, repeatable=True, json=payload,
                          headers=self._write_headers(ctx.csrf, True), timeout=60)
        if requests.utils.urlparse(r.url).path.startswith("/login"):
            raise NotLoggedIn("Gradescope session expired. Run `autograder gradescope login`.")
        if r.status_code != 200:
            raise GradescopeError(f"save_grade -> HTTP {r.status_code}: {r.text[:200]}")

    def create_rubric_item(self, course_id: int, question_id: int, csrf: str, description: str, weight: float) -> dict:
        time.sleep(self.delay)
        r = self._request(  # not repeatable: a repeat could add the item twice (push_rubric checks instead)
            "POST", f"{self.base_url}/courses/{course_id}/questions/{question_id}/rubric_items", repeatable=False,
            data={"rubric_item[description]": description, "rubric_item[weight]": str(weight)},
            headers=self._write_headers(csrf, False),
            timeout=60,
        )
        if r.status_code not in (200, 201):
            raise GradescopeError(f"create rubric item -> HTTP {r.status_code}: {r.text[:200]}")
        try:
            data = r.json()
        except ValueError:
            return {}
        return data.get("rubric_item", data) if isinstance(data, dict) else {}
