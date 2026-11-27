#!/usr/bin/env python3
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
import logging

VIKUNJA_URL = os.environ["VIKUNJA_URL"].rstrip("/")
API_TOKEN = os.environ["VIKUNJA_API_TOKEN"]
SUBTASK_LABEL_ID = int(os.environ["SUBTASK_LABEL_ID"])
# Optional: set to the label ID of your deep-clone trigger label to enable recursive duplication.
DEEP_CLONE_LABEL_ID = (
    int(os.environ["DEEP_CLONE_LABEL_ID"])
    if os.environ.get("DEEP_CLONE_LABEL_ID")
    else None
)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").encode("utf-8")
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8787"))


def api_request(method: str, path: str, payload: dict | None = None) -> dict | None:
    url = f"{VIKUNJA_URL}/api/v1{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {API_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        if method == "DELETE" and e.code == 404:
            return None
        body = e.read().decode("utf-8", "ignore")
        # Vikunja 400 code 8001 = label already exists; ignore silently.
        if method == "PUT" and e.code == 400 and '"code":8001' in body:
            return None
        logging.error(f"[ERROR] {method} {path} -> HTTP {e.code}: {body}")
        return None


def extract_child_task_id(data: dict) -> int | None:
    relation = data.get("relation") or {}
    kind = relation.get("relation_kind")
    if kind == "subtask":
        return relation.get("other_task_id")
    if kind == "parenttask":
        return relation.get("task_id")
    return None


def has_remaining_parents(task_id: int) -> bool:
    task = api_request("GET", f"/tasks/{task_id}")
    if not task:
        return False
    parents = (task.get("related_tasks") or {}).get("parenttask") or []
    return len(parents) > 0


def clone_subtasks_recursively(
    source_task_id: int, target_parent_id: int, target_project_id: int
) -> None:
    source_task = api_request("GET", f"/tasks/{source_task_id}")
    if not source_task:
        return
    subtasks = (source_task.get("related_tasks") or {}).get("subtask") or []

    for sub in subtasks:
        full_sub = api_request("GET", f"/tasks/{sub['id']}")
        if not full_sub:
            continue

        # Only include fields that have a value; omit None dates so Vikunja treats them as unset.
        payload = {
            k: v
            for k, v in {
                "title": full_sub["title"],
                "description": full_sub.get("description", ""),
                "priority": full_sub.get("priority", 0),
                "due_date": full_sub.get("due_date"),
                "start_date": full_sub.get("start_date"),
                "end_date": full_sub.get("end_date"),
                "hex_color": full_sub.get("hex_color", ""),
            }.items()
            if v is not None
        }

        new_sub = api_request("PUT", f"/projects/{target_project_id}/tasks", payload)
        if not new_sub:
            logging.error(
                f"[deep-clone] Failed to create subtask clone of task {sub['id']}"
            )
            continue
        new_sub_id = new_sub["id"]

        # Copy labels, skipping the deep-clone trigger so cloned subtasks don't re-trigger.
        for label in full_sub.get("labels") or []:
            if label["id"] != DEEP_CLONE_LABEL_ID:
                api_request(
                    "PUT", f"/tasks/{new_sub_id}/labels", {"label_id": label["id"]}
                )

        # Attach the clone to its new parent.
        api_request(
            "PUT",
            f"/tasks/{target_parent_id}/relations",
            {
                "other_task_id": new_sub_id,
                "relation_kind": "subtask",
            },
        )

        logging.info(
            f"[deep-clone] Cloned task {sub['id']} → {new_sub_id} under parent {target_parent_id}"
        )
        clone_subtasks_recursively(sub["id"], new_sub_id, target_project_id)


def cascade_project_move(task_id: int, new_project_id: int) -> None:
    task = api_request("GET", f"/tasks/{task_id}")
    if not task:
        return
    subtasks = (task.get("related_tasks") or {}).get("subtask") or []

    for sub in subtasks:
        if sub.get("project_id") != new_project_id:
            logging.info(
                f"[cascade] Moving subtask {sub['id']} to project {new_project_id} (parent {task_id} moved)"
            )
            # Updating project_id fires task.updated on the subtask, which cascades further.
            api_request("POST", f"/tasks/{sub['id']}", {"project_id": new_project_id})


class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_length)

        if WEBHOOK_SECRET:
            signature = self.headers.get("X-Vikunja-Signature", "")
            expected = hmac.new(WEBHOOK_SECRET, raw_body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                self.send_response(401)
                self.end_headers()
                return

        try:
            event = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError:
            self.send_response(400)
            self.end_headers()
            return

        # Respond immediately so Vikunja doesn't time out and retry the webhook.
        self.send_response(200)
        self.end_headers()

        threading.Thread(target=self._process_event, args=(event,), daemon=True).start()

    def _process_event(self, event: dict) -> None:
        event_name = event.get("event_name")
        data = event.get("data") or {}

        if event_name in ("task.relation.created", "task.relation.deleted"):
            self._handle_relation_event(event_name, data)
        elif event_name == "task.updated":
            self._handle_task_updated(data)

    def _handle_relation_event(self, event_name: str, data: dict) -> None:
        relation = data.get("relation") or {}
        kind = relation.get("relation_kind")
        child_id = extract_child_task_id(data)

        if event_name == "task.relation.created":
            if child_id:
                logging.info(f"Labelling task {child_id} as subtask")
                api_request(
                    "PUT", f"/tasks/{child_id}/labels", {"label_id": SUBTASK_LABEL_ID}
                )

            if kind == "copiedfrom" and DEEP_CLONE_LABEL_ID:
                new_task_id = relation.get("task_id")
                original_task_id = relation.get("other_task_id")
                if new_task_id and original_task_id:
                    # Brief pause — Vikunja copies labels onto the new task shortly after the relation.
                    time.sleep(0.5)
                    original_task = api_request("GET", f"/tasks/{original_task_id}")
                    if original_task:
                        label_ids = [
                            lbl["id"] for lbl in (original_task.get("labels") or [])
                        ]
                        if DEEP_CLONE_LABEL_ID in label_ids:
                            new_task = api_request("GET", f"/tasks/{new_task_id}")
                            if new_task:
                                logging.info(
                                    f"[deep-clone] Starting recursive clone: "
                                    f"task {original_task_id} → {new_task_id} "
                                    f"in project {new_task['project_id']}"
                                )
                                clone_subtasks_recursively(
                                    original_task_id,
                                    new_task_id,
                                    new_task["project_id"],
                                )

        elif event_name == "task.relation.deleted":
            if child_id:
                if not has_remaining_parents(child_id):
                    logging.info(
                        f"Removing subtask label from task {child_id} (no remaining parents)"
                    )
                    api_request(
                        "DELETE", f"/tasks/{child_id}/labels/{SUBTASK_LABEL_ID}"
                    )
                else:
                    logging.info(
                        f"Task {child_id} still has parents; keeping subtask label"
                    )

    def _handle_task_updated(self, data: dict) -> None:
        task_data = data.get("task") or {}
        task_id = task_data.get("id")
        new_project_id = task_data.get("project_id")
        if task_id and new_project_id:
            cascade_project_move(task_id, new_project_id)

    def log_message(self, format, *args):
        logging.debug(f"{self.client_address[0]} - {format % args}")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    server = HTTPServer((LISTEN_HOST, LISTEN_PORT), WebhookHandler)
    logging.info(f"Listening on http://{LISTEN_HOST}:{LISTEN_PORT}")
    server.serve_forever()
