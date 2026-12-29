"""One-shot JavaScript programs with host-scheduled asynchronous tool calls."""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .base import EventEmittingTool, ToolInvocationContext, ToolInvocationRejected, ToolResult
from .engine.contracts import PreparedTools, ToolDefinitionView
from .engine.nested import (
    DEFAULT_SHORTCUT, FILE_BODY_FIELDS, SHORTCUTS, ChildReply, ChildToolScope, available_shortcuts,
    script_call_signature, script_method, script_route,
)
from .process_cleanup import await_cleanup, start_cleanup

_WORKER = Path(__file__).with_name("_quickjs_worker.py")
MAX_CALLS = 50
_JS_TIMEOUT_SECONDS = 60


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
    if mode == "hide_all_eligible" and "call_tool" in prepared.targets and not prepared.validate_call("call_tool"):
        for name, target in sorted(prepared.routed_targets.items()):
            if name in names or name not in prepared.routed_definitions or prepared.validate_routed_call(name):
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


def _constraints(prop: dict[str, Any]) -> str:
    """Keep schema constraints in comments so expanded signatures remain TypeScript."""
    notes = ["integer"] if prop.get("type") == "integer" and not prop.get("enum") and "const" not in prop else []
    for low, high, unit in (("minimum", "maximum", ""), ("minLength", "maxLength", " chars"),
                            ("minItems", "maxItems", " items"), ("minProperties", "maxProperties", " keys")):
        if low in prop and high in prop:
            notes.append(f"{prop[low]}..{prop[high]}{unit}")
        elif low in prop:
            notes.append(f">={prop[low]}{unit}")
        elif high in prop:
            notes.append(f"<={prop[high]}{unit}")
    for key, sign in (("exclusiveMinimum", ">"), ("exclusiveMaximum", "<")):
        if key in prop:
            notes.append(f"{sign}{prop[key]}")
    if prop.get("uniqueItems"):
        notes.append("unique items")
    if "default" in prop:
        notes.append("default " + json.dumps(prop["default"], ensure_ascii=False))
    return " /* " + ", ".join(notes).replace("*/", "* /") + " */" if notes else ""


def _parameter_type(prop: dict[str, Any], *, expanded: bool = False) -> str:
    if not isinstance(prop, dict):
        return "unknown"
    hint = _ts_type(prop, expanded)
    return hint + _constraints(prop) if expanded else hint


def _ts_type(prop: dict[str, Any], expanded: bool) -> str:
    if "const" in prop:
        return json.dumps(prop["const"], ensure_ascii=False)
    if prop.get("enum"):
        return "|".join(json.dumps(value) for value in prop["enum"])
    if prop.get("anyOf") or prop.get("oneOf"):
        return "|".join(_parameter_type(item, expanded=expanded) for item in prop.get("anyOf") or prop["oneOf"])
    if prop.get("allOf"):
        return "&".join(f"({_parameter_type(item, expanded=expanded)})" for item in prop["allOf"])
    kind = prop.get("type", "unknown")
    if isinstance(kind, list):
        return "|".join(_ts_type({**prop, "type": item}, expanded) for item in kind)
    if kind == "array":
        return f"Array<{_parameter_type(prop.get('items', {}), expanded=expanded)}>"
    if kind in {"object", "unknown"} and prop.get("properties"):
        return _object_type(prop["properties"], prop.get("required", ()), expanded=expanded)
    if kind in {"object", "unknown"} and isinstance(values := prop.get("additionalProperties"), dict):
        return f"Record<string, {_parameter_type(values, expanded=expanded)}>"
    return {"integer": "number", "object": "Record<string, unknown>"}.get(kind, kind)


def _object_type(
    props: dict[str, Any], required: list[str] | tuple[str, ...], *, expanded: bool = False,
) -> str:
    fields = [
        f"{key if key.isidentifier() else json.dumps(key)}{'' if key in required else '?'}: "
        + _parameter_type(prop, expanded=expanded)
        for key, prop in props.items()
    ]
    return "{" + ", ".join(fields) + "}"


# Return values after script projection and host filtering.
_SCRIPT_RETURNS = {
    "inspect_images": "{images:object[]} | string",
    "read_file": ("string | {text:string, has_more:boolean|null, next_offset:number|null, "
                  "next_byte_offset:number|null, warning?:string}"),
    "glob": "string[] | string | {paths:string[]|null, truncated:boolean|null, text?:string}",
    "search_files": "string /* relative paths, matches, no-match text, hints or warnings */",
    "web_search": ("{Result:{WebResults:Array<{Url:string, Title:string, Snippet:string, "
                   "reference_tag?:string}>}} | string"),
    "web_extract": "string /* page text or summary */",
    "bash": ("{stdout:string, stderr:string, exit_code:number|null, job_id?:string, "
             "status?:string, lifetime?:string} | string"),
    "read_email": ("{headers:Record<string,string>, body:string, body_offset:number, body_char_count:number, "
                   "attachments:Array<{index:number, filename:string, content_type:string, content_id:string, "
                   "size_bytes:number}>, has_more:boolean, next_offset:number|null, source_sha256:string, "
                   "warnings:string[]} | string"),
    "query_jsonl": ("{records:Array<{line:number, cursor:string, data:unknown, truncated_fields?:string[]}>, "
                    "page:{returned_records:number, scanned_records:number, has_more:boolean, "
                    "next_cursor:string|null, projection_truncated:boolean, truncated_fields:string[]}, "
                    "parse_errors:object[], parse_error_count:number} | string"),
    "validate_table": ("{source_mode:string, data_valid:boolean|null, validation_complete:boolean|null, "
                       "source_sha256:string, operation_ready?:boolean, records?:number, invalid_records?:number, "
                       "error_count?:number, errors?:object[], fields?:object} "
                       "| string"),
    "verify_excel": "string /* JSON text. Parse it before reading status, acceptance or issues. */",
    "list_skills": ("{skills:Array<{skill_name:string, available:boolean}>, revision:string, total:number, "
                    "next_offset:number|null} | string"),
    "read_video": ("{frames:object[], visual:{status:string, text:string}, has_more:boolean, "
                   "next_start_seconds:number|null, limitations:string[]} | string"),
    "memory_managed_read": "{content?:string, version?:string, next_offset?:number|null, has_more?:boolean} | string",
    "memory_experience_search": "{observations?:Array<{observation_id:string, content:string}>, items?:unknown[]} | string",
}
_WEB_SEARCH_HELP = (
    'Select Url, Title, Snippet from data.Result.WebResults. '
    "Keep reference_tag for citations. Do not print the full response."
)


def script_return_help(name: str) -> str:
    """Describe discovered methods without rewriting the run_code schema."""
    result = _SCRIPT_RETURNS.get(name)
    if not result:
        return ""
    return f" Returns {result}." + (f" {_WEB_SEARCH_HELP}" if name == "web_search" else "")


def _script_fields(name: str, schema: dict[str, Any], description: str) -> tuple[dict[str, Any], str]:
    """Project only differences from direct invocation onto a request-local copy."""
    props = dict(schema.get("properties", {}))
    spec = SHORTCUTS.get(name, DEFAULT_SHORTCUT)
    if spec.with_meta and spec.result == "text":
        for key, hint in (("offset", "Starting line, 1-based."), ("limit", "Maximum line count."),
                          ("refresh", "Controls direct model context, not the returned page.")):
            if key in props:
                props[key] = {**props[key], "description": hint}
                if key != "refresh":
                    props[key].pop("default", None)
    if spec.with_meta:
        props["with_meta"] = {"type": "boolean", "default": False, "description": "true returns a metadata object."}

    # Render native key=value examples as JavaScript object fields only for declared keys.
    if props:
        keys = "|".join(map(re.escape, props))
        description = re.sub(rf"(?<![\w.])({keys})=(?=true\b|false\b|\d)", r"\1:", description)
    return props, description


def _field_help(prop: dict[str, Any], path: str) -> list[str]:
    """Retain nested field paths and preserve blank lines in examples such as patches."""
    if not isinstance(prop, dict):
        return []
    lines = []
    if text := prop.get("description"):
        prose, sep, example = text.partition("\n\n")
        note = " ".join(prose.split())
        if sep:
            note += " " + json.dumps(example.strip(), ensure_ascii=False)
        lines.append(f"  // {path}: {note}")
    for key, child in prop.get("properties", {}).items():
        lines.extend(_field_help(child, f"{path}.{key}"))
    for key, suffix in (("items", "[]"), ("additionalProperties", "[key]")):
        if isinstance(child := prop.get(key), dict):
            lines.extend(_field_help(child, path + suffix))
    for keyword in ("anyOf", "oneOf", "allOf"):
        for variant in prop.get(keyword, ()):
            lines.extend(_field_help(variant, path))
    return lines


def _documented_signature(signature: str, description: str, fields: dict[str, Any]) -> str:
    lines = ["// " + " ".join(description.split())] if description else []
    lines.append(signature)
    for key, prop in fields.items():
        lines.extend(_field_help(prop, key))
    return "\n".join(lines)


def _signature(
    name: str, schema: dict[str, Any], *, expanded: bool = False, description: str = "",
) -> str:
    spec = SHORTCUTS.get(name, DEFAULT_SHORTCUT)
    props, description = _script_fields(name, schema, description)
    required = schema.get("required", [])
    keys = list(dict.fromkeys(([spec.first] if spec.first in props else []) + list(required)))
    optional = [key for key in props if key not in keys]
    if not expanded:
        if name == "read_file":
            optional = [key for key in ("offset", "limit") if key in props]
        elif name == "query_jsonl":
            optional = [key for key in ("fields", "where", "limit", "cursor") if key in props]
        elif name == "validate_table":
            optional = [key for key in ("fields", "dry_run", "profile") if key in props]
        elif name not in {"write_file", "bash"}:
            optional = optional[:3]
        if spec.with_meta and "with_meta" not in optional:
            optional.append("with_meta")
    fields = {key: props.get(key, {}) for key in keys + optional}
    result = _SCRIPT_RETURNS.get(name, "unknown" if spec is DEFAULT_SHORTCUT else "string")
    signature = f"tools.{name}(args: {_object_type(fields, required, expanded=expanded)}): Promise<{result}>"
    return _documented_signature(signature, description, fields) if expanded else signature


_WEB_EXAMPLE = """async function research(query) {
  const data = await tools.web_search({query});
  if (typeof data === "string") return data.slice(0, 120);
  const hits = (data?.Result?.WebResults ?? []).filter(hit => hit.Url).slice(0, 3);
  const pages = await Promise.allSettled(hits.map(({Url}) => tools.web_extract({url: Url})));
  return pages.map((p, i) => [hits[i].Url, hits[i].reference_tag,
    p.status === "fulfilled" ? p.value.slice(0, 240) : p.reason.message.slice(0, 120)]);
}
const queries = ["solar capacity 2025", "wind production 2025"];
const results = await Promise.allSettled(queries.map(research));
return results.map((r, i) => [queries[i], r.status === "fulfilled" ? r.value : r.reason.message.slice(0, 120)]);"""


def _batch_example(names: tuple[str, ...]) -> str:
    if "web_search" in names and "web_extract" in names:
        return _WEB_EXAMPLE
    for name, field, inputs in (
        ("web_extract", "url", '["https://example.com/a", "https://example.com/b"]'),
        ("web_search", "query", '["solar capacity 2025", "wind production 2025"]'),
        ("read_file", "path", '["a.md", "b.md", "c.md"]'),
    ):
        if name in names:
            return (
                f"const items = {inputs};\n"
                f"const pages = await Promise.allSettled(items.map({field} => tools.{name}({{{field}}})));\n"
                "return pages.map((p, i) => {\n"
                '  const value = p.status === "fulfilled" ? p.value : p.reason.message;\n'
                '  return [items[i], (typeof value === "string" ? value : JSON.stringify(value)).slice(0, 120)];\n'
                "});"
            )
    return ""


def _local_examples(names: tuple[str, ...]) -> list[str]:
    lines = []
    if "read_file" in names:
        lines.extend([
            'for (const path of ["a.md", "b.md", "c.md"]) {',
            '  const text = await tools.read_file({path});',
            '  console.log(path, text.split("\\n").filter(line => line.includes("TODO")));',
            '}', '',
        ])
    if "bash" in names:
        lines.extend([
            'const env = await tools.bash({command: "pwd && which python3 && python3 --version"});',
            'console.log(env.exit_code, env.stdout, env.stderr);', '',
        ])
        if "edit_file" in names:
            lines.extend([
                'await tools.edit_file({path: "app.py", old_str: "timeout = 10", new_str: "timeout = 30"});',
                'const test = await tools.bash({command: "python -m pytest -q"});',
                'console.log(test.exit_code, test.stdout.slice(-1000), test.stderr.slice(-500));', '',
            ])
    return lines


def describe_run_code(prepared: PreparedTools) -> PreparedTools:
    """Render the initial inventory separately from the live execution bindings."""
    target = prepared.targets.get("run_code")
    if type(target) is not RunCodeTool:
        return prepared
    shortcuts = available_shortcuts(prepared)
    full_hiding = target.exposure_mode == "hide_all_eligible"
    if full_hiding and prepared.route_visible is not None:
        # Stable sessions cache their direct prefix across turns. An eligible
        # method withheld this step must not reappear as an outer definition.
        withheld = {
            name for name, tool in prepared.targets.items()
            if name not in shortcuts and script_route(tool, target.exposure_mode, routed=False)
        }
        if withheld:
            prepared = replace(
                prepared,
                definitions=tuple(view for view in prepared.definitions if view.name not in withheld),
                targets={k: v for k, v in prepared.targets.items() if k not in withheld},
                call_names={k: v for k, v in prepared.call_names.items() if v not in withheld},
            )
    live_routes = _script_routes(prepared, shortcuts, target.exposure_mode)
    allow_refs = "call_tool" in prepared.targets and not prepared.validate_call("call_tool")
    # Discovery extends the executable methods, never the cached run_code schema.
    names = tuple(name for name in shortcuts if name in prepared.targets)
    views = {view.name: view for view in prepared.definitions}
    routes = {name: live_routes[name] for name in names if name in live_routes}
    manager = prepared._tool_exposure
    if manager is not None and manager.stable_prefix:
        for tool in sorted(manager.bootstrap_tools(), key=lambda t: t.name):
            name = tool.name
            if name in prepared.targets:
                continue
            if script_method(tool, routed=True) == name:
                names += (name,)
            elif not allow_refs:
                continue
            if route := script_route(tool, target.exposure_mode, routed=True, by_name=prepared.routes_by_name):
                routes[name] = route
            elif name not in names:
                continue
            views[name] = ToolDefinitionView.from_tool(tool)
    description = target.description
    lines = []
    if full_hiding or routes:
        description = target._purpose + target._usage + target._access
    if routes:
        hidden = ", ".join(routes)
        lines.append("// Hidden tools: " + hidden)
        description += " Use run_code for hidden tools: " + hidden + "."
    example_names = tuple(n for n in names if not full_hiding or n != "read_file")
    if example := _batch_example(example_names):
        lines.extend([example, ""])
    if full_hiding:
        description += " Use native batch arguments when available. " + target.timeout_help
        if "bash" in names:
            description += " For long commands use tools.bash({command, run_in_background: true})."
        if allow_refs or "web_search" in names or "web_extract" in names:
            key = "name" if prepared.routes_by_name else "ref"
            via = f", including those via tools.call({key}, args)" if allow_refs else ""
            description += (f" For independent web searches and page fetches{via}, "
                            "use Promise.allSettled to keep partial results.")
            if not example:
                lines.extend([
                    "// For independent requests to one discovered script-enabled MCP tool",
                    f"const results = await Promise.allSettled(requests.map(args => tools.call({key}, args)));",
                    "// For short text replies. For objects, select the fields you need instead of returning r.value.",
                    'return results.map(r => r.status === "fulfilled" ? r.value : r.reason.message);', "",
                ])
        if "read_file" in names:
            description += " Use plain loops for local files."
        lines.extend(_local_examples(names))
    else:
        lines.append(target.timeout_help)
    lines.append("Pass one object. Omit only for empty args. TypeScript signatures for reference "
                 "(? optional, common options shown):")
    for name in sorted(names, key=lambda key: key not in routes):
        view = views[name]
        public = view.to_schema()
        lines.append(_signature(name, public["input_schema"], expanded=name in routes,
                                description=view.script_description or public["description"]))
    if "web_search" in names:
        lines.append(_WEB_SEARCH_HELP)
    if not names:
        lines.append("No shortcuts.")
    if allow_refs:
        key = "name" if prepared.routes_by_name else "tool_ref"
        lines.append("Discover MCP tools via tool_search outside run_code. For script-enabled MCP tools use "
                     + script_call_signature(by_name=prepared.routes_by_name)
                     + f" with the returned {key} and an object matching input_schema.")
        for name in sorted(routes.keys() - set(names)):
            view = views[name]
            public = view.to_schema()
            schema = public["input_schema"]
            params = _parameter_type({"type": "object", **schema}, expanded=True)
            lines.append(_documented_signature(
                f"tools.call({key}: string, args: {params}): Promise<object | string>",
                f"{name}: {view.script_description or public['description']}", schema.get("properties", {}),
            ))
    if "read_file" in names:
        window = "" if "read_file" in routes else "read_file: 256 KiB plain text by default. "
        lines.append(window + "Set with_meta:true and follow next_offset or "
                     "next_byte_offset as offset or byte_offset before parsing. Filtered: has_more:null.\n"
                     'Single page: return JSON.parse(await tools.read_file({path: "items.json"})).items.length;')
    if "glob" in names and "glob" not in routes:
        lines.append("glob: with_meta:true for paths and truncated.")
    if FILE_BODY_FIELDS.keys() & set(names):
        lines.append(r"File writes run serially. In template literals escape backticks and ${ as \` and \${.")
    if "edit_file" in names and "edit_file" not in routes:
        lines.append("Read first. Match old_str exactly including whitespace, unique unless replace_all:true.")
    if "bash" in names:
        lines.append("Bash runs serially. Check stdout, stderr and exit_code even on nonzero exits. "
                     "Background jobs return job_id, status and lifetime.")
    if "validate_table" in names:
        lines.append("Partial parse throws. Check data_valid on completed scans.")
    view = replace(_RunCodeDefinition.from_tool(target), description=description,
                   shortcuts=shortcuts + (("call",) if allow_refs else ()), help_text="\n".join(lines) + "\n")
    return replace(
        prepared, script_routes=live_routes, allow_direct_fallback=not full_hiding and target.direct_call_policy == "remind",
        script_definitions=tuple(d for d in prepared.definitions if d.name in live_routes),
        definitions=tuple(
            view if d.name == "run_code" else _discovery_view(d, target.exposure_mode, by_name=prepared.routes_by_name)
            for d in prepared.definitions if d.name not in live_routes
        ),
    )


def _strip_code_fence(code: str) -> str:
    lines = code.strip().splitlines(keepends=True)
    if len(lines) >= 3:
        start = lines[0].rstrip().lower()
        if (start[:3] in {"```", "~~~"} and start[3:] in {"", "js", "javascript"}
                and lines[-1] == start[:3]
                and not any(line.strip().startswith(("```", "~~~")) for line in lines[1:-1])):
            return "".join(lines[1:-1])
    return code


@dataclass
class _ChildProgress:
    calls: list[dict[str, Any]] = field(default_factory=list)
    file_changes: list[dict[str, Any]] = field(default_factory=list)
    output: io.StringIO = field(default_factory=io.StringIO)
    confirmed_length: int = 0

    def receipt(self) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "child_calls": len(self.calls),
            "successful_child_calls": sum(c["status"] == "ok" for c in self.calls),
            "calls": self.calls,
        }
        if self.file_changes:
            receipt.update(file_changes_version=2, file_changes=self.file_changes)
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
        if writes:
            error = f"Completed writes before failure: {', '.join(writes)}.\n{error}"
        # Failed tool messages use the post-hook error channel. Never put guest output
        # in raw_output, which bypasses result-text filtering.
        pending = any(c["status"] == "unconfirmed" for c in self.calls)
        output = ""
        if keep_output:
            output = self.output.getvalue()
            if pending:
                output = output[:self.confirmed_length]
        if output:
            error += f"\nPartial output (incomplete):\n{output}"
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


def _encode_result(value: Any) -> str:
    """Use JSON null for non-finite numbers without mutating the tool's data."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except ValueError:
        # parse_constant touches numeric tokens only, never strings like "NaN".
        clean = json.loads(json.dumps(value, ensure_ascii=False), parse_constant=lambda _: None)
        return json.dumps(clean, ensure_ascii=False, allow_nan=False)


def quickjs_available() -> bool:
    if sys.version_info < (3, 11) or getattr(sys, "frozen", False):
        return False
    try:
        import quickjs_rs
    except (ImportError, OSError):
        return False
    return _WORKER.is_file() and hasattr(quickjs_rs, "Runtime")


def _request(name: str, payload: str, prepared: PreparedTools | None) -> tuple[str, dict[str, Any], bool, str]:
    argv = json.loads(payload)
    routed = name == "call"
    by_name = prepared is not None and prepared.routes_by_name
    arity = 2 if routed else 1
    if isinstance(argv, list) and len(argv) == arity - 1:
        argv.append({})  # The native schema still checks required properties.
    if not isinstance(argv, list) or len(argv) != arity or not isinstance(argv[-1], dict):
        if routed:
            raise ValueError("Use " + script_call_signature(by_name=by_name))
        first = SHORTCUTS.get(name, DEFAULT_SHORTCUT).first
        fields = f"{first}: ..." if first else ""
        raise ValueError(f"Use tools.{name}({{{fields}}})")
    if routed and not isinstance(argv[0], str):
        raise ValueError("name must be a string" if by_name else "tool_ref must be a string")
    args = argv[-1]
    label = name
    if routed and prepared is not None:
        if by_name:
            label = argv[0] if argv[0] in prepared.routed_targets else name
        else:
            label = prepared.route_refs.get(argv[0], name)
    if routed:
        if by_name:
            return "call_tool", {"name": argv[0], "arguments": args}, False, label
        return "call_tool", {"tool_ref": argv[0], "arguments_json": json.dumps(args)}, False, label
    with_meta = SHORTCUTS.get(name, DEFAULT_SHORTCUT).with_meta and args.pop("with_meta", False)
    if not isinstance(with_meta, bool):
        raise ValueError(f"{name} with_meta must be a boolean")
    return name, args, with_meta, label


class _ChildStopped(Exception):
    """A host rejection must never be injected into guest JavaScript."""

    def __init__(self, message: str, permission_request: dict | None = None):
        super().__init__(message)
        self.permission_request = permission_request


class _ScriptError(Exception):
    """An uncaught error in the isolated program."""


_Dispatch = Callable[[str, dict[str, Any]], Awaitable[ToolResult]]


def _outer_call_hint(prepared: PreparedTools, args: dict[str, Any]) -> str | None:
    """Only a rejected tools.call has a host-resolved name or reference."""
    name = args["name"] if prepared.routes_by_name else prepared.route_refs.get(args["tool_ref"])
    if not name or name == RunCodeTool.name:
        return None
    routed = name not in prepared.targets
    target = (prepared.routed_targets if routed else prepared.targets).get(name)
    if target is None or script_method(target, routed=routed) is not None:
        return None
    if routed:
        if prepared.validate_routed_call(name):
            return None
    elif prepared.validate_call(name):
        return None
    if any(view.name == name for view in prepared.definitions):
        return f"{name} is an outer tool; call {name} directly outside run_code."
    if routed and not prepared.validate_call("call_tool"):
        return f"{name} is an outer tool; call {name} via call_tool outside run_code."
    return None


async def _dispatch_child(
    dispatch: _Dispatch, tool: str, args: dict[str, Any], with_meta: bool,
    record: dict[str, Any], index: int, notes: dict[int, str],
) -> tuple[str | None, Any]:
    try:
        result = await dispatch(tool, args)
    except ToolInvocationRejected as exc:
        result = exc.to_result()
    label = record["name"]
    if isinstance(result, ChildReply) and result.result_kind == "bash" and result.program_data:
        if exit_code := result.program_data.get("exit_code"):
            notes[index] = f"{label} exited with exit code {exit_code}."
        if job_id := result.program_data.get("job_id"):
            record["job_id"] = job_id
            notes[index] = f"{label} started background task (job_id={job_id}). Script completion does not imply job completion."
    if isinstance(result, ChildReply) and result.write_completed:
        record["write_completed"] = True
        if result.write_paths:
            record["paths"] = result.write_paths
    if not result.success:
        record["status"] = "failed"
        if isinstance(result, ChildReply) and result.result_kind == "bash":
            # Preserve the native failed receipt even when the script handles the exit code.
            return None, result.program_data
        if isinstance(result, ChildReply) and result.error_kind == "business":
            reason = json.dumps((result.error or "")[:200], ensure_ascii=False)
            notes[index] = f"{label} failed: {reason}"
            missing = result.result_kind == "missing_file"
            if missing:
                record["status"] = "missing"
            return ("FileNotFoundError" if missing else "ToolError"), result.error or tool
        message = f"Child {index} ({record['name']}): {result.error}"
        if (result.error or "").startswith("CHILD_TOOL_UNAVAILABLE:"):
            hint = None
            if tool == "call_tool" and isinstance(dispatch, ChildToolScope):
                hint = _outer_call_hint(dispatch.prepared, args)
            if hint:
                message = f"Child {index} ({record['name']}): CHILD_TOOL_UNAVAILABLE: {hint}"
            else:
                message += " Changing arguments cannot enable this tool. Use an available alternative."
        raise _ChildStopped(message, result.permission_request)
    record["status"] = "ok"
    if isinstance(result, ChildReply) and result.page:
        if result.page.get("has_more") or result.page.get("truncated"):
            record["truncated"] = True
            offsets = ", ".join(f"{k}={v}" for k, v in result.page.items() if k.startswith("next_") and v is not None)
            notes[index] = f"{label} output was truncated." + (f" Continue with {offsets}." if offsets else "")
    return None, _child_value(result, with_meta, tool)


@asynccontextmanager
async def _worker_process() -> AsyncIterator[asyncio.subprocess.Process]:
    """Keep ownership through cancellation during spawn, pipe I/O and teardown."""
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-I", str(_WORKER), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=128 * 1024 * 1024,
    ))

    completed = False

    async def reap() -> None:
        try:
            process = await launch
        except (OSError, asyncio.CancelledError):
            return  # A cancelled caller may have raced a failed spawn.
        assert process.stdin and process.stdout
        process.stdin.close()
        if completed and process.returncode is None:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=0.3)
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        # A paused stdout transport can keep wait() pending after exit.
        while await process.stdout.read(65536):
            pass
        await process.wait()

    try:
        yield await asyncio.shield(launch)
        completed = True
    finally:
        if not launch.done() or (not launch.cancelled() and launch.exception() is None):
            cleanup = start_cleanup(reap(), name="quickjs-reap", owner=launch)
            await await_cleanup(cleanup, timeout=5)


def _script_error_hint(message: str, names: set[str]) -> str:
    """Recommend only shortcuts admitted for this invocation."""
    if message.startswith("JSError: SyntaxError:"):
        return "JavaScript (QuickJS) sandbox. Use JavaScript syntax. No Node imports.\n" + message
    prefix = "JSError: ReferenceError: "
    if not message.startswith(prefix):
        return message
    symbol, missing, _ = message[len(prefix):].partition(" is not defined")
    if not missing:
        return message
    if symbol == "print":
        return message + " Use console.log(...) in JavaScript."
    if symbol in {"fs", "open", "require"}:
        options = {"read_file": "path", "glob": "pattern"}
    elif symbol in {"fetch", "XMLHttpRequest"}:
        options = {"web_extract": "url", "web_search": "query"}
    elif symbol in {"process", "Deno", "Bun"}:
        options = {"bash": "command"}
    else:
        return message
    alternatives = [f"await tools.{name}({{{field}}})" for name, field in options.items() if name in names]
    if alternatives:
        return message + " Use " + " or ".join(alternatives) + "."
    return message + " Direct access is unavailable. Use only listed tools."


class RunCodeTool(EventEmittingTool):
    """Run a short JavaScript program against one approved tool snapshot."""

    name = "run_code"
    cancel_on_agent_cancel = True
    _purpose = "JavaScript (QuickJS) sandbox with ES2023, Promise.all and Promise.allSettled. "
    _usage = (
        "Batch or chain calls, compare files, calculate totals or filter large results. "
        "Report only findings or totals via console.log or JSON return. "
    )
    _access = (
        "Await every tool. Use only methods listed here or explicitly enabled by tool_search. "
        "Never retry denied actions. See code for examples."
    )
    description = (
        _purpose + _usage + "Prefer direct tools for a single lookup or full output. " + _access
    )

    def __init__(self, *, exposure_mode: str = "coexist", direct_call_policy: str = "strict") -> None:
        super().__init__()
        self.exposure_mode = exposure_mode
        self.direct_call_policy = direct_call_policy
        self._default_timeout, self._max_timeout = (60, 120) if exposure_mode == "hide_readonly" else (360, 600)

    @property
    def timeout_help(self) -> str:
        total = f"All steps share the timeout (default {self._default_timeout}s, capped at {self._max_timeout}s). "
        if self.exposure_mode == "hide_readonly":
            return total + "Tool waits cannot extend the script deadline."
        return total + f"JS execution is limited to {_JS_TIMEOUT_SECONDS}s. Tool waits count only toward the overall timeout."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "description": {"type": "string", "default": "", "description": "Optional purpose of this program"},
                "code": {
                    "type": "string", "minLength": 1,
                    "description": (
                        "Top-level await. No Node, fs, fetch, process or direct external access. "
                        "Chain dependent steps in the same script. "
                        "Promise.all rejects on the first error. Use Promise.allSettled or try/catch per item "
                        "for missing files, invalid arguments, duplicate queries, failed pages and MCP business errors. "
                        "Report and skip verification challenges. Hooks may replace structured results with text. "
                        "Use BigInt for integers outside the safe Number range. Tool results use BigInt for these. "
                        "Non-finite numbers become null. Fresh state per run. Up to 50 calls share the task budget. "
                        "Send only authorized data. "
                        "Normal approvals resume pending calls. Denials, hook blocks and exhausted budgets stop the script. "
                        "No rollback. Check receipts and never replay completed actions."
                    ),
                },
                "timeout": {
                    "type": "integer", "minimum": 1, "default": self._default_timeout,
                    "description": f"Overall seconds including tool waits, capped at {self._max_timeout}.",
                },
            },
            "required": ["code"],
            "additionalProperties": False,
        }

    async def execute(self, **kwargs: Any) -> ToolResult:
        return await self.invoke(kwargs)

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        notes: dict[int, str] = {}
        result = await self._execute_program(arguments, context, notes)
        if notes:
            summary = "\n".join(f"[Host] Child {i} {notes[i]}" for i in sorted(notes))
            if result.success:
                result.model_context = f"{summary}\n{result.content}"
            else:
                result.error = f"{summary}\n{result.error}"
        return result

    async def _execute_program(
        self, arguments: dict[str, Any], context: ToolInvocationContext | None, notes: dict[int, str],
    ) -> ToolResult:
        if not quickjs_available():
            return ToolResult(success=False, error="run_code requires the run-code extra on Python 3.11+")
        timeout = min(arguments.get("timeout", self._default_timeout), self._max_timeout)
        progress = _ChildProgress()
        code = _strip_code_fence(arguments["code"])
        dispatch = context.invoke_child_tool if context else None
        try:
            async with asyncio.timeout(timeout) as timer:
                if isinstance(dispatch, ChildToolScope):
                    dispatch.script_timeout = timer
                    progress.file_changes = dispatch.file_changes
                # QuickJS excludes async host waits from its own execution timer.
                js_timeout = timeout if self.exposure_mode == "hide_readonly" else _JS_TIMEOUT_SECONDS
                return await self._run(code, dispatch, js_timeout, progress, notes)
        except asyncio.TimeoutError:
            return progress.failure("run_code timed out", keep_output=True)
        except _ChildStopped as exc:
            failure = progress.failure(str(exc))
            failure.permission_request = exc.permission_request
            return failure
        except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
            return progress.failure(f"run_code: {str(exc)[:1024]}")

    async def _run(
        self, code: str, dispatch: _Dispatch | None, js_timeout: int, progress: _ChildProgress, notes: dict[int, str],
    ) -> ToolResult:
        prepared: PreparedTools | None = None
        if isinstance(dispatch, ChildToolScope):
            definition = next(d for d in dispatch.prepared.definitions if d.name == self.name)
            names = set(definition.shortcuts) if isinstance(definition, _RunCodeDefinition) else set()
            prepared = dispatch.prepared
        else:
            names = {*SHORTCUTS, "call"} if dispatch else set()

        # eval_async runs CPU-bound JS synchronously and JS can catch cancellation.
        # Keep the deadline and real tool tasks outside that event loop.
        async with _worker_process() as process:
            return await self._drive(process, code, js_timeout, names, prepared, dispatch, progress, notes)

    async def _drive(
        self, process: asyncio.subprocess.Process, code: str, js_timeout: int, names: set[str],
        prepared: PreparedTools | None, dispatch: _Dispatch | None, progress: _ChildProgress,
        notes: dict[int, str] | None = None,
    ) -> ToolResult:
        if notes is None:
            notes = {}
        assert process.stdin and process.stdout
        writer = process.stdin

        async def send(*items: Any) -> None:
            writer.write(json.dumps(items, ensure_ascii=False, allow_nan=False).encode() + b"\n")
            await writer.drain()

        async def respond(key: int, name: str, payload: str, record: dict[str, Any], index: int) -> None:
            assert dispatch is not None
            try:
                tool, args, meta, label = _request(name, payload, prepared)
            except (ValueError, RecursionError) as exc:
                record["status"] = "failed"
                error, value = "TypeError", f"INVALID_TOOL_ARGUMENTS: {exc}"
                notes[index] = f"{name} failed: INVALID_TOOL_ARGUMENTS"
            else:
                record["name"] = label
                error, value = await _dispatch_child(dispatch, tool, args, meta, record, index, notes)
                if not error:
                    value = _encode_result(value)
            # The worker can finish while a sibling reply is in transit. Its
            # terminal frame (or EOF) on stdout determines the script outcome.
            with suppress(BrokenPipeError, ConnectionResetError):
                await send(key, error, value)

        output_before_call = 0
        try:
            await send(sorted(names), code, js_timeout)
            children = []
            async with asyncio.TaskGroup() as group:
                while line := await process.stdout.readline():
                    kind, *data = json.loads(line)
                    if kind == "call":
                        key, name, payload = data
                        if name not in names or not dispatch:
                            raise _ChildStopped("CHILD_TOOL_UNAVAILABLE: Check available shortcuts.")
                        if len(progress.calls) >= MAX_CALLS:
                            raise _ChildStopped("run_code child call limit reached")
                        # Preserve only output captured between settled calls if the next call times out.
                        if (self.exposure_mode == "hide_all_eligible" and progress.output.tell() > output_before_call
                                and progress.calls and progress.calls[-1]["status"] == "ok"
                                and all(child.done() for child in children)):
                            progress.confirmed_length = progress.output.tell()
                        output_before_call = progress.output.tell()
                        record = {"name": name, "status": "unconfirmed"}
                        progress.calls.append(record)
                        task = group.create_task(respond(key, name, payload, record, len(progress.calls)))
                        children.append(task)
                    elif kind == "log":
                        progress.output.write(data[0])
                    elif kind == "done":
                        progress.output.write(data[0])
                        for child in children:
                            if not child.done() and not child.cancelling():
                                child.cancel()
                        break
                    elif kind == "error":
                        raise _ScriptError(data[0])
                else:
                    raise _ChildStopped("QuickJS worker exited before completing the program")
            # Form the receipt after cancellation cleanup and all fatal checks.
            return ToolResult(success=True, content=progress.output.getvalue(), raw_output=progress.receipt())
        except ExceptionGroup as errors:
            # TaskGroup has joined every child, including foreground Bash cleanup.
            error = next(
                (exc for kind in (_ChildStopped, _ScriptError) for exc in errors.exceptions if isinstance(exc, kind)),
                errors.exceptions[0],
            )
            if isinstance(error, _ScriptError):
                return progress.failure(_script_error_hint(str(error), names), keep_output=True)
            raise error from None
