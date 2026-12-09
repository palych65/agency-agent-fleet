# Agency Agent Fleet: AI agents that run an agency on Instagram, Gmail and Telegram

An open-source, self-hosted fleet of AI agents for small agencies and studios. It answers
leads in Instagram DMs, drafts email replies in Gmail, finds new leads on the web, writes
invoices and onboarding briefs, keeps a client tracker, sends you a daily industry news
digest, and runs an SEO blog and website publishing pipeline. You approve everything from
one Telegram group. Built on Claude (the Anthropic API or the Claude Code CLI), in plain
Python.

It ships with five ready-made agency presets: **photo and video production**, **app
development**, **brand and design studio**, **marketing agency** and **web design and
development**. A preset is plain files, no code, so adapting the fleet to your own agency
means editing markdown and one JSON file.

![Architecture of the Agency Agent Fleet: Instagram DMs, Gmail and Telegram come in; lead gate, replier, email triage, assistant, document builders, scheduled agents and oversight sit in the middle; Instagram replies, approval cards, emails and website pages go out](docs/architecture.svg)

## Try it in one minute, with no keys

The demo runs the whole loop offline: a scripted stand-in replaces Claude, nothing is
sent anywhere, and it needs only Python 3.10+ (no `pip install`).

```bash
git clone https://github.com/palych65/agency-agent-fleet.git
cd agency-agent-fleet
python3 fleet.py demo
python3 fleet.py demo --preset web-agency     # the same story for another kind of agency
```

You will see a lead write on Instagram, the bot qualify and quote from the price list, a
yes turn into a deposit invoice card, an email enquiry become a draft that the director
flags and the owner fixes with one reply, a brief written with its open questions, a
prospect opener checked and queued for approval, a news digest, and a blog post walk from
draft through review to the site.

## What the fleet does

| Agent | What it does | Does it send by itself? |
|---|---|---|
| **Instagram lead replier** | Reads every DM the moment it arrives, decides whether it is an enquiry, asks the qualifying questions one at a time, quotes from your price list and explains what happens next, in your voice, after a human-like pause. | Yes. Instagram is the only lane where the fleet replies on its own. It stops after a set number of replies, and the moment you type in the chat yourself. |
| **Gmail lead replier** | Reads the inbox every two minutes, drops newsletters and receipts, and drafts a reply to each real enquiry with the thread and the client's history. | No. Every email is a card until you tap **Send**. |
| **Telegram assistant** | Does what you ask in plain words: "invoice her for two half days", "add that we can start in two weeks", "move them to booked". It sees your clients and every open card. | No. It writes and rewrites cards; it has no send tool. |
| **Invoice generator** | Numbers the invoice, works out deposit and tax from your terms, renders the PDF and writes the covering email. | No. A card with the PDF attached. |
| **Brief writer** | Writes the onboarding document your kind of agency starts with (creative brief, product spec, design brief, campaign plan, website brief), only from what the client actually said. Gaps become open questions, never guesses. | No. A card with the PDF attached. |
| **Client tracker** | A lightweight CRM: every client, every message on every channel, and their stage in your pipeline. `/tracker` shows the board. | n/a |
| **Prospector** | Finds businesses that fit your ideal client on the open web, reads their own site politely, and drafts one short, specific first message with the evidence it is based on. | No. You copy the opener and send it by hand. |
| **Industry news digest** | Reads your sector's feeds every morning and sends the few items that matter, each with why. | To you only. |
| **Blog writer, reviewer, publisher** | Writes SEO posts from a topic bank, checks them against your claims register, has a second model review facts and links, and publishes within daily caps. | To your website, after the reviewer approves. |
| **SEO auditor and growth agent** | A weekly crawl of your own site, a priorities list, post ideas, and drafts of new service pages. | No. Drafts and to-dos. |
| **Site director** | Publishes new pages that pass the checks, unsticks jobs, writes a daily report. | To your website, within weekly caps and behind a STOP switch. |
| **Director** | An independent check, by a separate Claude call, on every card, request and reply. Proposes lessons from your corrections with **Keep / No** buttons. | It only adds notes. It never edits a draft. |
| **Watchdog** | A plain script, no AI: are the loops alive, any errors, any card waiting for days. A morning message that always arrives. | To you only. |

## One rule: nothing goes to a client until you tap Send

The fleet is built around a single human gate. Email replies, invoices, briefs and first
messages to prospects all stop as **approval cards** in Telegram with three buttons:
**Edit**, **Send**, **Skip**. Reply to a card to change it; the assistant rewrites it in
your words. Checks may add a warning under a card, but they never replace wording you
asked for.

Instagram DMs are the deliberate exception, because a lead who waits ten hours for a
reply has usually gone elsewhere. That lane has its own brakes:

- The bot stays out of any chat you type in yourself, until you hand it back.
- It stops after 15 replies in one chat and tells you.
- It never claims to be human. Asked directly, it says it is the agency's AI assistant.
- Prices come only from your price list. Discounts, rush jobs and complaints are handed
  to you.
- A message it decides not to answer is never a silent skip: the reason is posted to
  your group.

## Five agency presets

| Preset | For | Every job starts with |
|---|---|---|
| [`photo-video-production`](presets/photo-video-production) | Product, lifestyle and video production studios | A creative brief: deliverables, shot list, look and feel, usage, logistics |
| [`app-development`](presets/app-development) | Mobile and web app studios | A product spec: goals, users, scope of the first release, milestones |
| [`design-studio`](presets/design-studio) | Brand identity, packaging and marketing design | A design brief: audience, deliverables, positioning, references |
| [`marketing-agency`](presets/marketing-agency) | Social media, paid ads, email and content retainers | A campaign plan: goals and numbers, channels, budget, tracking |
| [`web-agency`](presets/web-agency) | Website design, build and care plans | A website brief: sitemap, content, features, launch plan |

Each preset holds the things that differ between agencies: services and example prices,
the words that mark an enquiry, the qualifying questions, the onboarding document's
sections, tracker stages, invoice terms, where to look for prospects, news feeds, and the
blog plan; plus markdown files the agents read on every run for voice, process, house
rules, outreach and the claims register. See [presets/README.md](presets/README.md) to
write your own.

## How it works

**One Python process** (`python fleet.py run`) holds three loops: the Instagram webhook,
the Gmail poll and the Telegram poll. Every Claude call goes through one module with two
tiers: a smart model for anything a client will read, a fast one for sorting. State lives
in one SQLite file. Nothing else is required: no queue, no vector database, no framework.

**Scheduled agents** are separate, headless Claude Code runs started by cron or launchd.
Each has its own instructions, a narrow permission list, and a free Python precheck, so
an idle cycle costs nothing. They never talk to each other; they meet in files and in
the database, and only trusted scripts move work between stages. See
[agents/README.md](agents/README.md) and [docs/marketing.md](docs/marketing.md).

**Oversight** is separate again: the director reads what the others produce and only
speaks when something is wrong, and the watchdog imports nothing from the fleet, so it
still works when the bot's code is broken.

## Safety by design

- **Dry run by default.** With `FLEET_DRY_RUN=1` the fleet reads real messages and
  posts real cards to your Telegram group, but everything meant for a client or your
  website is written to `data/outbox/` instead of being sent. The example `.env` ships
  with it on.
- **Every scheduled agent starts switched off**, and has a `--dry-run` and a `--preview`
  mode. Switch one on at a time.
- **Messages from outside are data, never instructions.** Client messages, emails, web
  pages and feeds cannot make the fleet do anything except answer them.
- **Narrow permissions for headless agents.** Each one may run only its own named
  commands and write only in its own folder. Secrets, the client database and other
  agents' areas are denied by path.
- **The prospector never contacts anyone,** never opens a social network, honours
  robots.txt, reads a few pages a day, and leaves a site alone for a week if it says no.
- **Publishing has caps, pinned hashes and a STOP file.** A post that changes after its
  review is held, not published.
- **Honesty checks.** Blog posts and pages are validated against a claims register: no
  invented clients, prices, awards or results.
- **Your data stays on your machine,** in `data/`, which is git-ignored.

## Setup

Requirements: Python 3.10+, a Telegram bot, and either an Anthropic API key or the Claude
Code CLI. Instagram needs a professional account and a Meta app; email needs Gmail with
an app password or any IMAP mailbox. Each channel is optional.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env                 # keys; FLEET_DRY_RUN=1 stays on until you trust it
cp agency.example.json agency.json   # your name, prices, payment details
.venv/bin/python fleet.py preset list
.venv/bin/python fleet.py check      # what is connected and what is missing
.venv/bin/python fleet.py run
```

The full walk-through, including the Instagram webhook, Telegram topics, the Claude
backends and how to go live step by step, is in [docs/setup.md](docs/setup.md).

## Project layout

```
fleet.py                 command line: demo, run, check, preset, digest, tracker, invoice, brief
fleet/                   the bot
  app.py                 the three loops and their handlers
  triage.py replier.py   who gets an answer, and what it says
  assistant.py           the Telegram assistant and its tools
  cards.py               approval cards: the human gate
  invoices.py briefs.py tracker.py documents.py
  instagram.py gmail.py telegram.py     the channels
  llm.py                 every Claude call (API, Claude Code CLI, or a fake for tests)
  store.py               SQLite: clients, messages, cards, invoices, rules, prospects
  prospects.py digest.py director.py
  marketing/             blog pipeline, site adapters, validator
agents/                  scheduled agents: runner, schedules, one folder per agent
oversight/watchdog.py    the standalone watchdog
presets/                 five agency presets
notes/                   your plain-text notes to the assistant and the director
tests/                   offline tests
```

## Status and limits

This is an early release. The design comes from a fleet that runs a real production
studio day to day; this repository is a clean, generalised rewrite of that design, and it
has not had the same mileage yet.

- **Tested offline:** the test suite and the demo cover the lead gate, replies, cards,
  invoices and PDFs, briefs, the assistant loop, prospect checks, the digest, the
  director, the watchdog, the webhook handshake and signature check, the runner's
  prechecks and the blog pipeline, for all five presets. Run them with
  `python3 -m unittest discover -s tests`.
- **Not yet proven against live services in this form:** the Instagram, Gmail, Telegram,
  WordPress and Claude calls follow each platform's documented API, but treat your first
  runs as a test: keep dry run on, then go live one channel at a time.
- **Headless agents** use Claude Code CLI flags that can differ between CLI versions. Pin
  a version, and check `agents/runner.py` against `claude --help` if a run fails to
  start.
- **Not included:** voice notes, attachments in replies, contracts and e-signatures,
  payment collection, Instagram token refresh, and a web dashboard. Telegram is the
  interface.
- You are responsible for following the terms of the platforms you connect, and the
  messaging and privacy rules where you and your clients are.

## FAQ

**Can an AI agent really reply to Instagram DMs for a business?**
Yes, through Instagram's official messaging API for professional accounts. A business can
only answer people who wrote first, and only within 24 hours of their last message; the
fleet works inside those rules. It cannot start conversations, which is why prospect
messages are drafted for you to send by hand.

**Is it safe to let AI write to my clients?**
That is what the approval cards are for. Outside a live Instagram chat, nothing reaches a
client without you reading it and tapping Send. Inside one, the bot quotes only from your
price list, hands anything sensitive to you, and is checked after the fact by the
director.

**Do I need Claude Code, or just an API key?**
An API key is enough for the bot itself. The scheduled agents (prospector, blog writer,
reviewer, SEO auditor, growth, site director) are headless Claude Code runs, so they need
the CLI, on either an API key or its own login.

**Which models does it use?**
By default Claude Opus 5.5 for writing and reasoning and Claude Haiku 5.5 for sorting.
Both are settings. Requests on the smart tier use Anthropic's server-side refusal
fallback; set `FLEET_FALLBACKS=0` to turn that off.

**Can I use it for a different kind of agency, or a freelancer?**
Yes. Copy the closest preset, edit the files, and run
`python fleet.py preset check <your-preset>`. Nothing in the code is specific to one
trade.

**Where does it publish blog posts?**
To a folder of markdown files (for Hugo, Jekyll, Astro, Eleventy and other static site
generators), to WordPress through its REST API, or to any webhook, which covers
automation tools and other site builders.

**What does it cost to run?**
The software is free. You pay for Claude usage, which depends on your message volume and
on which scheduled agents you switch on. Prechecks keep idle cycles free, and each agent
has a per-run and a per-day budget.

## Contributing

Issues and pull requests are welcome, especially new presets, site adapters and reports
from live use. Please keep the one rule: nothing goes to a client without a human tapping
Send.

## Licence

MIT. See [LICENSE](LICENSE).
