# 按风险选择动态检查

先确定担心什么。主体停住或跳位用 segments，接触点和路径用 tracks，遮挡或画面局部不应被覆盖时用 protected。可组合。实拍无法分层时选关键时段逐帧看，注明未测项目。

输入固定帧率 MP4。时间按本次待测视频计，start 包含、end 不包含。roi 为左、上、右、下相对画幅的比例，左上角是 [0,0]。需要 NumPy、Pillow、FFmpeg 和 FFprobe。用新目录，按需任选一条命令。

```sh
"$BOX_AGENT_PYTHON" scripts/produce.py film --out film/movie-01 --motion motion.json --tracks tracks.json
"$BOX_AGENT_PYTHON" scripts/motion_check.py film/shot.mp4 --plan film/motion.json --out film/check-01
```

前者与本次导出一起运行，在 movie-01/motion 下写结果，参数相对 film。后者用于已有视频，路径相对工作目录，可加 `--tracks film/tracks.json`。报告 motion.json 与输入计划同名，分开放置。

## 动作和停顿

在 film/motion.json 写入实际要看的时段和部位。框住主体与参照物，避开字幕和非相关切点。多种运动叠在一起时，另选小范围核对关键部位。计划示意如下。

```json
{
  "segments": [
    {"label":"接触前后","start":0.2,"end":1.4,"roi":[0.3,0.6,0.68,0.92]},
    {"label":"停留读数","start":2.1,"end":3.4,"roi":[0.15,0.2,0.85,0.8],"allowHold":true}
  ]
}
```

- 看 motion-*.jpg 的首、中、末帧，确认黄框覆盖目标。看 detail-*.jpg 中变化峰值前后至多四张局部连续帧。黄色时刻为峰值帧对中的后一帧。额外查看动作起止、支点交替及画面边缘，最大变化时刻不一定有问题。
- 缩略图中亮度相差至少 10 级的像素占比达到 0.5% 算一次变化。changedPairs 统计区内变化，outsideOnlyPairs 统计仅框外变化。近乎静止或连续低变化至少 0.75 秒会提示。allowHold 可保留设计好的停留，仍会记录 longestHold 和复核突变。
- peakTime 是选区平均绝对亮度差最大的位置。peakRatio 是峰值与中位数之比，分母最低为 1，达到 3 会提示。镜头平移、切换、光线及噪点可能影响结果。省略 --plan 时只看画幅中心区域，无法区分切点。

## 路径与接触

按 [轨迹格式](trajectory.md) 写逐帧实际坐标，转换到导出的画幅、帧号及帧率。看 trajectory.tracks 中各轨的 rules 和 issues，回看 first 给出的首个异常帧。没有 mask 时未检查允许区域。只测速度会漏掉平稳的越界，单个点也代表不了整个轮廓。

## 遮挡与局部保护

可在同一计划增加 protected，也可以仅写这一项。用干净对照片测量最终画面，无需先追踪主体。仅适用于能制作同机位对照片且有局部应保持一致的镜头。适合受遮挡的图层、需要保持清晰的界面、标注边界等。

时间线使用 layers 时，可以在单镜头试片中临时隐藏活动层。下面假设第 1 镜的第 2 和第 3 层需要隐藏，序号从 1 开始，按实际层次替换。两次只渲染同一镜头，不加全片叠加，不修改时间线。自绘镜头在绘制函数中切换图层，已有实拍不适用。

```sh
"$BOX_AGENT_PYTHON" scripts/produce.py film --shot 1 --hide-layers 2 3 --out film/clean
"$BOX_AGENT_PYTHON" scripts/produce.py film --shot 1 --out film/visible --motion motion.json
```

```json
{
  "protected":[
    {"label":"应露出的原始区域","start":0.4,"end":1.1,"roi":[0.12,0.52,0.26,0.72],"reference":"clean/video.mp4"}
  ]
}
```

1. 隐藏可能穿出的活动层及其附属效果，保留相同机位、时间、背景运动、采样种子、色彩与其他图层。参考 MP4 在计划目录内，尺寸、帧率和总帧数与待测片一致。不可拿待测片本身充当参考。
2. 按独立底图确定这一时段内始终应保持一致的区域。边界会动时选稳定内侧或拆分时段。反射、半透明材质和真实投影本来就会改变像素时，改用局部回放。可另设不受影响的对照区判断是否全片错位。
3. 看 protected.regions 的 changedFrames、firstTime、peakTime 和 protected-*.jpg。三栏依次为参考、输出和差异。扫描区域至多约 640×480，3×3 平滑后任一颜色通道差至少 32 且差异面积达到 6 像素与 0.2% 中的较大值时提示。差异原因仍需看图，范围以外和很小的变化可能漏检。

trajectory.status 与 protected.status 各自给出 not_checked、passed 或 issues。未测要按实际风险补查或说明范围，不能算通过。通过只说明已提供的点或区域满足所测条件。发现违规时退出 1 并保留检查图与报告，参数错误退出 2。修正后在同一位置复测。
