# 自定义运动求解

## 自定义求解器示例

需要根据物理量自行求解时参考。已有 motion 工程时先使用[动作表](actors.md)，请在新目录试跑下方示例。这里演示速度恢复系数取 65% 的一次碰撞，0.5 秒时接触地面并触发声音。

film.json

```json
{
  "width": 1280, "height": 720, "fps": 30, "duration": 1,
  "quality": "detail", "shutter": 0.5, "seed": 19,
  "cuts": [], "review": [0.25,0.83],
  "events": [{"id":"touch","time":0.5,"sound":"hit","hz":78,"db":-10,"review":true}]
}
```

scene.js

```js
export async function create({THREE:T,scene,camera,event,watch}) {
  scene.background=new T.Color(0x192433);
  camera.position.set(1.6,1.65,4.5);
  camera.lookAt(0,.8,0);
  scene.add(new T.HemisphereLight(0xfff6df,0x49667f,1.2));
  const light=new T.DirectionalLight(0xffecdb,3.4);
  light.position.set(2,5,2);
  light.castShadow=true;
  scene.add(light);
  const ball=new T.Mesh(new T.SphereGeometry(.22,48,32),
    new T.MeshStandardMaterial({color:0xee591b,roughness:.38}));
  const floor=new T.Mesh(new T.BoxGeometry(12,.1,12),
    new T.MeshStandardMaterial({color:0x253345}));
  floor.position.y=-.05;
  ball.castShadow=true;
  floor.receiveShadow=true;
  scene.add(ball,floor);
  watch('ball',ball,.05);
  const impact=event('touch'), g=9.81;
  return {
    seek(t) {
      const u=t-impact;
      const h=u<0 ? .5*g*(impact*impact-t*t) : .65*g*impact*u-.5*g*u*u;
      ball.position.y=.22+h;
    },
    check(){ return ball.position.y < .21999 ? ['ball below floor'] : []; }
  };
}
```

## 自定义场景的接触和取景

仅在需要自己实现 seek 时参考。motion 工程已实现下列居中、贴地和跟拍计算。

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
