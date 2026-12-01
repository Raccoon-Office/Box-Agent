"""Report independent document capabilities; availability is not task completion."""

import importlib.util
import json
import shutil
import sys


def probe_environment() -> dict[str, object]:
    modules = {}
    for name in ("docx", "pypdf"):
        try:
            modules[name] = {"available": importlib.util.find_spec(name) is not None}
        except (ImportError, ValueError, AttributeError) as exc:
            modules[name] = {"available": False, "error": type(exc).__name__}
    return {
        "python": sys.executable,
        "python_modules": modules,
        "commands": {
            name: shutil.which(name)
            for name in ("node", "pandoc", "soffice", "pdftoppm", "pdfinfo")
        },
    }


if __name__ == "__main__":
    print(json.dumps(probe_environment(), ensure_ascii=False))
