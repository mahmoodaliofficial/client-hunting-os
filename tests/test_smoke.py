import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import dns.resolver
from openpyxl import Workbook

from app import create_app
from app.models import (
    Campaign,
    EmailLog,
    JobRadarLead,
    Lead,
    ReplyLog,
    SenderAccount,
    SuppressionList,
    WatchlistKeyword,
    db,
)
from app.services.autopilot import run_autopilot_cycle
from app.services.campaign_engine import (
    approve_draft,
    create_default_steps,
    enroll_leads,
    generate_drafts_for_campaign,
    process_campaign_sending_tick,
)
from app.services.csv_importer import import_leads_from_file, inspect_upload
from app.services.email_verifier import verify_email
from app.services.imap_monitor import handle_detected_bounce, handle_detected_reply
from app.services.job_radar import run_job_radar_scan
from app.services.maps_scraper import save_scraped_leads
from app.services.settings_service import set_setting
from app.services.telegram_service import (
    notify_job_radar_match,
    send_ntfy_message,
    send_whatsapp_message,
)
from app.services.utils import is_within_send_window
from app.services.website_enricher import apply_enrichment_result, scrape_website_context


class ClientHuntingOSTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test.db")
        self.app = create_app(
            {
                "TESTING": True,
                "ENABLE_SCHEDULER": False,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "ADMIN_USERNAME": "admin",
                "ADMIN_PASSWORD": "test-password-123",
                "SECRET_KEY": "test-secret",
                "UPLOAD_FOLDER": self.tmp_dir.name,
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.tmp_dir.cleanup()

    def _login(self):
        return self.client.post(
            "/login",
            data={"username": "admin", "password": "test-password-123"},
            follow_redirects=True,
        )

    def test_auth_and_all_dashboard_routes(self):
        # Unauthenticated redirects to login
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.location)

        # API route returns 401 JSON
        api_resp = self.client.post("/api/quick-sync-imap")
        self.assertEqual(api_resp.status_code, 401)

        # Health endpoint public
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)

        # Login succeeds
        login_resp = self._login()
        self.assertEqual(login_resp.status_code, 200)
        self.assertIn(b"Command Center", login_resp.data)

        for route in (
            "/",
            "/scraper/",
            "/leads/",
            "/leads/?tab=suppression",
            "/campaigns/",
            "/job-radar/",
            "/replies/",
            "/settings/",
        ):
            r = self.client.get(route)
            self.assertEqual(r.status_code, 200, f"Route failed: {route}")

        # Logout redirects to login
        out = self.client.get("/logout", follow_redirects=False)
        self.assertEqual(out.status_code, 302)

    @patch("app.services.email_verifier.dns.resolver.resolve")
    def test_csv_and_xlsx_import_with_dedup(self, mock_dns):
        mock_dns.return_value = [MagicMock()]

        csv_path = os.path.join(self.tmp_dir.name, "leads.csv")
        with open(csv_path, "w", encoding="utf-8") as fh:
            fh.write(
                "Company Name,First Name,Email,Website,City\n"
                "Acme Labs,Jane,jane@acmelabs.com,https://acmelabs.com,Austin\n"
                "Acme Labs Dup,Jane,jane@acmelabs.com,https://acmelabs.com,Austin\n"
                "Beta Studio,Bob,bob@betastudio.io,betastudio.io,London\n"
            )

        with self.app.app_context():
            preview = inspect_upload(csv_path)
            self.assertEqual(preview["total_rows"], 3)
            self.assertEqual(preview["suggested_mapping"]["business_name"], "Company Name")
            res = import_leads_from_file(
                csv_path, preview["suggested_mapping"], remove_file=True
            )
            self.assertEqual(res["imported"], 2)
            self.assertEqual(res["duplicates"], 1)

            # Excel import deduplicates against existing domain
            xlsx_path = os.path.join(self.tmp_dir.name, "leads.xlsx")
            wb = Workbook()
            ws = wb.active
            ws.append(["Business", "Email", "Website"])
            ws.append(["Beta Duplicate", "team@betastudio.io", "https://www.betastudio.io"])
            ws.append(["Gamma Digital", "founder@gammadigital.co", "https://gammadigital.co"])
            wb.save(xlsx_path)

            x_preview = inspect_upload(xlsx_path)
            x_res = import_leads_from_file(
                xlsx_path, x_preview["suggested_mapping"], remove_file=True
            )
            self.assertEqual(x_res["imported"], 1)
            self.assertEqual(x_res["duplicates"], 1)
            self.assertEqual(Lead.query.count(), 3)

    @patch("app.services.email_verifier.dns.resolver.resolve")
    def test_email_verifier_layers(self, mock_dns):
        with self.app.app_context():
            # Syntax fail
            st, _ = verify_email("not-an-email")
            self.assertEqual(st, "invalid")

            # Disposable fail
            st, reason = verify_email("test@mailinator.com")
            self.assertEqual((st, reason), ("invalid", "disposable_domain"))

            # Hard non-replyable prefix
            st, reason = verify_email("noreply@validcorp.com")
            self.assertEqual((st, reason), ("invalid", "non_replyable_prefix"))

            # Valid MX
            mock_dns.return_value = [MagicMock()]
            st, reason = verify_email("founder@validcorp.com", skip_generic=True)
            self.assertEqual((st, reason), ("valid", "mx_verified"))

            # Generic prefix risky when skip_generic=True, valid when False
            st, reason = verify_email("info@validcorp.com", skip_generic=True)
            self.assertEqual((st, reason), ("risky", "generic_role_prefix"))
            st, reason = verify_email("info@validcorp.com", skip_generic=False)
            self.assertEqual((st, reason), ("valid", "mx_verified"))

            # NXDOMAIN -> invalid
            mock_dns.side_effect = dns.resolver.NXDOMAIN()
            st, reason = verify_email("alice@missingdomain999.com")
            self.assertEqual((st, reason), ("invalid", "no_mx_record"))

            # Suppression list check
            mock_dns.side_effect = None
            mock_dns.return_value = [MagicMock()]
            db.session.add(
                SuppressionList(value="blockedcorp.com", entry_type="domain", reason="test")
            )
            db.session.commit()
            st, reason = verify_email("ceo@blockedcorp.com")
            self.assertEqual((st, reason), ("invalid", "suppressed"))

    @patch("app.services.website_enricher.httpx.Client")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    def test_website_enricher_extracts_emails_socials_and_context(self, mock_dns, mock_httpx_cls):
        mock_dns.return_value = [MagicMock()]
        home_html = """
        <html><head><title>Northstar Web Agency</title>
        <meta name="description" content="Shopify & Next.js conversion agency in Austin.">
        </head><body>
        <h1>We build high-converting Shopify storefronts</h1>
        <p>Northstar Web Agency helps DTC brands scale checkout conversion and automate fulfillment workflows across Texas.</p>
        <a href="/contact">Contact Us</a>
        <a href="https://www.linkedin.com/company/northstar-web">LinkedIn</a>
        <img src="logo@2x.png">
        </body></html>
        """
        contact_html = """
        <html><body>
        <p>Reach out to our founder directly at <a href="mailto:maya@northstarweb.com">maya@northstarweb.com</a> or info@northstarweb.com.</p>
        </body></html>
        """

        def fake_get(url):
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {"content-type": "text/html"}
            resp.url = url
            resp.text = contact_html if "contact" in url else home_html
            return resp

        client_inst = MagicMock()
        client_inst.get.side_effect = fake_get
        mock_httpx_cls.return_value.__enter__.return_value = client_inst

        with self.app.app_context():
            data = scrape_website_context("https://northstarweb.com")
            self.assertTrue(data["ok"])
            # Non-generic domain email ranked first ahead of info@
            self.assertEqual(data["primary_email"], "maya@northstarweb.com")
            self.assertIn("linkedin", data["social_links"])
            self.assertIn("Shopify storefronts", data["website_context"])

            lead = Lead(business_name="Northstar", website="https://northstarweb.com")
            db.session.add(lead)
            db.session.flush()
            apply_enrichment_result(lead, data)
            db.session.commit()
            self.assertEqual(lead.enrichment_status, "enriched")
            self.assertEqual(lead.email, "maya@northstarweb.com")
            self.assertEqual(lead.verification_status, "valid")

    @patch("app.services.campaign_engine.send_with_sender")
    @patch("app.services.llm_service.httpx.Client")
    def test_ai_campaign_sequence_throttling_and_reply_auto_stop(self, mock_llm_http, mock_send):
        llm_resp = MagicMock()
        llm_resp.status_code = 200
        llm_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "subject_a": "quick shopify idea",
                                        "subject_b": "northstar automation question",
                                        "opening_line": "Loved your Shopify conversion work in Austin.",
                                        "email_body": "Hi Maya,\n\nLoved your Shopify conversion work in Austin. I automate order & lead ops in Python. Worth a 10-min chat?\n\nBest,\nAlex",
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_llm_http.return_value.__enter__.return_value.post.return_value = llm_resp
        mock_send.return_value = (True, "<msg-1@sender.com>", None, False)

        with self.app.app_context():
            set_setting("llm_provider", "gemini")
            set_setting("gemini_api_key", "fake-gemini-key")

            sender = SenderAccount(
                name="Alex",
                email="alex@outreach.test",
                provider="smtp",
                smtp_host="smtp.outreach.test",
                daily_limit=20,
                is_active=True,
            )
            l_valid = Lead(
                business_name="Northstar",
                first_name="Maya",
                email="maya@northstar.test",
                domain="northstar.test",
                verification_status="valid",
                website_context="Shopify agency in Austin",
            )
            l_invalid = Lead(
                business_name="Bad Co",
                email="bad@invalid.test",
                verification_status="invalid",
            )
            db.session.add_all([sender, l_valid, l_invalid])
            db.session.commit()

            campaign = Campaign(
                name="Austin Agencies",
                status="active",
                timezone="UTC",
                send_window_start="00:00",
                send_window_end="23:59",
                send_days="0,1,2,3,4,5,6",
                min_delay_seconds=60,
                max_delay_seconds=90,
            )
            db.session.add(campaign)
            db.session.commit()
            create_default_steps(campaign)

            enroll_res = enroll_leads(campaign, [l_valid.id, l_invalid.id])
            self.assertEqual(enroll_res["enrolled"], 1)
            self.assertEqual(enroll_res["skipped_invalid"], 1)

            gen_res = generate_drafts_for_campaign(campaign)
            self.assertEqual(gen_res["generated"], 1)

            log1 = EmailLog.query.filter_by(campaign_id=campaign.id, step_number=1).first()
            self.assertEqual(log1.draft_status, "pending_review")
            approve_draft(log1)

            # Confirm business hours helper works
            self.assertTrue(
                is_within_send_window("UTC", "00:00", "23:59", "0,1,2,3,4,5,6")
            )

            tick_res = process_campaign_sending_tick()
            self.assertEqual(tick_res["sent"], 1)
            db.session.refresh(sender)
            self.assertEqual(sender.sent_today, 1)
            self.assertIsNotNone(sender.next_available_at)

            # Step 2 should be automatically queued 3 days later
            log2 = EmailLog.query.filter_by(campaign_id=campaign.id, step_number=2).first()
            self.assertIsNotNone(log2)
            self.assertEqual(log2.status, "queued")
            self.assertEqual(log2.thread_message_id, "<msg-1@sender.com>")

            # Opt-out reply arrives -> auto-stops Step 2 & adds to suppression list
            with patch("app.services.imap_monitor.notify_email_reply"):
                reply = handle_detected_reply(
                    from_email="maya@northstar.test",
                    subject="Re: quick shopify idea",
                    body="Please unsubscribe me from this list.",
                    message_id="<reply-1@northstar.test>",
                    in_reply_to="<msg-1@sender.com>",
                )
            self.assertIsNotNone(reply)
            self.assertTrue(reply.is_opt_out)
            db.session.refresh(log2)
            db.session.refresh(l_valid)
            self.assertEqual(log2.status, "cancelled")
            self.assertEqual(l_valid.status, "unsubscribed")
            self.assertIsNotNone(
                SuppressionList.query.filter_by(value="maya@northstar.test").first()
            )

    def test_bounce_auto_pause_and_brevo_webhook(self):
        with self.app.app_context():
            set_setting("brevo_webhook_secret", "hook-secret-xyz")
            campaign = Campaign(
                name="Bounce Test", status="active", bounce_pause_threshold=5.0
            )
            db.session.add(campaign)
            lead = Lead(
                business_name="Bounce Co",
                email="dead@bounce.test",
                verification_status="valid",
            )
            db.session.add(lead)
            db.session.commit()

            log = EmailLog(
                campaign_id=campaign.id,
                lead_id=lead.id,
                step_number=1,
                status="sent",
                draft_status="approved",
                message_id="<brevo-123@domain.test>",
            )
            db.session.add(log)
            db.session.commit()

        # Unauthorized secret rejected
        bad = self.client.post(
            "/webhooks/brevo",
            json={"event": "hard_bounce", "email": "dead@bounce.test"},
        )
        self.assertEqual(bad.status_code, 403)

        with patch("app.services.campaign_engine.notify_system_warning"):
            ok = self.client.post(
                "/webhooks/brevo?secret=hook-secret-xyz",
                json={
                    "event": "hard_bounce",
                    "email": "dead@bounce.test",
                    "message-id": "<brevo-123@domain.test>",
                    "reason": "550 5.1.1 user unknown",
                },
            )
        self.assertEqual(ok.status_code, 200)

        with self.app.app_context():
            camp = db.session.get(Campaign, 1)
            self.assertEqual(camp.status, "paused")
            self.assertIn("Auto-paused", camp.pause_reason)
            self.assertIsNotNone(
                SuppressionList.query.filter_by(value="dead@bounce.test").first()
            )

    @patch("app.services.job_radar.notify_job_radar_match")
    @patch("app.services.job_radar.score_and_draft_job_radar")
    @patch("app.services.job_radar.httpx.Client")
    def test_job_radar_discovery_dedup_negative_filter_and_telegram(
        self, mock_httpx_cls, mock_scorer, mock_tg
    ):
        mock_tg.return_value = True

        reddit_payload = {
            "data": {
                "children": [
                    {
                        "data": {
                            "title": "[Hiring] Need Python automation engineer for scraper",
                            "permalink": "/r/forhire/comments/abc123/hiring_python/",
                            "selftext": "Looking for someone to build a reliable pipeline.",
                            "author": "founder_x",
                            "subreddit": "forhire",
                        }
                    },
                    {
                        "data": {
                            "title": "[Hiring] Unpaid intern for python automation",
                            "permalink": "/r/forhire/comments/abc124/unpaid_intern/",
                            "selftext": "Unpaid internship role.",
                            "author": "spam_user",
                            "subreddit": "forhire",
                        }
                    },
                    {
                        "data": {
                            "title": "[For Hire] Python developer available",
                            "permalink": "/r/forhire/comments/abc125/for_hire/",
                            "selftext": "Hire me for python automation.",
                            "author": "dev_y",
                            "subreddit": "forhire",
                        }
                    },
                ]
            }
        }
        serper_payload = {
            "organic": [
                {
                    "title": "Jane Doe on LinkedIn: looking for python automation help",
                    "link": "https://www.linkedin.com/posts/jane-doe_python-activity-999?utm_source=share",
                    "snippet": "Need an automation consultant ASAP.",
                }
            ]
        }

        def fake_get(url, **kwargs):
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = reddit_payload
            return r

        def fake_post(url, **kwargs):
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = serper_payload
            return r

        client_inst = MagicMock()
        client_inst.get.side_effect = fake_get
        client_inst.post.side_effect = fake_post
        mock_httpx_cls.return_value.__enter__.return_value = client_inst

        def fake_score(post):
            if "linkedin.com" in post["url"]:
                return {
                    "relevance_score": 9,
                    "reasoning": "Direct hiring post matching Python automation.",
                    "ai_draft": "Hi Jane, saw your post on Python automation—happy to help!",
                }
            return {
                "relevance_score": 4,
                "reasoning": "Low budget mismatch.",
                "ai_draft": "",
            }

        mock_scorer.side_effect = fake_score

        with self.app.app_context():
            set_setting("gemini_api_key", "fake-key")
            set_setting("serper_api_key", "fake-serper")
            set_setting("job_radar_notify_manual_matches", "true")
            set_setting("job_radar_feeds", "https://www.reddit.com/r/forhire/new.json?limit=25")
            db.session.add(
                WatchlistKeyword(
                    keyword="python automation",
                    negative_keywords="unpaid,intern",
                    sources="linkedin,reddit",
                    is_active=True,
                )
            )
            db.session.commit()

            res1 = run_job_radar_scan()
            # 1 LinkedIn match (score 9 -> New), 1 Reddit [Hiring] (score 4 -> Filtered);
            # Unpaid intern & [For Hire] excluded before scoring!
            self.assertEqual(res1["checked"], 2)
            self.assertEqual(res1["new_matches"], 1)
            self.assertEqual(res1["filtered_out"], 1)
            mock_tg.assert_called_once()

            # Second scan deduplicates via url_hash (even ignoring ?utm_source=)
            res2 = run_job_radar_scan()
            self.assertEqual(res2["checked"], 0)
            self.assertEqual(JobRadarLead.query.filter_by(status="New").count(), 1)

    def test_maps_save_scraped_leads_deduplication(self):
        with self.app.app_context():
            records = [
                {
                    "business_name": "Alpha Dental",
                    "website": "https://www.alphadental.com",
                    "phone": "555-0100",
                    "rating": 4.9,
                    "review_count": 120,
                },
                {
                    "business_name": "Alpha Dental Branch",
                    "website": "http://alphadental.com/austin",
                    "phone": "555-0101",
                },
                {
                    "business_name": "Bravo Dental",
                    "website": "",
                    "phone": "555-0200",
                },
            ]
            new_cnt, dup_cnt = save_scraped_leads(records, None, "Dentist", "Austin, TX")
            self.assertEqual(new_cnt, 2)
            self.assertEqual(dup_cnt, 1)

    @patch("app.services.llm_service.httpx.Client")
    def test_openai_fenced_json_and_brevo_send(self, mock_http):
        from app.services.email_sender import send_email_via_brevo
        from app.services.llm_service import LLMService

        openai_resp = MagicMock()
        openai_resp.status_code = 200
        openai_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '```json\n{"subject_a": "s1", "subject_b": "s2", "opening_line": "hi", "email_body": "body"}\n```'
                    }
                }
            ]
        }
        mock_http.return_value.__enter__.return_value.post.return_value = openai_resp

        with self.app.app_context():
            set_setting("llm_provider", "openai")
            set_setting("openai_api_key", "sk-test")
            parsed = LLMService.generate_json("sys", "usr")
            self.assertEqual(parsed["subject_a"], "s1")

        # Verify Brevo API sender builds expected payload
        brevo_resp = MagicMock()
        brevo_resp.status_code = 201
        brevo_resp.text = '{"messageId": "<brevo-msg-99@brevo.com>"}'
        brevo_resp.json.return_value = {"messageId": "<brevo-msg-99@brevo.com>"}
        mock_http.return_value.__enter__.return_value.post.return_value = brevo_resp

        with patch("app.services.email_sender.httpx.Client", mock_http):
            sender = SenderAccount(
                name="Alex",
                email="alex@sender.test",
                provider="brevo",
                brevo_api_key="xkeysib-test",
            )
            ok, msg_id, err, is_bounce = send_email_via_brevo(
                sender, "to@client.test", "Client", "Hello", "Test body", plain_text_mode=True
            )
            self.assertTrue(ok)
            self.assertEqual(msg_id, "<brevo-msg-99@brevo.com>")
            self.assertIsNone(err)
            self.assertFalse(is_bounce)

    @patch("app.services.telegram_service.httpx.Client")
    def test_telegram_notification_formatting(self, mock_http):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        mock_http.return_value.__enter__.return_value.post.return_value = resp

        with self.app.app_context():
            set_setting("telegram_bot_token", "12345:token")
            set_setting("telegram_chat_id", "999999")
            lead = JobRadarLead(
                url_hash="abc",
                source="LinkedIn (Serper)",
                title="Need <Python> & AI Engineer",
                url="https://linkedin.com/posts/test",
                snippet="Looking for automation help.",
                matched_keyword="python",
                relevance_score=9,
                ai_draft="Hi! Happy to automate this.",
                status="New",
            )
            ok = notify_job_radar_match(lead)
            self.assertTrue(ok)
            call_kwargs = mock_http.return_value.__enter__.return_value.post.call_args.kwargs
            sent_text = call_kwargs["json"]["text"]
            self.assertIn("9/10", sent_text)
            self.assertIn("&lt;Python&gt; &amp; AI Engineer", sent_text)

    @patch("app.services.telegram_service.httpx.Client")
    def test_whatsapp_callmebot_notification(self, mock_http):
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "Message queued. You will receive it in a few seconds."
        mock_http.return_value.__enter__.return_value.get.return_value = resp

        with self.app.app_context():
            set_setting("whatsapp_phone", "+92 318-7532990")
            set_setting("whatsapp_api_key", "7654321")
            ok, info = send_whatsapp_message("Test WhatsApp ping")
            self.assertTrue(ok)
            self.assertEqual(info, "Sent")
            call_kwargs = mock_http.return_value.__enter__.return_value.get.call_args.kwargs
            self.assertEqual(call_kwargs["params"]["phone"], "923187532990")
            self.assertEqual(call_kwargs["params"]["apikey"], "7654321")

            lead = JobRadarLead(
                url_hash="wa-test-1",
                source="Reddit r/forhire",
                title="Hiring Python Scraper Dev",
                url="https://reddit.com/r/forhire/test",
                snippet="Need scraper",
                matched_keyword="python",
                relevance_score=8,
                ai_draft="Hi, I can build this scraper fast.",
                status="New",
            )
            self.assertTrue(notify_job_radar_match(lead))

    @patch("app.services.telegram_service.httpx.Client")
    def test_ntfy_phone_notification(self, mock_http):
        resp = MagicMock()
        resp.status_code = 200
        mock_http.return_value.__enter__.return_value.post.return_value = resp

        with self.app.app_context():
            set_setting("ntfy_topic", "https://ntfy.sh/aiclienthunting-m7492")
            ok, info = send_ntfy_message(
                "Hello Phone", "Live test message", priority="high", tags="rocket"
            )
            self.assertTrue(ok)
            self.assertEqual(info, "Sent")
            call_args = mock_http.return_value.__enter__.return_value.post.call_args
            self.assertEqual(call_args.args[0], "https://ntfy.sh/aiclienthunting-m7492")
            self.assertEqual(call_args.kwargs["headers"]["Title"], "Hello Phone")

            lead = JobRadarLead(
                url_hash="ntfy-test-1",
                source="LinkedIn (Serper)",
                title="Looking for Python Automation",
                url="https://linkedin.com/posts/xyz",
                snippet="Need help",
                matched_keyword="python",
                relevance_score=9,
                ai_draft="Hi, happy to automate this.",
                status="New",
            )
            self.assertTrue(notify_job_radar_match(lead))
            last_call = mock_http.return_value.__enter__.return_value.post.call_args
            self.assertEqual(
                last_call.kwargs["headers"]["Click"], "https://linkedin.com/posts/xyz"
            )

    @patch("app.services.llm_service.httpx.Client")
    def test_gemini_timeout_fallback_to_flash_lite(self, mock_http):
        import httpx as real_httpx
        from app.services.llm_service import LLMError, LLMService

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": '{"relevance_score": 8}'}]}}]
        }
        mock_http.return_value.__enter__.return_value.post.side_effect = [
            real_httpx.ReadTimeout("timeout on primary"),
            ok_resp,
        ]

        with self.app.app_context():
            set_setting("llm_provider", "gemini")
            set_setting("gemini_api_key", "fake-key")
            set_setting("gemini_model", "gemini-3.5-flash")
            res = LLMService.generate_json("sys", "usr")
            self.assertEqual(res["relevance_score"], 8)

            # If both primary and fallback time out, raise LLMError (never raw ReadTimeout)
            mock_http.return_value.__enter__.return_value.post.side_effect = (
                real_httpx.ReadTimeout("both timed out")
            )
            with self.assertRaises(LLMError):
                LLMService.generate_json("sys", "usr")

    @patch("app.services.personalization.LLMService.generate_json")
    def test_job_radar_draft_includes_subject_line(self, mock_llm):
        from app.services.personalization import score_and_draft_job_radar

        mock_llm.return_value = {
            "relevance_score": 9,
            "reasoning": "Direct match for Python automation.",
            "subject_line": "Python automation engineer for your workflow",
            "ai_draft": "Hi Tamer, I build scalable Python automation pipelines. Happy to chat this week.\n\nMahmood Ali",
        }
        with self.app.app_context():
            res = score_and_draft_job_radar(
                {
                    "source": "LinkedIn (Serper)",
                    "matched_keyword": "python automation",
                    "title": "Hiring Python Engineer",
                    "url": "https://linkedin.com/posts/abc",
                    "snippet": "Need Python help, email hiring@acme.test",
                }
            )
            self.assertEqual(res["relevance_score"], 9)
            self.assertTrue(
                res["ai_draft"].startswith("Subject: Python automation engineer for your workflow")
            )
            self.assertIn("Mahmood Ali", res["ai_draft"])

    @patch("app.services.maps_scraper.httpx.Client")
    def test_serper_maps_pagination_passes_ll(self, mock_http):
        from app.services.maps_scraper import _scrape_with_serper

        p1 = MagicMock()
        p1.status_code = 200
        p1.json.return_value = {
            "ll": "@-33.868,151.205,12z",
            "places": [
                {"title": f"Agency {i}", "website": f"https://agency{i}.com.au"}
                for i in range(1, 21)
            ],
        }
        p2 = MagicMock()
        p2.status_code = 200
        p2.json.return_value = {
            "places": [
                {"title": f"Agency {i}", "website": f"https://agency{i}.com.au"}
                for i in range(21, 31)
            ],
        }
        post_mock = mock_http.return_value.__enter__.return_value.post
        post_mock.side_effect = [p1, p2]

        recs = _scrape_with_serper(
            "Digital Marketing Agency", "Sydney, Australia", 30, "serper-key"
        )
        self.assertEqual(len(recs), 30)
        self.assertEqual(post_mock.call_count, 2)
        second_payload = post_mock.call_args_list[1].kwargs["json"]
        self.assertEqual(second_payload["page"], 2)
        self.assertEqual(second_payload["ll"], "@-33.868,151.205,12z")

    @patch("app.services.campaign_engine.generate_cold_email_draft")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    @patch("app.services.website_enricher.scrape_website_context")
    @patch("app.services.autopilot._scrape_with_serper")
    def test_autopilot_pipeline_auto_enrolls_drafts_and_queues(
        self,
        mock_serper,
        mock_scrape_site,
        mock_dns,
        mock_gen_draft,
    ):
        mock_dns.return_value = [MagicMock()]
        mock_serper.return_value = [
            {
                "business_name": "Acme AI Agency",
                "website": "https://acmeai.example",
                "phone": "+1-555-0100",
                "address": "100 Main St, Austin, TX",
            }
        ]
        mock_scrape_site.return_value = {
            "ok": True,
            "emails": ["founder@acmeai.example"],
            "primary_email": "founder@acmeai.example",
            "social_links": {},
            "page_title": "Acme AI Agency",
            "meta_description": "Automation agency",
            "website_context": "Acme AI builds workflows for agencies.",
        }
        mock_gen_draft.return_value = {
            "subject_a": "quick idea for Acme AI",
            "subject_b": "automation for Acme AI",
            "opening_line": "Saw Acme AI builds workflows for agencies.",
            "email_body": "Hi Team,\n\nSaw Acme AI builds workflows for agencies.\n\nBest,\nMahmood",
        }

        with self.app.app_context():
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@example.com",
                provider="brevo",
                daily_limit=300,
                is_active=True,
                brevo_api_key="xkeysib-test",
            )
            db.session.add(sender)
            set_setting("autopilot_enabled", "true")
            set_setting("serper_api_key", "serper-test-key")
            set_setting("autopilot_min_queue", "25")
            set_setting("autopilot_results_per_scrape", "10")
            db.session.commit()

            summary = run_autopilot_cycle(self.app)
            self.assertIsNone(summary["skipped"])
            self.assertEqual(summary["new_leads"], 1)
            self.assertEqual(summary["enriched"], 1)
            self.assertEqual(summary["enrolled"], 1)
            self.assertEqual(summary["drafted"], 1)
            self.assertEqual(summary["queued_step1"], 1)

            log = EmailLog.query.filter_by(step_number=1).first()
            self.assertIsNotNone(log)
            self.assertEqual(log.draft_status, "approved")
            self.assertEqual(log.status, "queued")
            self.assertTrue(log.campaign.auto_approve)
            self.assertEqual(log.campaign.send_window_start, "00:00")
            self.assertEqual(log.campaign.send_window_end, "23:59")

        # Also verify Settings UI route saves autopilot settings and manual trigger works
        self._login()
        post_resp = self.client.post(
            "/settings/autopilot/run", follow_redirects=True
        )
        self.assertEqual(post_resp.status_code, 200)
        self.assertIn(b"Autopilot cycle complete", post_resp.data)

    @patch("app.services.job_radar.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    @patch("app.services.job_radar.notify_job_radar_match")
    @patch("app.services.job_radar.score_and_draft_job_radar")
    @patch("app.services.job_radar.fetch_configured_feeds")
    def test_job_radar_instant_auto_apply_verifies_and_sends(
        self,
        mock_feeds,
        mock_score,
        mock_notify,
        mock_dns,
        mock_send,
    ):
        mock_notify.return_value = True
        mock_dns.return_value = [MagicMock()]
        mock_send.return_value = (True, "<radar-1@test>", None, False)
        mock_feeds.return_value = [
            {
                "source": "Reddit r/forhire",
                "title": "[Hiring] Need Python automation engineer",
                "url": "https://reddit.com/r/forhire/post-auto-1",
                "snippet": "Email founder@hiringstudio.com to apply immediately.",
                "author": "founder_hs",
                "posted_at": datetime.now(timezone.utc).replace(tzinfo=None),
            },
            {
                "source": "Reddit r/forhire",
                "title": "[Hiring] Python scraper needed",
                "url": "https://reddit.com/r/forhire/post-auto-2",
                "snippet": "Write to fakeuser@mailinator.com please.",
                "author": "anon",
                "posted_at": datetime.now(timezone.utc).replace(tzinfo=None),
            },
        ]
        mock_score.return_value = {
            "relevance_score": 9,
            "reasoning": "Direct Python automation fit with budget.",
            "subject_line": "Python automation engineer ready",
            "ai_draft": "Subject: Python automation engineer ready\n\nHi there,\n\nI build production Python scrapers and automation pipelines. Open to a quick chat?\n\nBest,\nMahmood",
        }

        with self.app.app_context():
            db.session.add(
                SenderAccount(
                    name="Mahmood",
                    email="mahmood@example.com",
                    provider="brevo",
                    daily_limit=300,
                    is_active=True,
                )
            )
            db.session.add(
                WatchlistKeyword(
                    keyword="python",
                    negative_keywords="unpaid",
                    sources="reddit",
                    is_active=True,
                )
            )
            set_setting("gemini_api_key", "g-test")
            set_setting("job_radar_min_score", "7")
            set_setting("job_radar_auto_apply_enabled", "true")
            set_setting("job_radar_auto_apply_min_score", "8")
            set_setting("job_radar_feeds", "https://www.reddit.com/r/forhire/new.json")
            db.session.commit()

            res = run_job_radar_scan()
            self.assertEqual(res["new_matches"], 2)
            self.assertEqual(res["auto_applied"], 1)
            mock_send.assert_called_once()
            self.assertEqual(mock_send.call_args.kwargs["to_email"], "founder@hiringstudio.com")

            good_lead = JobRadarLead.query.filter_by(contact_email="founder@hiringstudio.com").first()
            bad_lead = JobRadarLead.query.filter_by(contact_email="fakeuser@mailinator.com").first()
            self.assertTrue(good_lead.auto_applied)
            self.assertEqual(good_lead.status, "Applied")
            self.assertFalse(bad_lead.auto_applied)
            self.assertEqual(bad_lead.status, "New")

    @patch("app.services.reply_brain.send_with_sender")
    @patch("app.services.telegram_service.httpx.Client")
    def test_reply_brain_intent_booking_and_ooo_rescheduler(
        self, mock_tg_http, mock_send
    ):
        mock_send.return_value = (True, "<reply-sent-1@test>", None, False)

        with self.app.app_context():
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@example.com",
                provider="brevo",
                daily_limit=300,
                is_active=True,
            )
            db.session.add(sender)
            set_setting("booking_link", "https://cal.com/mahmood/15min")
            set_setting("auto_send_booking_reply", "true")

            camp = Campaign(name="Reply Brain Campaign", status="active")
            db.session.add(camp)
            db.session.commit()

            lead1 = Lead(
                business_name="Alpha Studio",
                first_name="Liam",
                email="liam@alphastudio.com",
                verification_status="valid",
                status="in_campaign",
            )
            lead2 = Lead(
                business_name="Beta Agency",
                first_name="Nora",
                email="nora@betaagency.com",
                verification_status="valid",
                status="in_campaign",
            )
            db.session.add_all([lead1, lead2])
            db.session.commit()

            log1 = EmailLog(
                campaign_id=camp.id,
                lead_id=lead1.id,
                step_number=1,
                subject="automation idea for Alpha Studio",
                body="Hi Liam",
                draft_status="approved",
                status="sent",
                message_id="<out-1@test>",
                sender_account_id=sender.id,
                sent_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
            log2_step1 = EmailLog(
                campaign_id=camp.id,
                lead_id=lead2.id,
                step_number=1,
                subject="workflow idea for Beta Agency",
                body="Hi Nora",
                draft_status="approved",
                status="sent",
                message_id="<out-2@test>",
                sender_account_id=sender.id,
                sent_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
            log2_step2 = EmailLog(
                campaign_id=camp.id,
                lead_id=lead2.id,
                step_number=2,
                subject="Re: workflow idea for Beta Agency",
                body="Bump",
                draft_status="not_needed",
                status="queued",
                scheduled_for=datetime(2026, 12, 5, 10, 0, 0),
            )
            db.session.add_all([log1, log2_step1, log2_step2])
            db.session.commit()

            # 1. Interested reply -> auto-sends Calendly booking link
            r1 = handle_detected_reply(
                from_email="liam@alphastudio.com",
                subject="Re: automation idea",
                body="Yes, sounds very interesting! Let's talk this week.",
                message_id="<in-1@alphastudio.com>",
                in_reply_to="<out-1@test>",
            )
            self.assertEqual(r1.ai_intent, "Interested")
            self.assertTrue(r1.ai_reply_sent)
            self.assertIn("https://cal.com/mahmood/15min", r1.ai_reply_draft)
            self.assertEqual(r1.crm_status, "Call Booked")
            mock_send.assert_called_once()

            # 2. Out-of-Office reply -> reschedules Step 2 to return date + 2 days
            r2 = handle_detected_reply(
                from_email="nora@betaagency.com",
                subject="Automatic reply: Out of Office",
                body="Thanks for your email. I am out of office until Dec 20, 2026 and back Dec 20, 2026.",
                message_id="<in-2@betaagency.com>",
                in_reply_to="<out-2@test>",
            )
            self.assertEqual(r2.ai_intent, "Out of Office")
            self.assertEqual(r2.ooo_return_date, "2026-12-20")
            db.session.refresh(lead2)
            db.session.refresh(log2_step2)
            self.assertEqual(lead2.status, "in_campaign")
            self.assertEqual(log2_step2.status, "queued")
            self.assertEqual(log2_step2.scheduled_for.date().isoformat(), "2026-12-22")

    @patch("app.services.autopilot.LLMService.generate_json")
    def test_autopilot_infinite_target_expander(self, mock_llm):
        from app.services.autopilot import expand_autopilot_targets_if_needed

        generated_targets = [
            f"AI Niche {i} | City {i}, Country" for i in range(1, 22)
        ]
        mock_llm.return_value = {"targets": generated_targets}

        with self.app.app_context():
            set_setting("gemini_api_key", "g-test")
            set_setting("autopilot_auto_expand_targets", "true")
            set_setting(
                "autopilot_targets",
                "Old Target 1 | New York, USA\nFresh Target A | Austin, USA\nFresh Target B | London, UK",
            )
            set_setting("autopilot_used_targets", "Old Target 1 | New York, USA")
            lead = Lead(
                business_name="Top Responder LLC",
                email="ceo@topresponder.com",
                niche="AI Automation Agency",
                location="London, UK",
                status="replied",
            )
            db.session.add(lead)
            db.session.commit()
            db.session.add(
                ReplyLog(
                    lead_id=lead.id,
                    from_email="ceo@topresponder.com",
                    subject="Re: hey",
                    crm_status="Interested",
                    is_opt_out=False,
                )
            )
            db.session.commit()

            res = expand_autopilot_targets_if_needed()
            self.assertTrue(res["expanded"])
            self.assertEqual(res["added"], 20)
            from app.services.settings_service import get_setting

            saved_lines = [ln for ln in get_setting("autopilot_targets").splitlines() if ln.strip()]
            self.assertEqual(len(saved_lines), 23)

    @patch("app.services.personalization.LLMService.generate_json")
    @patch("app.services.website_enricher.time.perf_counter")
    @patch("app.services.website_enricher.httpx.Client")
    def test_technical_website_auditor_and_prompt_injection(
        self, mock_http, mock_perf, mock_llm
    ):
        from app.services.personalization import generate_cold_email_draft

        mock_perf.side_effect = [10.0, 14.7]  # 4.7s slow homepage
        home_html = """
        <html><head><title>Legacy WP Co</title>
        <link rel="stylesheet" href="/wp-content/themes/main/style.css">
        </head><body>
        <p>We help retail stores manage regional inventory across Texas and Oklahoma.</p>
        <a href="/careers">We are hiring</a>
        <a href="/about">About Us</a>
        </body></html>
        """

        def fake_get(url):
            r = MagicMock()
            r.url = url
            r.headers = {"content-type": "text/html"}
            if "about" in url:
                r.status_code = 404
                r.text = "Not Found"
            else:
                r.status_code = 200
                r.text = home_html
            return r

        mock_http.return_value.__enter__.return_value.get.side_effect = fake_get
        mock_llm.return_value = {
            "subject_a": "quick speed fix",
            "subject_b": "Legacy WP Co careers",
            "opening_line": "Noticed Legacy WP Co runs WordPress with a 4.7s load time and is hiring.",
            "email_body": "Hi Team,\n\nNoticed Legacy WP Co runs WordPress with a 4.7s load time.\n\nBest,\nMahmood",
        }

        with self.app.app_context():
            data = scrape_website_context("https://legacywp.example")
            self.assertTrue(data["ok"])
            audit = data["tech_audit"]
            self.assertTrue(audit["is_slow"])
            self.assertIn("WordPress", audit["tech_stack"])
            self.assertTrue(audit["has_careers_page"])
            self.assertFalse(audit["has_chatbot"])
            self.assertTrue(audit["missing_meta_description"])
            self.assertGreaterEqual(audit["broken_links_count"], 1)

            lead = Lead(
                business_name="Legacy WP Co",
                email="founder@legacywp.example",
                website="https://legacywp.example",
                location="Austin, TX",
                verification_status="valid",
            )
            apply_enrichment_result(lead, data)
            self.assertEqual(lead.lead_timezone, "America/Chicago")

            generate_cold_email_draft(lead, winning_angle="Ask specific speed questions")
            prompt_sent = mock_llm.call_args.args[1]
            self.assertIn("TECHNICAL WEBSITE AUDIT SIGNALS:", prompt_sent)
            self.assertIn("WordPress", prompt_sent)
            self.assertIn("Ask specific speed questions", prompt_sent)

    @patch("app.services.campaign_engine.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    def test_per_lead_local_timezone_and_ab_optimizer(self, mock_dns, mock_send):
        from app.services.ab_optimizer import run_ab_optimization

        mock_dns.return_value = [MagicMock()]
        mock_send.return_value = (True, "<tz-1@test>", None, False)

        with self.app.app_context():
            db.session.add(
                SenderAccount(
                    name="Mahmood",
                    email="mahmood@example.com",
                    provider="brevo",
                    daily_limit=300,
                    is_active=True,
                )
            )
            camp = Campaign(
                name="Local TZ + A/B Campaign",
                status="active",
                auto_approve=True,
                use_lead_timezone=True,
                timezone="UTC",
            )
            db.session.add(camp)
            db.session.commit()

            ny_lead = Lead(
                business_name="NY Agency",
                email="ceo@nyagency.com",
                location="New York, USA",
                lead_timezone="America/New_York",
                verification_status="valid",
                status="in_campaign",
            )
            uk_lead = Lead(
                business_name="London Studio",
                email="ceo@londonstudio.co.uk",
                location="London, UK",
                lead_timezone="Europe/London",
                verification_status="valid",
                status="in_campaign",
            )
            db.session.add_all([ny_lead, uk_lead])
            db.session.commit()

            ny_log = EmailLog(
                campaign_id=camp.id,
                lead_id=ny_lead.id,
                step_number=1,
                ab_variant="A",
                subject="Subj A NY",
                body="Body",
                draft_status="approved",
                status="queued",
                scheduled_for=datetime(2026, 12, 3, 9, 0, 0),
            )
            uk_log = EmailLog(
                campaign_id=camp.id,
                lead_id=uk_lead.id,
                step_number=1,
                ab_variant="B",
                subject="Subj B London",
                body="Body",
                draft_status="approved",
                status="queued",
                scheduled_for=datetime(2026, 12, 3, 9, 30, 0),
            )
            db.session.add_all([ny_log, uk_log])
            db.session.commit()

            # 2026-12-03 (Thu) 10:00 UTC = 05:00 NY (blocked), 10:00 London (allowed!)
            tick = process_campaign_sending_tick(now_override=datetime(2026, 12, 3, 10, 0, 0))
            self.assertEqual(tick["sent"], 1)
            self.assertEqual(mock_send.call_args.kwargs["to_email"], "ceo@londonstudio.co.uk")
            db.session.refresh(ny_log)
            self.assertEqual(ny_log.status, "queued")

            # Seed A/B history + run optimizer (min_sends=4)
            for i in range(3):
                l = Lead(
                    business_name=f"Hist {i}",
                    email=f"hist{i}@example.com",
                    verification_status="valid",
                    status="replied" if i > 0 else "in_campaign",
                )
                db.session.add(l)
                db.session.flush()
                db.session.add(
                    EmailLog(
                        campaign_id=camp.id,
                        lead_id=l.id,
                        step_number=1,
                        ab_variant="A" if i == 0 else "B",
                        subject=f"Winning Question {i}",
                        body="Body",
                        draft_status="approved",
                        status="sent",
                        sent_at=datetime(2026, 12, 3, 9, 0, 0),
                    )
                )
                if i > 0:
                    db.session.add(
                        ReplyLog(
                            lead_id=l.id,
                            campaign_id=camp.id,
                            from_email=l.email,
                            subject="Re: Winning Question",
                            is_opt_out=False,
                        )
                    )
            db.session.commit()

            opt_res = run_ab_optimization(min_sends=4)
            self.assertTrue(opt_res["results"][0]["updated"])
            db.session.refresh(camp)
            self.assertEqual(camp.winning_ab_variant, "B")
            self.assertTrue(bool(camp.ab_winning_angle))

            # New enrollments should shift 80% to B
            fresh_ids = []
            for j in range(10):
                fl = Lead(
                    business_name=f"Fresh {j}",
                    email=f"fresh{j}@validcorp.com",
                    verification_status="valid",
                    status="new",
                )
                db.session.add(fl)
                db.session.flush()
                fresh_ids.append(fl.id)
            db.session.commit()
            enroll_leads(camp, fresh_ids)
            new_logs = EmailLog.query.filter(EmailLog.lead_id.in_(fresh_ids)).all()
            b_count = sum(1 for lg in new_logs if lg.ab_variant == "B")
            self.assertGreaterEqual(b_count, 7)

    @patch("app.services.reply_brain.send_with_sender")
    @patch("app.services.job_radar.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    @patch("app.services.telegram_service.httpx.Client")
    def test_telegram_two_way_interactive_callbacks_and_commands(
        self, mock_tg_http, mock_dns, mock_radar_send, mock_reply_send
    ):
        from app.services.telegram_bot import handle_telegram_update

        tg_resp = MagicMock()
        tg_resp.status_code = 200
        tg_resp.json.return_value = {"ok": True}
        mock_tg_http.return_value.__enter__.return_value.post.return_value = tg_resp
        mock_dns.return_value = [MagicMock()]
        mock_radar_send.return_value = (True, "<tg-r@test>", None, False)
        mock_reply_send.return_value = (True, "<tg-rep@test>", None, False)

        with self.app.app_context():
            set_setting("telegram_bot_token", "bot-tok")
            set_setting("telegram_chat_id", "777888")
            set_setting("booking_link", "https://cal.com/mahmood/15min")
            set_setting("autopilot_enabled", "true")

            db.session.add(
                SenderAccount(
                    name="Mahmood",
                    email="mahmood@example.com",
                    provider="brevo",
                    daily_limit=300,
                    is_active=True,
                )
            )
            camp = Campaign(name="TG Control Camp", status="active")
            db.session.add(camp)
            reply = ReplyLog(
                from_email="prospect@client.com",
                subject="Pricing?",
                snippet="How much?",
                ai_intent="Pricing/Info Question",
                crm_status="New",
            )
            job = JobRadarLead(
                url_hash="tg-job-1",
                source="Reddit",
                title="Need Python API dev",
                url="https://reddit.com/r/forhire/tg-1",
                contact_email="client@jobs.com",
                relevance_score=9,
                ai_draft="Subject: Python API help\n\nHi, I can build this FastAPI service fast.\n\nBest,\nMahmood",
                status="New",
            )
            db.session.add_all([reply, job])
            db.session.commit()

            # Unauthorized chat rejected
            unauth = handle_telegram_update(
                {"callback_query": {"id": "1", "message": {"chat": {"id": 9999}}, "data": "autopilot_pause"}}
            )
            self.assertFalse(unauth["ok"])

            # 1. Book button sends booking link
            r_book = handle_telegram_update(
                {"callback_query": {"id": "cb1", "message": {"chat": {"id": 777888}}, "data": f"reply_book:{reply.id}"}}
            )
            self.assertTrue(r_book["ok"])
            db.session.refresh(reply)
            self.assertEqual(reply.crm_status, "Call Booked")
            self.assertTrue(reply.ai_reply_sent)

            # 2. Radar send button sends pitch
            r_rad = handle_telegram_update(
                {"callback_query": {"id": "cb2", "message": {"chat": {"id": 777888}}, "data": f"radar_send:{job.id}"}}
            )
            self.assertTrue(r_rad["ok"])
            db.session.refresh(job)
            self.assertTrue(job.auto_applied)
            self.assertEqual(job.status, "Applied")

            # 3. Pause button pauses autopilot & active campaign
            r_pause = handle_telegram_update(
                {"callback_query": {"id": "cb3", "message": {"chat": {"id": 777888}}, "data": "autopilot_pause"}}
            )
            self.assertTrue(r_pause["ok"])
            db.session.refresh(camp)
            self.assertEqual(camp.status, "paused")

            # 4. /status and /resume commands via Telegram
            st_res = handle_telegram_update(
                {"message": {"chat": {"id": 777888}, "text": "/status"}}
            )
            self.assertEqual(st_res["command"], "/status")
            res_res = handle_telegram_update(
                {"message": {"chat": {"id": 777888}, "text": "/resume"}}
            )
            self.assertEqual(res_res["command"], "/resume")
            db.session.refresh(camp)
            self.assertEqual(camp.status, "active")

    @patch("app.services.job_radar.notify_job_radar_match")
    @patch("app.services.job_radar.score_and_draft_job_radar")
    @patch("app.services.job_radar.httpx.Client")
    @patch("app.services.job_radar.discover_linkedin_dork")
    @patch("app.services.job_radar.fetch_configured_feeds")
    def test_job_radar_serper_reddit_fallback_when_direct_reddit_blocked(
        self,
        mock_feeds,
        mock_linkedin,
        mock_http,
        mock_score,
        mock_notify,
    ):
        mock_feeds.return_value = []  # Simulates Reddit 403 block on cloud VPS
        mock_linkedin.return_value = []
        mock_notify.return_value = True
        mock_score.return_value = {
            "relevance_score": 9,
            "reasoning": "Client wants to hire freelancer for a custom web app MVP.",
            "subject_line": "Python MVP developer ready",
            "ai_draft": "Subject: Python MVP developer ready\n\nHi! I can build your Python web app MVP quickly.\n\nBest,\nMahmood",
        }

        serper_resp = MagicMock()
        serper_resp.status_code = 200
        serper_resp.json.return_value = {
            "organic": [
                {
                    "title": "[Hiring] Need freelancer to build Python web app MVP",
                    "link": "https://www.reddit.com/r/forhire/comments/abc123/hiring_python_mvp/",
                    "snippet": "Budget $800 to build an automated dashboard.",
                },
                {
                    "title": "[For Hire] Python developer looking for work",
                    "link": "https://www.reddit.com/r/forhire/comments/skip1/for_hire/",
                    "snippet": "I am looking for a job.",
                },
            ]
        }
        mock_http.return_value.__enter__.return_value.post.return_value = serper_resp

        with self.app.app_context():
            set_setting("serper_api_key", "serper-test-key")
            set_setting("gemini_api_key", "g-test")
            set_setting("job_radar_min_score", "7")
            set_setting("job_radar_auto_apply_enabled", "false")
            set_setting("job_radar_notify_manual_matches", "true")
            set_setting("job_radar_feeds", "https://www.reddit.com/r/forhire/new.json")
            db.session.add(
                WatchlistKeyword(
                    keyword="python",
                    negative_keywords="unpaid,full-time",
                    sources="linkedin,reddit,feeds",
                    is_active=True,
                )
            )
            db.session.commit()

            res = run_job_radar_scan()
            self.assertEqual(res["checked"], 1)
            self.assertEqual(res["new_matches"], 1)
            lead = JobRadarLead.query.filter_by(source="Reddit (Serper)").first()
            self.assertIsNotNone(lead)
            self.assertIn("MVP", lead.title)
            mock_notify.assert_called_once()

        # Also ensure /health exposes scheduler_running key while remaining HTTP 200
        h = self.client.get("/health")
        self.assertEqual(h.status_code, 200)
        h_json = h.get_json()
        self.assertEqual(h_json["status"], "ok")
        self.assertIn("scheduler_running", h_json)

    @patch("app.services.reply_brain.send_with_sender")
    @patch("app.services.imap_monitor.notify_email_reply", return_value=True)
    @patch("app.services.job_radar.httpx.Client")
    def test_job_radar_fresh_hours_filter_and_zero_permission_auto_reply(
        self, mock_radar_http, _mock_notify_reply, mock_send
    ):
        from app.services.job_radar import _parse_serper_age_hours, discover_reddit_dork

        self.assertAlmostEqual(_parse_serper_age_hours("45 mins ago"), 0.75)
        self.assertEqual(_parse_serper_age_hours("2 hours ago"), 2.0)
        self.assertEqual(_parse_serper_age_hours("1 day ago"), 24.0)

        fresh_resp = MagicMock()
        fresh_resp.status_code = 200
        fresh_resp.json.return_value = {
            "organic": [
                {
                    "title": "[Hiring] Build Shopify & Python sync script",
                    "link": "https://www.reddit.com/r/forhire/comments/fresh1/shopify/",
                    "snippet": "Quick task, budget $300.",
                    "date": "1 hour ago",
                },
                {
                    "title": "[Hiring] Stale project from yesterday",
                    "link": "https://www.reddit.com/r/forhire/comments/stale1/old/",
                    "snippet": "Old listing.",
                    "date": "18 hours ago",
                },
            ]
        }
        mock_radar_http.return_value.__enter__.return_value.post.return_value = fresh_resp
        mock_send.return_value = (True, "<auto-rep@test>", None, False)

        with self.app.app_context():
            set_setting("serper_api_key", "serper-test-key")
            set_setting("job_radar_max_age_hours", "3")
            results = discover_reddit_dork("shopify")
            self.assertEqual(len(results), 1)
            self.assertIn("Shopify", results[0]["title"])
            sent_payload = mock_radar_http.return_value.__enter__.return_value.post.call_args.kwargs["json"]
            self.assertEqual(sent_payload["tbs"], "qdr:h3")

            # Verify Interested/Pricing reply auto-sends even when booking_link is empty
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@example.com",
                provider="brevo",
                daily_limit=300,
                is_active=True,
            )
            db.session.add(sender)
            set_setting("booking_link", "")
            set_setting("auto_send_booking_reply", "true")
            camp = Campaign(name="Zero Perm Camp", status="active")
            db.session.add(camp)
            db.session.commit()

            lead = Lead(
                business_name="Client Co",
                first_name="Sam",
                email="sam@clientco.com",
                verification_status="valid",
                status="in_campaign",
            )
            db.session.add(lead)
            db.session.commit()
            db.session.add(
                EmailLog(
                    campaign_id=camp.id,
                    lead_id=lead.id,
                    step_number=1,
                    subject="quick fix for Client Co",
                    body="Hi Sam",
                    draft_status="approved",
                    status="sent",
                    message_id="<out-zp@test>",
                    sender_account_id=sender.id,
                    sent_at=datetime.now(timezone.utc).replace(tzinfo=None),
                )
            )
            db.session.commit()

            rep = handle_detected_reply(
                from_email="sam@clientco.com",
                subject="Re: quick fix for Client Co",
                body="How much would it cost to fix this this week?",
                message_id="<in-zp@clientco.com>",
                in_reply_to="<out-zp@test>",
            )
            self.assertEqual(rep.ai_intent, "Pricing/Info Question")
            self.assertTrue(rep.ai_reply_sent)
            mock_send.assert_called_once()

    def test_autopilot_small_business_prioritization_and_infinite_matrix(self):
        with self.app.app_context():
            sender = SenderAccount(
                name="Primary Sender",
                email="sender@agency.test",
                smtp_host="smtp.test",
                smtp_port=587,
                smtp_username="sender@agency.test",
                smtp_password="enc",
                daily_limit=40,
                is_active=True,
            )
            campaign = Campaign(
                name="Global Small Business Campaign",
                status="active",
                auto_approve=True,
                use_lead_timezone=True,
            )
            db.session.add_all([sender, campaign])
            db.session.commit()

            set_setting("autopilot_enabled", "true")
            set_setting("autopilot_min_queue", "2")
            set_setting("autopilot_auto_expand_targets", "true")
            set_setting(
                "autopilot_targets",
                "\n".join(
                    [
                        "Plumbing Company | Austin, USA",
                        "Dental Clinic | Manchester, UK",
                        "Auto Repair Shop | Toronto, Canada",
                        "Bakery | Amsterdam, Netherlands",
                        "Hair Salon | Dublin, Ireland",
                    ]
                ),
            )
            set_setting(
                "autopilot_used_targets",
                "\n".join(
                    [
                        "Plumbing Company | Austin, USA",
                        "Dental Clinic | Manchester, UK",
                        "Auto Repair Shop | Toronto, Canada",
                        "Bakery | Amsterdam, Netherlands",
                    ]
                ),
            )
            set_setting("autopilot_target_cursor", "0")

            # Insert mega-chain first, modest clinic second, and high-need small business third
            mega_lead = Lead(
                business_name="Mega National Chain",
                email="info@megachain.example.com",
                location="Austin, USA",
                review_count=1200,
                enrichment_status="completed",
                verification_status="valid",
                status="new",
                tech_audit=json.dumps(
                    {
                        "is_slow": False,
                        "tech_stack": ["Next.js"],
                        "has_chatbot": True,
                    }
                ),
            )
            modest_biz = Lead(
                business_name="Modest City Clinic",
                email="hello@modestclinic.example.com",
                location="Manchester, UK",
                review_count=220,
                enrichment_status="completed",
                verification_status="valid",
                status="new",
                tech_audit=json.dumps(
                    {
                        "is_slow": False,
                        "tech_stack": ["Next.js"],
                        "has_chatbot": True,
                    }
                ),
            )
            small_slow_biz = Lead(
                business_name="Joe Local Plumbing",
                email="joe@joeplumbing.example.com",
                location="Dublin, Ireland",
                review_count=18,
                enrichment_status="completed",
                verification_status="valid",
                status="new",
                tech_audit=json.dumps(
                    {
                        "is_slow": True,
                        "tech_stack": ["Wix"],
                        "has_chatbot": False,
                        "missing_meta_description": True,
                        "broken_links_count": 1,
                    }
                ),
            )
            db.session.add_all([mega_lead, modest_biz, small_slow_biz])
            db.session.commit()

            fake_draft = {
                "subject_a": "quick question about joe plumbing",
                "subject_b": "website speed for joe plumbing",
                "opening_line": "Noticed Joe Local Plumbing's site loaded a bit slowly on mobile.",
                "email_body": "Hi there,\n\nNoticed your website could be faster for local customers. Happy to share a quick mockup.\n\nBest,\nAlex",
            }

            with patch(
                "app.services.campaign_engine.generate_cold_email_draft",
                return_value=fake_draft,
            ), patch(
                "app.services.autopilot._scrape_next_target",
                return_value={"scraped": 0, "new_leads": 0, "target": "Hair Salon | Dublin, Ireland", "error": None},
            ) as mock_scrape, patch(
                "app.services.autopilot.is_within_send_window",
                return_value=False,
            ):
                summary = run_autopilot_cycle(self.app)

                self.assertEqual(summary["targets_added"], 20)
                self.assertGreaterEqual(mock_scrape.call_count, 1)

                db.session.refresh(mega_lead)
                db.session.refresh(modest_biz)
                db.session.refresh(small_slow_biz)

                # Mega-chain (>300 reviews) must be skipped completely
                self.assertEqual(mega_lead.status, "new")
                self.assertIsNone(
                    EmailLog.query.filter_by(lead_id=mega_lead.id).first()
                )

                # High-need small business must be enrolled BEFORE modest modern business
                small_log = EmailLog.query.filter_by(lead_id=small_slow_biz.id).first()
                modest_log = EmailLog.query.filter_by(lead_id=modest_biz.id).first()
                self.assertIsNotNone(small_log)
                self.assertIsNotNone(modest_log)
                self.assertLess(small_log.id, modest_log.id)

                # Even when queued_step1 >= min_queue (2 >= 1), if in_window_now == 0 (< 5),
                # never-stall timezone refill still scrapes next timezone target
                set_setting("autopilot_min_queue", "1")
                mock_scrape.reset_mock()
                refill_summary = run_autopilot_cycle(self.app)
                self.assertEqual(refill_summary["in_window_now"], 0)
                self.assertEqual(mock_scrape.call_count, 1)

    @patch("app.services.website_enricher.httpx.Client")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    def test_website_email_recovery_cfemail_mailto_and_zero_link_step1(
        self, mock_dns, mock_http
    ):
        from app.services.personalization import generate_cold_email_draft, generate_followup_draft

        mock_dns.return_value = [MagicMock()]
        # Cloudflare XOR encoded "sarah.smith@localplumb.test" with key 0x2a
        target = "sarah.smith@localplumb.test"
        key = 0x2A
        cf_hex = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in target)

        home_html = f"""
        <html><head><title>Local Plumb</title>
        <script type="application/ld+json">{{"@type": "LocalBusiness", "founder": {{"name": "Sarah Smith"}}}}</script>
        </head><body>
        <h1>Emergency Plumbing</h1>
        <p>Serving Austin homeowners with fast repairs since 2018.</p>
        <p>Contact: <span class="__cf_email__" data-cfemail="{cf_hex}">[email protected]</span></p>
        <p>Copyright 2021 Local Plumb</p>
        </body></html>
        """

        def fake_get(url):
            r = MagicMock()
            r.status_code = 200
            r.headers = {"content-type": "text/html"}
            r.url = "http://localplumb.test/" if "localplumb.test" in url and not url.startswith("http") else url
            r.text = home_html
            return r

        mock_http.return_value.__enter__.return_value.get.side_effect = fake_get

        with self.app.app_context():
            # mailto: prefix must sanitize cleanly during verification
            st, reason = verify_email("mailto:owner@localplumb.test")
            self.assertEqual((st, reason), ("valid", "mx_verified"))

            data = scrape_website_context("http://localplumb.test")
            self.assertTrue(data["ok"])
            self.assertEqual(data["primary_email"], "sarah.smith@localplumb.test")
            self.assertEqual(data["contact_first_name"], "Sarah")
            audit = data["tech_audit"]
            self.assertTrue(audit["insecure_http"])
            self.assertTrue(audit["not_mobile_friendly"])
            self.assertFalse(audit["has_online_booking"])
            self.assertEqual(audit["outdated_copyright_year"], 2021)

            lead = Lead(
                business_name="Local Plumb (Austin)",
                website="http://localplumb.test",
                location="Austin, TX",
            )
            apply_enrichment_result(lead, data)
            self.assertEqual(lead.first_name, "Sarah")
            self.assertEqual(lead.email, "sarah.smith@localplumb.test")

            with patch(
                "app.services.personalization.LLMService.generate_json",
                return_value={
                    "subject_a": "local plumb site",
                    "subject_b": "quick question sarah",
                    "opening_line": "Noticed Local Plumb shows a Not Secure warning on phones.",
                    "email_body": "Hi Sarah,\n\nNoticed Local Plumb shows a Not Secure warning on phones. See https://github.com/test for examples.\n\nBest,\nMahmood",
                },
            ):
                draft = generate_cold_email_draft(lead)
            self.assertNotIn("https://", draft["email_body"])

            # Verify Step 3 follow-up does NOT contain legacy "automating workflows" boilerplate
            step1 = EmailLog(subject="local plumb site", opening_line=draft["opening_line"])
            subj3, body3 = generate_followup_draft(lead, 3, step1_log=step1)
            self.assertTrue(subj3.startswith("Re:"))
            self.assertNotIn("automating workflows", body3.lower())

    @patch("app.services.maps_scraper.notify_scrape_completed")
    @patch("app.services.autopilot._scrape_with_playwright")
    @patch("app.services.autopilot._scrape_with_serper")
    def test_autopilot_serper_credit_fallback_to_playwright_and_cooldown(
        self, mock_serper, mock_pw, _mock_notify
    ):
        from app.services.autopilot import _scrape_next_target
        from app.services.settings_service import get_setting

        mock_serper.side_effect = RuntimeError(
            'Serper Maps API HTTP 400: {"message":"Not enough credits","statusCode":400}'
        )
        mock_pw.return_value = [
            {
                "business_name": "Free Fallback Plumber",
                "website": "https://fallbackplumb.example",
                "phone": "+1-555-9911",
                "address": "London, UK",
                "review_count": 22,
            }
        ]

        with self.app.app_context():
            set_setting("serper_api_key", "serper-empty-key")
            set_setting("serper_credit_exhausted_until", "")
            db.session.commit()

            res1 = _scrape_next_target(40)
            self.assertIsNone(res1["error"])
            self.assertEqual(res1["new_leads"], 1)
            self.assertEqual(mock_serper.call_count, 1)
            self.assertEqual(mock_pw.call_count, 1)
            self.assertTrue(bool(get_setting("serper_credit_exhausted_until")))

            # Second cycle skips Serper directly while in 12h cooldown
            mock_pw.return_value = []
            _scrape_next_target(40)
            self.assertEqual(mock_serper.call_count, 1)
            self.assertEqual(mock_pw.call_count, 2)

    @patch("app.services.job_radar.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    @patch("app.services.job_radar.notify_job_radar_match")
    @patch("app.services.job_radar.scrape_website_context")
    @patch("app.services.job_radar.score_and_draft_job_radar")
    @patch("app.services.job_radar.httpx.Client")
    def test_job_radar_hackernews_direct_email_and_domain_enrichment(
        self, mock_http, mock_score, mock_site_ctx, mock_notify, mock_dns, mock_send
    ):
        mock_dns.return_value = [MagicMock()]
        mock_notify.return_value = True
        mock_send.return_value = (True, "<hn-apply@test>", None, False)
        mock_site_ctx.return_value = {
            "ok": True,
            "primary_email": "founder@remotecorp.example",
        }
        mock_score.return_value = {
            "relevance_score": 9,
            "reasoning": "Client seeking freelance Python + AI engineer.",
            "subject_line": "Python & Shopify build",
            "ai_draft": "Subject: Python & Shopify build\n\nHi! I can deliver your integration fast.\n\nBest,\nMahmood",
        }

        hn_payload = {
            "hits": [
                {
                    "objectID": "998877",
                    "author": "cto_jane",
                    "created_at_i": 1765400000,
                    "comment_text": "SEEKING FREELANCER | Remote | Need a Python & Shopify developer for API automation. Email jane@hnclient.example",
                },
                {
                    "objectID": "998878",
                    "author": "dev_seeking",
                    "created_at_i": 1765400000,
                    "comment_text": "SEEKING WORK | Full-stack developer available for contract work. email me@dev.example",
                },
            ]
        }
        remotive_payload = {
            "jobs": [
                {
                    "title": "Python Shopify Developer",
                    "company_name": "RemoteCorp",
                    "url": "https://remotive.com/remote-jobs/dev/python-shopify-1",
                    "tags": ["python", "shopify"],
                    "job_type": "contract",
                    "description": '<p>Need a python dev. Check <a href="https://remotecorp.example">our site</a></p>',
                }
            ]
        }

        def fake_get(url, **kwargs):
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = hn_payload if "hn.algolia.com" in url else remotive_payload
            return r

        client_inst = MagicMock()
        client_inst.get.side_effect = fake_get
        mock_http.return_value.__enter__.return_value = client_inst

        with self.app.app_context():
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@example.com",
                provider="smtp",
                smtp_host="smtp.gmail.com",
                smtp_port=587,
                daily_limit=80,
                is_active=True,
            )
            db.session.add(sender)
            set_setting(
                "job_radar_feeds",
                "\n".join(
                    [
                        "https://hn.algolia.com/api/v1/search_by_date?tags=comment&query=SEEKING",
                        "https://remotive.com/api/remote-jobs?limit=10",
                    ]
                ),
            )
            set_setting("job_radar_auto_apply_enabled", "true")
            set_setting("job_radar_auto_apply_min_score", "7")
            set_setting("job_radar_min_score", "7")
            set_setting("gemini_api_key", "fake-key")
            db.session.add(
                WatchlistKeyword(
                    keyword="python",
                    negative_keywords="unpaid",
                    sources="feeds",
                    is_active=True,
                )
            )
            db.session.commit()

            res = run_job_radar_scan()
            # SEEKING WORK skipped; HN SEEKING FREELANCER + Remotive both evaluated & auto-applied!
            self.assertEqual(res["checked"], 2)
            self.assertEqual(res["new_matches"], 2)
            self.assertEqual(res["auto_applied"], 2)

            hn_lead = JobRadarLead.query.filter_by(source="HackerNews").first()
            rem_lead = JobRadarLead.query.filter_by(source="Remotive").first()
            self.assertEqual(hn_lead.contact_email, "jane@hnclient.example")
            self.assertTrue(hn_lead.auto_applied)
            self.assertEqual(rem_lead.contact_email, "founder@remotecorp.example")
            self.assertTrue(rem_lead.auto_applied)

        # Verify Overview alerts render when IMAP is missing and update_sender supports provider switch
        self._login()
        ov = self.client.get("/")
        self.assertEqual(ov.status_code, 200)
        self.assertIn(b"Reply Detection Disconnected", ov.data)

        with self.app.app_context():
            sid = SenderAccount.query.first().id
        upd = self.client.post(
            f"/settings/senders/{sid}/update",
            data={
                "name": "Mahmood Ali",
                "provider": "smtp",
                "daily_limit": "80",
                "smtp_host": "smtp.gmail.com",
                "smtp_port": "587",
                "smtp_username": "mahmood@example.com",
                "smtp_use_tls": "1",
                "imap_host": "imap.gmail.com",
                "imap_port": "993",
                "imap_username": "mahmood@example.com",
                "imap_password": "app-pw-16",
                "imap_use_ssl": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(upd.status_code, 200)
        with self.app.app_context():
            s = db.session.get(SenderAccount, sid)
            self.assertEqual(s.imap_host, "imap.gmail.com")
            self.assertEqual(s.provider, "smtp")

    @patch("app.services.job_radar.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    @patch("app.services.job_radar.notify_job_radar_match")
    @patch("app.services.job_radar.score_and_draft_job_radar")
    @patch("app.services.job_radar.httpx.Client")
    def test_job_radar_freelancer_mastodon_github_and_social_dork(
        self, mock_http, mock_score, mock_notify, mock_dns, mock_send
    ):
        from app.services.job_radar import discover_social_dork

        mock_dns.return_value = [MagicMock()]
        mock_notify.return_value = True
        mock_send.return_value = (True, "<social-apply@test>", None, False)
        mock_score.return_value = {
            "relevance_score": 9,
            "reasoning": "Client needs a custom web app build.",
            "subject_line": "Custom web app build",
            "ai_draft": "Subject: Custom web app build\n\nHi! I can deliver this quickly.\n\nBest,\nMahmood",
        }

        def fake_get(url, **kwargs):
            r = MagicMock()
            r.status_code = 200
            if "customsearch/v1" in url:
                r.json.return_value = {
                    "items": [
                        {
                            "title": "Looking for a web developer",
                            "link": "https://www.facebook.com/groups/startup/posts/111",
                            "snippet": "Need a python developer, email fbclient@acme.example",
                        },
                        {
                            "title": "Need Shopify developer",
                            "link": "https://www.threads.net/@founder/post/222",
                            "snippet": "Hiring freelance developer for web app",
                        },
                        {
                            "title": "Hiring developer",
                            "link": "https://www.instagram.com/p/333",
                            "snippet": "Need someone to build our SaaS MVP",
                        },
                        {
                            "title": "Looking for Python dev",
                            "link": "https://x.com/founder/status/444",
                            "snippet": "DM or reply for paid automation project",
                        },
                    ]
                }
            elif "freelancer.com/api/" in url:
                r.json.return_value = {
                    "result": {
                        "projects": [
                            {
                                "id": 991,
                                "title": "Build a Python SaaS Dashboard",
                                "seo_url": "python/Build-Python-SaaS",
                                "currency": {"code": "USD"},
                                "budget": {"minimum": 500, "maximum": 1500},
                                "description": "Looking for python developer to build web dashboard.",
                            }
                        ]
                    }
                }
            elif "/api/v1/timelines/" in url:
                r.json.return_value = [
                    {
                        "url": "https://mastodon.social/@saasfounder/123",
                        "content": "<p>Hiring a freelance python developer for an app project.</p>",
                        "account": {
                            "display_name": "Elena",
                            "acct": "elena@mastodon.social",
                            "note": "<p>Founder — reach me at elena@saasbuild.example</p>",
                            "fields": [],
                        },
                    }
                ]
            elif "api.github.com/search/issues" in url:
                r.json.return_value = {
                    "items": [
                        {
                            "title": "[$300] Paid python automation fix",
                            "html_url": "https://github.com/org/repo/issues/55",
                            "body": "Looking for freelance help with python integration.",
                            "user": {"login": "orgowner"},
                        }
                    ]
                }
            else:
                r.json.return_value = []
            return r

        client_inst = MagicMock()
        client_inst.get.side_effect = fake_get
        mock_http.return_value.__enter__.return_value = client_inst

        with self.app.app_context():
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@example.com",
                provider="smtp",
                smtp_host="smtp.gmail.com",
                daily_limit=80,
                is_active=True,
            )
            db.session.add(sender)
            set_setting("google_cse_api_key", "cse-test-key")
            set_setting("google_cse_cx", "cse-cx-test")
            set_setting("job_radar_auto_apply_enabled", "true")
            set_setting("job_radar_auto_apply_min_score", "7")
            set_setting("job_radar_min_score", "7")
            set_setting("gemini_api_key", "g-test")
            set_setting(
                "job_radar_feeds",
                "\n".join(
                    [
                        "https://www.freelancer.com/api/projects/0.1/projects/active/?query=python",
                        "https://mastodon.social/api/v1/timelines/tag/freelance?limit=10",
                        "https://api.github.com/search/issues?q=python",
                    ]
                ),
            )
            db.session.add(
                WatchlistKeyword(
                    keyword="python",
                    negative_keywords="unpaid",
                    sources="feeds,social",
                    is_active=True,
                )
            )
            db.session.commit()

            social_posts = discover_social_dork("python")
            self.assertEqual(
                [p["source"] for p in social_posts],
                [
                    "Facebook (Google CSE)",
                    "Threads (Google CSE)",
                    "Instagram (Google CSE)",
                    "X / Twitter (Google CSE)",
                ],
            )

            res = run_job_radar_scan()
            self.assertGreaterEqual(res["new_matches"], 5)
            self.assertEqual(res["auto_applied"], 2)  # FB post email + Mastodon bio email!
            self.assertIsNotNone(JobRadarLead.query.filter_by(source="Freelancer.com").first())
            self.assertIsNotNone(JobRadarLead.query.filter_by(source="GitHub Bounties").first())
            masto = JobRadarLead.query.filter_by(source="Mastodon Social").first()
            self.assertEqual(masto.contact_email, "elena@saasbuild.example")
            self.assertTrue(masto.auto_applied)

    @patch("app.services.job_radar.notify_job_radar_match", return_value=True)
    @patch("app.services.job_radar.score_and_draft_job_radar")
    @patch("app.services.job_radar.httpx.Client")
    def test_job_radar_tavily_brave_pacing_and_telegram_public_feed(
        self, mock_http, mock_score, mock_notify
    ):
        from app.services.job_radar import discover_linkedin_dork, run_job_radar_scan
        from app.services.settings_service import (
            is_tavily_quota_available,
            mark_serper_quota_exhausted,
        )

        mock_score.return_value = {
            "relevance_score": 9,
            "reasoning": "Direct project hiring request.",
            "subject_line": "Ready to build your automation",
            "ai_draft": "Subject: Ready to build your automation\n\nHi! I can start today.",
        }

        api_calls: list[tuple[str, str]] = []
        tavily_fail_next = False

        telegram_html = """
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message_owner_name">Remote Dev Jobs</div>
          <div class="tgme_widget_message_text">
            Looking for a freelance Shopify automation developer ASAP. Reach out at shopclient@brand.example
            <a href="https://brand.example/brief">brief</a>
          </div>
          <a class="tgme_widget_message_date" href="https://t.me/remotedevjobs/42">
            <time datetime="2026-12-12T02:00:00+00:00">02:00</time>
          </a>
        </div>
        """

        def fake_post(url, **kwargs):
            api_calls.append(("POST", url))
            r = MagicMock()
            if "api.tavily.com/search" in url:
                payload = kwargs.get("json") or {}
                headers = kwargs.get("headers") or {}
                self.assertEqual(headers.get("Authorization"), "Bearer tvly-recurring-key")
                self.assertEqual(payload.get("time_range"), "week")
                self.assertEqual(payload.get("include_domains_mode"), "restrict")
                if tavily_fail_next:
                    r.status_code = 429
                    r.text = "Monthly quota exceeded"
                    return r
                r.status_code = 200
                domains = payload.get("include_domains") or []
                if "linkedin.com" in domains:
                    r.json.return_value = {
                        "results": [
                            {
                                "title": "Founder on LinkedIn: need python automation help",
                                "url": "https://www.linkedin.com/posts/founder_python-activity-101",
                                "content": "Looking for a freelance python developer to automate workflows.",
                            }
                        ]
                    }
                elif "reddit.com" in domains:
                    r.json.return_value = {"results": []}
                else:
                    r.json.return_value = {
                        "results": [
                            {
                                "title": "Shopify store owner looking for developer",
                                "url": "https://www.threads.net/@shopowner/post/555",
                                "content": "Need a freelance shopify developer this week.",
                            }
                        ]
                    }
                return r
            r.status_code = 404
            r.text = ""
            return r

        def fake_get(url, **kwargs):
            api_calls.append(("GET", url))
            r = MagicMock()
            if "api.search.brave.com" in url:
                headers = kwargs.get("headers") or {}
                self.assertEqual(headers.get("X-Subscription-Token"), "brave-backup-key")
                self.assertEqual((kwargs.get("params") or {}).get("freshness"), "pd")
                r.status_code = 200
                r.json.return_value = {
                    "web": {
                        "results": [
                            {
                                "title": "Startup CTO on LinkedIn hiring freelance developer",
                                "url": "https://www.linkedin.com/posts/cto_brave-activity-202",
                                "description": "Need freelance python help immediately.",
                            }
                        ]
                    }
                }
                return r
            if "t.me/s/remotedevjobs" in url:
                r.status_code = 200
                r.text = telegram_html
                return r
            r.status_code = 200
            r.text = ""
            r.json.return_value = {}
            return r

        client_inst = MagicMock()
        client_inst.post.side_effect = fake_post
        client_inst.get.side_effect = fake_get
        mock_http.return_value.__enter__.return_value = client_inst

        with self.app.app_context():
            mark_serper_quota_exhausted("exhausted", hours=12)
            set_setting("serper_api_key", "serper-empty")
            set_setting("tavily_api_key", "tvly-recurring-key")
            set_setting("brave_search_api_key", "brave-backup-key")
            set_setting("gemini_api_key", "g-test")
            set_setting("job_radar_min_score", "7")
            set_setting("job_radar_auto_apply_enabled", "false")
            set_setting("job_radar_feeds", "https://t.me/s/remotedevjobs")
            db.session.add(
                WatchlistKeyword(
                    keyword="python",
                    negative_keywords="unpaid",
                    sources="linkedin,social,feeds",
                    is_active=True,
                )
            )
            db.session.add(
                WatchlistKeyword(
                    keyword="shopify",
                    negative_keywords="unpaid",
                    sources="linkedin,social,feeds",
                    is_active=True,
                )
            )
            db.session.commit()

            # 1) First scan uses grouped OR batching (only 2 Tavily calls across 2 watchlists!)
            res1 = run_job_radar_scan()
            tavily_calls = [c for c in api_calls if "tavily.com" in c[1]]
            self.assertEqual(len(tavily_calls), 2)
            self.assertGreaterEqual(res1["new_matches"], 3)
            self.assertIsNotNone(JobRadarLead.query.filter_by(source="LinkedIn (Tavily)").first())
            self.assertIsNotNone(JobRadarLead.query.filter_by(source="Threads (Tavily)").first())
            tg_lead = JobRadarLead.query.filter_by(source="Telegram (@remotedevjobs)").first()
            self.assertIsNotNone(tg_lead)
            self.assertEqual(tg_lead.contact_email, "shopclient@brand.example")

            # 2) Immediate second scan skips metered Tavily due to 150-min batch pacing cooldown
            api_calls.clear()
            run_job_radar_scan()
            self.assertEqual([c for c in api_calls if "tavily.com" in c[1]], [])
            self.assertEqual(len([c for c in api_calls if "t.me/s/" in c[1]]), 1)

            # 3) If Tavily hits 429 quota, it marks cooldown and falls straight back to Brave Search
            tavily_fail_next = True
            brave_posts = discover_linkedin_dork("python")
            self.assertFalse(is_tavily_quota_available())
            self.assertEqual(len(brave_posts), 1)
            self.assertEqual(brave_posts[0]["source"], "LinkedIn (Brave)")
            # Hands-free default suppresses manual-only notifications (no auto-apply happened here)
            mock_notify.assert_not_called()

    @patch("app.services.job_radar.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    @patch("app.services.job_radar.notify_job_radar_match", return_value=True)
    @patch("app.services.job_radar.scrape_website_context")
    @patch("app.services.job_radar.score_and_draft_job_radar")
    @patch("app.services.job_radar.httpx.Client")
    def test_job_radar_hands_free_deep_contact_and_auto_apply_notifications(
        self, mock_http, mock_score, mock_site_ctx, mock_notify, mock_dns, mock_send
    ):
        from app.services.job_radar import _resolve_post_contact_email, run_job_radar_scan

        mock_dns.return_value = [MagicMock()]
        mock_send.return_value = (True, "<hf-apply@test>", None, False)
        mock_score.return_value = {
            "relevance_score": 9,
            "reasoning": "Client needs a freelance software engineer.",
            "subject_line": "Ready to build your software project",
            "ai_draft": "Subject: Ready to build your software project\n\nHi! I can start today.",
        }

        def fake_site_ctx(url):
            if "devfounder.example" in url:
                return {"ok": True, "primary_email": "hello@devfounder.example"}
            if "clientco.example" in url:
                return {"ok": True, "primary_email": "founder@clientco.example"}
            return {"ok": False}

        mock_site_ctx.side_effect = fake_site_ctx

        def fake_get(url, **kwargs):
            r = MagicMock()
            r.status_code = 200
            if "api.github.com/users/ghclient" in url:
                r.json.return_value = {"login": "ghclient", "email": "cto@ghorg.example", "blog": ""}
                return r
            if "dev.to/api/users/by_username" in url:
                r.json.return_value = {"username": "devfounder", "website_url": "https://devfounder.example"}
                return r
            if "dev.to/api/articles/devfounder/need-react-dev-123" in url:
                r.json.return_value = {"body_markdown": "Apply at https://devfounder.example", "body_html": ""}
                return r
            if "remoteok.com/api" in url:
                r.json.return_value = [
                    {"legal": "ok"},
                    {
                        "position": "Freelance Fullstack Dev",
                        "company": "ClientCo",
                        "url": "https://remoteok.com/l/123",
                        "tags": ["python"],
                        "description": "Need automation help, visit http://clientco.example/apply",
                    },
                ]
                return r
            r.json.return_value = {}
            r.text = ""
            return r

        client_inst = MagicMock()
        client_inst.get.side_effect = fake_get
        mock_http.return_value.__enter__.return_value = client_inst

        with self.app.app_context():
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@sender.example",
                provider="smtp",
                smtp_host="smtp.example.com",
                smtp_port=587,
                is_active=True,
                daily_limit=50,
            )
            db.session.add(sender)
            set_setting("gemini_api_key", "g-test")
            set_setting("job_radar_min_score", "7")
            set_setting("job_radar_auto_apply_enabled", "true")
            set_setting("job_radar_auto_apply_min_score", "7")
            set_setting("job_radar_feeds", "https://remoteok.com/api")
            db.session.add(
                WatchlistKeyword(
                    keyword="python",
                    negative_keywords="unpaid",
                    sources="feeds",
                    is_active=True,
                )
            )
            db.session.commit()

            # Check GitHub author API + Dev.to user website API enrichment helpers directly
            gh_email = _resolve_post_contact_email(
                {"source": "GitHub Bounties", "title": "Build CLI", "url": "https://github.com/ghclient/tool/issues/9", "snippet": ""}
            )
            self.assertEqual(gh_email, "cto@ghorg.example")

            dv_email = _resolve_post_contact_email(
                {"source": "Dev.to", "title": "Need React Dev", "url": "https://dev.to/devfounder/need-react-dev-123", "snippet": ""}
            )
            self.assertEqual(dv_email, "hello@devfounder.example")

            # Scan extracts plain-text URL from RemoteOK snippet -> scrapes founder@clientco.example -> auto-applies + notifies once!
            res = run_job_radar_scan()
            self.assertEqual(res["auto_applied"], 1)
            ro = JobRadarLead.query.filter_by(source="RemoteOK").first()
            self.assertIsNotNone(ro)
            self.assertEqual(ro.contact_email, "founder@clientco.example")
            self.assertTrue(ro.auto_applied)
            mock_notify.assert_called_once()

    @patch("app.services.autopilot._scrape_with_playwright")
    def test_autopilot_prefer_open_tz_and_social_noise_filter(self, mock_pw):
        from datetime import datetime, timezone
        from app.services.autopilot import _scrape_next_target
        from app.services.job_radar import _filter_buyer_intent_posts

        mock_pw.return_value = []

        # 1) Social reel/tutorial filter strips non-buyer posts before LLM scoring
        raw_posts = [
            {"url": "https://www.instagram.com/reel/abc", "title": "FastAPI dev", "snippet": "Looking for developer"},
            {"url": "https://www.facebook.com/groups/dev/posts/1", "title": "Learn FastAPI tutorial", "snippet": "Free source code"},
            {"url": "https://www.threads.net/@founder/post/2", "title": "Hiring freelance developer", "snippet": "Need someone to build our SaaS MVP"},
        ]
        filtered = _filter_buyer_intent_posts(raw_posts, blocked_url_parts=("/reel/", "/stories/"))
        self.assertEqual(len(filtered), 1)
        self.assertIn("threads.net", filtered[0]["url"])

        # 2) prefer_open_tz=True skips sleeping city at index 0 and selects an awake timezone target
        fixed_now = datetime(2026, 12, 12, 3, 20, tzinfo=timezone.utc)  # ~11:20 AM Singapore / 22:20 NYC
        with self.app.app_context(), patch(
            "app.services.autopilot.is_within_send_window",
            side_effect=lambda tz, s, e, d: "Singapore" in tz,
        ):
            set_setting("autopilot_targets", "Dental | New York, USA\nWeb Agency | Singapore")
            set_setting("autopilot_target_cursor", "0")
            set_setting("autopilot_used_targets", "")
            res = _scrape_next_target(10, prefer_open_tz=True)
            self.assertEqual(res["target"], "Web Agency | Singapore")

    @patch("app.services.job_radar.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    @patch("app.services.job_radar.notify_job_radar_match", return_value=True)
    @patch("app.services.job_radar.httpx.Client")
    def test_placeholder_block_bounce_dedup_quota_reserve_and_retry(
        self, mock_http, mock_notify, mock_dns, mock_send
    ):
        from app.models import utc_now
        from app.services.campaign_engine import _select_available_sender
        from app.services.imap_monitor import handle_detected_bounce
        from app.services.job_radar import _retry_pending_auto_applies

        mock_dns.return_value = [MagicMock()]
        mock_send.return_value = (True, "<retry@test>", None, False)

        with self.app.app_context():
            # 1) Dummy placeholder addresses must be blocked before sending
            for bad in ("filler@godaddy.com", "example@mail.com", "sample@arinomama.jp", "user@workdomain.com"):
                st, reason = verify_email(bad)
                self.assertEqual((st, reason), ("invalid", "placeholder_email"))

            # 2) Repeat bounce events for an already-bounced lead do not duplicate ActivityLog spam
            lead = Lead(business_name="Bounce Co", email="dead@bounceco.example", verification_status="valid", status="in_campaign")
            db.session.add(lead)
            db.session.commit()
            self.assertTrue(handle_detected_bounce("dead@bounceco.example", reason="550 unknown"))
            self.assertFalse(handle_detected_bounce("dead@bounceco.example", reason="550 unknown"))

            # 3) Cold Outreach respects job_radar_reserved_daily_sends (stops at 25/40 while Job Radar retains 15)
            set_setting("job_radar_reserved_daily_sends", "15")
            set_setting("job_radar_auto_apply_enabled", "true")
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@sender.example",
                provider="smtp",
                smtp_host="smtp.example.com",
                smtp_port=587,
                is_active=True,
                daily_limit=40,
                sent_today=25,
            )
            db.session.add(sender)
            db.session.commit()
            self.assertIsNone(_select_available_sender(utc_now()))

            # 4) Queued/unapplied hot Job Radar lead retries automatically & clears placeholder lead email
            bad_jr = JobRadarLead(
                watchlist_id=None,
                url_hash="h_bad_jr",
                source="GitHub Bounties",
                title="Docs",
                url="https://github.com/a/b/issues/1",
                relevance_score=8,
                ai_draft="Subject: Hi\n\nHi there",
                contact_email="user@workdomain.com",
                status="New",
                auto_applied=False,
            )
            good_jr = JobRadarLead(
                watchlist_id=None,
                url_hash="h_good_jr",
                source="GitHub Bounties",
                title="Need Python API",
                url="https://github.com/a/b/issues/2",
                relevance_score=8,
                ai_draft="Subject: Python API help\n\nHi, happy to help with this API.",
                contact_email="founder@realstartup.io",
                status="New",
                auto_applied=False,
            )
            db.session.add_all([bad_jr, good_jr])
            db.session.commit()

            retried = _retry_pending_auto_applies(limit=3)
            self.assertEqual(retried, 1)
            db.session.refresh(bad_jr)
            db.session.refresh(good_jr)
            self.assertIsNone(bad_jr.contact_email)
            self.assertTrue(good_jr.auto_applied)
            self.assertEqual(good_jr.status, "Applied")
            mock_notify.assert_called_once()

    @patch("app.services.job_radar.scrape_website_context")
    @patch("app.services.job_radar.httpx.Client")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    def test_non_client_shield_social_comment_strip_and_domain_opt_out(
        self, mock_dns, mock_http, mock_scrape_site
    ):
        from app.services.imap_monitor import detect_opt_out, handle_detected_reply
        from app.services.job_radar import _resolve_post_contact_email, extract_post_email

        mock_dns.return_value = [MagicMock()]

        with self.app.app_context():
            # 1) Institutional, privacy/DPO, giant platform, and noreply variants blocked
            for bad_addr in (
                "aginfo@ag.nv.gov",
                "dpo@slack.com",
                "noreply-privacy@salesforce.com",
                "legal@acme.io",
                "privacy@acme.io",
                "admin@state.gov.uk",
            ):
                st, _ = verify_email(bad_addr)
                self.assertEqual(st, "invalid", f"Expected {bad_addr} invalid")

            self.assertEqual(verify_email("founder@realstartup.io")[0], "valid")

            # 2) Social post comments and rival-agency comment pitches do not leak emails/URLs
            fb_post = {
                "source": "Facebook (Tavily)",
                "url": "https://www.facebook.com/groups/123/posts/456",
                "title": "Need Python automation bot",
                "snippet": "Looking for Python bot dev WA +34600000000 # Comments - Agency Owner info@hexabinar.com",
            }
            self.assertEqual(
                extract_post_email(fb_post["title"], fb_post["snippet"], fb_post["source"], fb_post["url"]),
                "",
            )
            li_rival_pitch = {
                "source": "LinkedIn (Tavily)",
                "url": "https://www.linkedin.com/posts/buyer_need-dev-activity-111",
                "title": "Urgently Needed: freelance web developer",
                "snippet": "Mayur 10h I'm an individual Web Designer with 10+ years of experience building responsive sites at https://rival.example",
            }
            self.assertEqual(_resolve_post_contact_email(li_rival_pitch), "")
            mock_scrape_site.assert_not_called()

            li_real_buyer = {
                "source": "LinkedIn (Tavily)",
                "url": "https://www.linkedin.com/posts/founder_ai-activity-222",
                "title": "Hiring freelance Python engineer",
                "snippet": "At Acme AI we build workflow tools. Email founder@acmeai.io to apply.",
            }
            self.assertEqual(
                extract_post_email(
                    li_real_buyer["title"],
                    li_real_buyer["snippet"],
                    li_real_buyer["source"],
                    li_real_buyer["url"],
                ),
                "founder@acmeai.io",
            )

            # 3) GitHub issue third-party bug URLs (ag.nv.gov / slack.com) and non-owner comments are ignored
            gh_users_resp = MagicMock()
            gh_users_resp.status_code = 200
            gh_users_resp.json.return_value = {"login": "expensify", "email": None, "blog": "https://slack.com"}
            gh_comments_resp = MagicMock()
            gh_comments_resp.status_code = 200
            gh_comments_resp.json.return_value = [
                {"user": {"login": "contributor99"}, "body": "Email me contractor@other.io or check https://ag.nv.gov"}
            ]
            mock_http.return_value.__enter__.return_value.get.side_effect = [
                gh_users_resp,
                gh_comments_resp,
            ]
            gh_issue = {
                "source": "GitHub Bounties",
                "url": "https://github.com/expensify/App/issues/84631",
                "title": "Refactor UI navigation",
                "snippet": "Repro on https://ag.nv.gov and join https://slack.com/support",
            }
            self.assertEqual(_resolve_post_contact_email(gh_issue), "")
            mock_scrape_site.assert_not_called()

            # 4) Corporate domain opt-out matching & "stop soliciting" phrase
            self.assertTrue(detect_opt_out("you can jump out. stop soliciting to me"))
            lead = Lead(
                business_name="SwiftKick",
                email="hello@swiftkick.example",
                domain="swiftkick.example",
                verification_status="valid",
                status="in_campaign",
            )
            camp = Campaign(name="App Agencies", status="active")
            db.session.add_all([lead, camp])
            db.session.flush()
            queued = EmailLog(
                campaign_id=camp.id,
                lead_id=lead.id,
                step_number=2,
                status="queued",
                draft_status="approved",
            )
            db.session.add(queued)
            db.session.commit()

            with patch("app.services.imap_monitor.notify_email_reply"):
                reply = handle_detected_reply(
                    from_email="tim@swiftkick.example",
                    subject="Re: scaling bandwidth",
                    body="Unsubscribe",
                    message_id="<tim-optout-1@swiftkick.example>",
                )
            self.assertIsNotNone(reply)
            self.assertTrue(reply.is_opt_out)
            db.session.refresh(lead)
            db.session.refresh(queued)
            self.assertEqual(lead.status, "unsubscribed")
            self.assertEqual(queued.status, "cancelled")
            for val in ("tim@swiftkick.example", "hello@swiftkick.example", "swiftkick.example"):
                self.assertIsNotNone(SuppressionList.query.filter_by(value=val).first())

            # 5) Invalid MX on Job Radar retry clears contact_email so retry loop stops spamming warnings
            mock_dns.side_effect = dns.resolver.NXDOMAIN()
            set_setting("job_radar_auto_apply_enabled", "true")
            set_setting("job_radar_auto_apply_min_score", "7")
            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@sender.example",
                provider="smtp",
                smtp_host="smtp.example.com",
                smtp_port=587,
                is_active=True,
                daily_limit=50,
            )
            nx_jr = JobRadarLead(
                watchlist_id=None,
                url_hash="h_nx_jr",
                source="GitHub Bounties",
                title="Need Python Script",
                url="https://github.com/a/b/issues/99",
                relevance_score=8,
                ai_draft="Subject: Script\n\nHi there",
                contact_email="info@dead-domain.example",
                status="New",
                auto_applied=False,
            )
            db.session.add_all([sender, nx_jr])
            db.session.commit()
            from app.services.job_radar import _retry_pending_auto_applies
            self.assertEqual(_retry_pending_auto_applies(limit=3), 0)
            db.session.refresh(nx_jr)
            self.assertIsNone(nx_jr.contact_email)

            # 6) Bounce-root shields: +tag compliance, GDPR/ICO/NHS, phone-concat digits, dummy gmail & numeric domains
            mock_dns.side_effect = None
            mock_dns.return_value = [MagicMock()]
            for bad_bounce_addr in (
                "legal+privacy@spandigital.com",
                "ukgdpr@michaelpage.com",
                "casework@ico.org.uk",
                "dental.booking@mft.nhs.uk",
                "9683info@thasaamahtechnology.com",
                "john@gmail.com",
                "admin@2020205.ru",
                "aaaaa@aaa.co.jp",
                "hi@mystore.com",
                "impallari@gmail.com",
                "xxx@realco.test",
            ):
                self.assertEqual(
                    verify_email(bad_bounce_addr)[0],
                    "invalid",
                    f"Expected {bad_bounce_addr} to be blocked",
                )

            # 7) HTML tag spacing fix avoids digit concatenation onto emails
            from app.services.website_enricher import _extract_from_html
            parsed_spaced = _extract_from_html(
                "<p><a href='tel:+971501239683'>9683</a><span>info@realco.test</span></p>",
                "https://realco.test/",
                "realco.test",
            )
            self.assertEqual(parsed_spaced["emails"], {"info@realco.test"})

            # 8) Campaign send-time shield cancels stale pre-queued EmailLog with blocked/placeholder email
            stale_lead = Lead(
                business_name="Span Co",
                email="legal+privacy@realco.test",
                domain="realco.test",
                verification_status="valid",
                status="in_campaign",
            )
            db.session.add(stale_lead)
            db.session.flush()
            stale_log = EmailLog(
                campaign_id=camp.id,
                lead_id=stale_lead.id,
                step_number=1,
                subject="Quick note",
                body="Hello",
                status="queued",
                draft_status="approved",
            )
            db.session.add(stale_log)
            # 9) False google.com domain match & noreply senders ignored in IMAP monitor
            g_lead = Lead(
                business_name="Mapped Shop",
                domain="google.com",
                verification_status="valid",
                status="in_campaign",
            )
            db.session.add(g_lead)
            db.session.commit()

            with patch("app.services.campaign_engine.send_with_sender") as mock_camp_send:
                from app.services.campaign_engine import process_campaign_sending_tick
                camp.send_window_start = "00:00"
                camp.send_window_end = "23:59"
                camp.send_days = "0,1,2,3,4,5,6"
                db.session.commit()
                process_campaign_sending_tick()
                mock_camp_send.assert_not_called()
            db.session.refresh(stale_log)
            db.session.refresh(stale_lead)
            self.assertEqual(stale_log.status, "cancelled")
            self.assertEqual(stale_lead.verification_status, "invalid")

            for fake_sys_from in ("googleplay-noreply@google.com", "no-reply@google.com"):
                res_sys = handle_detected_reply(
                    from_email=fake_sys_from,
                    subject="Security / Play update",
                    body="Automated notice",
                    message_id=f"<{fake_sys_from}-msg>",
                )
                self.assertIsNone(res_sys)
            db.session.refresh(g_lead)
            self.assertEqual(g_lead.status, "in_campaign")

    @patch("app.services.telegram_service.httpx.Client")
    @patch("app.services.job_radar.send_with_sender")
    @patch("app.services.email_verifier.dns.resolver.resolve")
    def test_high_reply_sniper_mode_filters_vip_alerts_and_github_skip(
        self, mock_dns, mock_send, mock_tg_http
    ):
        from app.services.autopilot import _enroll_and_draft_top_leads
        from app.services.job_radar import (
            _is_vip_manual_dm_candidate,
            auto_apply_job_radar_lead,
            extract_post_email,
        )

        mock_dns.return_value = [MagicMock()]
        mock_send.return_value = (True, "<sniper@test>", None, False)
        tg_resp = MagicMock()
        tg_resp.status_code = 200
        tg_resp.json.return_value = {"ok": True}
        mock_tg_http.return_value.__enter__.return_value.post.return_value = tg_resp
        mock_tg_http.return_value.__enter__.return_value.get.return_value = tg_resp

        with self.app.app_context():
            # 1) autopilot_enroll_risky=false skips info@ risky leads and only enrolls valid founder leads
            set_setting("autopilot_enroll_risky", "false")
            camp = Campaign(name="Sniper Agencies", status="active", auto_approve=True)
            l_risky = Lead(
                business_name="Generic Info Co",
                email="info@genericco.test",
                verification_status="risky",
                verification_reason="generic_role_prefix",
                status="new",
            )
            l_valid = Lead(
                business_name="Founder Tech Co",
                email="founder@techco.test",
                verification_status="valid",
                verification_reason="mx_verified",
                status="new",
            )
            db.session.add_all([camp, l_risky, l_valid])
            db.session.commit()

            enrolled, _, _ = _enroll_and_draft_top_leads(camp, True, 10)
            self.assertEqual(enrolled, 1)
            db.session.refresh(l_risky)
            db.session.refresh(l_valid)
            self.assertEqual(l_risky.status, "new")
            self.assertEqual(l_valid.status, "in_campaign")

            # 2) LinkedIn developer comment pitch (Satya Ranjan pattern) is stripped cleanly
            comment_email = extract_post_email(
                "Hire Developer for App Build | Dhruva Prasanth | LinkedIn",
                "Hi Dhruva! I'd be interested in exploring your app idea. I'm a freelance Python dev. Happy to connect, Satyaranjan8866@gmail.com",
                "LinkedIn (Tavily)",
                "https://www.linkedin.com/posts/dhruva_app-activity-123",
            )
            self.assertEqual(comment_email, "")

            # 3) Skip GitHub Bounties auto-email when configured, keep VIP Fast-DM alerts for Reddit/LinkedIn/FB >= 8
            set_setting("job_radar_auto_apply_enabled", "true")
            set_setting("job_radar_auto_apply_min_score", "7")
            set_setting("job_radar_skip_github_auto_apply", "true")
            set_setting("job_radar_notify_vip_manual_dm", "true")
            set_setting("job_radar_vip_min_score", "8")
            set_setting("ntfy_topic", "vip-sniper-topic")

            sender = SenderAccount(
                name="Mahmood",
                email="mahmood@sender.test",
                provider="smtp",
                smtp_host="smtp.test",
                smtp_port=587,
                is_active=True,
                daily_limit=95,
            )
            gh_jr = JobRadarLead(
                url_hash="vip_gh_1",
                source="GitHub Bounties",
                title="[Bounty] Migrate lib",
                url="https://github.com/org/repo/issues/5",
                relevance_score=9,
                ai_draft="Subject: Migration\n\nHi there",
                contact_email="maintainer@org.test",
                status="New",
            )
            vip_fb = JobRadarLead(
                url_hash="vip_fb_1",
                source="Facebook (Tavily)",
                title="Need Python automation bot urgently",
                url="https://www.facebook.com/groups/dev/posts/777",
                snippet="Looking for serious Python expert, WhatsApp +34607045761",
                matched_keyword="python",
                relevance_score=9,
                ai_draft="Hi Atif, built similar Python bots—happy to start today.",
                status="New",
            )
            low_dm = JobRadarLead(
                url_hash="vip_rd_7",
                source="Reddit r/forhire",
                title="[Hiring] Quick Python script",
                url="https://www.reddit.com/r/forhire/comments/xyz",
                relevance_score=7,
                ai_draft="Hi, happy to help.",
                status="New",
            )
            db.session.add_all([sender, gh_jr, vip_fb, low_dm])
            db.session.commit()

            ok_gh, msg_gh = auto_apply_job_radar_lead(gh_jr)
            self.assertFalse(ok_gh)
            self.assertIn("GitHub Bounties", msg_gh)
            mock_send.assert_not_called()

            self.assertFalse(_is_vip_manual_dm_candidate(gh_jr))
            self.assertFalse(_is_vip_manual_dm_candidate(low_dm))
            self.assertTrue(_is_vip_manual_dm_candidate(vip_fb))

            self.assertTrue(notify_job_radar_match(vip_fb))
            ntfy_call = mock_tg_http.return_value.__enter__.return_value.post.call_args
            self.assertIn("VIP FAST DM", ntfy_call.kwargs["headers"]["Title"])
            self.assertIn("+34607045761", ntfy_call.kwargs["content"].decode("utf-8"))

    def test_job_radar_prompt_and_output_exclude_direct_project_links(self):
        from unittest.mock import patch
        from app.services.personalization import score_and_draft_job_radar

        with self.app.app_context():
            with patch(
                "app.services.personalization.LLMService.generate_json",
                return_value={
                    "relevance_score": 9,
                    "reasoning": "Strong Python automation fit.",
                    "subject_line": "Python scraper fix",
                    "ai_draft": (
                        "Hi Alex, I can fix your Python scraper today. "
                        "See https://www.pillora.life and https://swiftsave-three.vercel.app for demos. "
                        "Happy to share relevant examples — Mahmood"
                    ),
                },
            ) as mock_llm:
                res = score_and_draft_job_radar(
                    {
                        "source": "Reddit r/forhire",
                        "matched_keyword": "python",
                        "title": "[Hiring] Fix Python scraper",
                        "author": "alex_dev",
                        "url": "https://reddit.com/r/forhire/123",
                        "snippet": "Need help fixing a Python scraper quickly.",
                    }
                )

            sys_prompt, usr_prompt = mock_llm.call_args.args[:2]
            self.assertNotIn("pillora.life", sys_prompt.lower())
            self.assertNotIn("swiftsave-three.vercel.app", sys_prompt.lower())
            self.assertNotIn("pillora.life", usr_prompt.lower())
            self.assertNotIn("swiftsave-three.vercel.app", usr_prompt.lower())
            self.assertNotIn("pillora.life", res["ai_draft"].lower())
            self.assertNotIn("swiftsave-three.vercel.app", res["ai_draft"].lower())

    def test_escaped_angle_email_sanitization_and_agency_niche_prompts(self):
        from unittest.mock import patch
        from app.services.email_verifier import sanitize_email_candidate
        from app.services.personalization import (
            _classify_prospect_segment,
            generate_cold_email_draft,
            generate_followup_draft,
        )
        from app.services.website_enricher import _extract_from_html

        self.assertEqual(
            sanitize_email_candidate("u003esupport@bluehatmarketing.com"),
            "support@bluehatmarketing.com",
        )
        self.assertEqual(
            sanitize_email_candidate("\\u003cOwner@AgencyStudio.io\\u003e"),
            "owner@agencystudio.io",
        )
        extracted = _extract_from_html(
            '<html><body><script>var e="\\u003esales@acmedigital.test\\u003c";</script></body></html>',
            "https://acmedigital.test",
            "acmedigital.test",
        )
        self.assertIn("sales@acmedigital.test", extracted["emails"])

        with self.app.app_context():
            agency_lead = Lead(
                business_name="BlueHat Digital Marketing Agency",
                niche="Digital Marketing Agency",
                email="founder@bluehat.test",
                location="London, UK",
                website_context="We run paid ads and web projects for B2B clients.",
            )
            saas_lead = Lead(
                business_name="FlowOps SaaS",
                niche="SaaS Startup",
                email="cto@flowops.test",
                location="Austin, TX",
                website_context="Cloud workflow software platform.",
            )
            self.assertEqual(_classify_prospect_segment(agency_lead), "agency")
            self.assertEqual(_classify_prospect_segment(saas_lead), "saas_tech")

            with patch(
                "app.services.personalization.LLMService.generate_json",
                return_value={
                    "subject_a": "bluehat dev capacity",
                    "subject_b": "quick question for bluehat",
                    "opening_line": "Noticed BlueHat handles busy paid and web client retainers.",
                    "email_body": "Hi BlueHat team,\n\nNoticed you run client web scopes. Happy to support white-label Next.js and Python overflow.\n\nBest,\nMahmood",
                },
            ) as mock_llm:
                generate_cold_email_draft(agency_lead)
            agency_prompt = mock_llm.call_args.args[1]
            self.assertIn("WHITE-LABEL AGENCY OVERFLOW ANGLE", agency_prompt)

            with patch("app.services.personalization.is_llm_configured", return_value=False):
                step1 = EmailLog(subject="bluehat dev capacity", opening_line="Client web scopes")
                subj2, body2 = generate_followup_draft(agency_lead, 2, step1_log=step1)
                self.assertTrue(subj2.startswith("Re:"))
                self.assertIn("dev overflow", body2.lower())
                self.assertNotIn("http", body2.lower())

                subj3, body3 = generate_followup_draft(agency_lead, 3, step1_log=step1)
                self.assertTrue(subj3.startswith("Re:"))
                self.assertIn("white-label", body3.lower())
                self.assertNotIn("http", body3.lower())

    @patch("app.services.campaign_engine.send_with_sender")
    def test_compliance_block_dangling_url_cleanup_and_step1_priority(self, mock_send):
        from datetime import timedelta
        from app.models import utc_now
        from app.services.email_verifier import is_non_client_email
        from app.services.personalization import _strip_urls_for_deliverability
        from app.services.campaign_engine import process_campaign_sending_tick

        blocked, reason = is_non_client_email("askcompliance@sas.com")
        self.assertTrue(blocked)
        self.assertEqual(reason, "non_replyable_prefix")
        for addr in (
            "consentwithdrawal@intive.com",
            "data.protection@mvpfactory.co",
            "20info@airelite.com.au",
            "20admin@millerwatts.com.au",
            "20customer.support@scrubscleaning.co.uk",
            "nfo@drchoisclinicdxb.com",
            "infor@whatthefitgym.com",
        ):
            b2, r2 = is_non_client_email(addr)
            self.assertTrue(b2, f"Expected blocked: {addr}")
            self.assertEqual(r2, "non_replyable_prefix")

        # Ensure LinkedIn commenter/applicant emails are never extracted as hiring buyer email
        from app.services.job_radar import extract_post_email, auto_apply_job_radar_lead
        from app.services.email_verifier import verify_email
        self.assertEqual(
            extract_post_email(
                "Need an AI Engineer (Claude-Native) | Srinivas Bommena | 87 comments",
                "intrested Hi, I'm Yaswanth Rahul, AI & Automation Developer based in Hyderabad. Available to join immediately. mail: applicant@gmail.com",
                source="LinkedIn (Tavily)",
                url="https://www.linkedin.com/posts/srinivas-ai-1234",
            ),
            "",
        )
        v_stat, v_reason = verify_email("-info@brick.work", check_suppression=False)
        self.assertEqual(v_stat, "invalid")
        self.assertEqual(v_reason, "invalid_syntax")

        # Ensure Job Radar never auto-applies twice to the same contact_email
        with self.app.app_context():
            j1 = JobRadarLead(
                url_hash="dup-hash-1",
                source="Freelancer",
                title="Shopify Speed Optimization",
                url="https://example.com/job/1",
                contact_email="owner@dupstore.test",
                relevance_score=9,
                auto_applied=True,
                status="Applied",
            )
            j2 = JobRadarLead(
                url_hash="dup-hash-2",
                source="Freelancer",
                title="Shopify Speed Optimization",
                url="https://example.com/job/2",
                contact_email="owner@dupstore.test",
                relevance_score=9,
                auto_applied=False,
                status="New",
            )
            db.session.add_all([j1, j2])
            db.session.commit()
            ok, msg = auto_apply_job_radar_lead(j2, force=True)
            self.assertFalse(ok)
            self.assertIn("Already auto-applied", msg)

        cleaned = _strip_urls_for_deliverability(
            "Hi team,\n\nYou can also check a recent client build here: https://example.com\n\nWorth a quick look?"
        )
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("build here:", cleaned.lower())
        self.assertIn("Worth a quick look?", cleaned)

        mock_send.return_value = (True, "<prio@test>", None, False)
        with self.app.app_context():
            sender = SenderAccount(
                name="Primary Sender",
                email="sender@agency.test",
                provider="brevo",
                brevo_api_key="xkeysib-test",
                daily_limit=50,
                is_active=True,
            )
            camp = Campaign(
                name="Priority Order Camp",
                status="active",
                auto_approve=True,
                use_lead_timezone=False,
                send_window_start="00:00",
                send_window_end="23:59",
                send_days="0,1,2,3,4,5,6",
            )
            l_old = Lead(
                business_name="Old Step3 Lead",
                email="old3@agency.test",
                verification_status="valid",
                status="in_campaign",
            )
            l_fresh = Lead(
                business_name="Fresh Step1 Lead",
                email="fresh1@agency.test",
                verification_status="valid",
                status="in_campaign",
            )
            db.session.add_all([sender, camp, l_old, l_fresh])
            db.session.commit()

            now = utc_now()
            log_step3 = EmailLog(
                campaign_id=camp.id,
                lead_id=l_old.id,
                step_number=3,
                subject="Re: old",
                body="Closing loop.",
                draft_status="not_needed",
                status="queued",
                scheduled_for=now - timedelta(days=2),
            )
            log_step1 = EmailLog(
                campaign_id=camp.id,
                lead_id=l_fresh.id,
                step_number=1,
                subject="fresh dev capacity",
                body="Hi Fresh team,\n\nQuick note.",
                draft_status="approved",
                status="queued",
                scheduled_for=now - timedelta(minutes=5),
            )
            db.session.add_all([log_step3, log_step1])
            db.session.commit()

            tick = process_campaign_sending_tick()
            self.assertEqual(tick["sent"], 1)
            self.assertEqual(mock_send.call_args.kwargs["to_email"], "fresh1@agency.test")

    @patch("app.services.llm_service.httpx.Client")
    def test_gemini_429_rotates_to_working_model_and_skips_thought_parts(self, mock_http):
        from app.services.llm_service import LLMService

        rate_limited = MagicMock()
        rate_limited.status_code = 429
        rate_limited.text = "Quota exceeded"

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "Internal reasoning...", "thought": True},
                            {"text": '{"relevance_score": 9}'},
                        ]
                    }
                }
            ]
        }
        mock_http.return_value.__enter__.return_value.post.side_effect = [
            rate_limited,
            ok_resp,
        ]
        with self.app.app_context():
            set_setting("llm_provider", "gemini")
            set_setting("gemini_api_key", "fake-key")
            set_setting("gemini_model", "gemini-3.5-flash-lite")
            res = LLMService.generate_json("sys", "usr")
            self.assertEqual(res["relevance_score"], 9)
            self.assertEqual(mock_http.return_value.__enter__.return_value.post.call_count, 2)

    @patch("app.services.imap_monitor.handle_detected_reply")
    @patch("app.services.imap_monitor.imaplib.IMAP4_SSL")
    @patch("app.services.email_sender.httpx.Client")
    def test_reply_bcc_copy_and_imap_own_sender_loop_guard(
        self, mock_brevo_http, mock_imap_ssl, mock_handle_reply
    ):
        from app.models import ReplyLog
        from app.services.imap_monitor import poll_imap_account
        from app.services.reply_brain import send_ai_reply

        brevo_ok = MagicMock()
        brevo_ok.status_code = 201
        brevo_ok.text = '{"messageId":"<bcc-reply-1@pillora.life>"}'
        brevo_ok.json.return_value = {"messageId": "<bcc-reply-1@pillora.life>"}
        mock_brevo_http.return_value.__enter__.return_value.post.return_value = brevo_ok

        imap_conn = MagicMock()
        imap_conn.search.return_value = ("OK", [b"1"])
        raw_bcc_msg = (
            b"From: Mahmood Ali <mahmood@pillora.life>\r\n"
            b"To: client@example.com\r\n"
            b"Subject: Re: quick note\r\n"
            b"Message-ID: <bcc-reply-1@pillora.life>\r\n\r\n"
            b"Copy of my own sent reply."
        )
        imap_conn.fetch.return_value = ("OK", [(b"1 (RFC822 {100})", raw_bcc_msg)])
        mock_imap_ssl.return_value = imap_conn

        with self.app.app_context():
            set_setting("reply_bcc_email", "ma9930470@gmail.com")
            s1 = SenderAccount(
                name="Gmail Monitor",
                email="monitor@gmail.com",
                provider="smtp",
                imap_host="imap.gmail.com",
                imap_port=993,
                imap_password="app-password",
                daily_limit=0,
                is_active=True,
            )
            s2 = SenderAccount(
                name="Mahmood Ali",
                email="mahmood@pillora.life",
                provider="brevo",
                brevo_api_key="xkeysib-test",
                daily_limit=150,
                is_active=True,
            )
            lead = Lead(
                business_name="Client Co",
                email="client@example.com",
                status="replied",
            )
            db.session.add_all([s1, s2, lead])
            db.session.commit()

            rep = ReplyLog(
                lead_id=lead.id,
                sender_account_id=s2.id,
                from_email="client@example.com",
                subject="Re: quick note",
                snippet="ok send it",
                message_id="<in-msg-1@example.com>",
                ai_intent="Interested",
                ai_reply_draft="Hi there, attached is the concept.\n\nBest,\nMahmood",
            )
            db.session.add(rep)
            db.session.commit()

            ok, _msg = send_ai_reply(rep, mode="ai_draft")
            self.assertTrue(ok)
            posted_json = mock_brevo_http.return_value.__enter__.return_value.post.call_args.kwargs["json"]
            self.assertEqual(posted_json.get("bcc"), [{"email": "ma9930470@gmail.com"}])

            poll_imap_account(s1)
            mock_handle_reply.assert_not_called()

    def test_whatsapp_cloud_api_and_webhook(self):
        from app.services.whatsapp_cloud import normalize_wa_number, send_whatsapp_template

        with self.app.app_context():
            self.assertEqual(normalize_wa_number("0300-1234567"), "923001234567")
            self.assertEqual(normalize_wa_number("+92 324 0800999"), "923240800999")
            self.assertEqual(normalize_wa_number("12345"), "")

            set_setting("wa_cloud_webhook_verify_token", "my-verify-secret")
            set_setting("wa_cloud_phone_number_id", "1234567890")
            set_setting("wa_cloud_access_token", "test-meta-token")
            set_setting("wa_cloud_enabled", "true")

            bad_resp = self.client.get(
                "/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=CHAL123"
            )
            self.assertEqual(bad_resp.status_code, 403)

            ok_resp = self.client.get(
                "/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=my-verify-secret&hub.challenge=CHAL123"
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.get_data(as_text=True), "CHAL123")

            post_resp = self.client.post(
                "/webhooks/whatsapp",
                json={
                    "entry": [
                        {
                            "changes": [
                                {
                                    "value": {
                                        "contacts": [{"wa_id": "923240800999", "profile": {"name": "Ali"}}],
                                        "messages": [
                                            {"from": "923240800999", "type": "text", "text": {"body": "Haan demo bhej dein"}}
                                        ],
                                    }
                                }
                            ]
                        }
                    ]
                },
            )
            self.assertEqual(post_resp.status_code, 200)
            self.assertEqual(post_resp.get_json()["processed"], 1)

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.content = b'{"messages":[{"id":"wamid.TEST123"}]}'
            mock_resp.json.return_value = {"messages": [{"id": "wamid.TEST123"}]}
            with patch("app.services.whatsapp_cloud.httpx.Client") as mock_client:
                mock_client.return_value.__enter__.return_value.post.return_value = mock_resp
                ok, msg_id = send_whatsapp_template(
                    "0324-0800999",
                    template_name="pk_intro_permission",
                    language_code="en",
                    body_params=["Art of Aesthetics", "15.7s"],
                )
            self.assertTrue(ok)
            self.assertEqual(msg_id, "wamid.TEST123")
            posted = mock_client.return_value.__enter__.return_value.post.call_args.kwargs["json"]
            self.assertEqual(posted["to"], "923240800999")
            self.assertEqual(posted["type"], "template")

    def test_mobile_whatsapp_queue_route(self):
        from datetime import timedelta
        from app.models import Campaign, EmailLog, utc_now
        from app.services.whatsapp_cloud import sync_pk_whatsapp_queue

        with self.app.app_context():
            set_setting("ntfy_topic", "test-wa-topic")
            camp = Campaign(name="PK Starter Campaign", status="active")
            db.session.add(camp)
            db.session.flush()
            # 1. Phone-only starter business -> immediate WA queue + ntfy
            l1 = Lead(
                business_name="Art of Aesthetics",
                niche="aesthetic clinic",
                location="DHA Lahore, Pakistan",
                phone="+923240800999",
                website="https://myaoa.co/",
                review_count=45,
                tech_audit='{"load_time_ms": 15704, "is_slow": true}',
                status="new",
            )
            # 2. Emailed starter business with NO reply > 48h -> escalates to WA queue
            l2 = Lead(
                business_name="Lahore Starter Dental",
                niche="dental clinic",
                location="Lahore, Pakistan",
                phone="+923001112233",
                email="hello@starterdental.pk",
                verification_status="valid",
                review_count=30,
                status="completed",
            )
            # 3. Emailed recently (<48h) -> stays in waiting_email, NOT in WA queue yet
            l3 = Lead(
                business_name="Fresh Emailed Clinic",
                niche="dental clinic",
                location="Lahore, Pakistan",
                phone="+923009998877",
                email="hi@freshemailed.pk",
                verification_status="valid",
                review_count=20,
                status="in_campaign",
            )
            db.session.add_all([l1, l2, l3])
            db.session.flush()
            db.session.add_all([
                EmailLog(campaign_id=camp.id, lead_id=l2.id, step_number=1, status="sent", sent_at=utc_now() - timedelta(hours=72)),
                EmailLog(campaign_id=camp.id, lead_id=l3.id, step_number=1, status="sent", sent_at=utc_now() - timedelta(hours=5)),
            ])
            db.session.commit()
            l1_id, l2_id = l1.id, l2.id

            with patch("app.services.telegram_service.send_ntfy_message", return_value=(True, "ok")) as mock_ntfy:
                sync_res = sync_pk_whatsapp_queue(send_ntfy=True)
                self.assertEqual(sync_res["ready"], 2)
                self.assertEqual(sync_res["waiting_email"], 1)
                self.assertEqual(sync_res["newly_notified"], 2)
                mock_ntfy.assert_called_once()
                # Second sync must NOT resend duplicate ntfy alert
                sync_res2 = sync_pk_whatsapp_queue(send_ntfy=True)
                self.assertEqual(sync_res2["newly_notified"], 0)
                self.assertEqual(mock_ntfy.call_count, 1)

        unauth = self.client.get("/leads/whatsapp-queue")
        self.assertEqual(unauth.status_code, 302)

        self._login()
        resp = self.client.get("/leads/whatsapp-queue")
        self.assertEqual(resp.status_code, 200)
        html_body = resp.get_data(as_text=True)
        self.assertIn("Art of Aesthetics", html_body)
        self.assertIn("Lahore Starter Dental", html_body)
        self.assertNotIn("Fresh Emailed Clinic", html_body)

        # Clicking Send on WhatsApp permanently hides it from the pending queue
        act = self.client.post(f"/leads/{l1_id}/wa-action", json={"action": "sent"})
        self.assertEqual(act.status_code, 200)
        self.assertTrue(act.get_json()["ok"])

        with self.app.app_context():
            from app.services.whatsapp_cloud import build_whatsapp_queue_items
            q_after = build_whatsapp_queue_items(include_history=True)
            pending_ids = [x["id"] for x in q_after["pending"]]
            history_ids = [x["id"] for x in q_after["history"]]
            self.assertNotIn(l1_id, pending_ids)
            self.assertIn(l1_id, history_ids)
            self.assertIn(l2_id, pending_ids)


if __name__ == "__main__":
    unittest.main()
