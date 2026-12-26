"""Validate and retire v1 checkpoints without requiring a current Skill reader."""


def validate_retired_checkpoint(state: dict) -> None:
    if (not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != 1
            or not isinstance(state.get("deferred"), dict)
            or not isinstance(state.get("work_attempted"), bool)
            or not isinstance(state.get("recovering"), list)
            or not all(isinstance(name, str) and name.strip() for name in state["recovering"])):
        raise ValueError("Invalid Skill recovery checkpoint")
    for name, item in state["deferred"].items():
        if (not isinstance(name, str) or not name.strip() or not isinstance(item, dict)
                or not isinstance(item.get("identity"), dict)
                or not all(isinstance(item["identity"].get(key), str) for key in ("revision", "source", "path"))
                or not isinstance(item.get("reason"), str) or not item["reason"].strip()):
            raise ValueError("Invalid Skill recovery decision")
