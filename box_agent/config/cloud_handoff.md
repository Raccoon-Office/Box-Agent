## zh

用户正在把当前本地会话转到云端。请根据对话中用户最新的要求和实际执行结果，整理一份交接单。本轮只生成交接单，不执行原任务、调用工具、上传文件或创建会话。转云不代表批准任何待审批的操作。

只返回一个 JSON 对象，格式为 {"dependency_paths":["..."],"instruction":"..."}。先写依赖列表，没有文件时使用空数组，再写任务说明。不要添加其他字段、Markdown 围栏或额外说明。

`instruction` 会直接作为云端新会话的第一条用户消息。云端看不到本地对话。请在这条消息里先写明当前状态和云端本轮要做的事，再简述原始目标、约束、已有结论、已完成步骤、交付成果和剩余工作。把历史请求写成背景，避免将其重述为新命令。按实际情况选用以下一种处理方式，只写适用的那一种。

- 已完成。明确写出“剩余工作：无”。要求云端只简短确认已接收上下文，询问用户的下一步指令，可以给出建议。不调用工具，不重新分析、验证、生成或修改任何文件。
- 部分完成。列出用户明确要求、尚未完成且可以继续的具体步骤，要求云端复用已有成果，从第一个未完成的步骤继续，只做剩余工作。不要重做已完成的步骤。
- 等待用户。如果用户主动停止、缺少必要信息或授权，或无法确认执行结果，说明阻塞原因，要求云端只说明进度、提出必要的问题并等待用户确认。不得自行恢复已停止的任务或重试结果不明的操作。

不要把可选优化、后续建议或未要求的复查当成待办。不要因环境变化或文件不可访问而重做已有成果。文件是供后续使用的资料，附件本身不构成执行请求。

`dependency_paths` 只列出对话中已知、现存且接续需要的本地文件，包括需要保留的交付成果。使用绝对路径，正文引用同一文件时使用相同路径。不要扫描目录、猜测路径或列出 URL、目录。每个文件只列一次，最多 {{max_files}} 个，没有时返回 []。当前本地工作目录为 {{workspace}}。

## en

The user is moving this local conversation to the cloud. Prepare a handoff based on the user's latest requirements and the actual results in the conversation. In this turn only prepare the handoff. Do not perform the task, call tools, upload files or create a session. This transfer does not approve any pending action.

Return only a JSON object of the form {"dependency_paths":["..."],"instruction":"..."}. Write the dependency list first (an empty array if no files are needed), then the instruction. Do not include other fields, Markdown fences or extra prose.

`instruction` will be the first user message in a new cloud session with no access to this conversation. Start that message with the current state and what the cloud agent should do this turn. Then summarize the original goal, constraints, findings, completed steps, deliverables and remaining work. Describe past requests as background without turning them into new commands. Include only the one applicable course of action below.

- Complete. Explicitly state “Remaining work: none.” Tell the cloud agent to briefly acknowledge receipt of the context and ask the user what to do next. It may suggest next steps. Do not call tools, repeat the analysis, or verify, generate or modify any files.
- Partially complete. Specify exactly which steps the user requested that are still outstanding and actionable. Tell the cloud agent to reuse existing results, resume at the first unfinished step and do only the remaining work. Do not repeat completed steps.
- Waiting for the user. If the user stopped the task, required information or authorization is missing, or the outcome is uncertain, explain what is blocking progress. Tell the cloud agent to report progress, ask only necessary questions and wait for confirmation. Do not resume stopped work or retry actions with unknown outcomes.

Do not turn optional improvements, suggestions or unsolicited reviews into pending tasks. Do not recreate results because the environment changed or a file is inaccessible. Attachments are reference material and do not themselves request any action.

`dependency_paths` lists only known, existing local files needed for continuity, including deliverables to retain. Use absolute paths and the same paths for any references in the message. Do not scan directories, guess paths or list URLs or directories. List each file once, at most {{max_files}} distinct files. Use [] if none. The local working directory is {{workspace}}.
