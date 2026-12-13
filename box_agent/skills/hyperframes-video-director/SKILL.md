---
name: hyperframes-video-director
description: 视频分镜、短片剪辑、动效与成片验收。配合 hyperframes-video 逐镜选材，不使用生视频模型。
---

# 通用视频制作

**禁止生视频模型**，包括图生视频、续写、重绘、生成式补帧和委托调用。可生成独立静图，不用连续生图拼帧。保留必要标识，区分实录、拟景、插画和模拟。尊重指定风格、素材、质量和声音要求。保留原件，新任务不翻找旧工程、会话或外部验收脚本。

## 先完成实际内容

1. 确认观众要看清什么、主体如何变化、声音在何时发生。按内容选下方一条或几条路径。只在缺口实质影响结果时追问。未定规格时按观看场景选择，仍不明确用 1920×1080、30 帧，竖屏交换宽高。
2. 方案足以执行时，下一步直接写入可用的工程内容。简单计算交给工具，不在开工前推演所有实现和验收分支。接口已知就用，缺参数才看对应说明或帮助，出现具体故障再定位源码。无需遍历示例、测试模板或另写计划。独立操作放在一轮，有依赖的等前一步成功。
3. 一开始就用目标质量。短片直接做完整内容。长片、昂贵镜头或难判断的动作先看有代表性的片段。按同一时间表安排画面和分轨，区分准备、触发和余响。先确定新输出名和交付目录，保留已被引用的文件。只要成片时，中间文件放当前任务的临时目录，交付目录只放约定文件。
4. 使用 `hyperframes-video` 宿主提供的工具。下文从任务目录运行，脚本路径相对导演技能目录，Windows PowerShell 用 `& "$env:BOX_AGENT_PYTHON"`。用文件工具写源码和配置，长文件按工具回执续写。Python 单元只放 Python 代码。

## 根据内容选择

- 录像、采访、字幕、录屏优先剪原素材，按需看 [录屏与声音](references/recording.md)。已有网页保真录制。文字、图表、路径和图层可用 [分层动效](references/motion.md)。自建 HyperFrames HTML 用 [工程与渲染](references/hyperframes-render.md) 的模板和严格渲染。
- 连续动作、自定义物理或光影可直接用下方绘制接口。自由视角、复杂空间、机械联动或用户指定时用 [三维](references/three.md)。画质要求本身不决定工具。按需参考 [镜头选择](references/shots.md) 和 [动作与剪辑](references/continuity.md)，有意停顿、循环或长镜头按内容保留。
- 混合素材按 [素材和动效](references/assets-and-motion.md) 做。细节不足且允许生图时分别制作背景、可动主体、前景或材质，留出运动空间。统一姿态、比例、光向和透视，透明边缘放在明暗背景上检查，按接触位置做投影。表演和大幅转向需要真实动作、部件姿态、逐姿绘制或骨骼。
- 贴合与沿边移动按 [轨迹与接触](references/trajectory.md) 记录落点。遮挡按 [动态检查](references/motion-check.md) 比较同机位隐藏活动层的对照。无法拆层时看关键帧，不能虚构对照或坐标。关节用各自转轴并共享整体运动，核对最大转角与接触，三维可用 [watchJoint](references/scene.md)。
- 混剪或分层合成按 [时间线](references/assembly.md) 写 film/timeline.json。各镜头用 file 或 layers，独立音轨分 music、voice、effect。运行 `"$BOX_AGENT_PYTHON" scripts/produce.py film --out film/movie-01`。有运动计划加 `--motion motion.json`，有轨迹加 `--tracks tracks.json`。其他路径直接出片无需补时间线。

## 连续绘制接口

同一场景按绝对时间切机位。先写 film/scene.json 和 film/film.js。以下为接口，按本片改参数、事件和绘制内容。只运行可信脚本。

```json
{"width":1920,"height":1080,"fps":30,"duration":6,"script":"film.js","images":{},"options":{}}
```

JS 文件只写一个函数表达式 `async ({canvas,images,width,height,fps,duration,options}) => (t,frame) => { /* 绘制当前帧 */ }`。无 import、export 或播放循环。初始化时复用固定资产，逐帧根据 `t = frame / fps` 完整重画，保持尺寸，随机数固定种子。图片映射、WebGL 和批量镜头见 [绘制细节](references/draw.md)。

按需预览用一次 `"$BOX_AGENT_PYTHON" scripts/draw.py film --scene scene.json --frames 0 30 60 --out checks/v1`，使用工程内新目录。先看带帧号的 review-01.jpg，有明确疑点再看对应原图。导出用以下一条命令，规格取自场景。可用托管 Python 制作全长混音并保留分轨。

```sh
"$BOX_AGENT_PYTHON" scripts/render.py film --scene scene.json --mix film/mix.wav --video final.mp4 --contact review.png --expect-motion 0 2 --expect-motion 2 6 --review-at 2
```

- `--scene` 相对工程，其他文件相对执行目录。每个应有明显运动的片段用 `--expect-motion 起秒 止秒`，每段至少两帧，不跨切点，不选有意静止处。切点、关键动作或声音用 `--review-at 秒` 生成带帧号的相邻帧拼图。一次最多 32 段、12 个时刻，超出用下方复验命令分批检查。无声省略 `--mix` 并加 `--silent`。只换声音加 `--reuse-video 已有.mp4`，新混音替换全部原声，视频码流直接复制。
- 复验已有文件使用新拼图名，加 `--check-only`，去掉 `--mix`、`--reuse-video`。有声加 `--require-audio`，需要比对混音加 `--reference-mix film/mix.wav`。

## 从结果决定下一步

- 先读实际导出的检查结果。看 issues、warnings、运动区间和帧号。用 `inspect_images` 的 `image_paths` 数组集中看成片拼图。确认主体相对环境的动作、构图、文字和切点。仅镜头、背景、噪声或字幕变化不能证明主体在动。预览不替代成片检查。
- `--mix` 自动抽样比对原混音和成片。audio_alignment 的 aligned 仅证明采样段对齐，shifted 提示偏移，inconclusive 需按需求补听或核对。同步要求另看同一事件的实际画面和对应分轨起音，勿用全画面最亮或混音最响时刻代替。多镜总览和深入检查见 [成片验收](references/finish.md)。
- 每项要求用直接证据核对一次。已看过的相同 contact_id 表示拼图相同，仅复用这些采样画面的观察。仍检查新的声音、时间、未覆盖区域和改变的内容。只修实际缺陷，先验证改动生效，再重做受影响片段。命令失败先看退出码与已完成步骤，检查参数错就复用成片。无需另写脚本复算已有结果。
- 要求已覆盖且无未解决问题就交付检查过的版本。需换配乐附 effects.mp4 和分轨。需工程时保留相对路径、素材和可复用命令，时间线按 [工程打包](references/package.md) 回读。已有同版成功记录时不为说明文档重渲。说明检查范围和局限，区分听看与数值检测。
