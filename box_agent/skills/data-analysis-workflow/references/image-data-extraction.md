# Image & Chart Data Extraction Guide (via `inspect_images`)

Use Box-Agent's native **`inspect_images(image_paths=[...], question=...)`** tool to extract structured data from charts, tables, scanned documents, UI screenshots, and diagrams.

## Rules
- **Never** bypass `inspect_images` with external API scripts or hardcode API keys/URLs.
- **Never** guess chart values from PIL pixel heights/colors.
- **Never** write caches or temp files inside builtin skill directories; use `$BOX_AGENT_SCRATCH_DIR` for temporary conversions.
- `inspect_images` accepts local **PNG, JPEG, and WebP** files. Convert `.bmp`, `.gif`, or `.tiff` into temporary PNGs first:

```python
import os
import tempfile
from pathlib import Path
from PIL import Image


def ensure_inspectable_image(image_path: str) -> str:
    """Convert non-PNG/JPEG/WebP images to a temporary PNG for inspect_images."""
    p = Path(image_path)
    if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        return str(p)
    out_dir = Path(tempfile.mkdtemp(dir=os.environ["BOX_AGENT_SCRATCH_DIR"], prefix="img_conv_"))
    out_path = out_dir / f"{p.stem}.png"
    with Image.open(p) as im:
        im.convert("RGB").save(out_path, format="PNG")
    return str(out_path)
```

---

## Workflow: Image → Structured Data → Verification

1. Call `inspect_images(image_paths=[...], question=...)` using the matching prompt template below (batch related images together when appropriate).
2. Parse the returned Markdown table / values into a `pandas.DataFrame` in Python.
3. Verify totals, row counts, units, and labels against the question before computing aggregates or re-plotting/exporting to the workspace.

---

## Reusable `question` Prompt Templates

### 1. Data Chart (Bar / Line / Pie / Scatter)
> `"这是一张数据图表。请精确提取：(1) 图表标题；(2) X轴标签及单位；(3) Y轴标签及单位；(4) 每个数据点/柱/扇区的具体数值（保留原始精度）；(5) 图例名称；(6) 整体趋势。请以 Markdown 表格格式输出数值数据。"`

### 2. Table Screenshot / Scanned Table
> `"请精确提取图片中表格的所有内容：(1) 输出为 Markdown 表格；(2) 保持原始行列结构不变；(3) 数值保持原样，不四舍五入、不省略；(4) 如有合并单元格，展开并在每行重复填充；(5) 多级表头用 / 分隔。"`

### 3. UI / Dashboard Screenshot
> `"请详细提取该界面的页面布局、所有 UI 组件（卡片/表格/表单/导航）的位置与完整文字及指标数值，不要省略或改写数字。"`

### 4. Diagram / Flowchart / Architecture
> `"请描述该图的类型（流程图/架构图/ER图等）、所有节点名称与内容、节点间连接方向（A -> B）、分支条件及分组层级关系。"`

### 5. General Scanned Page
> `"请完整提取图片中的所有文字、标题、表格和数字信息；表格以 Markdown 表格格式输出，保留原始单位与精度。"`
