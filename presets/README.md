# Presets: one folder per kind of agency

A preset tells the fleet how one kind of agency sells and delivers its work. It is plain
files: one JSON file of settings and seven markdown files the agents read on every run.
No code changes are needed to add or change one.

| Preset | Agency | Onboarding document |
|---|---|---|
| `photo-video-production` | Photo and video production studio | Creative brief |
| `app-development` | Mobile and web app studio | Product spec |
| `design-studio` | Brand identity, packaging and marketing design | Design brief |
| `marketing-agency` | Social, paid ads, email and content | Campaign plan |
| `web-agency` | Website design, build and care plans | Website brief |

Choose one with `FLEET_PRESET=<folder name>` in `.env`.

## What is in a preset

| File | Read by | What it holds |
|---|---|---|
| `preset.json` | everything | Services and example prices, the words that mark an enquiry, qualifying questions, what is not a lead, the onboarding document's sections, tracker stages, invoice terms, the ideal client and where to look for them, news topics and feeds, the blog plan |
| `voice.md` | replier, assistant, writers | How the agency writes in DMs and in email |
| `process.md` | replier, assistant | The steps from enquiry to delivery, so a client can be told what happens next |
| `rules.md` | replier, assistant, director | Prices, money, ownership, what is never agreed to, when to hand over to the owner |
| `onboarding.md` | brief writer | How to write the onboarding document, and what must never be guessed |
| `outreach.md` | prospector | The shape and rules of a first message to a business you found |
| `claims.md` | blog writer, reviewer, validator | The only facts about the agency that may be published |
| `topics.md` | blog writer | The topic bank: title, search term, the service page it links to |

Markdown files are read fresh on every run, so an edit applies at once, with no restart.

## Your own agency

Prices, your name and your payment details do not go in a preset. They go in
`agency.json` at the top of the project (copy `agency.example.json`), which is
git-ignored and sits on top of whichever preset you choose.

## Writing a new preset

1. Copy the closest folder: `cp -r presets/web-agency presets/my-agency`.
2. Set `"id"` in `preset.json` to the new folder name.
3. Rewrite each file for your trade. Keep the section structure of `rules.md` and
   `claims.md`: the director and the validator rely on those files existing, not on
   their exact wording.
4. Check it:

   ```bash
   python3 fleet.py preset check my-agency     # everything missing, as plain sentences
   python3 fleet.py preset feeds my-agency     # fetches each news feed once
   python3 fleet.py demo --preset my-agency    # the whole loop, offline, with your preset
   ```

Rules the checker enforces: tracker stages start with `enquiry`, include `quoted` and
end with `paid`; every blog schedule entry names one of the post types; every news feed
is an https RSS or Atom feed; no file is left thin or holding a placeholder.

A new preset for another kind of agency is a welcome pull request.
