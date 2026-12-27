---
name: hyperframes-video
description: HyperFrames 视频制作。写实 3D 动画、GLB、材质贴图与自动跟拍在此直接编排，生成 MP4 和可编辑工程。支持 HTML 动画、页面录制和 GIF。
keywords: [video, videos, animation, mp4, gif, hyperframes, gsap, motion-graphics, explainer-clip, 视频, 动画, 短片, 动图, 成片, 宣传片, 动效, 剪辑, clip, clips]
related_skills: [html-templates, hyperframes-video-director]
---

# HyperFrames Video

按用户指定的工具、素材和规格制作，保留原件。禁止调用生视频模型。只分析视频或讨论方案时无需启动渲染。

## 三维物体直接制作

用户需要三维物件、产品、GLB 或运动演示时，本节已包含从制作到验收的完整方法。直接按本节执行，无需再调用 get_skill。内置编排负责多个主体的动作、接地、相机和检查。写实、贴图、高清、离线、看过效果、可编辑工程都用精细版 detail。只有用户明确指定电影级或最高画质才进入电影版。

1. 看附件，在素材旁写一份 plan.json。普通新片保持 JSON 计划，主体形状、材质、贴图、灯光、动作和机位集中写在这里。按下面的样式换成所需主体、规格和时间。普通镜头到这里直接制作，无需先读其他指南、建工程目录或编写脚本。
2. 运行 `"$BOX_AGENT_PYTHON" "scripts/make3d.py" plan.json --out output/name.mp4 --archive`。使用用户指定文件名。此入口调用导演的 three.py make。素材在其他目录时加 --assets 目录。无需工程包可省略 --archive。
3. 一次 inspect_images 看全部成片拼图，对照 subjectMotion 核对主体动作与静止时段。出现 part gap 时核对部件是否悬空。命令已逐帧预检、编码、解码并回读工程包。达标后交付 MP4 和所需的 -source.zip。解压即为可编辑工程。发现明确问题时集中改原计划，换新输出名再运行一次。无需再拆包、重复渲染、测试复现或为已达标的成片增写脚本。

```json
{"width":1280,"height":720,"fps":24,"duration":4,
 "actors":[{"id":"item","size":1,"parts":[
   {"shape":"box","size":[1,0.7,0.45],"radius":0.04,"color":"#247877","clearcoat":0.65},
   {"shape":"sphere","size":[0.08],"at":[-0.3,0,0.22],"count":4,"step":[0.2,0,0],"metalness":0.7}],
   "path":[[0,-1,0],[2,0,0,"out"]],"turn":[[0,0,0,0],[3,0,90,0,"smooth"]]}],
 "view":[[0,20,15,0.75]],"groundColor":"#dedcd8"}
```

- 每个刚性整体一个 actor。附件用 `"model":"原名.glb"` 替换 parts。自建物体先用 parts 组合，坐标 Y 向上，at 是局部中心，rotate 是三轴角度。actor.size 是整体最长边。部件 size 按 box 长高深、sphere 半径、cylinder 顶半径底半径高、cone 底半径高、torus 环半径管半径填数组。圆环平放，竖起用 `"rotate":[90,0,0]`。重复细节用 count 和 step。box 和等径圆柱可加小于最薄尺寸一半的圆角 radius。旋转体用 lathe 和从下往上排列的 profile 半径与高度点对。
- 贴图用 `"maps":{"color":"颜色.jpg","normal":"法线.jpg","roughness":"粗糙度.jpg"}` 放部件上。材质可用 color、metalness、roughness、clearcoat、clearcoatRoughness。顶层 surface 接相同贴图字段，铺地面加 `"repeat":[32,32]`，去除偏色加 `"saturation":0`。纯色地面用顶层 groundColor。顶层 lighting 可调 exposure、ambient、sun、rim、fog、background。
- 时间单位秒。path 是位置 [秒,X,Z]，turn 是 [秒,X角,Y角,Z角]，lift 是 [秒,离地高度]。跳起与落下可用 `"lift":{"type":"jump","start":0.5,"end":3,"height":0.8,"rebounds":1}`，从高处落下把 jump 换成 drop，rebounds 为回弹次数。直线滚动用 path 和滚轴 rollAxis（x、y 或 z），内置按路程转动。动作行末加 "out" 减速或 "smooth" 缓动。view 是 [秒,方位角,仰角,构图占比]，自动跟拍。固定机位用一行 view 加顶层 `"lockCamera":true`。

## 其他制作方法

独立关节、网格形变、已有自定义工程、用户指定电影版或 Blender，以及剪辑、二维动画、配音和专项检查，读取 `get_skill("hyperframes-video-director")`。仅造型超出部件能力时查该技能的造型扩展，仍用计划安排整体运动。普通三维短片无需切换流程。

仅自建 HyperFrames HTML 或保真录制网页时看 `references/authoring.md`。自建合成严格渲染，Canvas 随注册的 GSAP 时间轴同步绘制，单靠 seekHyperframes 预览回调可能导出静帧。

写入长文件时，按 `write_file` 返回的 `next_chunk_index` 用 `append_file` 续写。文件写完再预览或渲染。

缺少导演技能时用现有工具继续。保留原件，禁止生视频模型，交付前查看实际成片。
