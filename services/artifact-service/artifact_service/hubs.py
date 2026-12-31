"""The day and project hub pages (story 1.5). Stdlib only.

``render_day`` / ``render_project`` are the canonical hub renderer: the ``PAGE`` template, rows, sort and
meta text. Their output is pinned by the golden fixtures under ``tests/fixtures/hubs`` (they matched the
legacy ``publish.py`` render until story 5.5 deleted it).

A listing row is ``{"key": <relative to the listed prefix>, "lastModified": <mc form>}``. The mc form
is Go RFC 3339 with nanoseconds, in the local time zone, trailing fraction zeros stripped, ``Z`` for
UTC (``2026-11-21T14:33:36.22-05:00``). The page shows ``lastModified[11:16]`` and rows sort by the
raw string, so ``mc_time`` has to reproduce mc exactly.

``StoreHubs`` works over any store that lists objects (``list_objects``) and puts them (``put``): it
serves every project and every producer. The hub token is the secret suffix of every index page; it
never leaves this module (not in ``Settings``, logs or errors).
"""
from __future__ import annotations

import html
import re
import urllib.parse
from datetime import datetime, tzinfo
from typing import Any, Mapping

from .contract import CommandView, content_type_for

__all__ = [
    "HUB_TOKEN_ENV",
    "HUB_TOKEN_RE",
    "PAGE",
    "HubConfigError",
    "StoreHubs",
    "check_token",
    "mc_time",
    "render_day",
    "render_project",
]

HUB_TOKEN_ENV = "ARTIFACT_SERVICE_HUB_TOKEN"
HUB_TOKEN_RE = re.compile(r"[0-9a-f]{12,64}")
HUB_BUCKET = "projects"
HUB_HOST = "minio-projects"
_HUB_KEY = re.compile(r"([^/]+)/(?:(\d{4}-\d{2}-\d{2})/)?(index-[0-9a-f]{12,64}\.html)")
HTML_TYPE = content_type_for("text/html")

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><link rel="icon" href="data:,">
<style>
:root{{--bg:#f6f5f1;--fg:#1d1c1a;--mute:#6b6861;--line:#dedbd3;--accent:#c2410c;color-scheme:light}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151412;--fg:#ecebe6;--mute:#9c988f;--line:#2e2c28;--accent:#fb923c;color-scheme:dark}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 ui-sans-serif,system-ui,sans-serif}}
main{{max-width:760px;margin:0 auto;padding:40px max(16px,env(safe-area-inset-left,0px)) 64px}}
h1{{font-size:22px;margin:0 0 4px}} p.sub{{color:var(--mute);margin:0 0 28px;font-size:13px}}
a{{color:inherit;text-decoration:none}} ul{{list-style:none;margin:0;padding:0;border-top:1px solid var(--line)}}
li a{{display:flex;justify-content:space-between;gap:16px;padding:12px 2px;border-bottom:1px solid var(--line)}}
li a:hover .n{{color:var(--accent)}} .n{{font-weight:600;overflow-wrap:anywhere}}
.m{{color:var(--mute);font:12px/1.9 ui-monospace,SFMono-Regular,Menlo,monospace;white-space:nowrap}}
nav{{font-size:13px;margin-bottom:20px}} nav a{{color:var(--accent)}}
</style></head><body><main>{nav}<h1>{heading}</h1><p class="sub">{sub}</p><ul>{rows}</ul></main></body></html>
"""


class HubConfigError(Exception):
    """The hub token is missing or malformed. Permanent; the message never carries the value."""


def check_token(raw: str | None) -> str:
    """The hub token, or ``HubConfigError`` naming the env var (never the value)."""
    token = (raw or "").strip()
    if not token:
        raise HubConfigError(
            f"real storage needs {HUB_TOKEN_ENV} (op:// ref in "
            "ops/systemd/artifact-service/artifact-service.env.op, resolved by `op run`)"
        )
    if not HUB_TOKEN_RE.fullmatch(token):
        raise HubConfigError(f"{HUB_TOKEN_ENV} must be 12-64 lowercase hex characters")
    return token


def mc_time(moment: datetime, tz: tzinfo | None = None) -> str:
    """``moment`` as mc prints ``lastModified``: local zone, fraction trimmed, ``Z`` for UTC."""
    local = moment.astimezone(tz)  # tz None -> the system zone (EST/EDT on big-chungus)
    frac = f"{local.microsecond:06d}".rstrip("0")
    off = "Z" if not local.utcoffset() else local.strftime("%z")[:3] + ":" + local.strftime("%z")[3:]
    return local.strftime("%Y-%m-%dT%H:%M:%S") + (f".{frac}" if frac else "") + off


def render_day(project: str, day: str, hub: str, rows: list[Mapping[str, Any]]) -> bytes:
    """The day index. ``rows`` lists ``<project>/<day>/`` (keys relative to it); ``hub`` is the
    ``index-<token>.html`` file name."""
    day_rows: dict[str, dict] = {}
    for row in rows:
        rel = row.get("key", "")
        parts = rel.split("/", 1)
        if len(parts) < 2:
            continue  # the day's own index page
        name, inner = parts
        info = day_rows.setdefault(name, {"files": [], "time": ""})
        info["files"].append(inner)
        info["time"] = max(info["time"], row.get("lastModified", ""))
    items = []
    for name in sorted(day_rows, key=lambda n: day_rows[n]["time"], reverse=True):
        files = day_rows[name]["files"]
        entry = next((f for f in ("index.html", "index.htm") if f in files), None)
        entry = entry or next((f for f in sorted(files) if f.endswith((".html", ".htm"))), sorted(files)[0])
        when = day_rows[name]["time"][11:16]
        meta = f"{len(files)} file{'s' if len(files) != 1 else ''} · {when}" if when else f"{len(files)} files"
        href = html.escape(urllib.parse.quote(name, safe="") + "/" + urllib.parse.quote(entry, safe="/"))
        items.append(f'<li><a href="{href}"><span class="n">'
                     f'{html.escape(name)}</span><span class="m">{html.escape(meta)}</span></a></li>')
    return PAGE.format(title=f"{project} · {day}", heading=html.escape(day),
                       sub=f"{len(items)} artifact{'s' if len(items) != 1 else ''} in {html.escape(project)}",
                       nav=f'<nav><a href="../{hub}">&larr; all dates</a></nav>',
                       rows="".join(items)).encode()


def render_project(project: str, hub: str, rows: list[Mapping[str, Any]]) -> bytes:
    """The project index. ``rows`` lists ``<project>/`` (keys relative to it)."""
    days: dict[str, set] = {}
    for row in rows:
        rel = row.get("key", "")
        m = re.match(r"(\d{4}-\d{2}-\d{2})/([^/]+)/", rel)
        if m:
            days.setdefault(m.group(1), set()).add(m.group(2))
    out = []
    for d in sorted(days, reverse=True):
        n = len(days[d])
        out.append(f'<li><a href="{d}/{hub}"><span class="n">{d}</span>'
                   f'<span class="m">{n} artifact{"s" if n != 1 else ""}</span></a></li>')
    return PAGE.format(title=f"{project} artifacts", heading=html.escape(project),
                       sub="Artifacts by date", nav="", rows="".join(out)).encode()


class StoreHubs:
    """The ``Hubs`` port over a store with ``list_objects(host, prefix) -> [(key, datetime)]`` and
    ``put(host, key, data, content_type)``. Only ``minio-projects`` hubs exist, and the pipeline
    decides when to call (``options.index``, best effort, serial per project)."""

    def __init__(self, store: Any, hub_token: str, public_base: str, tz: tzinfo | None = None) -> None:
        self._store = store
        self._hub = f"index-{check_token(hub_token)}.html"
        self._base = public_base.rstrip("/")
        self._tz = tz

    def __repr__(self) -> str:  # the token is in the file name: never print it
        return "StoreHubs()"

    def _rows(self, host: str, prefix: str) -> list[dict]:
        return [
            {"key": key[len(prefix):], "lastModified": mc_time(moment, self._tz)}
            for key, moment in self._store.list_objects(host, prefix)
            if key.startswith(prefix)
        ]

    def _url(self, key: str) -> str:
        return f"{self._base}/{HUB_BUCKET}/" + "/".join(urllib.parse.quote(p) for p in key.split("/"))

    def rewrite(self, view: CommandView) -> dict:
        project, day, host = view.slug, view.url_date, view.host
        day_key = f"{project}/{day}/{self._hub}"
        self._store.put(
            host, day_key, render_day(project, day, self._hub, self._rows(host, f"{project}/{day}/")), HTML_TYPE
        )
        project_key = f"{project}/{self._hub}"
        self._store.put(
            host, project_key, render_project(project, self._hub, self._rows(host, f"{project}/")), HTML_TYPE
        )
        return {"date_index_url": self._url(day_key), "project_index_url": self._url(project_key)}

    def retire_stale(self, apply: bool = False) -> dict:
        """After a token rotation: write every hub that exists under another token under the current one,
        then delete the old pages, so the old links stop working. Dry run unless ``apply``. Safe to
        repeat; a page is deleted only once its replacement is written."""
        by_project: dict[str, list[tuple[str, datetime]]] = {}
        stale: list[tuple[str, str | None, str]] = []
        for key, moment in self._store.list_objects(HUB_HOST, ""):
            by_project.setdefault(key.split("/", 1)[0], []).append((key, moment))
            m = _HUB_KEY.fullmatch(key)
            if m and m.group(3) != self._hub:
                stale.append((m.group(1), m.group(2), key))
        targets = sorted({(project, day or "") for project, day, _ in stale})
        for project, day in targets if apply else ():
            prefix = f"{project}/{day}/" if day else f"{project}/"
            rows = [{"key": key[len(prefix):], "lastModified": mc_time(moment, self._tz)}
                    for key, moment in by_project[project] if key.startswith(prefix)]
            page = render_day(project, day, self._hub, rows) if day else render_project(project, self._hub, rows)
            self._store.put(HUB_HOST, prefix + self._hub, page, HTML_TYPE)
        for _, _, key in stale if apply else ():
            self._store.delete(HUB_HOST, key)
        return {"applied": apply, "stale": len(stale), "rewritten": len(targets) if apply else 0,
                "projects": len({p for p, _ in targets})}
