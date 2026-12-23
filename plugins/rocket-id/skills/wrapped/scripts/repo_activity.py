#!/usr/bin/env python3
"""Rocket ID Wrapped: the user's commits in local Git repositories.

Reads local clones with git and prints JSON; it opens no network connection (no fetch) and reads no file contents.
"scan" finds repositories under the given folders (by default the current folder only), with the date of the newest commit in each copy and of its last
fetch, the author e-mails configured in Git and, as matchedEmails, other addresses that authors with the configured
name committed from. "count" takes repositories and the user's e-mails and prints, per
repository and month, the number of the user's commits (merge commits excluded) and their subjects, with the dates of
the user's first and last commit. "collect" does both: it counts the commits of the configured and matched e-mails in every
repository found, a commit held by several clones once, and lists, per month, the days with any of those commits
(`workDays`), and in `totals` the number of
repositories with those commits and, with --since, how many of them began in the period (their first commit by anyone). Worktrees and clones sharing
one Git directory count once. The host's model shows these to the user;
only approved facts are saved.

Usage: python3 repo_activity.py collect [DIR ...] [--since YYYY-MM] [--depth N]
       python3 repo_activity.py scan [DIR ...] [--depth N]
       python3 repo_activity.py count --repo PATH [--repo PATH ...] --email EMAIL [--email EMAIL ...] [--since YYYY-MM]
"""
import argparse
import collections
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_ROOTS = [Path.cwd()]
SKIP_DIRS = {"node_modules", ".venv", "venv", "vendor", "build", "dist", "Pods", ".build", "target"}
FIELD = "\x1f"
WORKERS = 8  # git starts a process per question: copies are asked in parallel
# Every branch and tag, without a stash or notes: they are not the user's commits of work.
ALL_REFS = ("--exclude=refs/stash", "--exclude=refs/notes/*", "--all")


def git(repo, *args):
    """git in a repository, without prompts; None when it fails."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
    return done.stdout if done.returncode == 0 else None


def find_repositories(roots, depth):
    found = []
    for root in roots or DEFAULT_ROOTS:
        root = Path(root).expanduser().resolve()
        if not root.is_dir():
            continue
        stack = [(root, 0)]
        while stack:
            folder, level = stack.pop()
            if (folder / ".git").exists():
                found.append(folder)  # and keep looking inside: submodules are repositories of their own
            if level >= depth:
                continue
            try:
                children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
            except OSError:
                continue
            stack.extend((child, level + 1) for child in reversed(children)
                         if child.name not in SKIP_DIRS and not child.name.startswith("."))
    # One repository per Git directory: its worktrees show the same commits.
    unique = {}
    found = sorted(set(found))
    with ThreadPoolExecutor(WORKERS) as pool:
        commons = list(pool.map(lambda repo: git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"), found))
    for repo, common in zip(found, commons):
        unique.setdefault((common or str(repo)).strip(), repo)
    return sorted(unique.values())


def fetched_at(repo):
    """The day of the last fetch or pull: when git last wrote FETCH_HEAD."""
    path = git(repo, "rev-parse", "--git-path", "FETCH_HEAD")
    if not path:
        return None
    head = Path(path.strip())
    head = head if head.is_absolute() else Path(repo) / head
    try:
        return dt.date.fromtimestamp(head.stat().st_mtime).isoformat()
    except OSError:
        return None


def lines(output):
    return [line.strip() for line in (output or "").splitlines() if line.strip()]


def same_name(name):
    """Author names compared without case and repeated spaces: "Ola  Nowak" and "ola nowak" are one name."""
    return " ".join(name.split()).casefold()


def scan(roots, depth, since=None):
    repositories, emails, names, authors = [], set(), set(), {}
    emails.update(line.lower() for line in lines(git(Path.cwd(), "config", "--global", "--get-all", "user.email")))
    configured = lines(git(Path.cwd(), "config", "--global", "--get-all", "user.name"))
    names.update(same_name(line) for line in configured)

    def ask(repo):
        newest = (git(repo, "log", *ALL_REFS, "-1", "--format=%cs") or "").strip()
        # Authors of the counted period only: a copy with no commit since it began has none.
        authors_args = ["log", *ALL_REFS, f"--format=%an{FIELD}%ae"] + ([f"--since={since.isoformat()} 00:00:00"] if since else [])
        authors_out = git(repo, *authors_args) if not since or newest >= since.isoformat() else None
        return (newest, lines(git(repo, "config", "--get-all", "user.email")), lines(git(repo, "config", "--get-all", "user.name")),
                lines(authors_out), fetched_at(repo))

    found = find_repositories(roots, depth)
    with ThreadPoolExecutor(WORKERS) as pool:
        answers = list(pool.map(ask, found))
    for repo, (newest, repo_emails, local, period_authors, fetched) in zip(found, answers):
        emails.update(line.lower() for line in repo_emails)
        configured = configured or local
        names.update(same_name(line) for line in local)
        for line in period_authors:
            name, _, email = line.partition(FIELD)
            authors.setdefault(email.lower(), name)
        repositories.append({"path": str(repo), "name": repo.name, "lastCommitInCopy": newest or None, "fetchedAt": fetched})
    # Addresses the configured name also committed from (another laptop, an employer's address): a guess to confirm.
    matched = [{"email": email, "name": name} for email, name in sorted(authors.items())
               if email not in emails and same_name(name) in names]
    return {"repositories": repositories, "configuredEmails": sorted(emails), "matchedEmails": matched,
            "userName": configured[0].strip() if configured else None}


def count(repos, emails, since):
    wanted = {email.strip().lower() for email in emails}
    result, seen = [], set()  # separate clones of one repository share its commits: each counts once
    args = ["log", *ALL_REFS, "--no-merges", f"--format=%H{FIELD}%ae{FIELD}%as{FIELD}%s"]
    if since:
        args.append(f"--since={since.isoformat()} 00:00:00")  # a bare date means that day at the current hour

    def read(repo):
        top = git(repo, "rev-parse", "--show-toplevel")
        return git(repo, *args) if top and Path(top.strip()).resolve() == repo else None

    repos = [Path(repo).expanduser().resolve() for repo in repos]
    with ThreadPoolExecutor(WORKERS) as pool:  # read in parallel, counted in order: the first copy keeps a shared commit
        outputs = list(pool.map(read, repos))
    for repo, out in zip(repos, outputs):
        if out is None:
            result.append({"path": str(repo), "name": repo.name, "error": "not a Git repository or git failed"})
            continue
        months, days, elsewhere = collections.defaultdict(list), [], 0
        for line in out.splitlines():
            commit, email, day, subject = (line.split(FIELD, 3) + ["", "", ""])[:4]
            if email.lower() not in wanted:
                continue
            if since and day < since.isoformat():  # --since goes by the commit date; a rebase keeps the older author date
                continue
            if commit in seen:
                elsewhere += 1
                continue
            seen.add(commit)
            days.append(day)
            months[day[:7]].append(subject)
        result.append({
            "path": str(repo), "name": repo.name,
            "firstCommit": min(days) if days else None, "lastCommit": max(days) if days else None,
            "days": sorted(set(days)),
            "months": [{"month": month, "commits": len(subjects), "subjects": subjects}
                       for month, subjects in sorted(months.items())],
            **({"countedElsewhere": elsewhere} if elsewhere else {}),
        })
    return {"repositories": result}


def history_start(repo):
    """The day of the repository's first commit by anyone: its history began then."""
    out = git(Path(repo), "log", *ALL_REFS, "--max-parents=0", "--format=%as")
    days = [line.strip() for line in (out or "").splitlines() if line.strip()]
    return min(days) if days else None


def collect(roots, depth, since):
    found = scan(roots, depth, since)
    emails = found["configuredEmails"] + [item["email"] for item in found["matchedEmails"]]
    # A copy whose newest commit is older than the period holds none of its commits.
    current = [r["path"] for r in found["repositories"] if not since or (r["lastCommitInCopy"] or "") >= since.isoformat()]
    counted = {repo["path"]: repo for repo in count(current, emails, since)["repositories"]}
    repositories = [{**repo, **counted.get(repo["path"], {})} for repo in found["repositories"]]
    work_days = collections.defaultdict(set)
    for repo in repositories:
        for day in repo.get("days", []):
            work_days[day[:7]].add(int(day[8:10]))
    with_commits = [repo for repo in repositories if repo.get("months")]
    totals = {"repositoriesWithCommits": len(with_commits)}
    if since:
        totals["begunInPeriod"] = sum(1 for repo in with_commits if (history_start(repo["path"]) or "") >= since.isoformat())
    return {"emails": found["configuredEmails"], "userName": found["userName"], "matchedEmails": found["matchedEmails"],
            "repositories": [{k: v for k, v in repo.items() if k != "days"} for repo in with_commits], "totals": totals,
            "workDays": [{"month": month, "days": sorted(days)} for month, days in sorted(work_days.items())],
            "withoutCommits": [repo["name"] for repo in repositories if not repo.get("months") and not repo.get("countedElsewhere")]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    commands = parser.add_subparsers(dest="command", required=True)
    scan_parser = commands.add_parser("scan", help="find repositories and configured author e-mails")
    scan_parser.add_argument("roots", nargs="*", metavar="DIR")
    scan_parser.add_argument("--depth", type=int, default=3, help="folder levels to search below each DIR")
    collect_parser = commands.add_parser("collect", help="scan, then count the commits of the configured e-mails")
    collect_parser.add_argument("roots", nargs="*", metavar="DIR")
    collect_parser.add_argument("--depth", type=int, default=3, help="folder levels to search below each DIR")
    collect_parser.add_argument("--since", metavar="YYYY-MM", help="first month to count; default: all history")
    count_parser = commands.add_parser("count", help="the user's commits per repository and month")
    count_parser.add_argument("--repo", action="append", required=True, metavar="PATH")
    count_parser.add_argument("--email", action="append", required=True)
    count_parser.add_argument("--since", metavar="YYYY-MM", help="first month to count; default: all history")
    args = parser.parse_args(argv)
    since = dt.date.fromisoformat(args.since[:7] + "-01") if getattr(args, "since", None) else None
    if args.command == "scan":
        result = scan(args.roots, args.depth)
    elif args.command == "collect":
        result = collect(args.roots, args.depth, since)
    else:
        result = count(args.repo, args.email, since)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
