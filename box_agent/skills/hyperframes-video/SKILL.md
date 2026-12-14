---
name: hyperframes-video
description: HyperFrames MP4/GIF videos; motion graphics; explainer clips; 视频、短片、动图、动画成片。
keywords: [video, videos, animation, mp4, gif, hyperframes, motion-graphics, explainer-clip, 视频, 动画, 短片, 动图, 成片, 宣传片, 动效, 剪辑, clip]
related_skills: [html-templates, hyperframes-video-director]
---

# HyperFrames Video

制作或剪辑成片时使用随插件安装的 `hyperframes-video-director`。未读时用 `get_skill("hyperframes-video-director")`，已收到正文就按其中与任务相符的一条路径动手。缺少导演技能时用现有工具继续。禁止使用生视频模型，保留原件。

- 现有视频先看素材，自绘动画直接写工程。使用宿主的 Python、Node、FFmpeg 和浏览器，不临时安装或调用全局 CLI、npx。
- 仅在自建 HyperFrames HTML 或保真录制网页时参考 `references/authoring.md`。自建合成严格渲染，Canvas 在注册的 GSAP 时间轴更新时同步绘制，仅用 seekHyperframes 预览回调可能导出静帧。
- 交付前看实际成片，预览不替代验收。
