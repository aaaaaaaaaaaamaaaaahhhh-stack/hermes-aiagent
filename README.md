# Hermes YouTube, standalone edition

This folder is a separate, self-contained copy of the Hermes YouTube project. Its production agent is a small project-owned Python tool loop that calls NVIDIA Nemotron first and can fail over to Groq; it does not install or invoke Nous Hermes Agent. The existing orchestrator, renderer, quality records, metadata checks, duplicate protection, and YouTube scheduling integration are retained.

## Run

From this directory:

```sh
./run.sh --check
./run.sh --run
```

`--check` runs the daily automation's read-only readiness check. It does not create a virtual environment, install dependencies, contact YouTube, or start production. `--run` starts a production cycle and can render media and schedule a YouTube upload through the included scheduler adapter. Each finished Agnes rap music video is 12 seconds or shorter, with no post-clip narration. Calling `./run.sh` without arguments also starts production. The normal launcher creates a local Python virtual environment and installs the project's Python requirements on first use. FFmpeg and ffprobe must be installed on the machine.

If readiness reports that daily ledger history reconciliation is required, run `./run.sh --reconcile-only`. It checks the channel's complete uploads history and repairs the local ledger without starting production or scheduling a video. Then rerun `./run.sh --check`.

The project reads `.env` from this directory. If `.env` is missing, `run.sh` creates it from `.env.example` and stops. Add `NVIDIA_API_KEY` (or `GROQ_API_KEY`) there, then rerun. Nemotron is the primary model when its key is configured. Add `GROQ_API_KEY` to enable automatic Groq failover when NVIDIA requests fail after transient retries, return repeated empty responses, or exceed the 90-second response timeout. Transient provider failures are logged and retried up to five total requests with backoff. HTTP 4xx errors include the provider's error detail; they skip blind retries and move to the next provider when available. Set `AGENT_PROVIDER_READ_TIMEOUT_SECONDS` to change the response timeout. Groq defaults to `qwen/qwen3.8-27b`; set `GROQ_MODEL` or `GROQ_API_URL` to override it, and the configured model is used as-is. Groq can also run by itself when `NVIDIA_API_KEY` is absent. Optional `APIFY_API_TOKEN` enables its existing trend research path. Agnes is the only video-generation source in the current production flow; legacy Pexels footage is not used.

Production randomly selects an unused, entertaining-first topic from categories observed in the approved creator channels. When available, it prefers emerging cross-creator topic patterns; it does not score or rank candidates. Exact and near-duplicate topics in the saved history are excluded, and the creator patterns are interest signals rather than predictions. Production writes exactly four original rap lyric lines (8–10 words per line) and creates a fresh Agnes prompt for every video. Each prompt uses the same stylized 3D stage and two adult rapper teammates: both characters rap with distinct voices, trade meaningful bars, and finish as a coordinated team. Lyrics should sketch a shared journey from early grind through effort to an earned win, with deliberate cadence contrast (steady, half-time, quick syncopated, then a united finish) instead of a monotone flow. Agnes generates the complete 12-second-or-shorter vertical music video, including both rap vocals and an original beat in its native audio. The renderer preserves that audio; there is no TTS, post-clip narration, Pexels, stock footage, separate soundtrack, or captions. If Agnes is unconfigured, fails, returns invalid video, or omits native audio, the cycle stops rather than switching to stock footage. The tool reads `AGNES_API_KEY` from the process environment or the private project `.env`; for Codespaces, put it in `/workspace/.env`. Never commit or paste the token into source code, workflow YAML, or chat.

The local working copy uses `.private/youtube/` for the existing YouTube OAuth token, OAuth client file, upload history, and publishing state. This state is excluded from Git and ZIP archives. On another machine, create `.private/youtube/`, put `client_secret.json` there, and run `python youtube_oauth_setup.py` once to authorize the channel before publishing. The project keeps rendered videos, footage downloads, logs, and state local.

## GitHub and ZIP safety

Never commit `.env`, `.private/`, YouTube OAuth tokens, upload history, downloaded footage, or rendered videos. They are ignored by `.gitignore` and omitted from the generated ZIP. Static licensed music is included, though the rap video uses its Agnes-generated native beat. Any legacy downloaded Pexels footage remains excluded because it is machine-local and is not used by the current production flow. GitHub does not provide private API or YouTube credentials to a public clone, so a new machine needs those secrets in its local `.env` and YouTube OAuth directory.

To prepare a Git repository after extracting the ZIP, run `git init`, review the staged files, and add your GitHub remote.

## Daily YouTube Codespace automation

`.github/workflows/daily-youtube.yml` is the Actions controller. It starts production at 04:00 and 14:00 UK local time so the scheduler can fill its 09:00 and 18:00 publishing slots. Four UTC cron entries plus a UK-local gate handle GMT/BST changes. It connects to a configured existing Codespace and invokes `scripts/daily_youtube.py --run`, which calls the existing `orchestrator.py --run` production path using the Codespace's current Python environment. It does not create a new Codespace or install dependencies. Manual dispatch defaults to the safe `--check` mode and allows choosing a slot for production.

The persistent ledger is `.private/youtube/daily_uploads.json`, with a checksummed backup and generation marker. Writes are atomic and file locks serialize upload attempts. It tracks morning and evening slots separately, allowing at most two automatic uploads per UK-local calendar day and at most one attempt per slot. Missing or inconsistent copies trigger a complete YouTube uploads-history query; pending attempts are reconciled before recovery, and unavailable history or loss of every trusted state copy blocks production. Existing Kathmandu-ledger data is converted only after a successful YouTube history check. A confirmed video ID is recorded only after YouTube confirms it. This is fail-closed while the state or recoverable YouTube history is available, not a promise of exactly-once delivery across YouTube and local storage.

At the start of each production cycle, local storage cleanup permanently removes media from completed cycles older than seven days while preserving their `project.json` manifests and activity logs. It also deletes unused Pexels clips older than seven days unless a recent or unfinished cycle still references them. A cycle with an unresolved upload attempt is retained. Cleanup results and any errors are recorded in the cycle activity log. To review candidates without deleting them, run `python -m production.storage_cleanup --dry-run`; `--delete` runs the same cleanup immediately.

Configure these GitHub Actions settings before enabling production:

- Secret `CODESPACES_TOKEN`: a fine-grained token limited to this repository, with Codespaces lifecycle admin write, Codespaces read, and repository contents read; or a classic token with the required `codespace` scope and repository read access.
- The workflow targets the current Codespace, `laughing-pancake-4qpq7966qqg7f7v6x`. Update `CODESPACE_NAME` in `.github/workflows/daily-youtube.yml` if the Codespace is replaced.
- Variable `DAILY_YOUTUBE_ENABLED`: set to `true` only after readiness and SSH connectivity have been confirmed. Scheduled production runs fail closed while this is unset or false.

The workflow syncs only its reviewed Python files and scheduler configuration into `/workspace`; when Git is available, it refuses to overwrite locally changed files. If Git is absent, it backs up each target file under `/workspace/.sync-backup/<workflow-commit>/` before replacing it. It never transfers `.env`, `.private`, generated media, or runtime state from the Actions runner. Codespaces secrets are not available to GitHub Actions, so the Codespace itself must already retain its NVIDIA key (and optional Groq fallback key), Agnes key, and YouTube OAuth token. The Codespace must accept `gh codespace ssh`. This custom devcontainer declares GitHub's `sshd` feature; applying a newly added devcontainer feature to an already-running Codespace may require a Codespaces container rebuild. No rebuild is performed by this workflow.

GitHub only executes scheduled workflows from the repository's default branch. A feature-branch workflow can be manually dispatched for a dry-run, but daily scheduling begins only after the workflow is merged to the default branch. Production additionally requires `DAILY_YOUTUBE_ENABLED=true`.
