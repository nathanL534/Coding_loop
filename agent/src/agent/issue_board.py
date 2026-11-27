"""Issue board dispatcher — GitHub Issues, SQLite, Notion (legacy), or NoOp.

Auto-detection precedence (ISSUE_BACKEND=auto, the default):
    GitHub  → if GH_TOKEN + GITHUB_REPO are both present
    Notion  → if NOTION_TOKEN + NOTION_ISSUES_DATABASE_ID are both present
    SQLite  → always available (~/.coding-loop/issues.db)
    NoOp    → explicit ISSUE_BACKEND=none

Override with the ISSUE_BACKEND env var:
    auto | github | sqlite | notion | none

See docs/ISSUE_BOARD.md for full setup instructions.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("agent.issue_board")

_NOTION_API = "https://api.notion.com/v1"
_NOTION_VERSION = "2022-06-28"
_GITHUB_API = "https://api.github.com"
_TIMEOUT = 10.0

# Priority ordering: lower index = higher priority.
_PRIORITY_ORDER = ["P0", "P1", "P2", "P3"]

# Statuses considered "open" for list_open.
_OPEN_STATUSES = {"open", "in_progress", "blocked"}


# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------

@dataclass
class Issue:
    id: str
    title: str
    status: str
    priority: str
    source: str
    tags: list[str]
    body: str
    context: str
    created_at: datetime | None
    updated_at: datetime | None


def _priority_rank(priority: str) -> int:
    try:
        return _PRIORITY_ORDER.index(priority)
    except ValueError:
        return len(_PRIORITY_ORDER)


# ---------------------------------------------------------------------------
# Notion helpers (shared)
# ---------------------------------------------------------------------------

def _rich_text(text: str) -> list[dict]:
    return [{"type": "text", "text": {"content": text[:2000]}}]


def _plain(rich: list[dict]) -> str:
    return "".join(b.get("text", {}).get("content", "") for b in rich)


def _page_to_issue(page: dict) -> Issue:
    props = page.get("properties", {})

    def select(name: str) -> str:
        s = props.get(name, {}).get("select") or {}
        return s.get("name", "")

    def multi(name: str) -> list[str]:
        return [o["name"] for o in props.get(name, {}).get("multi_select", [])]

    def rt(name: str) -> str:
        return _plain(props.get(name, {}).get("rich_text", []))

    def title_text() -> str:
        return _plain(props.get("Title", {}).get("title", []))

    def dt(name: str) -> datetime | None:
        raw = props.get(name, {})
        ts = raw.get("created_time") or raw.get("last_edited_time")
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts.rstrip("Z"))
        except ValueError:
            return None

    return Issue(
        id=page["id"],
        title=title_text(),
        status=select("Status"),
        priority=select("Priority"),
        source=select("Source"),
        tags=multi("Tags"),
        body=rt("Body"),
        context=rt("Context"),
        created_at=dt("Created at"),
        updated_at=dt("Updated at"),
    )


# ---------------------------------------------------------------------------
# _GitHubIssueBackend
# ---------------------------------------------------------------------------

class _GitHubIssueBackend:
    """GitHub Issues REST API backend.

    Requires:
        GITHUB_REPO  — e.g. "nathan/coding-loop-issues"
        GH_TOKEN     — fine-grained PAT with Issues: read+write (or gh CLI auth)
    """

    def __init__(self) -> None:
        self._repo = os.environ.get("GITHUB_REPO", "").strip()
        if not self._repo:
            raise RuntimeError("GITHUB_REPO env var required for GitHub backend")

        token = os.environ.get("GH_TOKEN", "").strip() or self._gh_cli_token()
        if not token:
            raise RuntimeError(
                "GitHub backend needs GH_TOKEN env var or authenticated gh CLI"
            )

        self._token = token
        self._client = httpx.AsyncClient(
            base_url=_GITHUB_API,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=_TIMEOUT,
        )
        self._known_labels: set[str] = set()

    @staticmethod
    def _gh_cli_token() -> str:
        if not shutil.which("gh"):
            return ""
        try:
            import subprocess
            result = subprocess.run(
                ["gh", "auth", "token"], capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception:
            pass
        return ""

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict | list | None:
        for attempt in range(2):
            try:
                r = await self._client.request(method, path, **kwargs)
                if r.status_code in (403, 429) and attempt == 0:
                    retry_after = int(r.headers.get("Retry-After", "5"))
                    log.warning(
                        "IssueBoard/GitHub: rate-limited (%d), retrying after %ds",
                        r.status_code, retry_after,
                    )
                    await asyncio.sleep(min(retry_after, 30))
                    continue
                if r.status_code >= 500 and attempt == 0:
                    log.warning("IssueBoard/GitHub: %s → %d; retrying", path, r.status_code)
                    continue
                r.raise_for_status()
                if r.status_code == 204 or not r.content:
                    return {}
                return r.json()
            except httpx.HTTPStatusError as e:
                log.error("IssueBoard/GitHub: HTTP error %s %s: %s", method, path, e)
                raise
            except httpx.HTTPError as e:
                log.error("IssueBoard/GitHub: request failed %s %s: %s", method, path, e)
                return None
        return None

    def _build_labels(
        self, priority: str, source: str, tags: list[str] | None, status: str = "open",
    ) -> list[str]:
        labels = [f"priority:{priority}", f"source:{source}"]
        if tags:
            labels.extend(f"tag:{t}" for t in tags)
        if status not in ("open", "closed", "resolved"):
            labels.append(f"status:{status}")
        return labels

    async def _ensure_labels(self, labels: list[str]) -> None:
        missing = [lb for lb in labels if lb not in self._known_labels]
        if not missing:
            return

        existing_data = await self._request("GET", f"/repos/{self._repo}/labels?per_page=100")
        if isinstance(existing_data, list):
            for lb in existing_data:
                self._known_labels.add(lb.get("name", ""))

        for label in missing:
            if label in self._known_labels:
                continue
            try:
                await self._request(
                    "POST", f"/repos/{self._repo}/labels",
                    json={"name": label, "color": "ededed"},
                )
                self._known_labels.add(label)
            except Exception as exc:
                log.debug("IssueBoard/GitHub: could not create label %r: %s", label, exc)

    def _build_body_markdown(
        self, body: str, source: str, priority: str, context: str | None,
    ) -> str:
        sections = [body, "", f"### Source\n{source}", f"### Priority\n{priority}"]
        if context:
            sections.append(f"### Context (JSON)\n```json\n{context}\n```")
        return "\n".join(sections)

    def _gh_issue_to_issue(self, gh: dict) -> Issue:
        labels = [lb["name"] for lb in gh.get("labels", [])]
        priority = "P2"
        source = ""
        tags: list[str] = []
        status = "open" if gh.get("state") == "open" else "resolved"

        for label in labels:
            if label.startswith("priority:"):
                priority = label[len("priority:"):]
            elif label.startswith("source:"):
                source = label[len("source:"):]
            elif label.startswith("tag:"):
                tags.append(label[len("tag:"):])
            elif label.startswith("status:"):
                status = label[len("status:"):]

        def _dt(s: str | None) -> datetime | None:
            if not s:
                return None
            try:
                return datetime.fromisoformat(s.rstrip("Z"))
            except ValueError:
                return None

        return Issue(
            id=str(gh["number"]),
            title=gh.get("title", ""),
            status=status,
            priority=priority,
            source=source,
            tags=tags,
            body=gh.get("body") or "",
            context="",
            created_at=_dt(gh.get("created_at")),
            updated_at=_dt(gh.get("updated_at")),
        )

    async def create(
        self,
        title: str,
        body: str,
        *,
        source: str,
        priority: str = "P2",
        tags: list[str] | None = None,
        context: str | None = None,
    ) -> str | None:
        labels = self._build_labels(priority, source, tags or [])
        try:
            await self._ensure_labels(labels)
        except Exception as exc:
            log.warning("IssueBoard/GitHub: label ensure failed (continuing): %s", exc)
        md_body = self._build_body_markdown(body, source, priority, context)
        try:
            data = await self._request(
                "POST", f"/repos/{self._repo}/issues",
                json={"title": title, "body": md_body, "labels": labels},
            )
        except Exception as exc:
            log.error("IssueBoard/GitHub: create failed: %s", exc)
            return None

        if not isinstance(data, dict):
            return None
        issue_id = str(data.get("number", ""))
        log.info("IssueBoard/GitHub: created issue #%s — %s", issue_id, title)
        return issue_id or None

    async def list_open(self, limit: int = 10, priority_min: str = "P3") -> list[Issue]:
        min_rank = _priority_rank(priority_min)
        try:
            data = await self._request(
                "GET",
                f"/repos/{self._repo}/issues",
                params={"state": "open", "per_page": min(limit * 3, 100)},
            )
        except Exception as exc:
            log.error("IssueBoard/GitHub: list_open failed: %s", exc)
            return []

        if not isinstance(data, list):
            return []

        issues = [self._gh_issue_to_issue(gh) for gh in data]
        issues = [i for i in issues if i.status in _OPEN_STATUSES]
        issues = [i for i in issues if _priority_rank(i.priority) <= min_rank]
        issues.sort(key=lambda i: (_priority_rank(i.priority), i.created_at or datetime.min))
        return issues[:limit]

    async def update(
        self,
        issue_id: str,
        *,
        status: str | None = None,
        body_append: str | None = None,
        owner: str | None = None,
    ) -> None:
        patch: dict = {}

        if status is not None:
            if status in ("resolved", "wontfix"):
                patch["state"] = "closed"
            elif status == "open":
                patch["state"] = "open"
            else:
                patch["state"] = "open"
                await self._ensure_labels([f"status:{status}"])
                try:
                    gh = await self._request("GET", f"/repos/{self._repo}/issues/{issue_id}")
                    if isinstance(gh, dict):
                        current_labels = [lb["name"] for lb in gh.get("labels", [])]
                        current_labels = [lb for lb in current_labels if not lb.startswith("status:")]
                        current_labels.append(f"status:{status}")
                        patch["labels"] = current_labels
                except Exception:
                    pass

        if body_append is not None:
            try:
                await self._request(
                    "POST", f"/repos/{self._repo}/issues/{issue_id}/comments",
                    json={"body": body_append},
                )
            except Exception as exc:
                log.error("IssueBoard/GitHub: add_comment failed: %s", exc)

        if patch:
            try:
                await self._request(
                    "PATCH", f"/repos/{self._repo}/issues/{issue_id}",
                    json=patch,
                )
            except Exception as exc:
                log.error("IssueBoard/GitHub: update failed: %s", exc)
                return

        log.info("IssueBoard/GitHub: updated issue #%s", issue_id)

    async def mark_resolved(self, issue_id: str, resolution_note: str) -> None:
        await self.update(issue_id, status="resolved", body_append=f"[resolved] {resolution_note}")

    async def add_comment(self, issue_id: str, text: str) -> None:
        try:
            await self._request(
                "POST", f"/repos/{self._repo}/issues/{issue_id}/comments",
                json={"body": text},
            )
        except Exception as exc:
            log.error("IssueBoard/GitHub: add_comment failed: %s", exc)

    async def close(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------------------
# _SqliteIssueBackend
# ---------------------------------------------------------------------------

_SQLITE_DB_PATH = Path(
    os.environ.get(
        "ISSUE_BOARD_SQLITE_PATH",
        str(Path.home() / ".coding-loop" / "issues.db"),
    )
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    body TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    priority TEXT NOT NULL DEFAULT 'P2',
    source TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    context_json TEXT NOT NULL DEFAULT '{}',
    owner TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (issue_id) REFERENCES issues(id)
);
"""


class _SqliteIssueBackend:
    """Local SQLite backend. Zero-config — always available."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or _SQLITE_DB_PATH
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        conn = sqlite3.connect(self._db_path)
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _row_to_issue(row: sqlite3.Row) -> Issue:
        tags = json.loads(row["tags_json"] or "[]")
        context = row["context_json"] or "{}"
        created = datetime.fromtimestamp(row["created_at"]) if row["created_at"] else None
        updated = datetime.fromtimestamp(row["updated_at"]) if row["updated_at"] else None
        return Issue(
            id=str(row["id"]),
            title=row["title"] or "",
            status=row["status"],
            priority=row["priority"],
            source=row["source"] or "",
            tags=tags,
            body=row["body"] or "",
            context=context,
            created_at=created,
            updated_at=updated,
        )

    async def create(
        self,
        title: str,
        body: str,
        *,
        source: str,
        priority: str = "P2",
        tags: list[str] | None = None,
        context: str | None = None,
    ) -> str | None:
        now = time.time()
        tags_json = json.dumps(tags or [])
        context_json = context or "{}"

        def _insert() -> str:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """INSERT INTO issues
                       (title, body, status, priority, source,
                        tags_json, context_json, created_at, updated_at)
                       VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?)""",
                    (title, body, priority, source, tags_json, context_json, now, now),
                )
                conn.commit()
                return str(cur.lastrowid)
            finally:
                conn.close()

        issue_id = await asyncio.to_thread(_insert)
        log.info("IssueBoard/SQLite: created issue %s — %s", issue_id, title)
        return issue_id

    async def list_open(self, limit: int = 10, priority_min: str = "P3") -> list[Issue]:
        min_rank = _priority_rank(priority_min)
        open_statuses = tuple(_OPEN_STATUSES)
        placeholders = ",".join("?" * len(open_statuses))

        def _query() -> list[Issue]:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM issues WHERE status IN ({placeholders})",
                    open_statuses,
                ).fetchall()
                return [_SqliteIssueBackend._row_to_issue(r) for r in rows]
            finally:
                conn.close()

        issues = await asyncio.to_thread(_query)
        issues = [i for i in issues if _priority_rank(i.priority) <= min_rank]
        issues.sort(key=lambda i: (_priority_rank(i.priority), i.created_at or datetime.min))
        return issues[:limit]

    async def update(
        self,
        issue_id: str,
        *,
        status: str | None = None,
        body_append: str | None = None,
        owner: str | None = None,
    ) -> None:
        now = time.time()
        try:
            row_id = int(issue_id)
        except (ValueError, TypeError):
            log.warning("IssueBoard/SQLite: invalid issue_id %r — skipping update", issue_id)
            return

        def _do_update() -> None:
            conn = self._connect()
            try:
                if body_append is not None:
                    row = conn.execute("SELECT body FROM issues WHERE id=?", (row_id,)).fetchone()
                    if row:
                        existing = row["body"] or ""
                        new_body = (existing + "\n\n" + body_append).strip()
                        conn.execute(
                            "UPDATE issues SET body=?, updated_at=? WHERE id=?",
                            (new_body, now, row_id),
                        )

                if status is not None:
                    conn.execute(
                        "UPDATE issues SET status=?, updated_at=? WHERE id=?",
                        (status, now, row_id),
                    )

                if owner is not None:
                    conn.execute(
                        "UPDATE issues SET owner=?, updated_at=? WHERE id=?",
                        (owner, now, row_id),
                    )

                conn.commit()
            finally:
                conn.close()

        await asyncio.to_thread(_do_update)
        log.info("IssueBoard/SQLite: updated issue %s", issue_id)

    async def mark_resolved(self, issue_id: str, resolution_note: str) -> None:
        await self.update(
            issue_id, status="resolved", body_append=f"[resolved] {resolution_note}",
        )

    async def add_comment(self, issue_id: str, text: str) -> None:
        now = time.time()
        row_id = int(issue_id)

        def _insert_comment() -> None:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO comments (issue_id, body, created_at) VALUES (?, ?, ?)",
                    (row_id, text, now),
                )
                conn.commit()
            finally:
                conn.close()

        await asyncio.to_thread(_insert_comment)

    async def close(self) -> None:
        pass  # connections closed after each operation


# ---------------------------------------------------------------------------
# _NoOpBackend
# ---------------------------------------------------------------------------

class _NoOpBackend:
    """Silent no-op — all methods log one warning and return None / []."""

    async def create(self, title: str, body: str, *, source: str, **_: Any) -> None:
        log.warning("IssueBoard/NoOp: create(%r) — issue filing disabled", title)
        return None

    async def list_open(self, limit: int = 10, priority_min: str = "P3") -> list[Issue]:
        log.warning("IssueBoard/NoOp: list_open — issue board disabled")
        return []

    async def update(self, issue_id: str, **_: Any) -> None:
        log.warning("IssueBoard/NoOp: update(%r) — issue board disabled", issue_id)

    async def mark_resolved(self, issue_id: str, resolution_note: str) -> None:
        log.warning("IssueBoard/NoOp: mark_resolved(%r) — issue board disabled", issue_id)

    async def add_comment(self, issue_id: str, text: str) -> None:
        log.warning("IssueBoard/NoOp: add_comment(%r) — issue board disabled", issue_id)

    async def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# IssueBoard: public dispatcher + Notion legacy mode
# ---------------------------------------------------------------------------

class IssueBoard:
    """Notion REST API wrapper — or dispatcher to GitHub / SQLite / NoOp.

    Legacy mode (token= / database_id= kwargs): behaves identically to the
    original Notion-only IssueBoard so existing callers and tests still work.
    All Notion internals (_request, _client, _enabled) are exposed on the
    instance exactly as before.

    New mode (no kwargs): reads ISSUE_BACKEND env var and dispatches:
        auto    — GitHub if creds, else Notion if creds, else SQLite
        github  — _GitHubIssueBackend
        notion  — _NotionIssueBackend
        sqlite  — _SqliteIssueBackend
        none    — _NoOpBackend
    """

    # ---------------------------------------------------------------
    # Construction
    # ---------------------------------------------------------------

    def __init__(
        self,
        token: str | None = None,
        database_id: str | None = None,
        *,
        _sqlite_path: Path | None = None,
    ) -> None:
        # --- Legacy Notion mode (direct keyword args) ---
        if token is not None or database_id is not None:
            self._legacy_notion_init(token, database_id)
            return

        # --- New dispatch mode ---
        backend_env = os.environ.get("ISSUE_BACKEND", "auto").strip().lower()
        self._legacy = False

        if backend_env == "github":
            try:
                self._impl: Any = _GitHubIssueBackend()
                self._enabled = True
            except RuntimeError as exc:
                log.error(
                    "IssueBoard: GitHub backend unavailable: %s — falling back to SQLite", exc
                )
                self._impl = _SqliteIssueBackend(_sqlite_path)
                self._enabled = True

        elif backend_env == "notion":
            impl = _build_notion_impl(None, None)
            self._impl = impl
            self._enabled = impl._enabled  # type: ignore[attr-defined]

        elif backend_env == "sqlite":
            self._impl = _SqliteIssueBackend(_sqlite_path)
            self._enabled = True

        elif backend_env == "none":
            self._impl = _NoOpBackend()
            self._enabled = False

        elif backend_env == "auto":
            self._impl = self._auto_select(_sqlite_path)
            self._enabled = not isinstance(self._impl, _NoOpBackend)

        else:
            log.warning(
                "IssueBoard: ISSUE_BACKEND=%r unrecognised — falling back to none", backend_env
            )
            self._impl = _NoOpBackend()
            self._enabled = False

    def _legacy_notion_init(
        self,
        token: str | None,
        database_id: str | None,
    ) -> None:
        """Replicate the original Notion-only __init__ exactly for backwards compat."""
        self._legacy = True
        self._token = token or os.environ.get("NOTION_TOKEN", "")
        self._database_id = database_id or os.environ.get("NOTION_ISSUES_DATABASE_ID", "")
        self._enabled = bool(self._token and self._database_id)

        if not self._token:
            log.warning("IssueBoard: NOTION_TOKEN missing — issue filing disabled")
        elif not self._database_id:
            log.warning("IssueBoard: NOTION_ISSUES_DATABASE_ID missing — issue filing disabled")

        if self._enabled:
            self._client = httpx.AsyncClient(
                base_url=_NOTION_API,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Notion-Version": _NOTION_VERSION,
                    "Content-Type": "application/json",
                },
                timeout=_TIMEOUT,
            )

    # ---------------------------------------------------------------
    # Auto-detection helpers
    # ---------------------------------------------------------------

    @staticmethod
    def _has_github_creds() -> bool:
        has_token = bool(os.environ.get("GH_TOKEN", "").strip())
        has_repo = bool(os.environ.get("GITHUB_REPO", "").strip())
        if has_token and has_repo:
            return True
        if has_repo and shutil.which("gh"):
            try:
                import subprocess
                r = subprocess.run(["gh", "auth", "status"], capture_output=True, timeout=5)
                return r.returncode == 0
            except Exception:
                pass
        return False

    @staticmethod
    def _has_notion_creds() -> bool:
        return bool(
            os.environ.get("NOTION_TOKEN", "").strip()
            and os.environ.get("NOTION_ISSUES_DATABASE_ID", "").strip()
        )

    @classmethod
    def _auto_select(cls, sqlite_path: Path | None) -> Any:
        """Auto-detection: GitHub > Notion > SQLite."""
        if cls._has_github_creds():
            try:
                backend = _GitHubIssueBackend()
                log.info("IssueBoard: auto-selected GitHub backend (repo=%s)",
                         os.environ.get("GITHUB_REPO", ""))
                return backend
            except RuntimeError as exc:
                log.warning("IssueBoard: GitHub auto-select failed: %s", exc)

        if cls._has_notion_creds():
            log.info("IssueBoard: auto-selected Notion backend")
            return _build_notion_impl(None, None)

        log.info("IssueBoard: auto-selected SQLite backend (%s)",
                 sqlite_path or _SQLITE_DB_PATH)
        return _SqliteIssueBackend(sqlite_path)

    # ---------------------------------------------------------------
    # Legacy Notion API (_request / _client exposed for backwards compat)
    # ---------------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict | None:
        """Notion REST helper — exposed for legacy callers and monkey-patching in tests.

        Only meaningful when token= / database_id= kwargs were passed to __init__.
        In dispatch mode, this raises AttributeError.
        """
        if not getattr(self, "_legacy", False):
            raise AttributeError(
                "IssueBoard._request is only available in legacy Notion mode. "
                "Use ISSUE_BACKEND=notion or pass token= / database_id= args."
            )
        if not self._enabled:
            return None
        for attempt in range(2):
            try:
                r = await self._client.request(method, path, **kwargs)
                if r.status_code >= 500 and attempt == 0:
                    log.warning("IssueBoard: %s %s → %d; retrying", method, path, r.status_code)
                    continue
                r.raise_for_status()
                return r.json()
            except httpx.HTTPStatusError as e:
                log.error("IssueBoard: HTTP error %s %s: %s", method, path, e)
                return None
            except httpx.HTTPError as e:
                log.error("IssueBoard: request failed %s %s: %s", method, path, e)
                return None
        return None

    # ---------------------------------------------------------------
    # Notion legacy methods (called directly when _legacy=True)
    # ---------------------------------------------------------------

    async def _notion_create(
        self,
        title: str,
        body: str,
        *,
        source: str,
        priority: str = "P2",
        tags: list[str] | None = None,
        context: str | None = None,
    ) -> str | None:
        if not self._enabled:
            return None

        properties: dict = {
            "Title": {"title": _rich_text(title)},
            "Status": {"select": {"name": "open"}},
            "Priority": {"select": {"name": priority}},
            "Source": {"select": {"name": source}},
            "Body": {"rich_text": _rich_text(body)},
        }
        if tags:
            properties["Tags"] = {"multi_select": [{"name": t} for t in tags]}
        if context:
            properties["Context"] = {"rich_text": _rich_text(context)}

        payload = {
            "parent": {"database_id": self._database_id},
            "properties": properties,
        }
        data = await self._request("POST", "/pages", json=payload)
        if data is None:
            return None
        issue_id = data.get("id")
        log.info("IssueBoard: created issue %s — %s", issue_id, title)
        return issue_id

    async def _notion_list_open(
        self, limit: int = 10, priority_min: str = "P3",
    ) -> list[Issue]:
        if not self._enabled:
            return []

        min_rank = _priority_rank(priority_min)
        status_filter = [
            {"property": "Status", "select": {"equals": s}} for s in _OPEN_STATUSES
        ]
        payload: dict = {
            "filter": {"or": status_filter},
            "page_size": min(limit * 2, 100),
        }
        data = await self._request(
            "POST", f"/databases/{self._database_id}/query", json=payload
        )
        if data is None:
            return []

        issues = [_page_to_issue(p) for p in data.get("results", [])]
        issues = [i for i in issues if i.status in _OPEN_STATUSES]
        issues = [i for i in issues if _priority_rank(i.priority) <= min_rank]
        issues.sort(key=lambda i: (_priority_rank(i.priority), i.created_at or datetime.min))
        return issues[:limit]

    async def _notion_update(
        self,
        issue_id: str,
        *,
        status: str | None = None,
        body_append: str | None = None,
        owner: str | None = None,
    ) -> None:
        if not self._enabled:
            return

        properties: dict = {}
        if status is not None:
            properties["Status"] = {"select": {"name": status}}
        if owner is not None:
            properties["Owner"] = {"rich_text": _rich_text(owner)}

        if body_append is not None:
            current = await self._request("GET", f"/pages/{issue_id}")
            if current:
                existing = _plain(
                    current.get("properties", {}).get("Body", {}).get("rich_text", [])
                )
                new_body = (existing + "\n\n" + body_append).strip()
                properties["Body"] = {"rich_text": _rich_text(new_body)}

        if not properties:
            return

        await self._request("PATCH", f"/pages/{issue_id}", json={"properties": properties})
        log.info("IssueBoard: updated issue %s", issue_id)

    # ---------------------------------------------------------------
    # Public interface
    # ---------------------------------------------------------------

    async def create(
        self,
        title: str,
        body: str,
        *,
        source: str,
        priority: str = "P2",
        tags: list[str] | None = None,
        context: str | None = None,
    ) -> str | None:
        if getattr(self, "_legacy", False):
            return await self._notion_create(
                title, body, source=source, priority=priority, tags=tags, context=context
            )
        return await self._impl.create(
            title, body, source=source, priority=priority, tags=tags, context=context
        )

    async def list_open(self, limit: int = 10, priority_min: str = "P3") -> list[Issue]:
        if getattr(self, "_legacy", False):
            return await self._notion_list_open(limit=limit, priority_min=priority_min)
        return await self._impl.list_open(limit=limit, priority_min=priority_min)

    async def update(
        self,
        issue_id: str,
        *,
        status: str | None = None,
        body_append: str | None = None,
        owner: str | None = None,
    ) -> None:
        if getattr(self, "_legacy", False):
            return await self._notion_update(
                issue_id, status=status, body_append=body_append, owner=owner
            )
        return await self._impl.update(
            issue_id, status=status, body_append=body_append, owner=owner
        )

    async def mark_resolved(self, issue_id: str, resolution_note: str) -> None:
        await self.update(
            issue_id, status="resolved", body_append=f"[resolved] {resolution_note}",
        )

    async def add_comment(self, issue_id: str, text: str) -> None:
        await self.update(issue_id, body_append=text)

    async def close(self) -> None:
        if getattr(self, "_legacy", False):
            if self._enabled:
                await self._client.aclose()
            return
        await self._impl.close()


# ---------------------------------------------------------------------------
# Internal helper (avoids circular reference)
# ---------------------------------------------------------------------------

def _build_notion_impl(
    token: str | None, database_id: str | None
) -> "_NotionImplAdapter":
    return _NotionImplAdapter(token, database_id)


class _NotionImplAdapter:
    """Adapts the Notion REST API as a backend impl (for ISSUE_BACKEND=notion dispatch)."""

    def __init__(self, token: str | None, database_id: str | None) -> None:
        self._token = token or os.environ.get("NOTION_TOKEN", "")
        self._database_id = database_id or os.environ.get("NOTION_ISSUES_DATABASE_ID", "")
        self._enabled = bool(self._token and self._database_id)

        if not self._enabled:
            log.warning("IssueBoard/Notion: missing token or database_id — disabled")

        if self._enabled:
            self._client = httpx.AsyncClient(
                base_url=_NOTION_API,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Notion-Version": _NOTION_VERSION,
                    "Content-Type": "application/json",
                },
                timeout=_TIMEOUT,
            )

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict | None:
        if not self._enabled:
            return None
        for attempt in range(2):
            try:
                r = await self._client.request(method, path, **kwargs)
                if r.status_code >= 500 and attempt == 0:
                    log.warning("IssueBoard/Notion: %s %s → %d; retrying", method, path, r.status_code)
                    continue
                r.raise_for_status()
                return r.json()
            except httpx.HTTPStatusError as e:
                log.error("IssueBoard/Notion: HTTP error %s %s: %s", method, path, e)
                return None
            except httpx.HTTPError as e:
                log.error("IssueBoard/Notion: request failed %s %s: %s", method, path, e)
                return None
        return None

    async def create(
        self,
        title: str,
        body: str,
        *,
        source: str,
        priority: str = "P2",
        tags: list[str] | None = None,
        context: str | None = None,
    ) -> str | None:
        if not self._enabled:
            return None
        properties: dict = {
            "Title": {"title": _rich_text(title)},
            "Status": {"select": {"name": "open"}},
            "Priority": {"select": {"name": priority}},
            "Source": {"select": {"name": source}},
            "Body": {"rich_text": _rich_text(body)},
        }
        if tags:
            properties["Tags"] = {"multi_select": [{"name": t} for t in tags]}
        if context:
            properties["Context"] = {"rich_text": _rich_text(context)}
        payload = {"parent": {"database_id": self._database_id}, "properties": properties}
        data = await self._request("POST", "/pages", json=payload)
        if data is None:
            return None
        issue_id = data.get("id")
        log.info("IssueBoard/Notion: created issue %s — %s", issue_id, title)
        return issue_id

    async def list_open(self, limit: int = 10, priority_min: str = "P3") -> list[Issue]:
        if not self._enabled:
            return []
        min_rank = _priority_rank(priority_min)
        status_filter = [
            {"property": "Status", "select": {"equals": s}} for s in _OPEN_STATUSES
        ]
        payload: dict = {
            "filter": {"or": status_filter},
            "page_size": min(limit * 2, 100),
        }
        data = await self._request("POST", f"/databases/{self._database_id}/query", json=payload)
        if data is None:
            return []
        issues = [_page_to_issue(p) for p in data.get("results", [])]
        issues = [i for i in issues if i.status in _OPEN_STATUSES]
        issues = [i for i in issues if _priority_rank(i.priority) <= min_rank]
        issues.sort(key=lambda i: (_priority_rank(i.priority), i.created_at or datetime.min))
        return issues[:limit]

    async def update(
        self,
        issue_id: str,
        *,
        status: str | None = None,
        body_append: str | None = None,
        owner: str | None = None,
    ) -> None:
        if not self._enabled:
            return
        properties: dict = {}
        if status is not None:
            properties["Status"] = {"select": {"name": status}}
        if owner is not None:
            properties["Owner"] = {"rich_text": _rich_text(owner)}
        if body_append is not None:
            current = await self._request("GET", f"/pages/{issue_id}")
            if current:
                existing = _plain(
                    current.get("properties", {}).get("Body", {}).get("rich_text", [])
                )
                new_body = (existing + "\n\n" + body_append).strip()
                properties["Body"] = {"rich_text": _rich_text(new_body)}
        if not properties:
            return
        await self._request("PATCH", f"/pages/{issue_id}", json={"properties": properties})
        log.info("IssueBoard/Notion: updated issue %s", issue_id)

    async def mark_resolved(self, issue_id: str, resolution_note: str) -> None:
        await self.update(issue_id, status="resolved", body_append=f"[resolved] {resolution_note}")

    async def add_comment(self, issue_id: str, text: str) -> None:
        await self.update(issue_id, body_append=text)

    async def close(self) -> None:
        if self._enabled:
            await self._client.aclose()
