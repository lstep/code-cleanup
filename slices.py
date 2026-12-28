#!/usr/bin/env python3
"""Picks what a cleanup run reads, and remembers what was read. See SKILL.md.

  python3 slices.py pick [code|docs|architecture|docs-structure]    prints JSON, changes nothing
  python3 slices.py record <commit> [--note "<text>"]... <key>...   updates the ledger
  python3 slices.py links                                           prints the broken links of the docs, except those
                                                                    in the files of active pull requests
  python3 slices.py setup                                           creates the label and the ledger
  python3 slices.py pull-request --title "<t>" --body-file <f> [--base <b>] [--head <h>]
  python3 slices.py proposal --title "<t>" --body-file <f>
  python3 slices.py empty-ledger                                    prints an empty ledger

It reads the files of the current checkout.
"""
from __future__ import annotations

import importlib.util
import json
import os
import posixpath
import random
import re
import subprocess
import sys
import urllib.parse
from datetime import date, datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace

if sys.version_info < (3, 11):
    raise SystemExit(f"Python 3.11 or newer is required (found {sys.version.split()[0]})")

import tomllib

CONFIG_FILE = "code-cleanup.config.toml"
SKILL_DIR = Path(__file__).resolve().parent

DEFAULTS = {
    "tracker": {
        "type": "local",
        "label": "code-cleanup",
        "ledgerTitle": "Code cleanup ledger",
        "stateDir": ".code-cleanup",
        "host": None,
        "repo": None,
        "team": [],
    },
    "limits": {
        "openPullRequests": 3,
        "openIssues": 2,
        "busyDays": 14,
        "wideEveryDays": 28,
        "maxNotes": 50,
    },
    "schedule": {"docsWeekday": 5, "wideModes": ["architecture", "docs-structure"]},
    "docs": {"root": "docs", "rootLinkPrefixes": [], "ignore": [], "sources": [], "sections": [], "readers": []},
    "modes": {},
    "install": None,
    "checks": [],
    "protectedPaths": [],
    "screenshots": None,
    "branchPrefix": "cleanup/",
    "baseBranch": None,
    "keep": [],
}

TRACKER_METHODS = [
    "setup",
    "read_memory",
    "summarize",
    "files_of",
    "active_files",
    "record",
    "create_pull_request",
    "create_proposal",
]


def _to_regex(pattern) -> re.Pattern:
    return pattern if isinstance(pattern, re.Pattern) else re.compile(pattern)


def matches_mode(kind: dict, file: str) -> bool:
    include = [_to_regex(pattern) for pattern in kind.get("include", [])]
    exclude = [_to_regex(pattern) for pattern in kind.get("exclude", [])]
    return any(pattern.search(file) for pattern in include) and not any(
        pattern.search(file) for pattern in exclude
    )


def size_mode(kind: dict, text: str) -> int:
    size = kind.get("size", "lines")
    if callable(size):
        return size(text)
    if size == "words":
        return len(re.split(r"\s+", text))
    return len(text.split("\n"))


def split_into_units(files: list[dict], cap: int) -> list[dict]:
    """One unit per directory, or several (`dir`, `dir#2`…) when it is larger than `cap`."""
    by_directory: dict[str, list[dict]] = {}
    for file in files:
        directory = posixpath.dirname(file["path"])
        by_directory.setdefault(directory, []).append(file)
    units = []
    for directory, members in sorted(by_directory.items()):
        unit = None
        count = 0
        for file in sorted(members, key=lambda member: member["path"]):
            if unit is None or unit["size"] + file["size"] > cap:
                count += 1
                key = directory if count == 1 else f"{directory}#{count}"
                unit = {"key": key, "directory": directory, "size": 0, "files": []}
                units.append(unit)
            unit["files"].append(file)
            unit["size"] += file["size"]
    return units


def _last_scan(ledger: dict, key: str) -> dict:
    date_part, _, commit = ledger.get("scanned", {}).get(key, "").partition(" ")
    return {"date": date_part, "commit": commit}


def _shared_depth(a: str, b: str) -> int:
    left, right = a.split("/"), b.split("/")
    for index, (left_part, right_part) in enumerate(zip(left, right)):
        if left_part != right_part:
            return index
    return len(left)


def pick_slice(
    *,
    units: list[dict],
    ledger: dict,
    cap: int,
    busy: set[str],
    changed_since,
    rescan_unchanged: bool,
    random_fn=random.random,
) -> dict | None:
    """The unit read longest ago, completed with its neighbours up to `cap`.

    Files of active pull requests are left out, and a unit mostly made of them waits for another run.
    """

    def is_due(unit: dict) -> bool:
        scan = _last_scan(ledger, unit["key"])
        if not scan["commit"] or rescan_unchanged:
            return True
        changed = changed_since(scan["commit"])
        return changed is None or any(file["path"] in changed for file in unit["files"])

    candidates = []
    for unit in units:
        files = [file for file in unit["files"] if file["path"] not in busy]
        free_size = sum(file["size"] for file in files)
        if free_size * 2 >= unit["size"] and is_due(unit):
            candidates.append(
                {
                    **unit,
                    "date": _last_scan(ledger, unit["key"])["date"],
                    "order": random_fn(),
                    "files": files,
                    "busyFiles": [file for file in unit["files"] if file["path"] in busy],
                    "freeSize": free_size,
                }
            )
    candidates.sort(key=lambda unit: (unit["date"], unit["order"]))
    if not candidates:
        return None
    first, *others = candidates
    slice_ = [first]
    size = first["freeSize"]
    neighbours = [unit for unit in others if unit["date"] <= first["date"]]
    neighbours.sort(key=lambda unit: -_shared_depth(unit["directory"], first["directory"]))
    for unit in neighbours:
        if size + unit["freeSize"] <= cap:
            slice_.append(unit)
            size += unit["freeSize"]
    return {
        "keys": [unit["key"] for unit in slice_],
        "size": size,
        "files": [file["path"] for unit in slice_ for file in unit["files"]],
        "busyFiles": [file["path"] for unit in slice_ for file in unit["busyFiles"]],
    }


def _days_between(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def choose_mode(ledger: dict, today: str, open_issues: int, schedule: dict | None = None) -> str:
    """A wide run once a month, alternating between code and docs.

    Otherwise docs on the configured weekday and code on other days.
    """
    schedule = schedule or {}
    wide_modes = schedule.get("wideModes", DEFAULTS["schedule"]["wideModes"])
    docs_weekday = schedule.get("docsWeekday", DEFAULTS["schedule"]["docsWeekday"])
    wide_every_days = schedule.get("wideEveryDays", DEFAULTS["limits"]["wideEveryDays"])
    max_open_issues = schedule.get("maxOpenIssues", DEFAULTS["limits"]["openIssues"])
    wide = [{"mode": mode, "date": _last_scan(ledger, mode)["date"]} for mode in wide_modes]
    latest = max([ledger.get("started", today), *(entry["date"] for entry in wide)])
    if wide and _days_between(latest, today) >= wide_every_days and open_issues < max_open_issues:
        return min(wide, key=lambda entry: entry["date"])["mode"]
    weekday = (date.fromisoformat(today).weekday() + 1) % 7
    return "docs" if weekday == docs_weekday else "code"


def parse_ledger(body: str) -> dict:
    match = re.search(r"```json\r?\n(.*?)\r?\n```", body, re.S)
    if not match:
        raise ValueError("The ledger has no JSON block. Restore it from the ledger's edit history.")
    return {"scanned": {}, "notes": [], **json.loads(match.group(1))}


def format_ledger(ledger: dict) -> str:
    return "\n".join(
        [
            "Memory of the `code-cleanup` skill: when each directory was last read, and at which commit.",
            "The skill rewrites this text on every run. To make it read a directory again, delete its line.",
            "",
            "```json",
            json.dumps(ledger, indent=1, ensure_ascii=False),
            "```",
            "",
        ]
    )


def record_scan(
    ledger: dict,
    *,
    commit: str,
    keys: list[str],
    notes: list[str],
    today: str,
    max_notes: int = DEFAULTS["limits"]["maxNotes"],
) -> dict:
    scanned = dict(ledger.get("scanned", {}))
    for key in keys:
        scanned[key] = f"{today} {commit}"
    return {
        **ledger,
        "started": ledger.get("started", today),
        "scanned": dict(sorted(scanned.items())),
        "notes": [*ledger.get("notes", []), *[f"{today} {text}" for text in notes]][-max_notes:],
    }


def from_team(comments: list[dict]) -> list[str]:
    """Only repository collaborators may tell the skill what to do."""
    return [
        comment["body"]
        for comment in comments
        if comment.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"} and comment.get("body")
    ]


def from_forgejo_team(comments: list[dict], team: set[str]) -> list[str]:
    """Only the configured team or repository collaborators may tell the skill what to do."""
    logins = {login.lower() for login in team}
    return [
        comment["body"]
        for comment in comments
        if ((comment.get("user") or {}).get("login") or "").lower() in logins and comment.get("body")
    ]


def broken_links(page: str, text: str, exists, docs: dict | None = None) -> list[str]:
    """The links of a page, images included, that lead nowhere.

    Relative links, and site-root links whose prefix the config lists.
    """
    docs = docs or {}
    root = docs.get("root", DEFAULTS["docs"]["root"])
    prefixes = [_to_regex(pattern) for pattern in docs.get("rootLinkPrefixes", [])]
    without_code = re.sub(r"```[\s\S]*?```|`[^`\n]*`", "", text)
    links = re.findall(r"\]\((/[^)\s#]+|(?![a-z]+:|[/#<])[^)\s#]+)", without_code, re.I)
    broken = []
    for link in links:
        if link.startswith("/") and not any(pattern.search(link) for pattern in prefixes):
            continue
        decoded = urllib.parse.unquote(link)
        if link.startswith("/"):
            target = posixpath.normpath(posixpath.join(root, decoded.lstrip("/")))
        else:
            target = posixpath.normpath(posixpath.join(posixpath.dirname(page), decoded))
        if not any(exists(target + extension) for extension in ("", ".md", ".mdx")):
            broken.append(link)
    return broken


def run(command: str, args: list[str], input_text: str | None = None) -> str:
    result = subprocess.run(
        [command, *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _parse_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def detect_repo() -> str:
    try:
        name = run("gh", ["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
        if name:
            return name
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    try:
        url = run("git", ["remote", "get-url", "origin"])
        match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url.strip())
        if match:
            return match.group(1)
    except subprocess.CalledProcessError:
        pass
    raise RuntimeError(f"Cannot detect the GitHub repository. Set tracker.repo in {CONFIG_FILE}.")


def github_tracker(config: dict):
    """GitHub tracker, through the REST API of the `gh` CLI."""
    label = config["tracker"]["label"]
    ledger_title = config["tracker"]["ledgerTitle"]
    state = {"repo": config["tracker"].get("repo")}

    def get_repo() -> str:
        if not state["repo"]:
            state["repo"] = detect_repo()
        return state["repo"]

    def api(endpoint: str, args: list[str] | None = None, input_text: str | None = None) -> str:
        return run("gh", ["api", f"repos/{get_repo()}/{endpoint}", *(args or [])], input_text)

    def api_list(endpoint: str) -> list[dict]:
        items = []
        page = 1
        while True:
            separator = "&" if "?" in endpoint else "?"
            batch = json.loads(api(f"{endpoint}{separator}per_page=100&page={page}"))
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def map_item(item: dict) -> dict:
        result = {
            "number": item["number"],
            "title": item["title"],
            "url": item["html_url"],
            "body": item.get("body"),
            "state": "merged" if (item.get("pull_request") or {}).get("merged_at") else item.get("state"),
            "pullRequest": bool(item.get("pull_request")),
        }
        if not item.get("pull_request") and item.get("state_reason"):
            result["reason"] = item["state_reason"]
        return result

    def files_of(item: dict) -> list[str]:
        return [file["filename"] for file in api_list(f"pulls/{item['number']}/files")]

    def read_memory() -> dict:
        all_items = api_list(f"issues?labels={urllib.parse.quote(label, safe='')}&state=all")
        issues = [item for item in all_items if not item.get("pull_request")]
        ledger_issue = next((issue for issue in issues if issue.get("title") == ledger_title), None)
        return {
            "ledgerIssue": ledger_issue,
            "proposals": [map_item(issue) for issue in issues if issue is not ledger_issue],
            "pullRequests": [map_item(item) for item in all_items if item.get("pull_request")],
        }

    def setup(*, today: str) -> str:
        label_created = False
        try:
            api(f"labels/{urllib.parse.quote(label, safe='')}")
        except subprocess.CalledProcessError:
            api(
                "labels",
                ["--input", "-"],
                json.dumps({"name": label, "description": "Opened by the code-cleanup skill", "color": "c5def5"}),
            )
            label_created = True
        memory = read_memory()
        ledger_issue = memory["ledgerIssue"]
        ledger_created = False
        if not ledger_issue:
            response = json.loads(
                api(
                    "issues",
                    ["--input", "-"],
                    json.dumps(
                        {
                            "title": ledger_title,
                            "body": format_ledger({"started": today, "scanned": {}, "notes": []}),
                            "labels": [label],
                        }
                    ),
                )
            )
            ledger_issue = {"html_url": response.get("html_url")}
            ledger_created = True
        return (
            f"Label {label}: {'created' if label_created else 'present'}. "
            f"Ledger: {'created' if ledger_created else 'present'} at "
            f"{ledger_issue.get('html_url') or ledger_issue.get('url')}"
        )

    def summarize(item: dict) -> dict:
        discussion = [f"issues/{item['number']}/comments"]
        if item.get("pullRequest"):
            discussion.extend([f"pulls/{item['number']}/comments", f"pulls/{item['number']}/reviews"])
        comments = []
        for endpoint in discussion:
            comments.extend(api_list(endpoint))
        result = {key: value for key, value in item.items() if key != "pullRequest"}
        result["teamComments"] = from_team(comments)
        return result

    def active_files(*, today: str, busy_days: int) -> set[str]:
        since = datetime.combine(date.fromisoformat(today), time.min, tzinfo=timezone.utc).timestamp()
        since -= busy_days * 86_400
        pull_requests = api_list("pulls?state=open")
        active = [
            pull_request
            for pull_request in pull_requests
            if _parse_time(pull_request["updated_at"]) >= since
            and pull_request.get("user", {}).get("type") != "Bot"
        ]
        files: set[str] = set()
        for pull_request in active:
            files.update(files_of({"number": pull_request["number"]}))
        return files

    def record(*, commit: str, keys: list[str], notes: list[str], today: str) -> str:
        memory = read_memory()
        ledger_issue = memory["ledgerIssue"]
        if not ledger_issue:
            raise RuntimeError(f'No "{ledger_title}" issue: run "setup" first')
        body = format_ledger(
            record_scan(
                parse_ledger(ledger_issue["body"]),
                commit=commit,
                keys=keys,
                notes=notes,
                today=today,
                max_notes=config["limits"]["maxNotes"],
            )
        )
        response = json.loads(
            api(f"issues/{ledger_issue['number']}", ["-X", "PATCH", "--input", "-"], json.dumps({"body": body}))
        )
        return f"Recorded in {response.get('html_url') or ledger_issue.get('html_url') or ledger_issue.get('url')}"

    def create_pull_request(*, title: str, body: str, base: str, head: str) -> str:
        response = json.loads(
            api("pulls", ["--input", "-"], json.dumps({"title": title, "body": body, "base": base, "head": head}))
        )
        api(f"issues/{response['number']}/labels", ["--input", "-"], json.dumps({"labels": [label]}))
        return response["html_url"]

    def create_proposal(*, title: str, body: str) -> str:
        response = json.loads(
            api("issues", ["--input", "-"], json.dumps({"title": title, "body": body, "labels": [label]}))
        )
        return response["html_url"]

    return SimpleNamespace(
        setup=setup,
        read_memory=read_memory,
        summarize=summarize,
        files_of=files_of,
        active_files=active_files,
        record=record,
        create_pull_request=create_pull_request,
        create_proposal=create_proposal,
    )


def parse_remote(url: str) -> tuple[str, str]:
    url = url.strip()
    if url.startswith("git@") or "://" not in url:
        match = re.match(r"(?:[^@]+@)?([^:/]+)[:/](.+?)(?:\.git)?$", url)
        if not match:
            raise RuntimeError(f"Cannot parse repository remote: {url}")
        return match.group(1), match.group(2)
    parsed = urllib.parse.urlparse(url)
    if not parsed.hostname:
        raise RuntimeError(f"Cannot parse repository remote: {url}")
    return parsed.hostname, re.sub(r"\.git$", "", parsed.path.lstrip("/"))


def forgejo_tracker(config: dict):
    """Forgejo tracker, through the REST API of the `fgj` CLI."""
    label = config["tracker"]["label"]
    ledger_title = config["tracker"]["ledgerTitle"]
    state = {
        "host": config["tracker"].get("host"),
        "repo": config["tracker"].get("repo"),
        "label_id": None,
        "team": None,
        "issue_comments": None,
    }

    def get_host_repo() -> tuple[str, str]:
        if not state["host"] or not state["repo"]:
            url = run("git", ["remote", "get-url", "origin"])
            host, repo = parse_remote(url)
            state["host"] = state["host"] or host
            state["repo"] = state["repo"] or repo
        return state["host"], state["repo"]

    def api(endpoint: str, args: list[str] | None = None, input_text: str | None = None) -> str:
        host, repo = get_host_repo()
        return run("fgj", ["--hostname", host, "api", f"repos/{repo}/{endpoint}", *(args or [])], input_text)

    def api_json(endpoint: str, args: list[str] | None = None, input_text: str | None = None):
        return json.loads(api(endpoint, args, input_text))

    def api_list(endpoint: str, limit: int = 50) -> list[dict]:
        items = []
        page = 1
        while True:
            separator = "&" if "?" in endpoint else "?"
            batch = api_json(f"{endpoint}{separator}limit={limit}&page={page}")
            items.extend(batch)
            if len(batch) < limit:
                return items
            page += 1

    def has_label(item: dict) -> bool:
        return any(label_item.get("name") == label for label_item in (item.get("labels") or []))

    def map_item(item: dict) -> dict:
        pull = item.get("pull_request") or {}
        return {
            "number": item["number"],
            "title": item["title"],
            "url": item["html_url"],
            "body": item.get("body"),
            "state": "merged" if pull.get("merged") else item.get("state"),
            "pullRequest": bool(pull),
        }

    def files_of(item: dict) -> list[str]:
        return [file["filename"] for file in api_list(f"pulls/{item['number']}/files")]

    def read_memory() -> dict:
        issues_raw = api_list(f"issues?state=all&type=issues&labels={urllib.parse.quote(label, safe='')}")
        issues = [item for item in issues_raw if has_label(item) and not item.get("pull_request")]
        ledger_issue = next((issue for issue in issues if issue.get("title") == ledger_title), None)
        pulls_raw = api_list(f"issues?state=all&type=pulls&labels={urllib.parse.quote(label, safe='')}")
        pulls = [item for item in pulls_raw if has_label(item) and item.get("pull_request")]
        return {
            "ledgerIssue": ledger_issue,
            "proposals": [map_item(issue) for issue in issues if issue is not ledger_issue],
            "pullRequests": [map_item(item) for item in pulls],
        }

    def label_id():
        if state["label_id"] is not None:
            return state["label_id"]
        for item in api_list("labels"):
            if item.get("name") == label:
                state["label_id"] = item["id"]
                return state["label_id"]
        raise RuntimeError(f'Label "{label}" not found: run "setup" first')

    def team_logins() -> set[str]:
        if state["team"] is not None:
            return state["team"]
        configured = config["tracker"].get("team") or []
        if configured:
            state["team"] = {login.lower() for login in configured}
            return state["team"]
        _, repo = get_host_repo()
        logins = {repo.split("/", 1)[0].lower()}
        try:
            for user in api_list("collaborators"):
                login = user.get("login")
                if login:
                    logins.add(login.lower())
        except subprocess.CalledProcessError:
            pass
        state["team"] = logins
        return logins

    def collect_team_comments(
        comments: list[dict], team: set[str], seen: set, kind: str = "comment"
    ) -> list[str]:
        bodies = []
        for comment in comments:
            comment_id = comment.get("id")
            if comment_id is not None:
                key = (kind, comment_id)
                if key in seen:
                    continue
                seen.add(key)
            bodies.extend(from_forgejo_team([comment], team))
        return bodies

    def all_issue_comments() -> list[dict]:
        if state["issue_comments"] is None:
            try:
                state["issue_comments"] = api_list("issues/comments")
            except subprocess.CalledProcessError:
                state["issue_comments"] = []
        return state["issue_comments"]

    def setup(*, today: str) -> str:
        label_item = next((item for item in api_list("labels") if item.get("name") == label), None)
        label_created = False
        if label_item is None:
            label_item = api_json(
                "labels",
                ["--input", "-"],
                json.dumps({"name": label, "description": "Opened by the code-cleanup skill", "color": "c5def5"}),
            )
            label_created = True
        state["label_id"] = label_item.get("id")
        memory = read_memory()
        ledger_issue = memory["ledgerIssue"]
        ledger_created = False
        if not ledger_issue:
            response = api_json(
                "issues",
                ["--input", "-"],
                json.dumps(
                    {
                        "title": ledger_title,
                        "body": format_ledger({"started": today, "scanned": {}, "notes": []}),
                        "labels": [state["label_id"]],
                    }
                ),
            )
            ledger_issue = {"html_url": response.get("html_url")}
            ledger_created = True
        return (
            f"Label {label}: {'created' if label_created else 'present'}. "
            f"Ledger: {'created' if ledger_created else 'present'} at "
            f"{ledger_issue.get('html_url') or ledger_issue.get('url')}"
        )

    def summarize(item: dict) -> dict:
        team = team_logins()
        seen: set = set()
        bodies: list[str] = []
        if item.get("pullRequest"):
            for review in api_list(f"pulls/{item['number']}/reviews"):
                bodies.extend(collect_team_comments([review], team, seen, "review"))
                review_id = review.get("id")
                if review_id is not None:
                    try:
                        review_comments = api_json(f"pulls/{item['number']}/reviews/{review_id}/comments")
                    except subprocess.CalledProcessError:
                        review_comments = []
                    bodies.extend(collect_team_comments(review_comments, team, seen, "review_comment"))
            pr_comments = [
                comment
                for comment in all_issue_comments()
                if str(comment.get("pull_request_url", "")).rstrip("/").endswith(f"/pulls/{item['number']}")
            ]
            bodies.extend(collect_team_comments(pr_comments, team, seen, "issue_comment"))
        else:
            bodies.extend(
                collect_team_comments(api_json(f"issues/{item['number']}/comments"), team, seen, "issue_comment")
            )
        result = {key: value for key, value in item.items() if key != "pullRequest"}
        result["teamComments"] = bodies
        return result

    def active_files(*, today: str, busy_days: int) -> set[str]:
        since = datetime.combine(date.fromisoformat(today), time.min, tzinfo=timezone.utc).timestamp()
        since -= busy_days * 86_400
        active = [pr for pr in api_list("pulls?state=open") if _parse_time(pr["updated_at"]) >= since]
        files: set[str] = set()
        for pull_request in active:
            files.update(files_of({"number": pull_request["number"]}))
        return files

    def record(*, commit: str, keys: list[str], notes: list[str], today: str) -> str:
        memory = read_memory()
        ledger_issue = memory["ledgerIssue"]
        if not ledger_issue:
            raise RuntimeError(f'No "{ledger_title}" issue: run "setup" first')
        body = format_ledger(
            record_scan(
                parse_ledger(ledger_issue["body"]),
                commit=commit,
                keys=keys,
                notes=notes,
                today=today,
                max_notes=config["limits"]["maxNotes"],
            )
        )
        response = api_json(
            f"issues/{ledger_issue['number']}", ["-X", "PATCH", "--input", "-"], json.dumps({"body": body})
        )
        return f"Recorded in {response.get('html_url') or ledger_issue.get('html_url') or ledger_issue.get('url')}"

    def create_pull_request(*, title: str, body: str, base: str, head: str) -> str:
        response = api_json(
            "pulls",
            ["--input", "-"],
            json.dumps({"title": title, "body": body, "base": base, "head": head, "labels": [label_id()]}),
        )
        return response["html_url"]

    def create_proposal(*, title: str, body: str) -> str:
        response = api_json(
            "issues",
            ["--input", "-"],
            json.dumps({"title": title, "body": body, "labels": [label_id()]}),
        )
        return response["html_url"]

    return SimpleNamespace(
        setup=setup,
        read_memory=read_memory,
        summarize=summarize,
        files_of=files_of,
        active_files=active_files,
        record=record,
        create_pull_request=create_pull_request,
        create_proposal=create_proposal,
    )


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]
    return slug or "item"


def local_tracker(config: dict, repo_root: str):
    """Local tracker: plain files under `tracker.stateDir`; no network and no forge CLI."""
    directory = Path(repo_root) / config["tracker"].get("stateDir", DEFAULTS["tracker"]["stateDir"])
    ledger_file = directory / "ledger.md"
    proposals_dir = directory / "proposals"
    pull_requests_dir = directory / "pull-requests"

    def ensure() -> None:
        directory.mkdir(parents=True, exist_ok=True)
        proposals_dir.mkdir(parents=True, exist_ok=True)
        pull_requests_dir.mkdir(parents=True, exist_ok=True)

    def read_items(folder: Path) -> list[dict]:
        if not folder.exists():
            return []
        items = []
        files = sorted(file for file in folder.iterdir() if file.name.endswith(".md"))
        for index, file in enumerate(files, start=1):
            text = file.read_text(encoding="utf-8")
            lines = text.split("\n")
            first = lines[0] if lines else ""
            items.append(
                {
                    "number": index,
                    "title": re.sub(r"^#\s*", "", first).strip() or file.name,
                    "url": str(file),
                    "body": "\n".join(lines[1:]).strip(),
                    "state": "open",
                    "pullRequest": folder == pull_requests_dir,
                }
            )
        return items

    def write_item(folder: Path, item: dict) -> Path:
        ensure()
        base = folder / f"{datetime.now(timezone.utc).date().isoformat()}-{_slugify(item['title'])}"
        file = base.with_suffix(".md")
        number = 2
        while file.exists():
            file = folder / f"{base.name}-{number}.md"
            number += 1
        file.write_text(f"# {item['title']}\n\n{item['body']}\n", encoding="utf-8")
        return file

    def setup(*, today: str) -> str:
        ensure()
        if not ledger_file.exists():
            ledger_file.write_text(
                format_ledger({"started": today, "scanned": {}, "notes": []}),
                encoding="utf-8",
            )
        return f"Ledger ready at {ledger_file}"

    def read_memory() -> dict:
        ledger_issue = (
            {
                "number": 0,
                "title": config["tracker"]["ledgerTitle"],
                "url": str(ledger_file),
                "body": ledger_file.read_text(encoding="utf-8"),
            }
            if ledger_file.exists()
            else None
        )
        return {
            "ledgerIssue": ledger_issue,
            "proposals": read_items(proposals_dir),
            "pullRequests": read_items(pull_requests_dir),
        }

    def summarize(item: dict) -> dict:
        result = {key: value for key, value in item.items() if key != "pullRequest"}
        result["teamComments"] = []
        return result

    def files_of(item: dict) -> list[str]:
        return []

    def active_files(*, today: str, busy_days: int) -> set[str]:
        return set()

    def record(*, commit: str, keys: list[str], notes: list[str], today: str) -> str:
        if not ledger_file.exists():
            raise RuntimeError(f'No ledger at {ledger_file}: run "setup" first')
        body = format_ledger(
            record_scan(
                parse_ledger(ledger_file.read_text(encoding="utf-8")),
                commit=commit,
                keys=keys,
                notes=notes,
                today=today,
                max_notes=config["limits"]["maxNotes"],
            )
        )
        ledger_file.write_text(body, encoding="utf-8")
        return f"Recorded in {ledger_file}"

    def create_pull_request(*, title: str, body: str, base: str, head: str) -> str:
        file = write_item(pull_requests_dir, {"title": title, "body": f"base: {base}\nhead: {head}\n\n{body}"})
        return f"Draft pull request written to {file}"

    def create_proposal(*, title: str, body: str) -> str:
        file = write_item(proposals_dir, {"title": title, "body": body})
        return f"Draft proposal written to {file}"

    return SimpleNamespace(
        setup=setup,
        read_memory=read_memory,
        summarize=summarize,
        files_of=files_of,
        active_files=active_files,
        record=record,
        create_pull_request=create_pull_request,
        create_proposal=create_proposal,
    )


def create_tracker(config: dict, repo_root: str):
    tracker_type = config["tracker"].get("type", DEFAULTS["tracker"]["type"])
    if tracker_type == "github":
        return github_tracker(config)
    if tracker_type == "forgejo":
        return forgejo_tracker(config)
    if tracker_type == "local":
        return local_tracker(config, repo_root)
    adapter_path = (Path(repo_root) / tracker_type).resolve()
    spec = importlib.util.spec_from_file_location("code_cleanup_tracker", adapter_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load tracker adapter {tracker_type}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    factory = getattr(module, "create_tracker", None)
    tracker = (
        factory({"config": config, "repo_root": repo_root, "run": run})
        if callable(factory)
        else getattr(module, "tracker", None)
    )
    for method in TRACKER_METHODS:
        if not callable(getattr(tracker, method, None)):
            raise RuntimeError(f"Tracker adapter {tracker_type} is missing {method}()")
    return tracker


def normalize_config(raw: dict) -> dict:
    return {
        "tracker": {**DEFAULTS["tracker"], **(raw.get("tracker") or {})},
        "limits": {**DEFAULTS["limits"], **(raw.get("limits") or {})},
        "schedule": {**DEFAULTS["schedule"], **(raw.get("schedule") or {})},
        "docs": {**DEFAULTS["docs"], **(raw.get("docs") or {})},
        "modes": raw.get("modes") or {},
        "install": raw.get("install", DEFAULTS["install"]),
        "checks": raw.get("checks", DEFAULTS["checks"]),
        "protectedPaths": raw.get("protectedPaths", DEFAULTS["protectedPaths"]),
        "screenshots": raw.get("screenshots", DEFAULTS["screenshots"]),
        "branchPrefix": raw.get("branchPrefix", DEFAULTS["branchPrefix"]),
        "baseBranch": raw.get("baseBranch", DEFAULTS["baseBranch"]),
        "keep": raw.get("keep", DEFAULTS["keep"]),
    }


def load_config(repo_root: str) -> dict:
    path = Path(repo_root) / CONFIG_FILE
    if not path.exists():
        raise RuntimeError(
            f"No {CONFIG_FILE} at {repo_root}. Copy {SKILL_DIR / 'config.example.toml'} there and edit it."
        )
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    return normalize_config(raw)


def read_files(kind: dict) -> list[dict]:
    files = []
    for file in run("git", ["ls-files"]).split("\n"):
        if not file or not matches_mode(kind, file):
            continue
        files.append({"path": file, "size": size_mode(kind, Path(file).read_text(encoding="utf-8"))})
    return files


def all_broken_links(ignored_pages: set[str], config: dict) -> list[str]:
    docs_kind = config["modes"].get("docs")
    if not docs_kind:
        raise RuntimeError(f"No docs mode in {CONFIG_FILE}")
    ignore = [_to_regex(pattern) for pattern in config["docs"].get("ignore", [])]
    broken = []
    for file in read_files(docs_kind):
        page = file["path"]
        if page in ignored_pages or any(pattern.search(page) for pattern in ignore):
            continue
        text = Path(page).read_text(encoding="utf-8")
        for link in broken_links(page, text, lambda candidate: Path(candidate).exists(), config["docs"]):
            broken.append(f"{page}: {link}")
    return broken


def changed_files_since():
    cache: dict[str, set[str] | None] = {}

    def changed(commit: str) -> set[str] | None:
        if commit not in cache:
            try:
                cache[commit] = set(run("git", ["diff", "--name-only", commit, "HEAD"]).split("\n"))
            except subprocess.CalledProcessError:
                cache[commit] = None
        return cache[commit]

    return changed


def pick(requested_mode: str | None, today: str, config: dict, tracker) -> dict:
    memory = tracker.read_memory()
    ledger_issue = memory.get("ledgerIssue")
    ledger = parse_ledger(ledger_issue["body"]) if ledger_issue else {"scanned": {}, "notes": []}
    proposals = memory.get("proposals", [])
    pull_requests = memory.get("pullRequests", [])
    open_proposals = sum(1 for item in proposals if item.get("state") == "open")
    mode = requested_mode or choose_mode(
        ledger,
        today,
        open_proposals,
        {
            **config["schedule"],
            "wideEveryDays": config["limits"]["wideEveryDays"],
            "maxOpenIssues": config["limits"]["openIssues"],
        },
    )
    commit = run("git", ["rev-parse", "HEAD"])[:12]
    common = {"mode": mode, "commit": commit, "notes": ledger.get("notes", [])}

    if mode in config["schedule"].get("wideModes", DEFAULTS["schedule"]["wideModes"]):
        if open_proposals >= config["limits"]["openIssues"]:
            return {**common, "stop": f"{open_proposals} proposals are already open"}
        return {
            **common,
            "keys": [mode],
            "earlierProposals": [tracker.summarize(item) for item in proposals],
        }

    kind = config["modes"].get(mode)
    if not kind:
        raise RuntimeError(f'Unknown mode "{mode}" in {CONFIG_FILE}')
    open_pull_requests = sum(1 for item in pull_requests if item.get("state") == "open")
    if open_pull_requests >= config["limits"]["openPullRequests"]:
        return {**common, "stop": f"{open_pull_requests} cleanup pull requests are waiting for a review"}

    busy = tracker.active_files(today=today, busy_days=config["limits"]["busyDays"])
    cap = kind.get("cap", 3000)
    slice_ = pick_slice(
        units=split_into_units(read_files(kind), cap),
        ledger=ledger,
        cap=cap,
        busy=busy,
        changed_since=changed_files_since(),
        rescan_unchanged=kind.get("rescanUnchanged", False),
    )
    if not slice_:
        return {**common, "stop": "nothing changed since the last scan"}
    files = set(slice_["files"])
    related = [item for item in pull_requests if any(file in files for file in tracker.files_of(item))]
    result = {
        **common,
        **slice_,
        "earlierPullRequests": [tracker.summarize(item) for item in related],
    }
    if mode == "docs":
        result["brokenLinks"] = all_broken_links(busy, config)
    return result


def record(args: list[str], today: str, config: dict, tracker) -> str:
    if not args:
        raise RuntimeError('Usage: slices.py record <commit> [--note "<text>"]... <key>...')
    commit, *rest = args
    notes: list[str] = []
    keys: list[str] = []
    while rest:
        arg = rest.pop(0)
        if arg == "--note":
            if not rest:
                raise RuntimeError("--note needs a value")
            notes.append(rest.pop(0))
        else:
            keys.append(arg)
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit or "") or not keys:
        raise RuntimeError('Usage: slices.py record <commit> [--note "<text>"]... <key>...')
    return tracker.record(commit=commit, keys=keys, notes=notes, today=today)


def parse_flags(args: list[str]) -> dict:
    flags = {}
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if not arg.startswith("--") or not rest:
            raise RuntimeError(f"Unexpected argument: {arg}")
        flags[arg[2:]] = rest.pop(0)
    return flags


def current_branch() -> str:
    return run("git", ["rev-parse", "--abbrev-ref", "HEAD"])


def detect_base_branch() -> str:
    try:
        return run("git", ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]).removeprefix("origin/")
    except subprocess.CalledProcessError:
        return "main"


def pull_request_command(args: list[str], config: dict, tracker) -> str:
    flags = parse_flags(args)
    title = flags.get("title")
    body_file = flags.get("body-file")
    if not title or not body_file:
        raise RuntimeError(
            'Usage: slices.py pull-request --title "<title>" --body-file <file> [--base <branch>] [--head <branch>]'
        )
    base = flags.get("base") or config.get("baseBranch") or detect_base_branch()
    head = flags.get("head") or current_branch()
    body = Path(body_file).read_text(encoding="utf-8")
    return tracker.create_pull_request(title=title, body=body, base=base, head=head)


def proposal_command(args: list[str], tracker) -> str:
    flags = parse_flags(args)
    title = flags.get("title")
    body_file = flags.get("body-file")
    if not title or not body_file:
        raise RuntimeError('Usage: slices.py proposal --title "<title>" --body-file <file>')
    body = Path(body_file).read_text(encoding="utf-8")
    return tracker.create_proposal(title=title, body=body)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else ""
    rest = args[1:]
    today = datetime.now(timezone.utc).date().isoformat()
    root = run("git", ["rev-parse", "--show-toplevel"])
    os.chdir(root)
    if command == "empty-ledger":
        print(format_ledger({"started": today, "scanned": {}, "notes": []}))
        return
    config = load_config(root)
    tracker = create_tracker(config, root)
    if command == "pick":
        print(json.dumps(pick(rest[0] if rest else None, today, config, tracker), indent=2, ensure_ascii=False))
    elif command == "record":
        print(record(rest, today, config, tracker))
    elif command == "links":
        busy = tracker.active_files(today=today, busy_days=config["limits"]["busyDays"])
        print("\n".join(all_broken_links(busy, config)))
    elif command == "setup":
        print(tracker.setup(today=today))
    elif command == "pull-request":
        print(pull_request_command(rest, config, tracker))
    elif command == "proposal":
        print(proposal_command(rest, tracker))
    else:
        raise RuntimeError(
            "Usage: slices.py pick [mode] | record <commit> <key>... | links | setup | "
            "pull-request ... | proposal ... | empty-ledger"
        )


if __name__ == "__main__":
    main()
