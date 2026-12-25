# inbox-pulse

Get a WhatsApp message **only** when an important email arrives. Everything else stays quietly in your inbox.

It runs for free on GitHub Actions every 10 minutes. You fork the repo, add a few secrets, and that's it: no server, no app to keep open.

```
📧 *Important* — Prof. Rao
*Thesis submission deadline moved*
The thesis deadline is now 10 January; upload the final PDF on the portal.
_why: deadline change from professor_
```

## How it decides

1. **Read-only fetch.** Unread mail from the last 24 hours comes in over IMAP. The mailbox is opened read-only (`EXAMINE` + `BODY.PEEK`), so nothing is ever marked read, moved or deleted. On Gmail, the Promotions, Social, Updates and Forums tabs are skipped at search time.
2. **Rules first.** These are free, instant and predictable. The first match wins:
   1. blocked senders/domains → skip
   2. VIP **senders** (exact address) → alert, even their newsletters
   3. **security signal** → LLM, never auto-skipped. This means a security keyword in the subject ("security alert", "new sign-in", "password reset", "personal access token", …) or one of a few exact security sender addresses (`no-reply@accounts.google.com`, `noreply@github.com`). Ordinary notifications such as `notifications@github.com` aren't included. One-time codes ("verification code", "OTP") don't count, because you asked for those yourself.
   4. bulk signals (`List-Unsubscribe`, bulk/auto headers, `noreply@`, promo keywords) → skip, unless the sender is a VIP **domain**, in which case → LLM
   5. VIP domains → alert
   6. keywords in the subject → alert
   7. everything else → LLM
3. **The LLM decides the rest.** It reads up to 8 emails per call (sender, subject, first ~600 characters) along with your plain-English `what_matters_to_me`, and returns strict JSON: important or not, a score, a reason and a summary.
4. **Fallback chain.** Groq `gpt-oss-20b` → `qwen3.8-27b` → `gpt-oss-120b`, then OpenRouter free models (optional: `gemma-4-31b-it` → `nemotron-3-ultra` → `glm-5.3`), then Gemini (optional, opt-in). Rate limits (429) and missing models (404) make it move on to the next one. Free model lineups change, so edit `llm.openrouter_models` if one disappears. The current list is at <https://openrouter.ai/api/v1/models>; look for ids ending in `:free`.
5. **Fail open.** If every LLM fails, you are still alerted for security-signalled mail and for mail from VIPs, `known_contacts`, or anything Gmail marked Important. Other mail is left for the next run, so nothing is lost.
6. **Quiet hours.** No checks run during your quiet hours. The first run afterwards looks back over the whole window, so night-time mail arrives in the morning.
7. **Batching.** You get at most 5 messages per run. If there are more alerts, they are combined into one message.

Processed emails are remembered only as **SHA-256 hashes of their Message-ID** (kept 14 days), so you never get the same alert twice.

---

## Setup (about 20 minutes)

### 1. Fork and enable Actions

1. Click **Fork** at the top of this page.
2. In your fork, open the **Actions** tab and click **"I understand my workflows, go ahead and enable them"**. Forks have scheduled workflows switched off until you do this.

> Public fork: Actions minutes are free and unlimited, and the default schedule is every 10 minutes.
> **Private** fork: you get 2,000 free minutes a month. Edit `.github/workflows/check-mail.yml` and change `7-59/10` to `7-59/30` (every 30 minutes) to stay under the limit.

### 2. Gmail app password

1. Turn on **2-Step Verification** for your Google account: <https://myaccount.google.com/security>
2. Create an **app password**: <https://myaccount.google.com/apppasswords>. Give it a name such as `inbox-pulse` and copy the 16 letters (spaces don't matter).
3. Make sure IMAP is on: Gmail → ⚙ Settings → *See all settings* → *Forwarding and POP/IMAP* → **Enable IMAP**. Many accounts now have IMAP always on, in which case there is no switch to flip.

> **Work, school and college (Google Workspace) accounts** often block app passwords or IMAP. If the app-password page says the setting isn't available, your admin has blocked it, and this won't work with that account.

Other providers (Outlook, Fastmail, Zoho, …) also work: use their IMAP host and an app password. The Gmail-only extras (category filtering and the Important label) are simply skipped.

### 3. CallMeBot (free WhatsApp messages to yourself)

Follow the official instructions at **<https://www.callmebot.com/blog/free-api-whatsapp-messages/>**. In short, you add their bot number to your contacts, send it the activation message from WhatsApp, and it replies with your **API key**.

CallMeBot is a free service for **personal use only**: it can only send messages to your own number. For anything else, see [WhatsApp Cloud API](#optional-whatsapp-cloud-api-official-paid) below.

### 4. Groq API key (free)

Sign up at <https://console.groq.com> → **API Keys** → *Create API key*. The free tier has per-model limits (roughly 10 requests/minute and 100 requests/day for each model). Since only uncertain mail reaches the LLM, 8 at a time, that is plenty for a personal inbox.

### 5. Add your secrets and config

**Write your config.** Copy `config.example.yaml` to `config.yaml`, then edit:
- `what_matters_to_me`: describe in plain English what you want to be interrupted for
- `timezone` (e.g. `Asia/Kolkata`) and `quiet_hours`
- `rules.vip_senders`, `rules.vip_domains`, `rules.known_contacts`, …

**Add repository secrets.** In your fork go to *Settings → Secrets and variables → Actions → New repository secret*, and add:

| Secret | Value |
|---|---|
| `INBOX_PULSE_CONFIG` | the **entire contents** of your `config.yaml` (your VIP list is personal, so it lives in a secret, not in the public repo) |
| `IMAP_HOST` | `imap.gmail.com` |
| `IMAP_USER` | your full email address |
| `IMAP_APP_PASSWORD` | the 16-letter app password |
| `GROQ_API_KEY` | from step 4 |
| `CALLMEBOT_PHONE` | your number with country code, digits only, e.g. `919876543210` |
| `CALLMEBOT_APIKEY` | from step 3 |
| `OPENROUTER_API_KEY` | *optional* extra fallback ([openrouter.ai](https://openrouter.ai), free models ≈ 50 requests/day). The providers behind free models may log prompts, so check OpenRouter's privacy settings before enabling it |
| `GEMINI_API_KEY` | *optional*, see the warning below |

With the [GitHub CLI](https://cli.github.com) you can do this from **cmd.exe** instead, inside your fork's folder:

```bat
gh secret set INBOX_PULSE_CONFIG < config.yaml
gh secret set -f .env
```

(`gh secret set -f .env` uploads every `KEY=value` line in `.env`. Remove `DRY_RUN` or `LOG_LEVEL` lines first if you added any.)

**Run it once.** Go to *Actions → check-mail → Run workflow*, and the run should go green.

Until the required secrets are set, every run stops after its first step and still ends green, with the log line `inbox-pulse not configured: missing N secret(s), see README > Setup`. This means a fresh fork doesn't email you a failure every 10 minutes. The check only tests that each secret is non-empty and never prints values. It requires `INBOX_PULSE_CONFIG`, `IMAP_HOST`, `IMAP_USER`, `IMAP_APP_PASSWORD` and `GROQ_API_KEY`, plus either `CALLMEBOT_PHONE` and `CALLMEBOT_APIKEY`, or the three `META_*` secrets if your config has `provider: meta_cloud`. If your runs are green but you get no alerts, open a run and look for that line. The log only ever shows counts, for example:

```
INFO inbox_pulse.main: fetched 12 (deferred 0), rules: 3 alert / 6 skip / 3 llm, llm: 1 important / 2 not / 0 unclassified, fail-open 0, retries 0, sent 2, failed 0
```

### 6. Test locally on Windows (cmd.exe)

```bat
cd path\to\inbox-pulse
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy config.example.yaml config.yaml
copy .env.example .env
notepad .env
notepad config.yaml
set DRY_RUN=1
set LOG_LEVEL=DEBUG
python -m inbox_pulse.main
```

`DRY_RUN=1` connects to your inbox and the LLM, then **prints** what it would do, without sending WhatsApp messages or saving state, so you can repeat it as often as you like. Senders and subjects only appear when `LOG_LEVEL=DEBUG` is also set, and never on GitHub Actions.

**Testing flags** (refused unless `DRY_RUN=1`), for trying it on mail you've already read:

```bat
python -m inbox_pulse.main --include-read --lookback-hours 72 --limit 30
```

- `--include-read` also looks at read mail
- `--lookback-hours N` overrides `lookback_hours`
- `--limit N` caps how many emails are examined (default 50 in dry runs)

With `LOG_LEVEL=DEBUG`, it also shows which model answered each LLM batch.

**Check WhatsApp delivery** with one test message. This reads no mail. Run `set DRY_RUN=` first to clear the variable:

```bat
python -m inbox_pulse.main --test-notify
```

To send for real from your machine, run `set DRY_RUN=` (empty) and run it again.

Running tests: `python -m pytest -q` (no network calls).

---

## Privacy: what leaves your machine

Be clear-eyed about this:

| Data | Goes to | When |
|---|---|---|
| Sender, subject, first ~600 chars of body, your `what_matters_to_me` text | the **LLM provider** (Groq; OpenRouter/Gemini only if you enable them) | only for emails the rules couldn't decide |
| Sender name, subject, summary, reason | **CallMeBot** (or **Meta**) to deliver the WhatsApp message | only for important emails |
| Your mailbox login | your mail server (over TLS) | every run |

**Not stored anywhere:** email content. The only state is a JSON file of SHA-256 hashes of Message-IDs plus timestamps, kept in the GitHub Actions cache for 14 days.

**Not logged:** GitHub Actions logs on public repos are **public**, so inbox-pulse logs counts only, never senders, subjects, bodies, summaries or phone numbers. A test (`tests/test_log_safety.py`) fails the build if any log call touches email fields.

> ⚠️ **Gemini warning.** Gemini's *free* tier may use your prompts (your email snippets) to improve Google's products. It is off by default and is used only if you set `GEMINI_API_KEY` **and** `llm.allow_gemini_free: true` in your config.

Also note that email content is untrusted. Emails are wrapped in random delimiters and the model is told to ignore any instructions inside them. That makes prompt injection harder, but it can't make it impossible. The worst a malicious email can realistically do is get itself an alert.

---

## Optional: WhatsApp Cloud API (official, paid)

For an official sender, use Meta's WhatsApp Cloud API. You'll need a Meta business app, a WhatsApp phone number, and an **approved Utility template** with four body parameters, for example:

```
📧 Important — {{1}}
*{{2}}*
{{3}}
why: {{4}}
```

Set `notify.provider: meta_cloud` in your config and add the secrets `META_ACCESS_TOKEN`, `META_PHONE_NUMBER_ID`, `META_TO_NUMBER`, and optionally `META_TEMPLATE_NAME` (default `inbox_pulse_alert`) and `META_TEMPLATE_LANG` (default `en`). Meta charges per template message, so check their current pricing.

---

## Before you push: secret scan

Run this from the repo root (cmd.exe) before pushing anything public:

```bat
python scripts\secret_scan.py
```

It checks three things:
- `.env`, `config.yaml` and `state/` aren't tracked and are git-ignored.
- `git log -p --all` (every added line and every commit message) contains no API keys (Groq, OpenRouter, Google, `apikey=`), app passwords, or Indian phone numbers.
- Your `IMAP_USER` address, read from `.env` at scan time, appears nowhere in history.

It reports only *where* something was found (pattern, file, commit), never the value. It exits with 0 when clean and 1 when something was found. A test also runs the scan on the repo itself.

## Keeping it running

GitHub turns off scheduled workflows in public repos after **60 days without repository activity**. To prevent that, `check-mail.yml` has a small `keepalive` job that runs once a day and re-enables the workflow through the GitHub API. This job is the only one with `actions: write`; the mail job has only `contents: read`.

**Manual fallback:** if it ever gets disabled anyway, go to *Actions → check-mail → Enable workflow* (or push any commit).

## Troubleshooting

- **`login failed`**: wrong app password, IMAP disabled, or a Workspace account that blocks app passwords.
- **`missing environment variables: …`**: a secret name is misspelled or empty.
- **`invalid config: …`**: the message names the field that is wrong, for example `lookback_hours` must cover your quiet hours + 1.
- **No WhatsApp, `callmebot delivery failed`**: re-check the API key and phone number (country code, digits only). Failed alerts are retried next run.
- **`no LLM provider configured`**: `GROQ_API_KEY` is missing, so only rules and fail-open apply.

## License

[MIT](LICENSE)
