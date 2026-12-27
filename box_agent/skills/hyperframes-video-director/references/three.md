
# Three.js 三维视频

精细版整体运动直接按 [动作表](actors.md) 制作。已有工程才需要先读 film.json，在副本上修改。

普通新片用 `three.py make plan.json --out output/name.mp4 --archive`，在素材旁写计划，自动复制模型和贴图，预检后输出成片、拼图和工程包。一次看图核对动作与质感。已有精细版动作工程用 `three.py make 工程目录 --out output/revised.mp4 --archive`。这两种情况都可以直接交付，无需下方分步命令。 造型函数已经单独写好时用 `make plan.json --design design.js --out output/name.mp4 --archive`。附加贴图在计划的 materials 中声明。

## 先选运动方式

能用关键姿态描述的整体运动用 [动作表](actors.md)。模型用 model，自建实体用 parts，一份计划可混用。水平转向用 yaw，移动机位用 view。面上细节用 mount，独立物体上下叠放用 on。只在需要判断朝向时用 `init shot --model "附件.glb" --draft`，复杂编排可用 `init shot --plan plan.json --draft`。可以组合平移、转向、自动起落和回弹、固定轮轴 rollAxis 或指定半径 rollRadius 的滚动和跟拍。插件在内部调用 `direct(ctx,build)`，工程中无需写 scene.js。

新动作工程由 lib/director.json 标记，始终用内置运动和镜头。保持该文件和 actors，形体问题只改造型，取景问题只改 view。旧工程按原入口继续使用。独立关节、网格形变或自定义模拟超出动作表能力时，才单独按 [场景接口](scene.md) 建工程。

## 选定画质和主镜头

修改工程时沿用已有档位。普通写实短片用精细版 detail。只有用户明确要求电影级或最高档才切换到电影版。真实贴图、可编辑工程、看图验收都在精细版直接完成。

| 档位 | 何时选用 | 制作要求 |
| --- | --- | --- |
| 精细版 `detail` | 常规制作、清楚展示运动或结构 | 核实主体的外形、关节、接触和材质。用主镜头对照参考，修过可见问题再导出。 |
| 电影版 `cinema` | 用户要求电影级、广告大片、精密特写或最高画质 | 每个关键机位分别检查。近景做出真实厚度、倒角、接缝与表面微结构，远景保留视差和空间层次。先比造型和光，再比动作和声音，修订后复查同帧。 |

硬切写入 cuts，动作与声音共用 events。三维工程的 audio 文件名相对 media/，例如素材 `media/click.wav` 在 film.json 里写 `"file":"click.wav"`。按需选起点。

## 电影版与专用场景的分步制作

以下示例用于对应的专用镜头。普通实体和 GLB 继续使用上面的 make。

| 起点 | 用法 |
| --- | --- |
| `--example race` | 斯帕雨战双车、连续降挡和镜头雨滴。按 [赛车说明](race.md) 改车型细节、涂装、天气、追击线路和声音。 |
| `--example product` | 摄影棚转台。默认旁轴相机，可换本地 GLB 或机身贴图，见 [模型和材质](materials.md)。 |
| `--example starter`、`--example orrery` | 分别演示摆球接触和天文仪传动。仅自定义模拟按 [场景接口](scene.md) 从独立示例工程开始，勿把无关示例当作成片。 |

### 从参考到实体

1. 电影版和专用示例从 init 开始。模拟实拍默认用真实材质贴图，用户指定其他风格时按其要求制作。优先复用匹配的授权纹理，缺少时用 generate_image 生成可平铺、无投影的表面纹理，按实际尺度应用到模型并核对光照与接缝，见 [模型和材质](materials.md)。电影版在建模前读 [素材与记录要求](art.md)，填 references 和 sceneAssets。生图受限时记录 imageFallback 并说明限制。
2. 把模型和贴图接到实体。动作表工程自动登记和检查每个主体，修改 film.json 即可。只有自定义场景才按 [场景接口](scene.md) 用 watch 标记焦点，watchJoint 核对连接，check(t) 检查能计算的关系或读数。造型和运动见 [运动和摄影](direction.md)。
3. preview 后读 review.json，按 [验收与修正](review.md) 检查全部对照图、拼图及警告对应大图，可同批查看。电影版须按 visual.json 的 images 看全并逐项填写记录，render 时用 --review 指向本次预览。工程改变后换目录重新预览，不降档或删掉检查点。
4. render 在编码前自动预检已登记的逐帧状态。repair 时按 [报告](review.md) 修复，inspect-images 表示待看图。导出后看解码图，确认遮挡、动作、读数、末帧和音画同步。不能看图或试听时如实说明。

### 分步命令

下列命令展示需要单独预览或自写造型的流程。电影版在 init 加 `--quality cinema`，看图并填写 visual.json 后在 render 加 `--review "shot/look-01"`。逐步执行，中间完成上述制作与检查。脚本路径以加载后的技能根目录为准。路径都相对于同一任务目录，已在工程目录时把工程名换成 "."。已有输出用新编号。仅修改项目副本。

只想先看机位时，可把下面的预览参数换成 `preview "shot" --draft --out "shot/draft-01"`。它按原画质抽取最多 12 帧，优先检查标记的动作。电影版定稿前仍要去掉 `--draft` 做完整预览并填写 `visual.json`。加载失败先读输出目录里的 `error.txt`，修正工程后换新目录重试。

macOS

```sh
"$BOX_AGENT_PYTHON" scripts/three.py init "shot" --example motion
"$BOX_AGENT_PYTHON" scripts/three.py preview "shot" --out "shot/look-01"
"$BOX_AGENT_PYTHON" scripts/three.py render "shot" --out "shot/movie-01"
```

Windows PowerShell

```powershell
& "$env:BOX_AGENT_PYTHON" scripts/three.py init "shot" --example motion
& "$env:BOX_AGENT_PYTHON" scripts/three.py preview "shot" --out "shot/look-01"
& "$env:BOX_AGENT_PYTHON" scripts/three.py render "shot" --out "shot/movie-01"
```

- init 把档位写入 film.json。preview 和 render 直接继承。临时传 --quality 只影响这一条命令，保持预览和导出一致。用户未要求时不擅自降档。抽帧预览没有音轨，也不作为成片交付。
- 赛车自带引擎、换挡、风雨声。用户要原创配乐时给赛车 render 追加 `--music`。使用已有音乐时将文件放入工程 media/，追加 `--music-file "配乐.wav"`。都会保留无配乐副本。注明音源，勿把合成音乐当作电影原声。
- 脚本自选 Chromium，无需启动服务器或安装全局依赖。用文件工具分段改文件，避免把长补丁塞入 shell。临时文件只用宿主提供的 BOX_AGENT_SCRATCH_DIR 或任务工作目录，勿猜主目录路径。保留退出状态。
- 长渲染优先用 `bash(run_in_background=true)` 启动，保留 bash_id。先做能独立推进的工作，再用 `bash_output` 查看进度。仍需等待且支持 `wait_seconds` 时，单独调用 `bash_output` 等新输出或结束，不用固定 sleep，不并发重复渲染。
- 交付 video.mp4。需要换乐时附 effects.mp4 或 silent.mp4。用户要复用时给含本地素材的工程和从同一目录执行的命令。说明使用的画质、真实素材来源、参考对照后做的关键修改及尚存限制。
