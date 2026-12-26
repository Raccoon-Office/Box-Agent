# 剪辑本地镜头

把图片、拍摄或录屏片段、已渲染的分层动效和三维镜头放进同一个工程。按剪辑顺序写 `timeline.json`。下面把动态片头、静图和视频接成 8 秒的片子。替换为工程里的实际素材。没有的图层和音轨直接省略。

```json
{
  "width": 1920, "height": 1080, "fps": 30,
  "shots": [
    {"duration": 2, "background":"#103246", "layers":[
      {"type":"text","text":"海风吹过的早晨","x":144,"y":[520,440],"w":1600,"h":200,"size":112,"move":0.65,"fadeIn":0.3},
      {"type":"rect","x":144,"y":680,"w":302,"h":8,"color":"#f0bc7f","reveal":0.8}
    ]},
    {"file": "media/海湾.jpg", "duration": 2, "zoom": [1, 1.06]},
    {"file": "clips/帆船.mp4", "in": 1, "duration": 4, "fit": "cover", "db": -4}
  ],
  "overlays": [
    {"start": 2.4, "duration": 2.3, "fadeIn": 0.2, "fadeOut": 0.3, "layers":[
      {"type":"text","text":"海湾 · 清晨","x":125,"y":811,"w":960,"h":110,"size":58,"shadow":"#001225"}
    ]}
  ],
  "audio": [
    {"file": "media/配乐.wav", "role": "music", "db": -14, "fadeIn": 0.3, "fadeOut": 0.6},
    {"file": "media/讲解.wav", "role": "voice", "start": 2.2}
  ],
  "review": [1.2, 4.8]
}
```

- 路径从工程目录算起，使用相对路径。宽高为偶数，帧率为 1 到 120 的整数。所有时间以秒计。镜头按累计时长对齐到最近一帧，硬切衔接。要定制转场，先把它做成短片段再插入。
- 每个镜头必须给 duration，再从 file 和 layers 中选一种。layers 直接按 [分层动效](motion.md) 的图层结构填写，只写图层数组，不重复写整份场景。视频支持 MP4、MOV、M4V、WebM、MKV、AVI，in 从源片播放起点算，默认从头开始。原声晚于画面时保留开头的静音，画面晚于声音时用首帧补齐。原片单独作旁白时也用同一时间起点。保留第一条声音轨，`"mute": true` 可静音。默认 cover 居中裁满画面，contain 保留完整画面，空余处补黑边。竖屏先检查主体和文字有无裁切。
- 静图可用 JPG、PNG、WebP。静图专用的 zoom 为起止倍率，默认 [1,1]，从大到小可拉远。只在场景适合时轻推或拉远。人物、车轮、海浪等独立运动要事先做好。
- overlays 每项用 file 指向等比例透明 PNG，或用 layers 绘制静态透明图层，按数组顺序叠放。图层里不要写位移动画或时间参数。start 为全片起点，duration 为持续时间，可跨镜头。fadeIn、fadeOut 控制渐显渐隐。
- 常规字幕优先用上例的 overlays → layers → text。文字在框内垂直居中。先看整帧划定可用区域，保证 x+w 和 y+h 都在画幅内。空间只够一行时缩短句子，先预览最长的一句，再按正常速度检查能否读完。
- 合成时会提醒哪些叠加层的边缘有密集笔画或纹理。查看对应透明图和成片，检查最外一行或一列的文字是否完整。若已被裁切，移入画面或重新绘制。刻意贴边的纹理可以保留。提示只检测边缘的连续明暗或透明度变化，不能识别文字或保证字幕完整。
- 声音可用 WAV、MP3、M4A、AAC、FLAC、OGG 或视频内的第一条声音轨。audio 的 role 可用 music、voice、effect。start 是全片落点，in 是音源内的起点。duration 省略时播到音源或成片先结束的一方，短音源不自动循环。db 调节增益，默认 0，负值降低音量。fadeIn、fadeOut 合计不超过实际播放时长。
- 合成器按 48 kHz 混音。首次混音时用独立脉冲实测当前 FFmpeg 的限幅器延迟，自动补齐尾部并对齐开头。校准声不会进入影片。按事件时间设置 start 即可，导出后仍需复核画面与声音是否同步。

保留同期声时，先用原片做一版，省略 mute 和重复的音轨。源片中的事件时间减去 in，再加镜头在成片中的开始时间，就是应复核的时刻。单独解码的裸音频可能丢失开头的静音，用它检查时要还原相对于源片的起点。

查看 `review.json` 的 `soundAfterSilence`。它记录音量连续至少 0.1 秒低于 −40 dB 后重新响起的时刻，单位为成片秒数。对照这些时刻附近的动作帧，试听确认。已有清晰的独立音效和对应动作时，无需再编写波形匹配脚本。连续人声、背景声、弱起音可能没有明显间隔。字段缺失时表示环境不支持该测量。

## 从草案到交付

- 制作素材前可用 [分镜草案](shots.md) 的 intent 和 `produce.py film --plan` 复看重点、重复内容和关键细节的播放尺寸。正式渲染保留 intent 即可，at 是镜内时间，用于挑选总览代表帧。
- 快剪可在顶层写 `"pace":"fast"`，报告给出镜长提示。末镜有意停留可在该镜写 `"allowHold":true`。顶层 review 是按照全片秒数列出的时刻，检查图会同时包含前后各一帧。
- 以下命令分别对应试片、普通导出和附加动作检查的导出，按需选用。使用新目录，脚本路径换成技能实际位置。试片略去全片叠加和外部音轨。检查每条命令的退出码，不拼接 tail 或 true。

```sh
"$BOX_AGENT_PYTHON" scripts/produce.py film --shot 2 --out film/test-01
"$BOX_AGENT_PYTHON" scripts/produce.py film --out film/movie-01
"$BOX_AGENT_PYTHON" scripts/produce.py film --out film/movie-02 --motion motion.json --tracks tracks.json
```

- [运动计划](motion-check.md) 与坐标用相对 film 的路径，时间和帧号对应此次导出。无需位置测量时省略 --tracks。只验证指定镜头的遮挡时可直接用 motion_check.py 检查该镜与同长度对照片，避免重渲全片。
- 查看 review.json、overview-*.jpg、review-*.jpg 及按需生成的 motion/，按 [成片验收](finish.md) 复查。video.mp4 为 H.264 和 AAC 立体声。设 music 时另存去掉配乐的 effects.mp4。没有声音来源时输出静音轨。失败时保留的 unverified 文件用于定位问题。
