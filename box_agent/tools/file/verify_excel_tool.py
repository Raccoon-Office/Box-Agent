"""Read-only, session-local verification of saved workbooks using the built-in Excel skill."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
import tempfile

from ...resource_paths import bundled_resource_dir
from ..base import ToolInvocationContext, ToolResult
from ..completion_checks import CompletionContext, CompletionIssue
from ..jupyter_tool import _communicate_sandbox_process, _create_sandbox_process
from .read_tool import ReadTool
from .table_validation import _open_regular, fingerprint
from .validate_table_tool import TableCompletionGate


@dataclass(frozen=True)
class _Evidence:
    key: bytes
    workbook: str
    report: str
    calculation: bytes | None


def _findings(report: dict) -> list[dict]:
    # A malformed comparison does not prove that the workbook is wrong.
    return [issue for issue in report.get("issues", ()) if issue.get("code") != "invalid_comparison"]


def _describe(issue: dict) -> str:
    where = "!".join(str(issue[k]) for k in ("sheet", "cell") if issue.get(k))
    return f"{issue['code']} {where}".strip()


class WorkbookChecks:
    """Per-turn evidence. Never infer delivery from a script or the presence of a file."""

    def __init__(self, tool: VerifyExcelTool):
        self.tool = tool
        self.records: dict[str, dict[str, dict]] = {}
        self.outputs: set[str] = set()

    def snapshot(self) -> dict:
        return {"records": deepcopy(self.records), "outputs": sorted(self.outputs)}

    def observe(self, files: dict, digests: dict, options: dict, report: dict) -> None:
        """A narrower check cannot clear a discrepancy or refresh a different field."""
        path = str(files["path"])
        records = self.records.setdefault(path, {})
        summary = options.get("summary") or {}

        def record(scope, issue=None, source=None):
            key = json.dumps([scope, str(files[source]) if source else ""], ensure_ascii=False)
            records[key] = {
                "version": digests["path"], "issue": _describe(issue) if issue else "",
                "inputs": {str(files[source]): digests[source]} if source else {},
            }

        # Scope follows the columns being checked, so a corrected rule can
        # replace a mistaken rule without losing checks on other columns.
        def rows(field=""):
            return ("rows", options.get("sheet"), options.get("key"), field)

        def group(kind, field):
            return (kind, summary.get("sheet"), summary.get("by"), field)

        if report["status"] == "valid":
            record("workbook")
            records.pop("unverified", None)
            if "preserve" in files:
                record("preserve", source="preserve")
            if "text_sheet" in options:
                record(("text", options["text_sheet"]))
            if "source" in files and isinstance(report.get("business"), dict):
                records.pop("comparison", None)
                if summary:
                    records.pop("summary", None)
                record(rows(), source="source")
                for field in options["rules"]:
                    record(rows(field), source="source")
                for field in summary.get("sum", ()):
                    record(group("sum", field), source="source")
                if summary.get("chart"):
                    record(group("chart", summary["chart"]), source="source")
            return
        if report.get("business") == "incomplete":
            records["summary" if summary else "comparison"] = {
                "version": digests["path"], "unverified": "业务比对未完成，请核对字段和规则。",
                "inputs": {str(files["source"]): digests["source"]} if "source" in files else {},
            }
        if report["status"] in {"error", "unverified"} or report.get("formula_check", {}).get("status") == "unverified":
            records["unverified"] = {"version": digests["path"], "unverified": "尚未读回或完成公式重算。"}
        for issue in _findings(report):
            code = issue["code"]
            field = issue.get("field", "")
            if code == "chart_mismatch" and "source" in files:
                record(group("chart", summary.get("chart", field)), issue, "source")
            elif code in {"input_mismatch", "cell_mismatch", "missing_formula"} and "source" in files:
                if issue.get("sheet") == summary.get("sheet") and summary:
                    record(group("sum", field), issue, "source")
                else:
                    record(rows("" if code == "input_mismatch" else field), issue, "source")
            elif code in {"missing_sheet", "missing_merge", "changed_source_cell"} and "preserve" in files:
                record("preserve", issue, "preserve")
            elif code == "missing_text_sheet":
                record(("text", issue["sheet"]), issue)
            else:
                record("workbook", issue)

    async def check_invocation(self, name: str, arguments: dict) -> None:
        # Capture delivery intent even when the receipt fails schema validation
        # and the next response is ordinary text. Do not intercept any operation.
        if name == "publish_artifact" and arguments.get("action", "publish") == "publish":
            if isinstance(path := arguments.get("path"), str):
                self.outputs.add(path)
        if name == "report_execution_result" and arguments.get("outcome") == "completed":
            changes = arguments.get("changes")
            if isinstance(changes, list):
                self.outputs.update(c["reference"] for c in changes
                                    if isinstance(c, dict) and isinstance(c.get("reference"), str))

    def execution_result_reported(self, outcome: str) -> None:
        # An explicit partial/blocked result acknowledges limitations. Retain
        # evidence in case the agent subsequently makes a new completion claim.
        self.outputs.clear()

    async def check_delivery(self, outputs: set[str]) -> CompletionIssue | None:
        self.outputs = outputs.copy()
        return await self.check()

    async def check(self) -> CompletionIssue | None:
        if not self.outputs or not self.records:
            return None
        return await asyncio.to_thread(self._check_versions, sorted(self.outputs))

    def _check_versions(self, outputs: list[str]) -> CompletionIssue | None:
        seen: dict[str, str | None] = {}

        def current(name: str) -> str | None:
            if name not in seen:
                path = Path(name)
                try:
                    if path.resolve() != path or self.tool._validate_readable_file(path, name, text_only=False):
                        return None
                    seen[name] = fingerprint(path)[0]
                except (OSError, RuntimeError, ValueError):
                    seen[name] = None
            return seen[name]

        # A verified draft may have been copied over the deliverable. Reuse
        # only the matching bytes, scope and original input, never its name.
        verified = {
            (item["version"], scope): item
            for checks in self.records.values() for scope, item in checks.items()
            if item.get("issue") == "" and "version" in item
        }
        uris = {Path(name).as_uri(): name for name in self.records}
        # An obsolete result must not hide a current failure or incomplete check.
        incomplete = stale = None
        for ref in outputs:
            try:
                name = uris.get(ref) or str(self.tool._resolve_file_path(ref).resolve())
            except (ValueError, OSError, RuntimeError):
                continue
            records = self.records.get(name)
            if not records:
                continue
            version = current(name)
            for scope, record in records.items():
                # Older snapshots stored incomplete checks without a version.
                if version != record.get("version", version):
                    record = verified.get((version, scope), record)
                files = {name: record.get("version", version), **record.get("inputs", {})}
                changed = next((path for path, digest in files.items() if current(path) != digest), None)
                if changed:
                    stale = stale or CompletionIssue(
                        "WORKBOOK_CHECK_STALE",
                        f"{ref}: {Path(changed).name} 已变更或无法确认版本，请复核受影响的项目或说明限制。",
                        advisory=True,
                    )
                elif reason := record.get("unverified"):
                    incomplete = incomplete or CompletionIssue("WORKBOOK_UNVERIFIED", f"{ref}: {reason}", advisory=True)
                elif problem := record["issue"]:
                    return CompletionIssue(
                        "WORKBOOK_CHECK_FAILED",
                        f"{ref}: {problem}。请核对文件或规则后复验，仍有缺口请报告 partial。", advisory=True,
                    )
        return incomplete or stale


def _acceptance(report: dict, context: ToolInvocationContext | None, source: Path | None, digest: str) -> dict:
    """Separate observed facts from judgments. Never cache the current run's plan."""
    verified, review = [], []
    result = {"verified": verified, "review": review}
    if report["status"] == "valid":
        verified.append("sheets")
    else:
        result["failed"] = [_describe(issue) for issue in _findings(report)[:8]]
        if report.get("formula_check", {}).get("status") == "unverified":
            review.append("公式未能重算。")
        if report.get("business") == "incomplete":
            review.append("业务比对未完成，检查字段和规则。")
    business = report.get("business")
    if report["status"] == "valid" and isinstance(business, dict):
        verified.extend(["headers", "source_rows", "rules"])
        if business.get("groups"):
            verified.append("groups")
        if business.get("chart"):
            verified.append("chart_links")
    elif report["status"] == "valid":
        review.append("未逐行核对业务数据。需要时提供 source、sheet、key、rules。")
    if source and context:
        for gate in context.capability_gates:
            if not isinstance(gate, TableCompletionGate):
                continue
            status = gate.input_status(source, digest)
            if status == "validated":
                verified.append("source_scan_unchanged")
            elif status == "missing":
                review.append("源表尚无正式校验。使用 validate_table 传入字段规则并设 dry_run=false，试运行不算正式校验。")
            elif status in {"changed", "invalid"}:
                review.append("源表内容已变或校验有误，请核对源表报告。")
    if "text_review" in report:
        review.append("说明文字需对照规则判断。")
        if isinstance(business, dict) and business.get("boundary_examples"):
            review.append("boundary_examples 为假设输入的规则演算。")
        if report["text_review"].get("truncated"):
            review.append("文字截断，只补读遗漏的说明。")
        if "text_formulas" in report:
            review.append("text_formulas 是说明页实际执行的公式，检查是否误把公式示例当作计算。")
    return result


class VerifyExcelTool(ReadTool):
    aliases = ()
    uses_invocation_context = True
    max_result_size_chars = None

    def __init__(
        self, *args, python: str | None = None,
        skill_resource: Callable[[str, str], Path | None] | None = None, **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.python = python or (None if getattr(sys, "frozen", False) else sys.executable)
        # Only the last completed check, owned by this workspace's tool instance.
        self._last: _Evidence | None = None
        self._skill_resource = skill_resource

    async def create_completion_gate(self, context: CompletionContext) -> WorkbookChecks:
        return WorkbookChecks(self)

    async def restore_completion_gate(self, context: CompletionContext, state: dict) -> WorkbookChecks:
        gate = WorkbookChecks(self)
        gate.records = state["records"]
        gate.outputs.update(state["outputs"])
        return gate

    @property
    def name(self) -> str:
        return "verify_excel"

    @property
    def description(self) -> str:
        return (
            "Verify a saved .xlsx on a copy. Scans formulas, errors, chart links and filters. "
            "For editable CSV/TSV models supply source, sheet, key and rules together to check ALL "
            "inputs and formula cells by ID. Derive rules from the request, not the saved formulas. "
            "This is the independent readback for the checked rules. Reuse it instead of writing a checker."
        )

    @property
    def parameters(self) -> dict:
        text = {"type": "string", "minLength": 1}
        return {
            "type": "object",
            "properties": {
                "path": text,
                "source": {**text, "description": "Original UTF-8 CSV/TSV path."},
                "sheet": {**text, "description": "Detail sheet with headers in row 1."},
                "key": {**text, "description": "Unique source ID column."},
                "rules": {
                    "type": "object", "minProperties": 1, "maxProperties": 64,
                    "additionalProperties": {**text, "maxLength": 512},
                    "description": "Formula column -> expression using source/derived names, + - * /, ceil floor round abs min max.",
                },
                "summary": {
                    "type": "object",
                    "properties": {
                        "sheet": text, "by": text,
                        "sum": {"type": "array", "minItems": 1, "uniqueItems": True, "items": text},
                        "chart": {**text, "description": "Summed field that a native chart must plot by group."},
                    },
                    "required": ["sheet", "by", "sum"], "additionalProperties": False,
                },
                "preserve": {**text, "description": "Original .xlsx for append-only preservation checks."},
                "text_sheet": {**text, "description": "Optional sheet of explanations. Returns static text for you to review (120 cells, 3000 characters)."},
                "refresh": {"type": "boolean", "description": "Force fresh recalculation, e.g. for volatile data."},
            },
            "required": ["path"], "additionalProperties": False,
        }

    def _prepare(self, directory: Path, arguments: dict):
        files = {}
        for name in ("path", "source", "preserve"):
            if name not in arguments:
                continue
            raw = arguments[name]
            path = self._resolve_file_path(raw).resolve()
            if denial := self._validate_readable_file(path, raw, text_only=False):
                return denial
            suffix = path.suffix.lower()
            if suffix not in ((".csv", ".tsv") if name == "source" else (".xlsx",)):
                raise ValueError(f"Unsupported {name} file type: {suffix}")
            files[name] = path
            arguments[name] = name + suffix

        # The worker never opens user paths. Hash the exact bytes copied, then
        # compare against the live originals before accepting a new report.
        digests = {}
        for name, path in files.items():
            snapshot = directory / arguments[name]
            with _open_regular(path) as src, snapshot.open("wb") as dest:
                shutil.copyfileobj(src, dest)
            digests[name] = fingerprint(snapshot)[0]
        identity = [arguments, {name: (str(path), digests[name]) for name, path in files.items()}]
        key = sha256(json.dumps(identity, sort_keys=True, allow_nan=False).encode()).digest()
        (directory / "check.json").write_text(json.dumps(arguments), encoding="utf-8")
        return files, digests, key

    def _script(self) -> Path:
        # Desktop manifests may place the official Skill at a different depth.
        # A user or project Skill must never supply a native tool's executable.
        if self._skill_resource and self._builtin_skills_dir:
            script = self._skill_resource("xlsx", "scripts/verify_excel.py")
            if script and script.is_relative_to(self._builtin_skills_dir):
                return script
        return bundled_resource_dir("skills") / "document-skills/xlsx/scripts/verify_excel.py"

    async def _run(self, directory: Path) -> dict:
        if not self.python:
            raise ValueError("Excel verification needs the managed Python runtime with openpyxl")
        script = await asyncio.to_thread(self._script)
        proc = await _create_sandbox_process(
            self.python, "-I", "-B", "-X", "utf8", str(script),
            cwd=directory, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await _communicate_sandbox_process(proc, operation="verify_excel", timeout=90)
        if proc.returncode:
            details = err.decode("utf-8", "replace").strip().splitlines()
            raise ValueError(details[-1][:400] if details else f"Excel verifier exited with {proc.returncode}")
        return json.loads(out)

    async def _invoke_validated(self, arguments: dict, *, context: ToolInvocationContext | None) -> ToolResult:
        return await self.execute(**arguments, context=context)

    async def execute(self, path: str, refresh: bool = False, *, context: ToolInvocationContext | None = None,
                      **checks) -> ToolResult:
        required = {"source", "sheet", "key", "rules"}
        if (required | {"summary"}) & checks.keys() and not required <= checks.keys():
            return ToolResult(success=False, error="Provide source, sheet, key and rules together for a row check.")
        arguments = {"path": path, **checks}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                prepared = await asyncio.to_thread(self._prepare, directory, arguments)
                if isinstance(prepared, ToolResult):
                    return prepared
                files, digests, key = prepared
                if refresh:
                    self._last = None
                last = self._last
                calculated = directory / "calc" / arguments["path"]
                if last and key == last.key:
                    report = json.loads(last.report)
                    reused = "report"
                else:
                    reused = "none"
                    if last and last.calculation and last.workbook == digests["path"]:
                        calculated.parent.mkdir()
                        await asyncio.to_thread(calculated.write_bytes, last.calculation)
                        reused = "calculation"
                    report = await self._run(directory)
                    report["workbook_sha256"] = digests["path"]
                    report.pop("file", None)
                for name, original in files.items():
                    if (await asyncio.to_thread(fingerprint, original))[0] != digests[name]:
                        raise ValueError(f"{name} changed during verification. Check the current version.")
                if report["status"] == "valid" and reused != "report":
                    data = None
                    if calculated.is_file() and calculated.stat().st_size <= 4 * 1024 * 1024:
                        data = await asyncio.to_thread(calculated.read_bytes)
                    self._last = _Evidence(key, digests["path"], json.dumps(report), data)
            if context and isinstance(context.completion_gate, WorkbookChecks):
                gate = context.completion_gate
                gate.observe(files, digests, checks, report)
                if context.was_generated and context.was_generated(str(files["path"])):
                    gate.outputs.add(str(files["path"]))
            report["acceptance"] = _acceptance(report, context, files.get("source"), digests.get("source", ""))
            report.update(file=path, reused=reused)
            valid = report["status"] == "valid"
            result = ToolResult(
                success=valid, raw_output=report, content=json.dumps(report, ensure_ascii=False),
                error=None if valid else f"Excel check {report['status']}. See issues and formula_check.",
            )
            if valid:
                result._inspection_keys = (key,)
            return result
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            return ToolResult(success=False, error=f"Excel verification unavailable: {exc}")
