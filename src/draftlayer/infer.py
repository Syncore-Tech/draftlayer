"""Guess a config from a server's tool list, for a person to correct."""

from __future__ import annotations

import json
import re

_VERBS = {
    "get": "get read fetch retrieve show describe",
    "list": "list search find query",
    "create": "create add new insert",
    "update": "update edit modify patch change set rename",
    "delete": "delete remove destroy",
}
_VERB = {word: kind for kind, words in _VERBS.items() for word in words.split()}


def infer(tools: list[dict], command: list[str]) -> str:
    resources: dict[str, list[str]] = {}
    reads, held = [], []
    for spec in tools:
        words = re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", spec["name"]).lower())
        verbs = [(i, _VERB[w]) for i, w in enumerate(words) if w in _VERB]
        if len(verbs) > 1 or {"and", "or", "then"} & set(words):
            verbs = []  # find_and_delete_leads is not a search
        kind = verbs[0][1] if verbs else ""
        if kind in ("get", "list") and (spec.get("annotations") or {}).get("readOnlyHint") is False:
            verbs = []
        named = "_".join(words[verbs[0][0] + 1 :]) if verbs else ""
        noun = _singular(named)
        if kind == "create" and noun != named:
            noun = ""  # several records at once have no single id to stand for them
        properties = spec.get("inputSchema", {}).get("properties", {})
        id_arg = next((p for p in (f"{noun}_id", f"{noun}Id", "id") if p in properties), "")
        if not noun or (kind in ("get", "update", "delete") and not id_arg):
            held.append(spec)
            continue
        entry = {"tool": spec["name"]}
        if kind in ("get", "update", "delete"):
            entry["id_arg"] = id_arg
        others = [p for p in properties if p != id_arg]
        if kind == "update" and len(others) == 1 and properties[others[0]].get("type") == "object":
            entry["patch_arg"] = others[0]
        inline = ", ".join(f"{k} = {json.dumps(v)}" for k, v in entry.items())
        resources.setdefault(noun, []).append((kind, "{ " + inline + " }", spec["name"]))
    lines = [
        "# Written by `draftlayer init` from tool names. Check every line before you use it:",
        "# a tool listed as get, list or read is passed to the real server without review.",
        "",
        "HEAD",
        "",
        "[server]",
        f"command = {json.dumps(command)}",
    ]
    for noun, entries in resources.items():
        kinds = {k for k, _, _ in entries}
        if not kinds & {"create", "update", "delete"}:
            reads += [name for _, _, name in entries]
            continue
        lines += ["", f"[resource.{json.dumps(noun)}]", 'id_field = "id"']
        for kind in ("get", "list", "create", "update", "delete"):
            found = [text for k, text, _ in entries if k == kind]
            if found:
                lines.append(f"{kind} = [{', '.join(found)}]")
    if held:
        lines += ["", "# Not understood, so held for review. If one only reads, add it to `reads`:"]
        for spec in held:
            hint = "  (says it only reads)" if (spec.get("annotations") or {}).get("readOnlyHint") else ""
            lines.append(f"#   {spec['name']}{hint}")
    return "\n".join(lines).replace("HEAD", f"reads = {json.dumps(reads)}") + "\n"


def _singular(noun: str) -> str:
    if noun.endswith("ies"):
        return noun[:-3] + "y"
    if noun.endswith(("sses", "xes", "ches", "shes")):
        return noun[:-2]
    return noun[:-1] if noun.endswith("s") and not noun.endswith("ss") else noun
