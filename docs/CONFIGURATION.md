# Configuration Guide

This guide covers all configuration options for Mark 1.

## Environment Variables

Mark 1 is configured using environment variables in the `.env` file located at `src/backend/.env`.

### Quick Setup

```bash
# Copy the example file
cp src/backend/.env.example src/backend/.env

# Edit with your settings
nano src/backend/.env  # or use your preferred editor
```

## Core Settings

### MODEL_PROVIDER

Controls which AI provider to use.

```env
MODEL_PROVIDER=gemini  # or 'vertex', 'openrouter' or 'local'
```

**Options:**
- `gemini` - Google AI Studio (requires `GEMINI_API_KEY`)
- `vertex` - Google Cloud Vertex AI (requires service account credentials)
- `openrouter` - OpenRouter (requires `OPENROUTER_API_KEY`; see [OpenRouter](#openrouter))
- `local` - Locally hosted models via Ollama

**Recommendation:** Use `gemini` for development, `vertex` for production/Docker.

### GEMINI_API_KEY

Your Google Gemini API key (required for `MODEL_PROVIDER=gemini`).

```env
GEMINI_API_KEY=your-actual-api-key-here
```

**How to get:**
1. Visit [Google AI Studio](https://aistudio.google.com/app/apikey)
2. Sign in with Google account
3. Click "Create API Key"
4. Copy and paste into `.env`

**Free Tier:** 1,500 requests per day

### ONLINE_MODEL

Which model to use (bare name — the provider prefix is added automatically based on `MODEL_PROVIDER`).

```env
ONLINE_MODEL=gemini-3.8-flash
```

**Default:** `gemini-3.8-flash`

**Available Models:**
- `gemini-3.8-flash` - the default, and the only one with current benchmark evidence
- `gemini-3.5-flash` - works; no longer benched (it was the benched model until 2026-10-01)
- `gemini-2.5-flash` - retired on Vertex AI on 2026-10-20 (Google's model versions page names gemini-3.8-flash as its replacement); not for new setups

**Recommendation:** keep `gemini-3.8-flash`. Since 2026-10-01 it is the model
the bench gate's baseline is measured on. Figures dated before that, including
the performance numbers in `docs/ARCHITECTURE.md`, were measured on
`gemini-3.5-flash`. The other models work; none has current benchmark numbers
behind it. On Vertex, `gemini-3.8-flash` costs $0.75 per million input tokens
and $3.75 per million output (LiteLLM's price map); Google lists that as
introductory pricing through 2026-12-31, and $1.50 / $7.50 from 2027-01-01.

### OpenRouter

For `MODEL_PROVIDER=openrouter`. Gemini, on its free tier, stays the recommended
default. The backend and the browser service both read `src/backend/.env`.

- `OPENROUTER_API_KEY` - your OpenRouter key. Required.
- `ONLINE_MODEL` - the full model id, for example `meta/muse-ember-1.1`. Read by the backend.
- `OPENROUTER_MODEL` - the same id, read by the browser service. Required, and it
  must be equal to `ONLINE_MODEL`.
- `OPENROUTER_MODEL_SETTINGS` - optional, one JSON object. Empty means the defaults.
  Only these three keys are allowed; a bad value stops the app at startup.
  - `body` - fields added to every OpenRouter request as they are (default: none
    besides the one below). `body.provider.require_parameters` is always sent as
    `true`, and setting it to anything else is refused.
  - `omit` - a list of request fields never to send (default: empty). It cannot name
    `model`, `messages`, `stream`, `usage` or a key set in `body`.
  - `point_unit` - `grid` (default) or `pixel`: the unit of the screen coordinates the
    browser service asks the model for. `grid` is 0-1000 across the screenshot.
- `AGENT_VISION_MODE` - `auto` (default) sends the browser agent no screenshot until an
  element search fails, then one on every later step of that run. `on` sends one on
  every step. The Muse settings below were measured with `on`.

```env
MODEL_PROVIDER=openrouter
OPENROUTER_API_KEY=your-openrouter-key
ONLINE_MODEL=meta/muse-ember-1.1
OPENROUTER_MODEL=meta/muse-ember-1.1
OPENROUTER_MODEL_SETTINGS='{"body":{"reasoning":{"effort":"minimal"},"provider":{"require_parameters":true,"only":["meta"]}},"omit":["stop"],"point_unit":"grid"}'
AGENT_VISION_MODE=on
```

Keep the single quotes around the JSON: `run.sh` sources the file, and without them
the shell strips the double quotes and the app refuses to start.

`only` in `body.provider` pins the host. Page content goes through OpenRouter to that
host and to no other, and when that host is down, generation fails.

### LOCAL_MODEL

Which Ollama model to use (for local mode).

```env
LOCAL_MODEL=llama3.1
```

**Available Models:**
- `llama3.1` - Good balance
- `llama3` - Faster, less accurate
- `mistral` - Alternative option

**Note:** Model must be pulled first:
```bash
ollama pull llama3.1
```

### LLM_REQUEST_TIMEOUT_S

Seconds the first try of a cloud LLM request (`MODEL_PROVIDER=gemini`, `vertex` or `openrouter`) may
take. The second and third tries get twice and four times as long, so the default gives
60 s, 120 s and 240 s; a call that gets no answer gives up after about 7.5 minutes and the
UI says the model provider did not answer. Rejections from the provider (HTTP 429, 500,
503, a dropped connection) are retried up to 4 times after a backoff (0.5–8 s, or the wait
Google names — capped at 60 s, plus up to 1 s); they do not move on to the longer timeout. HTTP 408
counts as a timeout; other gateway errors (502, 504) are retried like rejections. A per-day free-tier quota is not retried.

```env
LLM_REQUEST_TIMEOUT_S=60
```

**Default:** 60 · **Allowed:** 30–150

At 150 the tries get 150 s, 300 s and 600 s and a call gives up after about 18 minutes; the
last try then equals LiteLLM's own 600 s per-request default.

**Not applied to** `MODEL_PROVIDER=local`: Ollama models can take minutes on a CPU, so
they keep LiteLLM's own behaviour (no per-try timeout, 3 automatic retries).

## Application Settings

### APP_PORT

Port for the FastAPI backend.

```env
APP_PORT=5000
```

**Default:** 5000

**Change if:** Port 5000 is already in use on your system.

> **Note:** the bind address is not configurable through `.env`. Under Docker
> Compose the API is published on loopback only (`127.0.0.1:5000`) and end users
> reach it through the nginx frontend on `:3000`. Change the `ports:` mapping in
> `docker-compose.yml` if you need something different.

## Browser Automation Settings

### BROWSER_USE_SERVICE_URL

URL for the BrowserUse AI service.

```env
BROWSER_USE_SERVICE_URL=http://127.0.0.1:4999
```

**Default:** `http://127.0.0.1:4999` (`core/config.py`)

Use `127.0.0.1`, not `localhost`. On Windows `localhost` resolves to `::1` first
and this service binds IPv4 only, so every call stalls ~2s before falling back.
Docker Compose overrides this to the `browser-service` service name.

**Change if:** Running the service on a different host/port.

### BROWSER_USE_TIMEOUT

Maximum time (seconds) for element detection.

```env
BROWSER_USE_TIMEOUT=900
```

**Default:** 900 seconds (15 minutes)

**Adjust based on:**
- Website complexity
- Network speed
- Test complexity

### ROBOT_LIBRARY

Which Robot Framework library the generated tests use.

```env
ROBOT_LIBRARY=browser
```

**`browser` is the only supported value.** Setting `selenium` makes the app **fail
at startup** with:

```
ROBOT_LIBRARY=selenium is no longer supported; this system generates
Browser Library (Playwright) tests only.
```

SeleniumLibrary support was removed: the locator pipeline validates and emits
Playwright-only syntax, so there is no code path that can produce a working
Selenium test. Leave this at `browser`, or omit it entirely.

**What you get with Browser Library:**
- Playwright engine — the *same* engine used to discover and validate the locators,
  so what was verified during generation is what runs
- Auto-waiting, so generated tests need far fewer explicit waits
- Text (`text=Login`) and role (`role=button[name="Submit"]`) locators alongside
  CSS and XPath
- Shadow DOM, iframes and SPA support

**Example output:**
```robot
*** Settings ***
Library    Browser    timeout=30s

*** Test Cases ***
Example Test
    New Browser    chromium    headless=True
    New Context    viewport={'width': 1920, 'height': 1080}
    New Page    https://example.com
    Fill Text    name=q    search term
    Click    text=Search
    Close Browser
```

## Logging Settings

### LOG_LEVEL — NOT WIRED UP

**Setting this has no effect.** `setup_logging()` in
`src/backend/config/logging_config.py` takes the level as a function argument
defaulting to `"INFO"`, and `src/backend/main.py` never passes one.
No code reads a `LOG_LEVEL` environment variable. To change the level you must
pass it at the call site.

`LOG_FORMAT=console` *is* read (`logging_config.py:170`) and does work.

The values below describe the intended levels, not a working switch.

```env
LOG_LEVEL=INFO   # inert
```

**Options:**
- `DEBUG` - Verbose logging (for troubleshooting)
- `INFO` - Standard logging (recommended)
- `WARNING` - Only warnings and errors
- `ERROR` - Only errors

### LOG_DIR

Moves the API's `application.log`, and nothing else. Unset or empty means
`logs`, relative to the working directory.

```env
LOG_DIR=logs
```

- **Only `application.log` moves.** `crewai.log.txt`, `crewai_steps.log` and
  `temp_metrics/` stay under `./logs` whatever this is set to. The executor
  (`runner_exec`) writes no log file at all; it logs to stdout.
- **It has to be in the process environment.** `src/backend/main.py` reads it
  with `os.environ` when it is imported, before `settings` loads `.env`.
  `run.sh` exports `.env` (`set -a`) and compose passes it through `env_file`,
  so both see a value set there. A bare `uvicorn src.backend.main:app` does
  not — export it in the shell instead.
- **Its parent directory must exist.** `setup_logging()` creates the directory
  itself but not its parents, and outside its error handling: a missing parent,
  or a path that names a file, stops the API at import with
  `FileNotFoundError` / `FileExistsError`. A mistyped value fails loudly rather
  than logging somewhere unexpected.
- **Compose mounts `./logs` at `/app/logs`.** Inside a container, a `LOG_DIR`
  outside `/app/logs` takes `application.log` off that mount, so it no longer
  reaches the host's `./logs`. Alloy is unaffected either way: it ships
  container stdout, not the file. A manual 429 count over `application.log`
  (see `observability/README.md`) has to read the new path.

(`BROWSER_USE_LOG_DIR` is a different variable, read by the browser service —
see `tools/browser_service/__init__.py`.)

## Docker Settings

Tests run in a throwaway `test-runner` container that the app launches per run. It
is **not** a Compose service, so `docker compose pull` does not fetch it — see the
README's step 4.

### TEST_RUNNER_IMAGE_TAG

Which runner image to run tests in. Set this in the **root `.env`** (next to
`docker-compose.yml`), not in `src/backend/.env`, because Compose reads that file
for `${VAR}` substitution.

```env
TEST_RUNNER_IMAGE_TAG=monkscode/nlrf:test-runner-latest
```

Keep the suffix the same as the other three image tags in that file. Pre-pull it
with `docker pull monkscode/nlrf:test-runner-latest` so your first run does not
wait on the download (~0.5 GB compressed, ~1.9 GB on disk).

### PREFER_REMOTE_DOCKER_IMAGE

Whether to pull the runner image before falling back to building it locally.

```env
PREFER_REMOTE_DOCKER_IMAGE=true
```

**Default when the variable is absent: `false`** (`services/docker_service.py`,
`os.getenv('PREFER_REMOTE_DOCKER_IMAGE', 'false')`).

**Set it explicitly to `true`.** Omitted, the fallback is `false`, which builds
the runner image from source on your first **Run Test** — minutes of CPU instead
of a ~0.5 GB pull — and also disables the startup warm-up below. The shipped
`src/backend/.env.example` sets it; only a hand-trimmed `.env` loses it.

The `false` fallback dates from when `-latest` lagged `develop` and has not been
changed since. With no `TEST_RUNNER_IMAGE_TAG` configured either, a `true`
fallback would pull `monkscode/nlrf:test-runner-latest` — the main-branch build.

### REMOTE_DOCKER_IMAGE

Registry to pull the runner from. **Leave unset** unless you mirror the image
yourself: the pulled image is re-tagged locally as `TEST_RUNNER_IMAGE_TAG`, so
naming a different build here puts the wrong content under that tag. Unset, it
tracks `TEST_RUNNER_IMAGE_TAG` automatically.

### RUNNER_IMAGE_WARMUP

Pre-fetch the runner image when the executor starts, rather than on the first
**Run Test**.

```env
RUNNER_IMAGE_WARMUP=true
```

**Default:** `true`. The download is ~0.5 GB and takes about 99 seconds; starting
it at boot overlaps it with signup, writing your first query and the ~23s
generation stage, so by the time you click **Run Test** the image is normally
already there. It runs on a background thread, never delays the service becoming
healthy, and is pull-only — it will not start a local image build. If it fails,
the image is provisioned on first use exactly as before.

Set to `false` on metered connections or air-gapped hosts.

### TEST_EXECUTION_TIMEOUT

Maximum seconds to wait for a test container to finish. Set in `src/backend/.env`.

```env
TEST_EXECUTION_TIMEOUT=1800
```

**Default:** 1800 (30 minutes). Increase for very long suites.

## Advanced Settings

### CREWAI_VERBOSE

Enable verbose output from CrewAI agents.

```env
CREWAI_VERBOSE=true
```

**Default:** `false`

**Options:**
- `true` - Show detailed agent workflow
- `false` - Minimal output

### MAX_AGENT_ITERATIONS

Maximum retry iterations for an agent task.

```env
MAX_AGENT_ITERATIONS=3
```

**Default:** 3. **Valid range: 1–5** — values outside it are rejected at startup.

### MAX_CONCURRENT_WORKFLOWS

How many generation/execution workflows may run at once.

```env
MAX_CONCURRENT_WORKFLOWS=10
```

**Default:** 10. **Valid range: 1–50.** Each workflow spawns a CrewAI thread and may
launch a test container, so lower this on memory-constrained hosts.

### MAX_LOCATOR_STRATEGIES

How many locator strategies to try when resolving an element.

```env
MAX_LOCATOR_STRATEGIES=21
```

**Default:** 21. **Valid range: 1–50.**

> **Model temperature is not configurable.** It is pinned low in code deliberately —
> test generation wants determinism, and exposing it invites irreproducible runs.

## Authentication & Database

Mark 1 is multi-user and approval-gated. These are the settings a first-time
operator actually has to think about.

### ADMIN_EMAILS

**No longer used.** A signup never makes an admin — an email address is not proof that
the person signing up owns it — so listing an address here grants nothing. The app only
logs a startup warning while the setting is non-empty; remove it from `src/backend/.env`.

Make the first admin on the host instead:

```bash
docker exec -it nlrf-fastapi python -m tools.make_admin you@company.com
```

It asks for a password and makes that account an active admin: it creates the account,
or resets the password of an existing account that has one and promotes it. A Google
account with no password is promoted without a prompt and signs in with Google. Every
other signup lands `pending` and sees an Access Gate instead of the Generate page. Admins
approve others, and can make more admins,
under **Access** in the sidebar; there is no email notification, so check that page after
a teammate signs up.

**A forgotten password.** The app sends no email, so the sign-in page tells people to ask an administrator. Set a new
password for them on the host:

```bash
docker exec -it nlrf-fastapi python -m tools.reset_user_password person@company.com
```

It asks for the new password twice and signs that account out everywhere. Tell the person the password yourself. (On Git
Bash for Windows, prefix the command with `winpty`.)

### JWT_SECRET_KEY

Secret used to sign access tokens.

```env
# leave unset for local development
#JWT_SECRET_KEY=
```

In **development** (the default), leave it unset: the app generates a strong random
secret on first start and persists it to `data/jwt_secret`, so logins survive
restarts. Delete that file and everyone is signed out.

With `ENVIRONMENT=production` nothing is generated — the app **refuses to start**
unless this is set explicitly, is at least 32 characters, and is not a placeholder.
Generate one with:

```bash
docker run --rm monkscode/nlrf:fastapi-latest python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Running outside Compose (plain `docker run`, Kubernetes, more than one replica)
without persisting `/app/data` puts the generated secret on a throwaway layer, so
each restart and each replica signs with a different key. Set it explicitly there.

### SECRETS_ENCRYPTION_KEY

Fernet key that encrypts the org secrets stored on the **Secrets** page: the values a
test request names as `{{NAME}}`.

```env
SECRETS_ENCRYPTION_KEY=<44-character Fernet key>
```

Unset or malformed, the app still starts and logs one warning. The Secrets page then
answers 503, and a request or test that names a secret is refused. Only fastapi uses
the key (under Compose, `docker-compose.yml` also blanks it for runner-exec and
browser-service). Generate one with:

```bash
docker run --rm monkscode/nlrf:fastapi-latest python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

**Back it up.** It is the only copy. Lose it or change it, and every stored secret
becomes unreadable. A lost key must be replaced with a new one first: until then the
Secrets page answers 503. The page then lists the old names, and every run that names
one is refused until a member saves it again there.

### ENVIRONMENT / COOKIE_SECURE

```env
ENVIRONMENT=development   # 'production' enables the strict startup checks
COOKIE_SECURE=false       # set true when serving over HTTPS
```

### AUTH_ENFORCED

```env
AUTH_ENFORCED=true
```

**Default:** `true`. Setting `false` lets token-less requests through — an escape
hatch for local API-only debugging and for the bench. **Never disable it in
production.**

### DATABASE_URL

PostgreSQL connection string. Compose wires this up for you, using the
`POSTGRES_PASSWORD` from the root `.env` (required — there is no default).

```env
DATABASE_URL=postgresql://nlrf:<POSTGRES_PASSWORD>@postgres:5432/nlrf   # inside Compose
```

Outside Compose the host is `localhost` instead of the `postgres` service name,
and the password must equal the root `.env`'s `POSTGRES_PASSWORD`.

### Google SSO (optional)

Leave `GOOGLE_CLIENT_ID` empty to disable the "Continue with Google" button.

```env
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
GOOGLE_REDIRECT_URI=http://localhost:5000/auth/google/callback
```

### Production hardening checklist

1. `ENVIRONMENT=production`, `COOKIE_SECURE=true`, `JWT_SECRET_KEY` injected from a
   secret manager.
2. Drop `credentials.json` — use [Workload Identity Federation](https://cloud.google.com/iam/docs/workload-identity-federation),
   an attached service account/ADC, or short-lived injected credentials.
3. If you must ship a key, scope it to `roles/aiplatform.user`, mount it read-only,
   and give it a rotation schedule.
4. Keep `AUTH_ENFORCED=true` and set `ALLOWED_ORIGINS` to your real front-end origin.
5. Put the app behind HTTPS — the API binds loopback under Compose and expects the
   frontend proxy in front of it.

## Example Configurations

### Docker Quick Start (Vertex AI) — what the README sets up

```env
# AI Provider
MODEL_PROVIDER=vertex
VERTEXAI_PROJECT=your-gcp-project-id
VERTEXAI_LOCATION=global
ONLINE_MODEL=gemini-3.8-flash

# JWT_SECRET_KEY intentionally unset: auto-generated into data/jwt_secret

ROBOT_LIBRARY=browser
LOG_LEVEL=INFO
```

Start it with the Vertex overlay so `credentials.json` is mounted:
`docker compose -f docker-compose.yml -f docker-compose.vertex.yml up -d`

### Google AI Studio key instead of a service account

Both services also accept a plain AI Studio API key, which skips the gcloud CLI,
the GCP project and the `credentials.json` mount — the Vertex compose overlay is
not needed at all. The free tier is rate-limited, so it suits a first look rather
than sustained use; the README's Vertex path is what the project benchmarks and
runs in production.

```env
MODEL_PROVIDER=gemini
GEMINI_API_KEY=your-ai-studio-key   # https://aistudio.google.com/apikey
ONLINE_MODEL=gemini-3.8-flash
```

Start it without the overlay: `docker compose up -d`

### Fully local (Ollama)

`MODEL_PROVIDER=local` is **not usable with the shipped launchers today**. The browser
service reads the same `MODEL_PROVIDER` (`run.sh` and docker compose load the same
`src/backend/.env`), requires a vision model on Gemini, Vertex or OpenRouter and does not support Ollama. With
`local`, browser-service refuses every element discovery call, so no element is found. Element detection needs
`GEMINI_API_KEY`, Vertex credentials or an OpenRouter key. The gap is tracked in
[NLRF issue 190](https://github.com/monkscode/Natural-Language-to-Robot-Framework/issues/190). The
block below shows the backend settings only. In `src/backend/.env` it reaches browser-service too.

```env
MODEL_PROVIDER=local
LOCAL_MODEL=llama3
OLLAMA_API_BASE=http://host.docker.internal:11434   # Docker Desktop

ROBOT_LIBRARY=browser
LOG_LEVEL=DEBUG
CREWAI_VERBOSE=true
```

## Configuration Validation

Mark 1 validates configuration on startup. Common validation errors:

### "GEMINI_API_KEY not found"
- Add key to `.env` file
- Ensure no extra spaces

### "ROBOT_LIBRARY=selenium is no longer supported"
- `browser` is the only accepted value (lowercase); remove the setting or set it to `browser`
- SeleniumLibrary support was removed — the locator pipeline emits Playwright-only syntax

### "Invalid MODEL_PROVIDER"
- Must be `gemini`, `vertex`, `openrouter`, or `local` (lowercase)
- The old value `online` is no longer accepted — use `gemini` instead
- Check spelling

## Environment-Specific Configuration

### Using Multiple Environments

Create separate `.env` files:

```bash
.env.development
.env.production
.env.testing
```

Load the appropriate one:

```bash
# Development
cp .env.development src/backend/.env

# Production
cp .env.production src/backend/.env
```

### CI/CD Configuration

Set environment variables in your CI/CD platform:

**GitHub Actions:**
```yaml
env:
  MODEL_PROVIDER: gemini
  GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
  ONLINE_MODEL: gemini-3.8-flash
```

**GitLab CI:**
```yaml
variables:
  MODEL_PROVIDER: "gemini"
  ONLINE_MODEL: "gemini-3.8-flash"
```

## Security Best Practices

1. **Never commit `.env` files** - Already in `.gitignore`
2. **Use secrets management** - For production deployments
3. **Rotate API keys** - Regularly update keys
4. **Limit key permissions** - Use least privilege
5. **Mind what leaves your network** - Element discovery sends page content to Gemini or Vertex, or, with `openrouter`, to OpenRouter and the model's host

## Troubleshooting Configuration

### Configuration not loading

1. Check file location: `src/backend/.env`
2. Verify file name (not `.env.txt`)
3. Check file permissions
4. Restart the application

### Values not taking effect

1. Restart all services
2. Check for typos in variable names
3. Verify no extra spaces or quotes
4. Check logs for validation errors

## Getting Help

- Configuration issues? Check [Troubleshooting Guide](TROUBLESHOOTING.md)
- Questions? Open a [GitHub Discussion](https://github.com/monkscode/Natural-Language-to-Robot-Framework/discussions)
- Found a bug? Report on [GitHub Issues](https://github.com/monkscode/Natural-Language-to-Robot-Framework/issues)
