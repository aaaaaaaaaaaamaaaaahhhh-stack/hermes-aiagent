# Hermes YouTube, standalone edition

This folder is a separate, self-contained copy of the Hermes YouTube project. Its production agent is a small project-owned Python tool loop that calls NVIDIA Nemotron first and can fail over to Groq; it does not install or invoke Nous Hermes Agent. The existing orchestrator, renderer, quality records, metadata checks, duplicate protection, and YouTube scheduling integration are retained.

## Run

From this directory:

```sh
./run.sh --check
./run.sh --run
```

`--run` starts a production cycle and can render media and schedule a YouTube upload through the included scheduler adapter. Generated videos are limited to 15 seconds; longer renders are rejected before upload. Calling `./run.sh` without arguments also starts production. Do not use either form as a dry run. The launcher creates a local Python virtual environment and installs the project's Python requirements on first use. FFmpeg and ffprobe must be installed on the machine.

The project reads `.env` from this directory. If `.env` is missing, `run.sh` creates it from `.env.example` and stops. Add `NVIDIA_API_KEY` (or `GROQ_API_KEY`) and `PEXELS_API_KEY` there, then rerun. Nemotron is primary when configured; Groq is used as automatic fallback after provider errors or when a model response exceeds the configurable 90-second default timeout (`AGENT_PROVIDER_READ_TIMEOUT_SECONDS`). Optional `APIFY_API_TOKEN` enables its existing trend research path. During production, the agent searches the local footage library first and downloads scene-matched portrait footage from Pexels when no suitable local clip is available.

The local working copy uses `.private/youtube/` for the existing YouTube OAuth token, OAuth client file, upload history, and publishing state. This state is excluded from Git and ZIP archives. On another machine, create `.private/youtube/`, put `client_secret.json` there, and run `python youtube_oauth_setup.py` once to authorize the channel before publishing. The project keeps rendered videos, footage downloads, logs, and state local.

## GitHub and ZIP safety

Never commit `.env`, `.private/`, YouTube OAuth tokens, upload history, downloaded footage, or rendered videos. They are ignored by `.gitignore` and omitted from the generated ZIP. Static licensed music is included. Downloaded Pexels footage is excluded because it is large and machine-local; the workflow can fetch footage when `PEXELS_API_KEY` is configured. GitHub does not provide private API or YouTube credentials to a public clone, so a new machine needs those secrets in its local `.env` and YouTube OAuth directory.

To prepare a Git repository after extracting the ZIP, run `git init`, review the staged files, and add your GitHub remote.
