"""Watched targets: TOML files discovered by glob, reloaded when they change.

    [target]
    id = "jane-doe"
    display_name = "Jane Doe"

    [target.handles]
    email = ["jane@example.com"]
    e164 = ["+12155550100"]
    label = ["Jane Doe"]
    platform = ["slack:U0123ABCD", "telegram:123456789"]

    [target.topic]               # optional: watch a KIND of email from any sender, not a person
    subject_any = ["past due", "payment failed"]   # case-insensitive phrases; any one in the subject matches
    except_domains = ["example.org"]  # optional: senders at these domains (or their subdomains) never match
    from_domains = ["example.com"]    # optional: ONLY senders at these domains (or their subdomains) match

    [sink]
    kind = "plane"               # or "notify_only"
    repo = "~/code/some-project" # px binds the board from this repo's .project.json
    state = "Todo"
    labels = ["submitted-by-client"]
    priority = "medium"
    coalesce_hours = 24
    ticket = "auto"              # or "button": file only when the operator taps Create Ticket on the ntfy push
    notify = ["ntfy:<topic>", "earshot:alarm", "telegram:<chat id>", "email:jane@example.com", "ring:+12155550100"]  # ring = ring that phone like an incoming call
    # email = a full copy of the message mailed from the operator's Gmail (gog), subject led by a siren
    # ntfy = an urgent push to the ntfy topic (the loud one: it is sent first)
    # earshot = a spoken line dropped into that earshot channel (an audible alarm: the ring's cooldown and quiet hours)
    earshot_content = false           # true speaks the message too; the earshot bucket is world-readable (README)
    # a SIP device instead of a number: "ring:sip:example-user@sip.telnyx.com"
    ring_cooldown_minutes = 10        # one ring (and one spoken alarm) per burst; default 10
    ring_quiet_hours = "22:00-07:00"  # America/New_York, may wrap midnight; absent = ring any time
"""
from __future__ import annotations

import glob
import os
import re
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .handles import norm_e164, norm_email, normalise_target_handle
from .paths import target_globs

TARGET_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CHANNEL = re.compile(r"^[a-z][a-z0-9_]*:\S+$")
PRIORITIES = {"urgent", "high", "medium", "low", "none"}
# ring:sip:<user>@<host>: a Telnyx credential-connection user, dialled as sip:<user>@sip.telnyx.com.
# Nothing but the two parts: no port, no ;parameters, no ?headers, no spaces, no second @.
SIP_RING = re.compile(r"sip:([A-Za-z0-9._+-]{1,64})@((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63})")
# ntfy:<topic>: ntfy's own topic alphabet and length.
NTFY_TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")
# earshot:<channel>: the earshot CLI's own channel alphabet (lowercase, starts with a letter or digit, 1-32).
EARSHOT_CHANNEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
QUIET_HOURS = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
DEFAULT_RING_COOLDOWN_MINUTES = 10
SINK_KINDS = {"plane", "notify_only"}
# auto: px files or comments when the message arrives. button: nothing is filed until the operator taps the
# "Create Ticket" button the ntfy push carries.
TICKET_MODES = ("auto", "button")
HANDLE_KEYS = ("email", "e164", "label", "platform")
TOPIC_KEYS = ("subject_any", "from_domains", "except_domains")
DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_NON_WORD = re.compile(r"[^\w]+")


class TargetError(ValueError):
    pass


def fold_words(text: str) -> str:
    """Casefold, punctuation to spaces, whitespace collapsed: 'Past-Due!' and 'past due' compare equal.

    Gmail's subject: search is word-tokenised, so the local check that confirms its hits must be too.
    """
    return " ".join(_NON_WORD.sub(" ", text.casefold()).split())


# A reply or forward quotes the alert's own subject; it is a conversation about the news, not news. Our own
# email alerts lead with a siren, so a copy of one bounced back is never a fresh alert either.
_NOT_NEWS = re.compile(r"^\s*(?:(?:re|fw|fwd|aw|sv)\s*(?:\[\d+\])?\s*:|\U0001f6a8)", re.IGNORECASE)


def domain_in(domain: str | None, fence) -> bool:
    """True when the domain is one of the fence's domains or a subdomain of one."""
    return bool(domain) and any(domain == d or domain.endswith("." + d) for d in fence)


def topic_admits(target: "Target", sender_domains) -> bool:
    """Whether the topic target's sender-domain fences let this sender through."""
    sender_domains = [d for d in sender_domains if d]
    if target.except_domains and any(domain_in(d, target.except_domains) for d in sender_domains):
        return False
    if target.from_domains:
        return any(domain_in(d, target.from_domains) for d in sender_domains)
    return True


def subject_phrase(subject: str | None, phrases) -> str | None:
    """The first topic phrase found in the subject, word-aligned; None when there is none, and None for a
    reply/forward (Re:, Fwd:, ...) or one of our own siren-led email alerts."""
    if not subject or not phrases or _NOT_NEWS.match(subject):
        return None
    folded = f" {fold_words(subject)} "
    return next((p for p in phrases if f" {p} " in folded), None)


@dataclass(frozen=True)
class Sink:
    kind: str
    repo: Path | None = None
    state: str | None = None
    labels: tuple[str, ...] = ()
    priority: str | None = None
    coalesce_hours: float = 24.0
    notify: tuple[str, ...] = ()
    ring_cooldown_minutes: int = DEFAULT_RING_COOLDOWN_MINUTES
    # (start, end) in minutes after midnight, America/New_York; end <= start wraps midnight.
    ring_quiet_hours: tuple[int, int] | None = None
    ticket: str = "auto"  # see TICKET_MODES
    # An earshot line says who wrote and how ("Jane Doe texted"). The earshot bucket can be listed and read by
    # anyone, so the message itself is spoken only when the target opts in.
    earshot_content: bool = False


@dataclass(frozen=True)
class Target:
    id: str
    display_name: str
    sink: Sink
    path: Path
    email: frozenset[str] = field(default_factory=frozenset)
    e164: frozenset[str] = field(default_factory=frozenset)
    label: frozenset[str] = field(default_factory=frozenset)
    platform: frozenset[str] = field(default_factory=frozenset)
    # A topic target matches an email from ANY sender whose subject carries one of these phrases
    # (fold_words form, in file order). Empty for a person target.
    subject_any: tuple[str, ...] = ()
    # Sender-domain fences on a topic target: a domain also covers its subdomains. Empty = no fence.
    from_domains: tuple[str, ...] = ()
    except_domains: tuple[str, ...] = ()

    def handles(self, kind: str) -> frozenset[str]:
        return {
            "email": self.email,
            "e164": self.e164,
            "label": self.label,
            "platform_user": self.platform,
            "platform": self.platform,
        }[kind]

    def handle_count(self) -> int:
        return len(self.email) + len(self.e164) + len(self.label) + len(self.platform)


def _strings(value: object, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise TargetError(f"{where} must be a list of strings")
    return value


def _notify_channel(channel: object) -> str:
    if not isinstance(channel, str) or not (channel.startswith("ring:") or CHANNEL.match(channel)):
        raise TargetError("sink.notify entries look like 'ntfy:<topic>', 'earshot:<channel>', 'telegram:<chat id>', 'email:<address>', "
                          "'ring:<E.164 number>' or 'ring:sip:<user>@<host>'")
    if channel.startswith("email:"):
        address = norm_email(channel[len("email:"):])
        if address is None:
            raise TargetError("sink.notify has an email: entry that is not email:<address>")
        return f"email:{address}"
    if channel.startswith("ntfy:") and not NTFY_TOPIC.fullmatch(channel[len("ntfy:"):]):
        raise TargetError("sink.notify has an ntfy: entry that is not ntfy:<topic> (letters, digits, _ and -; 1-64 characters)")
    if channel.startswith("earshot:") and not EARSHOT_CHANNEL.fullmatch(channel[len("earshot:"):]):
        raise TargetError("sink.notify has an earshot: entry that is not earshot:<channel> (lowercase letters, digits, _ and -; "
                          "1-32 characters, starting with a letter or digit)")
    if channel.startswith("ring:sip:"):
        found = SIP_RING.fullmatch(channel[len("ring:"):])
        if not found:
            # Never echo the URI: the user name is personal data.
            raise TargetError("sink.notify has a ring:sip: entry that is not sip:<user>@<host> "
                              "(user letters, digits and . _ + -; a plain hostname; no port, parameters or spaces)")
        return f"ring:sip:{found.group(1)}@{found.group(2).lower()}"
    if channel.startswith("ring:"):  # a number may be written with spaces or dashes; the e164 helper normalises it
        number = norm_e164(channel[len("ring:"):])
        if number is None:
            # Never echo the number: target files hold personal data.
            raise TargetError("sink.notify has a ring: entry that is not an E.164 number (+<country code><digits>)")
        return f"ring:{number}"
    return channel


def parse_quiet_hours(value: object) -> tuple[int, int]:
    """'HH:MM-HH:MM' to (start, end) minutes after midnight. Equal ends are refused: empty or all day is a typo."""
    found = QUIET_HOURS.match(value.strip()) if isinstance(value, str) else None
    if not found:
        raise TargetError("sink.ring_quiet_hours looks like '22:00-07:00' (24-hour HH:MM-HH:MM)")
    a, b, c, d = (int(g) for g in found.groups())
    start, end = a * 60 + b, c * 60 + d
    if start == end:
        raise TargetError("sink.ring_quiet_hours must not start and end at the same minute")
    return start, end


def in_quiet_hours(window: tuple[int, int] | None, minute_of_day: int) -> bool:
    if window is None:
        return False
    start, end = window
    return start <= minute_of_day < end if start < end else (minute_of_day >= start or minute_of_day < end)


def parse_target(document: dict, path: Path) -> Target:
    target = document.get("target")
    if not isinstance(target, dict):
        raise TargetError("missing [target] table")
    target_id = target.get("id")
    if not isinstance(target_id, str) or not TARGET_ID.match(target_id):
        raise TargetError("target.id must be a lowercase slug ([a-z0-9][a-z0-9_-]*)")
    display = target.get("display_name")
    if not isinstance(display, str) or not display.strip():
        raise TargetError("target.display_name is required")
    raw_handles = target.get("handles") or {}
    if not isinstance(raw_handles, dict):
        raise TargetError("[target.handles] must be a table")
    unknown = set(raw_handles) - set(HANDLE_KEYS)
    if unknown:
        raise TargetError(f"unknown handle kinds {sorted(unknown)}; use {list(HANDLE_KEYS)}")
    handles: dict[str, set[str]] = {k: set() for k in HANDLE_KEYS}
    for kind in HANDLE_KEYS:
        for raw in _strings(raw_handles.get(kind), f"target.handles.{kind}"):
            normalised = normalise_target_handle(kind, raw)
            if normalised is None:
                # Never echo the handle itself: target files hold personal data.
                raise TargetError(f"target.handles.{kind} has an entry that is not a valid {kind} handle")
            handles[kind].add(normalised)
    raw_topic = target.get("topic") or {}
    if not isinstance(raw_topic, dict):
        raise TargetError("[target.topic] must be a table")
    unknown = set(raw_topic) - set(TOPIC_KEYS)
    if unknown:
        raise TargetError(f"unknown topic keys {sorted(unknown)}; use {list(TOPIC_KEYS)}")
    subject_any: list[str] = []
    for raw in _strings(raw_topic.get("subject_any"), "target.topic.subject_any"):
        phrase = fold_words(raw)
        # Each phrase is also quoted into a Gmail search, so it must survive that intact.
        if not phrase or '"' in raw:
            raise TargetError("target.topic.subject_any entries must be non-empty phrases without double quotes")
        if phrase not in subject_any:
            subject_any.append(phrase)
    domains: dict[str, list[str]] = {}
    for key in ("from_domains", "except_domains"):
        domains[key] = []
        for raw in _strings(raw_topic.get(key), f"target.topic.{key}"):
            domain = raw.strip().lower().lstrip("@").rstrip(".")
            if not DOMAIN.match(domain):
                raise TargetError(f"target.topic.{key} entries must be plain domains like example.com")
            if domain not in domains[key]:
                domains[key].append(domain)
        if domains[key] and not subject_any:
            raise TargetError(f"target.topic.{key} needs subject_any: it fences a topic, it is not a target on its own")
    if not any(handles.values()) and not subject_any:
        raise TargetError("a target needs at least one handle or a [target.topic] subject_any phrase")

    sink_doc = document.get("sink")
    if not isinstance(sink_doc, dict):
        raise TargetError("missing [sink] table")
    kind = sink_doc.get("kind")
    if kind not in SINK_KINDS:
        raise TargetError(f"sink.kind must be one of {sorted(SINK_KINDS)}")
    notify = tuple(_strings(sink_doc.get("notify"), "sink.notify"))
    notify = tuple(_notify_channel(channel) for channel in notify)
    cooldown = sink_doc.get("ring_cooldown_minutes", DEFAULT_RING_COOLDOWN_MINUTES)
    if isinstance(cooldown, bool) or not isinstance(cooldown, int) or cooldown < 1:
        raise TargetError("sink.ring_cooldown_minutes must be a positive whole number")
    quiet = parse_quiet_hours(sink_doc["ring_quiet_hours"]) if "ring_quiet_hours" in sink_doc else None
    labels = tuple(_strings(sink_doc.get("labels"), "sink.labels"))
    priority = sink_doc.get("priority")
    if priority is not None and priority not in PRIORITIES:
        raise TargetError(f"sink.priority must be one of {sorted(PRIORITIES)}")
    coalesce = sink_doc.get("coalesce_hours", 24)
    if isinstance(coalesce, bool) or not isinstance(coalesce, (int, float)) or coalesce < 0:
        raise TargetError("sink.coalesce_hours must be a number >= 0")
    state = sink_doc.get("state")
    if state is not None and (not isinstance(state, str) or not state.strip()):
        raise TargetError("sink.state must be a state name")
    repo = None
    if kind == "plane":
        raw_repo = sink_doc.get("repo")
        if not isinstance(raw_repo, str) or not raw_repo.strip():
            raise TargetError("a plane sink needs sink.repo (the repo whose .project.json binds the board)")
        repo = Path(os.path.expanduser(raw_repo))
    ticket = sink_doc.get("ticket", "auto")
    if ticket not in TICKET_MODES:
        raise TargetError(f"sink.ticket must be one of {list(TICKET_MODES)}")
    if ticket == "button":
        if kind != "plane":
            raise TargetError("sink.ticket = \"button\" needs kind = \"plane\": a notify_only sink files no ticket")
        if not any(channel.startswith("ntfy:") for channel in notify):
            # Without an ntfy push there is no button to tap, and no ticket would ever be filed.
            raise TargetError("sink.ticket = \"button\" needs an ntfy:<topic> entry in sink.notify: the button rides on that push")
    earshot_content = sink_doc.get("earshot_content", False)
    if not isinstance(earshot_content, bool):
        raise TargetError("sink.earshot_content must be true or false")
    return Target(
        id=target_id,
        display_name=display.strip(),
        path=path,
        email=frozenset(handles["email"]),
        e164=frozenset(handles["e164"]),
        label=frozenset(handles["label"]),
        platform=frozenset(handles["platform"]),
        subject_any=tuple(subject_any),
        from_domains=tuple(domains["from_domains"]),
        except_domains=tuple(domains["except_domains"]),
        sink=Sink(
            kind=kind,
            repo=repo,
            state=state,
            labels=labels,
            priority=priority,
            coalesce_hours=float(coalesce),
            notify=notify,
            ring_cooldown_minutes=cooldown,
            ring_quiet_hours=quiet,
            ticket=ticket,
            earshot_content=earshot_content,
        ),
    )


def _in_linked_worktree(path: Path) -> bool:
    """True for a target file in a temporary `git worktree` copy of a repo. The repo's own checkout holds the
    live one; a copy would be a duplicate id, or silently win over it. A submodule's `.git` file is not one."""
    try:
        return "/worktrees/" in (path.parent.parent / ".git").read_text()
    except (OSError, UnicodeDecodeError):
        return False  # a normal checkout (.git is a directory) or no repo at all


def discover(globs: list[str]) -> list[Path]:
    found: dict[str, Path] = {}
    for pattern in globs:
        for name in glob.glob(os.path.expanduser(pattern.strip())):
            path = Path(name)
            if path.is_file() and not _in_linked_worktree(path):
                found[str(path.resolve())] = path.resolve()
    return [found[k] for k in sorted(found)]


def load_targets(globs: list[str] | None = None) -> tuple[list[Target], list[str]]:
    """(targets, errors). A bad file is reported and skipped, never fatal."""
    targets: list[Target] = []
    errors: list[str] = []
    seen: dict[str, Path] = {}
    for path in discover(globs if globs is not None else target_globs()):
        try:
            with path.open("rb") as handle:
                target = parse_target(tomllib.load(handle), path)
        except (OSError, tomllib.TOMLDecodeError, TargetError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        if target.id in seen:
            errors.append(f"{path}: duplicate target id {target.id!r} (first in {seen[target.id]})")
            continue
        seen[target.id] = path
        targets.append(target)
    return targets, errors


class TargetRegistry:
    """Targets reloaded when the set of files or any mtime changes (checked every recheck_s)."""

    def __init__(self, globs: list[str] | None = None, recheck_s: float = 30.0, log=None):
        self.globs = globs if globs is not None else target_globs()
        self.recheck_s = recheck_s
        self.log = log
        self._signature: tuple | None = None
        self._checked = 0.0
        self.targets: list[Target] = []
        self.errors: list[str] = []
        self.reload()

    def _current_signature(self) -> tuple:
        out = []
        for path in discover(self.globs):
            try:
                stat = path.stat()
            except OSError:
                continue
            out.append((str(path), stat.st_mtime_ns, stat.st_size))
        return tuple(out)

    def reload(self) -> None:
        self._signature = self._current_signature()
        self._checked = time.monotonic()
        self.targets, self.errors = load_targets(self.globs)
        if self.log:
            self.log("targets_loaded", targets=[t.id for t in self.targets], errors=len(self.errors))
            for error in self.errors:
                self.log("target_error", error=error)

    def current(self) -> list[Target]:
        if time.monotonic() - self._checked >= self.recheck_s:
            self._checked = time.monotonic()
            if self._current_signature() != self._signature:
                self.reload()
        return self.targets

    def get(self, target_id: str) -> Target | None:
        return next((t for t in self.current() if t.id == target_id), None)
