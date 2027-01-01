# Box-Agent Documentation

Use this index to find the current source-of-truth document for each subsystem.
The root [README](../README.md) and [中文 README](../README_CN.md) are the
product quick start; files here cover implementation, deployment, and host
contracts.

## Build and operate

| Topic | English | 中文 |
| --- | --- | --- |
| Layered architecture and ownership | [Architecture](ARCHITECTURE.md) | [分层架构](ARCHITECTURE_CN.md) |
| Development and extension; browser install and managed Playwright SDK (`cli.py`, `tools/skill_execution_env.py`) | [Development Guide](DEVELOPMENT_GUIDE.md) | [开发指南](DEVELOPMENT_GUIDE_CN.md) |
| Understand Anything code map | [Code Map Guide](UNDERSTAND_ANYTHING.md) | [代码图谱指南](UNDERSTAND_ANYTHING_CN.md) |
| Production and runtime packaging | [Production Guide](PRODUCTION_GUIDE.md) | [生产指南](PRODUCTION_GUIDE_CN.md) |
| Maintainer review | [Review Guide](REVIEW_GUIDE.md) | [维护者 Review 指南](REVIEW_GUIDE_CN.md) |
| Pull request review standard | [PR Review Standard](PR_REVIEW_STANDARD.md) | [PR 审查规范](PR_REVIEW_STANDARD_CN.md) |
| Review design context | [Design index](design/README.md) | Same document |
| Review change history | [Change index](changes/README.md) | Same document |
| Current published/unreleased state | [Release State](RELEASE_STATE.md) | Same document |
| Third-party model API behavior | [Third-party API Compatibility](THIRD_PARTY_API_COMPATIBILITY.md) | Same document |
| DSH migration capability inventory (design, not implemented) | — | [现有能力盘点与 DSH 迁移表](DSH_MIGRATION_INVENTORY_CN.md) |
| Cross-engine behavior contracts (Box source baseline executed) | — | [首批行为集成测试基线](DSH_BEHAVIOR_BASELINE_CN.md) |

## Core runtime behavior

| Topic | English | 中文 |
| --- | --- | --- |
| Context compaction and summarization | [Context Compression](CONTEXT_COMPRESSION.md) | [上下文压缩](CONTEXT_COMPRESSION_CN.md) |
| Workflow ownership and third-party Skill recovery | [Workflow Ownership](WORKFLOW_OWNERSHIP.md) | Same document |
| Flat sub-agent request and derived policy | [Sub-agent Delegation](SUB_AGENT_DELEGATION.md) | [子 Agent 委派](SUB_AGENT_DELEGATION_CN.md) |
| Agent session and scoped plugin lifecycle | [Agent Session](AGENT_SESSION.md) | Same document |
| Session shell selection and managed Python guidance (`session_assembly.py`, `tools/bash_tool.py`, `tools/runtime.py`, ACP environment refresh) | [Shell and managed runtime guidance](AGENT_SESSION.md#shell-and-managed-runtime-guidance) | Same document |
| Persistent memory integration | [Memory Integration](MEMORY_INTEGRATION.md) | Same document |
| Hosted login recovery | [Hosted login recovery](hosted-auth-recovery.md) | Same document |
| Hosted web image search | [Web Image Search](WEB_SEARCH_IMAGE_SEARCH.md) | [联网文搜图](WEB_SEARCH_IMAGE_SEARCH_CN.md) |
| Local video frame analysis | [Video Reading](VIDEO_READING.md) | Same document |
| Controlled HTML PPTX compiler | [PPTX Architecture](PPTX_CONTROLLED_HTML_ARCHITECTURE.md) | [PPTX 架构](PPTX_CONTROLLED_HTML_ARCHITECTURE_CN.md) |
| Controlled HTML PPTX development and extension | [PPTX Development Guide](PPTX_CONTROLLED_HTML_DEVELOPMENT.md) | [PPTX 开发与扩展手册](PPTX_CONTROLLED_HTML_DEVELOPMENT_CN.md) |
| PPT Skill browser preflight and CLI export fallback (`pptx/scripts`, `BOX_AGENT_SKILL_ENTRY`) | [PPT Skill](../box_agent/skills/document-skills/pptx/SKILL.md), [editable export](../box_agent/skills/document-skills/pptx/references/html-editable.md), [HTML authoring](../box_agent/skills/document-skills/pptx/references/html-first.md), [host runtime](../box_agent/skills/document-skills/pptx/references/runtime-office-raccoon.md) | Same documents |
| Web design Skill: poster recommendation keywords and mobile preview output (`layoutWidth`, `overflow`) | [HTML design Skill](../box_agent/skills/html-templates/SKILL.md), [preview script](../box_agent/skills/html-templates/scripts/preview.cjs) | Same documents |

## ACP host integration

Start with the [ACP integration index](INTEGRATION.md), then open the specific
wire contract:

- [Structured input and selection policy](integration/acp-sdk-0.12.md#2a输入事实与-agent-职责): `input_context`,
  `selection_context`, `database_context`, projection and idempotency.
- [Host progress events](integration/host-progress-events.md): sub-agent, plan,
  todo, goal, and other structured tool activity; session correlation for model
  requests and MCP tool calls.
- [MCP Apps and session recovery](integration/mcp-apps.md): host integration,
  ordinary MCP tool session recovery and status notifications (`mcp_loader.py`,
  ACP MCP status handling).
- [Expert packages / 专家与专家团云端接入](integration/expert-packages.md): download
  references, capability negotiation, dependency errors, and runtime release checks.
- [Artifact protocol](ARTIFACT_PROTOCOL.md): generated file discovery and host
  rendering.
- [Action Hint protocol](ACTION_HINT_PROTOCOL.md): model-generated navigation
  hints.
- [Environment Context protocol](ENV_CONTEXT_PROTOCOL.md): host facts injected
  into a session.
- [Filesystem Policy protocol](FILESYSTEM_POLICY_PROTOCOL.md): workspace roots,
  extra allowed directories, and permission negotiation.
- [Memory Match protocol](MEMORY_MATCH_PROTOCOL.md): explicit and automatic
  recall shown to hosts.
- [Memory Promotion protocol](MEMORY_PROPOSAL_PROTOCOL.md): proposal push, list,
  and apply flows.
- [User Decision protocol](USER_DECISION_PROTOCOL.md) / [用户决策协议](USER_DECISION_PROTOCOL_CN.md):
  public Skill decision cards, runtime-bounded defaults, and same-session resume.

## Documentation maintenance

- Verify behavior against current source and focused tests; the
  `.understand-anything/` graph is navigation help, not the source of truth.
- Keep English/Chinese pairs synchronized in the same change.
- Do not update [Release State](RELEASE_STATE.md) as if development code were
  shipped. Published versions need a real tag, package/release links, artifacts,
  and SHA256 values.
- Changes used by officev3 or another packaged host need runtime
  rebuild/install/probe evidence in addition to source tests.
