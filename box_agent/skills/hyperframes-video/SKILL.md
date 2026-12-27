---
name: hyperframes-video
description: HyperFrames 视频制作。写实 3D 动画、GLB、材质贴图与自动跟拍在此直接编排，生成 MP4 和可编辑工程。支持 HTML 动画、页面录制和 GIF。
keywords: [video, videos, animation, mp4, gif, hyperframes, gsap, motion-graphics, explainer-clip, 视频, 动画, 短片, 动图, 成片, 宣传片, 动效, 剪辑, clip, clips]
related_skills: [html-templates, hyperframes-video-director]
---

# HyperFrames Video

按用户指定的工具、素材和规格制作，保留原件。禁止调用生视频模型。只分析视频或讨论方案时无需启动渲染。

## 三维物体直接制作

选中视频插件后，普通三维短片在这里完成。你是导演，负责填动作计划，插件负责造型、贴图、布光、接地、运镜、渲染和验收。普通写实、高清、离线、可编辑均用精细版 detail。只有明确指定电影级或最高画质时才用电影版。

1. 核对附件文件名，直接在旁边写一份 plan.json。普通物体第一版只写这份 JSON。用 model 导入原模型或用 parts 做全外形，台面直接用 surface。默认已有影棚、灯光、阴影和环境反射。不要先读引擎源码、调用其他技能、写 JS 或搭第二个场景。
2. 用 `"$BOX_AGENT_PYTHON" "scripts/make3d.py" plan.json --out output/name.mp4 --archive --check-plan`。改成用户指定文件名。此命令直接运行导演的 three.py make，自动完成逐帧预检、渲染、编码、解码和工程回读。素材在其他目录时加 --assets 目录。无需工程包可省略 --archive。
3. 一次 inspect_images 看完返回的拼图，核对外形、材质和构图。动作看 subjectMotion 的逐帧实测。airborneStarts 和 landings 分别是离开支撑面、重新接触的首帧，lastMoveFrame 是最后变化帧。不要用压缩像素复算位姿。达标就交付 MP4 和所需的 -source.zip，解压即为可编辑工程。规格与工程内容直接引用命令返回的解码结果和 projectFiles，除非用户另有检查要求，无需再跑 ffprobe、解包或写验证脚本。
4. 只有未满足的要求才需要返工。保留可用版本，按检查提示或画面定位到计划字段。尺寸、间隙、遮挡、贴图问题先只改对应部件，不换成 JS。用新 --out 导出，对比同帧，没改善就回到较好的计划。从同一次成功回执取 MP4 和 -source.zip 成对交付。指定了文件名就先成对移开自己的旧稿，再把选中版本的两份文件一起改名，保留用户原件。不要只替换视频或为了改名重渲。

```json
{"width":1280,"height":720,"fps":24,"duration":4,"lockCamera":true,
 "view":[[0,0,16,0.85]],"groundColor":"#dad6cf",
 "actors":[{"id":"base","size":1.6,"parts":[
   {"shape":"cylinder","size":[0.8,0.8,0.12],"radius":0.025,"color":"#565351","metalness":0.65}]},
  {"id":"item","on":"base","size":1,"yaw":[[0,-60],[3,0,"smooth"]],
   "parts":[{"shape":"box","size":[1,0.64,0.4],"radius":0.045,"color":"#226b66","clearcoat":0.6},
    {"shape":"cylinder","size":[0.04,0.04,0.025],"mount":{"face":"+Z","points":[[-0.22,0],[0.22,0]]},"metalness":0.7}]}]}
```

按需求替换全部造型。无需支撑时省去 base 和 on。多个物体先确定关系。上下叠放用上例的 on，左右并排用顶层 `"layout":"row"`，指定具体位置用 path。--check-plan 在渲染前检查这些选择和回弹时刻。收到错误按提示改原计划即可。

- 每个能独立运动的整体是一个 actor，size 缩放整体最长边。有附件用 `"model":"原名.glb"` 替换 parts。自建物体组合 parts，Y 向上，at 是局部中心，rotate 是三轴角度。部件 size 必须是数组。box [长,高,深]，sphere [半径]，cylinder [顶半径,底半径,高]，cone [底半径,高]，torus [环半径,管半径]。圆环贴着同轴圆柱时，环半径 = 柱半径 + 管半径，radial gap 会提示明显间隙，有意留空可保留。圆环平放，竖起用 `"rotate":[90,0,0]`。box 和等径圆柱可加小于最薄尺寸一半的圆角 radius。回转体用 lathe 和从下往上的 profile 半径与高度点对，省略 size。
- 同一物体由多层紧贴组成时，给 actor 加 `"stack":"y"`，parts 从下往上写，各层自动居中贴合。相同层只写一次并填 count，全体省去 at、step、mount。沿横向或纵深叠放用 x 或 z。仅用于整组层叠，套接、交错或需要留空时用 at，重复排列用 count 和 step。在长方体表面安装细节用 mount，part 填前面 box 的下标，默认 0。face 取 ±X、±Y、±Z 之一，points 相对面中心写多个 [向右,向上] 坐标，自动贴面转向，勿再加 at 或 rotate。
- 贴图用 `"maps":{"color":"颜色.jpg","normal":"法线.jpg","roughness":"粗糙度.jpg"}` 放部件上，或在顶层 surface 内放 maps 和 `"repeat":[32,32]` 给台面铺图，台面自动铺满，勿填 surface.size。去掉偏色加 `"saturation":0`。金属和釉面可调 color、metalness、roughness、clearcoat、clearcoatRoughness。纯色地面用顶层 groundColor。顶层 lighting 可调 exposure、ambient、fog、background。主光 sun 和轮廓光 rim 用对象，如 `"rim":{"intensity":2,"position":[3,3,-2]}`。调整反光先改光源方位、roughness 和 clearcoat，保留原造型。
- 水平转向用 yaw [秒,角度]。+Z 是正面。固定机位方位角为 0° 时，从 +X 侧转到正面可写 `"yaw":[[0,-90],[3,0,"smooth"]]`。倾斜或多轴翻转才换用 turn [秒,X角,Y角,Z角]。view 是 [秒,方位角,仰角,构图占比]。运镜用多行 view，省略 lockCamera 和 focusAt。绕拍方位角之差就是绕行角度，用两端和一次 smooth，停稳段重复末值。固定机位用一行 view 加顶层 `"lockCamera":true`，仅此时可选 focusAt 秒数让主体在该时刻居中。
- path 是 [秒,X,Z]，lift 是 [秒,离地高度]。物体上下叠放时，先写下层，给上层写 `"on":"下层id"`，自动对齐下层平顶并跟随平移。此时 lift 的 0 表示落在顶面，path 变成相对偏移。跳起或连续回弹优先让插件排帧，用 `"lift":{"type":"jump","start":0.5,"end":3,"height":0.8,"rebounds":1}`。从高处落下改成 drop，rebounds 直接填回弹次数，不要另写触地关键帧。直线滚动用 path 与滚轴 rollAxis（x、y 或 z），无需再转动。动作行末加 "out" 减速或 "smooth" 缓动。

## 其他制作方法

独立关节、网格形变、已有自定义工程、用户指定电影版或 Blender，以及剪辑、二维动画、配音和专项检查，读取 `get_skill("hyperframes-video-director")`。仅造型超出部件能力时查该技能的造型扩展，仍用计划安排整体运动。普通三维短片无需切换流程。

仅自建 HyperFrames HTML 或保真录制网页时看 `references/authoring.md`。自建合成严格渲染，Canvas 随注册的 GSAP 时间轴同步绘制，单靠 seekHyperframes 预览回调可能导出静帧。

写入长文件时，按 `write_file` 返回的 `next_chunk_index` 用 `append_file` 续写。文件写完再预览或渲染。

缺少导演技能时用现有工具继续。保留原件，禁止生视频模型，交付前查看实际成片。
