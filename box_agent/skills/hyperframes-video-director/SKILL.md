---
name: hyperframes-video-director
description: 视频剪辑、配音、字幕、二维动画、独立关节或变形、电影级制作及 MP4 专项检查。一般 3D 物件、GLB 运动和写实贴图短片直接使用视频制作入口即可。
keywords: [分镜, 剪辑, 配音, 字幕, 宣传片, 动图, videos, animation, mp4, gif, clip, clips, motion-graphics, explainer, vlog]
---

# 视频制作

遵循指定素材、风格、声音和规格。保留原件和必要标识，区分实录与模拟。**禁止生视频模型**，含图生视频、生成式补帧和委托调用，不连续生图拼帧。新任务不读无关旧工程、会话或外部验收脚本。

普通三维新片直接按下方「三维动作」制作。写实、贴图、高清、检查成片和交付可编辑工程都用精细版 detail。第一步看素材，第二步写计划，直接运行制作命令。本页示例已足够时无需再查其他资料。只在用户明确指定电影级或最高档时才用电影流程。

## 按镜头选方法

先按需求做最关键的一镜，仅读所选方法的资料。每镜先定焦点和要看清的细节。让观众看清谁带动谁、怎样变化、留下什么结果。保留能独立动作的部件。运镜、字幕和粒子不能代替主体动作。短提示也按此制作。

| 需求 | 制作与导出 |
| --- | --- |
| 3D 物件、GLB、模拟实拍、产品 | 默认写实和真实材质贴图。只要是整体运动，先按下方「三维动作」写一份计划，用 `three.py make plan.json` 出片并看图。 |
| 城市、旅行、风光 | 无素材默认用 `generate_image` 生图，按动作拆空景、主体和遮挡物，用 `film/scene.json` 或分层合成。见 `references/assets-and-motion.md`。 |
| 设计镜头、引导视线 | 比较前后保留参照，看不清细节或空间关系再换景别或角度。见 `references/shots.md`。 |
| 连续动作、电影化转场 | 沿动作、轮廓或遮挡切镜，避免反复闪白淡黑。二维关节与跨镜衔接用 `await continuity(c)`，见 `references/continuity.md`。 |
| 物理实验、数学公式、讲解 | 优先 HTML 动画，图形、公式和读数共用计算结果，见 `references/hyperframes-render.md`。 |
| 独立关节、网格形变、已有自定义三维工程 | 见 `references/three.md`。用户要求 Blender 时按 `references/blender.md` 探测本机，不可用就跳过。 |
| 原片剪辑、字幕、合成 | 先看原片和音轨。保留同期声时在 shots 中直接写原片 file、in 和 duration，按原时间戳同步裁切，无需拆音轨或补偿起点差。常规字幕用 overlays 中的 text 图层，直接保留文字和起止时间。导出后对照 soundAfterSilence（静音结束时刻）和动作帧。按 `references/assembly.md` 写 `film/timeline.json`，分层见 `references/motion.md`。用 `"$BOX_AGENT_PYTHON" "scripts/produce.py" film --out film/movie-01`。 |
| 网页、实操演示 | 录制原页面和操作，保留原动画，见 `references/recording.md`。 |
| 明确要求相册、幻灯片或逐页图文 | 见 `references/slides.md`。动效用 `assets/slides.js`，静图按时切换。 |

二维先抽关键帧做低成本预览，剪辑看切点两侧，三维用成片拼图检查动作、镜头、遮挡和光照。电影版在正式渲染前仍要完整预览。短片直接运行。长渲染放后台，处理其他必要工作后按宿主的提示等待完成，避免频繁查询。

生图计费由宿主确认。不可用时说明并选现有素材或绘制。通常 1080p、30 帧，画幅和时长按平台与内容定。

先处理实际素材或写入工程，无需预查环境或阅读工具源码。不要安装依赖或试跑空场景。只在镜头需要时探测可选渲染器，缺失就换可用方法。沿用宿主提供的 `HYPERFRAMES_BROWSER_PATH`、`HYPERFRAMES_FFMPEG_PATH` 和 `HYPERFRAMES_FFPROBE_PATH`。

临时绘制或混音脚本属于内容制作，修改软件项目仍要遵循工程规范。长文件按 write_file 返回的 next_chunk_index 用 append_file 续写，不能复制历史占位符 `[Full tool-call argument omitted from model history]`。局部修改用 edit_file。工程和成片不用 bash 的 temporary_files。

## 三维动作

**普通新片的第一份制作文件是 plan.json。** 整体运动、固定机位、跟拍、自建外形、真实贴图和可编辑工程都用这个入口。看过素材就按下面的结构写计划，第一版只写 JSON。附件直接用 model，台面直接用 surface，默认已有影棚、反射和阴影。用 parts 搭出主体和细节。重复造型用 count 和 step，连续的旋转体用 lathe，细微纹理用贴图。能这样完成就直接出片。用用户要求的输出名，要工程时加 --archive。默认精细版 detail。

`"$BOX_AGENT_PYTHON" "scripts/three.py" make plan.json --out output/name.mp4 --archive --check-plan`

```json
{"width":1280,"height":720,"fps":24,"duration":4,
 "actors":[{"id":"part","size":1,"parts":[
   {"shape":"box","size":[1,0.35,0.6],"radius":0.06,"color":"#335c6b","metalness":0.4},
   {"shape":"sphere","size":[0.12],"at":[-0.3,0.26,0],"count":3,"step":[0.3,0,0],"color":"#efd4ab"}],
   "path":[[0,-1,0],[2,0,0,"out"]],"yaw":[[0,0],[3,90,"smooth"]]}],
 "view":[[0,26,19,0.7],[3.6,5,12,0.9,"smooth"]]}
```

- 地面由插件提供，不放进 actors。每个整体一个 actor。附件 GLB 用 `"model":"原始路径.glb"` 替换 parts。自己搭造型就组合 parts，局部位置 at，三轴角度 rotate。size 填 box 长高深、sphere 半径、cylinder 顶半径底半径高度、cone 底半径高度、torus 环半径管半径。默认都以 Y 向上，圆环平放，竖立加 `"rotate":[90,0,0]`。同心分层的整体给 actor 写 `"stack":"y"`，按自下而上的顺序写 parts，省去 at、step 和 mount，重复层写 count。其余重复细节用 count 和 step 三维间距。检查局部尺寸，避免外表面被其他实体盖住。回转外形用 lathe 和 profile，按从底到顶的 [半径,Y] 点列写轮廓。actor.size 是整体最长边。
- 部件用 `"maps":{"color":"颜色.jpg","normal":"法线.jpg","roughness":"粗糙度.jpg"}`。地面在顶层 surface 填相同贴图字段和 `"repeat":[32,32]`，纯色用 groundColor。颜色贴图想保留纹理、去掉偏色，在 surface 或 maps 加 `"saturation":0`，部分保留填 0 到 1。素材路径相对计划。box 和等径 cylinder 加较小的 radius 倒圆角。金属用 metalness、roughness，光亮涂层加 `"clearcoat":1,"clearcoatRoughness":0.12`。复用材质写在顶层 materials，部件填 material 名称。顶层 lighting 支持 ambient、exposure、background 和雾浓度 fog。sun、rim 用对象，如 `"sun":{"intensity":3,"position":[-5,6,3]}`。
- 多个主体须指明相对位置。左右分开摆放用顶层 `"layout":"row"` 或各自的 path。上下叠放时，先写支撑物，在上层 actor 加 `"on":"下层id"`。自动对齐平顶，跟随平移，lift 改为相对顶面高度。固定在 box 表面的小部件用 `"mount":{"part":0,"face":"+Z","points":[[-0.1,0],[0.1,0]]}`，part 是前面 box 的下标。face 指定 ±X、±Y、±Z，points 写相对面中心的 [向右,向上] 坐标，不再写 at 或 rotate。
- 水平转向用 yaw [秒,角度]，+Z 为正面，正面机位下 `"yaw":[[0,-90],[3,0,"smooth"]]` 表示由 +X 侧转到正面。倾斜或翻转才换用 turn [秒,X角,Y角,Z角]。绕拍只改 view，方位角差就是绕行角度。平移用 path [秒,X,Z]，抬升用 lift [秒,离地高度]。跳起用 `"lift":{"type":"jump","start":1,"end":3,"height":0.6}`，落下用 drop，回弹次数填 rebounds。转动用度，最后一帧略早于片长。直线滚动只填原模型轴向 rollAxis（x、y 或 z）和 path，末行加 `"out"` 减速，自动对齐、测半径和旋转，无需叠加 turn。自由滚动用 rollRadius。view [秒,方位角,仰角,占比] 自动跟拍，固定镜头用一行 view 加顶层 `"lockCamera":true`。若要指定某一刻居中，顶层 focusAt 填对应秒数。
- make 已预检、渲染、逐帧解码和回读工程包。一次 inspect_images 看全部成片拼图，结合命令输出的 subjectMotion 检查。以逐帧位姿核对动作，airborneStarts 和 landings 是离开支撑面和落回的首帧，lastMoveFrame 是最后变化帧。无需用压缩视频的像素波动重新判断接触或停稳。达标即交付 MP4 和所需的 -source.zip。ZIP 里的 film.json 和实际素材就是可编辑工程，解压后用同一插件 make 工程目录。无需补脚本、解包、重打包或重复验证。
- 只对明确缺陷做修订。保留可用版本，先按诊断改对应字段，比较同一帧，没改善就回到原计划。尺寸、间隙和贴图问题在计划中解决。radial gap 给出圆环与同轴圆柱的间隙及贴合半径，有意留空可保留。part gap 表示同一个物体的部件有明显空隙，核对是否悬空或重复偏移。局部细节没出现，先查部件的大小、方向和遮挡，用简单形体验证。换新 --out 再 make。交付同一次 make 的 MP4 和 -source.zip。按指定文件名交付时，先成对移开自己的旧稿，再将新版两份文件一起改名，不要只更新视频。修改已有工程时保留 actors、入口和插件代码。有缺少的字段再查 `references/actors.md`。
- 需要先判断模型朝向时用 `init shot --model "附件.glb" --draft` 看各面，再用原始附件和计划 make。要预览复杂编排用 `init shot --plan plan.json --draft`。只有现有部件、回转轮廓和外部模型都无法表达的几何细节才写造型函数，原命令加 `--design design.js`，无需先 init。函数和贴图见 `references/actors.md`。只有明确需要空工程时才用 `init shot --example motion`，保留内置编排。电影版按 `references/three.md` 完整预览、看图记录后再 render。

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

- `three.py make` 和 `three.py render` 已逐帧解码并检查规格。对照命令输出的 subjectMotion 和解码拼图确认动作，详情见 review.json。动作表工程按 projectFiles 交付，无需补写场景、查看器或重复检查脚本。额外试验放在另一目录，保留导出时的工程。
- 使用 `scripts/render.py` 首次导出时按连续动作加 `--expect-motion 起秒 止秒`，避开切点和停顿。整片静止可用 `--allow-still`。查退出状态、issues、warnings。按 verification 修复 failed，复用通过项，补查 needs_review 和缺项。motion 只测帧差。先用已有报告和相邻帧核对动作、声音与读数。自写检查报错时，分清是成片有误还是检查方法失效。若同一检查反复报错，改用原始画面、声音或时间戳交叉核实，保留已导出的版本，说明仍未核实的部分。不要放宽标准。
- 看成片拼图，核对切点、文字、读数。数据动画用同一组数值绘制图形和标签，核对合计、最大位数和片尾所需内容，检查最后一帧是否仍然可读。试听关键动作，未听要说明。只换声音用 `--reuse-video 原片.mp4`，动作时刻改变需重绘。见 `references/finish.md`。
- 交付可编辑工程时保留场景代码、时间线、素材和实际重建命令。用户指定路径时直接导出到该路径。若后来修订，再把核对过的新版交付到指定位置。直接调用插件的渲染和检查脚本，无需复制到工程里改写。独立绘制用 `"$BOX_AGENT_PYTHON" "scripts/package.py" film --scene scene.json --out source.zip`，时间线省去 --scene。其他素材见 `references/package.md`。
