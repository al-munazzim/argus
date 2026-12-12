# Argus Sub-Agent Procedures

Standard procedures for AI agents performing community management tasks.

## Notification Triage

### Reservation lifecycle (scheduled triage workers)

`argus notif lock <id>` still accepts the old positional ID, but **now prints a
`token=<hex>` owner credential**. Existing jobs that call bare `unlock` or
`act`/`dismiss` after `lock` must be updated before deployment: bare finalize
cannot alter a claimed row, and bare unlock fails. Keep the token private (do
not post it in issues or logs). Stop old CLI workers before upgrading the
database: a pre-upgrade binary does not enforce these token checks. The
default lease is 60 minutes; choose
`--lease-minutes N` to exceed expected work duration. There is no renewal
command; if the lease expires, stop work and claim again, re-reading the
GitHub thread before any external action. A token fences DB finalization,
**not** an already issued GitHub comment or review.

```bash
# Pseudocode for an orchestrator: parse token=... from a successful lock only.
result=$(argus notif lock "$id" --lease-minutes 90) || exit 1
token=${result##*token=}
finished=0
cleanup() {
    if [ "$finished" -eq 0 ]; then
        argus notif unlock "$id" --token "$token" || \
            echo "Lease already expired/reclaimed; inspect pending notification $id" >&2
    fi
}
trap cleanup EXIT   # also install INT/TERM handlers to exit through cleanup
# Verify the exact GitHub event and complete external work here. If unfinished,
# leave finished=0 and exit; do NOT record it as acted.
argus notif act "$id" reviewed "Verified review" --token "$token" || exit 1
finished=1  # act/dismiss atomically finalizes and releases the DB claim
```

On errors and graceful timeouts, run cleanup in `finally`/a shell exit trap.
SIGKILL, process crashes and missed traps cannot run cleanup; the finite lease
then makes the row visible in `notif list --pending` for the next run. Check
`argus status`, `argus notif list --pending` and `argus notif audit` for
expired/legacy locks. A fresh `lock` atomically reclaims an expired lease;
stale tokens cannot `act`, `dismiss` or `unlock`. A new reason (for example
`subscribed` → `mention`) retains a live claim instead of stealing it; the
old token cannot finalize the changed event. Cleanup releases it, or it
reappears on expiry. Same-reason GitHub activity is outside this guarantee.

Pre-migration `processing=1` rows lack an owner/time. They appear in the
pending list **as diagnostics, not claimable work**. Check the scheduler's
currently running execution and the original worker's command history first;
then release only the verified orphan with
`argus notif unlock <id> --recover-legacy`. No automatic migration clears
these rows. Do not retry an external action merely because a lease expired:
inspect GitHub for work the old worker may have completed before recording.

### Input
- Pending notifications from `argus notif list --pending`

### Process

1. **Classify** each notification:
   - `review-request`: Someone requested your review
   - `mention`: You were mentioned
   - `assign`: Issue/PR was assigned to you
   - `comment`: New comment on subscribed thread
   - `ci-failure`: CI/CD failure notification

2. **Prioritize**:
   - P1 (immediate): Security issues, prod failures
   - P2 (same day): Review requests, direct mentions
   - P3 (when possible): General comments, updates

3. **Act**:
   - For each notification, either:
     - Take action (review, respond, fix)
     - Escalate (create escalation)
     - Dismiss (with reason)

### Output

```bash
# For an unclaimed row only; when claimed, pass --token "$token" as above.
# After processing each notification
argus notif act <id> <action> "<brief detail>"

# Or dismiss
argus notif dismiss <id> "<reason>"

# Log activity
argus activity log <action> "<detail>" [--issue <id>]
```

## Pull Request Review

### Input
- PR notification or explicit request

### Process

1. **Read PR**: Check title, description, changes
2. **Assess scope**: Is this a minor fix or major change?
3. **Review code**: Look for issues, suggest improvements
4. **Leave feedback**: Comment on GitHub
5. **Log action**: Record what you did

### Output

```bash
argus notif act <id> reviewed "Approved with comments"
argus activity log pr-review "Reviewed PR #123: Added caching layer"
```

## Escalation Handling

### When to Escalate

- Notification pending > 48 hours
- Security-related issues
- Unclear requirements needing human decision
- Permission/access issues

### Process

```bash
# Create escalation
argus escalate create \
  --category "stale-notification" \
  --title "PR #123 needs maintainer input" \
  --priority high

# After human acknowledges
argus escalate ack <id>

# After resolution
argus escalate resolve <id> \
  --by "k9ert" \
  --resolution "Merged after fixes"
```

## Daily Routine

Suggested daily workflow for automated community management:

```bash
# Morning
argus notif pull
argus status
argus notif list --pending --limit 20

# Process notifications (triage, respond, escalate)
# ... actions ...

# End of day
argus notif audit --stale-hours 48
argus activity list --limit 10
```

## Reporting

For summaries:

```sql
-- Via datasette or direct SQL
SELECT action, COUNT(*) 
FROM activity_log 
WHERE timestamp > date('now', '-7 days')
GROUP BY action;
```

Dashboard at http://localhost:8101 provides visual overview.
