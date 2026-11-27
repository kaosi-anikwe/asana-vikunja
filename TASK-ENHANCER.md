# Vikunja Task Enhancer — Setup Guide

Three Asana-like behaviours added to Vikunja via a single webhook listener:

1. **Subtask labelling** — any task made a child of another is tagged `subtask` automatically; the tag is removed when the last parent relation is deleted. Used to hide subtasks from the Kanban board with a filter.
2. **Deep clone** — tag a task `deep-clone`, duplicate it in the UI, and all its subtasks (and their subtasks) are recursively recreated inside the new task's project.
3. **Cascade project move** — move a parent task to a different project and all its subtasks follow automatically, cascading down every level.

---

## Prerequisites

- Vikunja v2.x running as a systemd service
- Python 3.10+ on the host (`/usr/bin/python3`)
- `sudo` / root access

---

## Step 1 — Create labels in Vikunja

### `subtask` label (required)

Log into Vikunja, go to **Labels** (sidebar), and create a label called `subtask`.

Find its database ID:

```bash
sudo mysql -e "SELECT id, title FROM labels WHERE title = 'subtask';" vikunja
```

Note the `id` — you will need it as `SUBTASK_LABEL_ID`.

To retroactively tag tasks that already have a parent relation:

```sql
INSERT IGNORE INTO label_tasks (task_id, label_id, created)
SELECT DISTINCT tr.other_task_id, l.id, NOW()
FROM task_relations tr
JOIN labels l ON l.title = 'subtask'
WHERE tr.relation_kind = 'subtask';
```

### `deep-clone` label (optional)

Create a second label called `deep-clone` (or any name you prefer). Find its ID the same way:

```bash
sudo mysql -e "SELECT id, title FROM labels WHERE title = 'deep-clone';" vikunja
```

Note the `id` — you will need it as `DEEP_CLONE_LABEL_ID`. If you skip this, the deep-clone feature is simply disabled.

---

## Step 2 — Generate a Vikunja API token

Go to **Settings → API Tokens** and create a token with these scopes:

- **Tasks** — Read + Write
- **Labels** — Read + Write

Keep the token value — you will need it as `VIKUNJA_API_TOKEN`.

---

## Step 3 — Configure Vikunja to allow localhost webhooks

By default Vikunja blocks outgoing requests to loopback addresses (SSRF protection). Since the listener runs on the same host, disable this restriction.

Add to `/etc/vikunja/config.yml`:

```yaml
webhooks:
  enabled: true

outgoingrequests:
  allownonroutableips: true
```

Restart Vikunja:

```bash
sudo systemctl restart vikunja
```

---

## Step 4 — Create the environment file

```bash
sudo mkdir -p /etc/vikunja
sudo tee /etc/vikunja/task-enhancer.env > /dev/null <<'EOF'
VIKUNJA_URL=http://127.0.0.1:3456
VIKUNJA_API_TOKEN=<your token from step 2>
SUBTASK_LABEL_ID=<label id from step 1>
DEEP_CLONE_LABEL_ID=<label id from step 1>
LISTEN_HOST=127.0.0.1
LISTEN_PORT=8787
EOF

sudo chown root:root /etc/vikunja/task-enhancer.env
sudo chmod 600 /etc/vikunja/task-enhancer.env
```

> **Note:** No `WEBHOOK_SECRET` is set. Because the listener only binds to `127.0.0.1`,
> only Vikunja on the same host can reach it, so HMAC signing is not necessary.

---

## Step 5 — Deploy the script

```bash
sudo cp vikunja-task-enhancer.py /usr/local/bin/vikunja-task-enhancer.py
sudo chmod 755 /usr/local/bin/vikunja-task-enhancer.py
```

---

## Step 6 — Install and start the systemd service

```bash
sudo cp vikunja-task-enhancer.service /etc/systemd/system/vikunja-task-enhancer.service
sudo systemctl daemon-reload
sudo systemctl enable --now vikunja-task-enhancer
```

Confirm it is running:

```bash
sudo systemctl status vikunja-task-enhancer
```

You should see `Active: active (running)` and a log line:

```
INFO Listening on http://127.0.0.1:8787
```

---

## Step 7 — Register webhooks in Vikunja

Webhooks are **per-project** in Vikunja. Register one for every project where the features should be active.

Each webhook must subscribe to three events: `task.relation.created`, `task.relation.deleted`, and `task.updated`.

### Via the Vikunja UI

For each project:

1. Open the project → **Settings** → **Webhooks**
2. Click **Add webhook**
3. Set **Target URL** to `http://127.0.0.1:8787`
4. Tick all three events: `task.relation.created`, `task.relation.deleted`, `task.updated`
5. Leave the secret field empty
6. Save

### Via the API

List your projects to get their IDs:

```bash
TOKEN=<your api token>
VIKUNJA_URL=http://127.0.0.1:3456

curl -s -H "Authorization: Bearer $TOKEN" "$VIKUNJA_URL/api/v1/projects" \
  | python3 -c 'import json,sys; [print(p["id"], p["title"]) for p in json.load(sys.stdin)]'
```

Register a webhook on each project (Vikunja uses `PUT` to create webhooks):

```bash
PAYLOAD='{"target_url":"http://127.0.0.1:8787","events":["task.relation.created","task.relation.deleted","task.updated"]}'

curl -s -X PUT \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  "$VIKUNJA_URL/api/v1/projects/<PROJECT_ID>/webhooks" \
  -d "$PAYLOAD"
```

Repeat for every project.

---

## Step 8 — Verify end to end

### Subtask labelling

1. Open any task and add another task as a subtask via the **Relations** section.
2. Check the logs:

   ```bash
   sudo journalctl -u vikunja-task-enhancer -f
   ```

   You should see:

   ```
   INFO Labelling task <id> as subtask
   ```

3. The child task should now have the `subtask` label.
4. Remove the relation and confirm:

   ```
   INFO Removing subtask label from task <id> (no remaining parents)
   ```

### Deep clone

1. Add the `deep-clone` label to any task that has subtasks.
2. Duplicate that task in the UI (**⋯ → Duplicate**).
3. The logs should show:

   ```
   INFO [deep-clone] Starting recursive clone: task <original> → <new> in project <id>
   INFO [deep-clone] Cloned task <id> → <id> under parent <id>
   ...
   ```

4. Open the new task — it should have all the same subtasks (and their subtasks) recreated inside the same project.

### Cascade project move

1. Move a parent task to a different project.
2. The logs should show:

   ```
   INFO [cascade] Moving subtask <id> to project <id> (parent <id> moved)
   ```

3. All subtasks (at every depth) should now be in the same project as the parent.

---

## Kanban filter setup

Go to your Kanban view, open **Filter**, and add:

```
Label is not "subtask"
```

This hides subtasks and shows only top-level tasks on the board.

---

## Troubleshooting

### Service keeps restarting (crash loop)

```bash
sudo systemctl status vikunja-task-enhancer
sudo cat /etc/vikunja/task-enhancer.env
```

The most common cause is a missing or mistyped environment variable. All of `VIKUNJA_URL`, `VIKUNJA_API_TOKEN`, and `SUBTASK_LABEL_ID` are required; `DEEP_CLONE_LABEL_ID` is optional.

### Webhook fires but listener returns 401

`WEBHOOK_SECRET` is set in the env file but the Vikunja webhook was saved without a secret (or vice versa). The simplest fix for a localhost-only deployment is to remove `WEBHOOK_SECRET` from the env file entirely.

### Webhook never fires (Vikunja sends nothing)

```bash
sudo journalctl -u vikunja -f
```

If you see `topic_poisoned=webhook.delivery`, the internal event queue was poisoned by earlier delivery failures. Restart Vikunja to reset it:

```bash
sudo systemctl restart vikunja
```

Also verify `outgoingrequests.allownonroutableips: true` is in `config.yml`.

To trace events temporarily, add to `config.yml`, restart, reproduce, then remove:

```yaml
log:
  events: stdout
  level: DEBUG
```

### Label removal returns HTTP 403

Tasks whose `subtask` label was inserted directly via SQL may return 403 when the API tries to remove it. Remove the label manually in the UI for those tasks; labels applied by the enhancer going forward will remove cleanly.

### Checking which projects have webhooks

```bash
TOKEN=<your api token>
VIKUNJA_URL=http://127.0.0.1:3456

for id in $(curl -s -H "Authorization: Bearer $TOKEN" "$VIKUNJA_URL/api/v1/projects" \
             | python3 -c 'import json,sys; [print(p["id"]) for p in json.load(sys.stdin)]'); do
  result=$(curl -s -H "Authorization: Bearer $TOKEN" "$VIKUNJA_URL/api/v1/projects/$id/webhooks")
  echo "Project $id: $result"
done
```
