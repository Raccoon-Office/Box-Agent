---
name: hyperframes-video
description: HyperFrames 动画编排与页面录制，支持离线 3D 动画、GLB 模型、材质贴图与自动跟拍，HTML 动画和 GSAP 动效可渲染为 MP4 视频或 GIF 动图。
keywords: [video, videos, animation, mp4, gif, hyperframes, gsap, motion-graphics, explainer-clip, 视频, 动画, 短片, 动图, 成片, 宣传片, 动效, 剪辑, clip, clips]
related_skills: [html-templates, hyperframes-video-director]
---

# HyperFrames Video

按用户指定的工具、素材和规格制作。制作三维动画、设计镜头、剪辑、配音或检查成片时，读取 `get_skill("hyperframes-video-director")`。只分析视频或讨论方案时无需启动渲染。

3D 由导演技能内置的 Three.js 离线渲染。支持自建模型、GLB 附件、真实贴图、物体动作和相机编排。普通三维新片加载导演技能后，直接按「三维动作」写 plan.json，运行 three.py make，再一次看完拼图。自建物件用 parts 组合，导入模型用 model。运动和取景交给动作表。命令会生成并校验 MP4 和所需工程包。无需依次读取指南、写脚本或另行打包。

仅自建 HyperFrames HTML 或保真录制网页时看 `references/authoring.md`。自建合成严格渲染，Canvas 随注册的 GSAP 时间轴同步绘制，单靠 seekHyperframes 预览回调可能导出静帧。

写入长文件时，按 `write_file` 返回的 `next_chunk_index` 用 `append_file` 续写。文件写完再预览或渲染。

缺少导演技能时用现有工具继续。保留原件，禁止生视频模型，交付前查看实际成片。
