"""Send only the explicitly allowed fields to the Analysys-compatible collector."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from http.client import HTTPSConnection

from . import Event


@dataclass(frozen=True)
class Jiguang:
    app_key: str = field(repr=False)

    @classmethod
    def from_environment(cls) -> Jiguang | None:
        key = os.environ.get("BOX_AGENT_JIGUANG_APP_KEY", "")
        return cls(key) if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key) else None

    @property
    def route(self) -> str:
        return hashlib.sha256(f"jiguang:{self.app_key}".encode()).hexdigest()

    def send(self, event: Event) -> None:
        context = {
            "$platform": "python", "$lib": "python", "$lib_version": "1.0.0",
            "$is_login": False, "$debug": 0,
        }
        for key in ("session_id", "stage", "error_code"):
            value = getattr(event, key)
            if value is not None:
                context[key] = value
        # The collector requires xwho. Do not turn individual sessions into new users.
        body = json.dumps([{
            "appid": self.app_key, "xwho": "box-agent", "xwhat": event.name,
            "xwhen": event.timestamp_ms, "xcontext": context,
        }], allow_nan=False).encode("utf-8")
        conn = HTTPSConnection("tongji.xiaohuanxiong.com", timeout=3)
        try:
            conn.request("POST", "/up?appid=" + self.app_key, body,
                         {"Content-Type": "text/plain;charset=UTF-8"})
            response = conn.getresponse()
            if not 200 <= response.status < 300 or json.loads(response.read(4096)).get("code") != 200:
                raise ValueError("analytics delivery declined")
        finally:
            conn.close()
