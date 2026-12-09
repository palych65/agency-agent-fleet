# The marketing fleet

Five agents and two scripts that look after the agency's own website: they write and
publish blog posts, read the site once a week, audit it, plan what to do next, and add
new service pages. Everything they produce lives in `data/marketing/`. All of them start
switched off in `agents/config.json`.

The agents never talk to each other. They meet in files, and the only things an agent
can do are a handful of commands in `fleet/marketing/` that check who is calling.

## Who does what

| Name | Kind | When | What it does | Writes |
|---|---|---|---|---|
| `blog-writer` | Claude | posting days in the preset's `marketing.schedule` | Drafts one post, or fixes what the reviewer asked for | `blog/<job>/post.md` |
| `blog-reviewer` | Claude | when a post is waiting | Checks every claim and link, then approves or asks for changes | `blog/<job>/qa/review-r<n>.md` |
| `blog-publisher` | script | every cycle | Publishes approved posts through the site adapter | `published.json`, `blog/<job>/publish.json` |
| `site-refresh` | script | weekly | Reads your own site politely and lists what is on it | `site/inventory.json`, `site/pages/` |
| `seo-auditor` | Claude | weekly | Audits that reading and sets priorities | `seo/audit-<date>.md`, `seo/priorities.md` |
| `growth` | Claude | weekly | Report, to-do list, post ideas, up to two page drafts | `growth/` |
| `site-director` | Claude | daily, and when something is held | Decides on held jobs, publishes page drafts that pass | `director/report-<date>.md` |

A blog job is a folder named for its day and slot, such as `blog/2026-01-31-1/`.

## A blog post, stage by stage

```
DRAFTING --submit--> REVIEW --approve--> APPROVED --publisher--> PUBLISHED
                       |  ^
               changes |  | submit
                       v  |
                     CHANGES

HOLD      a "changes" verdict in the last review round, or a publish guard tripped
ERROR     the job ended three runner cycles at the same stage
REJECTED  ended by the site director or by you
```

- The writer can only `submit`, the reviewer can only give a `verdict`, the site
  director can only `hold`, `release` and `reject`. The writer and the reviewer are
  bound to the one job of their run.
- `marketing.review_rounds` (2 unless you change it) is how many reviews a post may
  have. A post still wrong in its last round goes to HOLD.
- `release` gives a held or stuck job one more review. A job with no post yet goes back
  to the writer.
- Every change of stage is kept in the job's `STATE.json` under `history`.

## The guards

All of these are plain code. No agent can edit them or talk its way past them.

| Guard | What it stops |
|---|---|
| Roles (`FLEET_AGENT`, `FLEET_JOB`) | An agent doing another agent's step, or touching another job |
| The validator, at submit, at approval and again at publish | Missing front matter, a title over 65 characters, a description outside 70 to 160, fewer than 600 words, no keyword in the title or opening, no link to the service page, non-https links |
| Honesty checks (posts and pages) | Hype words, long dashes, email addresses and phone numbers, anything shaped like a credential, guarantees and rankings, "as an AI", and any price that is not on your service list or in the preset's `claims.md` |
| Hash pinned at approval | A post that changed after the reviewer approved it (it goes to HOLD) |
| `site.max_posts_per_day` | More than that many posts in a day; the rest wait |
| `site.max_pages_per_week` | More than that many new pages in a week |
| New pages only | A page draft taking the address of a page already on your site (so no page is published until the site has been read once) |
| Review rounds | A writer and a reviewer going round in circles |
| Stuck detection | An agent that cannot finish a job and keeps being started |
| The STOP file | All publishing, at once |

What the agents may read, write and run is set per agent in
`agents/<name>/claude-settings.json`. Those lists assume the data folder is `./data`.

## Choosing a site adapter

Set `site.adapter` in `agents/config.json`.

**`folder`** (the default). Writes `<slug>.md` with front matter (title, date,
description, slug) into `site.folder.posts_dir` or `pages_dir`. Point those at the
content folders of your static site generator. Paths are relative to the project folder
unless they start with `/`.

**`wordpress`**. Uses the WordPress REST API. Set `site.wordpress.base_url` to the
site's https address, create an application password for a user who may edit posts and
pages, and put `WP_USER` and `WP_APP_PASSWORD` in `.env`. Content arrives with
`site.wordpress.status`: `draft` unless you change it to `publish`. Leave it on `draft`
until you trust what arrives. A page whose slug the fleet published before is updated,
not duplicated.

**`webhook`**. For any other site. Posts JSON to `SITE_WEBHOOK_URL`:
`{kind, title, slug, description, markdown, html}`. When `SITE_WEBHOOK_SECRET` is set,
the request carries `X-Fleet-Signature: sha256=<HMAC-SHA256 of the raw body>`; check it
before you accept anything. If your endpoint answers with `{"url": "..."}`, that address
is recorded as the post's address.

With `FLEET_DRY_RUN=1` no adapter is reached: what would have gone out is written to
`data/outbox/site.jsonl`, and the note in Telegram says it was a dry run.

## Switching it on, one agent at a time

1. Put your website in `agency.json` and make the preset's `claims.md` and `topics.md`
   your own. The price check uses your service list.
2. Choose the site adapter. Start with `folder`, or WordPress on `draft`.
3. Read the site once: `python3 -m fleet.marketing.crawl`. Then set `site-refresh` to
   `"enabled": true`.
4. Try the writer without spending anything, then for real:
   - `agents/run_job.sh blog-writer --precheck-only` shows whether it has work and what
     it would be told. On a posting day this also creates the day's job folder.
   - `agents/run_job.sh blog-writer --force --dry-run` prints the full prompt.
   - `agents/run_job.sh blog-writer --force --preview` runs it once. It writes a draft
     and changes no stage. Read `post.md` in the job folder.
   - When you are happy, set `"enabled": true`.
5. Do the same for `blog-reviewer`. It needs a post at REVIEW: after a preview the
   draft is still at DRAFTING, so hand it on yourself with
   `python3 -m fleet.marketing.state submit <job>`. Read its first reviews in the job's
   `qa/` folder.
6. Enable `blog-publisher` last of the three. Until then approved posts simply wait.
   The publisher is a script with no preview of its own: whatever is approved goes to
   the adapter you chose, which is why step 2 starts with a safe one.
7. Then `seo-auditor`, then `growth`. Read a week of their output before the last step.
8. Enable `site-director` last: it is the only agent that can put a page on the site.

`python agents/schedule.py launchd` (or `cron`) writes the schedule for whatever is
enabled.

## The STOP switch

```
touch data/marketing/STOP     # nothing is published from now on
rm data/marketing/STOP        # publishing resumes
```

While the file exists the publisher publishes nothing and page publishing is refused.
Drafting and reviewing carry on, so approved posts queue up and go out at the daily cap
once you remove the file. To stop those too, set the agents to `"enabled": false`.

## By hand

You are not bound by the agents' roles. From the project folder:

```
python3 -m fleet.marketing.state list
python3 -m fleet.marketing.state show 2026-01-31-1
python3 -m fleet.marketing.state release 2026-01-31-1 "checked the claim"
python3 -m fleet.marketing.state reject 2026-01-31-1 "not for us"
python3 -m fleet.marketing.state new            # start a post today
python3 -m fleet.marketing.validate 2026-01-31-1
python3 -m fleet.marketing.pages list
python3 -m fleet.marketing.pages publish product-photography
python3 -m fleet.marketing.publish              # one pass of the publisher
```
