"""Fixed provider-facing entry point for discovered tools.

The engine resolves this entry before invocation; this object never forwards calls.
"""
from .base import Tool, ToolResult


class CallTool(Tool):
    def __init__(self, *, by_name: bool = False):
        self.by_name = by_name

    @property
    def name(self) -> str:
        return "call_tool"

    @property
    def description(self) -> str:
        if self.by_name:
            return (
                "Invoke a discovered tool on the next step. Use its exact name and an arguments "
                "object matching its input_schema. Do not serialize the object into a string."
            )
        return "After discovery returns, call its tool_ref on the next model step. Supply only tool_ref and arguments_json."

    @property
    def parameters(self) -> dict:
        if self.by_name:
            return {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1},
                    "arguments": {"type": "object", "additionalProperties": True},
                },
                "required": ["name", "arguments"],
                "additionalProperties": False,
            }
        return {
            "type": "object",
            "properties": {
                "tool_ref": {"type": "string", "description": "Copy the tool_ref returned by discovery."},
                "arguments_json": {
                    "type": "string",
                    "description": 'Serialize the entire target input object as a JSON string, e.g. "{\\"query\\":\\"example\\"}". Include any target fields such as title inside this string.',
                },
            },
            "required": ["tool_ref", "arguments_json"],
            "additionalProperties": False,
        }

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(success=False, error="call_tool must be resolved by the tool engine.")
