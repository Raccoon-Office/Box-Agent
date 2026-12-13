
# Three.js 三维视频

用户要视频就交付可播放的成片。只问方法或代码时按问题回答。优先遵循指定时长、画幅、动作、素材和声音。新作未指定规格时用 1920×1080、30 帧，按动作安排约 5–10 秒。已有工程先读 film.json，保留原片和已有改动。

## 电影版先做什么

1. 选定 cinema 后先 init，在写场景前读 [电影版必读](art.md)。新创作没有匹配的参考图时，先调用 generate_image 做主镜头概念图，再单独生成可贴到实体上的纹理或贴花。已有适用的授权模型、纹理或用户原图可直接复用。不能因省时、已有示例或熟悉程序建模就跳过。实际受限才记录 imageFallback，向用户说明原因。
2. 按参考图确定主体轮廓、机位、主光和最需要表现的材质。填 references 与 sceneAssets，接入素材后再 preview。先做代表镜头，确认构图与材质后复用到其他章节。多章共用同一时间轴，局部监测只在本章生效。先读接口说明，遇到具体错误再查对应实现，避免通读渲染器与依赖。
3. 用 inspect_images 逐张查看预览目录 visual.json 列出的图片，逐项填写观察结果。修订后重新预览、重新看图。导出要传 --review 指向这次预览目录。不得为通过检查改用精细版、删除检测点或虚报素材来源。

## 选定画质和主镜头

只有两档。没有指定时新作用精细版，修改工程时沿用已有档位。选定后直接做，无需让用户选菜单。

| 档位 | 何时选用 | 制作要求 |
| --- | --- | --- |
| 精细版 `detail` | 常规制作、清楚展示运动或结构 | 核实主体的外形、关节、接触和材质。用主镜头对照参考，修过可见问题再导出。 |
| 电影版 `cinema` | 用户要求电影级、广告大片、精密特写或最高画质 | 每个关键机位分别检查。近景做出真实厚度、倒角、接缝与表面微结构，远景保留视差和空间层次。先比造型和光，再比动作和声音，修订后复查同帧。 |

先选一个最能检验需求的时刻，写清主体在做什么，哪些部位必须看清，镜头和声音如何配合。多镜头时把硬切写进 cuts，动作和声音共用 events。只读当前题材需要的文件。

| 起点 | 用法 |
| --- | --- |
| `--example race` | 斯帕雨战双车、连续降挡和镜头雨滴。按 [赛车说明](race.md) 改车型细节、涂装、天气、追击线路和声音。 |
| `--example product` | 摄影棚转台。默认旁轴相机，可换本地 GLB 或机身贴图，见 [模型和材质](materials.md)。 |
| `--example starter`、`--example orrery` | 分别演示摆球接触和天文仪传动。其他题材在新工程里替换场景和配置，按 [场景接口](scene.md) 实现，勿把无关示例当作成片。 |

## 从参考到实体

1. 先 init 建好工程目录。已有工程跳过 init。用 [参考图与生图流程](art.md) 确定需要的概念图、模型和材质。优先用用户资料。新创作缺少视觉参考且能生图时，先用 generate_image 生成主镜头概念图，再按缺口单独制作贴图。用户禁止生图、要求离线或工具不可用时按该流程处理。
2. 把目标图和时刻写到 film.json 的 references。模型、颜色图、法线和贴花按 [模型和材质](materials.md) 接到具体实体。形状错误改几何，运动错误改关节、轨迹或机位。让主体、可动部件和环境在三维空间中独立运动，不用整张静帧的推拉、扭曲代替动作。具体方法见 [运动和摄影](direction.md)。
3. 运行 preview，读 review.json，用 inspect_images 或可用的看图工具打开全部 compare-*.jpg、review-*.jpg 和警告对应大图。对照图左侧是目标，右侧是实际渲染。按 [验收与修正](review.md) 修正，换新目录重跑。只有通过视觉检查才进入 render。
4. 从导出目录复看同一时刻的对照图和拼图，确认成片的动作、遮挡、读数、末帧以及音画同步。repair 表示阻断，inspect-images 表示等待看图。无法看图或试听时如实说明。不要把生成过、加载过、看得见混为一谈。

## 执行命令

以下以电影版赛车为例，精细版把 cinema 换成 detail，去掉 --review 和它的目录参数。逐步执行，中间完成上述制作与检查。脚本路径以加载后的技能根目录为准。路径都相对于同一任务目录，已在工程目录时把工程名换成 "."。已有输出用新编号。仅修改项目副本。

macOS

```sh
"$BOX_AGENT_PYTHON" scripts/three.py init "shot" --example race --quality cinema
"$BOX_AGENT_PYTHON" scripts/three.py preview "shot" --out "shot/look-01"
"$BOX_AGENT_PYTHON" scripts/three.py render "shot" --review "shot/look-01" --out "shot/movie-01"
```

Windows PowerShell

```powershell
& "$env:BOX_AGENT_PYTHON" scripts/three.py init "shot" --example race --quality cinema
& "$env:BOX_AGENT_PYTHON" scripts/three.py preview "shot" --out "shot/look-01"
& "$env:BOX_AGENT_PYTHON" scripts/three.py render "shot" --review "shot/look-01" --out "shot/movie-01"
```

- init 把档位写入 film.json。preview 和 render 直接继承。临时传 --quality 只影响这一条命令，保持预览和导出一致。用户未要求时不擅自降档。抽帧预览没有音轨，也不作为成片交付。
- 赛车自带引擎、换挡、风雨声。用户要原创配乐时给赛车 render 追加 `--music`。使用已有音乐时将文件放入工程 media/，追加 `--music-file "配乐.wav"`。都会保留无配乐副本。注明音源，勿把合成音乐当作电影原声。
- 脚本自选 Chromium，无需启动服务器或安装全局依赖。用文件工具分段改文件，避免把长补丁塞入 shell。临时文件只用宿主提供的 BOX_AGENT_SCRATCH_DIR 或任务工作目录，勿猜主目录路径。保留退出状态。有进度就等待，不并发重复渲染。
- 交付 video.mp4。需要换乐时附 effects.mp4 或 silent.mp4。用户要复用时给含本地素材的工程和从同一目录执行的命令。说明使用的画质、真实素材来源、参考对照后做的关键修改及尚存限制。
