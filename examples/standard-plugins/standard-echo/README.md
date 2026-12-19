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

## Format selection

`standard_formats.py` selects one adapter before discovering components. The first applicable row wins; an invalid document never triggers another search. `standard_package.py` owns bounded file reads, path and environment checks, and the single `PackagePlan` used by the CLI, Lab and cloud reinspection. Add ecosystem-specific discovery and translation to the importer, not the host, Skill loader or MCP launcher.

| Manifest | Skill discovery | Default MCP document | Rules |
| --- | --- | --- | --- |
| Root `plugin.json` with `$schema` | `skills/<name>/SKILL.md` only | `mcp.json` only | Agent Plugins 1.0.0. Require both canonical schema IDs when MCP is present, and explicit `type: "stdio"` for local servers. No inline overrides. |
| Root `plugin.json` without `$schema` | `skills/` or declared path | `.mcp.json` or `mcp_config.json`, not both | Legacy: require a portable `version`; conflicting `id`, a second Claude manifest or invalid resources reject the package. |
| `.codex-plugin/plugin.json` | `skills/` or declared path | `.mcp.json` | Platform references in `.app.json` are not MCP services. |
| `.claude-plugin/plugin.json` | `skills/` or declared path | `.mcp.json` | Only this adapter accepts a bare server map in the selected MCP file (no `$schema` or `mcpServers` key) and translates `${CLAUDE_PLUGIN_ROOT}` and `${CLAUDE_PLUGIN_DATA}` path prefixes. |

For the last three rows, `mcpServers` can explicitly select an inline map or a file containing `{"mcpServers":{...}}`, relative to the package root. A document declaring an Agent Plugins schema cannot be reinterpreted as a compatibility document. **Migration:** Codex and Claude packages relying on implicit `mcp_config.json` discovery must explicitly reference it or use `.mcp.json`. Reinspect changed packages and confirm the resulting resources; an earlier grant is not a grant for a different plan.

A native manifest error rejects the package; a malformed `mcp.json` disables only MCP. Invalid individual Skills or servers are skipped, leaving independent entries intact. Skills need a name and description in YAML frontmatter, plus [Agent Skills](https://agentskills.io/specification) field constraints for native packages. Unrelated client files and extension namespaces supply no resources. Whole-tree safety checks still apply. A native string version unsuitable as a portable identifier becomes `native-version-` plus a domain-separated SHA-256 digest. When an optional version is absent, `unversioned-` plus a digest of inspected metadata identifies the plan, **not** the integrity of the entire package. For native packages the manifest contribution is canonicalized without other clients' extensions or unknown fields. This can change a previously derived version once; compare the new plan before authorizing it. The host still verifies the entire package independently.

Use `extensions["com.raccoon"]` for product `slots` and `requiredCapabilities` (a list of nonempty strings). In native, Codex and Claude plans a skipped Skill loses its toggle; a package with no remaining MCP servers loses its panes. Requirements never grant capabilities. For backwards compatibility, non-native imports and cloud admission still honor older top-level requirements as restrictions. They cannot override namespaced requirements or change native resource discovery.

## Inspection and limits

- For an interactive preview use `box-agent-acp --inspect-standard-plugin <selected-directory> --with-diagnostics`. Without this explicit opt-in, a plan with warnings or no usable resources exits nonzero with empty stdout, so older hosts cannot report a full installation. Do not retry without the flag when an older inspector rejects it. The Python API always returns diagnostics.
- Optional `warnings` contains only deduplicated codes: `UNSUPPORTED_COMPONENTS`, `UNSUPPORTED_TRANSPORT`, `INVALID_MCP`, `INVALID_SKILL`, `PLATFORM_REQUIRED`, `UNKNOWN_FIELDS`, `UNSUPPORTED_OPTIONS`. Skipped declarations are not grants. No files are downloaded or scripts started by inspection.
- This slice accepts **stdio** definitions: `command`, optionally `type: "stdio"`, `args` (strings) and `env` (public string configuration). Use a portable executable name or `${PLUGIN_ROOT}/...` command. For path values, use `${PLUGIN_ROOT}` (existing package content) or `${PLUGIN_DATA}` (target/package-private data), alone or followed by `/relative/path`. Use separate argv entries, not a shell command. A slash in an argument such as `@scope/server@latest` is literal, not a request to resolve a package path. Native stdio also supports embedded tokens such as `--cache=${PLUGIN_DATA}/cache`. No ambient expansion, absolute program paths or traversal. No links/junctions, special files, duplicate keys or case-colliding names.
- Inspection accepts at most 4,096 entries below the selected root, counting files and directories. The manifest, inspected `SKILL.md` files and external MCP config may total at most 8 MiB, with a 1 MiB limit per file.
- No HTTP, headers, credential references, connector identity, or automatic permission grants. **Never put secrets in a package**: command arguments and ordinary env literals are public plan data, not a secret store. Validation does not establish that a command or Skill body is safe to execute.

## Compatibility limits

Recognizing a Skill is not evidence that its workflow runs. `agents`, `commands`, `hooks`, `rules` and `sidecars` are not executed. The diagnostics-aware host must distinguish a partial import from a fully supported package. In particular:

- Quota monitors such as [AntigravityQuotaWatcher](https://github.com/wusimpl/AntigravityQuotaWatcher) and [AntigravityQuota](https://github.com/Henrik-3/AntigravityQuota) target an editor extension host, not this Skill/stdio interface. A portable version would need a documented, authorized usage API and a compatible package. The importer does not run editor extensions or collect their credentials.
- Swarm packages such as [Cross-Swarm](https://github.com/bearxiong2k/Cross-Swarm) and [agy-opencode-swarm](https://github.com/erida34/agy-opencode-swarm) rely on platform orchestration such as `/swarm`, rules or companion processes. Importing text cannot provide those facilities. Before claiming compatibility, map those dependencies to supported host capabilities or obtain an independent stdio implementation.

Neither category has been validated end to end. For each candidate, pin an approved revision, check the declared dependencies, then record installation, a real invocation and the same invocation after disable/re-enable in an isolated target. Keep credentials out of the evidence.

## Using the plan

The inspection command only returns a plan. For a local installation the desktop host sends the user's selection and consent to [Agent plugin management](../../../docs/integration/acp-sdk-0.12.md#标准插件运行时更新). The Agent checks the approved files, converts the approved legacy layout to Agent Plugins 1.0.0 (including `mcp.json`), publishes the copy under `$BOX_AGENT_HOME/plugins/packages/standard-echo/root` and manages activation and withdrawal in the same registry as built-in plugins. All logins using that Agent profile share the enabled state. The host checks the running session for name conflicts and verifies that the tools are ready. Cloud deployment keeps its own authorization and synchronization.

The matching local host sets `PLUGIN_ROOT` to the installed copy and `PLUGIN_DATA` to its separate persistent directory. It replaces the two tokens once in arguments and environment values, never in environment keys. Native `cwd` accepts `./…`, `${PLUGIN_ROOT}` or `${PLUGIN_DATA}` and their subdirectories. The default for new local activations is the package root. The runtime rechecks the bound directory before launch. Older projections without `cwd` keep their previous working directory. Targets without the required directories or executable support must reject unsupported bindings rather than inherit a local path.

The [cloud v1 projection](../../../docs/integration/acp-sdk-0.12.md#云端标准插件-v1) requires a separate grant and a matching target. The Agent can bind private persistent data for an installation and run a declared entry point from a checked temporary copy without making the uploaded file executable. Store durable files under `PLUGIN_DATA`, not `PLUGIN_ROOT`. Older hosts and runtimes still support the original interpreter-and-script shape; they do not gain these capabilities by accepting a manifest.

For the isolated source-level check, run `uv run pytest -q tests/test_standard_plugin.py tests/test_standard_plugin_import.py` from the repository root. Set `BOX_AGENT_TEST_FROZEN_ACP` to a freshly built executable to run the same stdout/error tests against the binary as well. The suite discovers the fixture Skill with the existing loader and calls this known server with a real MCP client. It does not install into a user's profile or exercise the desktop/cloud lifecycle.
