# 用动作表编排三维镜头

动作、跟拍、打光和贴图都能写成 JSON，小数写 0.5。用 make 直接生成，地面与背景用 surface 和 lighting，完整物体放 actors。编辑已有工程时改 film.json。lib/director.json 是动作工程标记，保留原样。

## 普通新片

新计划用 `make plan.json --out output/name.mp4 --archive --check-plan`，在渲染前一次提示位置不明确、lathe 多写 size、接触时刻落在两帧之间等问题。多个物体用 on 指定上下关系、path 指定位置或顶层 `"layout":"row"` 明确自动并排。修正后重试同一命令。已有工程目录继续用 make 工程目录，省略 --check-plan。未启用该选项时，未写位置的独立主体仍自动并排。

用一份 plan.json 定义所有主体、镜头和素材。在计划旁运行 `"$BOX_AGENT_PYTHON" scripts/three.py make plan.json --out output/name.mp4 --archive`，换成指定文件名。输出目录不存在时自动创建。需要归档才传 --archive。该命令按精细版逐帧预检、渲染、解码复查，输出 MP4 和可编辑工程。加 --archive 时工程是同名 -source.zip，解压即可编辑，检查材料放在 -check 目录。不加时保留 -project 工程目录。一次 inspect_images 复看命令列出的成片拼图和主体动作。达标就交付。确有问题时，修复计划再导出到新文件名。已经有精细版动作工程时用 `three.py make 工程目录 --out output/revised.mp4 --archive`，直接用目录下的 film.json、lib 和 media。电影版、需要手写造型或独立音轨时按下节分步制作。

- `model` 直接载入附件 GLB。无附件的实体用 `parts` 组合。每个部件给 shape、size，选填局部中心 at 和 rotate 三轴角度，Y 向上，原点以造型方便为准。自动按整体包围盒居中、缩放和接地。多个部件组成一个运动整体。重复排列用 count 和 step，例如 `"count":4,"step":[0,0.1,0]`。
- box 填 [宽,高,深]，可加圆角 radius。sphere 填 [半径]。cylinder 填 [顶半径,底半径,高]，cone 填 [底半径,高]。torus 填 [环半径,管半径]，默认轴向和圆柱一致，平放在 XZ 面，竖立用 `"rotate":[90,0,0]`。等径圆柱可用 radius 倒圆角，须小于半径和一半高度。回转体用 lathe 和 profile，由底向顶写 [半径,Y] 点列，端点半径 0 可封底封顶。
- 多层部件组成单个整体时，给 actor 加 `"stack":"y"`，由下至上写 parts，按局部轴正向依次对齐旋转后的外框，横向或纵深排列改用 x 或 z。各层可用 count 重复，全体省略 at、step、mount。适合端面平整的部件，弯曲或中空形状仍须看图确认实际接触。需要分别运动时仍用多个 actor 和 on。
- 圆环内半径是环中心线半径减去管半径。若要贴合等径圆柱的直壁，按 radial gap（悬空）或 radial occlusion（完全藏在内部）给出的 parts 下标和 size[0] 修改，保留管半径、运动和材质。它只提示所有副本都围绕同一部件时的明显空隙或完全遮挡，不检查完整的网格接触。有意留空或另有支撑可保留。
- 在 box 的平面加凸起部件，直接给新部件加 `"mount":{"part":0,"face":"+Z","points":[[-0.24,0.1],[0.24,0.1]]}`。part 指向同一 parts 中前面一个单独的 box，下标从 0 开始，默认 0。face 是相对于 box 自身的 +X、-X、+Y、-Y、+Z 或 -Z。正对该面，points 填相对面中心的 [向右,向上] 距离，默认居中。顶面向上为 -Z，底面向上为 +Z。部件自身 +Y 向外，底部自动接触表面，随 box 一起运动。避免越过圆角。此时不用 at、rotate、step 或 count。
- 单个部件可写 color、metalness、roughness、clearcoat（透明亮漆强度）、clearcoatRoughness（亮漆粗糙度）及 maps，数值范围 0 到 1，或用 `"material":"名称"` 引用顶层 materials 中同名的整组参数。例如 `"materials":{"oak":{"maps":{"color":"纹理.jpg","normal":"法线.jpg","roughness":"粗糙度.jpg","repeat":[2,1]}}}`。只复制使用的材质贴图。贴图为相对计划的文件路径，或用 --assets 指定共同目录。地面贴图放顶层 surface。groundColor 为地面底色，无纹理时也可直接调色。灯光用 lighting，fog 为非负雾密度，0 关闭。
- `"lockCamera":true` 配一行 view 固定机位，按各主体轨迹和起落时间一次取景。默认对准整段运动范围的中心，要让指定时刻的主体居中可加顶层 `"focusAt":2.5`，填秒数。镜头仍会为全程留出空间。不要再添加运镜行。缺省会随物体位置调整构图。

## 需要先看角度或分步制作时

新片默认 `detail`。用户要求电影级、广告大片、精密特写或最高画质时用 `cinema`，先按 [素材要求](art.md) 填写记录。已有工程沿用原档位。以下命令在任务目录执行，脚本用技能提供的完整路径，PowerShell 用 `& "$env:BOX_AGENT_PYTHON"`。

- **判断原模型朝向**。用 `"$BOX_AGENT_PYTHON" scripts/three.py init shot --model "附件.glb" --draft` 看模型各面和原始尺寸。接下来在原附件旁写 plan.json，填 model、动作与地面贴图，再 make plan.json。已备妥素材的工程可直接改 film.json 再 make shot。
- **需要先预览复杂动作**。在素材旁写 plan.json，按下例替换规格、动作和文件名。执行 `"$BOX_AGENT_PYTHON" scripts/three.py init shot --plan plan.json --draft`。命令创建全新工程，复制指定的内嵌材质 GLB 和地面贴图到 media/，渲染 shot/draft/。路径可含子目录，用正斜线。如果计划在 output/、素材在任务根目录，从任务根目录运行 `init output/shot --plan output/plan.json --assets . --draft`。无需先建目录或写 JS。
- **仅在外形无法用 parts、回转轮廓或 GLB 表达时**。用 `"$BOX_AGENT_PYTHON" scripts/three.py init shot --example motion`，按需求修改 shot/film.json 和 shot/lib/design.js。将模型所用的其他素材复制到 shot/media/。替换示意物后执行 `"$BOX_AGENT_PYTHON" scripts/three.py preview shot --draft --out shot/draft-01`。

`size` 是物体原始包围盒最长边缩放后的长度，默认 1。水平面高度 `groundY` 默认 0。地面有贴图时在 film 顶层放 `"surface":{"color":"底色.jpg","normal":"法线.jpg","roughness":"粗糙度.jpg","repeat":[32,32]}`，地面宽、深各 80 单位，repeat 为两个方向的平铺次数。也可用纯色 `"surface":{"color":"#dcd7ce","roughness":0.6}`，按需要单独替换任一贴图通道。颜色用 #RRGGBB，roughness 和 metalness 用 0 到 1 的数值。地面粗糙度、金属度图可以分别乘 roughnessFactor、metalnessFactor 调整强度。

**转动还是绕拍**。Y 轴向上，水平转向用 yaw。模型正面为 +Z 时，固定机位方位角 a 下，让 yaw 的末值等于 a 即可转正。startAzimuth 和 endAzimuth 给出首尾相机相对模型的水平角。要水平绕拍就只改 view 方位角，例 `"view":[[0,45,18,0.8],[3,-45,18,0.8,"smooth"],[4,-45,18,0.8]]` 表示平滑绕行 90° 后停稳，不加 lockCamera。不要把平滑弧线切成多段逐段减速。

**先判断原模型的朝向**。`--model --draft` 的拼图只移动相机。黄色标注 from 是机位，两侧的 LEFT 和 RIGHT 指出画面左右对应的轴。review.json 的 inspectionViews 给出对应帧和方向。+Z、+X、−Z、−X 分别对应 view 方位角 0、90、180、270。看清长边和突出部件后把 view 改成实际镜头。

**向某一端倾斜**。用 `"turn":{"lower":"-X","keys":[[0,0],[1,25,"smooth"],[2,0,"smooth"]]}`，按实际方向替换 lower。找一张能看清侧面的标注图。直接把要压低的那一端所在侧标注的轴连同正负号填入 lower。可填 +X、-X、+Z 或 -Z。keys 每行写秒数和下倾角，正数压低所选端，0 回正。抬离地面另填 lift，预览时确认指定端确实下沉。

各条轨迹按秒递增。行尾可加 `"linear"`（默认匀速）、`"in"`（加速）、`"out"`（减速）或 `"smooth"`（两端缓动），作用于到达这一行的区间。首尾以外保持该姿态。改片长时同步调整关键帧和 review。

沿直线减速到停稳，通常只需在 path 终点写一次 `"out"`。中途还有指定位置时，按行程除以时长安排各段平均速度依次降低。同向直线上，插件会衔接匀速转减速及连续减速段的速度。需要停顿就用两个不同时刻重复同一位置。

| 字段 | 每行的值 | 用法 |
| --- | --- | --- |
| 每个主体的 `path` | [秒, X, Z] | 沿水平面移动，正 X 向右，正 Z 朝正面机位。 |
| `on` | 先前 actor 的 id | 底部与指定支撑物的水平顶面对齐，跟随其中心平移，path 是相对偏移，lift 从顶面起算。 |
| `yaw` | [秒, 绕 Y 度数] | 直立转向。与 turn 二选一。 |
| `lift` | [秒, 离地高度] 或下方的对象 | 贴地写 0。提起和轻放用关键帧，跳跃、落下和回弹用对象。 |
| `turn` | [秒, 绕 X 度数, 绕 Y 度数, 绕 Z 度数] 或上方的对象 | 绕外形中心转动。末角等于起始角加上有符号的转角。 |
| film 顶层的 `view` | [秒, 水平方位角, 仰角, 占比] | 角度单位为度，方位 0 在正 Z，正仰角从上方看。占比大于 0、不超过 0.96，越大越近。按画幅跟住所有主体。横屏和竖屏均以较紧的一边为准，细长物体的实际占比可能较小。 |

**上下叠放**。先写下面的主体，例如 id 为 stand。在另一个主体里写 `"on":"stand","lift":[[0,0],[1,0.6,"smooth"],[2,0.6],[3,0,"smooth"]]`。它会从支撑面升起、悬停并落回去。顶面高度取实际网格的最高点，绝对朝向单独控制。仅适合平整的水平接触面，避开台面边缘。嵌套、斜面、凹槽和关节需要另行建模。默认仍以 groundY 落地。

**自动安排腾空与接地**。在主体里写 `"lift":{"type":"drop","start":0.25,"end":2.75,"height":1.1,"rebounds":1,"restitution":0.5}`。drop 从给定高度释放，jump 从地面起跳到给定高度。start 到 end 是从启动到最后落稳的总时间，延长这段时间可做慢动作。rebounds 为首次落地后的回弹次数，默认 0。restitution 是每次触地后的竖直速度保留比例，大于 0 且不超过 1，默认 0.5。插件按比例计算后续抛物线的时长和高度，将落点对齐整帧。横向运动另填 path，落稳后可继续移动。无需另写物理求解器。

例如一个部件移到装配位，转向后落下。按实际素材文件名、画质和时间改写。修改主光 sun 或轮廓光 rim 时，position 是朝原点照射的灯位，color 是光色，intensity 是强度。ambient 调环境光，exposure 调曝光。没有特殊要求可省略 lighting。

```json
{
  "width":1280, "height":720, "fps":24, "duration":4, "quality":"detail",
  "lighting":{"sun":{"position":[-4,3,-2],"color":"#ffcf95","intensity":4},
              "rim":{"position":[2,2,3],"intensity":1.2},"ambient":0.36,"exposure":1.05},
  "actors": [{
    "id":"part", "model":"部件.glb", "size":1.2,
    "path":[[0,-2,0],[2,0,0,"out"]],
    "lift":[[0,0.7],[2,0.7],[3,0,"in"]],
    "turn":[[0,0,-60,0],[2,0,0,0,"smooth"]]
  }],
  "view":[[0,25,20,0.65],[3,5,8,0.85,"smooth"]]
}
```

每个主体都有唯一 id。多个主体各写一项，按同一时间表安排先后和错身。所有主体都省略 path 时，插件按镜头中间时刻的视角从左至右排开，subjectSizes 里的 defaultPath 给出实际位置。要调整远近或间距，给每件物体填入自己的 `"path":[[0,X,Z]]`。只要写了任一主体的位置，未指定的就沿用原点。核对相邻姿态的角度差、间距、落地和停稳时刻。镜头变近改 view 最后一列，勿靠改物体大小推镜头。

滚动时按主体选一种写法，程序会根据行程和方向叠加滚转，不用在 turn 重复转动。空中自旋、着地后自然滚动时，把 turn 的最后一个角度写在落地时刻，之后只改 path。提示“turn 与自动滚动叠加”时检查对应帧，只有确实需要额外转动或滑动才保留两者。

- 有固定轮轴、沿直线滚动。给主体加 `"rollAxis":"y"`（按原始模型的轴向选 x、y 或 z）。自动把该轴横放到与第一段行进方向垂直的位置，用缩放后网格到轴的最远距离作为半径。勿再手动放倒。凸出件影响测量时加正数 rollRadius 指定接触半径。
- 可向任意方向滚动。直接给主体加 `"rollRadius":0.5`，按实际尺寸填缩放后的半径。只想平移或手工控制转角时，两项都省略。

## 调整与交付

- 先读命令输出的 subjectMotion，逐项对照用户要求。travel 是水平路程，rotationDeg 是各帧间转过的角度之和，clearance 是网格最低点相对 groundY 或 on 指定顶面的范围，landings 是从离地回到地面的帧号。预览只估算抽中的帧，成片检查每个主帧。往返动作也会累计。机位绕行不能产生主体转角。
- 非滚动主体的 peakTilt 给出原模型 X、Z 四个端点中下倾角度最大的一端、帧号，以及这一端在画面上相对物体中心的方向。看对应帧，确认想要压低的部件确实往下。endAzimuth 是最后一帧相机相对物体的水平角。想让原模型 +Z 面最后正对镜头，可把最后的 Y 转角调到与机位方位角相同，再看图核实。
- 多物体同时出镜时，leftRank 和 nearRank 分别是主体中心在画面中从左到右、从近到远的名次范围，按相机视角计算。第一名写作 [1,1]，名次有变化时范围会扩大。前后顺序不符时，检查 path 的 X、Z 和机位角度。
- 若有 supportRise，查看提示的帧。它是沿主体中心竖直向下检测到的布景高于物体底部的最大距离。台面太高时按这个量降低布景，或用实际支撑面高度设置 groundY。空心物件可能包住其他物体，先看图确认。
- 要求移动而 travel 为 0，补 path。要求转向、倾斜而 rotationDeg 为 0，补 turn。检查方向和先后顺序还要看图。定稿前确认没有把调机位用的静止姿态留在工程里。
- 看 `review-*.jpg` 和动作帧。预览会抽查轨迹关键帧。接触时刻尽量用整帧（帧号除以帧率），重要时刻可在 film.json 顶层指定 `"keyframes":[0.5,1.2]`。后续改生成的 film.json，不重复 init。scene.js 和 lib/motion.js 由插件提供。
- review.json 的 subjectSizes 按 XYZ 给出原始尺寸与缩放后的尺寸。见 rollRadius 提示时核对轮轴、接触半径和转动方向。bounds overlap 是两个主体的外接框重叠，不能据此断定碰撞。看提示时刻的实际画面，检查错身顺序和遮挡，需要时调整路径、离地高度和时刻。
- 普通镜头看过成片后，只改有实质缺陷的字段，再用 make 导出。下列自写造型与分步命令只在上面的入口不能满足要求时使用。

## 扩展布景、手写几何与电影版

- 优先改 film.json 的 lighting。需要额外布景时，在 `lib/design.js` 的 `export async function decorate(ctx,{sun,rim,ground})` 里往 ctx.scene 添加背景和参照物。已有地面 ground，勿在同一高度叠面。保留灯光和地面的引用。
- 自建支撑物时把顶面放到 groundY 高度。若希望看到下方结构，在 decorate 里把默认地面挪低或隐藏。见 check groundY 提示时，检查布景是否穿进主体。这个提示只沿主体中心向下取样，空心部件可能正常套合，需看图判断。
- 自建主体先用 parts。已有部件难以表达的细节写在一个本地 design.js，和计划一起执行 `three.py make plan.json --design design.js --out output/name.mp4 --archive`。不自动读取同名文件。仅显式传入可信的自写模块，工程内保存为 lib/design.js，无需修改 motion.js 或添加 scene.js。`export async function build(ctx,spec)` 按 spec.id 返回新建的 Mesh 或 Group，不加入场景。`const T=ctx.THREE`，贴图用 `await ctx.studio.maps({color:"颜色.jpg",normal:"法线.jpg",roughness:"粗糙度.jpg"})`，文件相对 media/，见 [材质](materials.md)。模型条目直接加载 GLB，不调用 build。其他条目先调用已有的 build，返回网格或组即采用该造型，不影响动作、镜头和接地。不想改的条目直接 return，按原 parts 搭建。
- 同一物体有多种材质，优先分成几个 Mesh。若给一个 Mesh 传材质数组，几何体必须有对应的面分组 groups。没有分组时该网格不会显示。
- 只有自写曲线才能表达形状时，先核对采样点的范围和相邻间距。周期曲线的每个周期都要有足够多的采样，相位相同的点无法画出弧度。看不到细节时优先核对网格的实际宽高和遮挡，再调材质。
- 造型函数专用的贴图先在计划中声明，如 `"materials":{"finish":{"maps":{"color":"漆面.jpg","roughness":"粗糙度.jpg"}}}`。传入 --design 时一起复制。函数里用 `await ctx.studio.maps(ctx.film.materials.finish.maps)`。素材在其他目录时加 --assets 目录。所有路径相对素材根目录，不递归搜索。
- 手写造型的精细版仍能直接 `make shot --out output/name.mp4 --archive`。电影版用 `"$BOX_AGENT_PYTHON" scripts/three.py preview shot --out shot/look-01` 完整预览，按 [验收说明](review.md) 检查报告和图片。修正后换新编号重试。电影版看全图、填 visual.json，并在下面的 render 追加 `--review shot/look-01`。
- `"$BOX_AGENT_PYTHON" scripts/three.py render shot --out shot/movie-01`。长任务放后台，检查退出状态、review.json 和全部解码拼图。render 已经检查视频规格和逐帧解码，图中没有疑点就直接交付 shot/movie-01/video.mp4 和所需工程。用户指定文件名时复制成片到指定路径。保留本次渲染的文件，按 projectFiles [归档](package.md)。声音、切镜和其他档位见 [三维视频](three.md)。
