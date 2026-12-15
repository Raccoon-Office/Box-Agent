# 二维镜头、分层图片与文字

适合片头、分层插画、标注、字幕和可编辑图表。有实拍视频作底时，保留视频本身，单独做透明文字层，再在剪辑时叠加。不要把带人物、车轮的整图推拉当作人物行走或车轮转动。

多层共享位移时，从同一个时间函数计算主体、接触面和影子的位置。复杂轨迹可由工程内脚本批量生成图层配置。

## 从静帧检查到导出

单独制作镜头时保存为 shot/scenes/intro.json。整片剪辑可直接在时间线内写 layers。以下示例要先把实际背景图放到 media/sea.jpg。这些路径和输出都相对工程根目录，脚本的路径按已加载技能的位置展开。

```json
{
  "width": 1920, "height": 1080, "fps": 30, "duration": 4,
  "background": "#102030",
  "layers": [
    {"type":"image","file":"media/sea.jpg","scale":[1,1.06]},
    {"type":"rect","color":"#10203966"},
    {"type":"rect","x":124,"y":564,"w":112,"h":6,"color":"#f3ba7b","reveal":0.45},
    {"type":"text","text":"海风从这里吹过","size":110,"weight":700,"x":118,"y":[625,582],"w":1460,"h":176,"move":0.85,"fadeIn":0.55,"fadeOut":0.3},
    {"type":"text","text":"海边  /  清晨","size":42,"x":124,"y":755,"w":1050,"h":88,"start":0.6,"fadeIn":0.4,"fadeOut":0.3}
  ]
}
```

```sh
"$BOX_AGENT_PYTHON" scripts/motion.py "shot" --scene scenes/intro.json --out checks/intro.png --frame 60
"$BOX_AGENT_PYTHON" scripts/motion.py "shot" --scene scenes/intro.json --out shots/intro.mp4
```

- PNG 默认第 0 帧。标题有淡入或延迟时改选文字完整出现的帧，帧号从 0 开始。图像需要透明区域时设 `"background":"transparent"`，导出 PNG。用于叠字时保持与目标视频相同的画幅，透明区域内不要再放底色矩形。
- MP4 为无声 H.264。配乐、旁白与环境声在总时间线上添加。确认文字不被底图干扰、镜头移动没有露边、图片上的必要信息和标识都在画面内。需要修订时换新文件名。
- 宽高以偶数像素指定，fps 为整数，duration 单位为秒。默认 1920×1080、30 帧、4 秒。竖屏可使用 1080×1920，重新安排各层位置。
- layers 按由底到顶的顺序绘制。x、y 是左上角坐标，默认 0。w、h 是图层尺寸，默认等于画布宽高。start、end 是图层在镜头内的起止秒数，默认覆盖镜头全程。
- x、y、scale、rotation、opacity 可填数值，或两个数值组成的数组表示起止状态。以图层中心为缩放、旋转原点，旋转用度数，透明度从 0 到 1。move 是从图层出现开始的运动秒数，默认持续整段。默认平滑起停，设 linear 为 true 则匀速。fadeIn、fadeOut 指定淡入、淡出秒数。reveal 指定从左到右展开的秒数。
- image 读取工程内的静态 PNG、JPEG、WebP。fit 默认为 cover，居中裁满。需要完整保留图片、产品界面和标识时使用 contain。做视差时用独立的前后景，前景带透明通道，远景少动、近景多动。平移时扩展图片尺寸，核对开始和结束两帧。
- text 使用 text、size、weight 和 align。文字垂直居中，align 取 left、center 或 right。换行写 `\n`，字会按框缩小，遇到过长内容优先分句。默认中文系统字体，可在顶层用 fontFile 指定项目内的 TTF、OTF、WOFF 或 WOFF2。color 用颜色值，shadow 可指定投影颜色。rect 画矩形，circle 在框内画椭圆。
- path 使用 SVG 的路径数据 d 绘制曲线，color 为线色，lineWidth 为线宽，fill 默认为透明。reveal 按照单条曲线长度逐步描边，适合手绘线、地图路径、标注或拆分的角色轮廓。例如 `{"type":"path","d":"M 90 360 Q 320 80 690 270","color":"#ffba56","lineWidth":8,"reveal":1.1}`。多条线分层，每条分别指定出现时间。
- bars 按零基线绘制横向条形图。labels 与 values 一一对应，数值非负。max 默认采用数据最大值，多组比较时指定相同上限。textColor 控制标签颜色。以下为演示数据，只用于验证。

```json
{"type":"bars","x":120,"y":260,"w":1520,"h":550,"size":50,"values":[372,524,204],"labels":["展厅","图书馆","剧院"],"unit":"人","max":600,"color":"#5ddfbc","textColor":"#ffffff","reveal":1.2}
```
