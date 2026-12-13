---
name: hyperframes-video
description: HyperFrames MP4/GIF videos; motion graphics; explainer clips; 视频、短片、动图、动画成片。
keywords: [video, videos, animation, mp4, gif, hyperframes, motion-graphics, explainer-clip, 视频, 动画, 短片, 动图, 成片, 宣传片, 动效, 剪辑, clip]
related_skills: [html-templates, hyperframes-video-director]
---

# HyperFrames Video

制作、剪辑或重做视频，先用 `get_skill("hyperframes-video-director")` 读取随插件安装的导演技能。按内容选方法，只读所选方法缺少的说明。导演技能不可用时继续用现有工具。禁止使用生视频模型。保留原件，按用户指定的路径或当前任务目录交付。

- 现有视频优先剪辑原素材。自绘动画可直接用导演的 `scripts/render.py --scene`，不依赖 HTML 模板。只为成片绘制画面或制作声音时，直接实现内容。
- 自建 HyperFrames HTML 或录制已有网页时，读 [宿主合成与录制约定](references/authoring.md)。保真录制原页面。自建合成严格渲染，Canvas 需在注册的 GSAP 时间轴更新时同步绘制，仅用 `seekHyperframes` 预览回调可能导出静帧。
- 使用宿主提供的 Python、Node、FFmpeg 和浏览器，禁用临时安装、全局 CLI 和 npx。检查实际成片，避免把静帧、预览或失败的导出当成完成。
