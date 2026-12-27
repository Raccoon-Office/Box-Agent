# 交付工程

保留工程时给出可编辑目录和实际重建命令。仅在需要归档时创建 ZIP，先确认分发权限，排除账号配置、密钥、日志、旧稿和未授权素材。

从任务目录运行，输入均相对工程根目录 film，路径用 /，含空格加引号。--out 新建 ZIP、列清单并回读校验。仅预览清单时用 --list 替换 --out 和文件名。

独立绘制用 --scene 指定场景，自动收集其脚本、图片、字体和 audio 中的音频，忽略旧时间线。内置音效由配置重建，无需附文件。自写脚本、外部混音和分轨用 --include 补上。

```sh
"$BOX_AGENT_PYTHON" scripts/package.py film --scene scene.json --include make_audio.py mix.wav accent.wav README.md --out film-source.zip
```

剪辑默认读取 timeline.json，收集各镜头、叠层、音轨、图层图片和字体。额外时间线用 --timeline alternate.json。

```sh
"$BOX_AGENT_PYTHON" scripts/package.py film --out film-source.zip
```

普通三维新片直接用 `"$BOX_AGENT_PYTHON" scripts/three.py make plan.json --out output/name.mp4 --archive`。交付命令列出的 MP4 和已回读校验的 name-source.zip，解压后用同一插件 preview 或 render。用计划直接制作时，包内是 film.json、动作工程标记和已用素材，无需附加 JS 或再次打包。精细版动作工程有修改时，直接用 `three.py make 工程目录 --out output/revised.mp4 --archive` 重新交付，无需自行重组 ZIP。分步制作的三维片用成片 review.json 中的 projectFiles 核对工程内容。下面以只有一个附件的动作表工程为例，把 --include 后的路径替换为实际清单，路径有空格时逐个加引号。确认工程目录没有混放无关的 timeline.json。需要时另附重建命令、电影版预览记录和有权分发的辅助资料。

```sh
"$BOX_AGENT_PYTHON" scripts/package.py shot --include film.json lib/director.json lib/design.js "media/部件.glb" --out shot-source.zip
```

使用同一视频插件即可重新预览。动作表工程的入口和跟拍代码由插件提供，不能自行添加 scene.js。自定义场景则须保留加载的 scene.js。修改文件以后重新预览和导出，再用最新清单。

- 专用分轨目录可加 --audio-dir audio，收集该子目录直接包含的音频，不递归。仅用于确认过的本片分轨目录。检查清单中的混音与各分轨，必需文件可用 --include 逐个点名，缺少即报错。
- 自制视频镜头写明来源，如 `{"duration":2,"file":"clips/a.mp4","sourceScene":"scenes/open.json"}`。同名场景统一用 --scene-dir scenes。动态加载的脚本、模型、纹理、遮罩、运动计划和额外素材用 --include 明确列出。不要传目录、隐藏文件、链接或工程外路径。
- 将 ZIP 解压至新建的 film 目录，在上一级运行重建命令，注明工具和需另取的文件。只运行可信代码。回读证明包内文件完整。承诺重建时再用副本从对应源文件生成，核对切点、字幕、画面和声音。可换乐版需保留原画面与音效。
