# 物体与环境接触

先在素材上找支点或交界线，按它安排姿态、遮挡和光影。别拿含透明留白的图片底边当支点。踩实期间脚掌相对地面固定，滚动距离对应轮缘转角，软表面会遮住下缘。只画材质实际产生的响应。

## 独立绘制的 Canvas 2D 工具

初始化函数接收 `contact`，在每帧循环外执行一次 `const fx = await contact(ctx)`。draw.py 和 render.py 已内置，无需复制或导入脚本。位置用当前绘图坐标，时间用秒。绘制顺序通常是底图、环境反馈、主体、前景。以下例子让一个滚轮在松软表面压出痕迹。

```js
async ({canvas, contact, width: W, height: H}) => {
  const c = canvas.getContext("2d"), fx = await contact(c)
  const floor = H * .7, r = H * .12, x = s => .16 * W + r * 2 * s
  return t => {
    c.fillStyle = "#263d4c"
    c.fillRect(0, 0, W, H)
    c.fillStyle = "#e4eef1"
    c.fillRect(0, floor, W, H - floor)
    fx.trail(t, {step: .06, life: 4, at: s => [x(s), floor]}, (u, v) => {
      c.fillStyle = "#91b2c3"
      c.fillRect(u, v, r * .09, r * .05)
    })
    fx.shadow(x(t), floor, r * .75, r * .1)
    fx.surface(floor, () => {
      c.translate(x(t), floor - r * .94)
      c.rotate((x(t) - x(0)) / r)
      c.fillStyle = "#cc6038"
      c.beginPath()
      c.arc(0, 0, r, 0, 2 * Math.PI)
      c.fill()
      c.fillStyle = "#fff2d2"
      c.fillRect(0, -r * .06, r * .9, r * .12)
    })
  }
}
```

- `fx.surface(y, paint, {reflection: .25, stretch: .6})` 只露出边界上方的物体。反光面才设 reflection（默认 0），倒影向下延伸，stretch 控制纵向比例。起伏边界用少量从左到右的 `[[x,y], ...]` 覆盖主体全宽。paint 同步画主体，分段反射会多次调用，复杂主体先缓存成一层。勿在 paint 内推进时间或重置变换和透明度。
- 光滑面保持清晰。反光会随表面起伏时，给 surface 的第三个参数加 `waves:{time:t,depth:80,strength:4}`，单位为秒、下方影响深度和横向扰动像素。用与运动同步的时刻和位置，限定受影响范围。
- `fx.behind(path, paint)` 用闭合 Path2D 挡住同一组主体、倒影和痕迹。重叠遮挡物传多个轮廓组成的数组。接触阴影用 `fx.shadow(x,y,横半径,纵半径,{opacity:.35,color:"#142333"})`。
- `fx.trail(t, {start, end, step, life, at}, (x,y,age,i) => ...)` 按固定时间间隔回看有效落点。at(s) 返回当时的 [x,y]，离开表面时返回 null。用接触面自身的坐标保存落点，再按当前镜头投影。例如纸带上的印记随纸带移动，抬起的印章不能带走它。压痕留在原处，尘粒从该处按年龄 age 和序号 i 漂移消散。
- 单次冲击可在落点画 `fx.ripple(x,y,t-hit,{radius:80,life:.9})`。连续接触沿轨迹画局部响应，方向和强弱随相对速度变化，避免等距重复整圈冲击波。

## 看交界处

取接触前、受力和离开后的帧。draw.py 和 render.py 会把识别到的局部附在同一张拼图底部，最多三处。优先用覆盖主体宽度的接触线。自动跟踪移动透明层只能估算位置，不能判断接触是否正确。

局部没覆盖关键位置时，用 `--focus X Y W H` 指定原图左上角像素坐标及宽高。已有相同版本的预览时复用原帧，换新输出目录。

```sh
"$BOX_AGENT_PYTHON" scripts/draw.py film --scene scene.json --frames 15 30 45 --focus 80 380 620 220 --from-preview checks/v1 --out checks/detail
```

用 inspect_images 看同一张 review-01.jpg 的全景和局部。检查支点是否悬空或打滑、倒影是否落在接收面、遮挡是否穿帮、旧痕迹是否跟着主体漂移。只修有问题的段落。换场景、帧率或素材后别拿旧帧验新片。
