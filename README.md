# Asana → Vikunja Migrator

A Python CLI that migrates an entire Asana workspace into a self-hosted [Vikunja](https://vikunja.io) instance. Idempotent — safe to restart after failure.

## What gets migrated

- **Projects** → Vikunja projects with team permissions
- **Sections** → Kanban board buckets (column order preserved)
- **Tasks & subtasks** → with assignees, labels, priorities, due/start dates, and custom fields
- **Dependencies** → `blocked` relations between tasks
- **Comments** → with original author and timestamp header
- **Attachments** → binary files uploaded to Vikunja

## Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (`pip install uv` or `curl -LsSf https://astral.sh/uv/install.sh | sh`)
- Asana Personal Access Token
- Vikunja API token with admin or team-owner rights
- Vikunja `config.yml`: set `mailer.enabled: false` before running to prevent notification spam

## Setup

```bash
cp .env.example .env
# edit .env with your credentials
```

`.env` fields:

| Variable | Description |
|---|---|
| `ASANA_PAT` | Asana Personal Access Token |
| `ASANA_WORKSPACE_GID` | GID of your Asana workspace |
| `VIKUNJA_URL` | Base URL of your Vikunja instance (no trailing slash) |
| `VIKUNJA_TOKEN` | Vikunja API token |
| `VIKUNJA_TEAM_ID` | Numeric ID of the team to grant project access |

## Usage

### Dry run (no writes)

```bash
uv run migrate.py --dry-run
```

Logs all resolved user emails, section counts, and task totals to `migration.log` without touching Vikunja.

### Single-project canary test

```bash
uv run migrate.py --project-gid 1234567890123456
```

Migrates one project. Inspect the result in the Vikunja UI before running the full workspace.

### Full workspace migration

```bash
uv run migrate.py
```

Migrates all projects. Re-run any time — `migration_state.json` guarantees zero duplicates.

### Skip attachments (fast structure pass)

```bash
uv run migrate.py --skip-attachments
```

### Custom state file

```bash
uv run migrate.py --state-file /path/to/checkpoint.json
```

## CLI flags

| Flag | Description |
|---|---|
| `--dry-run` | Read-only: log payloads, write nothing |
| `--project-gid GID` | Migrate a single project only |
| `--skip-attachments` | Skip binary file uploads |
| `--state-file PATH` | Path to idempotency checkpoint (default: `migration_state.json`) |

## How idempotency works

Every resource created in Vikunja is recorded in `migration_state.json` mapping `asana_gid → vikunja_id`. Before creating anything, the script checks this file. If the GID is already mapped, the existing Vikunja ID is reused and creation is skipped. This means the script can be interrupted and re-run with no duplicates.

## Post-migration

1. Re-enable email in Vikunja `config.yml` (`mailer.enabled: true`) and restart the service.
2. Back up the database (`mysqldump`) and the Vikunja `files/` directory.

## Vikunja enhancements

After migration, a webhook listener ([`vikunja-task-enhancer.py`](vikunja-task-enhancer.py)) can be deployed as a systemd service to add Asana-like behaviour to Vikunja:

- **Subtask labelling** — child tasks are tagged `subtask` automatically, powering a Kanban filter that hides them from the board
- **Deep clone** — tag a task `deep-clone` and duplicate it to recursively recreate its full subtask tree in the new task's project
- **Cascade project move** — moving a parent task to a different project moves all its subtasks with it, cascading down every level

See [TASK-ENHANCER.md](TASK-ENHANCER.md) for full setup instructions.

## Running without pyproject.toml

```bash
uv run --with httpx --with python-dotenv migrate.py
```
