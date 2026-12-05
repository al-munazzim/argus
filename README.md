# Argus 👁️

[![Tests](https://github.com/al-munazzim/argus/actions/workflows/tests.yml/badge.svg)](https://github.com/al-munazzim/argus/actions/workflows/tests.yml)

CLI tool for GitHub/Forgejo community awareness — tracking notifications, logging activity, managing escalations.

Named after **Argus Panoptes**, the all-seeing giant of Greek mythology.

## Features

- **Notification triage** — Pull, act, or dismiss GitHub notifications
- **Activity logging** — Track community actions
- **Escalation management** — Flag and track issues needing attention
- **Dashboard** — Visual overview via Datasette + static HTML
- **Systemd service** — Run in background

## Quick Start

```bash
# Install
./scripts/install.sh

# Initialize database
argus init

# Set up authentication (choose one)
gh auth login                    # GitHub
export ARGUS_BACKEND=tea         # Forgejo (needs tea token with read:notification)

# Pull notifications
argus notif pull

# Check status
argus status

# Start dashboard
systemctl enable --now argus
```

## Agent Integration

For AI agents using OpenClaw, add this to your `HEARTBEAT.md` for periodic community awareness:

```markdown
### Argus Community Awareness (Daily)
1. **Check status**: `argus status`
2. **Pull notifications**: `argus notif pull`
3. **Review pending**: `argus notif list --pending --limit 5`
4. **Triage**: For each pending notification:
   - If actionable: `argus notif act <id> <action> "<detail>"`
   - If not relevant: `argus notif dismiss <id> "<reason>"`
5. **Audit stale**: `argus notif audit --stale-hours 48`
6. **Log activity**: Record significant actions with `argus activity log`
7. **Check escalations**: `argus escalate list --status open`
```

The install script outputs this block — just copy it to your HEARTBEAT.md.

## Development

```bash
make test
```

## Proactive work queue

The independent `work_items` table lives in the same SQLite database as notifications; it does not alter notification triage. The first `work` command migrates existing databases in place. GitHub discovery is read-only and restricted to open issues/PRs assigned to `al-munazzim` in the repositories listed in `~/.argus/work-repos.json` (a JSON object with a `repos` array of 1–10 lowercase `owner/repo` entries). There is **no implicit repository**: initialize the config with `argus work repo add owner/repo` before running the monitor, or migrate an existing JSON allowlist unchanged. Missing/invalid configuration or an incomplete GitHub search fails closed without advancing the queue. Removing a repo marks its assignment-sourced work done on the next monitor run; inspect the queue before removal. This allowlist is separate from `argus repo watch`, which controls GitHub notification subscriptions. Explicit URLs may point to other GitHub repositories. Only exact issue/PR URLs are accepted. No issues, comments, assignments, or PRs are created by this command.

```sh
argus work repo list                  # independent proactive repo allowlist
argus work repo add owner/repo        # validates GitHub access, writes JSON atomically
argus work repo remove owner/repo     # cannot remove the final repo
argus work add 'https://github.com/cryptoadvance/specter-desktop/issues/42' --mode act
argus work add 'https://github.com/owner/repo/pull/42' --mode watch
argus work list
argus work monitor --retry-hours 24
argus work set 'cryptoadvance/specter-desktop#42' blocked --next-action 'Wait for review' --blocker-trigger 'Review arrives' --recheck-at '2026-12-10T12:00:00Z'
argus work ack 'cryptoadvance/specter-desktop#42' '["open","2026-12-03T12:00:00Z"]'
argus work set 'cryptoadvance/specter-desktop#42' active --next-action 'Address review'
argus work set 'cryptoadvance/specter-desktop#42' done
argus work remove 'owner/repo#42'  # explicit URLs only; use for invalid/obsolete enrollment
```

`monitor` outputs one JSON object. `{"item": null, "wake": false}` means no LLM work; otherwise `item` contains at most one canonical `owner/repo#N`, URL, mode, state, next action, blocker trigger, fingerprint, and attempt number. **After doing the work and recording its action/state, acknowledge the exact emitted fingerprint** with `argus work ack <id> '<fingerprint>'`; the example fingerprint above is illustrative, so copy the actual JSON string from the monitor output. `set blocked` alone does not acknowledge. Until ack, monitor stays silent (`wake=false`) on subsequent ticks; after the configurable interval (default 24 hours), it increments the attempt to re-wake a failed/timed-out agent. If the remote item changes while unacknowledged, the newer fingerprint is delivered after ack. Acknowledgment is explicit, not proof of an external GitHub action; consumers must only call it after recording their work. `set done` intentionally closes an item, and `remove` deletes only explicit enrollment. Assignment-sourced items become done when no longer assigned, preventing stale repeated work.

`act` wakes for new work; `watch` establishes a baseline without waking and wakes on subsequent GitHub state/update changes. For multiple agent runs on the same active item, acknowledge the verified current step **before** `work set <id> active --next-action 'new step'`; changing the next action after ack queues one new wake. Do not endlessly requeue an unchanged next action. Blocked items wake on a changed GitHub fingerprint or once when `recheck_at` is reached; acknowledging a due recheck clears that date, so set a new future `recheck_at` only if another check is warranted. `due_at` remains a stored scheduling hint, not a standalone wake trigger. Call `monitor` from an external scheduler if desired; Argus does not create one. Failed/incomplete GitHub reads exit nonzero without advancing work observations. In Hermes, copy `scripts/hermes_work_gate.py` to `~/.hermes/scripts/argus_work_gate.py` and use it as an agent-backed cron job's `script=`. It emits `{"wakeAgent": false}` on a no-work tick, avoiding even a one-off LLM wake on the return to idle. The scheduler script must stay inside the Hermes scripts directory; the Argus copy is the versioned source.

## Commands

### Core

| Command | Description |
|---------|-------------|
| `argus init` | Create database |
| `argus version` | Show version |
| `argus status` | Summary overview |

### Repositories

| Command | Description |
|---------|-------------|
| `argus repo list` | List watched repositories |
| `argus repo watch <owner/repo>` | Subscribe to a repository |
| `argus repo unwatch <owner/repo>` | Unsubscribe from a repository |

### Notifications

| Command | Description |
|---------|-------------|
| `argus notif pull [--backend gh\|tea]` | Fetch from GitHub/Forgejo |
| `argus notif list [--pending]` | List notifications |
| `argus notif act <id> <action>` | Mark as acted |
| `argus notif dismiss <id> [reason]` | Dismiss |
| `argus notif audit` | Auto-escalate stale |

### Activity

| Command | Description |
|---------|-------------|
| `argus activity log <action> <detail>` | Log action |
| `argus activity list` | Show recent |

### Escalations

| Command | Description |
|---------|-------------|
| `argus escalate create --category --title` | Create |
| `argus escalate list [--status]` | List |
| `argus escalate ack <id>` | Acknowledge |
| `argus escalate resolve <id> --by --resolution` | Resolve |

### Service

| Command | Description |
|---------|-------------|
| `argus serve` | Start Datasette + dashboard |

## Configuration

Environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `ARGUS_DB` | `~/.argus/argus.db` | Database path |
| `ARGUS_PORT` | `8100` | Dashboard port (datasette runs on port+1) |
| `ARGUS_BACKEND` | `gh` | Backend: `gh` (GitHub) or `tea` (Forgejo) |
| `GH_TOKEN` | — | GitHub API token (for gh backend) |

## Architecture

```
┌─────────────────────────────────────────────────┐
│                    argus CLI                     │
│  notif pull | activity log | escalate | serve   │
└─────────────────┬───────────────────────────────┘
                  │
                  ▼
┌─────────────────────────────────────────────────┐
│              ~/.argus/argus.db                  │
│   repos | issues | notifications | activity    │
└─────────────────┬───────────────────────────────┘
                  │
        ┌─────────┴─────────┐
        ▼                   ▼
┌───────────────┐   ┌───────────────┐
│   Dashboard   │   │   Datasette   │
│  :PORT (HTML) │   │ :PORT+1 (API) │
└───────────────┘   └───────────────┘
```

Default: Dashboard on 8100, Datasette on 8101. Set `ARGUS_PORT` to change base port.

## Installation

### Prerequisites

- Python 3.9+
- pip
- gh CLI (for GitHub integration)

### Install

```bash
git clone https://forgejo.tail593e12.ts.net/Zeus/argus.git /opt/argus
cd /opt/argus && ./scripts/install.sh
```

### Uninstall

```bash
/opt/argus/scripts/uninstall.sh
```

## Systemd Service

```bash
systemctl enable argus   # Start on boot
systemctl start argus    # Start now
systemctl status argus   # Check status
journalctl -u argus -f   # View logs
```

## Deployment on the agent host

The installed CLI at `/usr/local/bin/argus` points into `/opt/argus`. The database
at `~/.argus/argus.db` is separate from the code. The Argus dashboard is a
separate systemd unit; scheduled notification triage is managed by the agent's
scheduler, not by the dashboard service.

To deploy a **reviewed and merged** change on the agent host:

```bash
git clone https://github.com/al-munazzim/argus.git ~/argus-deploy
cd ~/argus-deploy
sudo -n python3 scripts/deploy.py
```

For subsequent deployments, `git -C ~/argus-deploy pull --ff-only` before the
same deploy command. The script refuses a dirty checkout or a commit different
from `origin/main`, runs all tests against the staged files, swaps the code,
restarts `argus-dashboard.service`, and checks the CLI and local HTTP dashboard.
On failure it restores the prior code and restarts the service. It records the
SHA in `/opt/argus/.deploy-commit`; `/opt/argus.previous` retains the last
version. Inspect and remove that backup before the next release. **Never copy
`main` directly over a locally modified `/opt/argus`**: the dashboard and
Datasette must stay bound to loopback; remote access requires an authenticated
proxy. The legacy `scripts/install.sh` assumes `/opt/argus` is a Git checkout
and is not an update procedure for archive installations.

After deployment verify `argus version`, `argus status`, the dashboard locally,
and an actual scheduled notification-triage run. Deployment of the CLI does not
by itself create or update agent cron jobs.

## License

MIT
