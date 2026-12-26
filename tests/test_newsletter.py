"""Offline tests for selection, rendering, and the Zoho draft guardrails."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from newsletter.build import build_issue, main as build_main, no_copy_message, resolve_issue_date
from newsletter.config import load_config
from newsletter.select import (
    HISTORICAL_POSTS,
    blurb_skip_reasons,
    format_founder,
    format_post,
    is_complete_founder,
    pinned_post_slugs,
    select_founders,
    select_posts,
    selection_rules,
)
from newsletter.sources import iter_pages
from newsletter.text import clean_text, format_community_count, trim
from newsletter.zoho import (
    ZohoHttp,
    apply_saved_campaign_keys,
    assert_safe_endpoint,
    campaign_form,
    create_unsent_draft,
    encode_form,
    main as zoho_main,
    missing_secrets,
    record_campaign_key,
    subject_from_html,
)

LONG = (
    "A specific public pitch about the product, who it is for, and why a "
    "co-founder would want to build it with them this quarter. I bring "
    "product and engineering experience from shipping software to real customers."
)
JAFET = (
    "i want money for iphone 18pro and for buy alot of things jaja im joke "
    "i want top grow up in bussines"
)


def _write_copy(root: Path, date: str, subject: str = "Build Sheet: A finished subject line") -> None:
    content = root / "content"
    content.mkdir(parents=True, exist_ok=True)
    (content / f"{date}.yml").write_text(
        f'subject: "{subject}"\n'
        'preheader: "Plus: a finished preheader for this issue."\n'
        "hook:\n"
        '  - "A real opening paragraph for the issue."\n'
        "quote:\n"
        '  text: "Do things that don\'t scale."\n'
        '  attribution: "Paul Graham"\n',
        encoding="utf-8",
    )


def _article(slug, title, approved=True):
    return {
        "slug": slug,
        "title": title,
        "date": "2026-08-01T00:00:00.000Z",
        "shortDescription": f"{title} blurb that is long enough to publish in the issue.",
        "approved": approved,
    }


def _founder(ident="id1", name="Mithun", **overrides):
    data = {
        "id": ident,
        "firstName": name,
        "companyName": "",
        "location": "Pune, Maharashtra, India",
        "profilePic": f"https://res.cloudinary.com/djrpmnbbi/image/upload/v1/{ident}.jpg",
        "elevatorPitchForStartup": LONG,
        "whyMakeGoodCofounder": "",
        "fitForFounderGrid": True,
        "accountBlocked": None,
        "hasDisabledTheirAccount": None,
        "hasSkills": [{"label": "Developer"}, {"label": "Product"}],
        "wantsSkills": [{"label": "Marketer"}, {"label": "Sales"}],
        "ideas": [{"title": "Staff scheduling", "elevatorPitch": LONG, "isActive": True}],
    }
    data.update(overrides)
    return data


class FakeClient:
    def __init__(self):
        self.blog_calls = 0
        self.founder_calls = 0

    def blog_page(self, first, skip):
        self.blog_calls += 1
        if skip:
            return []
        historical = HISTORICAL_POSTS[0]["slug"]
        return [
            _article(historical, HISTORICAL_POSTS[0]["title"]),
            _article("fresh-alpha", "Fresh Alpha: The first essay"),
            _article("fresh-beta", "Fresh Beta without a colon here"),
            _article("hidden", "Hidden draft", approved=False),
            _article("tiny", "Tiny", approved=True) | {"shortDescription": "too short"},
        ]

    def founder_page(self, per_page, skip):
        self.founder_calls += 1
        if skip:
            return []
        people = [
            _founder("a", "Asha"),
            _founder("b", "Ben", profilePic=""),
            _founder("c", "Chi"),
            _founder("d", "Dee"),
            _founder("e", "Eli"),
        ]
        return people

    def community_count(self):
        return 32949


class SelectionTests(unittest.TestCase):
    def test_community_count_matches_house_style(self):
        self.assertEqual(format_community_count(32949), "32,500+")
        self.assertEqual(format_community_count(27500), "27,500+")
        self.assertEqual(format_community_count(30678), "30,500+")
        self.assertEqual(format_community_count(99), "99")

    def test_clean_text_strips_markup(self):
        self.assertEqual(clean_text("Hello<br />there&nbsp;&amp; co"), "Hello there & co")
        self.assertTrue(trim("word " * 50, 40).endswith("…"))

    def test_prefers_unused_posts_and_skips_unapproved(self):
        articles = [
            _article("old", "Old: Piece"),
            _article("new-one", "New One: Essay"),
            _article("new-two", "New Two"),
            _article("secret", "Secret", approved=False),
        ]
        chosen, warnings = select_posts(articles, {"old"}, 2)
        self.assertEqual([item["slug"] for item in chosen], ["new-one", "new-two"])
        self.assertEqual(warnings, [])

    def test_featured_pins_posts_in_order_including_already_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "templates").mkdir()
            shutil.copy(ROOT / "templates" / "build_sheet.html.j2", root / "templates" / "build_sheet.html.j2")
            shutil.copy(ROOT / "newsletter.config.yml", root / "newsletter.config.yml")
            _write_copy(root, "2026-12-14")
            used = HISTORICAL_POSTS[0]["slug"]
            path = root / "content" / "2026-12-14.yml"
            path.write_text(
                path.read_text(encoding="utf-8")
                + "featured:\n"
                + "  - fresh-beta\n"
                + f"  - {used}\n",
                encoding="utf-8",
            )
            summary = build_issue(root, "2026-12-14", FakeClient())
            state = json.loads((root / "state" / "featured.json").read_text(encoding="utf-8"))
            self.assertEqual(state["issues"]["2026-12-14"]["posts"], ["fresh-beta", used])
            self.assertTrue(summary["copy_ready"])
            html = (root / "issues" / "2026-12-14.html").read_text(encoding="utf-8")
            self.assertLess(html.index("Fresh Beta"), html.index(HISTORICAL_POSTS[0]["title"]))
            self.assertNotIn("fresh-alpha", html)

            _write_copy(root, "2026-12-21")
            missing_path = root / "content" / "2026-12-21.yml"
            missing_path.write_text(
                missing_path.read_text(encoding="utf-8") + "featured:\n  - not-a-real-slug\n",
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as missing:
                build_issue(root, "2026-12-21", FakeClient())
            self.assertIn("not-a-real-slug", str(missing.exception))
            self.assertIn("not found", str(missing.exception).lower())
            self.assertFalse((root / "issues" / "2026-12-21.html").exists())

            missing_path.write_text(
                missing_path.read_text(encoding="utf-8").replace(
                    "featured:\n  - not-a-real-slug\n",
                    "featured:\n  - hidden\n",
                ),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as unapproved:
                build_issue(root, "2026-12-21", FakeClient())
            self.assertIn("not approved", str(unapproved.exception))
            self.assertIsNone(pinned_post_slugs({"subject": "x"}))

    def test_backfills_when_unused_posts_run_out(self):
        articles = [_article("only", "Only: One")]
        chosen, warnings = select_posts(articles, {"only"}, 1)
        self.assertEqual(chosen[0]["slug"], "only")
        self.assertTrue(warnings)

    def test_founder_completeness_and_card(self):
        self.assertTrue(is_complete_founder(_founder()))
        self.assertTrue(
            is_complete_founder(_founder(whyMakeGoodCofounder="I have 17 years of experience building products. " + LONG))
        )
        self.assertFalse(
            is_complete_founder(
                _founder(
                    elevatorPitchForStartup=LONG + " Looking for a co-founder (17-21).",
                    ideas=[],
                    whyMakeGoodCofounder="",
                )
            )
        )
        self.assertNotIn("@", clean_text("Reach me at founder@example.com today"))
        self.assertFalse(is_complete_founder(_founder(profilePic="http://example.com/a.jpg")))
        self.assertFalse(is_complete_founder(_founder(elevatorPitchForStartup="short", ideas=[])))
        self.assertFalse(is_complete_founder(_founder(accountBlocked=True)))
        card = format_founder(_founder(), "https://www.foundercloud.com/profile/{id}")
        self.assertEqual(card["name"], "Mithun")
        self.assertIn("Staff scheduling", card["label"])
        self.assertIn("Pune", card["location"])
        self.assertEqual(card["looking_for"], "Marketer and Sales")
        self.assertIn("See what Mithun is exploring", card["cta"])
        self.assertEqual(card["url"], "https://www.foundercloud.com/profile/id1")
        joined = format_founder(
            _founder(elevatorPitchForStartup="", ideas=[], whyMakeGoodCofounder=LONG),
            "https://www.foundercloud.com/profile/{id}",
        )
        self.assertIn("Connect with Mithun", joined["cta"])

    def test_post_headline_splits_on_colon(self):
        card = format_post(
            _article("slug", "Left Side: Right Side"),
            "https://www.foundercloud.com/blog/post/{slug}",
        )
        self.assertEqual(card["title"], "Left Side")
        self.assertIn("Right Side", card["cta"])
        self.assertEqual(card["url"], "https://www.foundercloud.com/blog/post/slug")

    def test_need_minimum_founders(self):
        with self.assertRaises(RuntimeError):
            select_founders([_founder("a", "Asha")], set(), 4, 3, rules={})

    def test_sunday_run_dates_the_following_monday(self):
        sunday = datetime(2026, 11, 22, 13, 0, tzinfo=timezone.utc)
        monday = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(sunday.date().weekday(), 6)
        self.assertEqual(resolve_issue_date("", sunday), "2026-11-23")
        self.assertEqual(resolve_issue_date("", monday), "2026-11-23")
        self.assertEqual(resolve_issue_date("2026-11-16", sunday), "2026-11-16")

    def test_blurb_filter_skips_jafet_and_picks_the_next_founder(self):
        rules = selection_rules(load_config())
        reasons = blurb_skip_reasons(JAFET, rules["blurb"])
        self.assertTrue(any(reason.startswith("too short") for reason in reasons))
        self.assertIn("mostly lowercase with no sentence capitalization", reasons)
        self.assertIn("joke or filler", reasons)
        self.assertIn("wants money for a personal purchase", reasons)
        self.assertIn("does not describe what they bring or are building", reasons)
        self.assertEqual(blurb_skip_reasons(LONG, rules["blurb"]), [])
        junk = _founder("cmujz99x306vt06644bybciu6", "Jafet", elevatorPitchForStartup=JAFET, ideas=[])
        good = _founder("next", "Nia")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            chosen = select_founders([junk, good], set(), 1, 1, rules)
        self.assertEqual([item["id"] for item in chosen], ["next"])
        log = buffer.getvalue()
        self.assertIn("skipped founder Jafet (cmujz99x306vt06644bybciu6):", log)
        self.assertIn("manual exclude", log)
        self.assertIn("joke or filler", log)
        lowercase = _founder("low", "Lee", elevatorPitchForStartup=JAFET, ideas=[])
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            chosen = select_founders([lowercase, good], set(), 1, 1, rules)
        self.assertEqual([item["id"] for item in chosen], ["next"])
        self.assertIn("mostly lowercase with no sentence capitalization", buffer.getvalue())
        self.assertNotIn("manual exclude", buffer.getvalue())
        spam = _founder(
            "spam",
            "Sam",
            elevatorPitchForStartup="Visit https://spam.example and text +1 415 555 1212 about this bitcoin opportunity. " + LONG,
        )
        self.assertIn("spammy blurb", blurb_skip_reasons(
            spam["elevatorPitchForStartup"], rules["blurb"]
        ))

    def test_iter_pages_stops_on_duplicate_page(self):
        def fetch(size, skip):
            return [{"slug": "same"}]

        rows = list(iter_pages(fetch, 10, 5, "slug"))
        self.assertEqual(rows, [{"slug": "same"}])


class RenderTests(unittest.TestCase):
    def test_build_writes_issue_and_preserves_campaign_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "templates").mkdir()
            shutil.copy(ROOT / "templates" / "build_sheet.html.j2", root / "templates" / "build_sheet.html.j2")
            shutil.copy(ROOT / "newsletter.config.yml", root / "newsletter.config.yml")
            _write_copy(root, "2026-10-28")
            summary = build_issue(root, "2026-10-28", FakeClient())
            html = (root / "issues" / "2026-10-28.html").read_text(encoding="utf-8")
            latest = (root / "issues" / "latest.html").read_text(encoding="utf-8")
            self.assertEqual(html, latest)
            for snippet in (
                "The Build Sheet from FounderCloud",
                "The people, ideas, and connections founders are building right now.",
                "From the Blog",
                "The Matchboard",
                "Some highlighted ventures looking for a partner this week.",
                "...and thousands more...",
                "View Your Profile",
                "The future is bright - let's build it together!",
                "Regards,",
                ">Tom<",
                "32,500+",
                "$[FNAME|Founder]$",
                "$[EMAIL]$",
                "$[LI:UPDATEPROFILE]$",
                "$[LI:UNSUBSCRIBE]$",
                "fresh-alpha",
                'class="wordmark"',
                ">FounderCloud</a>",
                "https://www.instagram.com/foundercloud/",
                'content="2026-10-28"',
            ):
                self.assertIn(snippet, html, snippet)
            self.assertNotIn("open.gif", html)
            self.assertNotIn("maillist-manage", html)
            self.assertNotIn("sendcampaign", html)
            self.assertNotIn("STARTHAWK", html)
            self.assertNotIn("foundercloud-logo.png", html)
            self.assertNotIn(HISTORICAL_POSTS[0]["slug"], html)
            self.assertNotIn("[edit me]", html.casefold())
            self.assertNotIn("display:none", html)
            self.assertNotIn("mso-hide:all", html)
            self.assertNotIn("Plus: a finished preheader for this issue.", html)
            self.assertFalse(summary["needs_edit"])
            self.assertEqual(summary["pages_url"], "https://tgmarlow.github.io/foundercloud-newsletter/2026-10-28.html")

            state_path = root / "state" / "featured.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                state["issues"]["2026-10-28"]["preheader"],
                "Plus: a finished preheader for this issue.",
            )
            state["issues"]["2026-10-28"]["campaign_key"] = "keep-me"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            build_issue(root, "2026-10-28", FakeClient())
            again = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(again["issues"]["2026-10-28"]["campaign_key"], "keep-me")
            founder_ids = [item["id"] for item in again["founders"] if item["issue"] == "2026-10-28"]
            self.assertEqual(founder_ids, ["a", "c", "d", "e"])
            slugs = [item["slug"] for item in again["posts"]]
            self.assertEqual(slugs.count("fresh-alpha"), 1)
            self.assertIn(HISTORICAL_POSTS[0]["slug"], slugs)

    def test_rerender_keeps_recorded_picks_and_supersedes_placeholder_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "templates").mkdir()
            shutil.copy(ROOT / "templates" / "build_sheet.html.j2", root / "templates" / "build_sheet.html.j2")
            shutil.copy(ROOT / "newsletter.config.yml", root / "newsletter.config.yml")
            _write_copy(root, "2026-11-09", "Build Sheet: Good calls before the data is clear")
            client = FakeClient()
            build_issue(root, "2026-11-09", client)
            state_path = root / "state" / "featured.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            original_posts = list(state["issues"]["2026-11-09"]["posts"])
            original_founders = list(state["issues"]["2026-11-09"]["founders"])
            state["issues"]["2026-11-09"]["needs_edit"] = True
            state["issues"]["2026-11-09"]["subject"] = "[EDIT ME] Build Sheet: Dead Reckoning"
            state["issues"]["2026-11-09"]["campaign_key"] = "placeholder-draft"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            class NewerFirst(FakeClient):
                def blog_page(self, first, skip):
                    rows = super().blog_page(first, skip)
                    if skip:
                        return rows
                    return [_article("brand-new", "Brand New: Essay")] + rows

                def founder_page(self, per_page, skip):
                    people = super().founder_page(per_page, skip)
                    if skip:
                        return people
                    return [_founder("z", "Zara")] + people

            summary = build_issue(root, "2026-11-09", NewerFirst())
            again = json.loads(state_path.read_text(encoding="utf-8"))
            issue = again["issues"]["2026-11-09"]
            self.assertEqual(issue["posts"], original_posts)
            self.assertEqual(issue["founders"], original_founders)
            self.assertEqual(issue["subject"], "Build Sheet: Good calls before the data is clear")
            self.assertFalse(issue["needs_edit"])
            self.assertNotIn("campaign_key", issue)
            self.assertEqual(issue["superseded_campaign_keys"], ["placeholder-draft"])
            self.assertIn("Good calls before the data is clear", summary["subject"])
            html = (root / "issues" / "2026-11-09.html").read_text(encoding="utf-8")
            self.assertIn("A real opening paragraph for the issue.", html)
            self.assertIn("fresh-alpha", html)
            self.assertNotIn("brand-new", html)
            self.assertNotIn("Zara", html)

            record_campaign_key(root, "2026-11-09", "new-draft")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["issues"]["2026-11-09"]["campaign_key"], "new-draft")
            self.assertEqual(
                saved["issues"]["2026-11-09"]["superseded_campaign_keys"],
                ["placeholder-draft"],
            )

    def test_missing_content_skips_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "templates").mkdir()
            shutil.copy(ROOT / "templates" / "build_sheet.html.j2", root / "templates" / "build_sheet.html.j2")
            shutil.copy(ROOT / "newsletter.config.yml", root / "newsletter.config.yml")
            kept = root / "issues" / "2026-11-23.html"
            kept.parent.mkdir()
            kept.write_text("GOOD ISSUE", encoding="utf-8")
            summary_result = build_issue(root, "2026-11-23", FakeClient())
            self.assertFalse(summary_result["copy_ready"])
            self.assertEqual(kept.read_text(encoding="utf-8"), "GOOD ISSUE")
            self.assertFalse((root / "state").exists())
            message = no_copy_message("2026-11-23")
            summary = root / "summary.md"
            output = root / "github-output.txt"
            env = {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}
            with patch.dict(os.environ, env, clear=False):
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    code = build_main(["--date", "2026-11-23", "--root", str(root)])
            self.assertEqual(code, 0)
            self.assertIn(f"::warning::{message}", stdout.getvalue())
            self.assertEqual(summary.read_text(encoding="utf-8").strip(), message)
            self.assertIn("copy_ready=false", output.read_text(encoding="utf-8"))
            self.assertEqual(kept.read_text(encoding="utf-8"), "GOOD ISSUE")

    def test_placeholder_content_skips_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "templates").mkdir()
            shutil.copy(ROOT / "templates" / "build_sheet.html.j2", root / "templates" / "build_sheet.html.j2")
            shutil.copy(ROOT / "newsletter.config.yml", root / "newsletter.config.yml")
            kept = root / "issues" / "2026-12-07.html"
            kept.parent.mkdir()
            kept.write_text("GOOD ISSUE", encoding="utf-8")
            _write_copy(root, "2026-12-07", "[edit me] Build Sheet: Still a placeholder")
            summary_result = build_issue(root, "2026-12-07", FakeClient())
            self.assertFalse(summary_result["copy_ready"])
            self.assertEqual(kept.read_text(encoding="utf-8"), "GOOD ISSUE")
            self.assertFalse((root / "state").exists())

    def test_missing_preheader_skips_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "templates").mkdir()
            shutil.copy(ROOT / "templates" / "build_sheet.html.j2", root / "templates" / "build_sheet.html.j2")
            shutil.copy(ROOT / "newsletter.config.yml", root / "newsletter.config.yml")
            kept = root / "issues" / "2026-12-14.html"
            kept.parent.mkdir()
            kept.write_text("GOOD ISSUE", encoding="utf-8")
            _write_copy(root, "2026-12-14")
            path = root / "content" / "2026-12-14.yml"
            path.write_text(
                path.read_text(encoding="utf-8").replace(
                    'preheader: "Plus: a finished preheader for this issue."\n',
                    "",
                ),
                encoding="utf-8",
            )
            summary_result = build_issue(root, "2026-12-14", FakeClient())
            self.assertFalse(summary_result["copy_ready"])
            self.assertEqual(kept.read_text(encoding="utf-8"), "GOOD ISSUE")
            self.assertFalse((root / "state").exists())


class FakeZoho(ZohoHttp):
    def __init__(self):
        self.posts = []
        self.gets = []

    def post_form(self, url, fields, headers=None):
        assert_safe_endpoint(url)
        self.posts.append(url)
        if url.endswith("/oauth/v2/token"):
            return 200, json.dumps({"access_token": "token-value"})
        if url.endswith("/createCampaign"):
            self.assert_no_query(url)
            self.fields = fields
            self.headers = headers
            return 200, json.dumps(
                {"code": "200", "campaignKey": "999", "message": "Campaign created successfully"}
            )
        raise AssertionError(url)

    def get(self, url, headers=None):
        assert_safe_endpoint(url)
        self.gets.append(url)
        return 200, json.dumps({"campaignKey": "999", "campaign_status": "Draft"})

    @staticmethod
    def assert_no_query(url):
        if "?" in url:
            raise AssertionError(url)


class ZohoTests(unittest.TestCase):
    def test_skips_when_secrets_missing(self):
        result = create_unsent_draft({}, Path("/tmp/does-not-matter"))
        self.assertTrue(result["skipped"])
        self.assertIn("ZOHO_REFRESH_TOKEN", result["missing"])
        self.assertEqual(missing_secrets({"ZOHO_CLIENT_ID": "x"}), [
            "ZOHO_CLIENT_SECRET",
            "ZOHO_REFRESH_TOKEN",
            "ZOHO_LIST_KEY",
            "ZOHO_FROM_EMAIL",
            "ZOHO_TOPIC_ID",
        ])

    def test_form_is_body_encoded_with_topic_and_preheader(self):
        fields = campaign_form(
            issue_date="2026-10-28",
            subject="Build Sheet: Hello",
            from_email="weeklyupdate@starthawk.io",
            list_key="list123",
            content_url="https://tgmarlow.github.io/foundercloud-newsletter/2026-10-28.html",
            topic_id="topic-9",
            preheader="Plus: a second line.",
        )
        encoded = encode_form(fields).decode()
        self.assertNotIn("sendcampaign", encoded)
        parsed = urllib.parse.parse_qs(encoded)
        self.assertEqual(json.loads(parsed["list_details"][0]), {"list123": []})
        self.assertEqual(parsed["campaignname"][0], "Build Sheet 2026-10-28")
        self.assertEqual(parsed["topicId"][0], "topic-9")
        self.assertEqual(parsed["preheader"][0], "Plus: a second line.")
        with self.assertRaises(RuntimeError):
            campaign_form(
                issue_date="2026-10-28",
                subject="S",
                from_email="a@b.c",
                list_key="list123",
                content_url="https://example.com/x.html",
                topic_id="  ",
            )

    def test_refuses_send_endpoints(self):
        for path in ("sendcampaign", "schedulecampaign", "sendtestmail"):
            with self.assertRaises(RuntimeError):
                assert_safe_endpoint(f"https://campaigns.zoho.eu/api/v1.1/{path}")
        assert_safe_endpoint("https://campaigns.zoho.eu/api/v1.1/createCampaign")
        assert_safe_endpoint("https://accounts.zoho.eu/oauth/v2/token")

    def test_subject_unescape(self):
        self.assertEqual(
            subject_from_html("<html><title>[EDIT ME] Build Sheet: A &amp; B</title></html>"),
            "[EDIT ME] Build Sheet: A & B",
        )

    def test_creates_draft_and_records_key_without_sending(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "ZOHO_CLIENT_ID": "id",
                "ZOHO_CLIENT_SECRET": "secret",
                "ZOHO_REFRESH_TOKEN": "refresh",
                "ZOHO_LIST_KEY": "list123",
                "ZOHO_FROM_EMAIL": "weeklyupdate@starthawk.io",
                "ZOHO_TOPIC_ID": "topic-9",
                "ISSUE_DATE": "2026-10-28",
                "CONTENT_URL": "https://tgmarlow.github.io/foundercloud-newsletter/2026-10-28.html",
            }
            content = root / "content"
            content.mkdir()
            (content / "2026-10-28.yml").write_text(
                'preheader: "Plus: a second line."\n',
                encoding="utf-8",
            )
            http = FakeZoho()
            html = (
                "<title>Build Sheet: Hello</title>"
                "The Build Sheet from FounderCloud"
                "2026-10-28"
            )
            with patch("newsletter.zoho.wait_for_page", return_value=html):
                result = create_unsent_draft(env, root, http=http)
            self.assertEqual(result["campaign_key"], "999")
            self.assertEqual(result["status"], "Draft")
            self.assertTrue(all("sendcampaign" not in url for url in http.posts + http.gets))
            self.assertTrue(any(url.endswith("/createCampaign") for url in http.posts))
            self.assertIn("getcampaigndetails", http.gets[0])
            self.assertEqual(http.headers["Authorization"], "Zoho-oauthtoken token-value")
            self.assertNotIn("access_token", json.dumps(http.fields))
            self.assertEqual(http.fields["topicId"], "topic-9")
            self.assertEqual(http.fields["preheader"], "Plus: a second line.")
            self.assertEqual(result["preheader"], "Plus: a second line.")
            saved = json.loads((root / "state" / "featured.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["issues"]["2026-10-28"]["campaign_key"], "999")

            http.posts.clear()
            with patch("newsletter.zoho.wait_for_page", side_effect=AssertionError("should not fetch")):
                again = create_unsent_draft(env, root, http=http)
            self.assertTrue(again["already_exists"])
            self.assertEqual(http.posts, [])

    def test_refuses_placeholder_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "ZOHO_CLIENT_ID": "id",
                "ZOHO_CLIENT_SECRET": "secret",
                "ZOHO_REFRESH_TOKEN": "refresh",
                "ZOHO_LIST_KEY": "list123",
                "ZOHO_FROM_EMAIL": "weeklyupdate@starthawk.io",
                "ZOHO_TOPIC_ID": "topic-9",
                "ISSUE_DATE": "2026-10-28",
                "CONTENT_URL": "https://tgmarlow.github.io/foundercloud-newsletter/2026-10-28.html",
            }
            http = FakeZoho()
            html = (
                "<title>[EDIT ME] Build Sheet: Hello</title>"
                "The Build Sheet from FounderCloud"
                "2026-10-28"
            )
            with patch("newsletter.zoho.wait_for_page", return_value=html):
                result = create_unsent_draft(env, root, http=http)
            self.assertTrue(result["placeholder"])
            self.assertTrue(result["skipped"])
            self.assertEqual(http.posts, [])
            self.assertFalse((root / "state" / "featured.json").exists())
            summary = root / "summary.md"
            with patch.dict(os.environ, {**env, "GITHUB_STEP_SUMMARY": str(summary)}, clear=False):
                with patch("newsletter.zoho.wait_for_page", return_value=html):
                    stdout = io.StringIO()
                    with redirect_stdout(stdout):
                        code = zoho_main([
                            "--date", "2026-10-28",
                            "--content-url", env["CONTENT_URL"],
                            "--root", str(root),
                        ])
            self.assertEqual(code, 0)
            message = no_copy_message("2026-10-28")
            self.assertIn(f"::warning::{message}", stdout.getvalue())
            self.assertEqual(summary.read_text(encoding="utf-8").strip(), message)
            self.assertEqual(http.posts, [])

    def test_reapply_campaign_key_keeps_newer_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            saved = root / "saved.json"
            current = root / "current.json"
            saved.write_text(
                json.dumps({"issues": {"2026-11-02": {"campaign_key": "abc", "posts": ["old"]}}}),
                encoding="utf-8",
            )
            current.write_text(
                json.dumps({"issues": {"2026-11-02": {"posts": ["new"], "needs_edit": False}}}),
                encoding="utf-8",
            )
            self.assertTrue(apply_saved_campaign_keys(saved, current))
            merged = json.loads(current.read_text(encoding="utf-8"))
            issue = merged["issues"]["2026-11-02"]
            self.assertEqual(issue["campaign_key"], "abc")
            self.assertEqual(issue["posts"], ["new"])
            self.assertFalse(apply_saved_campaign_keys(saved, current))


if __name__ == "__main__":
    unittest.main()
