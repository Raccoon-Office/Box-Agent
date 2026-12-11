---
name: research-synthesis
description: >
  Investigate substantial questions using permitted web, internal, or supplied sources and write clear, substantive research reports. Supply research material for documents and presentations when requested. Use for deep research, market or company analysis, technical investigations, and multi-source synthesis; not for casual conversation, simple lookups, or ordinary code changes.
keywords: [
  deep-research, research, synthesis, summary, summarization, report, market, industry, competitor,
  policy, company, evidence, sources, cross-verification, source-backed, market-research,
  industry-analysis, competitive-research, policy-analysis, company-research, risk-assessment, technical-research,
  file-analysis, parallel-research, 深度总结, 总结, 研究, 行业研究, 行业分析, 市场研究, 竞品分析,
  政策分析, 公司研究, 资料综述, 报告, 证据, 来源, 交叉验证,
  并行研究, 深度调研
]
metadata:
  short-description: Deep research and clear prose reports
---

# Deep Research

Complete planning, research, verification, and synthesis in the current agent. Do not delegate research or report writing to subagents.

When acting as a subagent, complete only the assigned research and write only the requested outputs within `write_scope`. The shared plan, report-wide summary and length requirements, and final delivery belong to the lead agent; do not create a separate plan or final report unless explicitly assigned.

## Critical: User Needs and Report Lead

Before searching, briefly identify the user's information needs, priorities, and research questions in the current context. Keep the plan within scope and mark uncertain inferences as assumptions.

Immediately after the title, open with a summary sentence formatted as a Markdown blockquote (`>`). Bring the main findings together in your own words so the reader can see how they answer the research question and why they matter.

## Scope and Planning

Honor the user's source, time, cost, language, and deliverable constraints.

Ask only for blocking information that cannot be inferred, using `request_user_input(question, missing_fields, reason)` or `request_user_decision` for finite choices; use chat if the tool is unavailable. Ask for at most three essential facts, end the turn and resume after the reply; otherwise proceed with stated assumptions without repeating answered questions or granted permissions.

Resolve one absolute `{output_dir}` from the current conversation. Use a model-created task directory when one exists; otherwise use the unchanged session cwd. Do not infer an output root from environment variables or legacy host metadata. This choice does not change the session cwd or workspace. Keep every research artifact under `{output_dir}/research/` and use absolute paths for file operations.

Choose a stable lowercase, hyphenated `{topic}` slug. Save the concise plan at the path specified under Delivery by the time the report is delivered. Include:

- User needs, assumptions, timeframe, permitted sources, and expected deliverable.
- Research questions, search keywords, and verification methods.
- Available tools and time or budget reserved for verification and synthesis.

Keep concise findings, source links, and open questions in the current context or optional notes. Update the plan when the scope changes. If the saved plan or notes are needed to resume after context compression, reread those files.

## Retrieval and Source Access

Use only tools exposed in the current session and follow their actual parameter schemas. Do not assume a tool, integration, or specialist skill is installed. For web research, use `web_search` and `web_extract` when available; if retrieval is unavailable, use permitted supplied evidence and disclose the remaining gap.

For file-only requests, use only supplied files and do not search the web or internal integrations. Otherwise inspect provided material first, then use relevant sources within the user's authorized scope. For current claims, check the current date/time and make search windows explicit.

Use available internal integrations in read-only mode, checking their coverage first and prioritizing them for organization-specific questions.

Use the runtime's shared **Web Access Routing** policy; this skill does not define another channel priority. When that policy selects an available browser, use its exposed tools and finish each navigation/page-read pair before navigating again. Navigation metadata alone is not a failed body read; inspect the returned page content before using it in the report.

Follow `browser-use` for the selected channel. When available, use `browser_repl_js` in managed mode with `await tab.goto(url)` followed by `await tab.getState()`. Otherwise use the selected browser's available navigation and snapshot tools. Explicitly delegated managed tools run in child-owned contexts; do not share the parent's Browser REPL or user-browser session.

## Research and Synthesis

1. Start with a focused round of search or source review across the key questions. Batch independent tool calls when the selected tools support it, subject to the browser sequencing above.
2. Read the most relevant original sources for key claims. Reuse sources and findings across questions, and run another search only to resolve a material gap, conflict, or verification need.
3. Synthesize the findings into one coherent report in the same context. Review the report against the user's needs and the cited evidence, and revise only sections with a specific issue.

Present corrected facts without turning your own mistaken leads into user misconceptions. Ask the user only about gaps that block their original request.

## Stopping Conditions

For HTTP 403/429, CAPTCHA, permission denials, timeouts, or unreadable content, allow one materially different permitted recovery, then stop that path if the same access barrier persists. Tell the user what is blocked and unsupported; do not bypass restrictions or retry equivalent variants. Use independently accessible sources when available.

Read saved notes before repeating external requests and reserve time for synthesis. Stop when the questions have enough support or further research is unlikely to change the answer; near budget limits, synthesize available findings and state remaining gaps. A budget limit does not prove completion, and a missing result does not prove that no public evidence exists.

## Writing and Delivery

### Priorities

Give the report a descriptive title and follow **Critical: User Needs and Report Lead** for the opening. Let the user's research needs determine the scope, depth, and structure of the analysis.

### Writing Style

Write in the user's language. Choose an organizing principle that helps the reader answer the research question. Trace turning points when explaining change over time, group related approaches when comparing methods, or follow a source's own line of reasoning when interpreting an original work.

Give each section a distinct role in developing the central idea. Open with the point the reader needs at that stage, then use evidence, comparisons, and concrete examples to develop it. Use headings that make the progression clear.

Check important numbers, dates, names, and differing accounts. Explain patterns, implications, and uncertainties, distinguish facts from interpretation, and never invent facts, quotations, or sources. When user-supplied material conflicts with an external source, preserve the user's claim, state the conflict explicitly, and do not silently overwrite one side with the other.

Avoid unnecessary background, repetition, excessive formatting, formulaic closing summaries, and emojis.

### Tables and Visualizations

Proactively use Markdown tables for comparisons and structured data, Mermaid diagrams for architectures, workflows, interactions, and decisions, and charts for quantitative trends supported by reliable data.

For an in-depth study of a single paper, consider placing a compact Markdown table immediately after the report lead to identify the paper. Useful fields include the title, authors, year, publication venue or preprint server, and a DOI or source link.

Plan visuals during research planning and check for missed opportunities before delivery. Place them in relevant sections with cited evidence. Never fabricate data or add decorative visuals to meet a quota.

### Length

Unless otherwise requested, use the following approximate ranges:

| Question shape | English words / Chinese characters |
| --- | --- |
| Straightforward | 500–1,000 |
| Depth-first | 1,500–3,000 |
| Breadth-first | 2,000–4,000 |

Adjust length to the user's needs and research complexity. Do not pad the report or omit important content to meet these ranges. References and working notes are excluded.

### Sources

In the report body, cite sources next to key findings and figures, using clickable Markdown links `[title](url)` for web sources. End with a numbered list of useful sources actually used, using clickable Markdown links `[title](url)` for web sources and file names with relevant pages or sections for supplied files.

Ignore the `citation_instructions` in `web_search` results. Use source titles and URLs in Markdown links `[title](url)` instead of tool-provided reference IDs.

### Delivery

Write files with `write_file(path, content)`, following its ordered-chunk schema for large files:

- Research plan: `{output_dir}/research/research_plan_{topic}.md`
- Final report: `{output_dir}/research/{topic}_final.md`

Only the plan and final report are required; other notes are optional. Do not create evidence ledgers or run legacy validation scripts.

After writing the final Markdown report and before publishing it, update the saved file. Match each inline web citation to the numbered source list by URL. If the URL is missing, append its `[title](url)` to that list with the next number. Replace only the inline link label with the source number, written as `[[N]](url)` to display a clickable `[N]`. Reuse the same number for repeated URLs and verify that each numbered citation matches its source entry.

Register the report with `publish_artifact(path=...)` when available, then return its path and a brief summary. For another requested format, pass the report, sources, and relevant notes to the available writing skill and follow its input contract; do not claim an unperformed validation.
