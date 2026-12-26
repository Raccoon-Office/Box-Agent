"""Read-only, session-local verification of saved workbooks using the built-in Excel skill."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
import tempfile

from ...resource_paths import bundled_resource_dir
from ..base import ToolResult
from ..jupyter_tool import _communicate_sandbox_process, _create_sandbox_process
from .read_tool import ReadTool
from .table_validation import _open_regular, fingerprint


@dataclass(frozen=True)
class _Evidence:
    key: bytes
    workbook: str
    report: str
    calculation: bytes | None


class VerifyExcelTool(ReadTool):
    aliases = ()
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
            "Use this instead of writing a checker. Reuses unchanged checks."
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

    async def execute(self, path: str, refresh: bool = False, **checks) -> ToolResult:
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
