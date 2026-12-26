"""Read-only, session-local verification of saved workbooks using the built-in Excel skill."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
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
    inputs: tuple[tuple[str, Path, str], ...]


@dataclass
class ExcelReview:
    """One turn's reminder, including a possible checker awaiting its file arguments."""

    key: bytes
    helper: str = ""
    missing: tuple[int, ...] = ()


def _next_step(report: dict) -> str:
    if report["status"] != "valid":
        if any(issue.get("code") == "saved_cache_mismatch" for issue in report["issues"]):
            return ("原件已有的公式缓存与重算值或类型不一致。若重算正确，请在生成时移除错误缓存或写入正确数值，"
                    "保留公式，勿用全表合计填充各组。复验修改后的文件。")
        return ("本次未通过。先核对 issues 和 formula_check 中的首个差异，修正文件或参数后再用 "
                "verify_excel 核对。仅传路径无法复核业务规则。")
    if not isinstance(report.get("business"), dict):
        return ("结构检查通过，未做业务逐行比对。若需核对原始数据，直接给 verify_excel 补 "
                "source、sheet、key、rules，分组和图表可加 summary。无需另装计算器或写校验脚本。")
    return ("所列规则已按源数据逐行独立核验。对照用户要求核对规则和说明文字，只补查缺项。"
            "文件与输入未变时不要另写脚本。再次操作前明确哪项要求未满足、具体缺陷和证据。"
            "若已满足，保留当前版本并交付，无需美化、额外预览或另做副本。")


def _acceptance(report: dict, context: ToolInvocationContext | None, source: Path | None, digest: str) -> dict:
    """Separate observed facts from judgments. Never cache the current run's plan."""
    verified, review = [], []
    result = {"verified": verified, "review": review}
    if context and context.execution_review and context.execution_review.criteria:
        result["criteria"] = {str(i): text for i, text in enumerate(context.execution_review.criteria)}
    if report["status"] != "valid":
        review.append("先处理 issues 或未核实的计算。")
        for issue in report.get("issues", []):
            if issue.get("code") == "saved_cache_mismatch":
                result["defect"] = f"{issue['sheet']}!{issue['cell']} 原件缓存与重算值或类型不同"
                break
    else:
        verified.append("sheets")
    business = report.get("business")
    if report["status"] == "valid" and isinstance(business, dict):
        verified.extend(["headers", "source_rows", "rules"])
        if business.get("groups"):
            verified.append("groups")
        if business.get("chart"):
            verified.append("chart_links")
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
        review.append("直接对照 text_review 与规则。说明内容须自行判断，不能据数值通过判定说明正确。")
        if isinstance(business, dict) and business.get("boundary_examples"):
            review.append("用 boundary_examples 检查多个边界同时成立时的说明。override 是假设输入，results 是规则演算，非原表结果。")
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

    def repeats_row_check(self, review: ExcelReview, name: str, args: dict) -> bool:
        """Advisory only. Check a likely independent re-read against the exact verified files."""
        last = self._last
        if last is None or review.key != last.key or len(last.inputs) < 2:
            return False
        field = {"write_file": "content", "execute_code": "code", "bash": "command"}.get(name)
        code = str(args.get(field) or "")
        helper = Path(str(args.get("path") or "")).name if name == "write_file" else ""
        if helper and helper == review.helper:
            review.helper = ""
        if not code or "--expect" in code:
            return False

        def mentions(ref: str) -> bool:
            return bool(re.search(r"(?<![\w./\\-])" + re.escape(ref) + r"(?![\w./\\-])", code))

        if name == "bash" and review.helper and mentions(review.helper):
            # Never execute or read a helper to infer its intent.
            for var in ["OLDPWD", "PWD", *re.findall(r'(\w+)="\$PWD"', code)]:
                code = code.replace("$" + var + "/", "")
            targets = review.missing
        else:
            reads_rows = ("load_workbook(" in code or "read_excel(" in code) and (
                "csv.reader(" in code or "DictReader(" in code or "read_csv(" in code
            )
            if not reads_rows or not ("assert " in code or "raise " in code):
                return False
            targets = (0, 1)
        missing = tuple(i for i in targets if not any(mentions(str(ref)) for ref in last.inputs[i][:2]))
        if missing and helper.endswith(".py") and "sys.argv" in code:
            review.helper, review.missing = helper, missing
        if missing or ".save(" in code or ".to_excel(" in code:
            return False
        for raw, path, digest in last.inputs:
            if self._resolve_file_path(raw).resolve() != path or self._validate_readable_file(path, raw, text_only=False):
                return False
            if fingerprint(path)[0] != digest:
                return False
        return self._last is last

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
                    inputs = tuple((path if k == "path" else checks[k], original, digests[k])
                                   for k, original in files.items())
                    self._last = _Evidence(key, digests["path"], json.dumps(report), data, inputs)
            report["acceptance"] = _acceptance(report, context, files.get("source"), digests.get("source", ""))
            report.update(file=path, reused=reused, next_step=_next_step(report))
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
