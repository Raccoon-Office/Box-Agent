# 图文相册与幻灯片

用于用户指定的相册、逐页图文或静态作品展示。需要观看动作过程时，用独立绘制或剪辑。选图、排序、设每页停留时间，以读完内容为准。若要求原图静止，直接按时间切换原图，跳过下方动效模板。

1. 先用指定图片。需要生图时按成片画幅构图，统一画风和光线，给文字及推近留边，画中文字另排。没有图片也可按设计用 colors 和 glyph 做文字页。
2. 把本技能的 `assets/slides.js` 复制为 `film/film.js`。在 `film/scene.json` 填素材、时刻和 options。转场由事件定位，音效可省略。按独立绘制路线预览、导出和归档。
3. 看每页入场后的画面和转场中点，核对主体、裁切、文字、透明边缘。检查不同画幅时尤其要看最大缩放处。

```json
{"width":1920,"height":1080,"fps":30,"duration":15,"script":"film.js",
 "images":{"p1":"media/p1.png","p2":"media/p2.png","p3":"media/p3.png","p4":"media/p4.png"},
 "events":[{"id":"bed","time":0,"sound":"pad","hz":220,"db":-22,"duration":15},
   {"id":"s2","time":3.6,"sound":"sweep","db":-14},{"id":"s3","time":7.2,"sound":"sweep","db":-14},
   {"id":"s4","time":10.8,"sound":"sweep","db":-14}],
 "options":{"particles":"sparks","slides":[
   {"image":"p1","kicker":"清晨","title":"一座城醒来","subtitle":"第一缕光落在老街","mark":"清晨"},
   {"image":"p2","event":"s2","transition":"wipe","kicker":"午后","title":"巷口的茶","mark":"午后","focus":[0.3,0.4]},
   {"image":"p3","event":"s3","transition":"zoom","kicker":"傍晚","title":"灯一盏盏亮起","mark":"傍晚","align":"right"},
   {"image":"p4","event":"s4","transition":"push","title":"明天见","subtitle":"愿你常回来","align":"center","mark":"夜"}]}}
```

- 每页选填 image、event、kicker、title、subtitle、mark（进度节点）、align（left、center、right）、transition（fade、wipe、zoom、push）、colors 和 glyph。第一页从 0 开始。
- 横竖方向不同时默认完整保留原图（`fit: "contain"`），否则铺满（`"cover"`）。可逐页指定 fit、focus（0 至 1 的横纵位置）和 zoom（起止倍率）。需保留边缘内容时用 contain。
- 全片可设 fade（转场秒数，默认 0.8）、transition、color、ink、shade（#rrggbb 底色）、particles（sparks、snow、petals、none）、thread（是否显示进度线）。
