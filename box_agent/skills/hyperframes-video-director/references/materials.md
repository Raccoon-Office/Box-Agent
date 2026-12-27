# 在三维场景里使用模型和贴图

普通三维片直接在 [动作表](actors.md) 写附件路径，`three.py make plan.json --out output/name.mp4 --archive` 会收集素材。主体模型用 model，几何部件用 parts 和 maps，地面用 surface，均无需写 JS。

以下接口只用于现有工程或额外造型。把有权使用的素材放入工程的 `media/`。路径相对于该目录，子目录用 `/` 分隔。先确认素材的视角、单位、朝向和可动部件。模型决定轮廓与关节，贴图补充表面细节，概念图只用于对照。

[动作表](actors.md) 中用 model 绑定 GLB、surface 绑定地面贴图，插件会自动加载。只有需要手写的造型和布景才在 `lib/design.js` 的 build 或 decorate 函数里使用以下接口。自定义场景在 `create(ctx)` 中使用。

## 保留模型结构和动画

```js
const {THREE:T, scene, studio} = ctx;
const robot = await studio.model('机械臂/总成.glb');
scene.add(robot.root);
const clamp = robot.part('Gripper');
const move = robot.animation('Pick');
await studio.decal(clamp, '编号.png', {
  size:[.08,.03], position:[0,.02,.041], rotation:[0,0,0]
});
return {seek(t){ move(t); }};
```

- 选用未压缩 GLB。保留默认场景的层级、原点、变换、材质和骨骼。整机需要换位置或比例时，用外层 Group 包住 root。模型缺少贴图、需要未安装的解码器或依赖外部网址时，换成本地完整素材。
- `robot.root.traverse(node=>...)` 可查看节点名，`robot.clips` 列出动画。用唯一名称取部件。动画按名称或从零开始的序号选择。默认停在最后一帧，`robot.animation(0,{loop:true})` 循环播放。把秒数直接传给返回的函数，允许倒序和跳帧。
- 没有动画时按实际枢轴驱动部件。先保存原始四元数，每次 seek 以它为基准计算角度，不累计增量。动画已驱动的关节避免重复赋值。需要多段混合时用 Three.js 的 AnimationMixer。

## 让贴图随实体运动

颜色贴图可以在 surface、部件 maps 或 studio.maps 参数中加 `"saturation":0` 来保留明暗纹理、去掉偏色。0 到 1 之间逐渐恢复原色，默认 1。原文件、法线、金属度和粗糙度通道不变。

```js
const maps = await studio.maps({
  color:'地面/颜色.jpg', normal:'地面/法线.png',
  roughness:'地面/粗糙度.png', repeat:[6,4]
});
const surface = new T.MeshStandardMaterial({...maps, metalness:0});
```

- `color`、`emissive` 按 sRGB 读取，`normal`、`roughness`、`metalness`、`ao` 按数值读取。只写已有的图。粗糙度取绿通道，金属度取蓝通道，环境遮蔽取红通道。使用金属度或自发光图时默认乘数为 1，可在展开参数后覆盖。贴到 GLB 的原有 UV 上时一般要设 `flipY:false`。
- `studio.decal` 返回附在父物体上的透明网格。默认平面朝局部 +Z，尺寸用父物体的单位，旋转用弧度。平面略高于表面。曲面传入沿壳体制作、带 UV 的局部 `geometry` 取代 size。贴花跟随刚体，蒙皮或变形表面应将图案合入原材质。
- 看正面和斜侧两帧，确认透明边缘、文字方向、贴合、遮挡和反射。正面正确而斜面漂浮时，修几何体或 UV。不要把有阴影的整幅照片当作颜色或法线贴图。

## 产品摄影棚

`--example product` 默认拍摄一台自制的金属旁轴相机。试拍光影、转台或材质时，改 film.json 中的一项即可。

- 保留机身并更换皮料，用 `"cover":{"color":"皮革.jpg","normal":"纹理法线.png","repeat":[3,1]}`。只有颜色图时省略 normal。
- 替换整机，用 `"model":"产品.glb"`，移除 cover。用 +Y 朝上、原点与尺度一致的静态模型。工程按包围盒居中和缩放，保留转台取景。若产品需要按真实尺寸展示或演示内部动作，请在 scene.js 调整定位并按上面的接口驱动关节。
- `"turnDegrees":[-85,0]` 从接近侧面转至正面，默认从 −44° 转到 28°。以模型朝 +Z 为正面。调焦环和刻度针对示例相机。替换主体后按用户意图检查运动方向、音效和留白。直幅在 film.json 交换宽高并复看全程，不能把横幅居中裁切后交付。
