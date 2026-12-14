---
name: hyperframes-video-director
description: 视频分镜、短片剪辑、动效与成片验收。配合 hyperframes-video 逐镜选材，不使用生视频模型。
---

# 通用视频制作

**禁止生视频模型**，包括图生视频、续写、重绘、生成式补帧与委托调用。可生成独立静图，不连续生图拼帧。尊重素材、风格、声音与质量要求，保留原件和必要标识，区分实录与模拟。新任务不查旧工程、会话或外部验收脚本。

## 下一步直接做本片

确定观众要看清的变化和交付规格即可开始。只在缺口影响结果时追问。按观看场景选尺寸，未指定且无其他依据时用 1920×1080、30 帧，竖屏交换宽高。按实际需要选起点，混合项目按镜头组合。

- **有现成录像、采访、网页或指定素材**，先检查要用的源文件、时长、画幅和音轨，或打开原页面确认内容。能直接剪辑就剪原片，已有网页保真录制。
- **自绘连续动作、光影或物理效果**，下一次文件操作就写 `film/scene.json`，填本片的真实规格、关键动作和声音时刻，接着实现画面。下面已有完整接口。
- **混剪、图形、字幕或分层动效**，先把实际镜头时长和图层或素材写进 `film/timeline.json`。**三维**只在自由视角、空间关系、机械联动或用户指定时选用，先建关键场景和机位。自建 HTML 按宿主合成规范写入真实内容。

一次解决当前动作，先落实主体、构图和运动，随做随补齐材质、环境、剪辑与声音。始终用目标质量，不降画质或省略细节。接口已知就执行，缺参数只查对应说明，有实际故障再看帮助或源码。不先遍历参考、试探已就绪的工具或另写计划、检查器、空工程。独立操作可同轮，依赖前一步的等成功。长文件按写入工具的分块回执续写。

## 连续绘制

在任务目录运行，脚本路径相对导演技能目录。使用宿主提供的工具，PowerShell 用 `& "$env:BOX_AGENT_PYTHON"`。只运行可信脚本。

```json
{"width":1920,"height":1080,"fps":30,"duration":6,"script":"film.js","images":{},"options":{"cut":2,"accent":3.5}}
```

按本片改写或省略示例参数。JS 和混音脚本直接读同一份 options（这里用秒），同一动作和声音共用时间点。仅在时刻必须由模拟求出时导出事件表。`film/film.js` 只写一个函数表达式，按实际画面分段实现。

```js
async ({canvas,images,width,height,fps,duration,options}) => {
  const ctx = canvas.getContext("2d")
  // 在这里准备可复用的素材与运动状态
  return (t, frame) => {
    // 按绝对时间 t = frame / fps 重画本帧
  }
}
```

不用 import、export 或播放循环。固定随机种子，保持画布尺寸。机位变换只做一次，主体、遮挡和光影用同一坐标系。按内容安排景别、节奏与材质，保留有意停顿。动作叙事要能看清起因、过程、结果，不能靠整图平移或换页代替。

难判断的动作、耗时镜头或长片先批量预览代表帧。1 至 12 个不同帧号，输出到工程内新目录。先看 review-01.jpg，有具体疑点再看对应原图。改动后先复核受影响的时刻。

```sh
"$BOX_AGENT_PYTHON" scripts/draw.py film --scene scene.json --frames 0 59 60 105 179 --out checks/v1
```

## 导出与验收

连续绘制用下面一条命令，规格来自场景。用托管 Python 制作全长混音时保留分轨。无声时去掉混音、音效选项并加 `--silent`。混剪项目按时间线说明用 produce.py，自带成片检查。

```sh
"$BOX_AGENT_PYTHON" scripts/render.py film --scene scene.json --video final.mp4 --contact review.png --mix film/mix.wav --expect-motion 0 2 --expect-motion 2 6 --review-at 2 --audio-cue 3.5 film/accent.wav
```

- `--scene` 相对工程，其余文件相对运行目录，输出用新路径。每个应有明显运动的区间给 `--expect-motion 起秒 止秒`，至少两帧，不跨切点，不选静止处。切点或关键动作给 `--review-at 秒`。需要核对同步且有起音清晰的独立音效时，加 `--audio-cue 秒 全长分轨` 同时取相邻帧和声音证据。没有就省略。最多 32 个区间、12 个时刻，超出分批补查。
- **导出后先读结果、看拼图。** 标准输出是检查器 JSON，进度在标准错误。核对退出码、issues、warnings、规格和运动区间。用 `inspect_images` 的 image_paths 数组一起看实际成片拼图，确认主体相对环境的运动、构图、文字、切点和关键事件。背景、噪声或字幕变化不能证明主体在动。
- 混音自动比对。audio_alignment 只说明抽样音轨与混音的关系。audio_cues 的 matched 只说明音效与分轨匹配，要对照 export_onset_s（估计的成片起音秒数）与同一动作的实际画面。移动的亮区或混音峰值不能单独证明同步。shifted 要排查，inconclusive、缺少分轨或声音难分辨时按要求补听或针对该事件测量。如实区分看过、听过与数值检测。
- **已覆盖要求且无未解决问题就交付。** 不为同版通过项再写整片检查脚本。已有相同 contact_id 只复用看过的采样画面，仍核对新声音、时间、未覆盖区域和改动。发现缺陷就修复并复查受影响部分。只换声音用 `--reuse-video 已有.mp4 --mix 新混音.wav` 复制画面码流。仅检查参数错时保留成片，改用 `--check-only` 和新拼图名，去掉混音与复用选项，有声加 `--require-audio`，比对用 `--reference-mix`。
- 需要可编辑工程时保留相对路径、素材、分轨和重建命令。只要求保留工程无需额外打包。要求可换配乐时附纯音效版和分轨。仅交付成片时中间文件放任务临时目录。

## 仅在所选方法缺少信息时查阅

- 混剪或分层才用 `references/assembly.md`、`references/motion.md`。导出 `"$BOX_AGENT_PYTHON" scripts/produce.py film --out film/movie-01`，有运动计划加 `--motion motion.json`，有轨迹加 `--tracks tracks.json`。
- 原页录制、声音处理看 `references/recording.md`，自建 HTML 看 `references/hyperframes-render.md`。复杂三维看 `references/three.md`，图片映射、WebGL 和绘制批处理看 `references/draw.md`。
- 视觉设计、连续性、混合素材、贴合和遮挡等具体疑问见同一 references 目录的 shots.md、continuity.md、assets-and-motion.md、trajectory.md、motion-check.md、scene.md。需要动态分层时分别制作环境、主体、前景和材质，保持光向、比例、接地、转向和关节运动可信。
- 时间线总览或深入验收见 `references/finish.md`。需要工程归档、时间线回读或承诺重建时见 `references/package.md`。
