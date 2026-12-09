"""Tests for the marketing fleet: stages and who may change them, the validator, the site
adapters, page publishing, the runner's prechecks and stuck detection.

    python3 -m unittest tests.test_marketing -v

Every test runs in its own temporary data folder, in dry run unless it says otherwise,
with the clock, the agency and agents/config.json fixed. No test touches the network.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fleet import config, http, marketing, preset, store, telegram
from fleet.marketing import crawl, jobs, pages, publish, site, state, validate

ENV = ("FLEET_DATA", "FLEET_DRY_RUN", "FLEET_OFFLINE", "FLEET_AGENT", "FLEET_JOB", "FLEET_DRY", "FLEET_PREVIEW", "FLEET_PRESET",
       "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "WP_USER", "WP_APP_PASSWORD", "SITE_WEBHOOK_URL",
       "SITE_WEBHOOK_SECRET")
WEBSITE = "https://studio.test"
MONDAY = dt.date(2026, 12, 7)
SERVICES = [
    {"id": "packshot", "name": "Product photos on white", "unit": "per image", "price": 35, "description": "Clean images."},
    {"id": "styled", "name": "Styled product photography", "unit": "half day", "price": 650, "description": "Props and sets."},
]
FILLER = (
    "Start by laying every item out on a clean table so nothing is forgotten on the day.",
    "Wipe each surface with a soft cloth, because dust that the eye misses is obvious to a camera.",
    "Check that labels sit straight and that caps, lids and seals are free of marks.",
    "Pack two of everything where you can, so a dented box does not stop the shoot.",
    "Write a short list of the angles you need and tape it inside the parcel.",
    "Group the products by range, which saves the photographer from sorting them later.",
    "Leave price stickers and barcodes off unless they are part of the pack design.",
    "Tell the studio which items are samples and which have to come back to you.",
    "Send the parcel with tracking a few days early, so there is time to replace anything damaged.",
    "Keep a note of what you sent and when, and share it with whoever signs off the images.",
)


def run(main, *argv) -> int:
    """A module's command line, with what it prints kept off the test output."""
    with contextlib.redirect_stdout(io.StringIO()):
        return main(list(argv))


def post_text(drop: tuple = (), body: str = "", extra: str = "", **meta) -> str:
    """A post that passes the validator, unless the arguments break it on purpose."""
    fields = {"title": "How to prepare products for a photoshoot",
              "slug": "prepare-products-for-a-photoshoot",
              "description": "A practical checklist for getting your products ready for a studio shoot, from "
                             "cleaning and labelling to packing and sending them.",
              "keyword": "prepare products for a photoshoot", "type": "how-to", "pillar": "product-photography"}
    fields.update(meta)
    head = "\n".join(f"{k}: {v}" for k, v in fields.items() if k not in drop)
    if not body:
        filler = " ".join(FILLER[i % len(FILLER)] for i in range(42))
        body = (
            "Most problems on a shoot day start before the parcel is opened. This guide shows how to prepare "
            "products for a photoshoot so the time in the studio goes on pictures, not on cleaning. It follows "
            f"the way we work on [product photography]({WEBSITE}/product-photography) jobs, where a half day of "
            "styled work is from $650.\n\n"
            "## Clean, check and label\n\n"
            f"{filler}\n\n"
            "## Pack and send\n\n"
            "Carriers publish their own packing advice, for example the guides at "
            "[Parcel Help](https://help.parcel-example.org/packing) and "
            "[Post Guide](https://guide.post-example.org/fragile-items). Read the one for the service you use.\n\n"
            "1. Wrap each item on its own.\n2. Fill the gaps in the box.\n3. Put the list on top.\n")
    return f"---\n{head}\n---\n\n{body}\n{extra}\n"


class MarketingCase(unittest.TestCase):
    """A fresh data folder, a fixed agency and config, a settable clock, nothing sent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fleet-marketing-"))
        self._env = {key: os.environ.get(key) for key in ENV}
        for key in ENV:
            os.environ.pop(key, None)
        os.environ.update(FLEET_DATA=str(self.tmp / "data"), FLEET_DRY_RUN="1", FLEET_OFFLINE="1",
                          FLEET_PRESET="photo-video-production")
        self.agency(website=WEBSITE)
        self.settings = {
            "site": {"adapter": "folder", "max_posts_per_day": 1, "max_pages_per_week": 2, "crawl_max_pages": 5,
                     "folder": {"posts_dir": str(self.tmp / "site" / "posts"), "pages_dir": str(self.tmp / "site" / "pages")}},
            "marketing": {"review_rounds": 2},
            "agents": {"blog-writer": {"after": "06:30"}, "site-director": {"after": "21:30"},
                       "seo-auditor": {"weekday": "Sat", "after": "03:00"}, "growth": {"weekday": "Tue", "after": "03:30"},
                       "site-refresh": {"weekday": "Sun", "after": "04:00"}}}
        self.patch(site, "_file", lambda: self.settings)
        self.schedule = preset.load().section("marketing")["schedule"]
        self.post_day = next(iter(self.schedule))
        self.at(self.post_day, "10:00")
        self.patch(marketing, "now", lambda: self.clock)

    def tearDown(self):
        conn = getattr(store._local, "conn", None)
        if conn is not None:
            conn.close()
            store._local.conn = None
        for key, value in self._env.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def patch(self, target, name, value) -> None:
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def agency(self, **fields) -> None:
        config.save_json(self.tmp / "data" / "agency.json", dict({"name": "Test Studio", "services": SERVICES}, **fields))

    def at(self, day: str, time: str = "10:00", weeks: int = 0) -> None:
        """Set the clock to a weekday ("Mon".."Sun") and time in the test week."""
        date = MONDAY + dt.timedelta(days=marketing.DAYS.index(day) + 7 * weeks)
        self.clock = dt.datetime.combine(date, dt.time(*map(int, time.split(":"))))

    def live(self) -> list:
        """Leave dry run for one test. Telegram is caught, and whatever would reach the
        network is replaced by the test itself, so only the code under test acts."""
        os.environ.pop("FLEET_OFFLINE", None)
        os.environ["FLEET_DRY_RUN"] = "0"
        sent: list = []
        self.patch(telegram, "send", lambda text, **kw: sent.append(text) or 1)
        return sent

    def as_agent(self, name: str = "", job: str = "") -> None:
        for key, value in (("FLEET_AGENT", name), ("FLEET_JOB", job)):
            os.environ.pop(key, None)
            if value:
                os.environ[key] = value

    def job(self, slot: int = 1, **post) -> str:
        """A new job with a post written into it (still at DRAFTING)."""
        job = state.new(slot=slot)
        (state.job_dir(job) / "post.md").write_text(post_text(**post), encoding="utf-8")
        return job

    def approved(self, slot: int = 1, **post) -> str:
        job = self.job(slot, **post)
        self.assertTrue(state.submit(job)["ok"])
        self.assertTrue(state.verdict(job, "approve", "reads well")["ok"])
        return job

    def stage(self, job: str) -> str:
        return state.load(job)["stage"]


class StageTests(MarketingCase):

    def test_full_stage_walk(self):
        job = state.new()
        self.assertEqual(job, f"{self.clock.date()}-1")
        self.assertEqual(state.load(job)["type"], self.schedule[self.post_day])
        self.assertEqual(self.stage(job), "DRAFTING")

        refused = state.submit(job)                                   # nothing written yet
        self.assertFalse(refused["ok"])
        self.assertIn("post.md is missing or empty", refused["blocking"])
        self.assertEqual(self.stage(job), "DRAFTING")

        (state.job_dir(job) / "post.md").write_text(post_text(), encoding="utf-8")
        self.assertEqual(state.submit(job)["stage"], "REVIEW")
        self.assertTrue((state.job_dir(job) / "qa" / "validate.json").is_file())

        self.assertEqual(state.verdict(job, "changes", "tighten the opening")["stage"], "CHANGES")
        self.assertEqual(state.load(job)["round"], 2)
        self.assertEqual(state.submit(job)["stage"], "REVIEW")
        self.assertEqual(state.verdict(job, "approve", "good to go")["stage"], "APPROVED")
        pinned = state.load(job)["sha256"]
        self.assertEqual(pinned, hashlib.sha256((state.job_dir(job) / "post.md").read_bytes()).hexdigest())

        code, reason = publish.run()
        self.assertEqual(code, "work", reason)
        done = state.load(job)
        self.assertEqual(done["stage"], "PUBLISHED")
        self.assertEqual(done["url"], f"{WEBSITE}/blog/prepare-products-for-a-photoshoot")
        self.assertEqual([h["to"] for h in done["history"]],
                         ["DRAFTING", "REVIEW", "CHANGES", "REVIEW", "APPROVED", "PUBLISHED"])
        self.assertTrue(all(h["at"] and h["agent"] and h["note"] for h in done["history"]))
        self.assertEqual(done["history"][-1]["agent"], "blog-publisher")

        listed = publish.published()
        self.assertEqual(len(listed), 1)
        self.assertEqual(set(listed[0]), {"title", "slug", "url", "keyword", "type", "date"})
        self.assertTrue((state.job_dir(job) / "publish.json").is_file())
        kept = config.outbox("site")[-1]                              # dry run: recorded, not sent
        self.assertEqual((kept["kind"], kept["slug"], kept["url"]), ("post", "prepare-products-for-a-photoshoot", done["url"]))
        self.assertIn("Dry run, not published", config.outbox("telegram")[-1]["text"])
        self.assertEqual(config.outbox("telegram")[-1]["topic"], "general")
        self.assertEqual(publish.run()[0], "idle")

    def test_roles(self):
        job = self.job()
        self.as_agent("blog-reviewer")
        self.assertIn("may not submit", state.submit(job)["error"])
        self.as_agent("site-director")
        self.assertFalse(state.submit(job)["ok"])
        self.as_agent("blog-writer")
        self.assertTrue(state.submit(job)["ok"])
        for refused in (state.verdict(job, "approve", "fine"), state.hold(job, "no"), state.reject(job, "no"),
                        state.release(job), state.published(job, "https://x.test"), state.stuck(job)):
            self.assertFalse(refused["ok"])
            self.assertIn("blog-writer may not", refused["error"])
        with self.assertRaises(PermissionError):
            state.new(slot=2)
        self.assertEqual(self.stage(job), "REVIEW")

        self.as_agent("blog-reviewer")
        self.assertIn("review-r1.md first", state.verdict(job, "approve", "fine")["error"])   # an agent's verdict needs its review
        (state.job_dir(job) / "qa" / "review-r1.md").write_text("Checked every claim and link.", encoding="utf-8")
        self.assertFalse(state.verdict(job, "maybe", "hm")["ok"])
        self.assertFalse(state.verdict(job, "changes", "")["ok"])
        self.assertFalse(state.hold(job, "no")["ok"])
        self.assertTrue(state.verdict(job, "approve", "fine")["ok"])
        self.assertEqual(state.load(job)["history"][-1]["agent"], "blog-reviewer")

        self.as_agent("site-director")
        self.assertFalse(state.verdict(job, "approve", "fine")["ok"])
        self.assertEqual(state.hold(job, "one claim to check with the owner")["stage"], "HOLD")
        self.assertEqual(state.release(job, "checked")["stage"], "REVIEW")
        self.assertEqual(state.reject(job, "not for us")["stage"], "REJECTED")
        self.assertFalse(state.release(job)["ok"])                    # a rejected job is over
        logged = [a["action"] for a in pages.actions()]
        self.assertEqual(logged, ["hold", "release", "reject"])       # the director's decisions, in its own log

    def test_job_binding(self):
        first, second = self.job(1), self.job(2, slug="another-post")
        self.as_agent("blog-writer", job=first)
        refused = state.submit(second)
        self.assertFalse(refused["ok"])
        self.assertIn(f"bound to job {first}", refused["error"])
        self.assertFalse(state.show(second)["ok"])
        self.assertEqual(run(validate.main, second), 2)
        self.assertEqual(self.stage(second), "DRAFTING")
        self.assertTrue(state.show(first)["ok"])
        self.assertTrue(state.submit(first)["ok"])
        self.assertFalse(state.submit("../../etc")["ok"])             # not a job id: never a path

    def test_dry_refuses_every_transition(self):
        job = self.job()
        os.environ["FLEET_DRY"] = "1"
        for refused in (state.submit(job), state.hold(job), state.reject(job)):
            self.assertFalse(refused["ok"])
            self.assertIn("dry run", refused["error"])
        self.assertEqual(self.stage(job), "DRAFTING")
        self.assertEqual(len(state.load(job)["history"]), 1)
        self.assertEqual(run(state.main, "list"), 0)                     # reading is still fine

    def test_review_rounds_used_up(self):
        job = self.job()
        state.submit(job)
        self.assertEqual(state.verdict(job, "changes", "sources missing")["stage"], "CHANGES")
        state.submit(job)
        held = state.verdict(job, "changes", "still no sources")
        self.assertEqual(held["stage"], "HOLD")
        self.assertIn("review rounds used up", state.load(job)["history"][-1]["note"])
        self.assertFalse(state.submit(job)["ok"])

        self.assertEqual(state.release(job)["stage"], "REVIEW")       # one more review, and only one
        self.assertEqual(state.load(job)["round"], 3)
        self.assertEqual(state.verdict(job, "changes", "no")["stage"], "HOLD")

    def test_edit_after_approval_is_held(self):
        job = self.approved()
        post = state.job_dir(job) / "post.md"
        post.write_text(post.read_text(encoding="utf-8") + "\nOne more line, added after the review.\n", encoding="utf-8")
        code, reason = publish.run()
        self.assertEqual(code, "work")
        self.assertIn("held", reason)
        self.assertEqual(self.stage(job), "HOLD")
        self.assertIn("changed after it was approved", state.load(job)["history"][-1]["note"])
        self.assertEqual(publish.published(), [])
        self.assertEqual(config.outbox("site"), [])

    def test_blocker_at_publish_time_is_held(self):
        job = self.approved()
        self.agency(website=WEBSITE, services=[SERVICES[0]])          # the price in the post left the service list
        self.assertEqual(publish.run()[0], "work")
        self.assertEqual(self.stage(job), "HOLD")
        self.assertIn("$650", state.load(job)["history"][-1]["note"])

    def test_approve_needs_a_clean_validator(self):
        job = self.job()
        state.submit(job)
        post = state.job_dir(job) / "post.md"
        post.write_text(post_text(extra="Our stunning results speak for themselves."), encoding="utf-8")
        refused = state.verdict(job, "approve", "fine")
        self.assertFalse(refused["ok"])
        self.assertEqual(self.stage(job), "REVIEW")

    def test_release_without_a_post_goes_back_to_the_writer(self):
        job = state.new()
        for _ in range(state.STUCK_CYCLES):
            state.stuck(job)
        self.assertEqual(self.stage(job), "ERROR")
        self.assertEqual(state.release(job)["stage"], "DRAFTING")

    def test_command_line(self):
        job = self.job()
        self.assertEqual(run(state.main, "show", job), 0)
        self.assertEqual(run(state.main, "submit", job), 0)
        self.assertEqual(run(state.main, "verdict", job, "changes", "fix", "the", "intro"), 0)
        self.assertEqual(state.load(job)["history"][-1]["note"], "fix the intro")
        self.assertEqual(run(state.main, "verdict", job, "approve"), 1)  # not at REVIEW
        self.assertEqual(run(state.main, "nonsense"), 2)
        self.assertEqual(run(state.main, "new"), 1)                      # today's job exists


class ValidatorTests(MarketingCase):

    def check(self, **post) -> dict:
        folder = self.tmp / "post"
        folder.mkdir(exist_ok=True)
        (folder / "post.md").write_text(post_text(**post), encoding="utf-8")
        return validate.validate(folder)

    def assertBlocked(self, needle: str, **post) -> None:
        blocking = self.check(**post)["blocking"]
        self.assertTrue(any(needle in line for line in blocking), f"{needle!r} not in {blocking}")

    def test_good_post_passes(self):
        result = self.check()
        self.assertEqual(result["blocking"], [])
        self.assertEqual(result["warnings"], [])
        self.assertGreaterEqual(result["words"], validate.MIN_WORDS)

    def test_front_matter(self):
        self.assertBlocked('"pillar" is missing', drop=("pillar",))
        self.assertBlocked('"description" is missing', drop=("description",))
        self.assertBlocked("the title is", title="How to prepare products for a photoshoot when you have never done one")
        self.assertBlocked("the description is", description="Too short.")
        self.assertBlocked("the slug", slug="Prepare_Products")
        self.assertBlocked("not one of the service pages", pillar="weddings")
        self.assertBlocked("no front matter", body="Just text.", drop=("title", "slug", "description", "keyword", "type", "pillar"))

    def test_shape(self):
        self.assertBlocked("the minimum is 600", body="Too short to publish.")
        self.assertBlocked("is not in the title", title="Getting ready for the studio")
        self.assertBlocked("no link to the pillar page", pillar="product-video")
        self.assertBlocked("is not in the first 150 words", keyword="reflective packaging",
                           title="Reflective packaging", extra="Later on: reflective packaging.")

    def test_honesty(self):
        self.assertBlocked('hype: "stunning"', extra="The results are stunning.")
        self.assertBlocked('hype: "next level"', extra="Take your shop to the next-level.")
        self.assertBlocked("a long dash", extra="Clean it " + chr(0x2014) + " then pack it.")
        self.assertBlocked("a long dash", extra="Allow 3" + chr(0x2013) + "5 days.")
        self.assertBlocked("a price that is not on the service list", extra="A full day is $2,400.")
        self.assertBlocked("a price that is not on the service list", extra="Budget 300 EUR for props.")
        self.assertBlocked("an email address", extra="Write to hello@studio.test to book.")
        self.assertBlocked("a phone number", extra="Call +44 20 7946 0958 to book.")
        self.assertBlocked("a credential", extra="Use the token: a8Kq2LmZ91xTr5VbN03cYw7e in the form.")
        self.assertBlocked('"guaranteed"', extra="Delivery in two weeks, guaranteed.")
        self.assertBlocked('"number one"', extra="We are the number one studio in town.")
        self.assertBlocked('"as an AI"', extra="As an AI, I cannot hold a camera.")
        self.assertBlocked("not https", extra="See http://old.example.org/guide for more.")

    def test_listed_prices_and_plain_numbers_are_fine(self):
        extra = ("White background images are from $35 per image, or 650 USD for a half day. "
                 "Export at 2000 x 2000 pixels, checked on 2026-12-01, for ISO 100 200 400 tests.")
        self.assertEqual(self.check(extra=extra)["blocking"], [])

    def test_warnings(self):
        result = self.check(body=" ".join(FILLER[i % len(FILLER)] for i in range(45))
                            + f" How to prepare products for a photoshoot: see {WEBSITE}/product-photography.")
        self.assertEqual(len(result["warnings"]), 2)                  # no H2, no external links
        stuffed = self.check(extra="Prepare products for a photoshoot. " * 12)
        self.assertTrue(any("stuffing" in w for w in stuffed["warnings"]))

    def test_check_text_alone(self):
        self.assertEqual(validate.check_text("Twelve images on white, from $35 each, ready for your shop."), [])
        self.assertEqual(len(validate.check_text("World-class images that unlock sales. We guarantee it.")), 3)

    def test_command_line_writes_the_result(self):
        job = self.job(extra="A seamless process.")
        self.assertEqual(run(validate.main, job), 1)
        saved = config.load_json(state.job_dir(job) / "qa" / "validate.json", {})
        self.assertTrue(any("seamless" in line for line in saved["blocking"]))
        (state.job_dir(job) / "post.md").write_text(post_text(), encoding="utf-8")
        self.assertEqual(run(validate.main, job), 0)
        self.assertEqual(run(validate.main, "2020-01-01-1"), 2)          # no such job


class SiteTests(MarketingCase):

    def test_markdown_to_html(self):
        page = site.markdown_to_html(
            "# Title\n\nA **bold** and *italic* line with `code` and a [link](https://studio.test/a_b_c).\n"
            "Same paragraph.\n\n- one\n- two\n\n1. first\n2. second\n\n> quoted\n\n---\n\n```\nx < y\n```\n\n### Small")
        for piece in ("<h1>Title</h1>", "<strong>bold</strong>", "<em>italic</em>", "<code>code</code>",
                      '<a href="https://studio.test/a_b_c">link</a>', "line with", "Same paragraph.</p>",
                      "<ul>\n<li>one</li>\n<li>two</li>\n</ul>", "<ol>\n<li>first</li>\n<li>second</li>\n</ol>",
                      "<blockquote><p>quoted</p></blockquote>", "<hr>", "<pre><code>x &lt; y</code></pre>",
                      "<h3>Small</h3>"):
            self.assertIn(piece, page)

    def test_markdown_is_escaped(self):
        page = site.markdown_to_html('<script>alert(1)</script>\n\n[x](javascript:alert(1)) <img src=x onerror="y">\n\n'
                                     '[ok](https://a.test/?q="><b>)')
        self.assertNotIn("<script", page)
        self.assertNotIn("<img", page)
        self.assertNotIn("<b>", page)
        self.assertNotIn('href="javascript', page)
        self.assertIn("&lt;script&gt;", page)

    def test_folder_adapter_cap_and_stop(self):
        sent = self.live()
        first = self.approved(1)
        second = self.approved(2, slug="second-post")
        target = self.tmp / "site" / "posts" / "prepare-products-for-a-photoshoot.md"

        marketing.path("STOP").write_text("", encoding="utf-8")
        code, reason = publish.run()
        self.assertEqual(code, "idle")
        self.assertIn("STOP", reason)
        self.assertFalse(target.exists())
        self.assertEqual(self.stage(first), "APPROVED")

        marketing.path("STOP").unlink()
        code, reason = publish.run()
        self.assertEqual(code, "work", reason)
        self.assertIn("cap", reason)                                  # one a day: the second waits
        written = target.read_text(encoding="utf-8")
        self.assertTrue(written.startswith('---\ntitle: "How to prepare products for a photoshoot"\n'))
        self.assertIn(f"date: {self.clock.date()}", written)
        self.assertIn("slug: prepare-products-for-a-photoshoot", written)
        self.assertIn("## Clean, check and label", written)
        self.assertNotIn("pillar:", written)
        self.assertEqual((self.stage(first), self.stage(second)), ("PUBLISHED", "APPROVED"))
        self.assertEqual(publish.run()[0], "idle")
        self.assertFalse((self.tmp / "site" / "posts" / "second-post.md").exists())
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("Published on the blog: How to prepare products"))
        self.assertEqual(config.outbox("site"), [])

        self.clock += dt.timedelta(days=1)
        self.assertEqual(publish.run()[0], "work")
        self.assertTrue((self.tmp / "site" / "posts" / "second-post.md").is_file())
        self.assertEqual([p["slug"] for p in publish.published()], ["prepare-products-for-a-photoshoot", "second-post"])

    def test_a_published_slug_is_never_overwritten(self):
        self.live()
        self.approved(1)
        publish.run()
        self.clock += dt.timedelta(days=1)
        again = self.approved(1)                                      # a new day, the same slug
        publish.run()
        self.assertEqual(self.stage(again), "HOLD")
        self.assertIn("already published", state.load(again)["history"][-1]["note"])

    def test_site_refusal_leaves_the_job_approved(self):
        self.live()
        job = self.approved()
        self.settings["site"]["adapter"] = "carrier-pigeon"
        code, reason = publish.run()
        self.assertEqual(code, "problem")
        self.assertIn("unknown site adapter", reason)
        self.assertEqual(self.stage(job), "APPROVED")

    def test_dry_run_records_instead_of_writing(self):
        url = site.publish_page({"title": "Product video", "slug": "product-video", "description": "d"}, "# Hello")
        self.assertEqual(url, f"{WEBSITE}/product-video")
        self.assertEqual(config.outbox("site")[-1]["kind"], "page")
        self.assertFalse((self.tmp / "site").exists())
        with self.assertRaises(site.SiteError):
            site.publish_post({"title": "T", "slug": "../escape"}, "x")

    def test_wordpress_updates_an_existing_page(self):
        self.live()
        self.settings["site"].update(adapter="wordpress", wordpress={"base_url": "https://wp.test/", "status": "draft"})
        os.environ.update(WP_USER="editor", WP_APP_PASSWORD="abcd efgh ijkl")
        calls: list = []

        def get_json(url, params=None, headers=None, timeout=20):
            calls.append(("GET", url, params, headers))
            return 200, [{"id": 42}]

        def post_json(url, payload, params=None, headers=None, timeout=20):
            calls.append(("POST", url, payload, headers))
            return 200, {"id": 42, "link": "https://wp.test/product-video/"}

        with mock.patch.object(http, "get_json", get_json), mock.patch.object(http, "post_json", post_json):
            url = site.publish_page({"title": "Product video", "slug": "product-video", "description": "Short films."},
                                    "# Product video\n\nText.")
            self.assertEqual(url, "https://wp.test/product-video/")
            self.assertEqual(calls[0][1], "https://wp.test/wp-json/wp/v2/pages")
            self.assertEqual(calls[0][2]["slug"], "product-video")
            self.assertEqual(calls[1][1], "https://wp.test/wp-json/wp/v2/pages/42")
            self.assertEqual(calls[1][2], {"title": "Product video", "content": "<h1>Product video</h1>\n<p>Text.</p>",
                                           "excerpt": "Short films.", "slug": "product-video", "status": "draft"})
            self.assertTrue(calls[1][3]["Authorization"].startswith("Basic "))
            site.publish_post({"title": "A post", "slug": "a-post"}, "Text.")
            self.assertEqual(calls[-1][1], "https://wp.test/wp-json/wp/v2/posts")

        def refused(url, payload, params=None, headers=None, timeout=20):
            return 401, {"message": "Sorry, abcd efgh ijkl is not allowed"}

        with mock.patch.object(http, "post_json", refused):
            with self.assertRaises(site.SiteError) as caught:
                site.publish_post({"title": "A post", "slug": "a-post"}, "Text.")
        self.assertIn("WP_APP_PASSWORD", str(caught.exception))
        self.assertNotIn("abcd efgh", str(caught.exception))

    def test_webhook_is_signed(self):
        self.live()
        self.settings["site"]["adapter"] = "webhook"
        os.environ.update(SITE_WEBHOOK_URL="https://hooks.test/in/abc", SITE_WEBHOOK_SECRET="shared-secret")
        seen: dict = {}

        def request(method, url, *, params=None, json_body=None, data=None, headers=None, timeout=20):
            seen.update(method=method, url=url, data=data, headers=headers)
            return 200, b'{"url": "https://studio.test/journal/a-post"}', {}

        with mock.patch.object(http, "request", request):
            url = site.publish_post({"title": "A post", "slug": "a-post", "description": "About."}, "Some *text*.")
        self.assertEqual(url, "https://studio.test/journal/a-post")
        sent = json.loads(seen["data"])
        self.assertEqual(sent, {"kind": "post", "title": "A post", "slug": "a-post", "description": "About.",
                                "markdown": "Some *text*.", "html": "<p>Some <em>text</em>.</p>"})
        expected = hmac.new(b"shared-secret", seen["data"], hashlib.sha256).hexdigest()
        self.assertEqual(seen["headers"]["X-Fleet-Signature"], f"sha256={expected}")

        with mock.patch.object(http, "request", lambda *a, **kw: (500, b"no", {})):
            with self.assertRaises(site.SiteError) as caught:
                site.publish_post({"title": "A post", "slug": "a-post"}, "Text.")
        self.assertNotIn("hooks.test", str(caught.exception))

    def test_settings_fall_back_to_defaults(self):
        self.settings.clear()
        self.assertEqual(site.settings()["adapter"], "folder")
        self.assertEqual(site.settings()["max_posts_per_day"], 1)
        self.assertEqual(site.marketing_settings()["review_rounds"], 2)
        self.assertEqual(site.agent_settings("growth"), {})


class PagesTests(MarketingCase):

    def draft(self, name: str, extra: str = "", **meta) -> None:
        """A page draft that passes the checks, in growth/pages/<name>.md."""
        fields = {"title": "Product video for small brands", "slug": name, "keyword": "product video",
                  "description": "Short product video for social and ads: how a shoot is planned, shot and "
                                 "edited, and what you get at the end."}
        fields.update(meta)
        body = "## What you get\n\n" + " ".join(FILLER[i % len(FILLER)] for i in range(20)) + f"\n\n{extra}\n"
        path = pages.drafts_dir() / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("---\n" + "\n".join(f"{k}: {v}" for k, v in fields.items()) + f"\n---\n\n{body}", encoding="utf-8")

    def test_check(self):
        self.draft("product-video")
        clean = pages.check("product-video")
        self.assertEqual((clean["blocking"], clean["warnings"]), ([], []))
        self.draft("styled-shoots", extra="A world-class studio, from $999.")
        blocking = pages.check("styled-shoots")["blocking"]
        self.assertTrue(any("world-class" in line for line in blocking))
        self.assertTrue(any("$999" in line for line in blocking))
        self.draft("wrong-name", slug="other-name")
        self.assertTrue(any("not the file name" in line for line in pages.check("wrong-name")["blocking"]))
        self.assertTrue(pages.check("no-such-draft")["blocking"])
        self.assertTrue(pages.check("../state")["blocking"])
        self.assertEqual(run(pages.main, "check", "styled-shoots"), 1)
        self.assertEqual(run(pages.main, "list"), 0)

    def test_only_the_site_director_publishes(self):
        self.draft("product-video")
        for agent in ("growth", "blog-writer", "seo-auditor"):
            self.as_agent(agent)
            refused = pages.publish("product-video")
            self.assertFalse(refused["ok"])
            self.assertIn("may not publish pages", refused["error"])
        self.assertEqual(pages.actions(), [])

        self.as_agent("site-director")
        done = pages.publish("product-video")
        self.assertEqual(done, {"ok": True, "slug": "product-video", "url": f"{WEBSITE}/product-video", "warnings": []})
        line = pages.actions()[-1]
        self.assertEqual((line["action"], line["slug"], line["agent"]), ("publish_page", "product-video", "site-director"))
        self.assertEqual(pages.waiting(), [])
        self.assertIn("has not changed", pages.publish("product-video")["error"])

    def test_weekly_cap(self):
        for slug in ("page-one", "page-two", "page-three"):
            self.draft(slug)
        self.assertTrue(pages.publish("page-one")["ok"])
        self.assertTrue(pages.publish("page-two")["ok"])
        refused = pages.publish("page-three")
        self.assertFalse(refused["ok"])
        self.assertIn("cap of 2", refused["error"])
        self.at(self.post_day, weeks=1)
        self.assertTrue(pages.publish("page-three")["ok"])

    def test_other_guards(self):
        self.draft("product-video")
        marketing.path("STOP").write_text("", encoding="utf-8")
        self.assertIn("STOP", pages.publish("product-video")["error"])
        marketing.path("STOP").unlink()
        os.environ["FLEET_DRY"] = "1"
        self.assertIn("dry run", pages.publish("product-video")["error"])
        del os.environ["FLEET_DRY"]
        self.draft("styled-shoots", extra="Guaranteed delivery.")
        self.assertIn("blocking", pages.publish("styled-shoots"))
        self.assertEqual(pages.actions(), [])

    def test_a_page_already_on_the_site_is_not_overwritten(self):
        config.save_json(marketing.path("site", "inventory.json"), {"pages": [{"url": f"{WEBSITE}/about/"}]})
        self.draft("about")
        self.assertTrue(any("already has a page at /about" in line for line in pages.check("about")["blocking"]))
        self.assertFalse(pages.publish("about")["ok"])

    def test_folder_adapter_writes_the_page(self):
        self.live()
        self.draft("product-video")
        self.assertIn("has not been read yet", pages.publish("product-video")["error"])
        config.save_json(marketing.path("site", "inventory.json"), {"pages": [{"url": f"{WEBSITE}/"}]})
        self.assertTrue(pages.publish("product-video")["ok"])
        written = (self.tmp / "site" / "pages" / "product-video.md").read_text(encoding="utf-8")
        self.assertIn('title: "Product video for small brands"', written)
        self.assertIn("## What you get", written)


class JobsTests(MarketingCase):

    def test_writer_starts_todays_job_on_a_posting_day(self):
        self.at(self.post_day, "05:00")
        self.assertEqual(jobs.precheck("blog-writer")[0], "idle")     # before the agent's "after" time
        self.assertEqual(state.jobs(), [])

        self.at(self.post_day, "10:00")
        config.save_json(config.data("news", f"{self.clock.date()}.json"),
                         {"picks": [{"title": "A trend", "link": "https://news.test/a", "source": "Feed", "why": "Because."}]})
        code, reason, ctx = jobs.precheck("blog-writer")
        self.assertEqual(code, "work", reason)
        job = f"{self.clock.date()}-1"
        self.assertEqual((ctx["job"], ctx["stage"]), (job, "DRAFTING"))
        self.assertEqual(ctx["type"]["id"], self.schedule[self.post_day])
        self.assertTrue(ctx["type"]["what"])
        self.assertEqual(ctx["topics"], "presets/photo-video-production/topics.md")
        self.assertEqual(ctx["claims"], "presets/photo-video-production/claims.md")
        self.assertIn("product-photography", [p["slug"] for p in ctx["pillar_pages"]])
        self.assertEqual(ctx["news"][0]["title"], "A trend")
        self.assertEqual(state.load(job)["history"][0]["agent"], "runner")
        json.dumps(ctx)                                               # the runner prints it as JSON

        self.assertEqual(jobs.precheck("blog-writer")[2]["job"], job)  # the same job until it moves on
        self.assertEqual(len(state.jobs()), 1)
        (state.job_dir(job) / "post.md").write_text(post_text(), encoding="utf-8")
        state.submit(job)
        self.assertEqual(jobs.precheck("blog-writer")[0], "idle")     # today's post is under way
        state.verdict(job, "changes", "add a source for the packing advice")
        code, _, ctx = jobs.precheck("blog-writer")
        self.assertEqual((code, ctx["stage"], ctx["round"]), ("work", "CHANGES", 2))
        self.assertEqual(ctx["verdict"], "add a source for the packing advice")

    def test_writer_is_idle_on_other_days_unless_forced(self):
        quiet = next((d for d in marketing.DAYS if d not in self.schedule), None)
        if quiet is None:
            self.skipTest("the preset posts every day")
        self.at(quiet, "10:00")
        self.assertEqual(jobs.precheck("blog-writer")[0], "idle")
        self.assertEqual(state.jobs(), [])
        code, _, ctx = jobs.precheck("blog-writer", force=True)
        self.assertEqual(code, "work")
        self.assertTrue(ctx["type"]["id"])

    def test_published_titles_reach_the_writer(self):
        self.approved()
        publish.run()
        self.at(self.post_day, "10:00", weeks=1)
        ctx = jobs.precheck("blog-writer")[2]
        self.assertEqual(ctx["published"][0]["title"], "How to prepare products for a photoshoot")

    def test_reviewer_picks_the_oldest_job_in_review(self):
        self.assertEqual(jobs.precheck("blog-reviewer")[0], "idle")
        first = self.job(1)
        self.assertEqual(jobs.precheck("blog-reviewer")[0], "idle")   # still being drafted
        state.submit(first)
        self.clock += dt.timedelta(days=1)
        second = self.job(1, slug="second-post")
        state.submit(second)
        code, _, ctx = jobs.precheck("blog-reviewer")
        self.assertEqual((code, ctx["job"], ctx["round"]), ("work", first, 1))
        self.assertTrue(ctx["post"].endswith(f"{first}/post.md"))
        self.assertTrue(ctx["review"].endswith(f"{first}/qa/review-r1.md"))
        state.verdict(first, "approve", "fine")
        self.assertEqual(jobs.precheck("blog-reviewer")[2]["job"], second)

    def test_stuck_job_becomes_an_error_and_the_director_hears(self):
        code, _, ctx = jobs.precheck("blog-writer")
        job = ctx["job"]
        self.assertEqual(jobs.precheck("site-director")[0], "idle")   # 10:00, nothing held
        for cycle in (1, 2):
            jobs.after_run("blog-writer", ctx, True)
            self.assertEqual((self.stage(job), state.load(job)["cycles"]), ("DRAFTING", cycle))
        jobs.after_run("blog-writer", ctx, False)                     # the third cycle at the same stage
        self.assertEqual(self.stage(job), "ERROR")
        self.assertEqual(jobs.precheck("blog-writer")[0], "idle")

        code, reason, seen = jobs.precheck("site-director")
        self.assertEqual(code, "work", reason)
        self.assertEqual([(h["job"], h["stage"], h["new"]) for h in seen["held_jobs"]], [(job, "ERROR", True)])
        jobs.after_run("site-director", seen, True)
        self.assertEqual(jobs.precheck("site-director")[0], "idle")   # looked at: not again until something changes

    def test_a_job_that_moves_is_not_stuck(self):
        code, _, ctx = jobs.precheck("blog-writer")
        jobs.after_run("blog-writer", ctx, True)
        jobs.after_run("blog-writer", ctx, True)
        (state.job_dir(ctx["job"]) / "post.md").write_text(post_text(), encoding="utf-8")
        state.submit(ctx["job"])
        jobs.after_run("blog-writer", ctx, True)
        self.assertEqual((self.stage(ctx["job"]), state.load(ctx["job"])["cycles"]), ("REVIEW", 0))

    def test_weekly_agents(self):
        self.at("Mon", "12:00")
        self.assertEqual(jobs.precheck("growth")[0], "idle")
        self.at("Tue", "03:00")
        self.assertEqual(jobs.precheck("growth")[0], "idle")
        self.assertEqual(jobs.precheck("growth", force=True)[0], "work")
        self.at("Thu", "09:00")
        code, _, ctx = jobs.precheck("growth")
        self.assertEqual(code, "work")
        self.assertTrue(ctx["report"].endswith(f"growth/report-{self.clock.date()}.md"))
        self.assertEqual(ctx["max_page_drafts"], 2)
        jobs.after_run("growth", ctx, True)
        self.assertEqual(jobs.precheck("growth"), ("idle", "already ran this week", {}))
        self.at("Tue", "04:00", weeks=1)
        self.assertEqual(jobs.precheck("growth")[0], "work")

        self.at("Sat", "09:00")
        code, reason, _ = jobs.precheck("seo-auditor")
        self.assertEqual(code, "problem")                             # nothing to audit yet
        self.assertIn("site-refresh", reason)
        config.save_json(marketing.path("site", "inventory.json"), {"pages": []})
        code, _, ctx = jobs.precheck("seo-auditor")
        self.assertEqual(code, "work")
        self.assertTrue(ctx["audit"].endswith(f"seo/audit-{self.clock.date()}.md"))
        jobs.after_run("seo-auditor", ctx, False)
        self.assertEqual(jobs.precheck("seo-auditor")[0], "work")     # one more try
        jobs.after_run("seo-auditor", ctx, False)
        self.assertEqual(jobs.precheck("seo-auditor")[0], "idle")     # then it waits for a person
        self.assertEqual(jobs.precheck("seo-auditor", force=True)[0], "work")

    def test_site_director(self):
        self.at("Wed", "12:00")
        self.assertEqual(jobs.precheck("site-director")[0], "idle")
        draft = pages.drafts_dir() / "product-video.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("---\ntitle: Product video\nslug: product-video\n---\n\nText.\n", encoding="utf-8")
        job = self.approved()
        state.hold(job, "check the turnaround claim")
        code, _, ctx = jobs.precheck("site-director")
        self.assertEqual(code, "work")
        self.assertEqual([d["slug"] for d in ctx["page_drafts"]], ["product-video"])
        self.assertEqual(ctx["held_jobs"][0]["note"], "check the turnaround claim")
        self.assertEqual(ctx["jobs_by_stage"], {"HOLD": 1})
        jobs.after_run("site-director", ctx, True)
        self.assertEqual(jobs.precheck("site-director")[0], "idle")

        draft.write_text(draft.read_text(encoding="utf-8") + "More.\n", encoding="utf-8")
        self.assertEqual(jobs.precheck("site-director")[0], "work")   # the draft changed

        self.at("Wed", "22:00")
        code, reason, ctx = jobs.precheck("site-director")
        self.assertEqual((code, ctx["held_jobs"][0]["new"]), ("work", False))
        jobs.after_run("site-director", ctx, True)
        self.assertEqual(jobs.precheck("site-director")[0], "idle")   # once a day
        self.at("Thu", "22:00")
        self.assertEqual(jobs.precheck("site-director")[0], "work")

    def test_python_jobs_and_unknown_names(self):
        self.assertEqual(jobs.python_job("blog-publisher"), ("idle", "nothing approved"))
        self.approved()
        self.assertEqual(jobs.python_job("blog-publisher")[0], "work")
        self.at("Sat", "09:00")
        self.assertEqual(jobs.python_job("site-refresh")[0], "idle")  # Sunday's job
        self.at("Sun", "05:00")
        self.assertEqual(jobs.python_job("site-refresh"), ("idle", "dry run: the site is not read"))
        self.assertEqual(jobs.python_job("nobody")[0], "problem")
        self.assertEqual(jobs.precheck("nobody")[0], "problem")
        self.assertEqual((jobs.WORK, jobs.IDLE, jobs.PROBLEM), ("work", "idle", "problem"))


class CrawlTests(MarketingCase):

    def test_placeholder_website_is_a_problem(self):
        self.agency(website="https://example.com")
        self.assertEqual(crawl.run(), ("problem", "set your website in agency.json"))
        self.agency(website="http://studio.test")
        self.assertEqual(crawl.run()[0], "problem")

    def test_facts(self):
        page = crawl.facts(f"{WEBSITE}/", (
            '<html><head><title>Home | Studio</title><meta name="description" content="We shoot  products.">'
            "<style>.a{color:red}</style></head><body><h1>Product <em>photos</em></h1><h2>One</h2>"
            "<p>Five words in this line.</p><svg><title>icon</title></svg><h2>Two</h2>"
            '<a href="/about">About</a> <a href="https://other.test/x">Other</a> <a href="mailto:a@b.test">Mail</a>'
            "<script>var hidden = 1;</script></body></html>"))
        self.assertEqual(page, {"url": f"{WEBSITE}/", "title": "Home | Studio", "description": "We shoot products.",
                                "h1": "Product photos", "h2": ["One", "Two"], "words": 12,
                                "internal_links": 1, "external_links": 1})

    def test_a_redirect_off_the_site_is_not_followed(self):
        self.live()
        answers = {f"{WEBSITE}/old": (301, b"", {"Location": "/new"}),
                   f"{WEBSITE}/new": (200, b"<title>New</title>", {"content-type": "text/html"}),
                   f"{WEBSITE}/shop": (302, b"", {"Location": "https://elsewhere.test/shop"}),
                   f"{WEBSITE}/plain": (301, b"", {"Location": "http://studio.test/plain"})}
        asked: list = []

        def request(method, url, *, headers=None, timeout=20, follow=True, **more):
            asked.append((url, follow, headers["User-Agent"]))
            return answers.get(url, (404, b"", {}))

        self.patch(http, "request", request)
        self.assertEqual(crawl._get(f"{WEBSITE}/old", 0), (200, "<title>New</title>", "text/html"))
        self.assertEqual(crawl._get(f"{WEBSITE}/shop", 0)[0], 302)
        self.assertEqual(crawl._get(f"{WEBSITE}/plain", 0)[0], 301)   # https to http is not followed either
        self.assertEqual([a[0] for a in asked], [f"{WEBSITE}/old", f"{WEBSITE}/new", f"{WEBSITE}/shop", f"{WEBSITE}/plain"])
        self.assertTrue(all(follow is False and agent == crawl.AGENT for _, follow, agent in asked))

    def test_reads_only_its_own_site_and_honours_robots(self):
        self.live()
        site_pages = {
            f"{WEBSITE}/robots.txt": ("text/plain", f"User-agent: *\nDisallow: /private\nSitemap: {WEBSITE}/sitemap.xml\n"),
            f"{WEBSITE}/sitemap.xml": ("application/xml", (
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<sitemap><loc>{WEBSITE}/pages.xml</loc></sitemap>"
                "<sitemap><loc>https://elsewhere.test/sitemap.xml</loc></sitemap></sitemapindex>")),
            f"{WEBSITE}/pages.xml": ("application/xml", (
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<url><loc>{WEBSITE}/about</loc></url><url><loc>{WEBSITE}/private/prices</loc></url>"
                f"<url><loc>https://elsewhere.test/page</loc></url><url><loc>http://studio.test/old</loc></url>"
                f"<url><loc>{WEBSITE}/brochure.pdf</loc></url><url><loc>{WEBSITE}/gone</loc></url></urlset>")),
            f"{WEBSITE}/": ("text/html", "<title>Home</title><h1>Studio</h1><p>Hello there.</p>"),
            f"{WEBSITE}/about": ("text/html; charset=utf-8", "<title>About</title><h1>About us</h1><h2>Team</h2>"),
        }
        fetched: list = []

        def get(url, delay=2):
            fetched.append(url)
            kind, text = site_pages.get(url, ("", ""))
            return (200 if url in site_pages else 404), text, kind

        self.patch(crawl, "_get", get)
        code, reason = crawl.run()
        self.assertEqual(code, "work", reason)
        self.assertTrue(all(u.startswith(WEBSITE + "/") for u in fetched), fetched)
        self.assertNotIn(f"{WEBSITE}/private/prices", fetched)
        self.assertNotIn(f"{WEBSITE}/brochure.pdf", fetched)
        inventory = config.load_json(marketing.path("site", "inventory.json"), {})
        self.assertEqual([(p["slug"], p["title"], p["h1"]) for p in inventory["pages"]],
                         [("home", "Home", "Studio"), ("about", "About", "About us")])
        self.assertEqual({s["why"] for s in inventory["skipped"]}, {"robots.txt", "HTTP 404"})
        about = marketing.read(marketing.path("site", "pages", "about.md"))
        self.assertIn(f"- URL: {WEBSITE}/about", about)
        self.assertIn("- Team", about)


if __name__ == "__main__":
    unittest.main()
