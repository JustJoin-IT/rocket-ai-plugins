#!/usr/bin/env python3
"""Rocket ID Wrapped: AI Harness counters from local agent logs.

Reads Claude Code, Codex, Gemini CLI and Cursor logs on this computer (for Claude Code and Codex the default folder and
the one CLAUDE_CONFIG_DIR or CODEX_HOME names, when it is another, so that every account counts) and prints one JSON summary per run: per tool (its Rocket
dictionary key and label) and month the
number of sessions, tokens, active days with the sessions of each, the longest session and the MCP servers and skills used, with the days
they were used, per tool the oldest month its logs reach in the period (earliestMonth), and the same for all tools together. It opens no network connection, runs no other program and prints no session content; the host's
model shows the numbers to the user and, after their consent, copies them 1:1 into save_ai_harness.

Usage: python3 ai_harness_counters.py [--since YYYY-MM] [--since "Claude Code=YYYY-MM"] [--config-dir DIR]
       python3 ai_harness_counters.py --from FILE [--extension NAME=SHOWN NAME]...

With --from it reads no logs: it turns an earlier output saved in FILE into the arguments of save_ai_harness per tool,
the months 1:1 with only the extensions named by --extension, under the name the user was shown. Rocket keeps every
extension it gets and shows them on the page, so the model never assembles that list itself.
"""
import argparse
import collections
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import uuid
from pathlib import Path

try:
    from compression import zstd  # Python 3.14+, for compressed Codex rollouts
except ImportError:
    zstd = None

HOME = Path.home()


def config_dirs(default, variable):
    """The default folder and, when the variable names another, that one too: one computer may hold several accounts."""
    dirs = [default]
    named = os.environ.get(variable)
    if named and Path(named).resolve() != default.resolve():
        dirs.append(Path(named))
    return dirs


CLAUDE_DIRS = config_dirs(HOME / ".claude", "CLAUDE_CONFIG_DIR")
CODEX_DIRS = config_dirs(HOME / ".codex", "CODEX_HOME")
GEMINI_DIR = Path(os.environ.get("GEMINI_CLI_HOME") or HOME) / ".gemini"
CURSOR_USER_DIR = Path(os.environ.get("CURSOR_USER_DIR") or (HOME / "Library" / "Application Support" / "Cursor" / "User" if sys.platform == "darwin"
                                                            else HOME / ".config" / "Cursor" / "User"))
CONFIG_DIR = Path(os.environ.get("ROCKET_WRAPPED_HOME") or HOME / ".config" / "rocket-id" / "wrapped")

CLAUDE_CODE, CODEX, GEMINI_CLI, CURSOR = "Claude Code", "Codex", "Gemini CLI", "Cursor"
# Keys of the AiTool dictionary in Rocket, printed next to the label so the tool is saved without a lookup.
TOOL_KEYS = {CLAUDE_CODE: "ClaudeCode", CODEX: "Codex", GEMINI_CLI: "Gemini", CURSOR: "Cursor"}
# A pause longer than this splits a session into separate stretches of work for the longest session.
SESSION_GAP = dt.timedelta(minutes=30)
TEMP_PREFIXES = ("/private/var/folders", "/var/folders", "/private/tmp", "/tmp")
# MCP servers built into the host, not added by the user.
BUILTIN_MCP = re.compile(r"^(codex_apps|cua_repl|node_repl|codex_tui|codex)$")
CODEX_SKILL = re.compile(r"skills/([\w.\-]+)/SKILL\.md")
# Codex loads a skill by reading its SKILL.md; listing or copying skill files is not a use.
CODEX_SKILL_READ = re.compile(r"(?:^|\s|['\"])(?:cat|sed|head|tail|nl|less|bat)\s")
HUMAN_NOISE = ("<", "[Request interrupted", "Caveat:")


def parse_ts(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return dt.datetime.fromtimestamp(value / 1000 if value > 1e11 else value).astimezone()
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    except (ValueError, OSError):
        return None


def open_text(path):
    if path.suffix == ".zst":
        if zstd is None:
            return None
        return zstd.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def read_json_lines(handle, skip=None):
    """Records of a log; a line skip() rejects from its raw text is not parsed, since parsing is most of the time."""
    for line in handle:
        if skip is not None and skip(line):
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


USER_RECORD = re.compile(r'(?<!\\)"type":\s*"user"')
RECORD_HEAD = re.compile(r'"timestamp":\s*"(\d{4}-\d{2}-\d{2})')
CODEX_HEAD = re.compile(r'^\{"timestamp":\s*"[^"]*",\s*"type":\s*"(\w+)"')


def older_than(line, first_day):
    """A record whose timestamp is before the first counted day, with a day's margin for time zones."""
    found = RECORD_HEAD.search(line, 0, 400)
    return found is not None and found.group(1) < (first_day - dt.timedelta(days=1)).isoformat()


class Session:
    """One user session: its activity moments, tokens per day and extensions per day."""

    def __init__(self, tool):
        self.tool = tool
        self.automated = False
        self.subagent = False
        self.cwd = None
        self.events = []
        self.tokens = collections.Counter()  # date -> tokens
        self.has_tokens = False
        self.extensions = set()  # (date, kind, name)

    def event(self, ts):
        moment = parse_ts(ts)
        if moment:
            self.events.append(moment)

    def extension(self, ts, kind, name):
        moment = parse_ts(ts)
        if moment and name and not (kind == "Mcp" and BUILTIN_MCP.search(name)):
            self.extensions.add((moment.date(), kind, name))


def mcp_server(tool_name):
    # Claude Code names MCP tools mcp__<server>__<tool>.
    parts = tool_name.split("__")
    return parts[1] if len(parts) >= 3 else None


def parse_claude(path, subagent, seen_messages, first_day=None):
    session = Session(CLAUDE_CODE)
    session.subagent = subagent

    def skip(line):
        # A tool's result counts for nothing, and records before the period count for nothing; the first record
        # is always read for the session's folder and entry point.
        if session.cwd is None:
            return False
        if "tool_result" in line and USER_RECORD.search(line):
            return True
        return first_day is not None and older_than(line, first_day)

    with open(path, encoding="utf-8", errors="replace") as handle:
        for record in read_json_lines(handle, skip):
            kind = record.get("type")
            ts = record.get("timestamp")
            if record.get("entrypoint") == "sdk-cli":
                session.automated = True
            if record.get("cwd") and not session.cwd:
                session.cwd = record["cwd"]
            if kind == "attachment":
                attachment = record.get("attachment") or {}
                if attachment.get("type") == "invoked_skills":
                    for skill in attachment.get("skills") or []:
                        session.extension(ts, "Skill", skill.get("name") if isinstance(skill, dict) else skill)
            elif kind == "assistant":
                message = record.get("message") or {}
                session.event(ts)
                usage, message_id = message.get("usage"), message.get("id")
                # One API response is written as several records with the same id and the same usage.
                if usage and message_id and message_id not in seen_messages:
                    seen_messages.add(message_id)
                    moment = parse_ts(ts)
                    if moment:
                        session.has_tokens = True
                        session.tokens[moment.date()] += sum(usage.get(field) or 0 for field in (
                            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))
                for block in message.get("content") or []:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    name = block.get("name") or ""
                    if name.startswith("mcp__"):
                        session.extension(ts, "Mcp", mcp_server(name))
                    elif name == "Skill":
                        session.extension(ts, "Skill", (block.get("input") or {}).get("skill"))
            elif kind == "user":
                if record.get("isMeta") or record.get("isCompactSummary") or record.get("isSidechain"):
                    continue
                content = (record.get("message") or {}).get("content")
                if isinstance(content, list):
                    if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
                        continue
                    content = " ".join(block.get("text", "") for block in content if isinstance(block, dict))
                if content and not content.lstrip().startswith(HUMAN_NOISE):
                    session.event(ts)
    if session.cwd and session.cwd.startswith(TEMP_PREFIXES):
        session.automated = True
    return session


def parse_codex(path):
    handle = open_text(path)
    if handle is None:
        return None
    started = []

    def skip(line):
        # Only event messages count, older ones too: token counts grow over the thread. A line that does not start
        # as a Codex record is parsed to be sure.
        if not started:
            started.append(True)
            return False
        head = CODEX_HEAD.match(line)
        return head is not None and head.group(1) != "event_msg"

    with handle:
        records = read_json_lines(handle, skip)
        meta = next(records, None)
        if not meta or meta.get("type") != "session_meta":
            return None
        payload = meta.get("payload") or {}
        session = Session(CODEX)
        source = payload.get("source")
        if payload.get("originator") == "codex_sdk_ts" or source == "exec" or payload.get("thread_source") == "guardian_review":
            session.automated = True
        if isinstance(source, dict) or payload.get("thread_source") == "subagent":
            session.subagent = True
        if session.automated:
            return session
        previous = None
        for record in records:
            ts = record.get("timestamp")
            body = record.get("payload") or {}
            body_type = body.get("type") if isinstance(body, dict) else None
            if record.get("type") != "event_msg":
                continue
            if body_type == "token_count":
                usage = (body.get("info") or {}).get("total_token_usage") or {}
                # input_tokens already contains cached_input_tokens, so the total is input + output.
                total = (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
                if not usage:
                    continue
                # total_token_usage grows over the thread; a drop means a new counter (a resumed thread).
                delta = total - previous if previous is not None and total >= previous else total
                previous = total
                moment = parse_ts(ts)
                if moment:
                    session.has_tokens = True
                    session.tokens[moment.date()] += delta
            elif body_type == "user_message":
                text = body.get("message") or ""
                if text and not text.lstrip().startswith(HUMAN_NOISE):
                    session.event(ts)
            elif body_type in ("task_complete", "item_completed"):
                session.event(ts)
                item = body.get("item") or {}
                if item.get("type") == "McpToolCall":
                    session.extension(ts, "Mcp", item.get("server"))
                elif item.get("type") == "CommandExecution":
                    command = item.get("command")
                    command = " ".join(command) if isinstance(command, list) else str(command or "")
                    if CODEX_SKILL_READ.search(command):
                        for skill in set(CODEX_SKILL.findall(command)):
                            session.extension(ts, "Skill", skill)
    return session


def parse_gemini(path):
    """A Gemini CLI chat file: the moments of its user and model messages and the model's tokens; no content is kept."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        return None
    session = Session(GEMINI_CLI)
    for message in data["messages"]:
        if not isinstance(message, dict) or message.get("type") not in ("user", "gemini"):
            continue
        ts = message.get("timestamp")
        session.event(ts)
        total = (message.get("tokens") or {}).get("total") if message.get("type") == "gemini" else None
        moment = parse_ts(ts)
        if isinstance(total, int) and moment:
            session.has_tokens = True
            session.tokens[moment.date()] += total
    return session


def parse_cursor(path, first_day):
    """Cursor's chats in its local database, opened read-only: per conversation the times of its messages and their
    tokens, and the conversation's own times when its messages have none; no content is read into the counts.
    Returns (sessions, None), or ([], reason) when the database is not in the expected format."""
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as error:
        return [], f"the database cannot be opened ({error})"
    try:
        since_ms = int(dt.datetime.combine(first_day - dt.timedelta(days=1), dt.time()).timestamp() * 1000)
        conversations = db.execute(
            "select substr(key, 14), json_extract(value, '$.createdAt'), json_extract(value, '$.lastUpdatedAt') from cursorDiskKV"
            " where key like 'composerData:%' and json_valid(value) and coalesce(json_extract(value, '$.lastUpdatedAt'), json_extract(value, '$.createdAt')) >= ?",
            (since_ms,)).fetchall()
        messages = db.execute(
            "select substr(key, 10, instr(substr(key, 10), ':') - 1), json_extract(value, '$.createdAt'),"
            " coalesce(json_extract(value, '$.tokenCount.inputTokens'), 0) + coalesce(json_extract(value, '$.tokenCount.outputTokens'), 0)"
            " from cursorDiskKV where key like 'bubbleId:%' and json_valid(value) and json_extract(value, '$.type') in (1, 2)").fetchall()
    except sqlite3.Error as error:
        return [], f"the database is not in the expected format ({error})"
    finally:
        db.close()
    by_conversation = collections.defaultdict(list)
    for conversation, created, tokens in messages:
        by_conversation[conversation].append((created, tokens))
    sessions = []
    for conversation, created, updated in conversations:
        session = Session(CURSOR)
        for ts, tokens in by_conversation.get(conversation, ()):
            moment = parse_ts(ts)
            if moment:
                session.events.append(moment)
                if tokens:
                    session.has_tokens = True
                    session.tokens[moment.date()] += tokens
        if not session.events:
            session.event(created)
            session.event(updated)
        sessions.append(session)
    return sessions, None


def written_since(path, first_day):
    """A log last written before the first counted day (with a day's margin for time zones) holds none of its events."""
    try:
        return dt.date.fromtimestamp(path.stat().st_mtime) >= first_day - dt.timedelta(days=1)
    except OSError:
        return False


def load_sessions(first_day):
    """All sessions since the first day, and the tools skipped with their reasons."""
    sessions, skipped = [], []
    seen_messages = set()
    # A message in the logs of two accounts counts once.
    for projects in (claude_dir / "projects" for claude_dir in CLAUDE_DIRS):
        if not projects.is_dir():
            continue
        for path in sorted(projects.glob("*/*.jsonl")):
            if written_since(path, first_day):
                sessions.append(parse_claude(path, False, seen_messages, first_day))
        for path in sorted(projects.glob("*/*/subagents/*.jsonl")):
            if written_since(path, first_day):
                sessions.append(parse_claude(path, True, seen_messages, first_day))
    for codex_sessions in (codex_dir / "sessions" for codex_dir in CODEX_DIRS):
        if not codex_sessions.is_dir():
            continue
        for path in sorted(codex_sessions.rglob("rollout-*")):
            if not written_since(path, first_day):
                continue
            session = parse_codex(path)
            if session:
                sessions.append(session)
    gemini_chats = GEMINI_DIR / "tmp"
    if gemini_chats.is_dir():
        for path in sorted(gemini_chats.glob("*/chats/session-*.json")):
            if written_since(path, first_day):
                session = parse_gemini(path)
                if session:
                    sessions.append(session)
    cursor_db = CURSOR_USER_DIR / "globalStorage" / "state.vscdb"
    if cursor_db.is_file():
        found, reason = parse_cursor(cursor_db, first_day)
        sessions += found
        if reason:
            skipped.append({"tool": CURSOR, "reason": reason})
    return sessions, skipped


def month_start(day):
    return day.replace(day=1)


def stretches(events):
    """Continuous stretches of a session: (start, minutes), split at pauses longer than SESSION_GAP."""
    moments = sorted(events)
    result, start, last = [], None, None
    for moment in moments:
        if start is None:
            start = last = moment
        elif moment - last > SESSION_GAP:
            result.append((start, int((last - start).total_seconds() // 60)))
            start = last = moment
        else:
            last = moment
    if start is not None:
        result.append((start, int((last - start).total_seconds() // 60)))
    return result


def summarize(sessions, since, today):
    """Per tool and month: sessions, tokens, active days with their sessions, longest session and extensions."""
    months = collections.defaultdict(lambda: dict(sessions=0, tokens=0, has_tokens=False, days=collections.Counter(), longest=None,
                                                  extensions=collections.defaultdict(set)))

    def counted(tool, day):
        return day is not None and since.get(tool_id(tool), since[None]) <= month_start(day) and day <= today

    for session in sessions:
        if session.automated:
            continue
        # Subagent work is part of its parent session: its tokens and extensions count, not a session of its own.
        for day, tokens in session.tokens.items():
            if counted(session.tool, day):
                month = months[session.tool, month_start(day)]
                month["tokens"] += tokens
                month["has_tokens"] = True
        for day, kind, name in session.extensions:
            if counted(session.tool, day):
                months[session.tool, month_start(day)]["extensions"][kind, name].add(day.day)
        if session.subagent:
            continue
        active = sorted({moment.date() for moment in session.events if counted(session.tool, moment.date())})
        for month_of in sorted({month_start(day) for day in active}):
            months[session.tool, month_of]["sessions"] += 1
        for day in active:
            months[session.tool, month_start(day)]["days"][day.day] += 1
        for start, minutes in stretches(session.events):
            if counted(session.tool, start.date()):
                month = months[session.tool, month_start(start.date())]
                month["longest"] = minutes if month["longest"] is None else max(month["longest"], minutes)

    # The oldest month the tool's logs reach within the period: Claude Code deletes sessions after about 30 days by default.
    earliest = {}
    for session in sessions:
        days = [day for day in [moment.date() for moment in session.events] + list(session.tokens) if counted(session.tool, day)]
        if days:
            earliest[session.tool] = min([*days, earliest.get(session.tool, days[0])])

    tools = collections.defaultdict(list)
    for (tool, month_of), month in sorted(months.items()):
        if not month["sessions"]:
            continue
        row = {"month": month_of.isoformat(), "sessions": month["sessions"]}
        if month["has_tokens"]:
            row["tokens"] = month["tokens"]
        row["activeDays"] = sorted(month["days"])
        row["daySessions"] = [month["days"][day] for day in row["activeDays"]]
        if month["longest"] is not None:
            row["longestSessionMinutes"] = month["longest"]
        extensions = [{"kind": kind, "name": name, "days": sorted(days)}
                      for (kind, name), days in sorted(month["extensions"].items())]
        if extensions:
            row["extensions"] = extensions
        tools[tool].append(row)
    all_sessions = sum(row["sessions"] for rows in tools.values() for row in rows)
    return [{"tool": {"key": TOOL_KEYS[tool], "label": tool}, "earliestMonth": month_start(earliest[tool]).isoformat(),
             "months": rows, "totals": totals(rows, all_sessions)}
            for tool, rows in sorted(tools.items())]


def totals(rows, all_sessions):
    """The tool over all printed months: sums, the longest session and its share of all sessions, for the summary."""
    result = {"sessions": sum(row["sessions"] for row in rows)}
    with_tokens = [row["tokens"] for row in rows if "tokens" in row]
    if with_tokens:
        # Months whose logs carry no token events add nothing; tokensMonths says how many months the sum covers.
        result["tokens"] = sum(with_tokens)
        result["tokensMonths"] = len(with_tokens)
    result["activeDays"] = sum(len(row["activeDays"]) for row in rows)
    longest = [row["longestSessionMinutes"] for row in rows if "longestSessionMinutes" in row]
    if longest:
        result["longestSessionMinutes"] = max(longest)
    result["sessionSharePercent"] = round(100 * result["sessions"] / all_sessions) if all_sessions else 0
    return result


def totals_of_all(tools):
    """All tools together: sessions and tokens summed, the longest session, and days with any tool counted once."""
    rows = [row for tool in tools for row in tool["months"]]
    result = {"sessions": sum(row["sessions"] for row in rows)}
    with_tokens = [row["tokens"] for row in rows if "tokens" in row]
    if with_tokens:
        result["tokens"] = sum(with_tokens)
    longest = [row["longestSessionMinutes"] for row in rows if "longestSessionMinutes" in row]
    if longest:
        result["longestSessionMinutes"] = max(longest)
    result["agentDays"] = len({(row["month"], day) for row in rows for day in row["activeDays"]})
    return result


def machine_key(config_dir):
    """A random key of this computer, kept in the skill's configuration folder; no hardware or user data."""
    path = config_dir / "machine.json"
    try:
        key = json.loads(path.read_text(encoding="utf-8")).get("machineKey")
        if key:
            return key, False
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    key = str(uuid.uuid4())
    config_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"machineKey": key}) + "\n", encoding="utf-8")
    return key, True


def tool_id(name):
    """A tool named by label or dictionary key: "Claude Code", "ClaudeCode" and "claude-code" are one tool."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def parse_since(values, today):
    first = today.year * 12 + today.month - 1 - 11  # the current month and the 11 before it
    since = {None: dt.date(first // 12, first % 12 + 1, 1)}
    for value in values:
        tool, _, month = value.rpartition("=")
        since[tool_id(tool) if tool else None] = dt.date.fromisoformat(month[:7] + "-01")
    return since


def for_save(printed, shown):
    """save_ai_harness arguments per tool from a printed output: months 1:1, extensions only those shown, as shown."""
    found = {extension["name"] for tool in printed["tools"] for month in tool["months"] for extension in month.get("extensions", [])}
    unknown = sorted(set(shown) - found)
    if unknown:
        raise SystemExit(f"--extension names not in {', '.join(unknown)}: use the names the script printed")
    tools = []
    for tool in printed["tools"]:
        months = []
        for month in tool["months"]:
            # save_ai_harness takes every field; one the script left out goes as null, never as zero
            row = {"tokens": None, "daySessions": None, "longestSessionMinutes": None}
            row.update((field, value) for field, value in month.items() if field != "extensions")
            kept = [{"kind": e["kind"], "name": e["name"], "displayName": shown[e["name"]], "days": e["days"]}
                    for e in month.get("extensions", []) if e["name"] in shown]
            row["extensions"] = kept or None
            months.append(row)
        tools.append({"tool": tool["tool"], "machineKey": printed["machineKey"], "months": months})
    return {"saveAiHarness": tools}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    parser.add_argument("--since", action="append", default=[], metavar="[TOOL=]YYYY-MM",
                        help="first month to count, for all tools or one tool; default: the last 12 months")
    parser.add_argument("--config-dir", type=Path, default=CONFIG_DIR)
    parser.add_argument("--from", dest="from_file", type=Path, help="an earlier output of this script, turned into save_ai_harness arguments")
    parser.add_argument("--extension", action="append", default=[], metavar="NAME=SHOWN NAME",
                        help="with --from: an extension the summary showed, as printed and as shown")
    args = parser.parse_args(argv)
    if args.from_file:
        shown = dict(item.split("=", 1) if "=" in item else (item, item) for item in args.extension)
        json.dump(for_save(json.loads(args.from_file.read_text(encoding="utf-8")), shown), sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
        return
    today = dt.date.today()
    since = parse_since(args.since, today)
    key, is_new = machine_key(args.config_dir)
    sessions, skipped = load_sessions(min(since.values()))
    tools = summarize(sessions, since, today)
    result = {"machineKey": key, "isNewMachineKey": is_new, "tools": tools, "totals": totals_of_all(tools), "skipped": skipped}
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
