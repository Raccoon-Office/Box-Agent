"""Windows-only PowerPoint worker. The preview controller supplies a private input copy."""

import json
from pathlib import Path
import sys


def export_pdf(source: Path, output: Path) -> str:
    try:
        from pywintypes import com_error
        from win32com import client
    except ImportError as exc:
        raise RuntimeError("PowerPoint 预览需要 pywin32，请设置 BOX_AGENT_OFFICE_PYTHON") from exc

    try:
        app = client.GetActiveObject("PowerPoint.Application")
    except com_error:
        # DispatchEx can still return a shared PowerPoint application.
        app = client.DispatchEx("PowerPoint.Application")
    presentation = app.Presentations.Open(str(source), -1, 0, 0)  # ReadOnly, Untitled, WithWindow
    if Path(presentation.FullName).resolve() != source:
        raise RuntimeError("PowerPoint 未打开本次预览的临时副本")
    try:
        presentation.SaveCopyAs(str(output), 32)  # ppSaveAsPDF
        return str(app.Version)
    finally:
        presentation.Close()


if __name__ == "__main__":
    source, output = (Path(value).resolve() for value in sys.argv[1:])
    try:
        print(json.dumps({"version": export_pdf(source, output)}))
    except Exception as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from None
