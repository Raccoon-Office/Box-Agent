# 按时间绘制独立镜头

当动作需要连续变化、物体互相影响，或每个像素都要随光线和时间更新时，使用这个模块。相互作用的主体用同一时刻和坐标系计算，保留前后遮挡、接触和运动后的变化。只有简单的进出场、字幕或图表时，用 [分层动效](motion.md) 即可。

## 工程约定

在 film 里编写可信的独立脚本和镜头配置。以下示例用一个小球和落点涟漪演示时间控制，不依赖外部素材。根据题材另写实际的主体、环境与动作。

`shot.json`

```json
{
  "width": 1280, "height": 720, "fps": 30, "duration": 2,
  "script": "film.js", "images": {}, "options": {"impact": 0.8}
}
```

`film.js`

```js
async ({canvas, images, width, height, fps, duration, options}) => {
  const c = canvas.getContext("2d", {willReadFrequently: true});
  const x = width * 0.5, water = height * 0.65;
  return (t, frame) => {
    c.fillStyle = "#051b2c";
    c.fillRect(0, 0, width, height);
    c.fillStyle = "#0f4456";
    c.fillRect(0, water, width, height - water);
    const dt = t - options.impact;
    if (dt < 0) {
      const y = 52 + (water - 82) * (t / options.impact) ** 2;
      c.fillStyle = "#fac174";
      c.beginPath();
      c.arc(x, y, 30, 0, Math.PI * 2);
      c.fill();
    }
    for (const delay of [0, 0.12, 0.24]) {
      const age = dt - delay;
      if (age < 0 || age >= 1) continue;
      c.strokeStyle = "rgba(255,213,156," + (1 - age) + ")";
      c.lineWidth = 5 - 4 * age;
      c.beginPath();
      c.ellipse(x, water + 4, 26 + 340 * age, 4 + 52 * age, 0, 0, Math.PI * 2);
      c.stroke();
    }
  };
}
```

- 脚本写一个异步函数表达式，返回绘制指定时刻的函数。不要写 import、export 或自行启动播放循环。画布尺寸已设定。回调取时间 t 和从零开始的帧号 frame，满足 t = frame / fps。异步绘制要先等待画面完成再返回。
- 预览会直接跳到指定帧。使用固定随机种子、解析轨迹或预先计算的状态，从时间推算全部位置。不要依赖上一帧留下的颜色、浏览器时钟或未固定的随机数。每帧完整绘制，输出 MP4 时铺满不透明背景。
- 可在 images 里写 `{"sky":"media/sky.jpg","boat":"media/boat.png"}`。函数拿到的 images.sky 和 images.boat 是已解码的浏览器图片对象。支持工程内的静态 PNG、JPEG、WebP。先确认图层边缘、光位和透视一致。需要真实转向、人体姿态或复杂空间遮挡时，选择实拍、逐姿绘制或 [三维镜头](three.md)。
- WebGL2 建议使用 `canvas.getContext("webgl2", {preserveDrawingBuffer:true, alpha:false})`。检查上下文、着色器编译和程序链接是否成功。主画布只使用一种绘制方式。混合二维文字与 WebGL 时，在独立画布完成其中一层再合成。硬件绘制不可用时可显式追加 `--software` 测试软件渲染。
- 只运行自己编写或已经核验的代码。浏览器离线，仅加载声明的本地素材。禁止从远端取脚本、使用生视频模型、把代码直接嵌进 JSON 或将未知来源的脚本自动执行。所有相对路径均从 film 目录算起。

## 从画面到交付

可由一份脚本完成整片时，直接使用导演技能的 `render.py --scene` 命令。配置名按工程内实际文件填写。JS 返回的函数可按时间选择构图或切换镜头。初始化时只创建一次固定纹理、素材和几何数据，逐帧复用。需要多个独立素材片段或局部调试时，才使用下列单帧、无声片段或批量流程。

## 同一场景的关键帧

需要比较构图、动作或切点时，把关键帧放入一条命令。下例对应前面的 2 秒场景，帧号从 0 开始。选择能判断动作前、发生时和结果的画面。用实际项目路径和时刻替换示例。

```sh
"$BOX_AGENT_PYTHON" scripts/draw.py film --scene shot.json --frames 0 12 23 24 25 36 59 --out checks/v1
```

一次初始化浏览器和场景。绘制函数必须能直接按帧号求值。依赖前一帧状态的模拟应先缓存状态或顺序渲染。按输入顺序生成带标号的 `film/checks/v1/review-01.jpg` 与各帧原尺寸 PNG。每批 1 至 12 个不同帧号，输出目录必须是工程内的新目录。先看拼图，有疑点再看对应原图。改动后只选受影响的时刻并用新目录。最终仍要检查编码后的文件。

光照范围、遮罩和主体要使用同一坐标系。例如在画布坐标下裁剪光照范围，再移动或旋转主体并绘制受光部分。已变换画布时，先把遮罩也转换到当前坐标系。用运动前后和交会时刻的图核对相对位置，尤其注意相机在动时主体是否一直停在效果里。

## 单帧和分段导出

脚本路径替换成加载后的实际路径。每一条命令单独执行，已有文件请改编号。

```sh
"$BOX_AGENT_PYTHON" scripts/draw.py film --scene shot.json --out checks/before.png --frame 20
"$BOX_AGENT_PYTHON" scripts/draw.py film --scene shot.json --out shots/clip.mp4
```

有路径和接触约束时，试渲时保留实际落点，按 [轨迹与接触](trajectory.md) 检查。用同一时刻、同一机位的两张图比对，先隐藏主体及其附属效果，再正常合成。被不透明前景完整遮住的区域不应露出主体、光点、影子或倒影。复制同一个镜头配置，在 options 中自定义一个布尔开关，只跳过活动层及其附属效果。保留摄像机和随机序列，单独渲染出 clean.mp4，用 [保护区对照](motion-check.md) 逐帧比较。若有真实的光照变化，单独判断该效果。

用已生成的拼图或单帧确认动作前后主体的位置和环境反应。动作快速时再查转折点附近的相邻帧。输出为无声 H.264。把 `{"file":"shots/clip.mp4","duration":2}` 放进 [时间线](assembly.md) 的 shots，配上与接触时刻对齐的声音，再运行 produce.py 合成。时间线只引用已经渲染的文件，不能直接运行 JS。按 [成片验收](finish.md) 检查最终输出。

## 多镜头渲染和续做

先试渲最吃资源的一个镜头，检查剩余磁盘和内存。按试片大小预留其他片段、成片、可选纯音效版和临时空间。浏览器也会占用系统盘。多镜头用一次批量命令，默认串行。只有确认资源充足才加 `--jobs 2`。不要为每个镜头同时启动后台进程。

```sh
"$BOX_AGENT_PYTHON" scripts/draw.py film --batch scenes/a.json scenes/b.json scenes/c.json --out clips
```

配置文件的主文件名要各不相同。上例生成 `film/clips/a.mp4`、`b.mp4` 和 `c.mp4`，按各镜头时长放入时间线。已存在的输出不会被覆盖。失败后停止派发新镜头，同组仍在运行的镜头会收尾。检查退出码、错误信息和目录，仅重试缺少的片段。例如只完成了 a，修正 b 后执行

```sh
"$BOX_AGENT_PYTHON" scripts/draw.py film --batch scenes/b.json scenes/c.json --out clips
```

空间紧张时先处理空间问题，保留已有版本和用户资料。重做已完成镜头时换新目录，并把时间线对应的 file 更新为新路径。
