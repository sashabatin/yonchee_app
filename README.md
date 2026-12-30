# Yonchee Bot

Yonchee Bot is a Telegram bot designed to assist vision-impaired individuals by converting text from images or PDFs into audio format.

---

## Features

- Upload photos and PDFs (JPG, PNG, TIFF, BMP, WebP, PDF — up to 17 MB / 500 pages) for text extraction.
- OCR via **Azure Document Intelligence** (prebuilt-read).
- Choose the text language — **Ukrainian 🇺🇦 / Russian 🇷🇺 / English 🇬🇧**.
- Convert extracted text to speech via **Azure Neural TTS** and receive an audio message directly in Telegram.

---

## Architecture

- **Runtime:** Azure Container Apps, running in **webhook mode** with **scale-to-zero** (`min-replicas 0`). The container sleeps when idle and wakes on the first incoming Telegram update (the cold start takes about half a minute, sometimes up to a minute), which keeps idle cost near zero. After a request the prod container stays up for an hour, so the next pages are answered right away.
- **Environments:** two independent bots/containers — `yonchee-bot-dev` (deployed from the `dev` branch) and `yonchee-bot-prod` (deployed from `main`). Test on dev, then PR to `main`.
- **Observability:** both environments emit structured usage telemetry to a shared Application Insights resource, visualized in one filterable Workbook. See [docs/usage-dashboard.md](docs/usage-dashboard.md).

---

## Quick Start (Local Development)

1. **Clone the repository:**
   ```bash
   git clone <repository-url>
   cd yonchee-bot
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Set up your `.env` file** with the required API keys and tokens:
   ```
   AZURE_FORM_RECOGNIZER_ENDPOINT=...
   AZURE_FORM_RECOGNIZER_KEY=...
   AZURE_SPEECH_API_KEY=...
   AZURE_REGION=...
   TELEGRAM_API_TOKEN=...
   ```

4. **Run the bot:**
   ```bash
   python app.py
   ```
   With no `WEBHOOK_URL` set, the bot runs in **long-polling mode** — ideal for local development.

### Environment variables

| Variable                         | Required | Purpose                                                                 |
| -------------------------------- | -------- | ----------------------------------------------------------------------- |
| `TELEGRAM_API_TOKEN`             | ✅       | Telegram bot token (from BotFather).                                    |
| `AZURE_FORM_RECOGNIZER_ENDPOINT` | ✅       | Document Intelligence endpoint.                                         |
| `AZURE_FORM_RECOGNIZER_KEY`      | ✅       | Document Intelligence key.                                              |
| `AZURE_SPEECH_API_KEY`           | ✅       | Speech service key.                                                     |
| `AZURE_REGION`                   | ✅       | Speech service region.                                                  |
| `AZURE_SPEECH_FREE_API_KEY`      | ⬜       | Key of a free-tier (F0) Speech resource in the same region. Asked first; the paid resource reads what it refuses. |
| `WEBHOOK_URL`                    | ⬜       | Public HTTPS base URL. If set, the bot runs in **webhook mode** (prod). Unset → polling. |
| `WEBHOOK_SECRET`                 | ⬜       | Optional `secret_token` Telegram must echo on each webhook call.        |
| `BOT_ENV`                        | ⬜       | `dev` / `prod` tag attached to usage telemetry (defaults to `local`).   |
| `APPINSIGHTS_INSTRUMENTATIONKEY` | ⬜       | Enables Application Insights logging + usage dashboard.                 |

---

## Deploying Yonchee Bot to Azure Container Apps

We use GitHub Actions for CI/CD automation.  
On every push to `dev` or `main` ([.github/workflows/main.yml](.github/workflows/main.yml)):

1. **Runs the offline tests** (`qa/test_*.py`). A failed test stops the deploy.
2. **Builds the Docker image**, checks that the bot loads inside it, and pushes it to GitHub Container Registry (`ghcr.io/<owner>/yonchee-bot`) under one tag per run (`dev-<run>` / `prod-<run>`). Every revision points at its own image, so an older revision still runs the older code.
3. **Deploys to the matching Azure Container App** — enables external ingress, sets `min-replicas 0` (scale-to-zero) and one replica at most, and forces a new revision via `--revision-suffix run-<run_number>-<attempt>`. After a request the container stays up for 5 minutes on dev and for an hour on prod, so the next page is answered without a cold start.
4. **Registers the Telegram webhook** for that bot (with `secret_token`)
5. **All credentials are managed via GitHub Actions secrets** (per-environment, e.g. `TELEGRAM_API_TOKEN_DEV` / `TELEGRAM_API_TOKEN_PROD`, `WEBHOOK_SECRET_DEV` / `WEBHOOK_SECRET_PROD`)

> Note: `paths-ignore` skips builds for `**/*.md`, `docs/**` and `.claude/**`, so documentation changes never trigger a deploy.

> Registry: dev and prod both run from GitHub Container Registry. The Container Apps pull the image without a password, so the package has to stay public; each deploy checks this first and stops if the image cannot be read. `python tools/prod_stats.py starts` shows the image size and the pull time of every cold start.

[docs/DEPLOY.md](docs/DEPLOY.md) describes the first manual setup (with a private Azure registry, which is no longer used): creating the Container Apps, their secrets and environment variables, and troubleshooting. The workflow file is the source for what runs today.

---

## Monitoring & Usage Dashboard

Both bots emit structured usage telemetry (per request: status, OCR pages, TTS characters, file type/size, processing latency) to Application Insights. A single importable Azure Workbook visualizes cost, usage, users, reliability, performance, and infrastructure metrics — filterable by `dev`/`prod`.

See [docs/usage-dashboard.md](docs/usage-dashboard.md) for the dashboard and import steps.

---

## Related Growth/Monetization Project

This bot repository is operational/technical. Product strategy, monetization, GTM, and marketing materials are maintained in a separate docs-only project:

- `C:\Users\OleksandrBatyn\OneDrive - EPAM\work\yonchee-growth\`
- Primary handoff/context file: `C:\Users\OleksandrBatyn\OneDrive - EPAM\work\yonchee-growth\HANDOFF.md`

Use that repository for business decisions and launch planning; use this repository for bot implementation and operations.

---

## Best Practices

- Use secrets for all API keys and tokens.
- Monitor your bot using the usage dashboard and set up alerts in Application Insights.
- For production, use managed identities and automate deployment with GitHub Actions.

---

## Useful Links

- [Azure Container Apps Documentation](https://learn.microsoft.com/en-us/azure/container-apps/)
- [GitHub Actions Documentation](https://docs.github.com/en/actions)
- [Azure CLI Reference](https://learn.microsoft.com/en-us/cli/azure/containerapp)
- [Azure Container Registry Documentation](https://learn.microsoft.com/en-us/azure/container-registry/)

---

## Troubleshooting

- For Azure deployment errors, check your GitHub Actions logs and Azure Portal logs.
- For full troubleshooting and deployment details, see [docs/DEPLOY.md](docs/DEPLOY.md).

---