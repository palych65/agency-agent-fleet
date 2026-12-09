# Setup

Every channel is optional. A sensible order: Telegram and Claude first (so you can see
cards and talk to the assistant), then email, then Instagram, then the scheduled agents
one at a time. Keep `FLEET_DRY_RUN=1` until each step has earned your trust.

## 1. Install

```bash
git clone https://github.com/palych65/agency-agent-fleet.git
cd agency-agent-fleet
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
cp agency.example.json agency.json
```

Python 3.10 or newer. Without `reportlab`, invoices and briefs are written as HTML
instead of PDF; without `flask` the bot runs but cannot receive Instagram messages.

## 2. Describe your agency

Pick the closest preset in `.env` (`FLEET_PRESET=`), then fill in `agency.json`: your
agency's name, your first name, website, email sign-off, address and payment details
(they are printed on invoices), currency and invoice terms.

The preset's services are example figures. To use your own price list, rename
`services_example` to `services` in `agency.json` and list what you sell. Each service
needs an `id`, `name`, `unit`, `price` and a one-line `description`. The agents quote
only from this list.

Then read the preset's markdown files, especially `voice.md` and `rules.md`, and change
anything that is not how you work. `claims.md` matters before you switch on the blog: it
is the only source of facts about you that the marketing agents may publish.

```bash
.venv/bin/python fleet.py preset check <your-preset>
```

## 3. Claude

Two ways, pick one.

**API key.** Put `ANTHROPIC_API_KEY=` in `.env`. That is all the bot needs.

**Claude Code CLI on its own login.** Useful if you run the fleet on a Claude
subscription. Keep the login in its own folder, away from your personal one:

```bash
mkdir -p ~/.agency-fleet/secrets
CLAUDE_CONFIG_DIR=~/.agency-fleet/claude-config claude setup-token
# paste the token it prints into the file below, as one line: CLAUDE_CODE_OAUTH_TOKEN=...
nano ~/.agency-fleet/secrets/claude.env && chmod 600 ~/.agency-fleet/secrets/claude.env
```

Set `FLEET_LLM=cli` in `.env`. The bot then makes each call as a headless `claude -p`
run with every tool denied. If you copy a specific CLI build to
`~/.agency-fleet/bin/claude`, that pinned copy is used and never updates itself.

The scheduled agents always use the CLI. Their login is the same file: it may hold a
subscription token (`CLAUDE_CODE_OAUTH_TOKEN=`) or an API key (`ANTHROPIC_API_KEY=`).

## 4. Telegram

1. Talk to [@BotFather](https://t.me/BotFather), create a bot, copy its token into
   `TELEGRAM_BOT_TOKEN`.
2. Create a group for you and anyone else who runs the agency. Turning on **Topics**
   keeps emails, Instagram, clients, prospects, news and oversight apart; it also works
   as a plain group.
3. Add the bot to the group and make it an admin, so it can read messages and post in
   topics.
4. Send any message in the group, then open
   `https://api.telegram.org/bot<token>/getUpdates` in a browser. The `chat.id` (a
   negative number) goes in `TELEGRAM_CHAT_ID`. If you use topics, post once in each
   and copy each `message_thread_id` into the matching `TG_TOPIC_...` line.
5. Put your own Telegram user id (the `from.id` in the same output) in
   `TELEGRAM_ALLOWED_USERS`, comma-separated if there are several of you. Only these
   people can press buttons and give instructions.

```bash
.venv/bin/python fleet.py check
.venv/bin/python fleet.py run
```

Type `/help` in the group. Ask the assistant something. In a dry run everything on
Telegram is real; only what would go to a client is held back.

## 5. Email

For Gmail: turn on 2-Step Verification, create an
[app password](https://myaccount.google.com/apppasswords), and set `GMAIL_ADDRESS` and
`GMAIL_APP_PASSWORD`. For another mailbox set `IMAP_HOST` and `SMTP_HOST` as well.

On its first start the bot notes the newest message and begins from there, so it never
answers old mail. Reading leaves messages unread for you. Each real enquiry becomes a
card in the emails topic; newsletters, receipts and automated mail are dropped. In a dry
run, tapping Send records the email in `data/outbox/email.jsonl` and the card says so.

## 6. Instagram

You need an Instagram professional account (business or creator) and an app in the
[Meta developer dashboard](https://developers.facebook.com/) with the Instagram product
set up for messaging ("Instagram API with Instagram Login"). Follow Meta's current guide
for that product; the parts the fleet needs are:

| `.env` | Where it comes from |
|---|---|
| `IG_ACCESS_TOKEN` | A long-lived access token for your account, generated in the app's Instagram API setup |
| `IG_BUSINESS_ID` | Your Instagram account's id, shown next to the token |
| `IG_APP_SECRET` | The app secret (Settings, Basic). It proves webhook calls come from Meta |
| `IG_VERIFY_TOKEN` | Any random string you choose |

Meta must be able to reach the bot over HTTPS. Put `HOST:PORT` behind a reverse proxy
you already run, or a tunnel, and in the app's webhook settings enter
`https://<your-domain>/webhook` with the same verify token, then subscribe to the
`messages` field.

Things to know:

- A business can only reply within 24 hours of the person's last message. Outside that
  window a send is refused and the card or the Instagram topic says why.
- The API cannot start a conversation. That is why prospect messages are sent by hand.
- Long-lived tokens expire after a couple of months. `python fleet.py check` and
  `/status` tell you when the token is dead; renewing it is manual for now.
- Meta decides which accounts your app may message and whether it needs review. Check
  their documentation for your case.

## 7. Go live, one lane at a time

1. **Dry run with real traffic.** Leave `FLEET_DRY_RUN=1` for a few days. Read what the
   bot would have replied on Instagram (posted in the Instagram topic, marked as not
   delivered) and the cards it drafts. Edit `voice.md`, `rules.md` and
   `notes/assistant.md` until you would have sent those yourself. The fleet remembers
   its undelivered replies as if they had been sent, so when the dry run ends, move the
   `data/` folder aside and start live with a clean memory.
2. **Email first.** Email cannot go wrong on its own: every message waits for Send. Set
   `FLEET_DRY_RUN=0` when you are happy with the drafts.
3. **Instagram.** This is the lane that sends by itself. Watch the first conversations.
   Typing in a chat yourself takes it away from the bot until `/handback`.
4. **Keep the watchdog running** from the start: see below.

## 8. Keeping it running

```bash
.venv/bin/python agents/schedule.py cron        # prints crontab lines
.venv/bin/python agents/schedule.py launchd     # writes launchd plists (macOS) and prints how to load them
```

Both include three fixed entries: the bot itself, the watchdog check every 10 minutes
and the morning check at 08:15. Nothing is installed for you; the script only prints or
writes files. Set `WATCHDOG_RESTART_CMD` in `.env` if you want a stuck bot restarted.

## 9. Scheduled agents

They are all off to begin with. Read [agents/README.md](../agents/README.md), then
switch one on at a time in `agents/config.json`, running it by hand first:

```bash
agents/run_job.sh prospector --precheck-only      # free: what would it do?
agents/run_job.sh prospector --force --dry-run    # print the exact Claude command and prompt
agents/run_job.sh prospector --force --preview    # a real run; drafts go to a file, nothing is posted
```

## Where things are kept

| What | Where |
|---|---|
| Clients, messages, cards, invoices, rules, prospects | `data/fleet.db` (SQLite) |
| Invoices and briefs | `data/invoices/`, `data/briefs/` |
| What a dry run held back | `data/outbox/` |
| Logs: the app, every Claude call, cards, the assistant, agents | `data/logs/` |
| The director's verdicts | `data/oversight/reviews.jsonl` |
| Blog jobs, growth reports, the crawl of your site | `data/marketing/` |

Back up `data/`, `agency.json` and `.env`. Nothing else is yours alone.
