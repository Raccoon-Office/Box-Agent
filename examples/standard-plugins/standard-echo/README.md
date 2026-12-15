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

This example intentionally uses the **legacy** layout. To express the same resources as [Agent Plugins 1.0.0](https://agent-plugins.org/specification), use this root `plugin.json`:

```json
{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"standard-echo","version":"1.0.0"}
```

And use **`mcp.json`**, not `.mcp.json`:

```json
{"$schema":"https://agent-plugins.org/schemas/1.0.0/mcp.schema.json","mcpServers":{"standard-echo":{"type":"stdio","command":"python","args":["-I","${PLUGIN_ROOT}/echo_server.py"]}}}
```

- A root `$schema` selects the native format; unknown schemas fail without fallback. Only `skills/<name>/SKILL.md` and `mcp.json` supply resources. No inline or alternate locations are merged. A packaged `./bin/run` command becomes `${PLUGIN_ROOT}/bin/run`. `type: "stdio"` is required. Invalid skills and servers are skipped individually; a malformed MCP document disables MCP and dependent `aux_pane` entries, not independent Skills. Remote transports are not projected. A native string version that cannot be used as a portable identifier is represented by `native-version-` plus a domain-separated SHA-256 digest.
- Without `$schema`, root `plugin.json` keeps the legacy contract: `name` supplies `id`, a portable string `version` is required, conflicting `id` or a second Claude manifest is an error, and invalid resources reject the plan. Optional `requiredCapabilities` is a list of nonempty strings, never inferred as available. Hooks are never run.
- Without a root manifest the inspector recognizes `.codex-plugin/plugin.json` or `.claude-plugin/plugin.json`. It selects one manifest (root before Codex before Claude), never unions declarations. Codex `.app.json` references require the original platform and are not MCP services. Claude `${CLAUDE_PLUGIN_ROOT}` and `${CLAUDE_PLUGIN_DATA}` path prefixes map to the corresponding portable prefixes below. If a native or compatibility manifest omits `version`, `unversioned-` plus a SHA-256 digest of inspected metadata supplies a stable token, **not** an integrity check of the entire package.
- Legacy and compatible manifests may specify `skills` (default `skills/`) and `mcpServers` (inline map or a relative filename containing `{"mcpServers":{...}}`; otherwise at most one of `.mcp.json` and `mcp_config.json`). Paths are relative to the selected package, not a hidden manifest directory. Each Skill needs a name and nonempty description in YAML frontmatter. The plan lists Skills sorted by name, with the directory containing `SKILL.md` as `path`.
- For an interactive preview use `box-agent-acp --inspect-standard-plugin <selected-directory> --with-diagnostics`. Without this explicit opt-in, a plan with warnings or no usable resources exits nonzero with empty stdout, so older hosts cannot report a full installation. Do not retry without the flag when an older inspector rejects it. The Python API always returns diagnostics.
- Optional `warnings` contains only deduplicated codes: `UNSUPPORTED_COMPONENTS`, `UNSUPPORTED_TRANSPORT`, `INVALID_MCP`, `INVALID_SKILL`, `PLATFORM_REQUIRED`, `UNKNOWN_FIELDS`, `UNSUPPORTED_OPTIONS`. Skipped declarations are not grants. No files are downloaded or scripts started by inspection.
- This slice accepts **stdio** definitions: `command`, optionally `type: "stdio"`, `args` (strings) and `env` (public string configuration). Use a portable executable name or `${PLUGIN_ROOT}/...` command. For path values, use `${PLUGIN_ROOT}` (existing package content) or `${PLUGIN_DATA}` (target/package-private data), alone or followed by `/relative/path`. Use separate argv entries, not a shell command. Native stdio also supports embedded tokens such as `--cache=${PLUGIN_DATA}/cache`. No ambient expansion, absolute program paths or traversal. No links/junctions, special files, duplicate keys or case-colliding names.
- Inspection accepts at most 4,096 entries below the selected root, counting files and directories. The manifest, inspected `SKILL.md` files and external MCP config may total at most 8 MiB, with a 1 MiB limit per file.
- No HTTP, headers, credential references, connector identity, or automatic permission grants. **Never put secrets in a package**: command arguments and ordinary env literals are public plan data, not a secret store. Validation does not establish that a command or Skill body is safe to execute.

## Compatibility limits

Recognizing a Skill is not evidence that its workflow runs. `agents`, `commands`, `hooks`, `rules` and `sidecars` are not executed. The diagnostics-aware host must distinguish a partial import from a fully supported package. In particular:

- Quota monitors such as [AntigravityQuotaWatcher](https://github.com/wusimpl/AntigravityQuotaWatcher) and [AntigravityQuota](https://github.com/Henrik-3/AntigravityQuota) target an editor extension host, not this Skill/stdio interface. A portable version would need a documented, authorized usage API and a compatible package. The importer does not run editor extensions or collect their credentials.
- Swarm packages such as [Cross-Swarm](https://github.com/bearxiong2k/Cross-Swarm) and [agy-opencode-swarm](https://github.com/erida34/agy-opencode-swarm) rely on platform orchestration such as `/swarm`, rules or companion processes. Importing text cannot provide those facilities. Before claiming compatibility, map those dependencies to supported host capabilities or obtain an independent stdio implementation.

Neither category has been validated end to end. For each candidate, pin an approved revision, check the declared dependencies, then record installation, a real invocation and the same invocation after disable/re-enable in an isolated target. Keep credentials out of the evidence.

## Using the plan

The host must inspect a stable private staging copy and materialize **that same copy**. Check collisions against all existing target resources before enabling any, resolve the two literal path prefixes against the target's own directories (no environment or shell expansion), and enforce target authorization and capabilities, including interpreter availability. Inspection alone is not an availability signal. Activation, withdrawal, and cloud synchronization are host responsibilities, not side effects of this command.

The matching local host sets `PLUGIN_ROOT` to the installed copy and `PLUGIN_DATA` to its separate persistent directory. It replaces the two tokens once in arguments and environment values, never in environment keys. Native `cwd` accepts `./…`, `${PLUGIN_ROOT}` or `${PLUGIN_DATA}` and their subdirectories. The default for new local activations is the package root. The runtime rechecks the bound directory before launch. Older projections without `cwd` keep their previous working directory. Targets without the required directories or executable support must reject unsupported bindings rather than inherit a local path.

The [cloud v1 projection](../../../docs/integration/acp-sdk-0.12.md#云端标准插件-v1) requires a separate grant and a matching target. The Agent can bind private persistent data for an installation and run a declared entry point from a checked temporary copy without making the uploaded file executable. Store durable files under `PLUGIN_DATA`, not `PLUGIN_ROOT`. Older hosts and runtimes still support the original interpreter-and-script shape; they do not gain these capabilities by accepting a manifest.

For the isolated source-level check, run `uv run pytest -q tests/test_standard_plugin.py tests/test_standard_plugin_import.py` from the repository root. Set `BOX_AGENT_TEST_FROZEN_ACP` to a freshly built executable to run the same stdout/error tests against the binary as well. The suite discovers the fixture Skill with the existing loader and calls this known server with a real MCP client. It does not install into a user's profile or exercise the desktop/cloud lifecycle.
