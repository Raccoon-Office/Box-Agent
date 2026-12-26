
# Three.js 三维视频

已有工程先看 film.json 并在副本上修改。新作按需求选画质，先试最能判断效果的机位。

工程入口是 `scene.js`。拆分场景时把自定义脚本放到 `lib/`，例如在入口中用 `import { pose } from './lib/motion.js'`。模型和贴图放到 `media/`。预览和成片都用下面的命令加载同一套文件，无需自写浏览器或资源加载脚本。

## 选定画质和主镜头

修改工程时沿用已有档位。新作按以下要求选择，默认精细版。

| 档位 | 何时选用 | 制作要求 |
| --- | --- | --- |
| 精细版 `detail` | 常规制作、清楚展示运动或结构 | 核实主体的外形、关节、接触和材质。用主镜头对照参考，修过可见问题再导出。 |
| 电影版 `cinema` | 用户要求电影级、广告大片、精密特写或最高画质 | 每个关键机位分别检查。近景做出真实厚度、倒角、接缝与表面微结构，远景保留视差和空间层次。先比造型和光，再比动作和声音，修订后复查同帧。 |

硬切写入 cuts，动作与声音共用 events。三维工程的 audio 文件名相对 media/，例如素材 `media/click.wav` 在 film.json 里写 `"file":"click.wav"`。按需选起点。

| 起点 | 用法 |
| --- | --- |
| `--example race` | 斯帕雨战双车、连续降挡和镜头雨滴。按 [赛车说明](race.md) 改车型细节、涂装、天气、追击线路和声音。 |
| `--example product` | 摄影棚转台。默认旁轴相机，可换本地 GLB 或机身贴图，见 [模型和材质](materials.md)。 |
| `--example starter`、`--example orrery` | 分别演示摆球接触和天文仪传动。其他题材在新工程里替换场景和配置，按 [场景接口](scene.md) 实现，勿把无关示例当作成片。 |

## 从参考到实体

1. 新工程用 init。模拟实拍默认用真实材质贴图，用户指定其他风格时按其要求制作。优先复用匹配的授权纹理，缺少时用 generate_image 生成可平铺、无投影的表面纹理，按实际尺度应用到模型并核对光照与接缝，见 [模型和材质](materials.md)。电影版在建模前读 [素材与记录要求](art.md)，填 references 和 sceneAssets。生图受限时记录 imageFallback 并说明限制。
2. 把模型和贴图接到实体，独立运动的部件分开建模。按 [场景接口](scene.md) 用 watch 标记焦点，watchJoint 核对连接，check(t) 检查能计算的关系或读数。造型和运动见 [运动和摄影](direction.md)。
3. preview 后读 review.json，按 [验收与修正](review.md) 检查全部对照图、拼图及警告对应大图，可同批查看。电影版须按 visual.json 的 images 看全并逐项填写记录，render 时用 --review 指向本次预览。工程改变后换目录重新预览，不降档或删掉检查点。
4. render 在编码前自动预检已登记的逐帧状态。repair 时按 [报告](review.md) 修复，inspect-images 表示待看图。导出后看解码图，确认遮挡、动作、读数、末帧和音画同步。不能看图或试听时如实说明。

## 移动主体的接触和取景

先让主镜头跟住主体，再加特写。用同一条时间轴算位置、转角、机位和检查点。已知起落时刻的简单运动优先分段求解。例如无阻力、同高度起落时，在 `[a,b]` 内离地高度为 `g*(t-a)*(b-t)/2`，其中 `g` 为重力加速度的大小，慢放时统一换算到物理时间。无滑动滚动的转角等于行程除以半径。

导入的 GLB 可能自带位置偏移。若刚体要绕外形中心旋转，在 `create` 中先用外层组居中，保留原有节点变换。带关节的部件按实际转轴处理。

```js
const {THREE:T, studio, scene} = ctx;
const {root} = await studio.model('主体.glb');
const body = new T.Group(), offset = new T.Group();
offset.add(root);
offset.position.sub(new T.Box3().setFromObject(root, true).getCenter(new T.Vector3()));
body.add(offset);
scene.add(body);
```

旋转后最低点可能改变。下例适用于水平地面和未变换的场景。在 `seek` 中先设置本帧的 `body` 位置、旋转和缩放，再按实际顶点调整。贴地时 `gap` 为零，腾空时保留离地高度。

```js
body.updateWorldMatrix(true, true);
const bottom = new T.Box3().setFromObject(body, true).min.y;
body.position.y += floorY + gap - bottom;
```

在 `check` 中复测网格最低点，区分离地与贴地时段。若报告出画，先用 `camera.lookAt(body.position)` 确认镜头跟住这个组，再调整构图和距离，保留原有可见性检查。切镜也要更新 `cuts`。见 [运动和摄影](direction.md)。

## 执行命令

以下以电影版赛车为例，精细版把 cinema 换成 detail，去掉 --review 和它的目录参数。逐步执行，中间完成上述制作与检查。脚本路径以加载后的技能根目录为准。路径都相对于同一任务目录，已在工程目录时把工程名换成 "."。已有输出用新编号。仅修改项目副本。

只想先看机位时，可把下面的预览参数换成 `preview "shot" --draft --out "shot/draft-01"`。它按原画质抽取最多 12 帧，优先检查标记的动作。电影版定稿前仍要去掉 `--draft` 做完整预览并填写 `visual.json`。加载失败先读输出目录里的 `error.txt`，修正工程后换新目录重试。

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
- 脚本自选 Chromium，无需启动服务器或安装全局依赖。用文件工具分段改文件，避免把长补丁塞入 shell。临时文件只用宿主提供的 BOX_AGENT_SCRATCH_DIR 或任务工作目录，勿猜主目录路径。保留退出状态。
- 长渲染优先用 `bash(run_in_background=true)` 启动，保留 bash_id。先做能独立推进的工作，再用 `bash_output` 查看进度。仍需等待且支持 `wait_seconds` 时，单独调用 `bash_output` 等新输出或结束，不用固定 sleep，不并发重复渲染。
- 交付 video.mp4。需要换乐时附 effects.mp4 或 silent.mp4。用户要复用时给含本地素材的工程和从同一目录执行的命令。说明使用的画质、真实素材来源、参考对照后做的关键修改及尚存限制。
