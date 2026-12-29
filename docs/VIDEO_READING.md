# Built-in video reading

`read_video` is registered by shared workspace-tool setup for CLI, ACP and SDK
sessions, including sessions without Bash or Jupyter. It reads local files and
reuses `inspect_images` for visual understanding. It does not change the source
video. Remote video URLs and native video-model APIs are outside this version.

The default limit is five concurrent `read_video` calls per tool group.
Set `tool_limits.read_video.concurrency` independently of
`tool_limits.inspect_images.concurrency`. A video uses one video slot throughout
decoding and frame analysis. Both tools also count toward `max_parallel_tools`.

```json
{
  "path": "recording.mp4",
  "instruction": "Explain the failed operation and cite timestamps.",
  "start_seconds": 30,
  "end_seconds": 60
}
```

- Times are seconds from the start of the original video; the end is exclusive.
- The default range covers the video from the start. Each page samples six
  frames by default. `frame_count` accepts 1–6.
- Each call covers at most 600 seconds. Longer requested ranges return
  `has_more: true` and `next_start_seconds`; continue with that start and the
  original requested end. One page is not a full-video review.
- Frames are sampled at equal intervals and labeled with decoder timestamps.
  If a sample is after the last frame's timestamp, the frame still displayed at
  that sample is used; `sample_seconds` distinguishes the sample from its earlier
  frame timestamp (which may precede the requested start).
  Sampling may miss rapid events or small text. Reread a narrower interval for
  details. The tool does not claim continuous video coverage.
- `read_video` accepts an optional `strategy`. Native frames follow the session's
  image retention policy. Proxy analysis returns written findings and follows the
  session's thinking setting. By default, the runtime delivers frames natively
  when the main model declares image input support and uses the configured vision
  proxy otherwise.
- This version runs in the main session. Sub-agent delegation is rejected until
  native image delivery can be bound to the child model rather than the parent.

## Runtime

The tool needs ffmpeg and ffprobe. Discovery order for each executable is
`BOX_AGENT_FFMPEG_PATH` / `BOX_AGENT_FFPROBE_PATH`, the desktop's
`HYPERFRAMES_FFMPEG_PATH` / `HYPERFRAMES_FFPROBE_PATH`, then `PATH`. It does not
install or download binaries. A missing runtime returns
`VIDEO_RUNTIME_UNAVAILABLE`. Existing host media-runtime provisioning can supply
the binaries; standalone installations must supply them themselves.
The desktop HyperFrames video plugin includes both binaries. Frame extraction
supports its FFmpeg 4.4 build as well as newer FFmpeg versions; Homebrew is not
required when the host supplies the plugin paths.

Missing binaries return a failed `runtime_component_required` result (schema
version 1, `component_id: "video"`) alongside `VIDEO_RUNTIME_UNAVAILABLE`.
Hosts can map that component ID to their trusted installer, offer installation,
then retry the original request after refreshing the runtime environment. The
result never supplies download URLs or shell commands. Invalid explicit
`BOX_AGENT_FFMPEG_PATH` / `BOX_AGENT_FFPROBE_PATH` overrides remain configuration
errors without an installation action, since installing a plugin cannot repair
those overrides.

## Results, failures and retention

`read_video` only analyzes frames. It does not extract audio or contact a
speech service. Desktop speech recognition is reserved for voice input.
Old calls with a boolean `transcribe` flag still work, but the flag is ignored.
`has_audio` reports metadata only. `audio.status` is `disabled` for a video with
an audio track and `no_audio` otherwise. Visual analysis must succeed for the
tool to succeed. Check `visual.status` for `native_frames`, `analyzed` or
`unavailable`.

Source reads, including cache hits, use existing filesystem permission checks.
Files are limited to 2 GiB; supported containers include MP4/MOV, MKV/WebM, AVI,
FLV, MPEG/TS and OGV. Decoding uses local-only protocols and a container allowlist,
bounded output and timeouts. Cancellation reaps decoders.

The session caches at most three preparations, keyed by resolved path, file
identity/version, range and frame count. Model analysis is not cached.
Temporary frames are removed after eviction once in-flight reads finish, and
on session scratch cleanup. Full results retain the visual findings. Model
context is bounded to 24,000 characters and marks omissions with
`model_context_truncated` and a shorter-range continuation hint.
Durable image bytes/references follow the existing image-store contract.

## Verification

```bash
uv run --no-sync pytest -q tests/test_video_tool.py tests/test_tool_engine_compatibility.py
```

The tests cover real frame extraction when ffmpeg and ffprobe are available,
native and proxy vision, permissions, pagination, cache invalidation,
cancellation and legacy calls with speech configuration present.
