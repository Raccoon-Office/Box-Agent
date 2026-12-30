"""Read-only, session-local verification of saved workbooks using the built-in Excel skill."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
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

_INCOMPLETE_COMPARISON = (
    "业务比对未完成。先按 issues 核对参数。key 和公式引用用原始列名，rules 只定义新增公式列。"
    "表头改名时，分别用 header_map 和 summary.header_map 指明原始列或计算列到实际表头的对应关系。"
    "summary.by 取原始列，summary.sum 只选 rules 中的列，chart 取自 sum。"
    "请核对原件和最终工作簿，不为通过校验增设辅助表或制作改名副本。"
)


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
    summary = f"{issue['code']} {where}".strip()
    if issue["code"] == "changed_source_format":
        return f"{summary} {issue.get('field', '')}".strip()
    if issue["code"] not in {"chart_mismatch", "chart_length_mismatch"} or "actual" not in issue:
        return summary
    actual = issue["actual"]
    expected = issue.get("expected", {})
    if not actual:
        summary += "，未找到该表的原生图表系列"
    for axis, name in (("cat", "标签"), ("val", "数值"), ("xVal", "X"), ("yVal", "Y")):
        if axis not in (actual or {}) and axis not in expected:
            continue
        if actual:
            summary += f"，{name} {actual.get(axis, '无引用')}"
            if count := actual.get(axis + "_count"):
                summary += f"（{count} 项）"
        if axis in expected:
            summary += f"，{name}应为 {expected[axis]}（{expected['count']} 项）"
    if expected and "cat" not in expected:
        summary += f"，{expected['count']} 个分组行不连续，先核对汇总布局"
    return summary


def _exports_calc_pdf(script: str) -> bool:
    if "--convert-to" not in script:
        return False
    command = script.casefold()
    if "calc_pdf_export" in command:
        return True
    # LibreOffice also infers the filter from the workbook suffix. Accept both
    # a shell command and a Python argument list, but not a different PDF filter.
    return (
        ("soffice" in command or "libreoffice" in command)
        and re.search(r"\.xls[xm]\b", command) is not None
        and re.search(r"""--convert-to[\s,'"=]+pdf(?:[\s,'"]|$)""", command) is not None
    )


class WorkbookChecks:
    """Per-turn evidence. Never infer delivery from a script or the presence of a file."""

    def __init__(self, tool: VerifyExcelTool):
        self.tool = tool
        self.records: dict[str, dict[str, dict]] = {}
        self.outputs: set[str] = set()
        self._print_attempts = 0
        self._preview_advice: Callable[[str], None] | None = None

    def snapshot(self) -> dict:
        return {"records": deepcopy(self.records), "outputs": sorted(self.outputs)}

    def observe(self, files: dict, digests: dict, options: dict, report: dict,
                *, queue_guidance: Callable[[str], None] | None = None) -> None:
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
            labels = options.get("header_map", {})
            key = options.get("key")
            # Rows are matched by source ID even when the ID header is renamed.
            # Input checks cover all source values, independent of requested formulas.
            column = labels.get(field, field) if field else sorted(
                (name, label) for name, label in labels.items()
                if name != key and name != label and name not in options["rules"]
            ) or ""
            return ("rows", options.get("sheet"), key, column)

        def group(kind, field):
            column = summary.get("header_map", {}).get(field, field)
            return (kind, summary.get("sheet"), summary.get("by"), column)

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
                    if report["business"].get("chart_series"):
                        self._preview_advice = queue_guidance
            return
        if report.get("business") == "incomplete":
            records["summary" if summary else "comparison"] = {
                "version": digests["path"], "unverified": _INCOMPLETE_COMPARISON,
                "inputs": {str(files["source"]): digests["source"]} if "source" in files else {},
            }
        if report["status"] in {"error", "unverified"} or report.get("formula_check", {}).get("status") == "unverified":
            reason = "有图表引用无法核实。" if report.get("unverified_chart_links") else "尚未读回或完成公式重算。"
            records["unverified"] = {"version": digests["path"], "unverified": reason}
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
            elif code in {"missing_sheet", "missing_merge", "changed_source_cell", "changed_source_format"} and "preserve" in files:
                record("preserve", issue, "preserve")
            elif code == "missing_text_sheet":
                record(("text", issue["sheet"]), issue)
            else:
                record("workbook", issue)

    async def check_invocation(self, name: str, arguments: dict) -> None:
        # A print export may be intentional or target a different file. Never infer a
        # workbook verdict from script text, reuse a check, or block the operation.
        if self._preview_advice and self._print_attempts < 3 and name in {"execute_code", "bash"}:
            script = arguments.get("code" if name == "execute_code" else "command")
            if isinstance(script, str) and _exports_calc_pdf(script):
                self._print_attempts += 1
                if self._print_attempts == 3:
                    self._preview_advice(
                        "已多次尝试导出分页 PDF。先对照用户的交付要求。需要打印或 PDF 时继续核对分页。"
                        "仅交付工作簿时，打印裁切不能证明图表缺项，请按当前版本的 verify_excel 核对实际引用。"
                        "确需看排版时用数据分析工作流的 scripts/preview_excel.py 整表预览。"
                        "保留必要的复核，要求已满足就交付。"
                    )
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


def _boundary_review(rules: dict[str, str], cells: Mapping[str, object]) -> str:
    """Explain a checked rule without claiming that a hypothetical input occurred."""
    for name, rule in rules.items():
        # Only a difference of two distinct fields with a zero floor, in either order.
        expression = "".join(rule.split())
        match = re.fullmatch(r"max\((0,)?(\w+)-(\w+)(,0)?\)", expression)
        if not match or not (match[1] or match[4]):
            continue
        left, right = match[2], match[3]
        if left != right and left.isidentifier() and right.isidentifier():
            boundary = f"若 {left}=0 且 {right}<0，则 {name}=-{right}>0。"
            # Point to an explicit formula example without inferring a verdict from prose.
            for ref, value in cells.items():
                if not isinstance(value, str):
                    continue
                clause = re.split(r"[。；;]", value, maxsplit=1)[0]
                if "".join(clause.split()).replace("MAX(", "max(") == f"{name}={expression}":
                    return (f"请核对 {ref} 同一行的标题和正文。{name}≥0，0 是下限，不能写成上限。"
                            f"{boundary}只改与规则矛盾的文字，保留已写明条件的正确说明。")
            return boundary + "请在说明里区分这一组合和单独的零值条件，勿把单行结果当作通则。"
    return "留意多个边界条件同时成立时的结果。"


def _acceptance(report: dict, context: ToolInvocationContext | None, source: Path | None, digest: str) -> dict:
    """Separate observed facts from judgments. Never cache the current run's plan."""
    verified, review = [], []
    result = {"verified": verified, "review": review}
    if report["status"] == "valid":
        verified.append("sheets")
        if report.get("formula_check", {}).get("status") == "calculated":
            verified.append("formulas_recalculated")
        result["scope"] = (
            "本版已通过 XLSX 专用结构校验（validate_xlsx.py 的 validate_workbook）。"
            "verified 列出已核实的内容。对照用户要求判断 review，缺哪项只补哪项，否则直接交付。"
            "除非用户要求，空公式缓存、额外预览和另写验证脚本都无需补做。"
        )
        if "added_formulas" in report:
            verified.append("original_cells")
            added = report["added_formulas"]
            if added["count"]:
                review.append("对照新增公式、格式和结果判断是否符合用户要求。"
                              + ("仅展示前 12 个。" if added["count"] > 12 else ""))
    else:
        result["failed"] = [_describe(issue) for issue in _findings(report)[:8]]
        if report.get("unverified_chart_links"):
            review.append("部分图表使用了未能解析的引用，请核对 unverified_chart_links。")
        if report.get("formula_check", {}).get("status") == "unverified":
            review.append("公式未能重算。")
        if report.get("business") == "incomplete":
            review.append(_INCOMPLETE_COMPARISON)
    business = report.get("business")
    # With a chart-only discrepancy the source comparison is still useful.
    only_chart = (report.get("issues") and not report.get("issue_count")
                  and report.get("formula_check", {}).get("status") == "calculated"
                  and all(i["code"] in {"chart_mismatch", "chart_length_mismatch"} for i in report["issues"]))
    if (report["status"] == "valid" or only_chart) and isinstance(business, dict):
        verified.extend(["headers", "source_rows", "rules"])
        if business.get("groups"):
            verified.append("groups")
            if hint := business.get("group_criterion_review"):
                review.append(hint)
        if business.get("chart"):
            verified.append("chart_links")
            if report["status"] == "valid" and (series := business.get("chart_series")):
                result["chart_series"] = {**series, "groups": business["groups"]}
                result["scope"] += (
                    " chart_series 已从保存的原生图表读回，同一系列的标签和数值均覆盖全部分组。"
                    "这不验证外观。确需看排版时用工作流的 scripts/preview_excel.py 整表预览。"
                    "普通 PDF 会按纸张裁切，只有要求打印或 PDF 时才据此调整分页。"
                )
    elif report["status"] == "valid" and "added_formulas" not in report:
        review.append("未逐行核对业务数据。仅在需要比对原始 CSV/TSV 时提供 source、sheet、key、rules。")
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
        facts = business.get("text_key_facts", []) if isinstance(business, dict) else []
        for fact in facts:
            if differences := fact.get("compare"):
                # Keep ambiguous prose out of the hard failure path.
                result.setdefault("compare", []).append({"key": fact["key"], "differences": differences})
                first = differences[0]
                review.insert(0, f"{first['cell']} 提到 {fact['key']}，{first['field']} 写为 {first['stated']}，"
                              f"原始行按规则算得 {first['source_result']}。若指实际数据，请按原行更正或移除非必需示例，勿据此改动正确的公式。")
        if not report["text_review"].get("cells"):
            review.append("未读到说明页的文字或常量。请核对要求的说明是否齐全。")
        else:
            rules = business.get("rules", {}) if "rules" in verified else {}
            guidance = _boundary_review(rules, report["text_review"]["cells"])
            review.append("直接对照 text_review 的说明文字与规则。" + guidance
                          + ("按 text_key_facts 核对实际编号。" if facts else ""))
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
        self, *args, python: str | None = None, runtime_env: Mapping[str, str] | None = None,
        skill_resource: Callable[[str, str], Path | None] | None = None, **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.python = python or (None if getattr(sys, "frozen", False) else sys.executable)
        # Only the last completed check, owned by this workspace's tool instance.
        self._last: _Evidence | None = None
        self._skill_resource = skill_resource
        self.update_runtime_env(runtime_env or {})

    def update_runtime_env(self, values: Mapping[str, str]) -> None:
        python = (values.get("BOX_AGENT_SANDBOX_PYTHON") or values.get("BOX_AGENT_BUNDLED_PYTHON")
                  or values.get("BOX_AGENT_PYTHON"))
        if python and python != self.python:
            self.python = python
            self._last = None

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
            "inputs and formula cells by ID. For renamed columns use header_map on the relevant sheet. "
            "Derive rules from the request, not the saved formulas. "
            "This is the independent readback for the checked rules. Reuse it instead of writing a checker."
        )

    @property
    def parameters(self) -> dict:
        text = {"type": "string", "minLength": 1}
        header_map = {
            "type": "object", "minProperties": 1, "maxProperties": 128,
            "additionalProperties": text,
            "description": "Source or rule name -> actual header on this sheet, only for renamed columns.",
        }
        return {
            "type": "object",
            "properties": {
                "path": text,
                "source": {**text, "description": "Original UTF-8 CSV/TSV path."},
                "sheet": {**text, "description": "Detail sheet with headers in row 1."},
                "key": {**text, "description": "Unique source ID column."},
                "header_map": header_map,
                "rules": {
                    "type": "object", "minProperties": 1, "maxProperties": 64,
                    "additionalProperties": {**text, "maxLength": 512},
                    "description": "Formula column -> expression using source/derived names, + - * /, ceil floor round abs min max.",
                },
                "summary": {
                    "type": "object",
                    "description": "Use a source column for by. Only include columns defined in rules in sum.",
                    "properties": {
                        "sheet": text, "by": text,
                        "header_map": header_map,
                        "sum": {"type": "array", "minItems": 1, "uniqueItems": True, "items": text},
                        "chart": {**text, "description": "Summed field that a native chart must plot by group."},
                    },
                    "required": ["sheet", "by", "sum"], "additionalProperties": False,
                },
                "preserve": {**text, "description": "Original .xlsx for append-only edits. Checks existing cells and styles, reads back added formulas."},
                "text_sheet": {**text, "description": "Optional explanation sheet. Review saved examples against source IDs and rules (up to 120 cells, 3000 characters)."},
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
            for name in ("data-analysis-workflow", "xlsx"):  # Older desktop manifests ship split Skills.
                script = self._skill_resource(name, "scripts/verify_excel.py")
                if script and script.is_relative_to(self._builtin_skills_dir):
                    return script
        return bundled_resource_dir("skills") / "data-analysis-workflow/scripts/verify_excel.py"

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
        if (required | {"summary", "header_map"}) & checks.keys() and not required <= checks.keys():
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
                    digest, _ = await asyncio.to_thread(fingerprint, original)
                    if digest != digests[name]:
                        raise ValueError(f"{name} changed during verification. Check the current version.")
                if report["status"] == "valid" and reused != "report":
                    data = None
                    if calculated.is_file() and calculated.stat().st_size <= 4 * 1024 * 1024:
                        data = await asyncio.to_thread(calculated.read_bytes)
                    self._last = _Evidence(key, digests["path"], json.dumps(report), data)
            if context and isinstance(context.completion_gate, WorkbookChecks):
                gate = context.completion_gate
                gate.observe(files, digests, checks, report, queue_guidance=context.queue_guidance)
                if context.was_generated and context.was_generated(str(files["path"])):
                    gate.outputs.add(str(files["path"]))
            acceptance = _acceptance(report, context, files.get("source"), digests.get("source", ""))
            report = {"status": report["status"], "acceptance": acceptance, **report}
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
