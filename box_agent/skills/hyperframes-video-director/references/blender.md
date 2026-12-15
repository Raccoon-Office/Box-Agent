# 可选的 Blender 离线渲染

已有可信的 .blend 动画，或确实需要本机 Blender 的材质、模拟或离线渲染时才考虑。普通分层、HTML 和 Three.js 直接制作，不探测。用户说“电影级”本身不要求 Blender。

## 先验证本机

在任务目录用宿主 Python 调用技能内的脚本，PowerShell 用 `& "$env:BOX_AGENT_PYTHON"`。

```sh
"$BOX_AGENT_PYTHON" scripts/blender_render.py probe
```

- 仅当 available 为 true 才选用。脚本检查安装目录和 PATH，并尝试启动后台读取默认场景的渲染设置。成功不代表具体场景、显卡或插件能用。
- 找不到、启动异常或超时就跳过，不下载、不安装、不循环尝试。优先复用现成镜头、[兼容模型](materials.md)或[二维绘制](draw.md)。若用户明确要求 .blend 或唯一素材依赖它，说明限制，继续可独立完成的部分。不声称已渲染。
- 新作可用本次自编并检查过的 bpy 建模脚本生成本地 .blend，保留源文件。只处理可信工程，渲染会关闭文件内脚本自动执行。不要开启不明脚本、插件或联网取材。

## 先试实际片段

场景和依赖放入 film，路径相对工程。确认摄像机、偶数分辨率、帧率和模拟缓存。用最关键的一小段验证光照、动作、材质和丢失的贴图，通过后再制作其余部分。示例为 24 帧的一秒镜头。

```sh
"$BOX_AGENT_PYTHON" scripts/blender_render.py render film --blend media/scene.blend --start 1 --end 24 --fps 24 --out shots/take.mp4
```

首尾帧都计入，--fps 是编码帧率，与场景实际帧率一致。输出为无声 H.264，不能保留透明度。按 [剪辑](assembly.md) 把 `{"file":"shots/take.mp4","duration":1}` 放入 shots，统一配音、混音并检查成片。工程包用 --include 带上有权交付的 .blend、贴图和重建脚本。

若渲染失败，保留具体错误，区分缺素材、显存不足与软件缺失。能在原规格下修复就只重做受影响的镜头，否则换可行路线并说明。
