<div align="center">

# 🤖 Mark 1 — Natural Language to Robot Framework

![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)
![Docker](https://img.shields.io/badge/Run%20with-Docker-2496ED.svg?logo=docker&logoColor=white)
![Robot Framework](https://img.shields.io/badge/Robot%20Framework-7.4-orange.svg)
![AI Powered](https://img.shields.io/badge/AI-Powered-purple.svg)
![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)

**Turn plain English into working test automation.**
Describe what you want to test, and Mark 1's AI agents generate a working
[Robot Framework](https://robotframework.org/) test for you — no coding required.

[Quick Start](#-quick-start-docker) • [What you get](#-what-you-get) • [How It Works](#-how-it-works) • [Configuration](docs/CONFIGURATION.md) • [Troubleshooting](#-troubleshooting) • [Docs](#-documentation)

</div>

---

> 🐳 **Mark 1 runs entirely in Docker.** No Python, Node, or pip installs. Setup also uses Google's gcloud CLI to create your Vertex AI key.

<p align="center">
  <img src="docs/readme/hero.gif" width="900" alt="A real Mark 1 run, sped up: a plain-English request on the Generate page becomes a Robot Framework test, which then runs and passes">
</p>

<p align="center">If Mark 1 saves you time, a ⭐ helps other testers find it.</p>

---

## ✨ Why Mark 1?

- 🗣️ **No coding required** — write tests in plain English, not Python or JavaScript.
- 🌐 **Tests the real site** — it opens your live page in a browser and finds the elements there; nothing to install on the site.
- ⚡ **Fast** — most tests are generated in under a minute and run in seconds.
- ♻️ **Write once, run again** — every generated test is saved, so you can re-run it any time.
- 🧠 **Learns as you use it** — your feedback and past runs guide later, similar requests.
- 👀 **Readable output** — clean Robot Framework code that even manual QAs can maintain.

---

## 📸 What you get

### Tests

<img src="docs/readme/card-tests.svg" width="100%" alt="Tests: every generated test is saved, ready to run again">

Every generated test is saved, ready to run again or to update from its description; its results and earlier versions are kept.

### Runs & reports

<img src="docs/readme/card-runs.svg" width="100%" alt="Runs and reports: open any run, its code and a step-by-step report">

Every run is listed in Activity with its full id; open one for the Robot code it ran and, once it has run, its step-by-step log.html report.

### Learning

<img src="docs/readme/card-learning.svg" width="100%" alt="Learning: your feedback becomes a hint for similar requests">

After a run, say in plain words what was off; Mark 1 keeps it as a hint and starts later, similar requests with it.

### Secrets

<img src="docs/readme/card-secrets.svg" width="100%" alt="Secrets: the AI that writes your test sees only the name; in a plain text field (not a password field), the browser AI can still see the typed value">

Save a password once, encrypted; your request says `{{DEMO_PASSWORD}}`, and the AI that writes your test sees only the name.

---

## 🚀 Quick Start (Docker)

You need **three** things — none of them Python or Node:

| Requirement | Get it |
|---|---|
| 🐳 **Docker Desktop** (running) | [Download](https://www.docker.com/products/docker-desktop/) — Linux: [Engine](https://docs.docker.com/engine/install/) + [Compose](https://docs.docker.com/compose/install/) |
| ☁️ **gcloud CLI** | [Install](https://cloud.google.com/sdk/docs/install) — used in step 2 to mint your key. The setup script waits for you if it isn't installed yet. |
| 🔑 **Google Vertex AI service account key** (`credentials.json`) | Created in step 2 below — full walkthrough in the [Vertex AI Setup Guide](docs/VERTEX_AI_SETUP_GUIDE.md) |

No Python. No Node.js. No manual dependency installs.

> 🪟 **On Windows, run the commands in this guide from Git Bash**, not PowerShell or
> CMD. The setup script is a bash script, and later steps use bash syntax. Git Bash
> ships with [Git for Windows](https://gitforwindows.org/). WSL works too.

⏱️ **Budget ~15 minutes end to end**, most of it image downloads that run unattended.

### 1. Clone the repo

```bash
git clone -b main https://github.com/monkscode/Natural-Language-to-Robot-Framework.git
cd Natural-Language-to-Robot-Framework
```

> 💳 **Vertex AI needs a billing account.** Use a Google Cloud project linked to a Cloud
> Billing account. Signing up for Google Cloud's free trial creates one, but if you sign up,
> or upgrade to a paid account, on or after 16 November 2026, its $300 credit no longer
> covers Vertex AI. No billing account? Use a free
> Google AI Studio key instead: skip step 2, in step 3 set `MODEL_PROVIDER=gemini` and
> `GEMINI_API_KEY` (from https://aistudio.google.com/apikey) in `src/backend/.env`, and
> in step 4 start with plain `docker compose up -d`.

### 2. Create your Vertex AI credentials

For local development, Mark 1 authenticates to Google Cloud Vertex AI with a **service account key** (`credentials.json`). The one-time setup script below creates it for you.

> ⚠️ **This JSON-key workflow is for local development only.** A downloaded service-account key is a long-lived credential sitting on disk, and `.gitignore` only protects you from committing it — not from host compromise or exfiltration from a container. For production, authenticate without a key file: [Workload Identity Federation](https://cloud.google.com/iam/docs/workload-identity-federation), an attached service account / [ADC](https://cloud.google.com/docs/authentication/application-default-credentials) on Cloud Run, GKE or GCE, or short-lived credentials injected by your deployment's secret manager.

> 🧰 **Prerequisite — the [gcloud CLI](https://cloud.google.com/sdk/docs/install):** Google's command-line tool, which the script uses to talk to your Google Cloud account. If you don't have it yet, install it from the [official install page](https://cloud.google.com/sdk/docs/install) (pick your OS and follow the steps). Forgot to install it? No problem — the script detects that, shows you the link, and waits while you install instead of failing.


```bash
bash setup_google_vertexAI.sh
```

It logs you in (`gcloud init`), picks up your project ID automatically, enables the Vertex AI API, creates a `vertex-ai-sa` service account with the **Vertex AI User** role, and downloads its key as `credentials.json` into the repo root. The full manual walkthrough (including fixes for organization-policy blocks) is in the [Vertex AI Setup Guide](docs/VERTEX_AI_SETUP_GUIDE.md).

> ⚠️ **Never commit `credentials.json` to Git** — it is already listed in `.gitignore`. If key creation fails with `FAILED_PRECONDITION`, your organization blocks service-account keys; see [§4 of the setup guide](docs/VERTEX_AI_SETUP_GUIDE.md#4-overcoming-the-secure-by-default-json-key-block) for the fix.
>
> **Rotating or revoking the key** (do this immediately if it ever leaks):
>
> ```bash
> SA_EMAIL="vertex-ai-sa@YOUR_PROJECT_ID.iam.gserviceaccount.com"
> gcloud iam service-accounts keys list --iam-account="$SA_EMAIL" --managed-by=user
> gcloud iam service-accounts keys delete KEY_ID --iam-account="$SA_EMAIL"
> ```
>
> A deleted key can no longer sign in to Google APIs, and it cannot be restored. Delete the local `credentials.json` too, then re-run the setup script to mint a replacement. Re-running the script on its own reuses a still-valid key rather than piling up new ones.

### 3. Create the two config files

Mark 1 uses two `.env` files — one for **infrastructure** (which images to run) and one for **your settings** (Vertex AI credentials, model, toggles).

```bash
cp .env.example .env                              # root: Docker image tags
cp src/backend/.env.example src/backend/.env      # backend: Vertex AI + settings
```

The **root `.env`** needs one line — a database password (see **Database password**
below). It already points all four image tags at the published `-latest` builds, made from the `main` branch:

```env
FASTAPI_IMAGE_TAG=monkscode/nlrf:fastapi-latest
BROWSER_SERVICE_IMAGE_TAG=monkscode/nlrf:browser-service-latest
TEST_RUNNER_IMAGE_TAG=monkscode/nlrf:test-runner-latest
FRONTEND_IMAGE_TAG=monkscode/nlrf:frontend-latest
```

If you do change them, change all four to the **same** suffix — a mixed set is the
usual cause of odd boot and login errors after an update.
To run the newest unreleased work instead, clone with `-b develop` and set all four tags to
`-develop` (rebuilt whenever a push to `develop` changes the app; not yet released, may be unstable).

**Database password.** Compose refuses to start without `POSTGRES_PASSWORD` in the
root `.env`; there is no default, because a test a user pastes and runs can reach the
database port from its container. Every compose command reads it, not only `up`:
`docker compose down`, `ps`, `logs` and `pull`, and `./run.sh`, stop with the same line
until the root `.env` holds it. Add one now (hex only — it sits inside a connection
URL):

```bash
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" >> .env
```

If you run the backend or the tests from the host, put the same value in the
`DATABASE_URL` of `src/backend/.env`.

*Existing install?* Postgres reads this variable only when its data volume is first
created, so setting it now would not change the live password and the app would fail
to log in. Change the live password first, then set the same value in the root `.env`
(and in `DATABASE_URL` of `src/backend/.env` if the backend or the tests run from the
host), then start the stack again with the same command you start it with (step 4):

```bash
docker exec nlrf-postgres psql -U nlrf -d nlrf -c "ALTER USER nlrf PASSWORD '<new>'"
```

If you changed `POSTGRES_USER` or `POSTGRES_DB`, use your values in place of the user and database name
`nlrf` in these commands.

If the observability profile (Grafana) was ever started on this database, three old
values are still live: the read-only role `grafana_ro` keeps its old published
password, Grafana's `admin` keeps its old one, and a running Loki container keeps its
host port. The role's password and the Loki port change only when the profile is
started again with its two passwords set — follow "Set two passwords first" in
[docs/OBSERVABILITY_GRAFANA.md](docs/OBSERVABILITY_GRAFANA.md), then start the profile
again. Grafana's `admin` keeps its old password even then, until you reset it:
`docker exec nlrf-grafana grafana cli admin reset-admin-password <new>`.
If you no longer use the profile, close the role instead (the profile's init job
turns login back on with the new password if it is ever started again):

```bash
docker exec nlrf-postgres psql -U nlrf -d nlrf -c "ALTER ROLE grafana_ro NOLOGIN"
```

In **`src/backend/.env`**, set the Vertex AI project and location:

```env
MODEL_PROVIDER=vertex
VERTEXAI_PROJECT=your-project-id
VERTEXAI_LOCATION=global
ONLINE_MODEL=gemini-3.8-flash
```

Those two — project and location — are the only values you must change in this file;
everything below is background on what they mean.

- **`JWT_SECRET_KEY`** — leave it alone. It ships commented out, and on first start the
  app generates a strong random secret and stores it in `data/jwt_secret`, so you stay
  signed in across restarts. Delete that file and everyone is signed out. Production is
  different — see the hardening note at the end of this section.

- **`VERTEXAI_PROJECT`** — the setup script prints this at the end (it is also the `project_id` field inside `credentials.json`).
- **`VERTEXAI_LOCATION`** — where Vertex AI serves requests. Use `global` (recommended) unless your data must stay in one region: Google routes each global request to a region with capacity, so fewer runs fail with 429, but global gives no data-residency guarantee. Otherwise pick a region that offers your `ONLINE_MODEL`; Google lists them on its [Vertex AI locations page](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/learn/locations).
- **`VERTEXAI_CREDENTIALS`** — already defaults to `credentials.json`; leave it as is. When running in Docker, `docker-compose.vertex.yml` rewrites it to the in-container path automatically.

Everything else has sensible defaults, with one exception: the **Secrets** page stays off
until you set `SECRETS_ENCRYPTION_KEY` in this file; the comment above that line gives the
command that makes one. The internal service URLs and inter-container networking are wired up automatically by Docker Compose — you don't need to touch them.

### 4. Start everything

```bash
docker compose pull                                   # the services (~1 GB)
docker pull monkscode/nlrf:test-runner-latest         # the test runner (~0.5 GB)
docker compose -f docker-compose.yml -f docker-compose.vertex.yml up -d
```

The extra `-f docker-compose.vertex.yml` mounts your `credentials.json` into the containers and tells the app where to find it (see [§6 of the setup guide](docs/VERTEX_AI_SETUP_GUIDE.md#6-using-the-json-key-in-docker)) — include it whenever you start the app.

> 📦 **Why the second `docker pull`?** Your tests execute in a throwaway `test-runner`
> container that the app launches on demand, so it is deliberately not a Compose
> service and `docker compose pull` does not fetch it. It is ~0.5 GB compressed
> (~1.8 GB on disk); when we measured it, the download took 99 seconds.
>
> Pulling it here is belt-and-braces: the app also fetches it in the background as
> soon as it starts, so it is normally ready by the time you finish signing up and
> writing your first test. Doing it now just guarantees that. Keep the tag suffix
> the same as the four in your root `.env`.

Check that the services are healthy:

```bash
docker compose ps
```

> ⏳ The **browser service's health check allows it up to 2 minutes** on first start (a 120 s `start_period`), so `health: starting` during that time is normal. In our checks it answered within seconds.

Your generated tests and logs live in local folders (`./robot_tests`, `./logs`, `./data`) and the database in the Docker volume `pgdata`; all of them are **preserved** across restarts and `docker compose down`. `docker compose down -v` deletes the volume, and with it every account, test and result. For everyday commands (`up`, `down`, `ps`, `logs`, `pull`), see the [Docker Compose CLI reference](https://docs.docker.com/reference/cli/docker/compose/).

### 5. Open the app & generate your first test

Mark 1 is approval-gated, and a signup never makes an admin, so make the first one on
the host:

```bash
docker exec -it nlrf-fastapi python -m tools.make_admin you@example.com
```

It asks for a password and makes that account an active admin (on Git Bash for Windows,
prefix the command with `winpty`). An address that already signed up with Google and has
no password is promoted without a prompt; that account signs in with Google. Open
**[http://localhost:3000](http://localhost:3000)** and sign in; you land on the **Tests**
page. Open **Generate** in the sidebar. Every other signup sees "Your access is pending
approval" until an admin approves it under **Access**. If somebody forgets their
password, [set a new one on the host](docs/CONFIGURATION.md#a-forgotten-password). Then:

1. Enter a description:
   ```text
   Navigate to GitHub using url https://github.com/monkscode, and then get the name of the Pinned project
   ```
2. Click **Generate Test** and watch the agents work — planning, finding the real
   elements on the live page, then writing the code. Usually under a minute. ✨
3. The generated `.robot` code appears on the right, and it's editable. Click
   **Run Test** to execute it in a clean container.
4. When it finishes, open **View Report** or **Detailed Log** for the full
   step-by-step HTML report.

> **Generating and running are two separate clicks.** That's deliberate — you get to
> read (and edit) the generated code before anything executes. Already have a `.robot`
> file? Paste it straight into the code panel and click **Run Test**; no description needed.

> **Pro tip:** Be specific about elements — "first product name" or "search button in the header" beats vague phrasing. Another query to try: `Go to Wikipedia and search for Agentic AI`.

#### Sites with a one-time popup after login

Some sites show an announcement or welcome popup exactly once per login, on the first page that finishes rendering. Add a short wait right after the login step so the popup appears and expires on the landing page — before your real steps run — instead of blocking a click later in the test:

```text
Go to https://yourapp.example.com, type admin in the username field, type admin in the password field, click the Sign In button, wait 5 seconds for the dashboard to load, go to the reports page, and click the Filter button
```

Two rules: put the wait immediately after login, and make sure a navigation to another page follows it. Persistent popups (cookie banners, consent dialogs) don't need this trick — just mention them as a step ("accept the cookie banner") and they are automated like any other click.

---

## 🧠 How It Works

<img src="docs/readme/flow.svg" width="100%" alt="How Mark 1 works: seven steps from your request to the report; each machine step is marked AI or plain code">

Mark 1 uses **AI agents combined with deterministic validation**: your plain-English request is broken into precise steps, a live headless browser detects the real page elements, and the agents generate Robot Framework code that is then gated by a deterministic `robot --dryrun` check before it runs in a clean, throwaway Docker container. You get working test code, detailed HTML reports with step-by-step logs, real-time progress, and locators checked to match exactly one element on the live page.

Want the deep dive? See the [Architecture Documentation](docs/ARCHITECTURE.md).

### Example output

**Input:**
```text
Navigate to GitHub using url https://github.com/monkscode, and then get the name of the Pinned project
```

**Generated test (Browser Library)** — a real, unedited run:
```robot
*** Settings ***
Library    Browser    timeout=30s
Library    BuiltIn
Library    Collections

*** Variables ***
${browser}    chromium
${headless}    True
${url}    https://github.com/monkscode
${pinned_project_locator}    id=880667900

*** Test Cases ***
GitHub Profile Test
    New Browser    ${browser}    headless=${headless}
    New Context    viewport={'width': 1920, 'height': 1080}
    New Page    ${url}
    ${pinned_project_name}=    Get Text    ${pinned_project_locator}
    Close Browser
```

The retrieved value is recorded in the run's `log.html` — Robot Framework logs every
variable assignment, so the report for this test shows
`${pinned_project_name} = ML-practice` under the `Get Text` step. Exact locators and
variable names vary per run, because they are discovered on the live page.

---

> 🔒 **Deploying to production?** The defaults are tuned for local use. Before exposing Mark 1 publicly:
>
> - Set `ENVIRONMENT=production` and `COOKIE_SECURE=true` in `src/backend/.env`, and set `JWT_SECRET_KEY` **explicitly**. Production never uses the auto-generated `data/jwt_secret` — inject the secret from your environment or secret manager, or the app refuses to start. To keep everyone signed in across the switch, copy the value out of `data/jwt_secret` first.
> - **Drop the `credentials.json` key file.** The Quick Start's JSON key is a local-development shortcut. In production use [Workload Identity Federation](https://cloud.google.com/iam/docs/workload-identity-federation), an attached service account / ADC (Cloud Run, GKE, GCE), or short-lived credentials injected by your secret manager — none of which leave a long-lived key on disk.
> - If you must ship a key, scope it to `roles/aiplatform.user` only, mount it read-only, and put it on a rotation schedule with a documented revocation path (see step 2 above).
>
> See the [Configuration Guide](docs/CONFIGURATION.md) for the full hardening checklist.


---

## 🐛 Troubleshooting

Hit a snag? Common symptoms and their fixes are collected in the [Troubleshooting Guide](docs/TROUBLESHOOTING.md), with more Docker-specific help in the [Docker Guide → Troubleshooting](docs/DOCKER-GUIDE.md#troubleshooting).


---

## 📚 Documentation

- 🐳 **[Docker Guide](docs/DOCKER-GUIDE.md)** — run Mark 1 with Docker
- 🔐 **[Vertex AI Setup Guide](docs/VERTEX_AI_SETUP_GUIDE.md)** — create the service account & `credentials.json`
- ⚙️ **[Configuration Guide](docs/CONFIGURATION.md)** — the main settings explained
- 🏗️ **[Architecture](docs/ARCHITECTURE.md)** — how Mark 1 works under the hood
- 🐛 **[Troubleshooting](docs/TROUBLESHOOTING.md)** · ❓ **[FAQ](docs/FAQ.md)** · ✅ **[Best Practices](docs/BEST_PRACTICES.md)**
- 🤝 **[Contributing](CONTRIBUTING.md)**

---

## 🤝 Contributing & Support

Contributions are welcome — bug fixes, features, or docs. See the [Contributing Guide](CONTRIBUTING.md) for how to set up your environment and open a PR; by submitting one you agree to our [Contributor License Agreement](CLA.md). For bugs and feature requests, open a [GitHub Issue](https://github.com/monkscode/Natural-Language-to-Robot-Framework/issues); for questions, use [GitHub Discussions](https://github.com/monkscode/Natural-Language-to-Robot-Framework/discussions).

## 📄 License

Licensed under the Apache License 2.0 — see [LICENSE](LICENSE).

---

<div align="center">
  <b>⭐ If Mark 1 saves you time, star the repo and share it!</b><br/>
  Built with ❤️ for the test automation community
  <br/><br/>
  <sub>Mark 1 is not affiliated with or endorsed by Google, Robot Framework, or any mentioned websites. All trademarks belong to their respective owners.</sub>
</div>
