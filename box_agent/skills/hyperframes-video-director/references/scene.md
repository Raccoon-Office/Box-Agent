# 可编辑工程与运行接口

工程根目录放 film.json、scene.js。自定义模块放 lib/，用户的模型、贴图、音频、字体放 media/。保持相对路径。脚本使用 Playwright 在临时的无头浏览器上下文中提供本地资源。无需自行搭建服务器或写 HTML。导入 Three.js 使用 `from 'three'`。可用扩展见下方，禁止依赖远程 CDN。只运行自己编写或确认可信的场景代码。

## 最小工程

以下两个文件可以替换工程中的示例。示范中小球从 1.226 米落下，0.5 秒时接触地面，第一次反弹速度取碰撞前的 65%，落地时响一次。为简明起见，示例只展示第一次回弹。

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

## 时间、场景与采样

- film.json 的时刻均以秒为单位。宽高是 64 到 8192 的偶数，fps 为 1 到 120 的整数。总帧数取整，索引从 0 开始。第 i 帧时刻为 i/fps。高分辨率、长片和软件渲染先做短测试。
- `cuts` 写硬切时刻。运行时另给出 `film.cutFrames` 和 `film.frames`。建议把切点对齐整数帧，镜头用 `t < film.cuts[0]` 等明确判断。review 列出额外验收时间。标记 review 为 true 的事件会额外抽取相邻帧。
- `quality` 只取 `detail` 或 `cinema`，省略为 detail。精细版默认每帧采样 4 次，H.264 质量参数为 16。电影版默认采样 6 次，质量参数为 14。电影版在输出长边不超过 2560 像素时把内部宽高各放大 1.5 倍，合成时缩回目标尺寸。较大画幅沿用输出尺寸。预览和成片使用同一内部渲染尺寸与快门，两档默认都用无损 PNG 传递中间帧。
- `samples` 是每帧时间采样数，允许 1 至 16。shutter 是一帧内的曝光比例，0 至 1。跨镜头不会混样。声明 `"sharp":[[2.1,3.4]]` 后，这段时间只取中心帧，适合仪表、文字和指示灯。已有工程显式设置的 samples 和 losslessCapture 优先，想交由档位决定时省略这两个字段。终片均为 H.264。
- 模块导出异步 create(ctx)，一次完成场景搭建，等待模型和纹理就绪。ctx 提供 THREE、scene、camera、renderer、width、height、film、studio、event(id)、watch、watchJoint、random()、clamp(x)、ease(a,b,t)。width 和 height 是实际预览或渲染尺寸。场景默认使用透视相机、sRGB 输出、ACES 色调映射和可用的阴影贴图。需要在灯与具体物体上打开投射和接收阴影。
- create 返回 `{seek,check,render}`。仅 seek 必需。同步执行 seek(t,frameTime)，t 是子帧时间，frameTime 是主帧时间。位置和角度直接写成时间函数，不在前一帧基础上累加，不用系统时间或 requestAnimationFrame。用 random() 在初始化时产生固定数据。可在检查时跳帧、倒序取样。动画混合器用 mixer.setTime(t)。默认执行 renderer.render(scene,camera)。自定义 render(t) 时应把最终结果画到同一个 WebGL canvas，例如 composer.render(0)。普通 DOM 标签不会录入画面，文字可放在 CanvasTexture 或独立正交场景中。
- 用 watch('主体名', object, 0.04, t=>t<3, [pillar,frame]) 检查前 3 秒。边距按每边占画幅的比例计，默认 0.02。对象的原点应位于要看清的部位，也可以给头、手或模型极点添加空物体。最后两项可省略。只有传入潜在遮挡物时才会从透视相机发射中心射线，避免传入主体本身、透明装饰和不可见父组。用 check(t) 同步返回错误字符串数组，正常返回空数组。用世界坐标或预计算状态核对距离、接触、读数和关节范围。

## 需要保持连接的部件

先确定每个部件的旋转支点。套接的部件沿父子层级装配，只在 seek 中旋转部件。将两个 `THREE.Object3D` 标记分别挂在相连部件上，指向同一个关节，注册一次。不要把标记挂在场景根节点，也不要在每帧挪动标记。

例如两段连杆沿各自局部 +Y 方向延伸，几何中心在各自长度的一半处。第一段长 L，第二段的原点落在第一段的末端。

```js
// create(ctx) 中，partA、partB 为两个部件各自的 Group
partA.add(partB);
partB.position.set(0, L, 0);
const a = new ctx.THREE.Object3D(), b = new ctx.THREE.Object3D();
partA.add(a); partB.add(b);
a.position.set(0, L, 0);  // b 保持在第二段的原点
ctx.watchJoint('连接处', a, b, 0.002, t => t >= start && t < end);
```

部件独立运动时，按各自形状设置两个标记的局部坐标。两段只绕 Z 轴转时，子级角度是相对父级的。要得到给定的整体角度，先减掉父级已转过的角度。start 和 end 是检查区间的起止秒数。第四项是世界坐标单位下允许的最大距离，必须是有限非负数。末项返回布尔值，省略时全程检查。启用时，标记脱离原部件、局部位置改变、移出场景、坐标无效或距离超限都会报告错误。预览抽查，导出按主帧检查。仍需复看轮廓、穿插和遮挡，单个点对也不能验证连接朝向。

## 模型、贴图与扩展

```js
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { HDRLoader } from 'three/addons/loaders/HDRLoader.js';
// 在 create 内执行
const model = await new GLTFLoader().loadAsync('./media/model.glb');
scene.add(model.scene);
const env = await new HDRLoader().loadAsync('./media/studio.hdr');
env.mapping = T.EquirectangularReflectionMapping;
scene.environment = env;
```

可用 GLB 或引用本地 bin 和图片的 glTF。包内不含 Draco、Meshopt、KTX2 解码器，遇到这类模型需先获得已解压的兼容资产。图像支持 PNG、JPEG、WebP、SVG 和 HDR。包内另含 RoomEnvironment、RoundedBoxGeometry、BufferGeometryUtils、EffectComposer、RenderPass、ShaderPass、UnrealBloomPass、OutputPass 及相关依赖。可将额外的自有模块放入 lib/，用相对路径导入。加载器按工程路径读取，勿把本机绝对路径写入浏览器代码。

## 音乐与音效

- events 的 id 唯一。time 在片长内。一个事件既能用 event(id) 取出动作时间，也能用 sound 发出声音。可选 bell、hit、tick、pad、sweep。hz 设置音高或撞击基频，db 设置增益，pan 从 −1 左到 1 右，duration 控制余音。通过多个不同音高、音量和起点叠加原创声音。没有 sound 的事件只作时间标记。
- 外部音乐和效果声可分轨添加。把本地文件放入 media/，例如 `"audio":[{"file":"score.wav","time":0,"offset":12,"duration":6,"db":-9,"fade":0.18},{"file":"click.wav","time":2.5,"db":-4}]`。time 是进入影片的时刻，offset 是从音源跳过的秒数，fade 是首尾淡化秒数。未指定 duration 时播放到素材或影片结束。多轨一起混成 48 kHz 立体声，峰值过高会整体衰减。
- 用户指定歌曲应使用实际提供或可用的音频，不得把合成音冒称原声。缺少素材时，按用户意愿先交付纯效果声或原创音乐。需要换乐时用下方 --music-file 一次输出两版。没有任何声音来源则输出无音轨视频。

## 分级检查与音轨

keyframes 用来指定重点时刻。preview 只抽取静帧，保留全部 keyframes、review、references、切镜和标记事件的前后帧。render 渲染所有帧并从成片解码检查。参考图写法见 [参考图与生图流程](art.md)。

给双手、仪表和部件边缘等必须看清的位置分别注册 watch。构图改变时按镜头意图重新核对关注区域。不要仅为消除报错就减掉标记、缩短检查时段或降低可见点数。只需要整体可辨认的物体可传入多个附着在实体上的标记点，例如 `watch('car', [nose,helmet,wing], .02, inShot, [barrier], 2)`。最少 2 个可见才通过。部分可见时有警告，低于要求会阻止交付。省略数量时要求全部可见。不要把贴在原点的多个重合点当作多点。用 check(t) 同时计算世界或局部坐标下的间隙，射线不能证明实体没有穿插。

仅需独立附加音乐时可将文件放在 media/ 下，render 追加 `--music-file "配乐.wav"`，长度须覆盖整片。video.mp4 是带配乐版，effects.mp4 保留原场景音轨，场景无声时副本名为 silent.mp4。不要在 audio 中重复声明同一首曲子。内置 `--music` 专用于赛车示例。
