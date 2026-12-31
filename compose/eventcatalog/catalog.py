#!/usr/bin/env python3
"""Generate and verify EventCatalog resources from owned schema inventories."""
from __future__ import annotations

import argparse
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SITE = HERE / "site"
MANIFEST = "bloodbank-catalog.json"
SKIP = {".gitkeep", ".eventcatalog-core", "dist", "node_modules", ".astro"}
SAFE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def git_revision(root: Path) -> str:
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()


def inside(root: Path, name: str) -> Path:
    p = (root / name).resolve()
    if not p.is_relative_to(root.resolve()) or not p.is_file():
        raise ValueError(f"missing or unsafe input: {root} / {name}")
    return p


def pointer(document: object, fragment: str, label: str) -> None:
    if not fragment:
        return
    if not fragment.startswith("/"):
        raise ValueError(f"unsupported JSON pointer {label}#{fragment}")
    value = document
    for segment in fragment[1:].split("/"):
        key = unquote(segment).replace("~1", "/").replace("~0", "~")
        try:
            value = value[int(key)] if isinstance(value, list) else value[key]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError(f"missing JSON pointer {label}#{fragment}") from exc


def refs(value: object):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "$ref" and isinstance(child, str):
                yield child
            yield from refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from refs(child)


def schema_closure(root: Path, entry: Path) -> dict[str, bytes]:
    """Copy real schema bytes and validate every relative reference and fragment."""
    root = root.resolve()
    done: dict[str, bytes] = {}
    queue = [entry.resolve()]
    while queue:
        path = queue.pop()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"schema target missing or escapes source: {path}")
        rel = path.relative_to(root).as_posix()
        if rel in done:
            continue
        raw = path.read_bytes()
        doc = json.loads(raw)
        done[rel] = raw
        for ref in refs(doc):
            u = urlsplit(ref)
            if u.scheme or u.netloc or u.query:
                raise ValueError(f"unsupported external schema reference {path}: {ref}")
            target = (path.parent / unquote(u.path)).resolve() if u.path else path
            if not target.is_relative_to(root) or not target.is_file():
                raise ValueError(f"broken schema reference {path}: {ref}")
            pointer(json.loads(target.read_bytes()), u.fragment, str(target))
            if target != path:
                queue.append(target)
    return done


def declared_refs(doc: object, ty: str) -> set[str]:
    found: set[str] = set()
    def visit(obj: object) -> None:
        if isinstance(obj, dict):
            p = obj.get("properties")
            if isinstance(p, dict) and isinstance(p.get("schemaref"), dict):
                value = p["schemaref"].get("const")
                if isinstance(value, str) and value.startswith(ty + ".v"):
                    found.add(value)
            for v in obj.values():
                visit(v)
        elif isinstance(obj, list):
            for v in obj:
                visit(v)
    visit(doc)
    return found


def safe_id(value: str) -> str:
    if not isinstance(value, str) or not SAFE.fullmatch(value):
        raise ValueError(f"invalid catalog identifier: {value!r}")
    return value


def document(id_: str, body: str, schema: str | None = None) -> bytes:
    # EventCatalog's required version is the documentation version, NOT a wire revision.
    header = ["---", f"id: {json.dumps(id_)}", f"name: {json.dumps(id_)}", 'version: "0.0.0"']
    if schema:
        header.append(f"schemaPath: {json.dumps(schema)}")
    return ("\n".join(header + ["---", "", body, ""]) + "\n").encode()


def expected() -> tuple[dict[str, bytes], dict]:
    files: dict[str, bytes] = {}
    rows: list[dict] = []
    sources: dict[str, dict] = {}
    domains: set[str] = set()
    services: set[str] = set()
    used: set[tuple[str, str]] = set()

    def record_source(name: str, repo: Path, paths: dict[str, bytes]) -> None:
        sources[name] = {"revision": git_revision(repo), "files": {k: digest(v) for k, v in sorted(paths.items())}}

    def add(source: str, kind: str, ty: str, domain: str, schema_root: Path,
            schema_path: Path, ref_list: list[str], producer: str | None) -> None:
        safe_id(ty); safe_id(domain)
        if kind not in ("event", "command"):
            raise ValueError(f"unsupported kind {kind}: {ty}")
        pair = (kind, ty)
        if pair in used:
            raise ValueError(f"duplicate catalog pair: {pair}")
        used.add(pair)
        raw = schema_path.read_bytes()
        data = json.loads(raw)
        if data.get("properties", {}).get("type", {}).get("const") != ty:
            raise ValueError(f"type disagrees with schema: {ty} {schema_path}")
        declarations = declared_refs(data, ty)
        if len(set(ref_list)) != len(ref_list) or set(ref_list) != declarations:
            raise ValueError(f"schemarefs disagree with schema: {ty}: inventory={ref_list}, schema={sorted(declarations)}")
        collection = "events" if kind == "event" else "commands"
        prefix = f"{collection}/{ty}"
        tree = schema_closure(schema_root, schema_path)
        schema_rel = schema_path.resolve().relative_to(schema_root.resolve()).as_posix()
        target = f"contracts/{collection}/{ty}/{schema_rel}"
        for rel, content in tree.items():
            files[f"public/contracts/{collection}/{ty}/{rel}"] = content
        source_hashes = sources[source]["files"]
        for rel, content in tree.items():
            source_hashes[rel] = digest(content)
        body = ["## Contract", "", f"Source inventory: `{source}`.", "",
                "Documentation version 0.0.0 is not a wire schema revision.", "",
                "### Declared schema references", ""]
        body.extend(f"- `{ref}`" for ref in sorted(ref_list))
        if not ref_list:
            body.append("No schema reference declared by the source.")
        body.extend(["", f"[Download schema](/{target})"])
        files[f"{prefix}/index.md"] = document(ty, "\n".join(body))
        rows.append({"source": source, "kind": kind, "type": ty, "schemarefs": sorted(ref_list),
                     "page": f"{prefix}/index.md", "schema": f"public/{target}",
                     "schema_sha256": digest(raw)})
        domains.add(domain)
        if producer:
            services.add(safe_id(f"{source}.{producer}"))

    local_root = ROOT / "schemas"
    record_source("bloodbank", ROOT, {})
    for path in sorted((local_root / "bloodbank").rglob("*.json")):
        doc = json.loads(path.read_bytes())
        p = doc["properties"]
        ty = p["type"]["const"]
        kind = p["kind"].get("const")
        if kind is None and p["kind"].get("enum") == ["command", "reply"]:
            kind = "command"  # One command document also describes its reply.
        if kind == "reply" and path.with_name(path.name.removesuffix(".reply.json") + ".json").is_file():
            continue  # Or a second document beside it does; the command has the page.
        domain = "bloodbank." + ty.split(".")[1]
        producer = p.get("producer", {}).get("const")
        add("bloodbank", kind, ty, domain, local_root, path, sorted(declared_refs(doc, ty)), producer)
    config = json.loads((HERE / "inventories.json").read_bytes())
    for item in config["inventories"]:
        name = safe_id(item["id"])
        if name in sources:
            raise ValueError(f"duplicate inventory source: {name}")
        # Resolve default against the primary repository parent, not this worktree's nesting.
        common = Path(subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True).strip())
        default = (common.parent / item["default_path"]).resolve()
        repo = Path(os.environ.get(item["path_env"], str(default))).resolve()
        inventory = inside(repo, item["inventory"])
        base = (repo / item["schema_base"]).resolve()
        if not base.is_relative_to(repo) or not base.is_dir():
            raise ValueError(f"missing or unsafe schema base: {base}")
        raw = inventory.read_bytes()
        inv = json.loads(raw)
        record_source(name, repo, {f"inventory:{item['inventory']}": raw})
        domain = safe_id(inv["catalog"])
        for row in inv["types"]:
            path = inside(base, row["schema"])
            add(name, row["kind"], row["type"], domain, base, path, row["schemarefs"], row.get("producer"))
    for domain in sorted(domains):
        files[f"domains/{domain}/index.md"] = document(domain, "## Scope\n\nContracts in this source domain.")
    for service in sorted(services):
        files[f"services/{service}/index.md"] = document(service, "## Source\n\nProducer identity declared by its source schema or inventory.")
    for name in ("package.json", "package-lock.json", "eventcatalog.config.js"):
        files[name] = (HERE / name).read_bytes()
    sources["bloodbank"]["generator_files"] = {
        name: digest((HERE / name).read_bytes())
        for name in ("catalog.py", "inventories.json", "package.json", "package-lock.json", "eventcatalog.config.js")
    }
    rows.sort(key=lambda r: (r["source"], r["kind"], r["type"]))
    payload = {"format": 1, "sources": sources, "rows": rows,
               "files": {k: digest(v) for k, v in sorted(files.items())}}
    payload["revision"] = "sha256:" + digest(json_bytes(payload))
    files[MANIFEST] = files[f"public/{MANIFEST}"] = json_bytes(payload)
    return files, payload


def actual_files(site: Path) -> set[str]:
    if not site.exists():
        return set()
    return {p.relative_to(site).as_posix() for p in site.rglob("*") if p.is_file()
            and not (set(p.relative_to(site).parts) & SKIP)}


def generate(site: Path, files: dict[str, bytes]) -> None:
    actual = actual_files(site)
    previous: set[str] = set()
    old = site / MANIFEST
    if old.is_file():
        manifest = json.loads(old.read_bytes())
        previous = set(manifest["files"]) | {MANIFEST, f"public/{MANIFEST}"}
    foreign = actual - previous
    if foreign:
        raise ValueError(f"refusing to overwrite unowned output: {sorted(foreign)}")
    for rel in sorted(set(previous) | set(files)):
        path = (site / rel).resolve()
        if not path.is_relative_to(site.resolve()):
            raise ValueError(f"unsafe output path: {rel}")
    for rel in sorted(previous - files.keys()):
        (site / rel).unlink(missing_ok=True)
    for rel, content in files.items():
        path = site / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def check(site: Path, files: dict[str, bytes], manifest: dict) -> None:
    actual = actual_files(site)
    missing = set(files) - actual
    extra = actual - set(files)
    if missing or extra:
        raise ValueError(f"artifact file mismatch: missing={sorted(missing)}, extra={sorted(extra)}")
    for rel, content in files.items():
        if (site / rel).read_bytes() != content:
            raise ValueError(f"artifact content mismatch: {rel}")
    for row in manifest["rows"]:
        page = (site / row["page"]).read_text()
        schema = site / row["schema"]
        if not schema.is_file() or digest(schema.read_bytes()) != row["schema_sha256"]:
            raise ValueError(f"broken schema target: {row['type']}")
        if any(f"`{r}`" not in page for r in row["schemarefs"]):
            raise ValueError(f"missing schema revision: {row['type']}")
    print(json.dumps({"revision": manifest["revision"], "coverage": {s: sum(r["source"] == s for r in manifest["rows"]) for s in manifest["sources"]}, "site": str(site)}, sort_keys=True))


class SchemaLinks(HTMLParser):
    """Collect actual anchors whose visible text identifies the schema download."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str | None, str]] = []
        self.anchor: tuple[str | None, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.anchor = (dict(attrs).get("href"), [])

    def handle_data(self, data: str) -> None:
        if self.anchor is not None:
            self.anchor[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.anchor is not None:
            self.links.append((self.anchor[0], "".join(self.anchor[1]).strip()))
            self.anchor = None


def check_rendered(site: Path, manifest: dict) -> None:
    dist = site / "dist"
    rendered_manifest = dist / MANIFEST
    if not rendered_manifest.is_file() or rendered_manifest.read_bytes() != (site / MANIFEST).read_bytes():
        raise ValueError("rendered catalog revision missing or stale; rebuild")
    for row in manifest["rows"]:
        collection = "events" if row["kind"] == "event" else "commands"
        rendered = dist / "docs" / collection / row["type"] / "0.0.0" / "index.html"
        if not rendered.is_file():
            raise ValueError(f"rendered page missing: {row['kind']} {row['type']}")
        text = rendered.read_text()
        for ref in row["schemarefs"]:
            if ref not in text:
                raise ValueError(f"rendered schema revision missing: {ref}")
        schema_path = Path(row["schema"]).relative_to("public")
        links = SchemaLinks()
        links.feed(text)
        if ("/" + schema_path.as_posix(), "Download schema") not in links.links:
            raise ValueError(f"rendered schema download link missing or incorrect: {row['type']}")
        target = dist / schema_path
        if not target.is_file() or digest(target.read_bytes()) != row["schema_sha256"]:
            raise ValueError(f"rendered schema missing or different: {row['schema']}")
    for rel, expected_hash in manifest["files"].items():
        if rel.startswith("public/contracts/"):
            target = dist / Path(rel).relative_to("public")
            if not target.is_file() or digest(target.read_bytes()) != expected_hash:
                raise ValueError(f"rendered schema dependency missing or different: {rel}")
    print(f"rendered catalog verified: {manifest['revision']} ({len(manifest['rows'])} pages)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("generate", "check", "check-rendered"))
    parser.add_argument("--site", type=Path, default=SITE)
    args = parser.parse_args()
    try:
        files, manifest = expected()
        if args.action == "generate":
            generate(args.site, files)
        check(args.site, files, manifest)
        if args.action == "check-rendered":
            check_rendered(args.site, manifest)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        print(f"eventcatalog: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
