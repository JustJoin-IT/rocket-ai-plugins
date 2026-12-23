#!/usr/bin/env python3
"""Rocket ID Wrapped: the user's yearly numbers on GitHub, as counts only, and the days of their activity.

"collect" asks GitHub, with the GitHub CLI (`gh`), for counts only and lists no pull request, commit or review: per
month of the period, the user's merged pull requests and the pull requests of others they reviewed (opened that month),
both as GraphQL search counts in one request, and the commits they authored (GitHub's commit search, which covers only
default branches), one count per month; and the days of their contributions from their contribution calendar, one
request; and the merged and reviewed pull requests again within each organisation the user belongs to, one request each
(`byOrganisation`, null when the organisations cannot be read). An organisation given with --exclude-organisation is left
out of every count, by GitHub's own search, and named in `excludedOrganisations`. It prints the counts per month, their sums for the period (null for a kind of which a month could not be read,
named in `failed`), what each count means (`definitions`) and, per month, the days with any contribution and their numbers of contributions (`workDays`).
Repeats a request when GitHub answers that its limit of requests is reached. Without `gh` or a GitHub login it says
that there is no access and counts nothing. Without `--code-hosting-allowed`, given only when the user allowed code
hosting, it calls no `gh` at all and says so. It writes nothing to GitHub and reads no content.

Usage: python3 count_work.py collect --code-hosting-allowed [--since YYYY-MM] [--exclude-organisation NAME ...]
"""
import argparse
import collections
import datetime as dt
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

LIMIT_SIGNS = ("rate limit", "abuse detection", "secondary rate")
WAITS = (60, 120, 300)
PARALLEL = 4  # commit searches at a time: GitHub allows 30 searches a minute
KINDS = ("mergedPullRequests", "reviewedPullRequests", "commits")
PR_KINDS = KINDS[:2]
DEFINITIONS = {
    "mergedPullRequests": "the user's own pull requests merged in the month, in any repository the login can see",
    "reviewedPullRequests": "pull requests of others the user reviewed, counted in the month they were opened",
    "commits": "commits the user authored in the month, as GitHub's commit search finds them: on default branches only, in repositories the login can see",
    "workDays": "days with any contribution in the user's GitHub contribution calendar",
    "byOrganisation": "the same merged and reviewed pull requests within each organisation the user belongs to, the rest being outside them",
}


def run_gh(*args):
    """gh without prompts: (exit code, stdout, stderr); exit code None when gh is not installed."""
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return None, "", "gh is not installed"
    return done.returncode, done.stdout, done.stderr


def gh_with_retry(args, sleep):
    for wait in (*WAITS, None):
        code, out, err = run_gh(*args)
        if code == 0 or wait is None or not any(sign in err.lower() for sign in LIMIT_SIGNS):
            return code, out, err
        sleep(wait)
    return code, out, err


def months(since, today):
    """(first day, last day) of each month from since to today, the current month ending today."""
    result, first = [], since
    while first <= today:
        following = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        result.append((first, min(following - dt.timedelta(days=1), today)))
        first = following
    return result


def message(code, err):
    return err.strip().splitlines()[-1] if err.strip() else f"gh exited with {code}"


def issue_counts(login, periods, sleep, scope=""):
    """Merged and reviewed pull requests per month in one GraphQL request, optionally within one scope such as
    `org:<name>`: ({(kind, month): count}, failures)."""
    searches = {}
    for first, last in periods:
        days, month = f"{first.isoformat()}..{last.isoformat()}", first.isoformat()[:7]
        searches[("mergedPullRequests", month)] = f"is:pr is:merged author:{login} merged:{days}{scope}"
        searches[("reviewedPullRequests", month)] = f"is:pr reviewed-by:{login} -author:{login} created:{days}{scope}"
    aliases = {f"q{i}": key for i, key in enumerate(searches)}
    query = "query {" + " ".join(f'{alias}: search(query: "{searches[key]}", type: ISSUE, first: 1) {{ issueCount }}'
                                 for alias, key in aliases.items()) + "}"
    code, out, err = gh_with_retry(["api", "graphql", "-f", f"query={query}"], sleep)
    if code != 0:
        return {}, [{"kind": kind, "month": month, "error": message(code, err)} for kind, month in searches]
    data = json.loads(out)["data"]
    return {key: data[alias]["issueCount"] for alias, key in aliases.items()}, []


def organisations(sleep):
    code, out, err = gh_with_retry(["api", "graphql", "-f", "query=query { viewer { organizations(first: 100) { nodes { login } } } }"], sleep)
    if code != 0:
        return None, {"kind": "organisations", "month": None, "error": message(code, err)}
    return [n["login"] for n in json.loads(out)["data"]["viewer"]["organizations"]["nodes"]], None


def by_organisation(login, periods, sleep, failed, excluded=()):
    """The merged and reviewed pull requests per month again within each of the user's organisations, one request each;
    None when the organisations could not be read."""
    orgs, failure = organisations(sleep)
    if failure:
        failed.append(failure)
        return None
    result = []
    for org in [o for o in orgs if o not in excluded]:
        counts, failures = issue_counts(login, periods, sleep, f" org:{org}")
        failed.extend(dict(f, organisation=org) for f in failures)
        months_ = [{"month": first.isoformat()[:7], **{kind: counts.get((kind, first.isoformat()[:7])) for kind in PR_KINDS}}
                   for first, _ in periods]
        result.append({"organisation": org, "months": months_,
                       "totals": {kind: None if failures else sum(m[kind] for m in months_) for kind in PR_KINDS}})
    return result


def commit_count(login, first, last, sleep, scope=""):
    query = f"author:{login} author-date:{first.isoformat()}..{last.isoformat()}{scope}"
    code, out, err = gh_with_retry(["api", "-X", "GET", "search/commits", "-f", f"q={query}", "-f", "per_page=1"], sleep)
    month = first.isoformat()[:7]
    if code != 0:
        return month, None, {"kind": "commits", "month": month, "error": message(code, err)}
    return month, json.loads(out)["total_count"], None


def calendar_days(since, today, sleep):
    query = ("query($from: DateTime!, $to: DateTime!) { viewer { contributionsCollection(from: $from, to: $to) "
             "{ contributionCalendar { weeks { contributionDays { date contributionCount } } } } } }")
    code, out, err = gh_with_retry(["api", "graphql", "-f", f"query={query}", "-f", f"from={since.isoformat()}T00:00:00Z",
                                    "-f", f"to={today.isoformat()}T23:59:59Z"], sleep)
    if code != 0:
        return None, {"kind": "workDays", "month": None, "error": message(code, err)}
    weeks = json.loads(out)["data"]["viewer"]["contributionsCollection"]["contributionCalendar"]["weeks"]
    days = {d["date"]: d["contributionCount"] for w in weeks for d in w["contributionDays"]
            if d["contributionCount"] > 0 and since.isoformat() <= d["date"] <= today.isoformat()}
    return work_days(days), None


def collect(since, sleep=time.sleep, today=None, excluded=()):
    code, out, err = run_gh("api", "user", "--jq", ".login")
    if code is None:
        return {"access": False, "reason": "gh (GitHub CLI) is not installed"}
    if code != 0 or not out.strip():
        return {"access": False, "reason": "gh is not logged in to GitHub"}
    login, today = out.strip(), today or dt.date.today()
    if since is None:  # the current month and the 11 before it
        first = today.year * 12 + today.month - 1 - 11
        since = dt.date(first // 12, first % 12 + 1, 1)
    periods = months(since, today)
    scope = "".join(f" -org:{org}" for org in excluded)
    counts, failed = issue_counts(login, periods, sleep, scope)
    orgs = by_organisation(login, periods, sleep, failed, excluded)
    with ThreadPoolExecutor(PARALLEL) as pool:
        for month, value, failure in pool.map(lambda p: commit_count(login, *p, sleep, scope), periods):
            if failure:
                failed.append(failure)
            else:
                counts[("commits", month)] = value
    days, failure = calendar_days(since, today, sleep)
    if failure:
        failed.append(failure)
    per_month = [{"month": first.isoformat()[:7], **{kind: counts.get((kind, first.isoformat()[:7])) for kind in KINDS}}
                 for first, _ in periods]
    broken = {f["kind"] for f in failed if "organisation" not in f}
    # Only a kind read in every month has a sum: with a month missing it would pass for the period's number.
    sums = {kind: None if kind in broken else sum(m[kind] for m in per_month) for kind in KINDS}
    return {"access": True, "login": login, "months": per_month, "totals": sums, "byOrganisation": orgs, "excludedOrganisations": list(excluded), "workDays": days,
            "definitions": DEFINITIONS, "failed": failed}


def work_days(days):
    """{day (YYYY-MM-DD): contributions} as day numbers per month with their counts, for save_work_days."""
    by_month = collections.defaultdict(dict)
    for day, count in days.items():
        by_month[day[:7]][int(day[8:10])] = count
    return [{"month": month, "days": sorted(numbers), "counts": [numbers[d] for d in sorted(numbers)]}
            for month, numbers in sorted(by_month.items())]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    commands = parser.add_subparsers(dest="command", required=True)
    collect_parser = commands.add_parser("collect", help="count the user's work on GitHub")
    collect_parser.add_argument("--since", metavar="YYYY-MM", help="first month; default: the last 12 months")
    collect_parser.add_argument("--code-hosting-allowed", action="store_true", help="the user allowed reading code hosting")
    collect_parser.add_argument("--exclude-organisation", action="append", default=[], metavar="NAME",
                                help="an organisation the user left out: none of its work is counted")
    args = parser.parse_args(argv)
    if not args.code_hosting_allowed:
        result = {"access": False, "reason": "code hosting was not allowed"}
    else:
        result = collect(dt.date.fromisoformat(args.since[:7] + "-01") if args.since else None, excluded=tuple(args.exclude_organisation))
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
