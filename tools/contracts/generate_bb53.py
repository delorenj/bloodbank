#!/usr/bin/env python3
"""Reproduce scoped SDKs and audit declarations from canonical schema annotations.

Third-party generators compile schema semantics. This wrapper only bundles local
references into one document, selects annotated BB-53 schemas and writes indexes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urldefrag, urljoin

ROOT = Path(__file__).resolve().parents[2]
DEST = ROOT / "sdk/bb53"


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def generate(dest):
    docs = {}
    paths = {}
    for path in sorted((ROOT / "schemas").rglob("*.json")):
        schema = json.loads(path.read_text())
        docs[schema["$id"]] = schema
        paths[schema["$id"]] = path
    selected = {uri: doc for uri, doc in docs.items() if "x-bb53-requested" in doc}
    assert len(selected) == 29, "BB-53 finite inventory must have 29 entries"
    keys = {uri: "s" + str(i) for i, uri in enumerate(sorted(docs))}
    used = set()

    def bundle(node, base):
        if isinstance(node, list):
            return [bundle(item, base) for item in node]
        if not isinstance(node, dict):
            return node
        result = {}
        for key, value in node.items():
            if key in {"$id", "$schema"}:
                continue
            if key == "$ref":
                uri, fragment = urldefrag(urljoin(base, value))
                used.add(uri)
                result[key] = "#/$defs/" + keys[uri] + fragment
            else:
                result[key] = bundle(value, base)
        # json-schema-to-typescript 15 ignores siblings beside allOf. Express
        # the identical intersection explicitly rather than losing const/data.
        if "allOf" in result and "properties" in result:
            branch = {key: result.pop(key) for key in ("type", "properties", "required", "additionalProperties") if key in result}
            result["allOf"].append(branch)
        return result

    defs = {keys[uri]: bundle(schema, uri) for uri, schema in selected.items()}
    while used - {uri for uri in docs if keys[uri] in defs}:
        for uri in sorted(used.copy()):
            if keys[uri] not in defs:
                defs[keys[uri]] = bundle(docs[uri], uri)
    compiled_input = {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": "BB53Envelope",
                      "anyOf": [{"$ref": "#/$defs/" + keys[uri]} for uri in sorted(selected)], "$defs": defs}
    # No absolute source path or timestamp in generated headers.
    with tempfile.TemporaryDirectory(prefix="bb53-sdk-", dir=os.environ["TMPDIR"]) as scratch:
        scratch = Path(scratch)
        write(scratch / "contracts.json", json.dumps(compiled_input, indent=2) + "\n")
        subprocess.run([
            "uvx", "--from", "datamodel-code-generator==0.35.0", "datamodel-codegen",
            "--input", "contracts.json", "--input-file-type", "jsonschema",
            "--output-model-type", "pydantic_v2.BaseModel", "--target-python-version", "3.12",
            "--use-schema-description", "--use-field-description", "--use-double-quotes", "--use-title-as-name",
            "--enum-field-as-literal", "one", "--disable-timestamp", "--output", "models.py",
        ], cwd=scratch, check=True)
        subprocess.run([
            "npx", "--yes", "--package", "json-schema-to-typescript@15.0.4", "json2ts",
            "--input", "contracts.json", "--output", "types.ts", "--cwd", str(scratch),
            "--bannerComment", "", "--maxItems", "-1",
        ], cwd=scratch, check=True)
        for filename in ("models.py", "types.ts"):
            write(dest / filename, (scratch / filename).read_text())
    inventory = []
    for uri, schema in sorted(selected.items(), key=lambda pair: pair[1]["properties"]["type"]["const"]):
        props = schema["properties"]
        inventory.append({
            "requested": schema["x-bb53-requested"], "type": props["type"]["const"],
            "subject": props["subject"]["const"], "kind": props["kind"]["const"],
            "meaning": schema["description"], "schema": str(paths[uri].relative_to(ROOT)),
            "schema_revision": schema["x-schema-revision"],
            "sha256": hashlib.sha256(paths[uri].read_bytes()).hexdigest(),
            "python_export": schema["title"], "typescript_export": schema["title"],
            **({"adoption": schema["x-bb53-adoption"]} if "x-bb53-adoption" in schema else {}),
        })
    write(dest / "inventory.json", json.dumps(inventory, indent=2) + "\n")
    types = [row["type"] for row in inventory]
    write(dest / "type-constants.json", json.dumps(types, indent=2) + "\n")
    write(dest / "__init__.py", "\"\"\"Generated BB-53 source bindings; not a published package.\"\"\"\n" +
          "from .models import (\n" + "".join("    " + row["python_export"] + ",\n" for row in inventory) + ")\n")
    write(dest / "index.ts", "export type {\n" + "".join("  " + row["typescript_export"] + ",\n" for row in inventory) + '} from "./types";\n')
    print(f"Generated {len(inventory)} schema-derived contracts")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        with tempfile.TemporaryDirectory(prefix="bb53-drift-", dir=os.environ["TMPDIR"]) as scratch:
            dest = Path(scratch)
            generate(dest)
            for file in dest.iterdir():
                assert (DEST / file.name).read_bytes() == file.read_bytes(), f"SDK drift: {file.name}"
        print("SDK drift check passed")
    else:
        generate(DEST)


if __name__ == "__main__":
    main()
