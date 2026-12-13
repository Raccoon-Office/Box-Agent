# HyperFrames 工程与渲染

## 先选运行环境

小浣熊提供托管的 HyperFrames 时，读取会话里的 `hyperframes-video` 技能，沿用宿主的模板、Node.js、浏览器和 FFmpeg。已有工程仍要核对本轮视觉与素材要求。新建时可以从 `HYPERFRAMES_TEMPLATE_DIR` 复制模板。该变量已经指向模板根目录。

在项目目录内使用宿主包装器。根据当前镜头选帧率和输出路径。

```sh
"$BOX_AGENT_NODE" "$HYPERFRAMES_RUNNER_PATH" inspect .
"$BOX_AGENT_PYTHON" "<本技能目录>/scripts/render.py" . --source ./index.html --video ./film.mp4 --fps 30 --contact ./frames.png
```

`--source` 指向交付时要打开的 HTML。若从工程中单独复制了页面，检查副本，并按其实际目录保留样式、字体、图片与脚本。可传入 `--size 宽 高 --duration 秒 --codec 编码`，要求无声时加 `--silent`。插件已在导演目录中配好检查器。仅外部安装需要指定另一份兼容脚本时才传 `--checker`。渲染前将注册表初始化和时间轴赋值分成两句，键名与合成 ID 一致，见下方示例。

这条命令已覆盖严格渲染、页面离线加载、视频规格和抽帧。看返回结果和拼图，补看关键时刻即可。若成片未变，只修复了检查环境或移动了交付文件，用新拼图路径直接复验，省去重复渲染。

```sh
"$BOX_AGENT_PYTHON" "<本技能目录>/scripts/render.py" . --source ./index.html --video ./film.mp4 --fps 30 --contact ./frames-rechecked.png --check-only
```

固定机位、确有一块始终不动且光色不变的区域时，加 `--steady-region X Y W H`，使用成片像素。脚本逐帧检查该区域平均 RGB 的相邻变化，超过 3 级时报告峰值帧（从 0 开始）。先查看该帧和前一帧，排除主体经过、转场、光照和压缩噪声。发现非预期闪色时，统一渲染环境，必要时用同一进程导出无损帧后编码，复查相同区域。只有确认开头不稳定才留预卷，编码时去除，确保交付时长和音画同步。没有稳定参照时不要给运动镜头强加固定区域。

新建含文字的工程时，先用 BOX_AGENT_PROJECT_FONTS 和托管 Python 生成字体 CSS。提供实际字幕与标题文字供裁剪，载入生成的 CSS 后给文字容器加 project-font class，严格检查可以按字体族名找到本地声明。只交 MP4 的临时工程可使用 --css --render-only；交可编辑工程时使用 --css，让可分发字体跟工程走。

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
    window.seekHyperframes = async time => { timeline.pause(time); };
  </script>
</body>
</html>
```

同一个时间点应始终得到同一帧。使用暂停的时间轴和绝对时序，程序化姿态按时间求值。图片、字体、视频等素材按实际路径载入并等它们就绪。图片在 CSS、SVG 或 Canvas 里引用时也要纳入加载检查。独立图层可以直接放进合成，结构复杂的镜头可以做成子合成再排进根时间轴。音视频片段用 HyperFrames 的开始时间、时长和轨道属性来安排。

## 看实际导出的画面

从预览挑一个关键风格帧，从草稿挑运动发生前、中、后的三帧。对照需求先看主体、光线和构图，再查时序。出最终片后，重新从最终 MP4 抽帧，核对版式和中文字幕。严格检查、解码和视觉核对都完成后再交付。发现错色、素材缺失或画面偏离参考时，改对应的素材和合成后复看。用能回答问题的关键帧就够了。

将可编辑工程解压到新目录，核对入口、引用路径和素材。有条件时用解压后的副本导出。工程里留源码、可分发字体、素材、参数与运行说明。最终视频可在工程 ZIP 之外单独交付。
