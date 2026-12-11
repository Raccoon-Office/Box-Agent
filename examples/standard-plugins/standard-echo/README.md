# Standard echo 1.0.0

Use **this same directory**, including `.mcp.json`, as the fixture for both targets. Its Skill asks for one stdio MCP `echo` call; input `{"text":"hello 01"}` returns the text `hello 01`. Running the tool requires Python 3 available as `python` on the **selected target**. It uses only the standard library, with no credentials, network calls or persistent state.

## Inspect, without running the package

From a trusted working directory (the repository root for this example):

```sh
uv run box-agent-acp --inspect-standard-plugin examples/standard-plugins/standard-echo
```

With a standalone runtime, invoke its `bin/box-agent-acp` (`.exe` on Windows) with the same argument and selected directory. This is a one-shot process, **not** an ACP request. On exit 0 stdout is one newline-terminated UTF-8 JSON object. Actual output for this directory:

```json
{"id": "standard-echo", "mcpServers": {"standard-echo": {"args": ["-I", "${PLUGIN_ROOT}/echo_server.py"], "command": "python"}}, "skills": [{"name": "standard-echo", "path": "skills/standard-echo"}], "version": "1.0.0"}
```

Parse the whole object, not its key order or whitespace. Errors exit nonzero with empty stdout and a human-readable diagnostic on stderr; discard the entire plan. No resource is published, on success or failure. In Python the same read-only operation is `box_agent.plugins.standard_package.inspect_standard_plugin(directory)`.

## Package contract

- Select exactly one `plugin.json` or `.claude-plugin/plugin.json`. `name` supplies `id`; `version` is a required string, not a number. A second manifest or contradictory `id` is an error. Identifiers and version use portable ASCII tokens (start with a letter or digit; subsequent characters can also be `.`, `-`, `_`, `+`). Optional `requiredCapabilities` is a list of nonempty strings, returned if declared, never inferred as available. Hook declarations are not processed.
- Optional `skills` names a package-relative directory; default `skills/`. Its `SKILL.md` files must have valid YAML frontmatter with a name and a nonempty description. Each output `path` is the **directory containing** `SKILL.md`, relative to the selected package using `/`. Skills are sorted by name. No implicit profile, built-in, expert or connector discovery occurs.
- Optional `mcpServers` is an inline server map or a relative filename containing `{"mcpServers":{...}}`. When omitted, at most one of `.mcp.json` and `mcp_config.json` supplies the map. Paths in the compatible manifest are still relative to the selected directory, not `.claude-plugin/`. Absent default resources yield `skills: []`, `mcpServers: {}`; missing explicitly referenced resources are errors.
- This slice accepts **stdio** definitions: `command`, optionally `type: "stdio"`, `args` (strings) and `env` (public string configuration). Use a portable executable name or `${PLUGIN_ROOT}/...` command. For path values, use `${PLUGIN_ROOT}` (existing package content) or `${PLUGIN_DATA}` (target/package-private data), alone or followed by `/relative/path`. Use separate argv entries, not a shell command or `--flag=${...}` interpolation. No ambient variables, absolute paths or traversal. No links/junctions, special files, duplicate keys or case-colliding names.
- Inspection accepts at most 4,096 entries below the selected root, counting files and directories. The manifest, inspected `SKILL.md` files and external MCP config may total at most 8 MiB, with a 1 MiB limit per file.
- No HTTP, headers, credential references, connector identity, or automatic permission grants. **Never put secrets in a package**: command arguments and ordinary env literals are public plan data, not a secret store. Validation does not establish that a command or Skill body is safe to execute.

## Using the plan

The host must inspect a stable private staging copy and materialize **that same copy**. Check collisions against all existing target resources before enabling any, resolve the two literal path prefixes against the target's own directories (no environment or shell expansion), and enforce target authorization and capabilities, including interpreter availability. Inspection alone is not an availability signal. Activation, withdrawal, and cloud synchronization are host responsibilities, not side effects of this command.

For the isolated source-level check, run `uv run pytest -q tests/test_standard_plugin.py` from the repository root. Set `BOX_AGENT_TEST_FROZEN_ACP` to a freshly built executable to run the same stdout/error tests against the binary as well. The suite discovers the fixture Skill with the existing loader and calls this known server with a real MCP client. It does not install into a user's profile or exercise the desktop/cloud lifecycle.
