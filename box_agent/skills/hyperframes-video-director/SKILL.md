---
name: hyperframes-video-director
description: 直接制作或剪辑视频、动画和短片，按内容选材，检查实际成片。不使用生视频模型。
---

# 视频制作

按用户的素材、风格、声音和规格制作。**禁止生视频模型**，包括图生视频、生成式补帧和委托调用。可生成独立静图做背景、纹理或分层素材，不连续生图拼帧。保留原件和必要标识，区分实录与模拟。新任务不查旧工程、会话或外部验收脚本。

## 先做出能判断效果的内容

- 有原片、录屏或指定素材，先看原件和音轨，找实际切点。剪辑、字幕、图表和分层动效，把第一个真实镜头写进 `film/timeline.json`。实录保留操作和结果。
- 自绘连续动作，直接写 `film/scene.json` 和第一段绘制代码，先让主体和环境发生关键变化。用预览决定细节，别只做整图推拉或轮播。
- 按内容混用镜头和技法。用户指定三维，或视角、遮挡和机构运动需要空间建模时用三维。画幅按观看场景选，未指定通常为 1080p、30 帧。

自绘按下方接口开始，缺具体参数才查对应资料。用宿主环境，不预查源码、安装依赖或预跑空场景。按 write_file 回执用 append_file 续写长文件，局部用 edit_file。先修原因再重试。

## 独立绘制

按题目改写配置，让画面和混音共用事件时刻。

```json
{"width":1920,"height":1080,"fps":30,"duration":6,"script":"film.js","images":{},"options":{"cut":2,"accent":3.5}}
```

`film/film.js` 写函数表达式。固定随机种子，相关物体共用坐标、机位和接触边界。按绝对时间完整重画，不依赖前一帧、播放循环或 import/export。

```js
async ({canvas,images,width,height,fps,duration,options}) => {
  const ctx = canvas.getContext("2d")
  return (t, frame) => {
    // t = frame / fps
  }
}
```

从任务目录调用可信脚本，PowerShell 用 `& "$env:BOX_AGENT_PYTHON"`。批量预览 1 至 12 个不同帧号，从 0 起算。--scene 和预览路径相对工程。新目录内有 review-01.jpg 和各帧原图。

```sh
"$BOX_AGENT_PYTHON" "scripts/draw.py" film --scene scene.json --frames 0 59 60 96 105 114 179 --out checks/v1
```

## 预览时定好画面

按播放尺寸看开头、关键变化前后和结尾。用 inspect_images 同批看拼图和重要细节的代表帧。把能一起判断的问题一起修，再复看受影响的时刻。

- 主体是否真在动？支撑、接触、透视和遮挡是否可信？动作发生后，环境、光影和声音是否有相应变化？
- 文字、数据、操作与原件是否一致？重点能否看清、读完？对照要求核实材质、光色、层次和镜头节奏。

## 导出与交付

自绘用一条命令导出并检查。除 --scene 外路径相对运行目录，使用新输出名。无声时去掉混音和音效参数，加 --silent。

```sh
"$BOX_AGENT_PYTHON" "scripts/render.py" film --scene scene.json --video final.mp4 --contact review.png --mix film/audio/mix.wav --expect-motion 0 2 --expect-motion 2 6 --review-at 2 --audio-cue 3.5 film/audio/accent.wav
```

- 运动区间至少两帧，不跨切点或静止段。--review-at 取事件与相邻帧。--audio-cue 用起音秒数和独立全长分轨。需要密采样或保存检查结果时，同次加 --contact-samples 24 或 --report checks.json。
- **核对实际成片**。读退出码、规格、issues、warnings 和运动结果，用 inspect_images 的 image_paths 看导出拼图，核实关键事件和切点。相同 contact_id 只复用已看过的采样画面。拼图无法判断连续性时才用 read_video 补看那一段。
- audio_alignment 比较成片与混音。audio_cues 的 matched 要对照 export_onset_s 和画面。shifted 排查错位，inconclusive 或缺分轨时试听或局部测量。区分听感和测量。
- 有具体缺陷才返工。补检查用 --check-only，换混音用 --reuse-video。要求满足就交付，不重复探测、抄报告或只为可选润色重导。
- 保留工程交付源码、素材、分轨与重建命令。需要 ZIP 用 `"$BOX_AGENT_PYTHON" "scripts/package.py" film --scene scene.json --audio-dir audio --include make_audio.py --out source.zip`。输入相对工程。时间线省去 --scene，--audio-dir 只收指定子目录内的音频，--include 补本片源文件。只打包可分发文件。已有清单和回读，缺件只重打包。要求换乐时附纯音效版和分轨。

## 按需查阅

- 剪辑见 `references/assembly.md`，分层见 `references/motion.md`。时间线合成与检查用 `"$BOX_AGENT_PYTHON" "scripts/produce.py" film --out film/movie-01`。
- **现有网页或 HTML 转视频**，先按 `references/recording.md` 录制原页面，不重做画面。
- 实录和旁白见 `references/recording.md`，自建 HTML 合成见 `references/hyperframes-render.md`，三维见 `references/three.md`。
- 绘图扩展见 `references/draw.md`。同目录下，取材见 assets-and-motion.md，分镜见 shots.md、continuity.md，轨迹见 motion-check.md。
- 导出排错见 `references/finish.md`，额外素材与重建见 `references/package.md`。
