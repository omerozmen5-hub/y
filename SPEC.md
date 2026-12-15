# ytauto — architecture contract (all modules MUST follow this)

Fully automated faceless YouTube channel (English): AI picks a topic, writes the
script, voices it, finds stock footage, renders the video with burned-in
captions, makes a thumbnail and uploads it. Runs on GitHub Actions on a cron.

Python 3.11+ (tested on 3.13). Package lives in `src/ytauto/`, run with
`python -m ytauto ...` with `PYTHONPATH=src` (or `pip install -e .`).
Every module uses `logging.getLogger(__name__)`; never `print` except in `cli.py`.

## Formats
- `long`: 1920x1080, 30 fps, ~6-9 min narration (config `long.target_words`).
- `short`: 1080x1920, 30 fps, MUST be <= 58 s total (config `short.max_seconds`).
  Title gets `#Shorts` appended if not present. No custom thumbnail upload for shorts.

## Pipeline (src/ytauto/pipeline.py :: run(fmt, cfg, dry_run) -> RunResult)
1. `history.History.load(path)` → recent titles/topics to avoid.
2. `llm.ScriptWriter(cfg).write(fmt, avoid=history.recent_topics(60))` → `VideoScript`.
3. `tts.synthesize(script, fmt, cfg, workdir)` → `Narration` (one mp3 per scene + word timings).
4. `media.fetch_scene_media(script, narration, fmt, cfg, workdir)` → `list[SceneMedia]`.
5. `subtitles.build_ass(narration, fmt, cfg, out_path)` → path to .ass.
6. `render.render_video(narration, media, ass_path, fmt, cfg, out_path)` → mp4 path.
7. `thumbnail.make_thumbnail(script, media, cfg, out_path)` → jpg (long only).
8. `uploader.YouTubeUploader(cfg).upload(video, thumb, script, fmt)` → video id
   (skipped on `dry_run`).
9. `history.add(...)`, `history.save()`; write `RunResult` JSON to `output/`.

## Shared types — src/ytauto/models.py (already written, do not change field names)
See file. Key: `VideoScript`, `Scene`, `Narration`, `SceneAudio`, `WordTiming`,
`SceneMedia`, `RunResult`, `Format = Literal["long","short"]`.

## Config — src/ytauto/config.py (already written)
`Config.load(path="config.yaml")` → pydantic model; secrets from env:
`ANTHROPIC_API_KEY`, `PIXABAY_API_KEY`, `PEXELS_API_KEY`, `YT_CLIENT_ID`,
`YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN`. Access as `cfg.secrets.pixabay_api_key`,
`cfg.secrets.pexels_api_key` etc. (may be None; `cfg.secrets.stock_api_key(provider)`).
`cfg.media`: `providers` (stock footage sites in order of preference, default
`["pixabay", "pexels"]`; a site is used only when its key is set), `cache_dir`
(default `.cache/stock`, resolved against the config file's folder by the CLI) and
`cache_ttl_hours` (default 24; 0 disables the search response cache).

## External services
- Claude API (`anthropic` SDK >= 2.x): model `cfg.llm.model` (default
  `claude-opus-5-5`), `client.beta.messages.create(..., betas=["server-side-fallback-2026-07-01"],
  fallbacks="default", thinking={"type":"adaptive"}, output_config={"effort": cfg.llm.effort,
  "format": {"type":"json_schema","schema": ...}})`. Check `stop_reason`
  (`refusal`, `max_tokens`) before reading; JSON is the first `text` block; validate with pydantic.
  Do NOT send temperature/top_p, do NOT use budget_tokens, do NOT prefill.
- edge-tts 7.x: `edge_tts.Communicate(text, voice, rate=..., boundary="WordBoundary")`,
  iterate `stream()`; chunks `{"type":"audio","data":bytes}` and
  `{"type":"WordBoundary","offset":int(100ns),"duration":int(100ns),"text":str}`.
- Stock footage (`media.py`), providers tried in `cfg.media.providers` order per scene:
  videos of each provider (all search terms), then photos of each provider, then a
  generated animated gradient clip (ffmpeg lavfi), so the pipeline NEVER fails for lack
  of footage (also when no provider has a key).
  - Pixabay API (primary; free key): `GET https://pixabay.com/api/videos/` and
    `GET https://pixabay.com/api/` (photos), key in the query string (`key=`, so URLs
    are redacted from every log line and error message), `safesearch=true`. Videos have
    no orientation filter: renditions `large`/`medium`/`small`/`tiny` (empty URL or
    size 0 = missing); the smallest one that fills the frame is used. Photos:
    `largeImageURL` (max 1280 px), `orientation=horizontal|vertical`. Invalid key →
    HTTP 400 `[ERROR 400] ... key ...`. Rate limit 100 requests / 60 s
    (`X-RateLimit-Remaining`, `X-RateLimit-Reset` in seconds; 429 when exceeded).
    Terms: cache responses for 24 hours (on-disk cache in `cfg.media.cache_dir`, kept
    between workflow runs with actions/cache), download files (no hotlinking). Photo
    links (`largeImageURL`) are temporary, so cached photo searches are reused for at
    most 23 hours.
  - Pexels API: `GET https://api.pexels.com/videos/search` and `/v1/search`, header
    `Authorization: <key>`. Pexels paused issuing new API keys (2026-09-30); an existing
    key keeps working.
  - Credits ("Video by X on Pixabay: <page URL>") go into the YouTube description,
    headed by links to the providers used.
- YouTube Data API v3 via google-api-python-client, OAuth refresh token
  (scope `https://www.googleapis.com/auth/youtube.upload` +
  `https://www.googleapis.com/auth/youtube`), resumable upload, then
  `thumbnails().set` (long only, failures are warnings). `status`:
  `privacyStatus` from config, `selfDeclaredMadeForKids: false`,
  `containsSyntheticMedia: true` (AI disclosure). Quota: insert = 1600 units.
- ffmpeg/ffprobe via `subprocess.run([...], check=True)` (list args, never shell=True).
  Helper `ytauto.ffmpeg_utils` (render agent owns it): `run_ffmpeg(args)`, `probe_duration(path)`.

## Persistence
`data/history.json` committed back to the repo by the GitHub workflow.
Outputs go to `output/<run_id>/` (gitignored, uploaded as workflow artifact).
Stock search responses are cached in `.cache/stock/` (gitignored; restored and saved
by the workflow with actions/cache so the 24-hour cache spans runs).

## Testing
`pytest` in `tests/`, fully offline: mock Claude, edge-tts, Pixabay, Pexels and YouTube.
Rendering is tested for real with ffmpeg using lavfi-generated media and
silent/sine audio (`tests/conftest.py` provides fixtures).
