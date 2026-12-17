# Fluxer Form Bot

Form Bot for a self-hosted Fluxer community: private entry exams, moderator review, optional Pending/Verified roles, and The Game word channel.

Upstream code came from another operator’s instance. The source keeps their requested attribution comment naming **ratdrome**.

## What it does

1. Detects a human joining the configured community.
2. Optionally assigns Pending, then creates a private `test-USER_ID` channel.
3. Candidate types `!start`. The bot loads `questions.json` / `config.json` (timer only if configured).
4. Graded multiple-choice answers are scored automatically. Open-ended answers, picture responses, and choices without a `correct` letter go to moderator review.
5. Results post to the private results destination as one message per attempt (summary and every answer together, with display name **and** durable member ID). That destination may be a text channel or a **forum/media** channel (one new post/thread per attempt; forum titles use the member ID). Optionally the same packet is mirrored to a second community. Completing a form does **not** auto-grant Verified.
6. An authorized reviewer types `!approve USER_ID` in the primary or crosspost results channel, or inside a result thread under a results forum; Verified is always granted in the exam community, the candidate's private test channel is deleted, and forum approval notices post in that attempt's existing result thread.
7. `!purge` (confirm with `y`) clears messages in a test or retake channel.
8. Enforces The Game rules in the configured game channel.

Test channels are deleted automatically when a candidate is approved. Channel permissions control access beyond Pending alone.

## Important files

| File | Purpose |
| --- | --- |
| `bighand.py` | Bot code |
| `.env` | Secrets and IDs (not committed) |
| `data/exam.db` | SQLite: exam attempts and `game_words` (created on first start) |
| `csw24.txt` / `extra_words.txt` | Game dictionary (loaded at startup; restart after edits) |
| `config.json` | Optional timer (`test_duration_minutes`) |
| `questions.json` | **Private** form questions (host-only; not in git). Copy from `questions.example.json` |

## Create the Fluxer application

On **your** instance (not public Fluxer):

1. User Settings → Developer → Applications → create e.g. **Form Bot**.
2. Leave “Require OAuth2 code grant” off. Keep Public bot off if this community only.
3. Copy the **bot token** (not the client secret).
4. OAuth2 URL builder: `bot` scope only; authorize into the target community.

Permissions: View Channels, Send Messages, Read Message History, Attach Files, Manage Channels, Manage Messages, Manage Roles / Manage Permissions as needed. Place the bot role above Pending and Verified.

### Channels and roles

- Create **Pending**, **Verified**, and moderator roles as needed.
- `#welcome`: instructions to open `test-USER_ID` and type `!start` (no welcome channel ID required).
- `#test-results`: private text channel **or** forum/media channel; bot + authorized mods only. Forum destinations get one new post per finished attempt (Create Posts / Send Messages in Threads as needed).
- Private test channels: bot creates them outside a category — do not sync overwrites away.
- Optional shared take-test and game channels via env vars below.

## Configuration

```bash
cp .env.example .env
# edit .env — at least FLUXER_BOT_TOKEN, FLUXER_API_URL, GUILD_ID,
# OWNER_ID, RESULTS_CHANNEL_ID, VERIFIED_ROLE_ID
```

| Variable | Required | Purpose |
| --- | --- | --- |
| `FLUXER_BOT_TOKEN` | yes | Bot token (or `secrets/fluxer_bot_token`) |
| `FLUXER_API_URL` | yes | API root, e.g. `https://chat.vetusdominium.com/api/v1` |
| `GUILD_ID` | yes | Community ID |
| `OWNER_ID` | yes | Owner / primary reviewer user ID |
| `RESULTS_CHANNEL_ID` | yes | Private results text channel or forum/media channel |
| `VERIFIED_ROLE_ID` | yes for `!approve` | Verified role |
| `PENDING_ROLE_ID` | no | Blank disables auto-Pending |
| `MODERATOR_ROLE_IDS` | no | Comma-separated role IDs in the exam guild; empty = owner only there |
| `TAKE_TEST_CHANNEL_ID` | no | Shared public test channel |
| `GAME_CHANNEL_ID` | no | The Game channel |
| `CROSSPOST_RESULTS_CHANNEL_ID` | no | Results text or forum channel in another community to mirror into |
| `CROSSPOST_MODERATOR_ROLE_IDS` | no | Role IDs **in that other guild** who may `!approve` there; empty = owner only |
| `DATA_DIR` | no | Default `.`; Compose sets `/data` |

Invite the bot to both communities when using crosspost. Verified / Pending role IDs always refer to the exam guild (`GUILD_ID`).

`config.json` and `questions.json` reload on each `!start`. `.env` and `bighand.py` changes need a restart.

**Do not commit `questions.json`.** Real questionnaires stay on the host only. For a new checkout:

```bash
cp questions.example.json questions.json
# edit questions.json with the private form
```

Compose bind-mounts `./questions.json` into the container read-only so form content is never baked into the image from git.

## Run with Docker

On this host Form Bot lives at `/home/admin/form-bot`.

```bash
cp .env.example .env
# fill IDs and token; optionally: printf '%s' "$TOKEN" > secrets/fluxer_bot_token
mkdir -p data
docker compose up -d --build
docker compose logs -f form-bot
```

Compose runs as UID/GID `1001` by default, read-only root filesystem, no capabilities, `./data` mounted at `/data` for `exam.db`.

Smoke check: wait for a connected log line, then `!ping` in the results channel. Owner may use `!setup_test` there to create their own private test channel.

### Deploy from GitHub

Pushes to `main` run `py_compile` then SSH `deploy form-bot` into the host allowlist (`/home/admin/deploy/deploy.sh`).

## Commands

- `!formhelp` — command list for candidates and operators

### Operators

- `!ping` — health in results channel
- `!setup_test` — owner-only private test channel (from primary results channel or a thread under a results forum)
- `!approve USER_ID` — grant Verified in the exam guild (and clear Pending if set), delete the private test channel, and post the approval in that attempt's result thread; works from the primary or crosspost results channel, or a result thread under a results forum
- `!purge` then `y` — wipe messages in the current test/retake channel

## Timer (`config.json`)

```json
{ "test_duration_minutes": null }
```

- `null` (default) — no deadline; the attempt stays active until the candidate finishes.
- Positive integer — expire the attempt after that many minutes.

## Questions format

- Graded multiple choice: uppercase letter `options` and a matching `correct` letter.
- Ungraded choice (Yes/No, affirmations): `options` only — omit `correct`; answer goes to moderator review.

```json
{
  "text": "Do you agree to the rules?",
  "type": "multiple_choice",
  "options": { "A": "Yes", "B": "No" }
}
```

- Open-ended: omit `options` / `correct`; one text message (not starting with `!`).
- Optional local image path under the bot folder (not remote URLs).
- Keep question text within about 1,500 characters.

## Reset one user’s exam attempts

Stop the container, then against `data/exam.db`:

```bash
sqlite3 data/exam.db "DELETE FROM exams WHERE user_id = 'USER_ID';"
# Current schema also uses exam_attempts — prefer:
sqlite3 data/exam.db "DELETE FROM exam_attempts WHERE user_id = 'USER_ID';"
docker compose up -d
```

Clear only The Game records (not exam attempts):

```bash
sqlite3 data/exam.db "DELETE FROM game_words;"
```
