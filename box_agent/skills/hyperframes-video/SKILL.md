---
name: hyperframes-video
description: 用 HyperFrames 编排 HTML 动画和 GSAP 时间轴，录制页面动效，渲染 MP4 视频或 GIF 动图。
keywords: [video, videos, animation, mp4, gif, hyperframes, gsap, timeline, motion-graphics, explainer-clip, 视频, 动画, 短片, 动图, 成片, 宣传片, 动效, 剪辑, clip, 时间轴]
related_skills: [html-templates, hyperframes-video-director]
---

# HyperFrames Video

按用户指定的工具、素材和规格制作。需要设计镜头、剪辑、配音或检查成片时，可直接读取 `get_skill("hyperframes-video-director")`。只分析视频或讨论方案时无需启动渲染。

仅自建 HyperFrames HTML 或保真录制网页时看 `references/authoring.md`。自建合成严格渲染，Canvas 随注册的 GSAP 时间轴同步绘制，单靠 seekHyperframes 预览回调可能导出静帧。

写入长文件时，按 `write_file` 返回的 `next_chunk_index` 用 `append_file` 续写。文件写完再预览或渲染。

缺少导演技能时用现有工具继续。保留原件，禁止生视频模型，交付前查看实际成片。
