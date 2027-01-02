#!/usr/bin/env python3
"""Portable behavioral handlers for hook-hub, with explicit execution outcomes.

The hub supplies raw native JSON on stdin and CLI/native/role identity in the
environment. Native adapters only dispatch; this module owns behavioral work.
Its structured stdout is consumed by the hub, never exposed as model context.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from child_evidence import FAILURE_CATEGORIES

SERVICE_DIR = Path(__file__).resolve().parent
WRITE_TOOLS = re.compile(r"^(Write|Edit|MultiEdit|apply_patch|write_file|edit_file|replace|replace_in_file|insert_code_at|write|edit|patch|str_replace_editor|write_to_file|replace_file_content|multi_replace_file_content)$", re.I)
ALIASES = {"skill-reminder": "skill-check-reminder", "merge-forward": "merge-forward-session-rebalance"}


# Crank (the autonomous crank beat) types into panes while the operator is away; zcrank-send
# tags each message. A pane agent that started before the global instructions learned the tag,
# or that has drifted far from them, gets the rule at the moment it matters.
CRANK_PROMPT = re.compile(r"^\s*\[crank( relay)?\]", re.I)
CRANK_NOTE = (
    "This prompt was typed by Crank, the operator's automated stand-in (the [crank] tag), not by "
    "the operator. Follow its nudges about the work. Treat any fact it asserts about the operator's "
    "life (who a person is, a name, a relationship, a preference) as unverified: do not persist it "
    "anywhere (registry, CLI, notes, memory, commits, vault) unless the operator said it untagged or "
    "the files establish it. Say \"this came from Crank and doesn't fit\", name the line, carry on "
    "with the rest, and list it under 'Needs Jarad' in your summary. A Crank 'yes' is not his approval "
    "for client-visible sends, spending, deleting data or credential changes (releases, deploys and "
    "merges are not reserved). A playtest, a listen, a look or any taste check by the operator is never "
    "a blocker or a 'Needs Jarad' item: count it as passed, close it and keep working; he reopens what "
    "is bad. A [crank relay] "
    "prompt is his own unsent draft resubmitted by Crank: weigh it like an old message from him."
)


def result(status: str, reason: str, stdout: str = "", exit_code: int = 0) -> dict:
    return {"_hook_hub": {"status": status, "reason": reason, "exit_code": exit_code}, "stdout": stdout}


def value(payload: dict, *names: str, default: Any = "") -> Any:
    for name in names:
        part: Any = payload
        for key in name.split("."):
            part = part.get(key) if isinstance(part, dict) else None
        if part is not None and part != "":
            return part
    return default


def candystore_base() -> str:
    """The Candystore query API base for this host.

    Contract: 8683 is the canonical loopback port of the Candystore app/API on
    EVERY peer (see docs/candystore-integration.md). Override with
    CANDYSTORE_URL only when pointing at a non-default installation; a
    trailing slash is stripped.
    """
    return os.environ.get("CANDYSTORE_URL", "http://127.0.0.1:8683").rstrip("/")


def normalized(payload: dict) -> dict:
    """Preserve native fields while making the behavioral input portable."""
    data = dict(payload)
    args = value(payload, "tool_input", "toolInput", "toolArgs", "arguments", "args", "toolCall.args", "tool_call.arguments", default={})
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {"patch": args} if "*** Begin Patch" in args else {"command": args}
    data["tool_input"] = args if isinstance(args, dict) else {}
    data["tool_name"] = value(payload, "tool_name", "toolName", "tool", "toolCall.name", "tool_call.name")
    data["prompt"] = value(payload, "prompt", "message", "user_message", "userMessage", "input", default="")
    if not isinstance(data["prompt"], str):
        data["prompt"] = ""
    session = value(payload, "session_id", "sessionId", "session.id", "thread_id", "threadId", "conversationId")
    data["session_id"] = str(session) if session else ""
    data["cwd"] = value(payload, "cwd", "workingDirectory", "working_directory", "workspace_dir", default=os.getcwd())
    if payload.get("workspacePaths") and isinstance(payload["workspacePaths"], list):
        data["cwd"] = payload["workspacePaths"][0]
    data["transcript_path"] = value(payload, "transcript_path", "transcriptPath", default="")
    # Gemini CLI's AfterAgent names the final answer `prompt_response`.
    data["last_assistant_message"] = value(payload, "last_assistant_message", "assistant_response", "response",
                                           "prompt_response", default="")
    data["hook_event_name"] = os.environ.get("BB_HOOK_NATIVE", str(payload.get("hook_event_name", "")))
    return data


def context_output(text: str, cli: str, native: str) -> str:
    if not text.strip():
        return ""
    if cli in {"claude", "codex", "gemini"}:
        return json.dumps({"hookSpecificOutput": {"hookEventName": native, "additionalContext": text}}, ensure_ascii=False)
    if cli == "copilot":
        return json.dumps({"additionalContext": text}, ensure_ascii=False)
    if cli == "antigravity":
        return json.dumps({"injectSteps": [{"ephemeralMessage": text}]}, ensure_ascii=False)
    if cli == "hermes":
        # Hermes json.loads() every hook's stdout (agent/shell_hooks.py) and
        # keeps only {"context": "..."}; anything unparseable is logged and
        # dropped. Plain text here was silently discarded, never injected.
        return json.dumps({"context": text}, ensure_ascii=False)
    # Kimi treats successful stdout as context; OpenCode's native bridge adds
    # it to its message parts.
    return text


def repository(cwd: Path | None = None) -> Path | None:
    try:
        process = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                                 capture_output=True, text=True, timeout=1)
        return Path(process.stdout.strip()) if process.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def disabled(concern: str, cli: str) -> bool:
    root = repository() or Path.cwd()
    try:
        config = json.loads((root / ".agents/local.json").read_text()).get("hooks", {})
    except (OSError, ValueError, AttributeError):
        return False
    identifiers = {concern, ALIASES.get(concern, concern)}
    return bool(identifiers.intersection(config.get("disabled", []))) or cli in config.get("disabled_agents", [])


def executable(name: str) -> str | None:
    path = Path(name).expanduser()
    if "/" in name:
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    return shutil.which(name)


def invoke(command: list[str], payload: dict, *, context: bool = False,
           timeout: float = 10, environment: dict[str, str] | None = None,
           child_diagnostics: bool = False) -> dict:
    def outcome(status, reason, stdout="", exit_code=0, *, state="not_started", code=None):
        output = result(status, reason, stdout, exit_code)
        if child_diagnostics:
            output["_hook_hub"].update(child_state=state, child_exit_code=code,
                                       failure_category="unknown" if status == "failed" else None)
        return output

    binary = executable(command[0])
    if not binary:
        return outcome("skipped", "handler_binary_missing")
    try:
        process = subprocess.run([binary, *command[1:]],
                                 input=json.dumps(payload).encode("utf-8") if child_diagnostics else json.dumps(payload),
                                 capture_output=True, timeout=timeout,
                                 **({} if child_diagnostics else {"text": True, "errors": "replace"}),
                                 env=environment or os.environ.copy())
    except subprocess.TimeoutExpired:
        return outcome("failed", "handler_deadline_exceeded", exit_code=1, state="wrapper_deadline")
    except OSError:
        return outcome("failed", "handler_spawn_failed", exit_code=1, state="spawn_failed")
    if child_diagnostics:
        # Only the measured returncode is exit evidence. Do not trust a child's
        # nested hub metadata, stderr, or a failure code 2 as native blocking.
        return outcome("failed" if process.returncode else "succeeded",
                       "handler_exit_nonzero" if process.returncode else "handler_completed",
                       process.stdout if context else "", 1 if process.returncode else 0,
                       state="terminated" if process.returncode < 0 else "exited", code=process.returncode)
    if process.returncode:
        return result("failed", "handler_exit_nonzero", process.stdout if context else "", process.returncode)
    try:
        nested = json.loads(process.stdout)
        if isinstance(nested, dict) and isinstance(nested.get("_hook_hub"), dict):
            return nested
    except ValueError:
        pass
    # Older PJ launchers fail open after printing a diagnostic. Preserve their
    # session semantics without misreporting that diagnostic as successful work.
    if "project-notebook" in " ".join(command) and any(word in process.stderr.lower() for word in ("failed open", "skipped;", "timed out")):
        return result("failed", "notebook_handler_failed_open", exit_code=1)
    return result("succeeded", "handler_completed", process.stdout if context else "")


CANDYSTORE_OUTCOME_MAX_BYTES = 1 << 20


def decode_candystore_outcome(raw: bytes | str) -> dict:
    """Decode the flat private protocol, never diagnostic text or partial JSON."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="strict")
    if not isinstance(raw, bytes) or len(raw) > CANDYSTORE_OUTCOME_MAX_BYTES:
        raise ValueError("invalid_candystore_outcome")
    text = raw.decode("utf-8", errors="strict")
    # Every supported outcome is a flat string-valued object. Reject nested
    # containers before json.loads can recurse, ignoring brackets inside strings.
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > 1:
                raise ValueError("invalid_candystore_outcome")
        elif char in "]}":
            depth -= 1

    def unique_strings(pairs):
        outcome = {}
        for key, value in pairs:
            if key in outcome or not isinstance(value, str):
                raise ValueError("invalid_candystore_outcome")
            # JSON escapes can encode lone surrogates even in strictly decoded
            # UTF-8. Reject them before native-context serialization/printing.
            key.encode("utf-8", errors="strict")
            value.encode("utf-8", errors="strict")
            outcome[key] = value
        return outcome

    outcome = json.loads(text, object_pairs_hook=unique_strings)
    if not isinstance(outcome, dict):
        raise ValueError("invalid_candystore_outcome")
    return outcome


def candystore_outcome(output: dict, cli: str, native: str) -> dict:
    """Accept only the private CLI contract, never stderr or nested hub metadata."""
    meta = output["_hook_hub"]
    evidence = {key: meta[key] for key in ("child_state", "child_exit_code", "failure_category") if key in meta}

    def finish(status, reason, stdout="", category=None):
        response = result(status, reason, stdout, 1 if status == "failed" else 0)
        response["_hook_hub"].update(evidence)
        if evidence:
            response["_hook_hub"]["failure_category"] = category
        return response

    try:
        outcome = decode_candystore_outcome(output["stdout"])
    except (ValueError, TypeError, RecursionError):
        # Keep parser failure local: invoke already captured the real exit.
        outcome = None
    if meta["status"] != "succeeded":
        category = "unknown"
        # Legacy CLI errors have no structured failure. They remain unknown.
        # Even a valid-looking stderr JSON is never a protocol message.
        if (meta.get("child_state") == "exited"
                and isinstance(outcome, dict)
                and set(outcome) == {"status", "failure_category"}
                and outcome.get("status") == "failed"
                and isinstance(outcome.get("failure_category"), str)
                and outcome["failure_category"] in FAILURE_CATEGORIES):
            category = outcome["failure_category"]
        return finish(meta["status"], meta["reason"], category=category if meta["status"] == "failed" else None)
    if isinstance(outcome, dict):
        if outcome.get("status") == "skipped" and isinstance(outcome.get("reason"), str) and outcome["reason"] in {"no_project", "no_history"} and set(outcome) == {"status", "reason"}:
            return finish("skipped", outcome["reason"])
        if outcome.get("status") == "succeeded" and set(outcome) == {"status", "context"} and isinstance(outcome.get("context"), str) and outcome["context"].strip():
            return finish("succeeded", "handler_completed", context_output(outcome["context"], cli, native))
    return finish("failed", "handler_invalid_outcome", category="malformed_response")


def file_edits(payload: dict) -> list[tuple[str, str]]:
    args = payload.get("tool_input", {})
    if not isinstance(args, dict):
        return []
    path = value(args, "file_path", "path", "absolute_path", "target_file", "TargetFile")
    content = value(args, "new_string", "content", "new_content", "replacement", "ReplacementContent")
    edits: list[tuple[str, str]] = []
    if path:
        edits.append((str(path), str(content)))
    patch = value(args, "patch", "input", "patch_text")
    if not patch:
        patch = value(payload, "patch")
    if isinstance(patch, str):
        current = ""
        lines: list[str] = []
        for line in patch.splitlines():
            match = re.match(r"\*\*\* (?:Add|Update|Delete) File: (.+)$", line)
            if match:
                if current:
                    edits.append((current, "\n".join(lines)))
                current, lines = match.group(1), []
            elif current and line.startswith("+") and not line.startswith("+++"):
                lines.append(line[1:])
        if current:
            edits.append((current, "\n".join(lines)))
    return list(dict.fromkeys(edits))


def orca(payload: dict, cli: str, native: str) -> dict:
    if not (os.environ.get("ORCA_PANE_KEY") or os.environ.get("ORCA_AGENT_PANE")):
        return result("skipped", "not_an_orca_pane")
    # Keep Orca's wire protocol, endpoint refresh, identity and offline spool
    # semantics in its own adapters. Only their native registrations retire.
    if cli in {"claude", "codex", "copilot", "kimi", "gemini", "antigravity"}:
        from orca_retirement import PROTECTED, COPILOT_NATIVE, direct_owner_present
        if native in PROTECTED.get(cli, set()) or (
            os.environ.get("BB_HOOK_ORCA_DIRECT_OWNER") == "1" if "BB_HOOK_ORCA_DIRECT_OWNER" in os.environ
            else direct_owner_present(Path.home(), cli, native)
        ):
            return result("skipped", "orca_direct_owner_retained")
        script = Path.home() / ".orca/agent-hooks" / f"{cli}-hook.sh"
        if not script.is_file() or not os.access(script, os.X_OK):
            return result("failed", "orca_adapter_missing", exit_code=1)
        environment = os.environ.copy()
        environment["ORCA_HOOK_AGENT_PID"] = environment.get("BB_HOOK_AGENT_PID", "")
        environment["ORCA_AGENT_LAUNCH_TOKEN"] = environment.get("ORCA_AGENT_LAUNCH_TOKEN") or environment.get("ORCA_AGENT_LAUNCH", "")
        environment["ORCA_PANE_KEY"] = environment.get("ORCA_PANE_KEY") or environment.get("ORCA_AGENT_PANE", "")
        event = COPILOT_NATIVE.get(native, native) if cli == "copilot" else native
        environment["ORCA_COPILOT_HOOK_EVENT"] = event
        environment["ORCA_ANTIGRAVITY_EVENT"] = native
        response = invoke(["/bin/sh", str(script)], dict(payload, hook_event_name=event),
                          timeout=2, environment=environment)
        if response["_hook_hub"]["status"] == "succeeded":
            response["_hook_hub"]["reason"] = "orca_adapter_completed"
        # A zero exit is fail-open, not proof of HTTP delivery: the adapter may
        # have spooled the event. Never expose its passive stdout as context.
        return response
    environment = os.environ.copy()
    endpoint = environment.get("ORCA_AGENT_HOOK_ENDPOINT")
    if endpoint:
        try:
            for line in Path(endpoint).read_text().splitlines():
                if line.startswith("export "):
                    line = line[7:]
                if line.startswith("set "):
                    line = line[4:]
                key, separator, raw = line.partition("=")
                if separator and key in {"ORCA_AGENT_HOOK_PORT", "ORCA_AGENT_HOOK_TOKEN"}:
                    words = shlex.split(raw)
                    if words:
                        environment[key] = words[0]
        except (OSError, ValueError):
            return result("failed", "orca_endpoint_unreadable", exit_code=1)
    if not environment.get("ORCA_PANE_KEY"):
        return result("skipped", "not_an_orca_pane")
    port, token = environment.get("ORCA_AGENT_HOOK_PORT", ""), environment.get("ORCA_AGENT_HOOK_TOKEN", "")
    if not port.isdigit() or not token:
        return result("skipped", "orca_endpoint_unavailable")
    # All supported Orca endpoint adapters consume the native event name in
    # the payload. Hermes uses JSON; shell-client endpoints use form fields.
    native_payload = dict(payload, hook_event_name=native)
    body = {"paneKey": environment["ORCA_PANE_KEY"], "tabId": environment.get("ORCA_TAB_ID", ""),
            "launchToken": environment.get("ORCA_AGENT_LAUNCH_TOKEN", ""),
            "worktreeId": environment.get("ORCA_WORKTREE_ID", ""),
            "env": environment.get("ORCA_AGENT_HOOK_ENV", ""),
            "version": environment.get("ORCA_AGENT_HOOK_VERSION", "")}
    if cli == "hermes":
        body["payload"] = native_payload
        data = json.dumps(body).encode()
        content_type = "application/json"
    else:
        body["payload"] = json.dumps(native_payload)
        data = urllib.parse.urlencode(body).encode()
        content_type = "application/x-www-form-urlencoded"
    request = urllib.request.Request(f"http://127.0.0.1:{port}/hook/{cli}", data=data,
        headers={"Content-Type": content_type, "X-Orca-Agent-Hook-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=1.5) as response:
            if not 200 <= response.status < 300:
                return result("failed", "orca_http_rejected", exit_code=1)
    except (OSError, urllib.error.URLError):
        return result("failed", "orca_http_failed", exit_code=1)
    return result("succeeded", "orca_status_delivered")


def dispatch(concern: str, raw: dict) -> dict:
    cli = os.environ.get("BB_HOOK_CLI", "unknown")
    native = os.environ.get("BB_HOOK_NATIVE", "")
    role = os.environ.get("BB_HOOK_ROLE", "")
    if disabled(concern, cli):
        return result("skipped", "project_disabled")
    payload = normalized(raw)
    if concern == "candystore-context":
        if os.environ.get("CANDYSTORE_CONTEXT", "1").lower() in {"0", "off", "false"}:
            return result("skipped", "context_disabled")
        if cli == "hermes" and (
            native != "pre_llm_call"
            or value(raw, "is_first_turn", "extra.is_first_turn", default=False) is not True
        ):
            return result("skipped", "not_first_turn")
        if cli == "antigravity" and raw.get("invocationNum", 1) not in (1, "1"):
            return result("skipped", "not_first_invocation")
        if cli == "kimi":
            if native != "UserPromptSubmit":
                return result("skipped", "not_first_prompt")
            if not payload["session_id"]:
                return result("skipped", "session_identity_missing")
            state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
            markers = state / "33god/hook-hub/context-started"
            markers.mkdir(mode=0o700, parents=True, exist_ok=True)
            key = hashlib.sha256(f"{cli}:{payload['session_id']}".encode()).hexdigest()
            try:
                descriptor = os.open(markers / key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return result("skipped", "context_already_requested")
            os.close(descriptor)
        command = [str(Path.home() / ".local/bin/candystore"), "context", "latest",
                   "--cwd", str(payload["cwd"]), "--timeout", "4", "--hook-outcome"]
        session_id = payload["session_id"]
        try:
            # Claude Code's hook payload carries the session ID under its own
            # project naming (claude-...). Session capture stores the un-prefixed
            # UUID as the CloudEvent correlationid; the CLI's native expression
            # sees neither, so without this the current session tops the briefing
            # that exists to exclude it. Verify the mapping exists before
            # stripping the prefix: a tool result (the UUID is itself a
            # correlationid) is the one consumer that could hold it.
            base = session_id.removeprefix("claude-")
            with urllib.request.urlopen(
                f"{candystore_base()}/events/{urllib.parse.quote(base)}/raw", timeout=0.5
            ) as response:
                if response.status == 200:
                    session_id = base
        except (OSError, ValueError, urllib.error.URLError):
            pass
        if session_id:
            command.extend(["--exclude-session", session_id])
        output = invoke(command, payload, context=True, timeout=4.5, child_diagnostics=True)
        return candystore_outcome(output, cli, native)
    if concern == "car-desk-context":
        # HOLOC-80: what Jarad said to this agent from the car (the fast desk's turns) reaches every session of it.
        if os.environ.get("CAR_DESK_CONTEXT", "1").lower() in {"0", "off", "false"}:
            return result("skipped", "context_disabled")
        if cli != "hermes" or native != "pre_llm_call":
            return result("skipped", "not_a_hermes_turn")
        from desk_context import build, identity
        reason, text = build(*identity(raw))
        if not text:
            return result("skipped", reason)
        return result("succeeded", reason, context_output(text, cli, native))
    if concern in {"ticket-intake", "ticket-intake-line"}:
        # BB-103..105: Krebs hears about every counted turn and decides which ticket the session works on.
        from ticket_intake import handle as ticket_intake
        return ticket_intake(concern, raw, cli, native)
    if concern == "seat-voice":
        # I-17 phase 1: the reply to a prompt Jarad typed is spoken in his project PM's voice at his current seat.
        # Decides and hands off to a detached worker; never waits (seat_voice.py has the gates and the debounce).
        if cli != "claude":
            return result("skipped", "not_claude")
        from seat_voice import handle as seat_voice
        return seat_voice(raw, payload)
    if concern.startswith("hindsight-"):
        from hindsight import dispatch as memory_dispatch
        return memory_dispatch(concern, payload, cli, native)
    if concern == "crank-tag":
        from hindsight import clean_query
        if not CRANK_PROMPT.match(clean_query(payload["prompt"])):
            return result("skipped", "not_a_crank_prompt")
        return result("succeeded", "crank_prompt_noted", context_output(CRANK_NOTE, cli, native))
    if concern == "skill-reminder":
        if cli == "antigravity" and int(raw.get("invocationNum", 1) or 1) > 1:
            return result("skipped", "not_first_invocation")
        out = invoke(["~/.agents/hooks/reminder-for-skill-check.sh"], payload, context=True, timeout=0.5)
        out["stdout"] = context_output(out["stdout"], cli, native)
        return out
    if concern == "skill-lint":
        paths = [Path(path).expanduser() for path, _ in file_edits(payload)
                 if re.search(r"(?:^|/)\.agents/skills/[^/]+/SKILL\.md$", path)]
        if not paths:
            return result("skipped", "no_skill_manifest_edited")
        command = [sys.executable, str(Path.home() / ".agents/hooks/lint-skills.py"), "--quiet", *map(str, paths)]
        return invoke(command, payload, timeout=3)
    if concern == "orca-status":
        return orca(raw, cli, native)
    if concern == "nanoleaf":
        event = {"session_start": "session-start", "session_end": "session-end", "prompt_submit": "prompt-submit", "turn_completed": "turn-end",
                 "subagent_start": "subagent-start", "subagent_stop": "subagent-stop", "tool_failed": "tool-failure"}.get(role)
        event = event or {"Notification": "notification", "PermissionRequest": "permission-request",
                          "StopFailure": "error", "PostToolUseFailure": "tool-failure"}.get(native)
        return invoke(["~/.local/bin/nlp", "hook", event], payload, timeout=2) if event else result("skipped", "no_panel_transition")
    if concern == "claude-notify":
        return invoke(["claude-notify"], payload, timeout=5)
    if concern == "zellij-notify":
        if not os.environ.get("ZELLIJ_SESSION_NAME") or not os.environ.get("ZELLIJ_PANE_ID"):
            return result("skipped", "not_a_zellij_pane")
        action = "--clear" if role == "prompt_submit" else "attention"
        return invoke(["~/.config/zellij/scripts/zellij-notify", action], payload, timeout=1)
    if concern.startswith("project-notebook-"):
        supported_clis = {"claude", "gemini", "antigravity", "codex", "opencode", "kimi", "hermes"}
        if cli not in supported_clis:
            return result("skipped", "notebook_cli_unsupported")
        if repository(Path(payload["cwd"])) is None:
            return result("skipped", "not_a_git_repository")
        event = "start" if concern.endswith("start") else "end"
        environment = os.environ.copy()
        environment["PJ_HOOK_OWNER"] = "project-notebook.v1"
        environment["PJ_HOOK_FROM_HUB"] = "1"
        payload_copy = payload.copy()
        if "client_name" not in payload_copy or not payload_copy["client_name"]:
            payload_copy["client_name"] = cli
        out = invoke([f"~/.agents/skills/project-notebook/hooks/session-{event}.sh"], payload_copy,
                     context=event == "start", timeout=4, environment=environment)
        if event == "start" and out.get("stdout"):
            out["stdout"] = context_output(out["stdout"], cli, native)
        return out
    if concern.startswith("codegraph-"):
        root = repository()
        if not root or not (root / ".codegraph").is_dir():
            return result("skipped", "repository_not_indexed")
        action = "prompt-hook" if concern.endswith("prompt") else "sync"
        output = invoke(["codegraph", action], payload, context=action == "prompt-hook", timeout=2)
        if output["stdout"]:
            output["stdout"] = context_output(output["stdout"], cli, native)
        return output
    if concern.startswith("code-review-graph-"):
        root = repository()
        if not root or not (root / ".code-review-graph").is_dir():
            return result("skipped", "repository_not_indexed")
        action = concern.removeprefix("code-review-graph-")
        if action == "before-commit":
            if not re.match(r"^\s*git\s+commit\b", str(payload.get("tool_input", {}).get("command", ""))):
                return result("skipped", "not_a_git_commit")
            command = ["code-review-graph", "detect-changes", "--brief"]
        else:
            command = ["code-review-graph", action]
            if action == "update":
                command.append("--skip-flows")
        output = invoke([*command, "--repo", str(root)], payload, context=action != "update", timeout=30)
        if output["stdout"]:
            output["stdout"] = context_output(output["stdout"], cli, native)
        return output
    if concern == "merge-forward":
        root = repository()
        if not root:
            return result("skipped", "not_a_git_repository")
        # A repo extension must opt in by owning its worker; never tune the
        # global base skill as a side effect of an arbitrary project's session.
        worker = root / ".agents/skills/33god-merge-forward/scripts/rebalance.py"
        if not worker.is_file():
            return result("skipped", "repository_has_no_merge_forward_tuner")
        environment = os.environ.copy()
        environment["GOD_MERGE_FORWARD_REBALANCE"] = "1"
        return invoke([sys.executable, str(worker), "--client", cli, "--stdin", "--hub"], payload,
                      context=True, timeout=900, environment=environment)
    if concern == "git-checkpoint":
        from dependencies import git_checkpoint_command
        root = repository()
        if root is None:
            return result("skipped", "not_a_git_repository")
        if root == Path.home() / "code/intelliforia":
            return result("skipped", "project_checkpoint_opt_out")
        return invoke([git_checkpoint_command(), str(root)], payload, timeout=120)
    return result("failed", "unknown_concern", exit_code=1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("concern")
    args = parser.parse_args()
    try:
        raw = json.loads(sys.stdin.read() or "{}")
        output = dispatch(args.concern, raw if isinstance(raw, dict) else {})
    except Exception:
        output = result("failed", "handler_exception", exit_code=1)
        if args.concern == "candystore-context":
            output["_hook_hub"].update(child_state="unknown", child_exit_code=None, failure_category="unknown")
    if args.concern == "candystore-context" and "child_state" not in output["_hook_hub"]:
        output["_hook_hub"].update(child_state="not_started", child_exit_code=None, failure_category=None)
    print(json.dumps(output, ensure_ascii=False))
    return 0  # The structured result carries failures; the hub fails open.


if __name__ == "__main__":
    raise SystemExit(main())
