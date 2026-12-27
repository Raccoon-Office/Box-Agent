---
name: hyperframes-video-director
description: 制作或剪辑视频、动画、短片和宣传片。内置离线 3D 渲染，支持 GLB 模型、贴图、物体动作与镜头编排。可配音、加字幕、检查 MP4 成片。不使用生视频模型。
keywords: [分镜, 剪辑, 配音, 字幕, 宣传片, 动图, videos, animation, mp4, gif, clip, clips, motion-graphics, explainer, vlog]
---

# 视频制作

遵循指定素材、风格、声音和规格。保留原件和必要标识，区分实录与模拟。**禁止生视频模型**，含图生视频、生成式补帧和委托调用，不连续生图拼帧。新任务不读无关旧工程、会话或外部验收脚本。

## 按镜头选方法

先按需求做最关键的一镜，仅读所选方法的资料。每镜先定焦点和要看清的细节。让观众看清谁带动谁、怎样变化、留下什么结果。保留能独立动作的部件。运镜、字幕和粒子不能代替主体动作。短提示也按此制作。

| 需求 | 制作与导出 |
| --- | --- |
| 城市、旅行、风光 | 无素材默认用 `generate_image` 生图，按动作拆空景、主体和遮挡物，用 `film/scene.json` 或分层合成。见 `references/assets-and-motion.md`。 |
| 设计镜头、引导视线 | 比较前后保留参照，看不清细节或空间关系再换景别或角度。见 `references/shots.md`。 |
| 连续动作、电影化转场 | 沿动作、轮廓或遮挡切镜，避免反复闪白淡黑。二维关节与跨镜衔接用 `await continuity(c)`，见 `references/continuity.md`。 |
| 物理实验、数学公式、讲解 | 优先 HTML 动画，图形、公式和读数共用计算结果，见 `references/hyperframes-render.md`。 |
| 3D 物件、GLB、模拟实拍、产品 | 默认写实和真实材质贴图。按下方「三维动作」先做动作预览。编排、跟拍、布景和导出只读 `references/actors.md`。 |
| 独立关节、网格形变、已有自定义三维工程 | 见 `references/three.md`。用户要求 Blender 时按 `references/blender.md` 探测本机，不可用就跳过。 |
| 原片剪辑、字幕、合成 | 先看原片和音轨。保留同期声时在 shots 中直接写原片 file、in 和 duration，按原时间戳同步裁切，无需拆音轨或补偿起点差。常规字幕用 overlays 中的 text 图层，直接保留文字和起止时间。导出后对照 soundAfterSilence（静音结束时刻）和动作帧。按 `references/assembly.md` 写 `film/timeline.json`，分层见 `references/motion.md`。用 `"$BOX_AGENT_PYTHON" "scripts/produce.py" film --out film/movie-01`。 |
| 网页、实操演示 | 录制原页面和操作，保留原动画，见 `references/recording.md`。 |
| 明确要求相册、幻灯片或逐页图文 | 见 `references/slides.md`。动效用 `assets/slides.js`，静图按时切换。 |

先做低成本预览。二维抽关键帧，剪辑看切点两侧，三维检查主体动作、镜头、遮挡和光照。电影版在正式渲染前仍要完整预览。长渲染放后台，先做其他独立工作。

生图计费由宿主确认。不可用时说明并选现有素材或绘制。通常 1080p、30 帧，画幅和时长按平台与内容定。

先处理实际素材或写入工程，无需预查环境或阅读工具源码。不要安装依赖或试跑空场景。只在镜头需要时探测可选渲染器，缺失就换可用方法。沿用宿主提供的 `HYPERFRAMES_BROWSER_PATH`、`HYPERFRAMES_FFMPEG_PATH` 和 `HYPERFRAMES_FFPROBE_PATH`。

临时绘制或混音脚本属于内容制作，修改软件项目仍要遵循工程规范。长文件按 write_file 返回的 next_chunk_index 用 append_file 续写，不能复制历史占位符 `[Full tool-call argument omitted from model history]`。局部修改用 edit_file。工程和成片不用 bash 的 temporary_files。

## 三维动作

物件整体运动直接编排 `shot/film.json`。引擎自动居中、接地、跟拍和逐帧检查。动作工程只改 film.json、lib/design.js 和素材。不要新建 scene.js，它会覆盖内置场景。先完成用户要求的动作，再修饰布景。

1. 在任务目录选一条命令建新工程。一个 GLB 用 `"$BOX_AGENT_PYTHON" "scripts/three.py" init shot --model "附件.glb" --draft`，先看 shot/draft/review-01.jpg 判断原始朝向。多个模型用 `"$BOX_AGENT_PYTHON" scripts/three.py init shot --plan plan.json --draft`。自建主体用 `"$BOX_AGENT_PYTHON" scripts/three.py init shot --example motion`，在 shot/lib/design.js 的 build 里按 id 返回造型。
2. 直接改 film.json 的规格和 actors。每个主体一项，把用户的动词按时间写成平移 path、离地 lift 和转角 turn。保留实际 model 文件名，自建主体省略 model。下面一项演示部件移到装配位，转向后落稳。

```json
{"id":"part","model":"部件.glb","size":1.2,
 "path":[[0,-2,0],[2,0,0,"out"]],"lift":[[0,0.7],[2,0.7],[3,0,"in"]],
 "turn":[[0,0,-60,0],[2,0,0,0,"smooth"]]}
```

3. 跳起用 `"lift":{"type":"jump","start":1,"end":3,"height":0.6}`。落下用 drop，回弹次数填 rebounds。下倾用 `"turn":{"lower":"-X","keys":[[0,0],[1,25],[2,0]]}`，按原模型朝向替换要压低的那一端。固定轴滚动用 rollAxis 配直线路径，任意方向滚动填 rollRadius。用 view 运镜，surface 绑定地面贴图。无需另写求解器、相机或场景入口。
4. 执行 `"$BOX_AGENT_PYTHON" scripts/three.py preview shot --draft --out shot/look-01`。核对 subjectMotion 的路程、转角和落地次数，多物体还要看从左、从近数的名次。要倾斜时看 peakTilt 帧，核对提示里实际压低的一侧与目标部件。展示某一面时查 endAzimuth 和尾帧。方向或先后有误就改动作表重新预览。用 lighting 打光，额外布景放在 lib/design.js 的 decorate 中。确认台面高度与 groundY 一致。
5. 草稿里主体、材质、动作和镜头都符合要求，就去掉 `--draft` 完整预览，核对后执行 `render`，复看成片并交付。调整细节前保留最近能运行的 film.json 和 lib。新改动让画面变差或脚本跑不通时，回到可用版本，只修仍未满足的要求。

## 独立绘制

独立绘制和字幕叠加默认使用系统字体，先看预览有无缺字，无需扫描字体目录或打包系统字体。二维接触优先用内置工具，见 `references/contact.md`。

素材放 `film/media/`，在 `film/scene.json` 写 `media/文件名`，不用 ../。动作、反馈和声音共用事件，关键接触、切点标 review。

```json
{"width":1920,"height":1080,"fps":30,"duration":6,"script":"film.js","images":{},
 "events":[{"id":"land","time":3.5,"sound":"hit","review":true}]}
```

内置 bell、tick、hit、sweep、pad，配乐或旁白用 `"audio":[{"file":"media/music.wav","db":-16,"fade":0.5}]`。

`film/film.js` 只初始化一次。秒数 t 和从零开始的帧号 frame 只传给返回的绘制函数。位置、读数、透明度等随时间变化的计算写在函数内，固定随机种子。用可见支点定交界线，反光面才设 reflection。前景遮挡用 fx.behind，留痕用 fx.trail 回看接触点，离地返回 null。见 `references/draw.md`。

```js
async ({canvas,images,event,contact}) => {
  const c=canvas.getContext("2d"), fx=await contact(c), hit=event("land")
  return (t, frame)=>{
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

预览和成片都用 inspect_images 同看全景与 DETAIL 局部。按播放尺寸对齐同一动作前、中、后的主体和参照物，检查部件连接、接触点、遮挡和切点衔接。整图推拉和装饰动效不能代替主体动作。缺局部用 --focus 和 --from-preview 复用原帧。抽帧未覆盖所需片段时，用 read_video 补看画面。它不处理音频。

- `three.py render` 已逐帧解码并检查规格。比对 review.json 的 subjectMotion 和解码拼图，逐项确认题目要求。动作表工程按 projectFiles 交付，无需补写场景、查看器或重复检查脚本。额外试验放在另一目录，保留导出时的工程。
- 使用 `scripts/render.py` 首次导出时按连续动作加 `--expect-motion 起秒 止秒`，避开切点和停顿。整片静止可用 `--allow-still`。查退出状态、issues、warnings。按 verification 修复 failed，复用通过项，补查 needs_review 和缺项。motion 只测帧差。先用已有报告和相邻帧核对动作、声音与读数。自写检查报错时，分清是成片有误还是检查方法失效。若同一检查反复报错，改用原始画面、声音或时间戳交叉核实，保留已导出的版本，说明仍未核实的部分。不要放宽标准。
- 看成片拼图，核对切点、文字、读数。数据动画用同一组数值绘制图形和标签，核对合计、最大位数和片尾所需内容，检查最后一帧是否仍然可读。试听关键动作，未听要说明。只换声音用 `--reuse-video 原片.mp4`，动作时刻改变需重绘。见 `references/finish.md`。
- 交付可编辑工程时保留场景代码、时间线、素材和实际重建命令。用户指定成片路径时，把核对过的成片复制到该路径，并确认文件可用。直接调用插件的渲染和检查脚本，无需复制到工程里改写。独立绘制用 `"$BOX_AGENT_PYTHON" "scripts/package.py" film --scene scene.json --out source.zip`，时间线省去 --scene。其他素材见 `references/package.md`。
