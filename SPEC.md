# ytauto — architecture contract (all modules MUST follow this)

Fully automated faceless YouTube channel (English): AI picks a topic, writes the
script, voices it, finds stock footage, renders the video with burned-in
captions, makes a thumbnail and uploads it. Runs on GitHub Actions on a cron.

Python 3.11+ (tested on 3.13). Package lives in `src/ytauto/`, run with
`python -m ytauto ...` with `PYTHONPATH=src` (or `pip install -e .`).
Every module uses `logging.getLogger(__name__)`; never `print` except in `cli.py`.

Cost: with the default config every service is used on its free tier, so a run costs
nothing: Google Gemini (free tier, scripts), edge-tts (voice), Pixabay/Pexels (footage),
YouTube Data API (upload) and GitHub Actions. Claude is the only paid service and is
opt-in: it is used only when `config.yaml` lists `anthropic` in `llm.providers` (the
default is `["gemini"]`) AND it has credentials. Never require billing.

## Formats
- `long`: 1920x1080, 30 fps, ~6-9 min narration (config `long.target_words`).
- `short`: 1080x1920, 30 fps, MUST be <= 58 s total (config `short.max_seconds`).
  Title gets `#Shorts` appended if not present. No custom thumbnail upload for shorts.

## Pipeline (src/ytauto/pipeline.py :: run(fmt, cfg, dry_run) -> RunResult)
1. `history.History.load(path)` → recent titles/topics to avoid.
2. `llm.ScriptWriter(cfg).write(fmt, avoid=history.recent_topics(60))` → `VideoScript`
   (the providers of `cfg.llm.providers` in order: by default Gemini alone; Claude only as
   an opt-in paid fallback). `RunResult.script_writer` is `ScriptAnswer.describe()` of the
   answer used (e.g. `"Gemini (gemini-4-hydrogen), free"`), `RunResult.script_paid` is true
   when any answer of the run came from a paid provider.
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
`GEMINI_API_KEY` (free; needed by the default config), `ANTHROPIC_API_KEY` (optional,
paid), `PIXABAY_API_KEY`, `PEXELS_API_KEY`, `YT_CLIENT_ID`, `YT_CLIENT_SECRET`,
`YT_REFRESH_TOKEN`. Access as `cfg.secrets.gemini_api_key`, `cfg.secrets.pixabay_api_key`
etc. (may be None; whitespace and invisible characters (Unicode category C*, e.g. line
breaks or U+200B) are removed from every secret, and empty values count as unset;
`cfg.secrets.llm_api_key(provider)`, `cfg.secrets.stock_api_key(provider)`).
`cfg.llm` (script writers):
- `providers`: tried in order, default `["gemini"]` (allowed names: `gemini`,
  `anthropic`; at least one). Claude (paid) is opt-in: it is used only when listed here;
  the old flat keys (`llm.model`, ...) do not add it. A provider is used only when it has credentials
  (Gemini: `GEMINI_API_KEY`; Claude: `ANTHROPIC_API_KEY` or credentials the Anthropic
  SDK finds itself, e.g. `ant auth login` locally). No usable provider → `MissingApiKeyError`.
- `gemini`: `models` (tried in order, default `["gemini-4-hydrogen", "gemini-3.8-flash",
  "gemini-3.5-flash-lite"]`; a `models/` prefix is stripped), `max_output_tokens`
  (default 32768, 1024..32768 = `MAX_GEMINI_OUTPUT_TOKENS`: a non-streaming
  `generateContent` answer is capped at 32768 output tokens, so more has no effect).
- `anthropic`: `model` (default `claude-opus-5-5`), `effort` (`low|medium|high|xhigh|max`,
  default `high`), `max_tokens` (default 32000). The old flat keys `llm.model`,
  `llm.effort`, `llm.max_tokens` are still accepted as these settings (a value in
  `llm.anthropic` wins).
`cfg.media`: `providers` (stock footage sites in order of preference, default
`["pixabay", "pexels"]`; a site is used only when its key is set), `cache_dir`
(default `.cache/stock`, resolved against the config file's folder by the CLI) and
`cache_ttl_hours` (default 24; 0 disables the search response cache).

## External services
- Script writers (`llm.py` `ScriptWriter`, providers implement `llm_base.LLMProvider`):
  every provider gets the same system prompt, user prompt and JSON schema
  (`LLMRequest`) and returns raw text (`LLMResponse`); `ScriptWriter` parses and
  validates it with pydantic and retries (at most `MAX_ATTEMPTS` = 3) with a note
  describing the problem. A provider that fails (`ScriptError`) hands over to the next
  one in `cfg.llm.providers`; if all fail, `LLMProvidersFailed` lists every reason.
  Every provider has `paid: bool` (Gemini False, Claude True). An error with
  `blocks_paid_fallback = True` (`GeminiAuthError`, `GeminiLocationError`,
  `GeminiNoFreeQuota`: problems that need fixing, not waiting) is never handed to a paid
  provider: paying for every video until it is fixed is not a fix. A used-up daily quota
  (`GeminiQuotaExhausted`) or a server problem may still fall back to an opted-in Claude.
  `ScriptWriter.answers` records every answer as `ScriptAnswer(provider, model, paid)`; a
  paid answer is logged as a WARNING ("This answer was written by ..."), and `ytauto run`
  then prints a `::warning title=Paid script::` annotation on GitHub (`WARNING: ...`
  elsewhere), adds a "Script written by" row and a `[!WARNING]` block to the step summary
  and writes `script_writer` / `script_paid` to `$GITHUB_OUTPUT`.
  Errors marked `user_facing` (missing key, rejected key, quota used up) are logged by
  the pipeline without a traceback. GitHub Models is retired (2026-07-30): never use it.
- Google Gemini API (`gemini.py`, plain `requests`, no SDK), free tier:
  `POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`,
  key ONLY in the `x-goog-api-key` header (never in a URL), timeout (10, min(600, time
  left before the deadline)) s. The key is cleaned first (`clean_api_key`: whitespace and
  Unicode C* characters removed anywhere); anything left outside printable ASCII
  `!`..`~`, or a header error from `requests` (`InvalidHeader`, `UnicodeError`), is a
  `GeminiAuthError` that never contains the key. `redact()` also hides the `repr()` form
  of the key and each whitespace/control-separated piece of 4+ characters. Body:
  `systemInstruction`, `contents` (one user turn), `generationConfig` with
  `responseMimeType: "application/json"`, `responseJsonSchema` (the pydantic schema
  reduced to the keywords Gemini supports), `maxOutputTokens` (=
  `cfg.llm.gemini.max_output_tokens`) and `thinkingConfig.thinkingLevel` (`"MEDIUM"`
  for long scripts on `gemini-4-hydrogen`, otherwise `"LOW"`; a 400 that rejects it is
  retried once without `thinkingConfig`). Do NOT send temperature/topP/topK. Answer:
  text parts of `candidates[0].content.parts` without `thought: true` parts;
  `finishReason` `STOP` = done, `MAX_TOKENS` = truncated (next model), anything else or
  `promptFeedback.blockReason` = blocked (one retry with a note, then the next model).
  `usageMetadata` and `modelVersion` are logged. Errors (google.rpc.Status body):
  400 `API_KEY_INVALID`/401/403 → `GeminiAuthError` (stop, no other model; message
  says to create a new free key at https://aistudio.google.com/apikey); 400
  `FAILED_PRECONDITION` → `GeminiLocationError` (free tier not available in the
  runner's region); 404 → model skipped for the rest of the run; 429 with `limit: 0` or
  a `PerDay`/`Daily` quota id or a `RetryInfo.retryDelay` > 300 s → model done for the
  run, next model; other 429 → wait `retryDelay` (default 30 s, at most 90 s, +1 s, at
  most 2 waits per model); 408/500/502/503/504 and network errors → backoff 2, 4, 8 s
  (4 tries) then the next model, but a failure that took more than
  `SLOW_FAILURE_SECONDS` = 60 s (e.g. a slow 504) is not retried on the same model (next
  model at once); read timeout → next model. Deadline: one `generate()` call takes at
  most `GENERATE_DEADLINE_SECONDS` = 25 min across all models, retries and waits (no
  request is started with less than `MIN_REQUEST_SECONDS` = 60 s left, no wait that would
  leave less; the read timeout is capped at the time left); when it is reached →
  `GeminiModelsFailed` "Gemini did not finish the script within 25 minutes" (the next
  scheduled run tries again). Every model out of its daily free quota (some may be
  `limit: 0`) → `GeminiQuotaExhausted` (the next scheduled run tries again; the daily
  quota resets at midnight Pacific time; the message names the `limit: 0` models, which
  can be removed from the list). `limit: 0` on EVERY model → `GeminiNoFreeQuota` (a
  `GeminiModelsFailed`, not a `GeminiQuotaExhausted`): the key's project or account gets
  no free use at all, waiting does not help, the message says to create a key in a NEW
  project. Never enable billing to get around a quota.
  `gemini.check_models(key, models)` (used by `ytauto check`) calls
  `GET .../v1beta/models` (header key, `pageSize=1000`, follows `nextPageToken`).
- Claude API (optional and paid; `anthropic` SDK >= 2.x): model `cfg.llm.anthropic.model`
  (default `claude-opus-5-5`), `client.beta.messages.create(..., betas=["server-side-fallback-2026-07-01"],
  fallbacks="default", thinking={"type":"adaptive"}, output_config={"effort": cfg.llm.anthropic.effort,
  "format": {"type":"json_schema","schema": ...}})`, `max_tokens=cfg.llm.anthropic.max_tokens`.
  Check `stop_reason` (`refusal`, `max_tokens`) before reading; JSON is the first `text`
  block; validate with pydantic. Do NOT send temperature/top_p, do NOT use budget_tokens,
  do NOT prefill.
- edge-tts >= 7.4.2, < 8 (versions before 7.3.0 stopped working in October 2026, as
  Microsoft's service rejects them; ytauto uses 7.4.2+; the workflow installs with
  `pip install --upgrade` so every run gets the newest 7.x):
  `edge_tts.Communicate(text, voice, rate=..., boundary="WordBoundary", max_retries=4,
  retry_delay=1.0)` (the two retry options only when the installed signature has them),
  iterate `stream()`; chunks `{"type":"audio","data":bytes}` and
  `{"type":"WordBoundary","offset":int(100ns),"duration":int(100ns),"text":str}`.
  edge-tts can drop WordBoundary events (rany2/edge-tts#548): boundaries are matched to
  the narration words in order (unmatched or implausible boundaries are ignored) and the
  words without one are interpolated, by length, between their timed neighbours (the
  first/last words between the start/end of the speech), so captions always contain
  every word. With no usable boundary at all the scene's timings are estimated.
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
`scripts/config.default.yaml` is a byte-identical copy of `config.yaml` (a test checks
it; never edit it on its own): the setup wizard merges the user's `config.yaml` changes
on GitHub into a new version against the copy that the installed version shipped.

## CLI
`python -m ytauto run [--format auto|long|short] [--dry-run]`, `ytauto check
[--skip-gemini] [--skip-youtube]` (config, secrets, ffmpeg/fonts; a live Gemini
`models.list` check of the key and `cfg.llm.gemini.models` unless `--skip-gemini`;
Claude not listed in `llm.providers` or without credentials is `[SKIP]`, never `[FAIL]`),
`ytauto merge-history`.

## Testing
`pytest` in `tests/`, fully offline: mock Gemini (`tests/gemini_fakes.py`: a fake
`requests.Session` with real `requests.Response` objects and error bodies in Google's
format), Claude, edge-tts, Pixabay, Pexels and YouTube.
Rendering is tested for real with ffmpeg using lavfi-generated media and
silent/sine audio (`tests/conftest.py` provides fixtures).
