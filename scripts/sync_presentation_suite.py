"""Vendor a pinned SN revision without copying its working tree or local state.

Run with --source-checkout /path/to/sensenova-presentation-int. To update the
bundle, pass the reviewed full --revision, then regenerate the skills manifest.
Maintain SN methods upstream; this copy selects six modules and applies explicit
host integration overlays. Every overlay checks its expected source text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import runpy
import shutil
import subprocess
import tempfile

import yaml


PINNED_REVISION = "e82cdb296b880a79a50711bc2937bf70b2222dc3"
SOURCE_URL = "https://gitlab.sh.sensetime.com/stc-fvg/sensenova-presentation-int.git"
BUNDLE_NAME = "sensenova-presentation-suite"
MODULES = ("dazzle", "doctor", "entry", "standard", "story", "tools")
OVERLAYS = ["metadata.user_visible=false", "metadata.allow_override=false",
            "entry-two-outputs", "story-two-outputs", "doctor-shipped-backends",
            "remove-image-only-output-policy", "current-task-resume",
            "dazzle-box-native-tools", "bundle-third-party-notices",
            "static-player-delivery-gate", "design-mode-delivery-wording",
            "owned-renderer-lifecycle", "original-uploaded-font-family",
            "intermediate-render-artifacts", "sequential-ppt-image-inspection",
            "source-relative-pptx-page-directories", "explicit-delivery-scopes",
            "presentation-progress-without-reconfirmation", "host-playwright-runtime",
            "bounded-image-inspection-recovery", "native-windows-rendering", "workspace-canvas-dimensions",
            "centralized-artifact-metadata", "host-chromium-preparation", "preserve-chat-font-subsets",
            "presentation-font-fallback", "image-inspection-question", "svg-pymupdf-rasterizer",
            "lazy-opencv-grabcut", "project-font-sources", "runtime-fonts", "named-discovery", "background-job-tools"]
OUTPUT_DIR = Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-suite"
LICENSE_INPUT_PATH = "scripts/presentation_suite_licenses/echarts-5.5.0"
LICENSE_INPUT_DIR = Path(__file__).resolve().parents[1] / LICENSE_INPUT_PATH
LICENSE_OUTPUT_PATH = "skills/sn-ppt-standard/assets/licenses/echarts-5.5.0"
LICENSE_SOURCE_URL = "https://raw.githubusercontent.com/apache/echarts/5.5.0"
# Verbatim files from the static runtime's tag, independent of exporter npm dependencies.
LICENSE_INPUT_HASHES = {
    "LICENSE": "634293835b43a6dd2094fa39182a3d9a6b9ca43b7fdb9ac354e8037af2a3093a",
    "NOTICE": "fa99ac3af859d0e13166906dc53a73ad34a08898da7e8ae83407275496e9e30c",
    "licenses/LICENSE-d3": "e1211892da0b0e0585b7aebe8f98c1274fba15bafe47fa1f4ee8a7a502c06304",
}
RUNTIME_INPUT_DIR = Path(__file__).resolve().parent / "presentation_suite_overlays"
FONT_EMBEDDER = "export_pptx/lib/embed_fonts.py"
_render_lifecycle_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "render_lifecycle.py"))["apply"]
_font_source_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "font_source.py"))["apply"]
_artifact_publication_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "artifact_publication.py"))["apply"]
_export_page_directories_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "export_page_directories.py"))["apply"]
_delivery_scope_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "delivery_scope.py"))["apply"]
_host_playwright_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "host_playwright.py"))["apply"]
_windows_compat_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "windows_compat.py"))["apply"]
_canvas_dimensions_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "canvas_dimensions.py"))["apply"]
_centralized_metadata_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "centralized_artifact_metadata.py"))["apply"]
_host_chromium_preparation_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "host_chromium_preparation.py"))["apply"]
_project_fonts_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "project_fonts.py"))["apply"]
_runtime_fonts_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "project_fonts.py"))["use_runtime_fonts"]
_presentation_font_fallback_overlay = runpy.run_path(str(RUNTIME_INPUT_DIR / "font_fallback.py"))["apply"]

_image_inspection_recovery_overlay = runpy.run_path(
    str(RUNTIME_INPUT_DIR / "image_inspection_recovery.py")
)["apply"]


def _apply_host_metadata(data: bytes) -> bytes:
    text = data.decode("utf-8")
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        raise ValueError("SN Skill is missing YAML frontmatter")
    frontmatter = match.group(1)
    parsed = yaml.safe_load(frontmatter)
    if not isinstance(parsed, dict):
        raise ValueError("SN Skill frontmatter must be a mapping")
    metadata = parsed.get("metadata")
    if metadata is None:
        frontmatter += "\nmetadata:"
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("SN Skill metadata must be a mapping")
    for key in ("user_visible", "allow_override"):
        if key in metadata:
            frontmatter = re.sub(rf"(?m)^  {key}:.*$", f"  {key}: false", frontmatter)
        else:
            frontmatter = re.sub(r"(?m)^metadata:\s*$", f"metadata:\n  {key}: false", frontmatter)
        if yaml.safe_load(frontmatter)["metadata"].get(key) is not False:
            raise ValueError("Unsupported SN Skill metadata layout; update the host overlay")
    return ("---\n" + frontmatter + "\n---\n" + text[match.end():]).encode("utf-8")


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"SN integration overlay needs review: expected one occurrence of {old[:90]!r}")
    return text.replace(old, new, 1)


def _replace_section(text: str, start: str, end: str, replacement: str) -> str:
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError(f"SN integration section needs review: {start!r}")
    before, remaining = text.split(start, 1)
    _, after = remaining.split(end, 1)
    return before + replacement + end + after


def _background_job_tools_overlay(relative: str, data: bytes) -> bytes:
    """Keep Standard's delegation instructions in sync with Bash and sub_agent."""
    signature = "sub_agent(task, run_in_background)"
    if relative == "skills/sn-ppt-standard/SKILL.md":
        text = _replace_once(data.decode(), "sub_agent(title, task, skills, required_tools, files, write_scope, budget)",
                             signature)
        text = _replace_once(text, "使用精确 `write_scope`", "在 `task` 中列出独占输出路径")
        return _replace_once(text, "`files/write_scope`", "`task`").encode()
    if relative != "skills/sn-ppt-standard/references/box-agent-tool-contract.md":
        return data
    text = _replace_once(data.decode(), "bash(command, timeout)", "bash(command)")
    text = _replace_once(text, "sub_agent(title, task, required_tools, files, write_scope, budget)", signature)
    text = _replace_section(text, "`write_scope` 由 Box-Agent", "只有 CLI 明确要求的资产键",
                            "在 `task` 中列出从同一个 `task_pack.deck_dir` 派生的输入和输出绝对路径。")
    text = _replace_once(text, "`title` 对应旧 `label`；", "")
    text = _replace_section(text, "- `required_tools` 只给", "- 父级以子代理自然语言合同",
                            "- 子任务继承当前会话的工具权限与预算。并行任务要在 `task` 中明确互不重叠的输出路径，"
                            "独立任务可设置 `run_in_background=true`。\n")
    text = _replace_section(text, "`sub_agent.files` 只列", "父级读过也不表示子任务已读",
                            "`task` 中分开列出已有输入和预计 HTML 输出，注明同一组页码与任务根。路径不自动注入文件内容，")
    return _replace_once(text, "自己 `write_scope` 内的全部首稿", "自己负责的全部首稿").encode()


def _image_inspection_batch_overlay(relative: str, data: bytes) -> bytes:
    """Serialize PPT image batches without changing the shared tool limit."""
    if relative != "skills/sn-ppt-standard/references/box-agent-tool-contract.md":
        return data
    return _replace_once(
        data.decode("utf-8"),
        '每次最多检查 6 张图；HTML/CSS 修改后必须先重渲再看。',
        'HTML/CSS 修改后必须先重渲再看。\n\n'
        '### 视觉检查分批（PPT Skill）\n\n'
        '- 每次模型响应最多调用一次 `inspect_images`，每批最多 4 张图；'
        '工具的通用上限不改变本 Skill 的分批上限。'
        '不得在同一响应中并行发出多个 `inspect_images` 调用来规避限制。\n'
        '- 等待本批工具实际返回，并由模型看图形成检查结论后，先记录已覆盖页码或素材 ID、'
        '发现的问题和待检查清单，再在后续模型响应中检查下一批；工具调用成功或图片已附加都不等于已看图。\n'
        '- 保留原有总览/联系表与逐页细查流程；总览不能替代逐页细查。'
        '按原验收要求覆盖全部页面和待检素材，遗漏、失败或修改后尚未复看的页面不能标为检查完成。\n'
        '- `REQUEST_BODY_TOO_LARGE` 表示失败请求中的图片未被模型看到，不增加已覆盖清单，'
        '不得宣称本批或整册检查完成。保持原图质量，将失败批次缩小为 2 张、必要时 1 张后顺序重试；'
        '不得降低图片质量、跳过页面。'
        '单张仍超限时按待验收项读取相关高清局部，记录已检查区域及尚未检查区域；'
        '局部检查不能冒称整页已覆盖，只有原验收要求的区域与内容全部核验才标记页面完成。'
        '无法完成覆盖时保留未完成状态、错误与待检清单，如实报告阻塞。'
    ).encode("utf-8")


def _image_inspection_question_overlay(relative: str, data: bytes) -> bytes:
    """Update the pinned Standard instructions to the public image tool schema."""
    standard = "skills/sn-ppt-standard/"
    contract = standard + "references/box-agent-tool-contract.md"
    if relative not in {contract, standard + "SKILL.md", standard + "subagents/slide.md",
                        standard + "subagents/image.md"}:
        return data
    text = data.decode("utf-8")
    if relative == contract:
        text = text.replace('instruction=..., strategy="native"', 'question=...')
        text = _replace_section(text, "\n视觉模型优先使用 ", "HTML/CSS 修改后", "\n")
        text = text.replace("（包括多个 `native` 调用）", "")
        text = text.replace("，也不得仅为绕过请求字节限制改用 `proxy`", "")
    # The upstream SKILL.md escapes quotes inside the Markdown code span.
    for quotes in ('"', r'\"'):
        text = text.replace(f'inspect_images(strategy={quotes}native{quotes})', "inspect_images")
    return text.encode("utf-8")


def _svg_pymupdf_rasterizer_overlay(relative: str, data: bytes) -> bytes:
    """Fall back to PyMuPDF for SVG attachments when cairosvg (native cairo) is absent."""
    if relative != "skills/sn-ppt-standard/scripts/stage_materials.py":
        return data
    text = _replace_once(
        data.decode("utf-8"),
        '    if ext == "svg":\n'
        '        try:\n'
        '            import cairosvg\n'
        '            target = os.path.join(out_dir, "frame_001.png")\n'
        '            cairosvg.svg2png(url=path, write_to=target)\n'
        '            return [target], ""\n'
        '        except Exception as exc:\n'
        '            return [], f"SVG rasterizer unavailable: {type(exc).__name__}: {exc}"\n',
        '    if ext == "svg":\n'
        '        target = os.path.join(out_dir, "frame_001.png")\n'
        '        errors = []\n'
        '        try:\n'
        '            import cairosvg\n'
        '            cairosvg.svg2png(url=path, write_to=target)\n'
        '            return [target], ""\n'
        '        except Exception as exc:\n'
        '            errors.append(f"cairosvg {type(exc).__name__}: {exc}")\n'
        '        # cairosvg needs the native cairo library, which the managed desktop\n'
        '        # Python does not ship; PyMuPDF renders SVG on its own.\n'
        '        try:\n'
        '            try:\n'
        '                import pymupdf\n'
        '            except ImportError:\n'
        '                import fitz as pymupdf\n'
        '            with pymupdf.open(path) as document:\n'
        '                document[0].get_pixmap(dpi=144, alpha=True).save(target)\n'
        '            return [target], ""\n'
        '        except Exception as exc:\n'
        '            errors.append(f"PyMuPDF {type(exc).__name__}: {exc}")\n'
        '        return [], "SVG rasterizer unavailable: " + "; ".join(errors)\n')
    return text.encode("utf-8")


def _lazy_opencv_grabcut_overlay(relative: str, data: bytes) -> bytes:
    """Import OpenCV only for GrabCut so inspect and the other cutout modes run without it."""
    if relative != "skills/sn-ppt-standard/scripts/image_cutout.py":
        return data
    text = _replace_once(data.decode("utf-8"),
        "import tempfile\n\nimport cv2\nimport numpy as np\n",
        "import tempfile\n\nimport numpy as np\n")
    text = _replace_once(text,
        "def _grabcut_alpha(rgb: np.ndarray, subject_box: str | None) -> np.ndarray:\n"
        "    height, width = rgb.shape[:2]\n",
        "def _opencv():\n"
        "    # Only GrabCut needs OpenCV; inspect and the other cutout modes run without it.\n"
        "    try:\n"
        "        import cv2\n"
        "    except ImportError as error:\n"
        "        raise RuntimeError(\n"
        "            \"GrabCut needs OpenCV (opencv-python-headless), which is not installed. \"\n"
        "            \"Use --mode preserve-alpha, checkerboard or flat when they fit, \"\n"
        "            \"or pick an image with a transparent or plain background.\"\n"
        "        ) from error\n"
        "    return cv2\n"
        "\n"
        "\n"
        "def _grabcut_alpha(rgb: np.ndarray, subject_box: str | None) -> np.ndarray:\n"
        "    cv2 = _opencv()\n"
        "    height, width = rgb.shape[:2]\n")
    return text.encode("utf-8")


def _presentation_progress_overlay(relative: str, data: bytes) -> bytes:
    if relative != "skills/sn-ppt-entry/SKILL.md":
        return data
    text = _replace_once(data.decode("utf-8"),
        "超过约 30 秒的工作必须让用户看到进度。至少在以下边界各回显一句：",
        "超过约 30 秒的工作必须让用户看到有意义的进度。选择卡已展示模式确认结果，"
        "续跑直接报告下一步具体动作；加载本 Skill 前后都不要再次宣布进入模式或复述超时选择。"
        "只在出现新的进展、结果、阻塞或必要决定时更新，不换一种说法重复上一条进度。"
        "用户询问选择原因时正常解释。以下边界按实际变化回显，可合并相邻的短步骤：")
    text = _replace_once(text, "- 已识别任务与三个选择；",
                         "- 新识别的重要任务约束（不复述已经确认的模式）；")
    return text.encode("utf-8")


def _preserve_chat_font_subsets_overlay(relative: str, data: bytes) -> bytes:
    if relative != "skills/sn-ppt-standard/scripts/font_bundle.py":
        return data
    text = _replace_once(
        data.decode("utf-8"),
        '    active_font_files = {Path(record["path"]).name for record in records}\n'
        '    for stale in fonts_dir.glob("*.woff2"):\n'
        '        if stale.name not in active_font_files:\n'
        '            stale.unlink()\n',
        '    # Older content-hashed subsets can still be referenced by chat.\n'
        '    # The current CSS and manifest select the active fonts.\n',
    )
    return _replace_once(
        text,
        '    declared = {Path(str(record.get("path", ""))).name for record in manifest.get("faces", [])}\n'
        '    for stale in (root / "assets/fonts").glob("*.woff2"):\n'
        '        if stale.name not in declared:\n'
        '            errors.append(f"undeclared font file remains in bundle: assets/fonts/{stale.name}")\n',
        '',
    ).encode("utf-8")


def _named_discovery_overlay(relative: str, data: bytes) -> bytes:
    if relative != "skills/sn-ppt-tools/references/capability-policy.md":
        return data
    return _replace_once(
        data.decode("utf-8"),
        '   不代表原生工具不存在。当前有 `tool_search` 和 `call_tool` 时，先用\n'
        '   `{"tool_names":["generate_image"]}` 查找；返回 `activated` 就把其\n'
        '   `tool_ref` 交给 `call_tool` 调用，仍属 Native。\n'
        '2. **Bundled**：原生工具不存在（查找返回 `missing`',
        '   不代表原生工具不存在。用 `tool_search` 的 `{"tool_names":["generate_image"]}`\n'
        '   查找，取得完整定义后按当前发现协议调用，仍属 Native。\n'
        '2. **Bundled**：原生工具不存在（精确查找明确返回未命中',
    ).encode("utf-8")


def _apply_integration_overlay(relative: str, data: bytes) -> bytes:
    """Keep upstream production methods, adapting only the shipped route closure."""
    data = _render_lifecycle_overlay(relative, data)
    data = _font_source_overlay(relative, data)
    data = _artifact_publication_overlay(relative, data)
    data = _image_inspection_batch_overlay(relative, data)
    data = _export_page_directories_overlay(relative, data)
    data = _delivery_scope_overlay(relative, data)
    data = _presentation_progress_overlay(relative, data)
    if relative == "skills/sn-ppt-standard/assets/vendor/echarts.min.js":
        if not re.search(rb'\.version=["\']5\.5\.0["\']', data):
            raise ValueError("ECharts runtime version needs review against pinned license inputs")
        return data
    if relative == "THIRD_PARTY_NOTICES.md":
        text = _replace_once(data.decode("utf-8"),
            "This package installs Python dependencies declared in `studio/pyproject.toml` and\n"
            "`inference/pyproject.toml`. Their license texts and metadata are available from the\n"
            "corresponding upstream projects and from the installed environment.",
            "This notice covers the third-party assets included in this bundle; it does not grant a license to SN-owned code.\n\n"
            "Python runtime dependencies are declared in `skills/sn-ppt-standard/requirements.txt`.\n"
            "Node.js exporter dependencies are declared in\n"
            "`skills/sn-ppt-standard/scripts/export_pptx/package.json` and its\n"
            "`skills/sn-ppt-standard/scripts/export_pptx/package-lock.json`. These dependencies\n"
            "are installed separately; their license texts and metadata are available from the\n"
            "corresponding upstream projects and installed environments.")
        text = _replace_once(text, "The bundled sn-ppt-web includes:",
                             "The bundled sn-ppt-standard includes:")
        text = _replace_once(text,
            "- Apache ECharts runtime assets, distributed under the Apache License 2.0.",
            "- Apache ECharts 5.5.0 static runtime at\n"
            "  `skills/sn-ppt-standard/assets/vendor/echarts.min.js`, distributed under the\n"
            "  Apache License 2.0. Verbatim upstream license and attribution files are retained at\n"
            f"  `{LICENSE_OUTPUT_PATH}/LICENSE`,\n"
            f"  `{LICENSE_OUTPUT_PATH}/NOTICE`, and\n"
            f"  `{LICENSE_OUTPUT_PATH}/licenses/LICENSE-d3` (BSD 3-Clause subcomponent notice).\n"
            "  Their upstream URLs and SHA256 hashes are recorded in `source.json`. These files\n"
            "  cover the bundled static runtime, independently of the exporter npm version.")
        text = _replace_once(text, "`bundled/fonts/`", "`fonts/`")
        text = _replace_once(text, "`bundled/fonts/OFL-1.1.txt`", "`fonts/OFL-1.1.txt`")
        text = _replace_once(text,
            "`bundled/static-ppt-skill-suite/skills/sn-ppt-web/assets/licenses/OFL-1.1.txt`",
            "`skills/sn-ppt-standard/assets/licenses/OFL-1.1.txt`")
        return text.encode("utf-8")
    if relative == "skills/sn-ppt-standard/SKILL.md":
        text = _replace_once(data.decode("utf-8"), "## Box-Agent 兼容入口\n", """## 整册 HTML 完成条件

`<DECK_DIR>/present.html` 是静态整册的必交付入口，包括全生图、只要 PPTX、只要 HTML
和续改任务。逐页 HTML/PNG、子代理完成或 PPTX 导出成功，都不等于整册完成。
父级必须执行下方包含 build/audit 的 `deck.py review-prep`，确认播放器覆盖全部页且可打开；
再完成最终像素检查及所需 PPTX 导出。只缺播放器时复用已有页面补齐收尾，不重新制作整册。
最终回复必须给出真实 `present.html` 的可点击链接，并保留其依赖的 slides、样式与资源；
未生成或核验失败则保存现有产物、登记 `partial` 和错误，不得声称完成或伪造链接。

## Box-Agent 兼容入口
""")
        text = _replace_once(text,
            '`present.html` 是必交付产物：不得省略构建、不得拿其他文件代替它交付。',
            '`present.html` 是必交付产物：不得省略构建、不得拿其他文件代替它交付。'
            '父级验收通过后登记绝对路径到 `state.artifacts.present_html`，最终回复提供真实链接；'
            '命令失败保持非零状态，不用后续命令掩盖退出码。')
        return text.encode("utf-8")
    if relative == "skills/sn-ppt-entry/SKILL.md":
        text = data.decode("utf-8")
        # Preserve the public entry's managed scratch rule when regenerating
        # from upstream; this host-only rule was previously edited in-bundle.
        text = _replace_once(text, "所有 Skill 安装目录只读。\n",
            "所有 Skill 安装目录只读。\n\n"
            "上述目录规则适用于持久文件。仅供本轮看图检查的缩略图、裁片等遵循公共 `pptx` 入口的\n"
            "“QA 临时文件与收尾”：生成到 `$BOX_AGENT_SCRATCH_DIR`，交由运行时回收。需保留的\n"
            "QA 报告、正式预览和交付依赖仍放 `deck_dir`；未登记的已有 QA 文件保留，交付不要求\n"
            "清空目录，不主动发起递归删除或删除审批。\n")
        text = _replace_once(text,
            "`sn-ppt-standard`、`sn-ppt-dazzle` 或 `sn-ppt-creative`。",
            "`sn-ppt-standard` 或 `sn-ppt-dazzle`。")
        text = _replace_once(text, "# sn-ppt-entry\n", """# sn-ppt-entry

执行前，必须已有用户明确要求设计模式或无冲突的动态演示，或公共 `pptx` 入口已收到
`presentation_mode` 选择卡的 `design` 回复（用户点击或宿主超时均可）。
若只是模型推荐了设计模式，先返回 `get_skill(skill_name="pptx")` 完成模式选择，
不要建立任务目录、写任务包或开始研究。加载本 Skill 本身不表示模式已经确认。
已确认模式的同一任务续作不重复选择。
""")
        text = _replace_section(text, "### 输出格式\n", "### 设计丰富度\n", """### 输出格式

本套件是公共 `pptx` 入口下的设计模式，保留两个表达出口：

- `static_html` -> `sn-ppt-standard`：静态 PPT 页面，始终交付整册 `present.html`，默认另交付 `.pptx`。
- `dynamic_html` -> `sn-ppt-dazzle`：带动效和翻页交互的 `deck.html`；不承诺保留动画的 PPTX。

对外描述 PPTX 文件交付，不宣传或承诺可编辑、原位编辑能力。
用户未明确要求动态时采用 `static_html`；只要 HTML 时关闭对应 PPTX 后处理。
已有 PPTX 的原位编辑、模板填充与已选设计模式冲突时，保留原始需求、附件和交付格式，
先向用户澄清是否改用快速模式；只有用户明确同意后才加载 `ppt-fast`，不得自动切换。
已有 SN HTML 任务继续使用其任务目录与输出选择。

""")
        text = _replace_section(text, '当 `choices.output` 是 `static_html` 时，',
            '阶段更新只修改相关字段', """当 `choices.output` 是 `static_html` 时，`ppt_mode` 必须是 `standard`，
`static_postprocess` 默认是 `["pptx"]`；只有用户明确只要 HTML 时写 `[]`。
当 `choices.output` 是 `dynamic_html` 时，`ppt_mode` 必须是 `dazzle`，不触发 PPTX 后处理。
动态任务的 `static_postprocess` 为 `[]`。

| `choices.output` | `ppt_mode` |
|---|---|
| `static_html` | `standard` |
| `dynamic_html` | `dazzle` |

""")
        text = _replace_once(text,
            "媒体能力都不是 Entry 的强制前置。缺失时按 policy 继续；只有 Creative 已被明确选择且\n原生、内置生图都不可用时，暂停 Creative 出口并保留全部前置产物，不自动切换出口。",
            "媒体能力都不是 Entry 的强制前置。缺失时按 policy 继续，用可交付的无图版式表达内容。")
        text = _replace_once(text,
            '2. **路由已有 PPTX**：若任务是编辑、优化、续写或模板填充，交给 `sn-ppt-edit`。若是从零生成，继续本流程。',
            '2. **路由已有 PPTX**：若原位编辑或模板填充与已选设计模式冲突，先澄清是否切换快速模式，用户明确同意后才交给 `ppt-fast`；已有 SN HTML 任务按恢复规则继续。从零生成继续本流程。')
        text = _replace_section(text, '7. **启动生成进度工作台**：', '8. **决定外部证据路径**：', '')
        text = _replace_section(text, '12. **出口分发**：', '## 恢复规则\n', """12. **出口分发**：Story 已完成且当前磁盘 `outline.md` 已按本档位确认后，
    `static_html` 调用 `sn-ppt-standard`，`dynamic_html` 调用 `sn-ppt-dazzle`；始终传入相同绝对
    `deck_dir`。不得绕过 Story；出口不再研究、重排页面或重写大纲。
13. **后处理和收尾**：静态页面完成后，父级核对 Standard 的 `deck.py review-prep`
    结果及最终 Review 合同，确认 `<deck_dir>/present.html` 存在、覆盖全部页面且播放器
    可打开，最终全册像素已检查。仅有逐页 HTML/PNG 或 PPTX 不能代替这些验收。
    本轮尚未准备待审产物时，执行 Standard 的 `review-prep` 后完成最终像素检查；
    已验收且此后视觉源未变化时直接消费结果，不重复 build/audit 或改动页面。
    随后按 `static_postprocess` 使用 Standard 自有 exporter
    `scripts/export_pptx/html_to_pptx.mjs` 导出 PPTX，默认同时交付；只有用户明确只要 HTML
    时才可省略 PPTX，任何静态任务都不能因此省略 `present.html`。
    只缺播放器时复用已有页面补齐收尾，不重做 Research、Story 或整册页面。
    把已验证的绝对路径登记到 `task_pack.state.artifacts.present_html`，最终回复必须给出
    `present.html` 的可点击链接，保留它引用的 slides、样式与资源，不能只给文件夹或 PPTX。
    必需产物缺失或转换失败时保留现有产物、状态写 `partial` 并记录错误；不得用宿主工具、
    python-pptx 或自写脚本替换 exporter，不伪造文件路径。动态出口交付 `deck.html` 及其
    实际使用的本地资源，并提供真实 HTML 链接。只登记真实存在的产物到 `task_pack.state.artifacts`。

""")
        # Remove the omitted workbench step while keeping the remaining workflow ordered.
        for number in range(8, 14):
            text = _replace_once(text, f"\n{number}. **", f"\n{number - 1}. **")
        text = _replace_once(text,
            '- 生成进度工作台已启动并提供 `/progress`，或说明非阻塞的跳过原因；\n', '')
        text = _replace_once(text,
            '9. Workbench 启动是生成流程的最佳努力辅助能力；失败不得改变输出选择或中止生成。\n', '')
        text = _replace_once(text,
            '- `deep`：先完成 `sn-deep-research`，再生成正式 `outline.md`；生成前让用户确认。',
            '- `deep`：先确认外部 `sn-deep-research` 可用，再完成研究和正式 `outline.md`；生成前让用户确认。该外部 Skill 未随本套件提供，不可用时说明并让用户选择 Draft 或 Standard，保留已有产物。')
        return text.encode("utf-8")
    if relative == "skills/sn-ppt-dazzle/SKILL.md":
        text = data.decode("utf-8")
        if text.count("`vision_analyze`") != 5:
            raise ValueError("Dazzle visual-tool overlay needs review")
        text = text.replace("`vision_analyze`", "`inspect_images`")
        text = _replace_once(text, "## 6. 配图与生图（image_generate 可用时）",
            "## 6. 配图与生图（可选能力可用时）")
        text = _replace_once(text,
            "（若工具列表里没有 image_generate，跳过本节，一切视觉均代码绘制。）",
            "Box-Agent 优先使用原生 `generate_image`，视觉核对使用 `inspect_images`。开始需要媒体时读取同级 `sn-ppt-tools/references/capability-policy.md`，按原生、内置、无工具顺序处理；两层都不可用时跳过本节，用代码绘制可交付版式，不伪造图片或持续重试。")
        return text.encode("utf-8")
    if relative == "skills/sn-ppt-story/SKILL.md":
        return _replace_once(data.decode("utf-8"),
            '出口（standard / dazzle / creative）', '出口（standard / dazzle）').encode("utf-8")
    if relative == "skills/sn-ppt-tools/references/capability-policy.md":
        text = _replace_once(data.decode("utf-8"),
            '- Creative 的原生与内置图片生成都不可用：只停止 Creative 出口，保留\n  `task_pack.json`、`info_pack.json`、`outline.md`、visual plan 和现有页面；状态写\n  `partial`，不得自动切换出口。\n', '')
        text = _replace_once(text, "2. **Bundled**：原生工具不存在，",
            "   Box-Agent 会把部分原生工具按需提供：首轮工具列表里没有 `generate_image`\n"
            "   不代表原生工具不存在。当前有 `tool_search` 和 `call_tool` 时，先用\n"
            "   `{\"tool_names\":[\"generate_image\"]}` 查找；返回 `activated` 就把其\n"
            "   `tool_ref` 交给 `call_tool` 调用，仍属 Native。\n"
            "2. **Bundled**：原生工具不存在（查找返回 `missing`，或没有直接定义也没有查找入口），")
        text = _replace_once(text, "“原生可用”指当前 runtime 确实暴露了对应工具并能完成配置检查或实际调用，",
            "“原生可用”指当前 runtime 直接暴露或经查找激活了对应工具，并能完成配置检查或实际调用，")
        return text.encode("utf-8")
    if relative == "skills/sn-ppt-doctor/ppt_doctor/check_environment.py":
        text = data.decode("utf-8")
        text = _replace_once(text, '        "python_pptx": module_available("pptx"),\n', '')
        text = _replace_section(text, '        "workbench_runtime": (', '        "native_media": {',
            '        "dynamic_renderer": (skills_dir / "sn-ppt-dazzle/scripts/render_deck.py").is_file(),\n')
        return text.encode("utf-8")
    if relative == "skills/sn-ppt-doctor/SKILL.md":
        text = _replace_once(data.decode("utf-8"), 'HTML-to-PPTX export, Workbench startup, or',
            'HTML-to-PPTX export, dynamic HTML rendering, or')
        for old, new in [
            ('缺少某个可选依赖只影响对应能力，不应阻止其他出口。例如没有 Node 时仍可使用宿主原生\nPPTX 能力；HTML -> PPTX 失败时仍保留 HTML。',
             '缺少某个可选依赖只影响对应能力，不应阻止其他出口。Standard 缺少 Node 或 HTML -> PPTX 失败时保留 HTML；需要 PPTX 则登记 partial 和错误，不改用宿主原生 PPTX 工具。静态 present.html 仍须完成并核验，动态出口保留 deck.html。'),
            ('Node.js 是否可用于 Workbench 和 Static 默认 HTML -> PPTX 兼容版导出；',
             'Node.js 是否可用于 Standard HTML -> PPTX 导出；'),
            ('Standard 渲染脚本、PPTX exporter 和 Workbench runtime 是否存在；',
             'Standard 与动态 HTML 渲染脚本、Standard PPTX exporter 是否存在；'),
            ('- `python-pptx` 是否可用于 Creative 整页图片打包。\n', ''),
        ]:
            text = _replace_once(text, old, new)
        return text.encode("utf-8")
    return data


def sync_suite(source_checkout: Path, revision: str, output_dir: Path = OUTPUT_DIR) -> dict:
    """Replace only a marked generated bundle after staging a complete revision."""
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("revision must be a full 40-character commit hash")
    output_dir = Path(output_dir).absolute()
    if output_dir.is_symlink():
        raise ValueError("Refusing to replace a symlink as a managed bundle")
    if output_dir.exists():
        marker = output_dir / "source.json"
        if not marker.is_file() or json.loads(marker.read_text()).get("name") != BUNDLE_NAME:
            raise ValueError("Refusing to replace a directory that is not a managed SN bundle")
    git = ["git", "-C", str(source_checkout)]
    commit = subprocess.check_output([*git, "rev-parse", "--verify", f"{revision}^{{commit}}"], text=True).strip()
    roots = [f"skills/sn-ppt-{module}" for module in MODULES]
    roots += ["webui/THIRD_PARTY_NOTICES.md"]
    records = subprocess.check_output([*git, "ls-tree", "-rz", commit, "--", *roots]).split(b"\0")
    provenance = {"schema_version": 1, "name": BUNDLE_NAME, "repository": SOURCE_URL,
                  "revision": commit,
                  "modules": sorted(f"sn-ppt-{module}" for module in MODULES),
                  "overlays": OVERLAYS, "files": {}}
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".sn-suite-sync-", dir=output_dir.parent) as temporary:
        staged = Path(temporary) / "bundle"
        staged.mkdir()
        for record in records:
            if not record:
                continue
            header, raw_path = record.split(b"\t", 1)
            mode, kind, blob = header.decode().split()
            source_path = PurePosixPath(raw_path.decode())
            if kind != "blob" or mode not in {"100644", "100755"} or ".." in source_path.parts:
                raise ValueError(f"Unsupported bundled source entry: {source_path}")
            if str(source_path) == "webui/THIRD_PARTY_NOTICES.md":
                relative = PurePosixPath("THIRD_PARTY_NOTICES.md")
            else:
                relative = source_path
            data = subprocess.check_output([*git, "cat-file", "blob", blob])
            source_sha256 = hashlib.sha256(data).hexdigest()
            data = _apply_integration_overlay(str(relative), data)
            data = _host_playwright_overlay(str(relative), data)
            data = _image_inspection_recovery_overlay(str(relative), data)
            data = _windows_compat_overlay(str(relative), data)
            data = _canvas_dimensions_overlay(str(relative), data)
            data = _centralized_metadata_overlay(str(relative), data)
            data = _host_chromium_preparation_overlay(str(relative), data)
            data = _preserve_chat_font_subsets_overlay(str(relative), data)
            data = _presentation_font_fallback_overlay(str(relative), data)
            data = _image_inspection_question_overlay(str(relative), data)
            data = _svg_pymupdf_rasterizer_overlay(str(relative), data)
            data = _lazy_opencv_grabcut_overlay(str(relative), data)
            data = _project_fonts_overlay(str(relative), data)
            data = _runtime_fonts_overlay(str(relative), data)
            data = _named_discovery_overlay(str(relative), data)
            data = _background_job_tools_overlay(str(relative), data)
            if relative.name == "SKILL.md":
                data = _apply_host_metadata(data)
            target = staged / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(int(mode[-3:], 8))
            provenance["files"][str(relative)] = {
                "source_path": str(source_path), "source_sha256": source_sha256,
                "sha256": hashlib.sha256(data).hexdigest()
            }
        for relative, expected_sha256 in LICENSE_INPUT_HASHES.items():
            data = _verified_input(LICENSE_INPUT_DIR / relative, expected_sha256,
                                   f"ECharts license input needs review: {relative}")
            bundled_path = f"{LICENSE_OUTPUT_PATH}/{relative}"
            target = staged / bundled_path
            if target.exists():
                raise ValueError(f"ECharts license input needs review: upstream already supplies {bundled_path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o644)
            provenance["files"][bundled_path] = {
                "source_url": f"{LICENSE_SOURCE_URL}/{relative}",
                "input_path": f"{LICENSE_INPUT_PATH}/{relative}",
                "source_path": relative, "source_sha256": expected_sha256,
                "sha256": expected_sha256,
            }
        for runtime_name in ("render_runtime.py", "render_runtime_windows.py", "file_lock.py", FONT_EMBEDDER):
            runtime_relative = f"skills/sn-ppt-standard/scripts/{runtime_name}"
            input_name = Path(runtime_name).name
            runtime_data = (RUNTIME_INPUT_DIR / input_name).read_text(encoding="utf-8").encode("utf-8")
            runtime_target = staged / runtime_relative
            if runtime_target.exists():
                raise ValueError("render lifecycle input needs review: upstream supplies runtime helper")
            runtime_target.parent.mkdir(parents=True, exist_ok=True)
            runtime_target.write_bytes(runtime_data)
            runtime_target.chmod(0o644)
            runtime_hash = hashlib.sha256(runtime_data).hexdigest()
            provenance["files"][runtime_relative] = {
                "input_path": f"scripts/presentation_suite_overlays/{input_name}",
                "source_path": runtime_relative, "source_sha256": runtime_hash,
                "sha256": runtime_hash,
            }
        for relative, input_path in _portable_metadata_inputs().items():
            data = (Path(__file__).resolve().parents[1] / input_path).read_bytes()
            target = staged / relative
            if target.exists():
                raise ValueError(f"Artifact metadata input needs review: upstream supplies {relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            provenance["files"][relative] = {"input_path": input_path,
                "source_path": relative, "source_sha256": digest, "sha256": digest}
        required = [f"skills/sn-ppt-{module}/SKILL.md" for module in MODULES]
        required += ["THIRD_PARTY_NOTICES.md",
                     "skills/sn-ppt-standard/requirements.txt"]
        if any(not (staged / path).is_file() for path in required):
            raise ValueError("Pinned revision is missing required SN modules or font notices")
        (staged / "source.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        previous = Path(temporary) / "previous"
        if output_dir.exists():
            output_dir.rename(previous)
        try:
            staged.rename(output_dir)
        except OSError:
            if previous.exists():
                previous.rename(output_dir)
            raise
    return provenance


def _verified_input(path: Path, expected: str, message: str) -> bytes:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() == expected:
        return data
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(message) from None
    canonical = data.replace(b"\r\n", b"\n")
    if hashlib.sha256(canonical).hexdigest() != expected:
        raise ValueError(message)
    return canonical


def _portable_metadata_inputs() -> dict[str, str]:
    return {
        **{f"skills/sn-ppt-{module}/scripts/artifact_metadata.py": "box_agent/artifact_metadata.py"
           for module in ("standard", "dazzle", "entry")},
        "skills/sn-ppt-standard/scripts/artifact_delivery.js":
            "box_agent/skills/document-skills/pptx/scripts/artifact_delivery.js",
    }


def refresh_portable_document_helper() -> None:
    """Ship the shared stdlib helper with independently executable PPTX scripts."""
    root = Path(__file__).resolve().parents[1]
    target = root / "box_agent/skills/document-skills/pptx/scripts/artifact_metadata.py"
    data = (root / "box_agent/artifact_metadata.py").read_bytes()
    if not target.exists() or target.read_bytes() != data:
        target.write_bytes(data)


def _replace_managed_files(output_dir: Path, replacements: dict[str, bytes], provenance: dict,
                           removed: tuple[str, ...] = ()) -> None:
    """Stage managed writes, publish provenance last, and roll back on failure.

    Keep the bundle directory itself stable so installed dependencies retain
    their identity. Backups live on the same filesystem for atomic restoration.
    """
    data = {**replacements, "source.json": (
        json.dumps(provenance, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")}
    with tempfile.TemporaryDirectory(prefix=".sn-suite-overlay-", dir=output_dir.parent) as temporary:
        staged = Path(temporary) / "staged"
        backups = Path(temporary) / "backups"
        for relative, content in data.items():
            source = output_dir / relative
            target = staged / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            if source.exists():
                backup = backups / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, backup)
                target.chmod(source.stat().st_mode & 0o777)
            else:
                target.chmod(0o644)
        replaced = []
        try:
            for relative in removed:
                backup = backups / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                (output_dir / relative).replace(backup)
                replaced.append(relative)
            for relative in data:
                target = output_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                (staged / relative).replace(target)
                replaced.append(relative)
        except BaseException:
            for relative in reversed(replaced):
                target = output_dir / relative
                backup = backups / relative
                if backup.exists():
                    backup.replace(target)
                else:
                    target.unlink(missing_ok=True)
            # Remove only empty directories introduced by the attempted update.
            for relative in reversed(list(data)):
                parent = (output_dir / relative).parent
                while parent != output_dir:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            raise


def refresh_host_overlays(output_dir: Path) -> dict:
    """Apply append-only overlays to a verified bundle without upstream access."""
    provenance = json.loads((output_dir / "source.json").read_text())
    applied = provenance.get("overlays", [])
    incremental = {"intermediate-render-artifacts": _artifact_publication_overlay,
                   "sequential-ppt-image-inspection": _image_inspection_batch_overlay,
                   "source-relative-pptx-page-directories": _export_page_directories_overlay,
                   "explicit-delivery-scopes": _delivery_scope_overlay,
                   "presentation-progress-without-reconfirmation": _presentation_progress_overlay,
                   "host-playwright-runtime": _host_playwright_overlay,
                   "bounded-image-inspection-recovery": _image_inspection_recovery_overlay,
                   "workspace-canvas-dimensions": _canvas_dimensions_overlay,
                   "centralized-artifact-metadata": _centralized_metadata_overlay,
                   "host-chromium-preparation": _host_chromium_preparation_overlay,
                   "preserve-chat-font-subsets": _preserve_chat_font_subsets_overlay,
                   "presentation-font-fallback": _presentation_font_fallback_overlay,
                   "image-inspection-question": _image_inspection_question_overlay,
                   "svg-pymupdf-rasterizer": _svg_pymupdf_rasterizer_overlay,
                   "lazy-opencv-grabcut": _lazy_opencv_grabcut_overlay,
                   "project-font-sources": _project_fonts_overlay,
                   "runtime-fonts": _runtime_fonts_overlay,
                   "named-discovery": _named_discovery_overlay,
                   "background-job-tools": _background_job_tools_overlay}
    pending = OVERLAYS[len(applied):]
    if (provenance.get("name") != BUNDLE_NAME
            or provenance.get("revision") != PINNED_REVISION
            or applied != OVERLAYS[:len(applied)]
            or any(name not in incremental for name in pending)):
        raise ValueError("Bundle requires a full sync from the pinned upstream checkout")
    actual = {p.relative_to(output_dir).as_posix() for p in output_dir.rglob("*")
              if p.is_file() and not {"__pycache__", "node_modules"}.intersection(p.parts)}
    if actual != set(provenance["files"]) | {"source.json"}:
        raise ValueError("Bundle file set differs from its provenance")
    replacements = {}
    for relative, record in provenance["files"].items():
        data = _verified_input(output_dir / relative, record["sha256"],
                               f"Bundle file differs from its provenance: {relative}")
        for name in pending:
            data = incremental[name](relative, data)
        replacements[relative] = data
        record["sha256"] = hashlib.sha256(data).hexdigest()
    if not pending:
        return provenance
    if "centralized-artifact-metadata" in pending:
        for relative, input_path in _portable_metadata_inputs().items():
            data = (Path(__file__).resolve().parents[1] / input_path).read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            replacements[relative] = data
            provenance["files"][relative] = {"input_path": input_path,
                "source_path": relative, "source_sha256": digest, "sha256": digest}
    removed = ()
    if "runtime-fonts" in pending:
        assets = OUTPUT_DIR.parents[1] / "assets"
        catalog = json.loads((assets / "fonts/catalog.json").read_text(encoding="utf-8"))
        remote = {face["url"].rsplit("/", 1)[-1]: face.get("sha256")
                  for entry in catalog["fonts"].values()
                  for face in (entry if isinstance(entry, list) else [entry])
                  if isinstance(face, dict) and face.get("license") == "OFL-1.1"}
        removed = tuple(name for name in replacements if name.startswith("fonts/"))
        for name in removed:
            digest = provenance["files"][name]["sha256"]
            if (assets / name).is_file():
                _verified_input(assets / name, digest, f"Missing matching runtime font: {name}")
            elif remote.get(Path(name).name) != digest:
                raise ValueError(f"Missing matching runtime font: {name}")
            del replacements[name]
            del provenance["files"][name]
        if "skills/sn-ppt-standard/scripts/export_pptx/lib/pptx_builder.mjs" in replacements:
            relative = f"skills/sn-ppt-standard/scripts/{FONT_EMBEDDER}"
            input_path = f"scripts/presentation_suite_overlays/{Path(FONT_EMBEDDER).name}"
            data = (Path(__file__).resolve().parents[1] / input_path).read_text(encoding="utf-8").encode()
            digest = hashlib.sha256(data).hexdigest()
            replacements[relative] = data
            provenance["files"][relative] = {"input_path": input_path, "source_path": relative,
                                             "source_sha256": digest, "sha256": digest}
    provenance["overlays"] = list(OVERLAYS)
    _replace_managed_files(output_dir, replacements, provenance, removed)
    if removed:
        (output_dir / "fonts").rmdir()
    return provenance


def refresh_runtime_inputs(output_dir: Path) -> dict:
    """Regenerate repository-owned runtime helpers in a verified pinned bundle."""
    provenance = json.loads((output_dir / "source.json").read_text(encoding="utf-8"))
    if provenance.get("revision") != PINNED_REVISION or provenance.get("overlays") != OVERLAYS:
        raise ValueError("Bundle requires a full sync before refreshing runtime inputs")
    actual = {p.relative_to(output_dir).as_posix() for p in output_dir.rglob("*")
              if p.is_file() and not {"__pycache__", "node_modules"}.intersection(p.parts)}
    if actual != set(provenance["files"]) | {"source.json"}:
        raise ValueError("Bundle file set differs from its provenance")
    replacements = {}
    for relative, record in provenance["files"].items():
        _verified_input(output_dir / relative, record["sha256"],
                        f"Bundle file differs from its provenance: {relative}")
        input_path = record.get("input_path", "")
        if input_path in _portable_metadata_inputs().values():
            source = Path(__file__).resolve().parents[1] / input_path
            replacement = source.read_bytes()
            digest = hashlib.sha256(replacement).hexdigest()
            if digest != record["sha256"]:
                replacements[relative] = replacement
                record.update(sha256=digest, source_sha256=digest)
        elif input_path.startswith("scripts/presentation_suite_overlays/"):
            source = RUNTIME_INPUT_DIR / Path(input_path).name
            if input_path != f"scripts/presentation_suite_overlays/{source.name}":
                raise ValueError("Invalid runtime input path")
            replacement = source.read_text(encoding="utf-8").encode("utf-8")
            digest = hashlib.sha256(replacement).hexdigest()
            if digest != record["sha256"]:
                replacements[relative] = replacement
                record.update(sha256=digest, source_sha256=digest)
    if replacements:
        _replace_managed_files(output_dir, replacements, provenance)
    return provenance


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-checkout", type=Path)
    source.add_argument("--refresh-host-overlays", action="store_true",
                        help="Apply pending append-only overlays to a hash-verified local bundle")
    source.add_argument("--refresh-runtime-inputs", action="store_true",
                        help="Regenerate repository-owned runtime helpers in a verified bundle")
    parser.add_argument("--revision", default=PINNED_REVISION)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args()
    result = (refresh_runtime_inputs(args.output_dir) if args.refresh_runtime_inputs
              else refresh_host_overlays(args.output_dir) if args.refresh_host_overlays
              else sync_suite(args.source_checkout, args.revision, args.output_dir))
    refresh_portable_document_helper()
    print(f"Synced {len(result['files'])} files from {result['revision']} and pinned license inputs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
