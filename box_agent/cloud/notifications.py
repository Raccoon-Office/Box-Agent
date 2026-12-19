"""Fixed model-facing descriptions for the capabilities granted by 2c."""
from __future__ import annotations

from .contracts import Json

_CATALOG = {
    "session.start": "将任务交给已授权的设备执行",
    "session.search": "查找已授权的执行任务",
    "schedule.draft": "起草定时计划，等你确认后生效",
}


def capability_catalog(snapshot: Json) -> dict[str, str]:
    granted = snapshot.get("assistantCapabilities")
    if not isinstance(granted, list):
        return {}
    return {key: text for key, text in _CATALOG.items() if key in granted}
