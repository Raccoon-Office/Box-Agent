"""One-shot Monty programs with host-scheduled asynchronous tool calls."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import os
import re
import sys
import tokenize
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .base import EventEmittingTool, ToolInvocationContext, ToolInvocationRejected, ToolResult
from .engine.contracts import PreparedTools, ToolDefinitionView
from .engine.nested import (
    DEFAULT_SHORTCUT, FILE_BODY_FIELDS, SHORTCUTS, ChildReply, ChildToolScope,
    available_shortcuts, child_argument_summary, script_call_signature, script_route,
)

if TYPE_CHECKING:
    from pydantic_monty import AsyncMontySession


MAX_CALLS = 50
_MAX_SLEEP_SECONDS = 10
MAX_OUTPUT_BYTES = 32 * 1024
_NOTICE_BYTES = 256
_HEAD_BYTES = (MAX_OUTPUT_BYTES - _NOTICE_BYTES) * 2 // 5
_TAIL_BYTES = MAX_OUTPUT_BYTES - _HEAD_BYTES


@dataclass(frozen=True)
class _RunCodeDefinition(ToolDefinitionView):
    """Request-only documentation. Keep the original contract for admission checks."""

    shortcuts: tuple[str, ...] = ()
    help_text: str = ""

    @property
    def parameters(self) -> dict[str, Any]:
        params = super().parameters
        code = params["properties"]["code"]
        code["description"] = self.help_text + code["description"]
        return params

    def to_schema(self) -> dict[str, Any]:
        return {**super().to_schema(), "description": self.description, "input_schema": self.parameters}

    def to_openai_schema(self) -> dict[str, Any]:
        schema = super().to_openai_schema()
        schema["function"].update(description=self.description, parameters=self.parameters)
        return schema


def _script_routes(prepared: PreparedTools, names: tuple[str, ...], mode: str) -> dict[str, str]:
    if mode == "coexist" or (mode != "hide_all_eligible" and prepared.validate_call("run_code")):
        return {}
    routes = {}
    for name in names:
        routed = name not in prepared.targets
        target = (prepared.routed_targets if routed else prepared.targets)[name]
        if route := script_route(target, mode, routed=routed, by_name=prepared.routes_by_name):
            routes[name] = route
    if "call_tool" in prepared.targets and mode == "hide_all_eligible":
        for name, target in sorted(prepared.routed_targets.items()):
            if name in names or prepared.validate_routed_call(name):
                continue
            if route := script_route(target, mode, routed=True, by_name=prepared.routes_by_name):
                routes[name] = route
    return routes


def _discovery_view(view: ToolDefinitionView, mode: str, *, by_name: bool) -> ToolDefinitionView:
    # Project both provider schemas without changing the cached original.
    if mode == "coexist" or view.name not in {"tool_search", "call_tool"}:
        return view
    if by_name:
        text = view.description + " Script-only tools require run_code. Follow each result's invocation."
    elif view.name == "tool_search":
        text = ("Search allowed tools by exact tool_names or capability queries. Follow each hit's "
                "invocation on the next model step. Use run_code for script-only tools, never call "
                "them by name or via call_tool. Discovery does not execute tools or grant permission.")
    else:
        text = ("Only for results marked callable_function=call_tool. Use the returned tool_ref "
                "and arguments_json matching input_schema. Script-only tools require run_code.")
    native, openai = view.to_schema(), view.to_openai_schema()
    native["description"] = openai["function"]["description"] = text
    return replace(view, description=text, _schema=native, _openai_schema=openai)


def _range_suffix(prop: dict[str, Any], low_key: str, high_key: str, unit: str = "") -> str:
    low, high = prop.get(low_key), prop.get(high_key)
    if low is not None and high is not None:
        return f"({low}..{high}{unit})"
    if low is not None:
        return f"(>={low}{unit})"
    if high is not None:
        return f"(<={high}{unit})"
    return ""


def _parameter_type(prop: dict[str, Any]) -> str:
    if not isinstance(prop, dict):
        return "any"
    if prop.get("enum"):
        return "|".join(map(repr, prop["enum"]))
    variants = prop.get("anyOf") or prop.get("oneOf")
    if variants:
        return "|".join(_parameter_type(item) for item in variants)
    kind = prop.get("type", "any")
    if isinstance(kind, list):
        return "|".join(_parameter_type({**prop, "type": item}) for item in kind)
    if kind == "array":
        bounds = _range_suffix(prop, "minItems", "maxItems")
        return f"list[{_parameter_type(prop.get('items', {}))}]{bounds}"
    if kind == "object":
        if prop.get("properties"):
            return "{" + ", ".join(_parameter_list(prop)) + "}"
        values = prop.get("additionalProperties")
        if isinstance(values, dict):
            return f"dict[str, {_parameter_type(values)}]" + _range_suffix(prop, "minProperties", "maxProperties")
    if kind in {"integer", "number"}:
        bounds = _range_suffix(prop, "minimum", "maximum")
        for key, sign in (("exclusiveMinimum", ">"), ("exclusiveMaximum", "<")):
            if key in prop:
                bounds += f"({sign}{prop[key]})"
        return kind + bounds
    if kind == "string":
        return f"string{_range_suffix(prop, 'minLength', 'maxLength', ' chars')}"
    if kind == "null":
        return "None"
    return str(kind)


def _parameter_list(schema: dict[str, Any]) -> list[str]:
    required = schema.get("required", ())
    return [_parameter(key, prop, key in required) for key, prop in schema.get("properties", {}).items()]


def _parameter(key: str, prop: dict[str, Any], required: bool) -> str:
    label = key if key.isidentifier() else repr(key)
    hint = f"{label}: {_parameter_type(prop)}"
    if not required:
        hint += "=" + (repr(prop["default"]) if isinstance(prop, dict) and "default" in prop else "?")
    return hint


# Describe the value returned by _child_value, not the direct tool's UI or raw_output.
# Structured results list their useful fields; a result hook can replace them with text.
_SCRIPT_RETURNS = {
    "inspect_images": "{images: list[dict]} | str",
    "read_file": "str | {text: str, has_more: bool|None, next_offset: int|None, "
                 "next_byte_offset: int|None, warning?: str}",
    "glob": "list[str] | {paths: list[str]|None, truncated: bool|None, text?: str} | str",
    "search_files": "str (paths relative to path or matches; may include no-match text, hints or warnings)",
    "web_search": "dict (web: Result.WebResults: list[{Url: str, Title: str, Snippet: str, "
                  "reference_tag?: str}]) | str",
    "web_extract": "str (page text or summary)",
    "bash": "{stdout: str, stderr: str, exit_code: int|None, job_id?: str, status?: str, lifetime?: str} | str",
    "read_email": "{headers: dict[str, str], body: str, body_offset: int, body_char_count: int, "
                  "attachments: list[{index: int, filename: str, content_type: str, content_id: str, size_bytes: int}], "
                  "has_more: bool, next_offset: int|None, source_sha256: str, warnings: list[str]} | str",
    "query_jsonl": "{records: list[{line: int, cursor: str, data: JSON, truncated_fields?: list[str]}], "
                   "page: {returned_records: int, scanned_records: int, has_more: bool, "
                   "next_cursor: str|None, projection_truncated: bool, "
                   "truncated_fields: list[str]}, parse_errors: list[dict], parse_error_count: int} | str",
    "validate_table": "{source_mode: str, data_valid: bool|None, validation_complete: bool|None, "
                      "source_sha256: str, operation_ready?: bool, records?: int, invalid_records?: int, "
                      "error_count?: int, errors?: list[dict], fields?: dict} | str",
    "list_skills": "{skills: list[{skill_name: str, available: bool}], revision: str, total: int, "
                   "next_offset: int|None} | str",
    "read_video": "{frames: list[dict], visual: {status: str, text: str}, has_more: bool, "
                  "next_start_seconds: float|None, limitations: list[str]} | str",
    "memory_managed_read": "{content?: str, version?: str, next_offset?: int|None, has_more?: bool} | str",
    "memory_experience_search": "{observations?: list[{observation_id: str, content: str}], items?: list} | str",
}


def _python_examples(text: str, boolean_args: set[str]) -> str:
    """Translate argument examples, leaving shell commands and receipt fields verbatim."""
    def convert(match: re.Match[str]) -> str:
        prefix, key, operator, value = match.groups()
        if key not in boolean_args:
            return match[0]
        return prefix + key + operator + value.capitalize()

    return re.sub(r"(^|[\s(,`])(\w+)([ \t]*=[ \t]*| is )(true|false)\b", convert, text)


def _script_schema(name: str, schema: dict[str, Any], description: str) -> tuple[dict[str, Any], str]:
    """Project only differences from direct invocation onto a request-local copy."""
    props = dict(schema.get("properties", {}))
    if name == "read_file":
        description = ("Read plain text. Binary and structured documents are rejected. "
                       "Omit offset, limit and byte_offset for the default 256 KiB window. "
                       "Use offset/limit for line paging or byte_offset (even 0) for byte paging.")
        for key, hint in (("offset", "Starting line, 1-based."), ("limit", "Maximum line count."),
                          ("refresh", "Controls direct model context, not the returned page.")):
            if key in props:
                props[key] = {**props[key], "description": hint}
                if key != "refresh":
                    props[key].pop("default", None)
    elif name == "write_file":
        # The script receives a text receipt, not the host's raw next_chunk_index field.
        description = description.replace(
            "the next_chunk_index returned by that successful result", "the next chunk_index in the text receipt"
        )
    elif name == "query_jsonl" and "where" in props:
        # This example is a Python dict, unlike the JSON record examples.
        where = props["where"]
        hint = re.sub(
            r"('/[^']*':\s*)(true|false)\b",
            lambda m: m[1] + m[2].capitalize(),
            where.get("description", ""),
        )
        props["where"] = {**where, "description": hint}
    if name in {"read_file", "glob"}:
        props["with_meta"] = {"type": "boolean", "default": False, "description": "True returns the metadata dict."}

    boolean_args = {key for key, prop in props.items() if isinstance(prop, dict) and prop.get("type") == "boolean"}
    if boolean_args:
        description = _python_examples(description, boolean_args)
        for key, prop in props.items():
            if isinstance(prop, dict) and (hint := prop.get("description")):
                hint = _python_examples(hint, boolean_args)
                if key in boolean_args:
                    hint = hint.replace("use true ", "use True ").replace("use false ", "use False ")
                props[key] = {**prop, "description": hint}
    return {**schema, "properties": props}, description


def _field_help(prop: dict[str, Any], path: str) -> list[tuple[str, str]]:
    """Keep nested descriptions next to their argument, including array item rules."""
    if not isinstance(prop, dict):
        return []
    notes = []
    if text := prop.get("description"):
        # Preserve the line structure of multiline examples (notably apply_patch).
        prose, sep, example = text.partition("\n\n")
        note = " ".join(prose.split())
        if sep:
            note += " " + repr(example.strip())
        notes.append((path, note))
    for key, child in prop.get("properties", {}).items():
        notes.extend(_field_help(child, f"{path}.{key}"))
    for key, suffix in (("items", "[]"), ("additionalProperties", "[key]")):
        if isinstance(child := prop.get(key), dict):
            notes.extend(_field_help(child, path + suffix))
    for variant in prop.get("anyOf") or prop.get("oneOf") or ():
        notes.extend(_field_help(variant, path))
    return notes


def _expanded_signature(name: str, schema: dict[str, Any], description: str) -> str:
    schema, description = _script_schema(name, schema, description)
    spec = SHORTCUTS.get(name, DEFAULT_SHORTCUT)
    fields = schema["properties"]
    positional = spec.first if spec.first in fields else None
    keys = sorted(fields, key=lambda key: key != positional)
    result = _SCRIPT_RETURNS.get(name, "str" if name in SHORTCUTS and spec.result == "text" else "JSON | str")
    lines = ["# " + " ".join(description.split())] if description else []
    prefix = f"await tools.{name}("
    for index, key in enumerate(keys):
        prop = fields[key]
        param = _parameter(key, prop, key in schema.get("required", ()))
        if index == (1 if positional else 0):
            param = "*, " + param
        param = (prefix if index == 0 else "    ") + param
        param += "," if index + 1 < len(keys) else f") -> {result}"
        notes = _field_help(prop, key)
        if notes and notes[0][0] == key:
            param += "  # " + notes.pop(0)[1]
        lines.append(param)
        lines.extend(f"    # {path}: {text}" for path, text in notes)
    if not keys:
        lines.append(prefix + ") -> " + result)
    return "\n".join(lines)


def _signature(
    name: str, schema: dict[str, Any], *, expanded: bool = False, description: str = "",
) -> str:
    if expanded:
        return _expanded_signature(name, schema, description)
    spec = SHORTCUTS.get(name, DEFAULT_SHORTCUT)
    args = [spec.first] if spec.first else []
    required = schema.get("required", [])
    props = schema.get("properties", {})
    keywords = [key for key in required if key != spec.first]
    optional = [key for key in props if key != spec.first and key not in required and key.isidentifier()]
    if name == "read_file":
        optional = [key for key in ("offset", "limit") if key in optional]
    elif name == "query_jsonl":
        optional = [key for key in ("fields", "where", "limit") if key in optional]
    if name not in {"write_file", "bash"}:
        optional = optional[:3]
    keywords.extend(f"{key}=?" for key in optional)
    if name in {"read_file", "glob"}:
        keywords.append("with_meta=False")
    if keywords:
        args.extend(["*", *keywords])
    result = {
        "text": "str", "paths": "list[str]", "json": "JSON or str", "search": "JSON or str",
        "bash": "dict or filtered str",
    }[spec.result]
    if name not in SHORTCUTS:
        result = "JSON or str"
    if name == "read_file":
        result = "str or dict (with_meta=True)"
    elif name == "glob":
        result = "list[str] or dict (with_meta=True)"
    elif name == "inspect_images":
        result = "dict (image metadata) or str"
    return f"await tools.{name}({', '.join(args)}) -> {result}"


_PYTHON_ONLY = "PYTHON ONLY (no JavaScript or TypeScript) — "
_JS_HINT = (
    "This looks like JavaScript. Rewrite the program in Python. Use x = ... without const/let/var, "
    "await tools.name(key=value) instead of tools.name({key: value}), print() instead of console.log(), "
    "and import asyncio then await asyncio.gather(*calls) instead of Promise.all(calls)."
)


def _python_call_example(names: tuple[str, ...]) -> str:
    if "bash" in names:
        return (
            'r = await tools.bash(command="pwd")\nprint(r["stdout"])\n'
            '# Wrong (JavaScript): const r = await tools.bash({command: "pwd"});'
        )
    if "read_file" in names:
        return (
            'text = await tools.read_file(path="a.md")\nprint(text[:120])\n'
            '# Wrong (JavaScript): const text = await tools.read_file({path: "a.md"});'
        )
    return "x = 1\nprint(x)\n# Wrong (JavaScript): const x = 1; console.log(x);"


def _looks_like_javascript(code: str, cause: BaseException) -> bool:
    """Diagnose only failed guest code. Ignore JS inside strings and comments."""
    syntax = isinstance(cause, SyntaxError)
    if not syntax and not isinstance(cause, NameError):
        return False
    recent: list[str] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(code).readline):
            if token.type in (tokenize.COMMENT, tokenize.NL):
                continue
            recent.append(token.string if token.type in (tokenize.NAME, tokenize.OP) else "")
            recent = recent[-8:]
            match recent:
                case [*_, "=", ">"] | [*_, "const" | "let" | "var", _, "="] if syntax:
                    return True
                case [*_, "console", ".", "log"] | [*_, "Promise", ".", "all" | "allSettled"]:
                    name = recent[-3]
                case [*_, "tools", ".", _, "(", "{", name, ":"] if name.isidentifier():
                    pass
                case ["tools", ".", _, "(", _, ",", name, ":"] if syntax and name.isidentifier():
                    return True
                case _:
                    continue
            if syntax or str(cause) == f"name '{name}' is not defined":
                return True
    except (tokenize.TokenError, SyntaxError):
        pass
    return False


def _hidden_program_description(names: tuple[str, ...], *, call_example: str | None) -> str:
    lines = [
        "Keep Python simple. Combine related steps, pass results directly between calls and print only what you need.",
        "Use top-level await tools.<name>(...). No async main() or asyncio.run() needed.",
        "Use native batch arguments when available.",
    ]
    if "read_file" in names or "search_files" in names:
        lines.append("Use plain loops for local files.")
    if call_example or "web_search" in names or "web_extract" in names:
        via_call = f", including those via {call_example}" if call_example else ""
        lines.append(
            f"For independent web searches and page fetches{via_call}, "
            "import asyncio and use await asyncio.gather(...). "
            "Handle errors inside each coroutine. Do not pass return_exceptions."
        )
    serial = [name for name in names if name in {"bash", "inspect_images", "read_video"} or name in FILE_BODY_FIELDS]
    if serial:
        lines.append("Serial calls: " + ", ".join(serial) + ".")
    lines.append("All steps share run_code's timeout (default 60s, capped at 120s). Split longer work.")
    if "bash" in names:
        lines.append("Foreground calls cannot extend the script deadline. "
                     "Use tools.bash(..., run_in_background=True) for long commands.")
    return "\n".join(lines)


def _hidden_program_examples(names: tuple[str, ...]) -> list[str]:
    lines = []
    if "read_file" in names:
        lines.extend([
            'for path in ["a.md", "b.md", "c.md"]:',
            '    text = await tools.read_file(path)',
            '    print(path, [line for line in text.splitlines() if "TODO" in line])',
            "",
        ])
    if "bash" in names:
        lines.extend([
            'r = await tools.bash(command="pwd && which python3 && python3 --version")',
            'print(r["exit_code"], r["stdout"], r["stderr"])',
            "",
        ])
        if "edit_file" in names:
            lines.extend([
                'await tools.edit_file(path="app.py", old_str="timeout = 10", new_str="timeout = 30")',
                'r = await tools.bash(command="python -m pytest -q")',
                'print(r["exit_code"], r["stdout"][-1000:], r["stderr"][-500:])',
                "",
            ])
    return ["", *lines] if lines else []


def describe_run_code(prepared: PreparedTools) -> PreparedTools:
    """Share a frozen inventory between the model schema and the Monty module."""
    target = prepared.targets.get("run_code")
    if type(target) is not RunCodeTool:
        return prepared
    names = available_shortcuts(prepared)
    full_hiding = target.exposure_mode == "hide_all_eligible"
    if full_hiding and prepared.route_visible is not None:
        # Stable sessions cache their direct prefix across turns. An eligible
        # method withheld this step must not reappear as an outer definition.
        withheld = {
            name for name, tool in prepared.targets.items()
            if name not in names and script_route(tool, target.exposure_mode, routed=False)
        }
        if withheld:
            prepared = replace(
                prepared,
                definitions=tuple(view for view in prepared.definitions if view.name not in withheld),
                targets={k: v for k, v in prepared.targets.items() if k not in withheld},
                call_names={k: v for k, v in prepared.call_names.items() if v not in withheld},
            )
    routes = _script_routes(prepared, names, target.exposure_mode)
    views = {view.name: view for view in prepared.definitions}
    views.update(prepared.routed_definitions)
    lines = [] if full_hiding else [
        _python_call_example(names),
        "All tools.* calls are async. Always await them. Use print() for output.",
        "For independent searches, page fetches or file reads, import asyncio and use "
        "await asyncio.gather(...) instead of awaiting each item in a loop. "
        "Do not pass return_exceptions. Catch errors inside each coroutine.",
    ]
    if routes:
        limit = target.parameters["properties"]["code"]["maxLength"]
        lines.append(f"The {limit}-character limit applies to the Python source, not generated file content.")
        if "write_file" in routes:
            lines.append("For literals too long for one program, send ordered chunks in separate programs.")
    if full_hiding:
        lines.extend(_hidden_program_examples(names))
    elif "web_search" in names and "web_extract" in names:
        lines.extend([
            "import asyncio",
            "async def fetch(url):",
            "    try: return url, (await tools.web_extract(url))[:240]",
            "    except RuntimeError as e: return url, str(e)[:120]",
            "async def research(query):",
            "    try: data = await tools.web_search(query)",
            "    except RuntimeError as e: return str(e)[:120]",
            "    if not isinstance(data, dict): return str(data)[:120]",
            "    hits = data.get('Result', {}).get('WebResults', [])",
            "    urls = [hit['Url'] for hit in hits if hit.get('Url')][:3]",
            "    return await asyncio.gather(*(fetch(u) for u in urls)) if urls else []",
            "queries = ['solar capacity 2025', 'wind production 2025']",
            "results = await asyncio.gather(*(research(q) for q in queries))",
            "for q, pages in zip(queries, results): print(q, pages)",
            "",
        ])
    elif example := next((key for key in ("web_extract", "web_search", "read_file") if key in names), None):
        inputs = {
            "web_extract": "['https://example.com/a', 'https://example.com/b']",
            "web_search": "['solar capacity 2025', 'wind production 2025']",
            "read_file": "['a.md', 'b.md', 'c.md']",
        }
        lines.extend([
            "import asyncio",
            "async def fetch(item):",
            f"    try: return await tools.{example}(item)",
            "    except (FileNotFoundError, RuntimeError) as e: return str(e)",
            f"items = {inputs[example]}",
            "results = await asyncio.gather(*(fetch(item) for item in items))",
            "for item, result in zip(items, results): print(item, str(result)[:120])",
            "",
        ])
    if not full_hiding and "read_file" in names:
        lines.extend([
            "Read up to 256 KiB of plain text without line numbers by default. Single-page JSON:",
            "import json",
            "print(len(json.loads(await tools.read_file('items.json'))['items']))",
            "",
        ])
    lines.append("Available shortcuts (common options shown, ? means optional):")
    if routes:
        lines.append("Type hints only: =? means optional input, key? is optional output. "
                     "Use Python True/False/None. Hooks can replace structured results with filtered text.")
    for name in names:
        view = views[name]
        public = view.to_schema()
        lines.append(_signature(name, public["input_schema"], expanded=name in routes,
                                description=view.script_description or public["description"]))
    if not names:
        lines.append("None.")
    if "read_file" in names:
        lines.extend([
            "For long files use with_meta=True for a dict with text, has_more, next_offset and "
            "next_byte_offset. Continue with offset or byte_offset before parsing. "
            "If a hook replaces the page, has_more is None and text is the filtered result.",
        ])
    if FILE_BODY_FIELDS.keys() & set(names):
        prefix = "" if full_hiding else "File writes run serially. "
        lines.append(prefix + "Pass content and replacements by keyword.")
    if "write_file" in names or "append_file" in names:
        lines.append(r'For long text use content="\n".join(lines).')
    if "edit_file" in names and "edit_file" not in routes:
        lines.append("Read before editing. Match old_str exactly, including whitespace.")
    if "bash" in names:
        prefix = "" if full_hiding else "Bash runs serially. "
        lines.append(
            prefix + "Check stdout, stderr and exit_code (including nonzero exits). "
            "Use run_in_background=True to start a job immediately. A foreground command may also "
            "move to the background before the script deadline. Both return job_id, status and lifetime."
        )
    if "glob" in names and "glob" not in routes:
        lines.append("glob returns bounded paths. Use with_meta=True for paths and truncated.")
    if "web_search" in names and "web_search" not in routes:
        lines.append('web_search: for dicts, data["Result"]["WebResults"] is a list of items with Url, Title, Snippet.')
    if "validate_table" in names:
        lines.append("A partial table parse raises RuntimeError. Check data_valid on completed scans.")
    call_example = None
    if "call_tool" in prepared.targets:
        call_example = "tools.call(name, args)" if prepared.routes_by_name else "tools.call(ref, args)"
        if prepared.routes_by_name:
            lines.append(
                "Use tool_search outside run_code. For discovered MCP tools enabled for scripts, "
                "use await tools.call(name, args) with the exact returned name and a dict matching input_schema."
            )
        elif full_hiding:
            lines.append(
                "Follow each tool_search result. Use await tools.call(ref, args) only for MCP references "
                "explicitly enabled in run_code. Pass the exact tool_ref and a dict matching input_schema."
            )
        else:
            lines.append(
                "For MCP use tool_search outside run_code first. On the next step replace the example "
                "ref and arguments with the exact returned ref and schema. Returns JSON objects/lists or text.\n"
                "result = await tools.call('RETURNED_REF', {'query': 'example'})\nprint(str(result)[:200])"
            )
        for name in sorted(routes.keys() - set(names)):
            # Only previously acknowledged MCP tools have a routed definition.
            view = prepared.routed_definitions.get(name)
            if view is None:
                continue
            public = view.to_schema()
            schema = public["input_schema"]
            lines.append(f"# {name}: {' '.join((view.script_description or public['description']).split())}")
            lines.append(f"{routes[name]} -> dict | list | str")
            lines.append(f"    # arguments_dict: {_parameter_type({'type': 'object', **schema})}")
            for key, prop in schema.get("properties", {}).items():
                lines.extend(f"    # {path}: {text}" for path, text in _field_help(prop, key))
    description = target.description
    if full_hiding or routes:
        inventory = "Use run_code for these tools: " + ", ".join(routes) + ". " if routes else ""
        guidance = (
            _hidden_program_description(names, call_example=call_example) if full_hiding else target.batch_description
        )
        description = _PYTHON_ONLY + inventory + guidance
    view = replace(_RunCodeDefinition.from_tool(target), description=description,
                   shortcuts=names, help_text="\n".join(lines) + "\n")
    return replace(
        prepared, script_routes=routes,
        allow_direct_fallback=target.exposure_mode != "hide_all_eligible" and target.direct_call_policy == "remind",
        script_definitions=tuple(d for d in prepared.definitions if d.name in routes),
        definitions=tuple(
            view if d.name == "run_code" else _discovery_view(d, target.exposure_mode, by_name=prepared.routes_by_name)
            for d in prepared.definitions if d.name not in routes
        ),
    )


def _strip_code_fence(code: str) -> str:
    """Accept a single fenced program without extracting code from surrounding prose."""
    lines = code.strip().splitlines(keepends=True)
    if len(lines) >= 3:
        start = lines[0].rstrip().lower()
        if (start in {"```", "```python", "```py", "~~~", "~~~python", "~~~py"}
                and lines[-1] == start[:3]
                and not any(line.strip().startswith(("```", "~~~")) for line in lines[1:-1])):
            return "".join(lines[1:-1])
    return code


def _host_error(name: str, args: tuple[Any, ...]) -> str:
    if name in {"open", "Path.read_text", "Path.read_bytes"}:
        return "DIRECT_FILE_ACCESS: Use await tools.read_file(path) for plain text."
    if name == "Path.iterdir":
        return "DIRECT_FILE_ACCESS: Directory listing is blocked. Use await tools.glob(pattern) only if offered."
    if name == "import" and args and isinstance(args[0], str):
        module = args[0][:64]
        if module == "tools":
            return ("UNSUPPORTED_IMPORT: tools is already available. Do not import it. "
                    "Use await tools.name(...) with a listed shortcut.")
        hint = {
            "subprocess": "Use await tools.bash(command) only if offered. Do not retry denied commands.",
            "glob": "Use await tools.glob(pattern) only if offered.",
            "xml": "Use await tools.read_file(path) for text inspection only. XML validation needs a parser.",
            "difflib": "Compare the lines returned by await tools.read_file(path) with Python built-ins.",
        }.get(module, "Use Python built-ins or an available tool. json and re are supported.")
        return f"UNSUPPORTED_IMPORT: {module!r} is unavailable. {hint}"
    if name == "dir":
        return "UNSUPPORTED_OPERATION: dir() is unavailable. Check offered tools or use tool_search outside run_code."
    if name.startswith(("Path.", "os.")):
        return f"UNSUPPORTED_OPERATION: {name[:64]} is blocked. Use an available tool for external access."
    return "Unsupported host operation in run_code. Use an available tool for external access."


@dataclass
class _ChildProgress:
    calls: list[dict[str, Any]] = field(default_factory=list)
    file_changes: list[dict[str, Any]] = field(default_factory=list)
    head: bytearray = field(default_factory=bytearray)
    tail: bytearray = field(default_factory=bytearray)
    output_bytes: int = 0
    calls_before_truncation: int | None = None
    confirmed_output: str = ""

    def collect(self, stream: str, text: str) -> None:
        # Bound temporary encodings too, even for a single very large print.
        for start in range(0, len(text), MAX_OUTPUT_BYTES):
            data = text[start:start + MAX_OUTPUT_BYTES].encode("utf-8")
            self.output_bytes += len(data)
            if self.output_bytes > MAX_OUTPUT_BYTES and self.calls_before_truncation is None:
                self.calls_before_truncation = len(self.calls)
            take = min(len(data), _HEAD_BYTES - len(self.head))
            self.head.extend(data[:take])
            self.tail.extend(data[take:][-_TAIL_BYTES:])
            if len(self.tail) > _TAIL_BYTES:
                del self.tail[:-_TAIL_BYTES]

    def render(self, *, completed: bool) -> str:
        if self.calls_before_truncation is None:
            # The head/tail boundary can split a UTF-8 code point.
            return (self.head + self.tail).decode("utf-8")
        # Leave room for the notice and marker inside the same 32 KiB budget.
        head = self.head.decode("utf-8", errors="ignore")
        tail = self.tail[_NOTICE_BYTES:].decode("utf-8", errors="ignore")
        retained = len(head.encode()) + len(tail.encode())
        status = "Script completed. " if completed else ""
        return (
            f"{status}Output truncated: {retained} of {self.output_bytes} bytes shown. "
            "Do not repeat completed actions to recover output.\n"
            f"{head}\n... {self.output_bytes - retained} bytes omitted ...\n{tail}"
        )

    def receipt(self) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "child_calls": len(self.calls),
            "successful_child_calls": sum(c["status"] == "ok" for c in self.calls),
            "calls": self.calls,
        }
        if self.file_changes:
            receipt.update(file_changes_version=2, file_changes=self.file_changes)
        if self.calls_before_truncation is not None:
            receipt.update(output_truncated=True, output_bytes=self.output_bytes,
                           child_calls_before_truncation=self.calls_before_truncation)
        return receipt

    def failure(self, message: str, *, keep_output: bool = False) -> ToolResult:
        receipt = self.receipt()
        status = f"Child calls confirmed successful: {receipt['successful_child_calls']} of {len(self.calls)} attempted."
        if self.calls:
            status += " No rollback. Do not replay completed actions or retry denied calls.\n"
            status += ", ".join(f"{i} {c['name']} {c['status']}" for i, c in enumerate(self.calls, 1))
        writes = [
            f"{i} {call['name']}" + (" " + ", ".join(map(repr, call["paths"])) if call.get("paths") else "")
            for i, call in enumerate(self.calls, 1) if call.get("write_completed")
        ]
        error = f"{message}\n{status}"
        jobs = [c["job_id"] for c in self.calls if "job_id" in c]
        if jobs:
            error = f"Background Bash jobs (job_id): {', '.join(jobs)}.\n{error}"
        if writes:
            error = f"Completed writes before failure: {', '.join(writes)}.\n{error}"
        # Failed tool messages use the post-hook error channel. Never put guest output
        # in raw_output, which bypasses result-text filtering.
        pending = any(c["status"] == "unconfirmed" for c in self.calls)
        output = ""
        if keep_output:
            output = self.confirmed_output if pending else self.render(completed=False)
        if output:
            error += f"\nPartial output (incomplete):\n{output}"
        elif self.calls_before_truncation is not None:
            error += "\nOutput truncated and withheld."
        return ToolResult(success=False, error=error, raw_output=receipt)


def _child_value(result: ToolResult, with_meta: bool, name: str) -> Any:
    value = result.content
    if not isinstance(result, ChildReply):
        return value
    if with_meta:
        if name == "glob":
            if result.page is None:
                return {"paths": None, "truncated": None, "text": value}
            return {"paths": result.program_data, **result.page}
        return {"text": value, **(result.page or {"has_more": None, "next_offset": None, "next_byte_offset": None})}
    if result.program_data is not None:
        return result.program_data
    if result.model_context is not None:
        value = result.model_context
    if result.result_kind == "paths":
        return [] if value == "No files found." else value.splitlines()
    if result.result_kind == "json" or (
        result.result_kind in {"search", "mcp"} and value.lstrip().startswith(("{", "["))
    ):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass  # A hook can replace structured data with filtered text.
    return value


def monty_binary() -> Path | None:
    """Only run the worker shipped by the installed extra, never a PATH lookup."""
    if sys.version_info < (3, 11):
        return None
    try:
        runtime = metadata.distribution("pydantic-monty-runtime")
        if not (runtime.version == metadata.version("pydantic-monty-client")
                == metadata.version("pydantic-monty")):
            return None
    except metadata.PackageNotFoundError:
        return None
    name = "monty.exe" if os.name == "nt" else "monty"
    for entry in runtime.files or ():
        if entry.name == name:
            binary = Path(entry.locate()).resolve()
            if binary.is_file() and os.access(binary, os.X_OK):
                return binary
    return None


def _check_arguments(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    if len(json.dumps([args, kwargs], allow_nan=False, ensure_ascii=False).encode()) > 64 * 1024:
        raise OverflowError("Child arguments exceed 64 KiB")


def _request(
    name: str, args: tuple[Any, ...], kwargs: dict[str, Any], prepared: PreparedTools | None,
) -> tuple[str, dict[str, Any], str]:
    if name == "call":
        by_name = prepared is not None and prepared.routes_by_name
        if len(args) != 2 or kwargs or not isinstance(args[0], str) or not isinstance(args[1], dict):
            raise ValueError("Use " + script_call_signature(by_name=by_name))
        key, arguments = args
        # Label only known targets. The engine resolves and rechecks the wrapper itself.
        label = name
        if prepared is not None:
            if by_name:
                label = key if key in prepared.routed_targets else name
            else:
                label = prepared.route_refs.get(key, name)
        _check_arguments((key, child_argument_summary(label, arguments)), kwargs)
        if by_name:
            return "call_tool", {"name": key, "arguments": arguments}, label
        return "call_tool", {"tool_ref": key, "arguments_json": json.dumps(arguments, allow_nan=False)}, label
    key = SHORTCUTS.get(name, DEFAULT_SHORTCUT).first
    if key is None and args:
        raise ValueError(f"tools.{name} takes no positional arguments")
    if len(args) > 1 or (args and key in kwargs):
        raise ValueError(f"tools.{name} accepts only {key} positionally")
    if name not in FILE_BODY_FIELDS:
        _check_arguments(args, kwargs)
    if args:
        kwargs[key] = args[0]
    if name in FILE_BODY_FIELDS:
        # Normalize positional patches before excluding the natively limited body.
        _check_arguments((), child_argument_summary(name, kwargs))
    return name, kwargs, name


class _ChildStopped(Exception):
    """A host rejection must never be injected into guest Python."""

    def __init__(self, message: str, permission_request: dict | None = None):
        super().__init__(message)
        self.permission_request = permission_request


_AWAIT_HINT = "Missing await: use await tools.name(...) or await asyncio.gather(...)."
_WAIT_FOR_HINT = (
    "Monty does not support asyncio.wait_for. Use await tools.name(...) directly "
    "or await asyncio.gather(...) for independent calls."
)


def _unawaited_hint(code: str) -> str:
    # A caught wait_for AttributeError can leave its argument coroutine unstarted.
    # Inspect only this failure path, without matching comments or string literals.
    if "wait_for" in code:
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError, RecursionError):
            return _AWAIT_HINT
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "wait_for" and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "asyncio"):
                return "Unawaited tool call. " + _WAIT_FOR_HINT
    return _AWAIT_HINT


_Dispatch = Callable[[str, dict[str, Any]], Awaitable[ToolResult]]

# Monty can settle *all* external futures when only one was awaited. Wrap the
# preloaded shortcuts in guest coroutines so an unused call never reaches the
# host. Count created vs started coroutines for diagnostics, not admission.
_ASYNC_TOOLS = """
import tools
class _Tools: pass
_shortcuts = _Tools()
_unawaited_tools = []
def _async_tool(fn):
    def call(*args, **kwargs):
        _unawaited_tools.append(None)
        async def invoke():
            _unawaited_tools.pop()
            return await fn(*args, **kwargs)
        return invoke()
    return call
"""


async def _dispatch_child(
    dispatch: _Dispatch, tool: str, args: dict[str, Any], with_meta: bool,
    record: dict[str, Any], index: int,
) -> dict[str, Any]:
    try:
        result = await dispatch(tool, args)
    except ToolInvocationRejected as exc:
        result = exc.to_result()
    if not result.success:
        record["status"] = "failed"
        if isinstance(result, ChildReply) and result.result_kind == "bash":
            # Preserve the native failed receipt even when the script handles the exit code.
            return {"return_value": result.program_data}
        if isinstance(result, ChildReply) and result.error_kind == "business":
            missing = result.result_kind == "missing_file"
            if missing:
                record["status"] = "missing"
            exception = FileNotFoundError if missing else RuntimeError
            return {"exception": exception((result.error or tool)[:2048])}
        message = f"Child {index} ({record['name']}): {result.error}"[:2048]
        if (result.error or "").startswith("CHILD_TOOL_UNAVAILABLE:"):
            message += " Changing arguments cannot enable this tool. Use an available alternative."
        raise _ChildStopped(message, result.permission_request)
    record["status"] = "ok"
    if isinstance(result, ChildReply) and result.write_completed:
        record["write_completed"] = True
        if result.write_paths:
            record["paths"] = result.write_paths
    if isinstance(result, ChildReply) and result.result_kind == "bash" and result.program_data:
        if job_id := result.program_data.get("job_id"):
            record["job_id"] = job_id
    if isinstance(result, ChildReply) and result.page:
        if result.page.get("has_more") or result.page.get("truncated"):
            record["truncated"] = True
    return {"return_value": _child_value(result, with_meta, tool)}


class RunCodeTool(EventEmittingTool):
    """The guest can request calls, but never receives a host object or callback."""

    name = "run_code"
    cancel_on_agent_cancel = True
    _purpose = (
        "Use one restricted Python program to batch tool calls, compare files, calculate "
        "totals or filter large results before they enter the conversation. Await every tool. "
        "Use one tool's result in the next call and print only the findings or totals. "
    )
    _access = "All external access goes through available tools. Never retry denied commands. See code for examples."
    batch_description = _purpose + _access
    description = (
        _PYTHON_ONLY + _purpose + "Prefer direct tools for a single lookup or full output. " + _access
    )
    parameters = {
        "type": "object",
        "properties": {
            "description": {"type": "string", "default": "", "description": "Optional purpose of this program"},
            "code": {
                "type": "string", "minLength": 1, "maxLength": 8000,
                "description": (
                    "Use try/except (FileNotFoundError, RuntimeError) per item to skip missing files, "
                    "invalid arguments, duplicate queries, failed pages or MCP tool errors. "
                    "Report verification challenges and skip them. "
                    "No open(), pathlib I/O, os.listdir(), subprocess or direct network or shell access. "
                    f"Use json, re or time.sleep ({_MAX_SLEEP_SECONDS} seconds total). "
                    "xml, lxml, PIL, glob and difflib are unavailable. "
                    "Use only the listed shortcuts. JSON tools can return filtered text. "
                    "Each run starts fresh. Up to 50 calls share the task budget. "
                    "Printed output is clipped at 32 KiB. Only send authorized data to external tools. "
                    "Calls use the same approvals as direct tools. Approval resumes the pending call. No rollback. "
                    "Never retry denied actions or replay completed actions after an error."
                ),
            },
            "timeout": {"type": "integer", "minimum": 1, "default": 60, "description": "Seconds, capped at 120."},
        },
        "required": ["code"],
        "additionalProperties": False,
    }

    def __init__(self, *, exposure_mode: str = "coexist", direct_call_policy: str = "strict") -> None:
        super().__init__()
        self.exposure_mode = exposure_mode
        self.direct_call_policy = direct_call_policy

    async def execute(self, **kwargs: Any) -> ToolResult:
        return await self.invoke(kwargs)

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        binary = monty_binary()
        if binary is None:
            return ToolResult(success=False, error="run_code requires the run-code extra on Python 3.11+")
        import pydantic_monty as monty

        timeout = min(arguments.get("timeout", 60), 120)
        progress = _ChildProgress()
        code = _strip_code_fence(arguments["code"])
        try:
            async with asyncio.timeout(timeout) as timer:
                if context and isinstance(context.invoke_child_tool, ChildToolScope):
                    context.invoke_child_tool.script_timeout = timer
                    progress.file_changes = context.invoke_child_tool.file_changes
                return await self._run(binary, code, timeout, context, progress)
        except asyncio.TimeoutError:
            return progress.failure("run_code timed out", keep_output=True)
        except (monty.MontyError, ValueError, TypeError, RecursionError, OverflowError) as exc:
            if isinstance(exc, monty.MontyRuntimeError):
                cause = exc.exception()
                if isinstance(cause, AttributeError) and "module 'asyncio' has no attribute 'wait_for'" in str(cause):
                    return progress.failure(_WAIT_FOR_HINT, keep_output=True)
                if isinstance(cause, AttributeError) and "'_Tools' object has no attribute" in str(exc):
                    return progress.failure(f"CHILD_TOOL_UNAVAILABLE: {str(exc)[:256]}. "
                                            "Changing arguments cannot enable this tool. Check available shortcuts.")
                if isinstance(cause, (AttributeError, TypeError)) and "'coroutine'" in str(exc):
                    return progress.failure(f"{_AWAIT_HINT} {str(exc)[:256]}")
            message = f"run_code: {str(exc)[:1024]}"
            if isinstance(exc, (monty.MontySyntaxError, monty.MontyRuntimeError)) and _looks_like_javascript(
                code, exc.exception()
            ):
                message += "\n" + _JS_HINT
            return progress.failure(message, keep_output=True)

    async def _run(
        self, binary: Path, code: str, timeout: int, context: ToolInvocationContext | None,
        progress: _ChildProgress,
    ) -> ToolResult:
        import pydantic_monty as monty

        # Use the exact snapshot shown to the model. Admission is still rechecked
        # by the host on each call, including after hooks and tool replacement.
        dispatch = context.invoke_child_tool if context else None
        if isinstance(dispatch, ChildToolScope):
            definition = next(d for d in dispatch.prepared.definitions if d.name == self.name)
            names = set(definition.shortcuts) if isinstance(definition, _RunCodeDefinition) else set()
            if "call_tool" in dispatch.prepared.targets:
                names.add("call")
        else:
            # A standalone invocation has no ambient tool access.
            names = {*SHORTCUTS, "call"} if dispatch else set()
        allowed_functions = {f"tools.{key}" for key in names}
        module = monty.ExternalModule({key: lambda: None for key in names})
        limits = {
            "max_memory": 32 * 1024 * 1024, "max_feed_duration_secs": timeout,
            # A call can suspend once on dispatch and once on await.
            "max_total_sleep_secs": _MAX_SLEEP_SECONDS, "max_suspensions": 2 * MAX_CALLS + 8,
        }
        async with monty.AsyncMonty(binary_path=binary, max_processes=1) as pool:
            async with pool.checkout(limits=limits, external_modules={"tools": module}) as session:
                bindings = "".join(f"_shortcuts.{key} = _async_tool(tools.{key})\n" for key in sorted(names))
                await session.feed_run(_ASYNC_TOOLS + bindings + "tools = _shortcuts")
                try:
                    async with asyncio.TaskGroup() as group:
                        return await self._drive(session, code, progress, dispatch, allowed_functions, group)
                except ExceptionGroup as errors:
                    # TaskGroup cancels and joins siblings before reporting a fatal child.
                    error = errors.exceptions[0]
                    if isinstance(error, _ChildStopped):
                        failure = progress.failure(str(error))
                        # Hosts without a negotiator emit the normal legacy request event.
                        failure.permission_request = error.permission_request
                        return failure
                    raise error from None

    async def _drive(
        self, session: AsyncMontySession, code: str, progress: _ChildProgress, dispatch: _Dispatch | None,
        allowed_functions: set[str], group: asyncio.TaskGroup,
    ) -> ToolResult:
        import pydantic_monty as monty

        prepared = dispatch.prepared if isinstance(dispatch, ChildToolScope) else None
        pending: dict[int, asyncio.Task[dict[str, Any]]] = {}
        output_before_call = 0
        try:
            state = await session.feed_start(code + "\n_unawaited_tools != []", print_callback=progress.collect)
            while True:
                if isinstance(state, monty.MontyComplete):
                    if pending or state.output:
                        return progress.failure(_unawaited_hint(code))
                    return ToolResult(success=True, content=progress.render(completed=True),
                                      raw_output=progress.receipt())
                if isinstance(state, monty.AsyncFutureSnapshot):
                    ids = state.pending_call_ids
                    # TaskGroup owns cancellation. A second cancel from gather can
                    # interrupt the scheduler while it is joining a child tool.
                    answers = await asyncio.gather(
                        *(asyncio.shield(pending[i]) for i in ids), return_exceptions=True,
                    )
                    settled = {}
                    for call_id, answer in zip(ids, answers):
                        del pending[call_id]
                        if isinstance(answer, BaseException):
                            raise answer
                        settled[call_id] = answer
                    state = await state.resume(settled)
                    continue
                if isinstance(state, monty.AsyncNameLookupSnapshot):
                    # Supply no host value. Monty raises the native, catchable NameError.
                    state = await state.resume()
                    continue
                if not isinstance(state, monty.AsyncFunctionSnapshot):
                    return progress.failure("Unsupported host operation in run_code")
                if state.is_os_function and state.function_name == "system.sleep":
                    await asyncio.sleep(state.args[0])
                    state = await state.resume({"return_value": None})
                    continue
                if state.is_os_function or state.function_name not in allowed_functions:
                    return progress.failure(_host_error(state.function_name, state.args))
                if dispatch is None:
                    return progress.failure("Child tools require an active engine step")
                if len(progress.calls) >= MAX_CALLS:
                    return progress.failure("run_code child call limit reached", keep_output=True)
                name = state.function_name.removeprefix("tools.")
                try:
                    tool, args, label = _request(name, state.args, state.kwargs, prepared)
                    with_meta = name in {"read_file", "glob"} and args.pop("with_meta", False)
                    if not isinstance(with_meta, bool):
                        raise ValueError(f"{name} with_meta must be a boolean")
                except (TypeError, ValueError) as exc:
                    progress.calls.append({"name": name, "status": "failed"})
                    state = await state.resume({"exception": RuntimeError(f"INVALID_TOOL_ARGUMENTS: {exc}")})
                    continue
                # Snapshot bounded, guest-printed text only between settled calls. A later
                # timeout must not discard earlier results or expose a pending call's data.
                if (self.exposure_mode == "hide_all_eligible" and not pending
                        and progress.output_bytes > output_before_call
                        and progress.calls and progress.calls[-1]["status"] == "ok"):
                    progress.confirmed_output = progress.render(completed=False)
                output_before_call = progress.output_bytes
                record = {"name": label, "status": "unconfirmed"}
                progress.calls.append(record)
                pending[state.call_id] = group.create_task(
                    _dispatch_child(dispatch, tool, args, with_meta, record, len(progress.calls))
                )
                # A plain return_value here would give the guest a non-awaitable.
                state = await state.resume({"future": ...})
        finally:
            for task in pending.values():
                if not task.done() and not task.cancelling():
                    task.cancel()
