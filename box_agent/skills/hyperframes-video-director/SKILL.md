---
name: hyperframes-video-director
description: 直接制作或剪辑视频、动画、短片和宣传片，设计镜头、配音与字幕，检查 MP4 成片。不使用生视频模型。
keywords: [分镜, 剪辑, 配音, 字幕, 宣传片, 动图, videos, animation, mp4, gif, clip, clips, motion-graphics, explainer, vlog]
---

# 视频制作

遵循指定素材、风格、声音和规格。保留原件和必要标识，区分实录与模拟。**禁止生视频模型**，含图生视频、生成式补帧和委托调用，不连续生图拼帧。新任务不读无关旧工程、会话或外部验收脚本。

## 按镜头选方法

每镜先定焦点和要看清的细节，再选拍法。过程或交互是重点时，让观众看清谁带动谁、怎样变化、留下什么结果。取材时保留能独立动作的部件。运镜、字幕和粒子不能代替主体动作。短提示也按此制作，按需读资料。

| 需求 | 制作与导出 |
| --- | --- |
| 城市、旅行、风光 | 无素材默认用 `generate_image` 生图，按动作拆空景、主体和遮挡物，用 `film/scene.json` 或分层合成。见 `references/assets-and-motion.md`。 |
| 设计镜头、引导视线 | 比较前后保留参照，看不清细节或空间关系再换景别或角度。见 `references/shots.md`。 |
| 连续动作、电影化转场 | 沿动作、轮廓或遮挡切镜，避免反复闪白淡黑。二维关节与跨镜衔接用 `await continuity(c)`，见 `references/continuity.md`。 |
| 物理实验、数学公式、讲解 | 优先 HTML 动画，图形、公式和读数共用计算结果，见 `references/hyperframes-render.md`。 |
| 模拟实拍、产品、三维动画（3D） | 默认写实和真实材质贴图。转向、多视角用 Three.js，见 `references/three.md`。需要 Blender 时按 `references/blender.md` 探测本机，不可用就跳过。 |
| 原片剪辑、字幕、合成 | 先看原片和音轨。按 `references/assembly.md` 写 `film/timeline.json`，分层见 `references/motion.md`。用 `"$BOX_AGENT_PYTHON" "scripts/produce.py" film --out film/movie-01`。 |
| 网页、实操演示 | 录制原页面和操作，保留原动画，见 `references/recording.md`。 |
| 明确要求相册、幻灯片或逐页图文 | 见 `references/slides.md`。动效用 `assets/slides.js`，静图按时切换。 |

3D 动画先做低成本预览。选最关键的动作，Three.js 用 preview 抽帧，Blender 先试一小段。用 inspect_images 对照动作前、中、后，确认主体动作、镜头、遮挡和光照，修好问题再按交付规格正式渲染。长渲染优先放后台，按进度推进其他独立工作。

生图计费由宿主确认。不可用时说明并选现有素材或绘制。通常 1080p、30 帧，画幅和时长按平台与内容定。

先处理实际素材或写入工程，无需预查环境或阅读工具源码。不要安装依赖或试跑空场景。只在镜头需要时探测可选渲染器，缺失就换可用方法。沿用宿主提供的 `HYPERFRAMES_BROWSER_PATH`、`HYPERFRAMES_FFMPEG_PATH` 和 `HYPERFRAMES_FFPROBE_PATH`。

临时绘制或混音脚本属于内容制作，修改软件项目仍要遵循工程规范。长文件按 write_file 返回的 next_chunk_index 用 append_file 续写，不能复制历史占位符 `[Full tool-call argument omitted from model history]`。局部修改用 edit_file。工程和成片不用 bash 的 temporary_files。

## 独立绘制

二维接触优先用内置工具，见 `references/contact.md`。

素材放 `film/media/`，在 `film/scene.json` 写 `media/文件名`，不用 ../。动作、反馈和声音共用事件，关键接触、切点标 review。

```json
{"width":1920,"height":1080,"fps":30,"duration":6,"script":"film.js","images":{},
 "events":[{"id":"land","time":3.5,"sound":"hit","review":true}]}
```

内置 bell、tick、hit、sweep、pad，配乐或旁白用 `"audio":[{"file":"media/music.wav","db":-16,"fade":0.5}]`。

`film/film.js` 按秒重画，固定随机种子。用可见支点定交界线，反光面才设 reflection。前景遮挡用 fx.behind，留痕用 fx.trail 回看接触点，离地返回 null。见 `references/draw.md`。

```js
async ({canvas,images,event,contact}) => {
  const c=canvas.getContext("2d"), fx=await contact(c), hit=event("land")
  return t=>{
    c.fillStyle="#162638"
    c.fillRect(0,0,1920,1080)
    const y=200+600*Math.min(1,t/hit)**2
    fx.surface([[860,800],[1060,800]],()=>{
      c.fillStyle="#ffc367"
      c.fillRect(880,y-120,160,120)
    },{reflection:.25})
  }
}
```

任务目录运行，PowerShell 用 `& "$env:BOX_AGENT_PYTHON"`。预览取动作前中后 1 至 12 帧。--scene 和 --out 相对工程，成片和拼图相对任务目录。用新文件名。

```sh
"$BOX_AGENT_PYTHON" "scripts/draw.py" film --scene scene.json --frames 0 60 104 105 106 179 --out checks/v1
"$BOX_AGENT_PYTHON" "scripts/render.py" film --scene scene.json --video final.mp4 --contact review.png
```

## 看图与交付

渲染后用 inspect_images 看成片抽帧或拼图，同看全景和 DETAIL 局部。按播放尺寸看焦点，对齐同一动作前、中、后的主体和参照物，检查接触点、遮挡和切点衔接。整图推拉和装饰动效不能代替主体动作。缺局部用 --focus 和 --from-preview 复用原帧。read_video 也会抽帧，只在有未覆盖的片段或语音任务时补用。

- 首次导出按连续动作加 `--expect-motion 起秒 止秒`，避开切点和停顿。整片静止可用 `--allow-still`。查退出状态、issues、warnings 和成片拼图。motion 只测帧差，另核对切点衔接、文字和读数与画面是否一致。
- 试听关键动作的声音，未试听要说明。只补查疑点和缺项，见 `references/finish.md`。只换声音用 `--reuse-video 原片.mp4`，动作时刻改变需重绘。
- 交付工程附源码、素材和重建命令。独立绘制用 `"$BOX_AGENT_PYTHON" "scripts/package.py" film --scene scene.json --out source.zip`，时间线省去 --scene。其他素材见 `references/package.md`。
