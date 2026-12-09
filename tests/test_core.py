"""Tests for the core fleet. Standard library only:  python3 -m unittest discover -s tests -v

Everything runs offline: a temp data folder, FLEET_OFFLINE transports, and the scripted model
from fleet/demo.py in place of Claude.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet import (app, assistant, briefs, cards, config, demo, digest, director, documents, gmail,  # noqa: E402
                   instagram, invoices, llm, preset, prospects, store, tracker, triage)


class FleetCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = dict(os.environ)
        os.environ.update(FLEET_DATA=self.tmp.name, FLEET_OFFLINE="1", FLEET_SYNC="1",
                          FLEET_PRESET="photo-video-production", TELEGRAM_CHAT_ID="-100",
                          TELEGRAM_ALLOWED_USERS="", FLEET_AGENT_HOME=str(Path(self.tmp.name) / "home"))
        for key in ("FLEET_PREVIEW", "FLEET_AGENT", "FLEET_JOB", "FLEET_DRY", "IG_APP_SECRET", "IG_VERIFY_TOKEN"):
            os.environ.pop(key, None)
        llm.use_fake(demo.fake)

    def tearDown(self):
        llm.use_fake(None)
        os.environ.clear()
        os.environ.update(self.env)
        self.tmp.cleanup()

    def lead(self, **extra) -> dict:
        return store.client_upsert(ig_id="ig-1", handle="maker", name="Maya Chen", **extra)


class Presets(FleetCase):
    def test_five_presets_ship_and_validate(self):
        ids = preset.available()
        self.assertEqual(len(ids), 5, ids)
        for pid in ids:
            with self.subTest(preset=pid):
                self.assertEqual(preset.validate(pid), [])

    def test_validation_names_what_is_missing(self):
        self.assertIn("nope/preset.json is missing", preset.validate("nope"))

    def test_demo_runs_for_every_preset(self):
        for pid in preset.available():
            with self.subTest(preset=pid), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(demo.main(preset_id=pid), 0)
            self.assertIn("Nothing left this machine", out.getvalue())
            self.assertIn("EMAIL SENT", out.getvalue())


class Instagram(FleetCase):
    def test_long_reply_is_split_under_the_limit(self):
        text = "\n\n".join(f"Paragraph {i}. " + "A sentence with several words in it. " * 12 for i in range(6))
        parts = instagram.split_dm(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(instagram.dm_length(p) <= instagram.PART_MAX for p in parts))
        self.assertEqual(" ".join(" ".join(parts).split()), " ".join(text.split()))

    def test_short_reply_is_one_message_and_emoji_count_double(self):
        self.assertEqual(instagram.split_dm("Hello there"), ["Hello there"])
        self.assertEqual(instagram.dm_length("😀"), 2)

    def test_one_word_longer_than_a_message_is_still_split(self):
        parts = instagram.split_dm("x" * 2500)
        self.assertTrue(all(instagram.dm_length(p) <= instagram.PART_MAX for p in parts))
        self.assertEqual("".join(parts), "x" * 2500)

    def test_signature(self):
        os.environ["IG_APP_SECRET"] = "s3cret"
        raw = b'{"object":"instagram"}'
        good = "sha256=" + hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
        self.assertTrue(instagram.verify_signature(raw, good))
        self.assertFalse(instagram.verify_signature(raw + b" ", good))
        self.assertFalse(instagram.verify_signature(raw, ""))

    def test_parse_webhook(self):
        body = {"object": "instagram", "entry": [{"messaging": [
            {"sender": {"id": "1"}, "recipient": {"id": "2"}, "message": {"mid": "a", "text": "hi"}},
            {"sender": {"id": "2"}, "recipient": {"id": "1"}, "message": {"mid": "b", "text": "yo", "is_echo": True}},
            {"sender": {"id": "1"}, "recipient": {"id": "2"}, "read": {"mid": "a"}}]}]}
        parsed = instagram.parse(body)
        self.assertEqual([(m["sender_id"], m["text"], m["is_echo"]) for m in parsed], [("1", "hi", False), ("2", "yo", True)])

    def test_own_echo_is_recognised_once(self):
        instagram.expect_echo("ig-1", "Hello  there")
        self.assertTrue(instagram.is_own_echo("ig-1", "Hello there"))
        self.assertFalse(instagram.is_own_echo("ig-1", "Hello there"))


class Gate(FleetCase):
    def test_enquiry_word_answers_without_a_model_call(self):
        llm.use_fake(lambda *a: self.fail("the gate should not have asked Claude"))
        answer, reason, _ = triage.instagram_gate(self.lead(), "what's your price for a shoot?")
        self.assertTrue(answer)
        self.assertIn("enquiry word", reason)

    def test_no_word_is_read_by_claude_and_a_no_gives_the_reason(self):
        llm.use_fake(lambda task, *a: {"enquiry": False, "why": "a supplier pitching their own services"})
        answer, reason, _ = triage.instagram_gate(self.lead(), "We sell followers, interested?")
        self.assertFalse(answer)
        self.assertIn("supplier", reason)

    def test_owner_typing_keeps_the_bot_out_until_handback(self):
        client = self.lead()
        app.on_instagram({"sender_id": "ig-us", "recipient_id": "ig-1", "text": "I'll take this one", "mid": "e1", "is_echo": True})
        self.assertEqual(store.client(client["id"])["owner_active"], 1)
        answer, reason, _ = triage.instagram_gate(store.client(client["id"]), "what's the price?")
        self.assertFalse(answer)
        self.assertIn("handback", app.command(f"/handback maker") and reason)
        self.assertEqual(store.client(client["id"])["owner_active"], 0)

    def test_reply_limit_stops_the_bot_and_alerts_once(self):
        client = store.client_update(self.lead()["id"], bot_replies=15)
        self.assertEqual(triage.instagram_gate(client, "price?")[::2], (False, True))
        self.assertEqual(triage.instagram_gate(client, "price?")[::2], (False, False))

    def test_a_message_left_alone_is_never_silent(self):
        llm.use_fake(lambda task, *a: {"enquiry": False, "why": "spam"})
        app.on_instagram({"sender_id": "ig-9", "recipient_id": "ig-us", "text": "hello hello", "mid": "s1", "is_echo": False})
        posts = [e["text"] for e in config.outbox("telegram")]
        self.assertTrue(any("Not answering" in t and "spam" in t for t in posts), posts)
        self.assertEqual(config.outbox("instagram"), [])

    def test_redelivered_message_is_answered_once(self):
        message = {"sender_id": "ig-1", "recipient_id": "ig-us", "text": "price for photos?", "mid": "dup", "is_echo": False}
        app.on_instagram(message)
        app.on_instagram(message)
        self.assertEqual(len(store.messages(self.lead()["id"])), 1)

    def test_model_pause_holds_the_reply_instead_of_dropping_it(self):
        import datetime as dt
        client = self.lead()
        app.on_instagram({"sender_id": "ig-1", "recipient_id": "ig-us", "text": "price?", "mid": "p1", "is_echo": False})

        def paused(*a):
            raise llm.ModelUnavailable(dt.datetime.now() + dt.timedelta(minutes=10), "usage limit")
        llm.use_fake(paused)
        store.kv_set("ig_due", {str(client["id"]): 0})
        app.tick_replies()
        self.assertGreater(store.kv_get("ig_due")[str(client["id"])], time.time())
        self.assertEqual(config.outbox("instagram"), [])


class Cards(FleetCase):
    def card(self, **payload):
        client = store.client_upsert(email="sam@example.org", name="Sam Rivera")
        return cards.post("email", client["id"], "Reply", "Hello Sam", channel="email",
                          payload={"to": "sam@example.org", "subject": "Re: hi", **payload})

    def test_nothing_is_emailed_until_send_is_pressed(self):
        card = self.card()
        self.assertEqual(config.outbox("email"), [])
        self.assertEqual(cards.press(card["id"], "send", "Owner"), "Dry run: recorded, not delivered.")
        self.assertEqual([(e["to"], e["body"]) for e in config.outbox("email")], [("sam@example.org", "Hello Sam")])
        self.assertEqual(cards.press(card["id"], "send"), "Already sent.")

    def test_edit_keeps_the_wording_and_skip_sends_nothing(self):
        card = self.card()
        cards.edit(card["id"], "Exactly these words.", who="Owner")
        self.assertEqual(store.card(card["id"])["body"], "Exactly these words.")
        cards.press(card["id"], "skip")
        self.assertEqual(config.outbox("email"), [])
        self.assertEqual(store.card(card["id"])["status"], "skipped")

    def test_a_warning_never_changes_the_draft(self):
        card = self.card()
        cards.warn(card["id"], "Director: check the date")
        after = store.card(card["id"])
        self.assertEqual((after["body"], after["warnings"]), ("Hello Sam", ["Director: check the date"]))

    def test_card_without_a_recipient_stays_open(self):
        card = self.card(to="")
        self.assertIn("Not sent", cards.press(card["id"], "send"))
        self.assertEqual(store.card(card["id"])["status"], "open")

    def test_only_owners_can_press(self):
        os.environ["TELEGRAM_ALLOWED_USERS"] = "42"
        card = self.card()
        tap = {"update_id": 1, "callback_query": {"id": "", "data": f"card:{card['id']}:send",
                                                  "from": {"id": 7}, "message": {"chat": {"id": "-100"}}}}
        app.on_update(tap)
        self.assertEqual(store.card(card["id"])["status"], "open")
        tap["callback_query"]["from"]["id"] = 42
        app.on_update(tap)
        self.assertEqual(store.card(card["id"])["status"], "sent")


class Money(FleetCase):
    def test_numbers_totals_and_deposit(self):
        client = self.lead(email="maya@example.org")
        first = invoices.create(client["id"], [{"service": "styled", "qty": 2}], deposit=True)
        second = invoices.create(client["id"], [{"description": "Courier", "qty": 1, "unit_price": 40}])
        self.assertEqual((first["number"], second["number"]), ("INV-0001", "INV-0002"))
        self.assertEqual((first["subtotal"], first["total"], first["kind"]), (1300.0, 650.0, "deposit"))
        self.assertEqual(second["total"], 40.0)
        self.assertTrue(Path(first["path"]).exists())
        self.assertEqual(first["card"]["payload"]["attachments"], [first["path"]])

    def test_unknown_service_is_refused_not_guessed(self):
        with self.assertRaises(ValueError):
            invoices.create(self.lead()["id"], [{"service": "made-up", "qty": 1}])

    def test_paid_invoice_moves_the_client_to_paid(self):
        client = self.lead(email="maya@example.org")
        inv = invoices.create(client["id"], [{"service": "reel", "qty": 1}])
        invoices.mark_paid(inv["number"])
        self.assertEqual(store.client(client["id"])["stage"], "paid")

    @unittest.skipUnless(documents.have_pdf(), "reportlab not installed")
    def test_invoice_and_brief_are_real_pdfs(self):
        client = self.lead(email="maya@example.org")
        store.message_add(client["id"], "instagram", "in", "Six candles on white for our shop, please.")
        inv = invoices.create(client["id"], [{"service": "packshot", "qty": 12}], deposit=True)
        doc = briefs.build(client["id"])
        for path in (inv["path"], doc["path"]):
            self.assertEqual(Path(path).read_bytes()[:5], b"%PDF-", path)


class Email(FleetCase):
    def test_newsletter_is_dropped_for_free(self):
        llm.use_fake(lambda *a: self.fail("an automated email should not reach Claude"))
        out = app.on_email({"from_addr": "news@shop.example", "automated": True, "subject": "Sale", "body": "x"})
        self.assertTrue(out.startswith("dropped"))
        self.assertEqual(store.cards("open"), [])

    def test_enquiry_becomes_a_threaded_draft_card(self):
        app.on_email({"from_name": "Sam Rivera", "from_addr": "sam@example.org", "subject": "Photos", "automated": False,
                      "message_id": "<m1@example.org>", "references": "", "attachments": [], "body": "Can you help?"})
        card = store.cards("open")[0]
        self.assertEqual((card["kind"], card["payload"]["to"], card["payload"]["in_reply_to"]),
                         ("email", "sam@example.org", "<m1@example.org>"))
        self.assertEqual(config.outbox("email"), [])

    def test_html_only_email_is_read_as_text(self):
        raw = (b"From: Sam <sam@example.org>\r\nSubject: Hi\r\nMessage-ID: <1@x>\r\nMIME-Version: 1.0\r\n"
               b"Content-Type: text/html; charset=utf-8\r\n\r\n<p>Hello <b>there</b></p><script>x()</script>")
        parsed = gmail._parse(7, raw)
        self.assertEqual((parsed["from_addr"], parsed["body"], parsed["automated"]), ("sam@example.org", "Hello there", False))


class Assistant(FleetCase):
    def test_there_is_no_send_tool(self):
        self.assertNotIn("\n- send", assistant.TOOLS)
        self.assertEqual(assistant._run("send", {}, "")[0], False)

    def test_failed_step_goes_back_to_the_model(self):
        rounds = []

        def model(task, system, messages, as_json):
            rounds.append(len(messages))
            if len(messages) == 1:
                return {"steps": [{"tool": "set_stage", "args": {"client": "maker", "stage": "nonsense"}}]}
            return {"steps": [{"tool": "say", "args": {"text": "That stage does not exist."}}]}
        self.lead()
        llm.use_fake(model)
        self.assertEqual(assistant.handle("move maker to nonsense"), "That stage does not exist.")
        self.assertEqual(rounds[:2], [1, 3])

    def test_rule_from_the_owner_reaches_every_prompt(self):
        assistant._run("add_rule", {"text": "Never quote for weddings."}, "Owner")
        from fleet import replier
        self.assertIn("Never quote for weddings.", replier.base_prompt())


class Prospecting(FleetCase):
    def draft(self, **changes) -> dict:
        base = {"name": "Fern & Fold", "handle": "fernandfold", "website": "https://fernandfold.example",
                "why": "A young brand about to launch.", "detail": "their autumn collection on the news page",
                "evidence": ["https://fernandfold.example/news"],
                "opener": "Hi! I saw the autumn collection you announced on your news page. We help brands at this "
                          "stage. Is outside help for the launch on your list this season?"}
        return {**base, **changes}

    def test_good_draft_becomes_a_card_sent_by_hand(self):
        result = prospects.submit(self.draft())
        self.assertTrue(result["ok"], result)
        card = store.card(result["card"])
        self.assertEqual((card["kind"], card["channel"]), ("prospect", "none"))
        self.assertEqual(cards.press(card["id"], "sent"), "Marked as contacted.")
        self.assertEqual(store.prospects()[0]["status"], "contacted")
        self.assertEqual(config.outbox("instagram") + config.outbox("email"), [])

    def test_checks_catch_what_an_owner_would(self):
        cases = {"price": self.draft(opener=self.draft()["opener"] + " Shoots from $300."),
                 "links somewhere": self.draft(opener=self.draft()["opener"] + " See https://bit.ly/x"),
                 "long dash": self.draft(opener=self.draft()["opener"].replace(". We", " — we")),
                 "no evidence": self.draft(evidence=[]),
                 "too short": self.draft(opener="Hi, want photos?"),
                 "never mentions": self.draft(detail="their kickstarter campaign for ceramic mugs")}
        for expected, draft in cases.items():
            with self.subTest(expected):
                self.assertTrue(any(expected in p for p in prospects.problems(draft)), prospects.problems(draft))

    def test_no_one_is_approached_twice(self):
        prospects.submit(self.draft())
        self.assertIn("already a prospect", " ".join(prospects.submit(self.draft())["problems"]))
        self.assertIn("Already known", prospects.queue("@fernandfold"))

    def test_reader_refuses_social_networks_and_private_addresses(self):
        self.assertIn("never opened", prospects.look("https://www.instagram.com/somebrand")["error"])
        self.assertIn("not a public address", prospects.look("https://127.0.0.1/admin")["error"])
        self.assertIn("only https", prospects.look("http://example.org/")["error"])

    def test_reader_checks_where_a_redirect_leads_and_backs_off_when_told_no(self):
        pages = {"https://brand.example/robots.txt": (200, b"", {}),
                 "https://brand.example/": (302, b"", {"Location": "https://127.0.0.1/admin"}),
                 "https://shop.example/robots.txt": (404, b"", {}),
                 "https://shop.example/": (429, b"", {}),
                 "https://ok.example/robots.txt": (200, b"User-agent: *\nDisallow: /private", {}),
                 "https://ok.example/": (301, b"", {"location": "/home"}),
                 "https://ok.example/home": (200, b"<title>OK</title><a href='https://instagram.com/okbrand'>ig</a><script>x</script>Hello", {})}
        real = (prospects.http.request, prospects._public, prospects.SECONDS_BETWEEN_PAGES)
        prospects.http.request = lambda method, url, **kw: pages[url]
        prospects._public = lambda host: host != "127.0.0.1"
        prospects.SECONDS_BETWEEN_PAGES = 0
        try:
            self.assertIn("redirects to 127.0.0.1: not a public address", prospects.look("https://brand.example/")["error"])
            self.assertIn("HTTP 429", prospects.look("https://shop.example/")["error"])
            self.assertIn("left alone until", prospects.look("https://shop.example/")["error"])
            page = prospects.look("https://ok.example/")
            self.assertEqual((page["ok"], page["title"], page["instagram"], page["text"]), (True, "OK", ["okbrand"], "OK ig Hello"))
            self.assertIn("robots.txt", prospects.look("https://ok.example/private/x")["error"])
        finally:
            prospects.http.request, prospects._public, prospects.SECONDS_BETWEEN_PAGES = real

    def test_preview_keeps_drafts_off_telegram(self):
        os.environ["FLEET_PREVIEW"] = "1"
        result = prospects.submit(self.draft())
        self.assertTrue(Path(result["preview"]).exists())
        self.assertEqual(store.cards("open"), [])


class Oversight(FleetCase):
    def test_director_warns_under_the_card_and_rereads_after_an_edit(self):
        app.on_email({"from_name": "Sam", "from_addr": "sam@example.org", "subject": "Relaunch", "automated": False,
                      "message_id": "<1@x>", "body": "How soon could you start?"})
        card = store.cards("open")[0]
        self.assertTrue(card["warnings"] and card["warnings"][0].startswith("Director:"))
        cards.edit(card["id"], card["body"] + "\n\nWe can start within two weeks.")
        self.assertEqual(store.card(card["id"])["warnings"], [])

    def test_quiet_checks_but_posts_nothing_and_off_stops(self):
        director.set_mode("quiet")
        app.on_email({"from_name": "Sam", "from_addr": "sam@example.org", "subject": "Relaunch", "automated": False,
                      "message_id": "<1@x>", "body": "How soon could you start?"})
        self.assertEqual(store.cards("open")[0]["warnings"], [])
        self.assertTrue(config.data("oversight", "reviews.jsonl").exists())
        director.set_mode("off")
        llm_calls = []
        llm.use_fake(lambda task, *a: llm_calls.append(task) or {"ok": True})
        director.review_request("do x", "done")
        self.assertEqual(llm_calls, [])

    def test_a_lesson_is_a_rule_only_after_keep(self):
        director.daily()
        lesson = next(c for c in store.cards("open") if c["kind"] == "lesson")
        self.assertEqual(store.rules(), [])
        cards.press(lesson["id"], "keep", "Owner")
        self.assertEqual(len(store.rules()), 1)

    def test_watchdog_runs_without_the_fleet(self):
        done = subprocess.run([sys.executable, str(ROOT / "oversight" / "watchdog.py"), "status"],
                              capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("problems:", done.stdout)


class Small(FleetCase):
    def test_json_is_read_from_fenced_or_chatty_output(self):
        self.assertEqual(llm.parse_json_loose('Sure!\n```json\n{"a": 1}\n```\nHope that helps'), {"a": 1})
        self.assertEqual(llm.parse_json_loose('{"a": {"b": 2}} trailing'), {"a": {"b": 2}})
        self.assertEqual(llm.parse_json_loose("no json here"), {})

    def test_limit_reset_time_is_parsed(self):
        until = llm.limit_reset("You've hit your session limit · resets 3:45pm")
        self.assertEqual((until.hour, until.minute), (15, 50))

    def test_offline_means_no_network_and_no_claude(self):
        from fleet import http
        self.assertEqual(http.request("GET", "https://example.org/")[0], 0)
        llm.use_fake(None)
        os.environ["FLEET_LLM"] = "api"
        with self.assertRaises(RuntimeError):
            llm.complete("s", "x")

    def test_feeds_rss_and_atom(self):
        rss = ("<rss><channel><item><title>One</title><link>https://a.example/1</link>"
               "<description>&lt;p&gt;Hello&lt;/p&gt;</description></item></channel></rss>")
        atom = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Two</title>'
                '<link href="https://a.example/2"/><summary>Hi</summary></entry></feed>')
        self.assertEqual([(i["title"], i["link"], i["summary"]) for i in digest.parse_feed(rss)],
                         [("One", "https://a.example/1", "Hello")])
        self.assertEqual(digest.parse_feed(atom)[0]["link"], "https://a.example/2")
        self.assertEqual(digest.parse_feed("not xml"), [])

    def test_digest_never_repeats_an_item(self):
        items = [{"title": "T", "link": "https://a.example/1", "summary": "", "source": "S"}]
        self.assertEqual(len(digest.run(items=items)["picks"]), 1)
        self.assertIn("https://a.example/1", store.kv_get("news_seen"))

    def test_tracker_stages_come_from_the_preset(self):
        client = self.lead()
        self.assertEqual(tracker.set_stage(client["id"], "nonsense")[0], False)
        self.assertEqual(tracker.advance(client["id"], "quoted"), "booked")
        self.assertEqual(tracker.advance(client["id"], "enquiry"), "booked")      # never moves a client backwards
        self.assertIn("BOOKED (1)", tracker.board())

    def test_brief_marks_gaps_as_open_questions(self):
        client = self.lead(email="maya@example.org")
        store.message_add(client["id"], "instagram", "in", "Six candles on white for our shop.")
        doc = briefs.build(client["id"])
        self.assertEqual(doc["document"], "Creative brief")
        self.assertTrue(doc["open_questions"])
        self.assertIn("To be confirmed.", doc["markdown"])


class Agents(FleetCase):
    def run_script(self, *args):
        return subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True,
                              env=dict(os.environ), cwd=str(ROOT))

    def test_every_agent_ships_switched_off(self):
        agents = json.loads((ROOT / "agents" / "config.json").read_text())["agents"]
        self.assertTrue(agents and not any(a["enabled"] for a in agents.values()))

    def test_every_claude_agent_has_its_folder_and_valid_settings(self):
        agents = json.loads((ROOT / "agents" / "config.json").read_text())["agents"]
        for name, agent in agents.items():
            if agent["kind"] != "claude":
                continue
            with self.subTest(agent=name):
                folder = ROOT / "agents" / name
                for file in ("INSTRUCTIONS.md", "prompt.md", "claude-settings.json"):
                    self.assertTrue((folder / file).exists(), f"{name}/{file}")
                perms = json.loads((folder / "claude-settings.json").read_text())["permissions"]
                self.assertEqual(perms["defaultMode"], "dontAsk")
                self.assertTrue(any(".env" in rule for rule in perms["deny"]))
                self.assertFalse(any(rule in ("Bash", "Bash(*)", "Write", "Edit") for rule in perms["allow"]))

    def test_runner_lists_prechecks_and_dry_runs(self):
        runner = ROOT / "agents" / "runner.py"
        listing = self.run_script(runner, "--list")
        self.assertIn("prospector", listing.stdout, listing.stderr)
        self.assertIn("disabled", self.run_script(runner, "prospector").stdout)
        store.prospect_add(handle="somebrand")
        dry = self.run_script(runner, "prospector", "--force", "--dry-run")
        self.assertIn("--settings", dry.stdout, dry.stderr)
        self.assertIn('"queued": 1', dry.stdout)
        self.assertNotIn("TELEGRAM", dry.stdout)

    def test_preview_never_publishes_and_marketing_prechecks_run(self):
        from fleet.marketing import state
        job = state.new(slot=1, post_type="how-to")
        (config.data("marketing", "blog", job, "post.md")).write_text("---\ntitle: x\n---\n\nbody", encoding="utf-8")
        st = config.load_json(config.data("marketing", "blog", job, "STATE.json"), {})
        config.save_json(config.data("marketing", "blog", job, "STATE.json"), dict(st, stage="APPROVED", sha256="stale"))
        runner = ROOT / "agents" / "runner.py"
        out = self.run_script(runner, "blog-publisher", "--force", "--preview").stdout
        self.assertIn("nothing is published", out)
        self.assertEqual(state.load(job)["stage"], "APPROVED")
        self.assertEqual(config.outbox("site"), [])
        for agent in ("blog-writer", "blog-reviewer", "growth", "site-director"):
            with self.subTest(agent=agent):
                done = self.run_script(runner, agent, "--force", "--precheck-only")
                self.assertRegex(done.stdout, r"^(work|idle|problem): ", done.stderr)
                self.assertNotIn("crashed", done.stdout)

    def test_schedules_are_well_formed(self):
        sys.path.insert(0, str(ROOT / "agents"))
        import schedule
        self.assertIn("watchdog.py check", schedule.cron())
        for name, argv, when in schedule.entries():
            parsed = plistlib.loads(schedule.plist(name, argv, when).encode())
            self.assertEqual(parsed["Label"], f"com.agencyfleet.{name}")


class Webhook(FleetCase):
    def setUp(self):
        super().setUp()
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("flask not installed")
        os.environ.update(IG_APP_SECRET="s3cret", IG_VERIFY_TOKEN="verify-me")
        self.client = app.create_app().test_client()

    def test_meta_verification_handshake(self):
        ok = self.client.get("/webhook?hub.mode=subscribe&hub.verify_token=verify-me&hub.challenge=123")
        self.assertEqual((ok.status_code, ok.data), (200, b"123"))
        self.assertEqual(self.client.get("/webhook?hub.mode=subscribe&hub.verify_token=wrong").status_code, 403)

    def test_unsigned_calls_are_refused_and_signed_ones_handled(self):
        body = json.dumps({"entry": [{"messaging": [{"sender": {"id": "ig-5"}, "recipient": {"id": "us"},
                                                     "message": {"mid": "w1", "text": "price for a shoot?"}}]}]}).encode()
        self.assertEqual(self.client.post("/webhook", data=body).status_code, 403)
        signature = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        ok = self.client.post("/webhook", data=body, headers={"X-Hub-Signature-256": signature,
                                                               "Content-Type": "application/json"})
        self.assertEqual(ok.status_code, 200)
        for _ in range(50):                                   # the message is handled just after the 200
            if store.client_find("ig-5") or store.clients():
                break
            time.sleep(0.05)
        self.assertEqual(store.clients()[0]["ig_id"], "ig-5")


def _sdk():
    try:
        import anthropic
        try:
            import httpx2 as httpx
        except ImportError:
            import httpx
        return anthropic, httpx
    except ImportError:
        return None


@unittest.skipUnless(_sdk(), "anthropic SDK not installed")
class ApiBackend(FleetCase):
    """The real SDK code path, against a mock HTTP transport: no key, no network."""

    def setUp(self):
        super().setUp()
        anthropic, httpx = _sdk()
        self.seen, self.answer = {}, {"status": 200, "stop": "end_turn"}

        def handler(request):
            body = json.loads(request.content)
            self.seen.update(beta=request.headers.get("anthropic-beta"), body=body)
            if self.answer["status"] == 429:
                return httpx.Response(429, headers={"retry-after": "120"},
                                      json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}})
            return httpx.Response(200, json={
                "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                "content": [{"type": "thinking", "thinking": "", "signature": "s"},
                            {"type": "text", "text": 'Sure:\n```json\n{"kind": "enquiry"}\n```'}],
                "stop_reason": self.answer["stop"], "stop_sequence": None,
                "usage": {"input_tokens": 3, "output_tokens": 5}})
        llm.use_fake(None)
        os.environ["FLEET_LLM"] = "api"
        os.environ.pop("FLEET_OFFLINE")              # this class talks to a mock transport instead
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)   # and must never reach a real Telegram bot
        self.saved = llm._api_client
        llm._api_client = anthropic.Anthropic(api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(
            transport=httpx.MockTransport(handler)))

    def tearDown(self):
        llm._api_client = self.saved
        super().tearDown()

    def test_smart_call_sets_effort_and_the_refusal_fallback_and_skips_thinking_blocks(self):
        self.assertEqual(llm.complete("You sort mail.", "hello", task="t", as_json=True), {"kind": "enquiry"})
        body = self.seen["body"]
        self.assertEqual((body["model"], body["output_config"], body["fallbacks"]),
                         (llm.SMART_MODEL, {"effort": llm.SMART_EFFORT}, "default"))
        self.assertEqual(self.seen["beta"], llm.FALLBACK_BETA)
        self.assertNotIn("thinking", body)

    def test_fast_call_is_the_small_model_without_the_beta(self):
        llm.complete("You sort mail.", "hello", smart=False)
        self.assertEqual((self.seen["body"]["model"], self.seen["beta"]), (llm.FAST_MODEL, None))
        self.assertNotIn("fallbacks", self.seen["body"])

    def test_refusal_and_rate_limit_are_not_plain_errors(self):
        self.answer["stop"] = "refusal"
        with self.assertRaises(llm.Refused):
            llm.complete("s", "x")
        self.answer.update(status=429, stop="end_turn")
        with self.assertRaises(llm.ModelUnavailable):
            llm.complete("s", "x")
        self.answer["status"] = 200
        self.seen.clear()
        with self.assertRaises(llm.ModelUnavailable):          # still paused: fails fast, no request made
            llm.complete("s", "x")
        self.assertEqual(self.seen, {})


if __name__ == "__main__":
    unittest.main()
