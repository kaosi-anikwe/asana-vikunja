#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "python-dotenv>=1.0"]
# ///

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Generator, Optional

import httpx
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log = logging.getLogger("migrate")
log.setLevel(logging.DEBUG)

_fmt = logging.Formatter("%(asctime)s %(levelname)-8s %(message)s")

_fh = logging.FileHandler("migration.log", encoding="utf-8")
_fh.setLevel(logging.DEBUG)
_fh.setFormatter(_fmt)
log.addHandler(_fh)

_sh = logging.StreamHandler(sys.stdout)
_sh.setLevel(logging.INFO)
_sh.setFormatter(_fmt)
log.addHandler(_sh)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _require(name: str) -> str:
    val = os.getenv(name)
    if not val:
        log.error("Missing required env var: %s", name)
        sys.exit(1)
    return val


ASANA_PAT: str
ASANA_WORKSPACE_GID: str
VIKUNJA_URL: str
VIKUNJA_TOKEN: str
VIKUNJA_TEAM_ID: int


def load_config() -> None:
    global ASANA_PAT, ASANA_WORKSPACE_GID, VIKUNJA_URL, VIKUNJA_TOKEN, VIKUNJA_TEAM_ID
    ASANA_PAT = _require("ASANA_PAT")
    ASANA_WORKSPACE_GID = _require("ASANA_WORKSPACE_GID")
    VIKUNJA_URL = _require("VIKUNJA_URL").rstrip("/")
    VIKUNJA_TOKEN = _require("VIKUNJA_TOKEN")
    VIKUNJA_TEAM_ID = int(_require("VIKUNJA_TEAM_ID"))


# ---------------------------------------------------------------------------
# StateStore
# ---------------------------------------------------------------------------

_DEFAULT_STATE: dict[str, Any] = {
    "users": {},
    "labels": {},
    "projects": {},
    "kanban_views": {},
    "buckets": {},
    "tasks": {},
    "completed_relations": [],
    "completed_comments": [],
    "completed_attachments": [],
}


class StateStore:
    def __init__(self, path: str, dry_run: bool = False) -> None:
        self._path = path
        self._dry_run = dry_run
        if Path(path).exists():
            with open(path, encoding="utf-8") as f:
                self._data: dict[str, Any] = json.load(f)
            # ensure all keys present
            for k, v in _DEFAULT_STATE.items():
                self._data.setdefault(k, type(v)())
        else:
            self._data = {k: type(v)() for k, v in _DEFAULT_STATE.items()}

    def get(self, namespace: str, key: str) -> Optional[Any]:
        ns = self._data.get(namespace, {})
        if isinstance(ns, list):
            return key if key in ns else None
        return ns.get(key)

    def set(self, namespace: str, key: str, value: Any = None) -> None:
        ns = self._data[namespace]
        if isinstance(ns, list):
            if key not in ns:
                ns.append(key)
        else:
            ns[key] = value
        self._flush()

    def has(self, namespace: str, key: str) -> bool:
        ns = self._data.get(namespace, {})
        if isinstance(ns, list):
            return key in ns
        return key in ns

    def all(self, namespace: str) -> dict | list:
        return self._data.get(namespace, {})

    def _flush(self) -> None:
        if self._dry_run:
            return
        with open(self._path, "w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=2)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

_TRANSIENT = {500, 502, 503, 504}


def _backoff(attempt: int) -> None:
    time.sleep(min(2**attempt, 60))


class AsanaClient:
    BASE = "https://app.asana.com/api/1.0"

    def __init__(self, pat: str) -> None:
        self._client = httpx.Client(
            headers={"Authorization": f"Bearer {pat}"},
            timeout=60,
        )

    def get(self, path: str, params: Optional[dict] = None) -> dict:
        url = f"{self.BASE}{path}"
        for attempt in range(5):
            resp = self._client.get(url, params=params)
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", 60))
                log.warning("Asana rate-limited; waiting %ds", wait)
                time.sleep(wait)
                continue
            if resp.status_code in _TRANSIENT:
                log.warning("Asana %d on %s, retry %d", resp.status_code, path, attempt)
                _backoff(attempt)
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError(f"Asana GET {path} failed after 5 retries")

    def paginate(
        self, path: str, params: Optional[dict] = None
    ) -> Generator[dict, None, None]:
        params = dict(params or {})
        params.setdefault("limit", 100)
        while True:
            data = self.get(path, params)
            yield from data.get("data", [])
            nxt = data.get("next_page")
            if not nxt:
                break
            params["offset"] = nxt["offset"]


class VikunjaClient:
    def __init__(self, base_url: str, token: str) -> None:
        self._base = f"{base_url}/api/v1"
        self._client = httpx.Client(
            headers={"Authorization": f"Bearer {token}"},
            timeout=120,
        )

    def request(self, method: str, path: str, **kwargs) -> Optional[dict]:
        url = f"{self._base}{path}"
        for attempt in range(5):
            resp = self._client.request(method, url, **kwargs)
            if resp.status_code in _TRANSIENT:
                log.warning(
                    "Vikunja %d on %s %s, retry %d",
                    resp.status_code,
                    method,
                    path,
                    attempt,
                )
                _backoff(attempt)
                continue
            if resp.status_code in {400, 403, 422}:
                log.error(
                    "Vikunja %d %s %s — %s",
                    resp.status_code,
                    method,
                    path,
                    resp.text[:500],
                )
                return None
            if resp.status_code == 404:
                log.error("Vikunja 404 %s %s", method, path)
                return None
            resp.raise_for_status()
            if resp.content:
                return resp.json()
            return {}
        log.error("Vikunja %s %s failed after 5 retries", method, path)
        return None

    def get(self, path: str, params: Optional[dict] = None) -> Optional[dict]:
        return self.request("GET", path, params=params)

    def put(self, path: str, json: Optional[dict] = None) -> Optional[dict]:
        return self.request("PUT", path, json=json)

    def post(self, path: str, json: Optional[dict] = None) -> Optional[dict]:
        return self.request("POST", path, json=json)

    def delete(self, path: str) -> Optional[dict]:
        return self.request("DELETE", path)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ASANA_COLORS: dict[str, str] = {
    "dark-pink": "e8384f",
    "dark-red": "e8384f",
    "dark-orange": "fd612c",
    "dark-brown": "a06022",
    "dark-green": "37c25e",
    "dark-teal": "00bfa5",
    "dark-blue": "1065e3",
    "dark-purple": "7b5fd0",
    "dark-warm-gray": "9f9690",
    "light-pink": "f7c8cb",
    "light-red": "fa7b7b",
    "light-orange": "fcc79a",
    "light-yellow": "fbe983",
    "light-green": "aef4c7",
    "light-teal": "90e0d4",
    "light-blue": "9cb7f9",
    "light-purple": "cbb3f9",
    "light-warm-gray": "e3ddd9",
    "none": "b2bec3",
}


def asana_color_to_hex(color: Optional[str]) -> str:
    return _ASANA_COLORS.get(color or "none", "b2bec3")


def format_date(due_on: Optional[str], due_at: Optional[str]) -> Optional[str]:
    if due_at:
        # already ISO8601 with timezone
        return due_at if due_at.endswith("Z") else due_at + "Z"
    if due_on:
        return f"{due_on}T23:59:59Z"
    return None


def format_start_date(
    start_on: Optional[str], start_at: Optional[str]
) -> Optional[str]:
    if start_at:
        return start_at if start_at.endswith("Z") else start_at + "Z"
    if start_on:
        return f"{start_on}T00:00:00Z"
    return None


_PRIORITY_MAP: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "urgent": 4,
    "critical": 5,
}


def priority_map(display_value: Optional[str]) -> int:
    if not display_value:
        return 0
    return _PRIORITY_MAP.get(display_value.strip().lower(), 0)


def build_description(notes: str, custom_fields: list[dict]) -> str:
    extra = []
    for cf in custom_fields:
        name = cf.get("name", "")
        if name.lower() == "priority":
            continue
        val = cf.get("display_value") or cf.get("text_value") or cf.get("number_value")
        if val is not None and str(val).strip():
            extra.append(f"- **{name}:** {val}")
    if not extra:
        return notes or ""
    block = "\n---\n\n**Asana Custom Fields:**\n\n" + "\n".join(extra)
    return (notes or "") + block


# ---------------------------------------------------------------------------
# Pass 1: Users & Labels
# ---------------------------------------------------------------------------


def _resolve_email(
    email: str, vikunja: VikunjaClient, state: StateStore
) -> Optional[int]:
    """Search Vikunja for a user by email, caching results in state."""
    key = email.strip().lower()
    cached = state.get("users", key)
    if cached:
        return cached
    resp = vikunja.get("/users", params={"s": key})
    users = resp if isinstance(resp, list) else []
    if users:
        uid = users[0]["id"]
        state.set("users", key, uid)
        return uid
    return None


def migrate_users_and_labels(
    asana: AsanaClient, vikunja: VikunjaClient, state: StateStore
) -> None:
    log.info("Pass 1: syncing users and labels")

    # Seed user cache from team members (gives id+username, no email — email
    # resolution happens lazily per-assignee via _resolve_email during task creation).
    team = vikunja.get(f"/teams/{VIKUNJA_TEAM_ID}")
    member_count = 0
    if team and "members" in team:
        for m in team["members"]:
            member_count += 1
        log.info(
            "Team '%s' has %d member(s); emails resolved on demand",
            team.get("name", ""),
            member_count,
        )
    else:
        log.warning("Could not fetch team %d members", VIKUNJA_TEAM_ID)

    # --- Labels ---
    existing_labels: dict[str, int] = {}
    labels_resp = vikunja.get("/labels")
    if labels_resp:
        items = (
            labels_resp
            if isinstance(labels_resp, list)
            else labels_resp.get("data", [])
        )
        for lbl in items:
            existing_labels[lbl["title"].strip().lower()] = lbl["id"]

    for tag in asana.paginate(
        f"/workspaces/{ASANA_WORKSPACE_GID}/tags", {"opt_fields": "name,color"}
    ):
        gid = tag["gid"]
        if state.has("labels", gid):
            continue
        title = tag.get("name", "").strip()
        if not title:
            continue
        key = title.lower()
        if key in existing_labels:
            state.set("labels", gid, existing_labels[key])
            log.debug("Reused label '%s' id=%d", title, existing_labels[key])
            continue
        hex_color = asana_color_to_hex(tag.get("color"))
        result = vikunja.put("/labels", {"title": title, "hex_color": hex_color})
        if result:
            state.set("labels", gid, result["id"])
            existing_labels[key] = result["id"]
            log.info("Created label '%s' → %d", title, result["id"])

    return


# ---------------------------------------------------------------------------
# Pass 2: Projects, Team Access & Kanban Buckets
# ---------------------------------------------------------------------------


def migrate_projects(
    asana: AsanaClient,
    vikunja: VikunjaClient,
    state: StateStore,
    project_gid_filter: Optional[str],
) -> None:
    log.info("Pass 2: migrating projects and kanban buckets")

    opt_fields = "name,notes,html_notes,archived,color,gid"
    projects = list(
        asana.paginate(
            f"/workspaces/{ASANA_WORKSPACE_GID}/projects",
            {"opt_fields": opt_fields},
        )
    )

    if project_gid_filter:
        projects = [p for p in projects if p["gid"] == project_gid_filter]
        if not projects:
            log.error("Project GID %s not found in workspace", project_gid_filter)
            sys.exit(1)

    for proj in projects:
        gid = proj["gid"]
        name = proj.get("name", "").strip()

        if state.has("projects", gid):
            log.info("Skipping already-migrated project '%s'", name)
        else:
            payload = {
                "title": name,
                "description": proj.get("notes") or "",
                "is_archived": proj.get("archived", False),
            }
            result = vikunja.put("/projects", payload)
            if not result:
                log.error("Failed to create project '%s'", name)
                continue
            project_id = result["id"]
            state.set("projects", gid, project_id)
            log.info("Created project '%s' → %d", name, project_id)

            # Grant team access
            vikunja.put(
                f"/projects/{project_id}/teams",
                {"team_id": VIKUNJA_TEAM_ID, "right": 1},
            )

        project_id = state.get("projects", gid)

        # Kanban view
        if not state.has("kanban_views", gid):
            views = vikunja.get(f"/projects/{project_id}/views")
            views_list = (
                views if isinstance(views, list) else (views or {}).get("data", [])
            )
            kanban_view_id = None
            for v in views_list:
                if v.get("view_kind") == "kanban":
                    kanban_view_id = v["id"]
                    break
            if kanban_view_id is None and views_list:
                kanban_view_id = views_list[0]["id"]
            if kanban_view_id:
                state.set("kanban_views", gid, kanban_view_id)
                # Remove the default "Done" bucket Vikunja creates automatically.
                # Completed tasks stay in their original bucket; the done field on
                # the task carries the completion state instead.
                existing_buckets = (
                    vikunja.get(
                        f"/projects/{project_id}/views/{kanban_view_id}/buckets"
                    )
                    or []
                )
                if isinstance(existing_buckets, list):
                    for b in existing_buckets:
                        if b.get("title", "").strip().lower() == "done":
                            vikunja.delete(
                                f"/projects/{project_id}/views/{kanban_view_id}/buckets/{b['id']}"
                            )
                            log.debug(
                                "Deleted default 'Done' bucket for project '%s'", name
                            )
        else:
            kanban_view_id = state.get("kanban_views", gid)

        if not kanban_view_id:
            log.warning("No kanban view found for project '%s'", name)
            continue

        # Sections → Buckets
        sections = list(
            asana.paginate(f"/projects/{gid}/sections", {"opt_fields": "name,gid"})
        )
        for idx, section in enumerate(sections):
            sgid = section["gid"]
            if state.has("buckets", sgid):
                continue
            bucket_payload = {
                "title": section.get("name", "").strip(),
                "position": (idx + 1) * 1000,
            }
            bresult = vikunja.put(
                f"/projects/{project_id}/views/{kanban_view_id}/buckets",
                bucket_payload,
            )
            if bresult:
                state.set("buckets", sgid, bresult["id"])
                log.debug(
                    "Created bucket '%s' → %d", section.get("name"), bresult["id"]
                )


# ---------------------------------------------------------------------------
# Pass 3: Tasks, Subtasks
# ---------------------------------------------------------------------------

_TASK_OPT_FIELDS = (
    "name,notes,html_notes,completed,due_on,due_at,start_on,start_at,"
    "assignee.email,tags.gid,memberships.project.gid,memberships.section.gid,"
    "custom_fields,num_subtasks,permalink_url,gid"
)


def _create_task(
    asana: AsanaClient,
    vikunja: VikunjaClient,
    state: StateStore,
    task: dict,
    project_id: int,
    project_gid: str,
    parent_task_id: Optional[int] = None,
) -> Optional[int]:
    gid = task["gid"]
    if state.has("tasks", gid):
        return state.get("tasks", gid)

    name = task.get("name", "").strip() or "(untitled)"

    # Bucket
    bucket_id = None
    if parent_task_id is None:
        for m in task.get("memberships", []):
            if m.get("project", {}).get("gid") == project_gid:
                sgid = (m.get("section") or {}).get("gid")
                if sgid:
                    bucket_id = state.get("buckets", sgid)
                break

    # Priority
    priority = 0
    for cf in task.get("custom_fields", []):
        if cf.get("name", "").lower() == "priority":
            priority = priority_map(cf.get("display_value"))
            break

    description = build_description(
        task.get("notes") or "",
        task.get("custom_fields") or [],
    )

    payload: dict[str, Any] = {
        "title": name,
        "description": description,
        "done": task.get("completed", False),
        "priority": priority,
    }
    if bucket_id:
        payload["bucket_id"] = bucket_id
    due = format_date(task.get("due_on"), task.get("due_at"))
    if due:
        payload["due_date"] = due
    start = format_start_date(task.get("start_on"), task.get("start_at"))
    if start:
        payload["start_date"] = start

    result = vikunja.put(f"/projects/{project_id}/tasks", payload)
    if not result:
        log.error("Failed to create task '%s' (gid=%s)", name, gid)
        return None

    task_id = result["id"]
    state.set("tasks", gid, task_id)
    log.debug("Created task '%s' → %d", name, task_id)

    # Assignee
    email = (task.get("assignee") or {}).get("email", "").strip().lower()
    if email:
        uid = _resolve_email(email, vikunja, state)
        if uid:
            vikunja.put(f"/tasks/{task_id}/assignees", {"user_id": uid})
        else:
            log.warning(
                "Assignee '%s' not found in Vikunja; task '%s' unassigned", email, name
            )

    # Labels
    for tag in task.get("tags", []):
        tgid = tag["gid"]
        label_id = state.get("labels", tgid)
        if label_id:
            vikunja.put(f"/tasks/{task_id}/labels", {"label_id": label_id})

    # Parent relation
    if parent_task_id is not None:
        vikunja.put(
            f"/tasks/{parent_task_id}/relations",
            {
                "other_task_id": task_id,
                "relation_kind": "subtask",
            },
        )

    # Subtasks (recursive)
    if task.get("num_subtasks", 0) > 0:
        for subtask in asana.paginate(
            f"/tasks/{gid}/subtasks", {"opt_fields": _TASK_OPT_FIELDS}
        ):
            _create_task(
                asana,
                vikunja,
                state,
                subtask,
                project_id,
                project_gid,
                parent_task_id=task_id,
            )

    return task_id


def migrate_tasks(
    asana: AsanaClient, vikunja: VikunjaClient, state: StateStore
) -> None:
    log.info("Pass 3: migrating tasks and subtasks")
    for proj_gid, project_id in dict(state.all("projects")).items():
        log.info("Migrating tasks for project gid=%s", proj_gid)
        for task in asana.paginate(
            f"/projects/{proj_gid}/tasks", {"opt_fields": _TASK_OPT_FIELDS}
        ):
            _create_task(asana, vikunja, state, task, project_id, proj_gid)


# ---------------------------------------------------------------------------
# Pass 4: Dependencies
# ---------------------------------------------------------------------------


def migrate_dependencies(
    asana: AsanaClient, vikunja: VikunjaClient, state: StateStore
) -> None:
    log.info("Pass 4: migrating task dependencies")
    all_tasks = dict(state.all("tasks"))
    total = len(all_tasks)
    for i, (task_gid, task_id) in enumerate(all_tasks.items(), 1):
        if i % 50 == 0 or i == total:
            log.info("Pass 4: checking dependencies %d/%d", i, total)
        resp = asana.get(f"/tasks/{task_gid}/dependencies", {"opt_fields": "gid"})
        deps = resp.get("data", [])
        for dep in deps:
            blocker_gid = dep["gid"]
            relation_key = f"{task_gid}:{blocker_gid}"
            if state.has("completed_relations", relation_key):
                continue
            blocker_id = state.get("tasks", blocker_gid)
            if not blocker_id:
                log.warning(
                    "Dependency blocker gid=%s not migrated yet, skipping", blocker_gid
                )
                continue
            result = vikunja.put(
                f"/tasks/{task_id}/relations",
                {
                    "other_task_id": blocker_id,
                    "relation_kind": "blocked",
                },
            )
            if result is not None:
                state.set("completed_relations", relation_key)


# ---------------------------------------------------------------------------
# Pass 5: Comments & Attachments
# ---------------------------------------------------------------------------


def migrate_comments_and_attachments(
    asana: AsanaClient,
    vikunja: VikunjaClient,
    state: StateStore,
    skip_attachments: bool,
) -> None:
    log.info("Pass 5: migrating comments and attachments")
    all_tasks = dict(state.all("tasks"))
    total = len(all_tasks)

    for i, (task_gid, task_id) in enumerate(all_tasks.items(), 1):
        if i % 50 == 0 or i == total:
            log.info("Pass 5: processing task %d/%d", i, total)
        # Comments
        stories = asana.get(
            f"/tasks/{task_gid}/stories",
            {
                "opt_fields": "gid,resource_subtype,text,created_at,created_by.name",
            },
        )
        for story in stories.get("data", []):
            if story.get("resource_subtype") != "comment_added":
                continue
            text = (story.get("text") or "").strip()
            if not text:
                continue
            sgid = story["gid"]
            if state.has("completed_comments", sgid):
                continue
            author = (story.get("created_by") or {}).get("name", "Unknown")
            ts = story.get("created_at", "")[:16].replace("T", " ")
            body = f"**{author}** *({ts} UTC)*:\n\n{text}"
            result = vikunja.put(f"/tasks/{task_id}/comments", {"comment": body})
            if result is not None:
                state.set("completed_comments", sgid)

        # Attachments
        if skip_attachments:
            continue

        atts = asana.get(
            f"/tasks/{task_gid}/attachments",
            {
                "opt_fields": "gid,name,download_url,size",
            },
        )
        for att in atts.get("data", []):
            agid = att["gid"]
            if state.has("completed_attachments", agid):
                continue
            download_url = att.get("download_url")
            if not download_url:
                log.info(
                    "Skipping external attachment '%s' (no download_url)",
                    att.get("name"),
                )
                continue

            filename = att.get("name", "attachment")
            size = att.get("size", 0) or 0

            try:
                if size > 20 * 1024 * 1024:
                    # stream to temp file
                    with tempfile.NamedTemporaryFile(delete=False) as tmp:
                        tmp_path = tmp.name
                    with httpx.stream("GET", download_url, timeout=300) as r:
                        with open(tmp_path, "wb") as f:
                            for chunk in r.iter_bytes(chunk_size=65536):
                                f.write(chunk)
                    with open(tmp_path, "rb") as f:
                        content = f.read()
                    os.unlink(tmp_path)
                else:
                    resp = httpx.get(download_url, timeout=120)
                    resp.raise_for_status()
                    content = resp.content
            except Exception as exc:
                log.error("Failed to download attachment '%s': %s", filename, exc)
                continue

            result = vikunja.request(
                "PUT",
                f"/tasks/{task_id}/attachments",
                files={"files": (filename, content)},
            )
            if result is not None:
                state.set("completed_attachments", agid)
                log.debug("Uploaded attachment '%s'", filename)


# ---------------------------------------------------------------------------
# Dry-run wrapper
# ---------------------------------------------------------------------------


class DryRunVikunja(VikunjaClient):
    _fake_id = 10000

    def request(self, method: str, path: str, **kwargs) -> Optional[dict]:
        if method.upper() in {"PUT", "POST"}:
            payload = kwargs.get("json") or kwargs.get("files", {})
            log.info(
                "[DRY-RUN] %s %s — %s",
                method,
                path,
                json.dumps(payload, default=str)[:200],
            )
            DryRunVikunja._fake_id += 1
            return {"id": DryRunVikunja._fake_id}
        if method.upper() == "DELETE":
            log.info("[DRY-RUN] DELETE %s", path)
            return {}
        return super().request(method, path, **kwargs)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate Asana workspace to Vikunja")
    parser.add_argument(
        "--dry-run", action="store_true", help="Log payloads without writing to Vikunja"
    )
    parser.add_argument("--project-gid", metavar="GID", help="Migrate a single project")
    parser.add_argument(
        "--skip-attachments", action="store_true", help="Skip binary attachment uploads"
    )
    parser.add_argument(
        "--state-file",
        default="migration_state.json",
        metavar="PATH",
        help="Idempotency checkpoint file",
    )
    args = parser.parse_args()

    load_config()

    state = StateStore(args.state_file, dry_run=args.dry_run)
    asana = AsanaClient(ASANA_PAT)

    if args.dry_run:
        log.info("=== DRY RUN — no writes will be made to Vikunja ===")
        vikunja: VikunjaClient = DryRunVikunja(VIKUNJA_URL, VIKUNJA_TOKEN)
    else:
        vikunja = VikunjaClient(VIKUNJA_URL, VIKUNJA_TOKEN)

    migrate_users_and_labels(asana, vikunja, state)
    migrate_projects(asana, vikunja, state, args.project_gid)
    migrate_tasks(asana, vikunja, state)
    migrate_dependencies(asana, vikunja, state)
    migrate_comments_and_attachments(asana, vikunja, state, args.skip_attachments)

    log.info("Migration complete.")


if __name__ == "__main__":
    main()
