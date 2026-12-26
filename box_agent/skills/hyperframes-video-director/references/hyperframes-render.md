# HyperFrames 工程与渲染

做原理讲解时，让几何图形、公式和读数从同一个时间或参数求值。用 HTML 排版文字，SVG 或 Canvas 绘制变化。将动画注册到下方时间轴，在起点、转折点和终点核对数值、单位、方向和图形对应关系。需要可交互页面时一并保留 HTML 工程。

有慢放或回放时，分开影片时间和实验时间。每次从同一起点算 `t = Math.min(实验时长, Math.max(0, (影片时间 - 本段起点) * 倍速))`，用同一个 t 算位置、参照线和读数。用实际尺寸和单位反推结束条件，核对原速和慢放结束时的状态一致。对比多个对象时检查运动中和终点是否意外重叠，确保需要比较的对象都能看清。抽查起点、关键事件前后和停留末帧，确认主体没有越界、被文字挡住或停错位置。

动态片段按[镜头衔接](continuity.md)设计。检查主时间轴实际改变了哪些对象。若只在缩放整张底图、显隐标题和播放装饰层，先补主体动作与环境响应。把衔接两侧的状态绑定同一时间。需要时用 --review-at 秒数抽查切点。

## 先选运行环境

使用小浣熊托管的 HyperFrames 时，沿用宿主的模板、Node.js、浏览器和 FFmpeg。已有工程仍要核对本轮视觉与素材要求。新建时用 `cp -R "$HYPERFRAMES_TEMPLATE_DIR"/. <project-dir>/` 把模板复制到新工程目录。该变量已经指向模板根目录。只保留一个合成入口，时间轴与合成 ID 一致，`window.hyperframesReady` 等待资源加载和解码完成。

在项目目录内使用宿主包装器。把 scripts/render.py 换成导演技能下的实际路径。根据当前镜头选帧率和新输出路径。

```sh
"$BOX_AGENT_NODE" "$HYPERFRAMES_RUNNER_PATH" inspect .
"$BOX_AGENT_PYTHON" scripts/render.py . --source ./index.html --video ./film.mp4 --fps 30 --contact ./frames.png --render-log ./render.log
```

`--source` 指向交付时要打开的 HTML。若从工程中单独复制了页面，检查副本，并按其实际目录保留样式、字体、图片与脚本。可传入 `--size 宽 高 --duration 秒 --codec 编码`，要求无声时加 `--silent`。插件已在导演目录中配好检查器。仅外部安装需要指定另一份兼容脚本时才传 `--checker`。渲染前将注册表初始化和时间轴赋值分成两句，键名与合成 ID 一致，见下方示例。

检查与渲染命令传工程目录。托管脚本优先使用 `HYPERFRAMES_RUNNER_PATH`，缺失时使用宿主提供的 `HYPERFRAMES_CLI_PATH`。严格渲染时，标准错误中的 StaticGuard 合约错误也要处理，修好后再导出。不要用 `npx --yes` 安装依赖或用 `rm -rf` 清理帧目录。详细渲染输出保存在新建的 .log 文件，报错时先看返回的错误末段，缺信息时查日志。使用独立 CLI 时保留完整输出，手动检查报错。

这条命令已覆盖严格渲染、页面离线加载、视频规格和抽帧。看返回结果和拼图，补看关键时刻即可。若成片未变，只修复了检查环境或移动了交付文件，用新拼图路径直接复验，省去重复渲染。

```sh
"$BOX_AGENT_PYTHON" scripts/render.py . --source ./index.html --video ./film.mp4 --fps 30 --contact ./frames-rechecked.png --check-only
```

固定机位、确有一块始终不动且光色不变的区域时，加 `--steady-region X Y W H`，使用成片像素。脚本逐帧检查该区域平均 RGB 的相邻变化，超过 3 级时报告峰值帧（从 0 开始）。先查看该帧和前一帧，排除主体经过、转场、光照和压缩噪声。发现非预期闪色时，统一渲染环境，必要时用同一进程导出无损帧后编码，复查相同区域。只有确认开头不稳定才留预卷，编码时去除，确保交付时长和音画同步。没有稳定参照时不要给运动镜头强加固定区域。

新建含文字的工程时，先用 BOX_AGENT_PROJECT_FONTS 和托管 Python 生成字体 CSS。提供实际字幕与标题文字供裁剪，载入生成的 CSS 后给文字容器加 project-font class，严格检查可以按字体族名找到本地声明。只交 MP4 的临时工程可使用 --css --render-only；交可编辑工程时使用 --css，让可分发字体跟工程走。

在工程目录把可见文字写入 text.txt，字体 CSS 由标准输出写入文件。

```sh
"$BOX_AGENT_PYTHON" "$BOX_AGENT_PROJECT_FONTS" --project . --css --text-file text.txt > fonts.css
```

按包装器返回的 `final_output` 找实际成片。托管工具不可用时，按宿主规则处理具体故障。独立环境已有可用 HyperFrames 时，沿用工程固定的版本和浏览器，使用该版本支持的项目检查和严格渲染命令。交给用户的工程记录可用的工具版本，字体、图片、脚本、音频用项目相对路径，第三方素材按许可分发。

## 一个可以定位到任意帧的入口

下例为 2 秒横屏片段。把时长、画幅、图层替换为任务所需，保持根合成、媒体加载和时间轴约定。示例用模板里的 GSAP 和当前任务的 `assets/subject.png`。

```html
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>HyperFrames 片段</title>
  <script src="./vendor/gsap.min.js"></script>
  <style>
    body { margin: 0; }
    #main { position: relative; width: 1280px; height: 720px; overflow: hidden; background: #17232e; }
    #subject {
      position: absolute; left: 50%; top: 50%; translate: -50% -50%;
      max-width: 60%; max-height: 90%;
    }
  </style>
</head>
<body>
  <main id="main" data-composition-id="main" data-start="0"
    data-width="1280" data-height="720" data-duration="2" data-fps="30">
    <img id="subject" class="clip" src="./assets/subject.png" alt=""
      data-start="0" data-duration="2" data-track-index="0">
  </main>
  <script>
    const timeline = gsap.timeline({ paused: true });
    timeline.fromTo("#subject", { x: -48, opacity: 0 }, {
      x: 0, opacity: 1, duration: 0.6, ease: "power2.out", immediateRender: false
    }, 0);
    timeline.to({}, { duration: 2 }, 0);
    window.__timelines = window.__timelines || {};
    window.__timelines.main = timeline;
    window.hyperframesReady = Promise.all([
      document.fonts.ready,
      ...Array.from(document.images, image => image.decode())
    ]);
    window.seekHyperframes = async time => { timeline.pause().totalTime(time, false); };
  </script>
</body>
</html>
```

自绘画面不能只在 `seekHyperframes` 中绘制。导出器驱动注册时间轴，给时钟补间加同步 `onUpdate`，如 `timeline.to(clock, {t: duration, duration, ease: "none", onUpdate: () => drawFrame(clock.t)}, 0)`。资源就绪时显式画首帧。预览用 `timeline.pause().totalTime(time, false)`，让回调同样生效。对需要逐帧异步等待的画面，用 [独立绘制](draw.md)。交付时按动作区间给 render.py 传 `--expect-motion 起秒 止秒`，按事件传 `--review-at 秒`，有声加 `--require-audio`。混音独立完成时用 `--mix 完整混音.wav`，仅替换音轨再加 `--reuse-video 已有.mp4`，指定新输出。

同一个时间点应始终得到同一帧。使用暂停的时间轴和绝对时序，程序化姿态按时间求值。图片、字体、视频等素材按实际路径载入并等它们就绪。图片在 CSS、SVG 或 Canvas 里引用时也要纳入加载检查。独立图层可以直接放进合成，结构复杂的镜头可以做成子合成再排进根时间轴。音视频片段用 HyperFrames 的开始时间、时长和轨道属性来安排。

## 看实际导出的画面

复杂或高成本镜头可先预览关键时刻。先看正式导出返回的成片拼图，核对主体、光线、构图、版式、中文字幕和动作前后。只补看未覆盖的时刻或细节。发现错色、素材缺失或画面偏离参考时，修正并核对受影响部分。严格检查、解码和视觉核对都完成后再交付。

可编辑工程保留源码、可分发字体、素材和运行说明。交付 ZIP 时解压到新目录核对入口和引用，承诺重建时从副本导出验证。
