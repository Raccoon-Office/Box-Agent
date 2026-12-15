---
name: hyperframes-video-director
description: 直接制作或剪辑视频、动画和短片，按内容选材，检查实际成片。不使用生视频模型。
---

# 视频制作

按用户的素材、风格、声音和规格制作。**禁止生视频模型**，包括图生视频、生成式补帧和委托调用。可生成独立静图做背景、纹理、分层素材或幻灯片的每页主图，不连续生图拼帧。保留原件和必要标识，区分实录与模拟。新任务不查旧工程、会话或外部验收脚本。

## 选一条路线

| 内容 | 做法 |
| --- | --- |
| 只给主题的介绍、节日、宣传类短提示词，没有素材和具体动作 | 图片幻灯片：每页生成一张主图，套用模板写 `film/scene.json`，见下方图片幻灯片 |
| 动画、示意、自绘连续动作 | 写 `film/scene.json` 和绘制代码，见下方独立绘制，画面和声音共用一份配置 |
| 已有原片、录屏、图片，或只需字幕、图表和分层动效 | 先看原件和音轨，写 `film/timeline.json`，见 `references/assembly.md` |
| **现有网页或 HTML 转视频** | 按 `references/recording.md` 录制原页面，不重做画面 |
| 用户指定三维，或视角、遮挡和机构运动必须空间建模 | `references/three.md` |

拿不准时选前三种，不为增加技法换路线。画幅按观看场景选，未指定通常为 1080p、30 帧。未指定时长做 15 秒左右，不为讲全而拉长。主体和环境要有真实变化，不做入场后停住的静止轮播。实录保留操作和结果。

用宿主环境，不预查源码、安装依赖或预跑空场景。按 write_file 回执用 append_file 续写长文件，局部用 edit_file。多段内容每段写成独立函数，不写一长串 if/else。工程文件和成片是交付物，不写进 bash 的 temporary_files。先修原因再重试。

## 图片幻灯片

默认 15 秒、4 至 5 页。先定一条主题线串起各页，例如时间顺序、一个贯穿全片的意象或同一人物的视角。首页点题，尾页收束，标题和 kicker 顺着这条线推进。

1. 有 generate_image 时，每页并行生成一张 16:9 主图，存到 `film/media/p1.png` 等。各页提示词共用同一段画风、色调和光线描述，写进贯穿意象，留出左下或右下的干净区域放字，图中不要文字。没有生图工具时，用 colors 和 glyph 做纯色页。
2. 把 `assets/slides.js` 原样复制为 `film/film.js`，不改模板，内容都写在 scene.json 的 options 里。模板负责图片缓推缓移、文字分层入场、页间转场、粒子和底部主题线。
3. 每页开始时刻写成 event，转场处配 sweep，尾页可配 bell。有配乐文件放进 audio。没有时可在 0 秒加一个长 pad 铺底。

```json
{"width":1920,"height":1080,"fps":30,"duration":15,"script":"film.js",
 "images":{"p1":"media/p1.png","p2":"media/p2.png","p3":"media/p3.png","p4":"media/p4.png"},
 "events":[{"id":"bed","time":0,"sound":"pad","hz":220,"db":-22,"duration":15},
   {"id":"s2","time":3.6,"sound":"sweep","db":-14},{"id":"s3","time":7.2,"sound":"sweep","db":-14},
   {"id":"s4","time":10.8,"sound":"sweep","db":-14}],
 "options":{"particles":"sparks","slides":[
   {"image":"p1","kicker":"清晨","title":"一座城醒来","subtitle":"第一缕光落在老街","mark":"清晨"},
   {"image":"p2","event":"s2","transition":"wipe","kicker":"午后","title":"巷口的茶","mark":"午后","focus":[0.3,0.4]},
   {"image":"p3","event":"s3","transition":"zoom","kicker":"傍晚","title":"灯一盏盏亮起","mark":"傍晚","align":"right"},
   {"image":"p4","event":"s4","transition":"push","title":"明天见","subtitle":"愿你常回来","align":"center","mark":"夜"}]}}
```

- 每页可写 image、event、kicker、title、subtitle、mark（主题线上的节点名）、align（left、center、right）、focus（缓移目标，0 至 1）、zoom（起止倍率）、transition（fade、wipe、zoom、push）、colors 和 glyph。第一页不写 event，从 0 开始。
- 全片可设 fade（转场秒数，默认 0.8）、transition、color（点缀色）、ink（文字色）、shade（#rrggbb 底色）、particles（sparks、snow、petals、none）和 thread（是否显示主题线）。
- 预览选每页中段和每次转场中点。看图有无乱码字、畸形人物和手、风格是否一致、文字是否压在杂乱处。图不好就重生那一页，不改模板。

## 独立绘制

写 `film/scene.json`。动作和音效共用 events 里的同一个时刻。

```json
{"width":1920,"height":1080,"fps":30,"duration":6,"script":"film.js","images":{},
 "events":[{"id":"cut","time":2},{"id":"land","time":3.5,"sound":"hit","hz":78,"db":-8}],
 "audio":[{"file":"media/music.wav","db":-16,"fade":0.5}]}
```

- 内置音效 sound 可用 bell、tick、hit、sweep、pad，另可设 hz、db、pan、duration。没有 sound 的事件只标记时刻。
- audio 放现成的音乐、旁白和音效文件，路径相对 film。time 是进入时刻，offset 跳过源文件开头，fade 为首尾淡化秒数。没有就省略。导出时自动混音，不必另写混音脚本。

`film/film.js` 写函数表达式。固定随机种子，相关物体共用坐标、机位和接触边界。按绝对时间完整重画，不依赖前一帧、播放循环或 import/export。

```js
async ({canvas,images,width,height,fps,duration,options,event}) => {
  const ctx = canvas.getContext("2d"), land = event("land")
  return (t, frame) => {
    // t = frame / fps
  }
}
```

从任务目录调用可信脚本，PowerShell 用 `& "$env:BOX_AGENT_PYTHON"`。一次预览 1 至 12 个帧号，从 0 起算，选开头、关键变化前后和结尾。--scene 和 --out 相对工程，预览图在工程内的新目录，命令会打印拼图的完整路径。路径里不要写 `..`。

```sh
"$BOX_AGENT_PYTHON" "scripts/draw.py" film --scene scene.json --frames 0 59 60 96 105 114 179 --out checks/v1
```

用 inspect_images 看新目录里的 review-01.jpg，需要看清细节时同批加上该帧原图。把能一起判断的问题一起修，只复看受影响的时刻。

- 主体是否真在动？支撑、接触、透视和遮挡是否可信？动作后环境和光影有无变化？
- 文字、数据、操作与原件是否一致？重点能否看清、读完？

## 导出与交付

一条命令完成绘制、混音、导出和检查。--video 和 --contact 相对运行目录，使用新输出名。结果 JSON 的 contact 和末尾的“成片”“拼图”两行都是完整路径，直接用它们，不用再搜索。

```sh
"$BOX_AGENT_PYTHON" "scripts/render.py" film --scene scene.json --video final.mp4 --contact review.png
```

- **看一次实际成片**。issues 为空后，用 inspect_images 看导出拼图，其中已包含各音效时刻及相邻帧，确认声音响起时画面正好发生动作。
- 没有具体缺陷就交付。不重复探测、抄报告、换参数再查一遍，也不为可选润色重导。
- 只改声音时加 `--reuse-video 原片.mp4`，另存新片，画面不重画。事件时刻变了要重新绘制。已有完整混音用 `--mix 文件`，要求无声用 `--silent`。
- 没有试听就说明听感未核实，不把测量说成试听。
- 交付成片。用户要工程时附源码、素材和重建命令。需要 ZIP 用 `"$BOX_AGENT_PYTHON" "scripts/package.py" film --scene scene.json --out source.zip`，自动收集配置引用的文件，其他见 `references/package.md`。

## 遇到具体问题再查

- 时间线合成与检查 `"$BOX_AGENT_PYTHON" "scripts/produce.py" film --out film/movie-01`。
- 绘图接口、多镜头和续做见 `references/draw.md`，分层图层见 `references/motion.md`，旁白和字幕见 `references/recording.md`。
- 导出报错、音画错位、指定检查时刻见 `references/finish.md`。
- 自建 HTML 合成仅在用户指定时使用，见 `references/hyperframes-render.md`。
- 同目录下，取材见 assets-and-motion.md，分镜见 shots.md、continuity.md。只有接触、轨迹或遮挡存疑时才看 motion-check.md。
