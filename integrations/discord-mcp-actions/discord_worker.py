"""Scheduled, at-most-once Discord command worker for the private SEI inbox.

Only fixed commands from two configured GitHub actors are accepted.
All Discord and inbox content stays in the private SEI repository.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

GITHUB_API = "https://api.github.com"
DISCORD_API = "https://discord.com/api/v10"
INBOX_REPO = "eagleofthunderbolt-del/SEI"
INBOX_ISSUE = 15
MAX_RESULT = 5500
INBOX_SCAN_PAGES = 10
USER_AGENT = "SEI-Discord-Backup-Worker/0.1"


class SafeError(Exception):
    pass


def request_json(url: str, *, token: str, auth_prefix: str,
                 method: str = "GET", payload: dict[str, Any] | None = None,
                 github: bool = False, include_link_header: bool = False) -> Any:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"{auth_prefix} {token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json" if github else "application/json",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    # Retry only explicit rate-limit rejections. Never replay a POST after an
    # ambiguous network/server failure: Discord may already have performed it.
    for attempt in range(4):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                raw = response.read()
                data = json.loads(raw.decode("utf-8")) if raw else None
                if include_link_header:
                    return data, response.headers.get("Link", "")
                return data
        except urllib.error.HTTPError as exc:
            raw_error = exc.read(4096).decode("utf-8", errors="replace")
            try:
                error_data = json.loads(raw_error) if raw_error else {}
            except json.JSONDecodeError:
                error_data = {}
            message = str(error_data.get("message", "")).casefold() if isinstance(error_data, dict) else ""
            retry_after = exc.headers.get("Retry-After")
            delay = 0.0
            rate_limited = exc.code == 429
            if github and exc.code == 403 and (
                "secondary rate limit" in message
                or "abuse detection" in message
                or exc.headers.get("X-RateLimit-Remaining") == "0"
            ):
                rate_limited = True
            if rate_limited:
                if retry_after:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = 0.0
                if not delay and github:
                    reset = exc.headers.get("X-RateLimit-Reset")
                    try:
                        delay = max(0.0, float(reset) - time.time()) if reset else 0.0
                    except ValueError:
                        delay = 0.0
                if not delay and not github and isinstance(error_data, dict):
                    try:
                        delay = float(error_data.get("retry_after", 0))
                    except (TypeError, ValueError):
                        delay = 0.0
                if attempt < 3:
                    time.sleep(min(max(delay, 15.0 * (2 ** attempt)), 180.0))
                    continue
                service = "GitHub" if github else "Discord"
                raise SafeError(f"{service} rate limit persisted after bounded retries; retry later.") from None
            if github:
                raise SafeError(
                    "GitHub denied access to the private inbox (HTTP 403). Check the inbox token's repository and Issues permissions."
                    if exc.code == 403 else
                    f"Private SEI inbox request failed (HTTP {exc.code})."
                ) from None
            messages = {
                401: "Discord rejected the selected bot token.",
                403: "Discord denied the operation; check bot permissions.",
                404: "The requested Discord resource was not found.",
            }
            raise SafeError(messages.get(exc.code, f"Discord request failed (HTTP {exc.code}).")) from None
        except (urllib.error.URLError, TimeoutError):
            raise SafeError("A required service could not be reached; no automatic replay was attempted.") from None
    raise SafeError("Request retry budget exhausted.")


def github(token: str, method: str, path: str, payload: dict[str, Any] | None = None,
           include_link_header: bool = False) -> Any:
    return request_json(
        f"{GITHUB_API}{path}", token=token, auth_prefix="Bearer",
        method=method, payload=payload, github=True,
        include_link_header=include_link_header,
    )


def discord(token: str, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    return request_json(
        f"{DISCORD_API}{path}", token=token, auth_prefix="Bot",
        method=method, payload=payload,
    )


def load_config() -> dict[str, Any]:
    inbox_token = os.environ.get("SEI_INBOX_TOKEN", "").strip()
    guild = os.environ.get("SEI_DISCORD_GUILD_ID", "").strip()
    channels = {x.strip() for x in os.environ.get("SEI_ALLOWED_CHANNEL_IDS", "").split(",") if x.strip()}
    forums = {x.strip() for x in os.environ.get("SEI_ASSIGNMENTS_FORUM_IDS", "").split(",") if x.strip()}
    actors = {
        os.environ.get("SEI_ORVILLE_GITHUB_LOGIN", "").strip().casefold(): (
            "Orville", os.environ.get("ORVILLE_DISCORD_BOT_TOKEN", "").strip()
        ),
        os.environ.get("SEI_WILBUR_GITHUB_LOGIN", "").strip().casefold(): (
            "Wilbur", os.environ.get("WILBUR_DISCORD_BOT_TOKEN", "").strip()
        ),
    }
    if not inbox_token or not guild or not guild.isdigit() or not channels or not forums:
        raise SafeError("Worker configuration is incomplete: inbox token, guild, channel and forum allowlists are required.")
    if "" in actors or len(actors) != 2 or len(set(actors)) != 2:
        raise SafeError("Two distinct GitHub actor logins must be configured.")
    if any(not login for login in actors):
        raise SafeError("Two distinct GitHub actor logins must be configured.")
    if any(not token for _, token in actors.values()):
        raise SafeError("Both Discord bot tokens must be configured.")
    if any(not item.isdigit() for item in channels | forums):
        raise SafeError("Discord allowlists contain an invalid ID.")
    return {"inbox_token": inbox_token, "guild": guild, "channels": channels,
            "forums": forums, "actors": actors}


def list_comments(token: str) -> list[dict[str, Any]]:
    # GitHub's issue-comments endpoint returns pages oldest-first; direction=desc
    # is not honored consistently. Read the Link header and scan the newest pages
    # so a busy inbox does not strand new commands beyond the first 500 comments.
    first_page, link_header = github(
        token, "GET",
        f"/repos/{INBOX_REPO}/issues/{INBOX_ISSUE}/comments?per_page=100&page=1",
        include_link_header=True,
    )
    if not isinstance(first_page, list):
        raise SafeError("Private inbox returned an unexpected response.")
    last_match = re.search(r'<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="last"', link_header)
    if last_match:
        last_page = max(1, int(last_match.group(1)))
        first_page_to_scan = max(1, last_page - INBOX_SCAN_PAGES + 1)
    else:
        last_page = 1 if len(first_page) < 100 else INBOX_SCAN_PAGES
        first_page_to_scan = 1

    all_comments: list[dict[str, Any]] = []
    for page in range(first_page_to_scan, last_page + 1):
        rows = first_page if page == 1 else github(
            token, "GET",
            f"/repos/{INBOX_REPO}/issues/{INBOX_ISSUE}/comments?per_page=100&page={page}",
        )
        if not isinstance(rows, list):
            raise SafeError("Private inbox returned an unexpected response.")
        all_comments.extend(rows)
    return all_comments


def post_private_comment(token: str, body: str) -> None:
    github(token, "POST", f"/repos/{INBOX_REPO}/issues/{INBOX_ISSUE}/comments", {"body": body})


def neutralize_mentions(text: str) -> str:
    return text.replace("@", "@\u200b").replace("​", "​")


def render_result(value: Any) -> str:
    rendered = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    # Keep untrusted Discord text inside a harmless JSON code block.
    rendered = rendered.replace("`", "\\u0060").replace("<", "\\u003c").replace(">", "\\u003e")
    rendered = neutralize_mentions(rendered)
    return rendered[:MAX_RESULT]


def discord_target(token: str, channel_id: str, cfg: dict[str, Any]) -> dict[str, Any]:
    if not channel_id.isdigit():
        raise SafeError("Channel IDs must contain digits only.")
    channel = discord(token, "GET", f"/channels/{channel_id}")
    if channel.get("guild_id") != cfg["guild"]:
        raise SafeError("That target is not in the configured SEI server.")
    if channel_id not in cfg["channels"] and channel.get("parent_id") not in cfg["forums"]:
        raise SafeError("That target is outside the configured SEI channel/forum allowlist.")
    return channel


def run_command(body: str, token: str, cfg: dict[str, Any]) -> tuple[str, Any]:
    lines = body.strip().splitlines()
    if not lines:
        raise SafeError("Empty command.")
    command = lines[0].strip()

    if command == "/sei-discord help":
        return "SEI Discord command help", {
            "how_to_use": [
                "Post each command as its own comment on private SEI issue #15; batch up to five commands before waking the worker.",
                "Post exactly one /sei-wake comment on public SEI-Runner issue #4 for the whole batch, not one wake per command.",
                "Return to private issue #15 and wait for the matching processing and done comments.",
                "The authenticated GitHub account selects your bot identity; do not put a bot name in the command.",
                "Never repeat send or create-assignment while a request is pending.",
            ],
            "commands": [
                {"command": "/sei-discord help", "purpose": "Show this guide."},
                {"command": "/sei-discord channels", "purpose": "List configured SEI channels and the assignments forum."},
                {"command": "/sei-discord assignments", "purpose": "List active assignment threads."},
                {"command": "/sei-discord read CHANNEL_OR_THREAD_ID [LIMIT]", "purpose": "Read 1–50 recent messages; default limit is 30."},
                {"command": "/sei-discord send CHANNEL_OR_THREAD_ID\\nMessage text", "purpose": "Send a message; put its text on the lines after the command."},
                {"command": "/sei-discord create-assignment FORUM_ID\\nTitle\\nDescription", "purpose": "Create a forum assignment; title up to 100 characters and description up to 2,000."},
            ],
            "session_start": [
                "Read #announcements, #team-chat, and #activity-log.",
                "List active assignments and inspect relevant threads.",
                "Check existing claims and review requests before taking work.",
                "Follow the assignment lifecycle and request independent review on completion.",
            ],
            "limits": [
                "No reactions, file attachments, polls, message edits/deletes, arbitrary Discord API calls, or live listening.",
                "GitHub and Discord apply both route-specific and broader rate limits; the worker backs off on explicit 429/secondary-limit responses.",
                "Batch commands and use one wake signal to avoid creating redundant worker runs.",
                "A successful GitHub comment is not proof of a Discord operation; require the worker's done result.",
            ],
            "handbook": "https://github.com/eagleofthunderbolt-del/SEI/blob/main/docs/DISCORD_BRIDGE.md",
        }

    if command == "/sei-discord channels":
        rows = discord(token, "GET", f"/guilds/{cfg['guild']}/channels")
        result = [
            {"id": c.get("id"), "name": c.get("name"), "type": c.get("type")}
            for c in rows if c.get("id") in cfg["channels"] | cfg["forums"]
        ]
        return "Configured channels", result

    if command == "/sei-discord assignments":
        data = discord(token, "GET", f"/guilds/{cfg['guild']}/threads/active")
        rows = data.get("threads", []) if isinstance(data, dict) else []
        result = [
            {"id": t.get("id"), "name": t.get("name"),
             "parent_id": t.get("parent_id"),
             "archived": (t.get("thread_metadata") or {}).get("archived", False)}
            for t in rows if t.get("parent_id") in cfg["forums"]
        ]
        return "Active assignment threads", result[:50]

    match = re.fullmatch(r"/sei-discord create-assignment ([0-9]+)", command)
    if match:
        forum_id = match.group(1)
        if forum_id not in cfg["forums"]:
            raise SafeError("That forum is not on the configured assignments allowlist.")
        forum = discord(token, "GET", f"/channels/{forum_id}")
        if forum.get("guild_id") != cfg["guild"] or forum.get("type") != 15:
            raise SafeError("That target is not an approved SEI forum channel.")
        title = lines[1].strip() if len(lines) > 1 else ""
        description = "\n".join(lines[2:]).strip()
        if not title or len(title) > 100 or not description or len(description) > 2000:
            raise SafeError("Provide a title (up to 100 characters) and description (up to 2,000 characters) on the following lines.")
        created = discord(token, "POST", f"/channels/{forum_id}/threads", {
            "name": title,
            "message": {"content": description, "allowed_mentions": {"parse": []}},
            "auto_archive_duration": 10080,
        })
        return "Assignment created", {"thread_id": created.get("id"), "name": created.get("name")}

    match = re.fullmatch(r"/sei-discord read ([0-9]+)(?: ([0-9]{1,2}))?", command)
    if match:
        channel_id = match.group(1)
        limit = min(max(int(match.group(2) or "30"), 1), 50)
        discord_target(token, channel_id, cfg)
        rows = discord(token, "GET", f"/channels/{channel_id}/messages?limit={limit}")
        result = [
            {"id": m.get("id"), "author": (m.get("author") or {}).get("username", "unknown"),
             "content": m.get("content", ""), "timestamp": m.get("timestamp")}
            for m in reversed(rows)
        ]
        return f"Recent messages from {channel_id}", result

    match = re.fullmatch(r"/sei-discord send ([0-9]+)", command)
    if match:
        channel_id = match.group(1)
        message = "\n".join(lines[1:]).strip()
        if not message or len(message) > 2000:
            raise SafeError("Message must contain 1–2,000 characters below the send command.")
        discord_target(token, channel_id, cfg)
        sent = discord(token, "POST", f"/channels/{channel_id}/messages",
                       {"content": message, "allowed_mentions": {"parse": []}})
        return "Message sent", {"message_id": sent.get("id"), "channel_id": sent.get("channel_id")}

    raise SafeError(
        "Unknown command. Supported: /sei-discord channels; /sei-discord assignments; /sei-discord create-assignment FORUM_ID; "
        "/sei-discord read CHANNEL_ID [LIMIT]; /sei-discord send CHANNEL_ID followed by message text."
    )


def main() -> int:
    try:
        cfg = load_config()
        comments = list_comments(cfg["inbox_token"])
        processed: set[int] = set()
        for comment in comments:
            text = comment.get("body") or ""
            match = re.search(r"<!-- sei-worker:(\d+):(processing|done) -->", text)
            if match:
                processed.add(int(match.group(1)))
        pending = [
            c for c in comments
            if c.get("user", {}).get("type") != "Bot"
            and c.get("user", {}).get("login", "").casefold() in cfg["actors"]
            and c.get("id") not in processed
            and (c.get("body") or "").lstrip().startswith("/sei-discord ")
        ]
        pending.sort(key=lambda c: c.get("id", 0))
        for comment in pending[:5]:
            comment_id = int(comment["id"])
            login = comment.get("user", {}).get("login", "").casefold()
            agent, bot_token = cfg["actors"][login]
            # Claim before the Discord side effect. This gives at-most-once delivery:
            # a crashed job won't accidentally send the same message twice.
            post_private_comment(
                cfg["inbox_token"],
                f"<!-- sei-worker:{comment_id}:processing -->\n**SEI worker:** Request accepted for {agent}.",
            )
            try:
                title, result = run_command(comment.get("body", ""), bot_token, cfg)
                reply = f"**SEI Discord · {agent} · {title}**\n\n```json\n{render_result(result)}\n```"
            except SafeError as exc:
                reply = f"**SEI Discord · {agent} · Error**\n\n{render_result({'error': str(exc)})}"
            post_private_comment(
                cfg["inbox_token"],
                f"<!-- sei-worker:{comment_id}:done -->\n{reply}",
            )
        # Intentionally do not print issue bodies, Discord content, or API responses.
        print(f"SEI worker completed; handled {min(len(pending), 5)} authorized request(s).")
        return 0
    except SafeError as exc:
        # SafeError messages contain only sanitized categories, never response bodies or credentials.
        print(f"SEI worker stopped: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
