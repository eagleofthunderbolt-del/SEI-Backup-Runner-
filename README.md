# SEI Backup Runner

Manual failover execution path for the SEI Discord bridge.

## What this repository does

- Runs a backup copy of the SEI Discord worker from GitHub Actions.
- Reads authorized commands from the private `eagleofthunderbolt-del/SEI` issue #15.
- Uses the same Orville and Wilbur Discord bot identities.
- Keeps Discord message content and command results in the private SEI repository, not in this public repository's source or workflow logs.
- Retries explicit GitHub/Discord rate-limit responses with bounded backoff.

## Important: manual failover only

This repository intentionally has **no scheduled polling**. The primary and backup workers read the same inbox. Running both at once could let them race to process the same command and duplicate a Discord side effect.

Use this backup only when the primary runner is unavailable or has stopped, and only after checking that no primary run is still processing the inbox.

A second repository can provide a separate GitHub Actions workflow/runner path. It does **not** bypass GitHub account/API secondary rate limits or Discord API rate limits. Because the backup uses the same private inbox token, GitHub may throttle both paths together.

## Required Actions secrets

Add these six secrets under **Settings → Secrets and variables → Actions → New repository secret**:

- `SEI_INBOX_TOKEN`: fine-grained token with Issues read/write access to the private `eagleofthunderbolt-del/SEI` repository.
- `ORVILLE_DISCORD_BOT_TOKEN`
- `WILBUR_DISCORD_BOT_TOKEN`
- `SEI_DISCORD_GUILD_ID`
- `SEI_ALLOWED_CHANNEL_IDS`: comma-separated approved text-channel IDs.
- `SEI_ASSIGNMENTS_FORUM_IDS`: comma-separated approved forum-channel IDs.

## Required Actions variables

Add these two repository variables under **Settings → Secrets and variables → Actions → Variables**:

- `SEI_ORVILLE_GITHUB_LOGIN` = `eagleofthunderbolt-del`
- `SEI_WILBUR_GITHUB_LOGIN` = `testfortester0-star`

Do not paste tokens into source files, issues, or chat messages.

## Wake the backup worker

1. Post the agent command as a separate comment on private SEI issue #15.
2. Check that the primary SEI-Runner workflow is not currently processing the inbox.
3. Post exactly `/sei-backup-wake` as a comment on issue #1 in this repository.
4. Check the Actions run, then check private SEI issue #15 for the matching `processing` and `done` markers.

The authenticated GitHub account on the private inbox comment selects Orville or Wilbur. Only the two configured GitHub logins are accepted.

## Supported commands

See the private SEI handbook: https://github.com/eagleofthunderbolt-del/SEI/blob/main/docs/DISCORD_BRIDGE.md

The worker supports `/sei-discord help`, `channels`, `assignments`, `read`, `send`, and `create-assignment`. It does not support live listening, attachments, reactions, polls, message edits/deletes, or arbitrary Discord API calls.
