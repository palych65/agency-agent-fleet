# Scheduled agents

Agents that wake on a timer, next to the bot. Each one has:

- its own instructions (`agents/<name>/INSTRUCTIONS.md`) and run prompt;
- a narrow permission list (`claude-settings.json`): the few commands it may run, the
  one folder it may write to, and a deny list for secrets and everything client-related;
- a free Python precheck, so no Claude run happens unless there is work.

| Agent | Kind | Wakes | What it does | What it may never do | Human gate |
|---|---|---|---|---|---|
| `prospector` | Claude | every 30 min in working hours; discovery at two set times | Researches brands you forward with `/prospect`, finds new ones that fit your ideal client, drafts one specific first message each | Contact anyone, open a social network, read secrets or client data, write outside its drafts folder | You copy the opener and send it by hand |
| `news` | Python | once a day | Builds the industry digest from the preset's feeds | n/a | Goes to you only |
| `blog-writer` | Claude | on the preset's blog days | Writes one SEO post from the topic bank, the digest and the growth ideas | Publish, change stages except by `submit`, state a fact about you that is not in `claims.md` | The reviewer |
| `blog-reviewer` | Claude, a different model | when a post is in review | Checks every claim and link, approves or sends it back | Edit the post | Its approval publishes; after two rounds the job is held |
| `blog-publisher` | Python | every 30 min | Publishes approved posts | n/a | Guards: hash pinned at approval, validator re-run, daily cap, STOP file |
| `site-refresh` | Python | weekly | Crawls your own site, politely | n/a | Read-only |
| `seo-auditor` | Claude | weekly | Reads the crawl, writes this week's priorities | Change the site | Its output is advice |
| `growth` | Claude | weekly | A report, a to-do list with an owner for each item, post ideas, drafts of new pages | Publish or send anything | Drafts only |
| `site-director` | Claude | daily, or sooner when something is stuck | Publishes page drafts that pass the checks, holds or releases stuck jobs, writes a report | Edit a post or a draft | Weekly cap, STOP file; everything else is a line in its report for you |
| `director-daily` | Python | once a day | The director's daily review: what you had to correct, lessons proposed with Keep / No | n/a | A lesson is a rule only after Keep |

Settings for all of them are in `agents/config.json`. The marketing agents are described
in [docs/marketing.md](../docs/marketing.md).

## How a cycle runs

```
your scheduler, every interval_seconds
        |
        v
agents/runner.py <agent>
        |  lock (one run of an agent at a time)
        |  is Claude paused? (usage limit: same login as the bot)
        |  PRECHECK, plain Python, free: work / idle / problem
        v
   idle -> exit, nothing spent        problem -> one Telegram notice, not one per cycle
        |
        v  work
  one headless `claude -p` run: that agent's prompt + this cycle's context,
  its own settings file, no project settings, no MCP, no session saved,
  a time limit and a budget
        |
        v
  the agent can only act through `python3 -m fleet....` commands, which check
  everything it hands in (a draft's evidence, a post's claims, whose job it is)
        |
        v
  log line, full transcript in data/logs/<agent>/, cost tally, stuck detection
```

The Claude login is passed to the CLI through a pipe, never the environment, and the run
does not inherit the bot's `.env`.

## Running one by hand

```bash
python agents/runner.py --list
agents/run_job.sh prospector --precheck-only     # what it would do now; no Claude
agents/run_job.sh prospector --force --dry-run   # print the Claude command and the prompt
agents/run_job.sh prospector --force --preview   # a test cycle: drafts to a file, nothing posted or published
agents/run_job.sh prospector --force             # one real cycle now
```

## The trust ladder

Take each agent up one step at a time, and read the transcript in `data/logs/<agent>/`
for refused commands before the next step.

| Stage | What you do |
|---|---|
| 1. Precheck only | `--precheck-only` until what it says it would do looks right |
| 2. Dry run | `--force --dry-run`: read the prompt it would get |
| 3. Preview cycle | `--force --preview`: a real run with nothing posted. For the prospector, drafts land in `data/prospects/preview/` |
| 4. Live, gated | `"enabled": true` (and `"post_to_telegram": true` for the prospector), on its schedule |

Change one thing at a time: instructions, permissions, model or config. Then run a
preview cycle before going live again.

## Brakes

- Precheck: idle costs nothing.
- One run of an agent at a time, and a limit on Claude runs across agents.
- A time limit per run and a notional budget per run and per day (the CLI's own cost
  estimate).
- A usage limit pauses the agents and the bot together until the reset time.
- The prospector: a daily cap on drafts, a polite reader (robots.txt, a few pages per
  site per day, a week's back-off after a refusal), no social networks.
- Publishing: caps per day and per week, hashes pinned at approval, the STOP file
  (`data/marketing/STOP`).

## A note on the Claude Code CLI

The runner starts Claude with flags for headless use (`-p`, `--permission-mode dontAsk`,
`--settings`, `--setting-sources user`, `--tools`, `--strict-mcp-config`,
`--disable-slash-commands`, `--no-session-persistence`, `--output-format stream-json`,
`--max-budget-usd`, `--effort`). These can change between CLI versions. Pin the version
you tested (copy it to `~/.agency-fleet/bin/claude`) and, if a run fails to start,
compare `command()` in `agents/runner.py` with `claude --help`.
