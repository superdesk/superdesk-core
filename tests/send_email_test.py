import base64

from superdesk.core.emails import send_email
from superdesk.core.types import EmailAttachment
from superdesk.activity import ACTIVITY_EVENT, notify_and_add_activity
from superdesk.emails import send_user_status_changed_email, send_activity_emails, send_translation_changed
from superdesk.tests import TestCase
from unittest.mock import patch, AsyncMock


class SendEmailTestCase(TestCase):
    async def test_send_email(self):
        with self.app.mail.record_messages() as outbox:
            assert len(outbox) == 0
            await send_user_status_changed_email(["test@sd.io"], "created")
            assert len(outbox) == 1
            assert outbox[0].subject == "Your Superdesk account is created"

    async def test_send_email_multiline_subject(self):
        with self.app.mail.record_messages() as outbox:
            await send_email("foo\nbar", "admin@localhost", ["foo@example.com"], "text", "<p>html</p>")
            assert len(outbox) == 1
            assert outbox[0].subject == "foo"

    async def test_send_email_with_str_attachment(self):
        ics = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
        with self.app.mail.record_messages() as outbox:
            await send_email(
                "subject",
                "admin@localhost",
                ["foo@example.com"],
                "text",
                "<p>html</p>",
                attachments=[EmailAttachment(filename="invite", content_type="text/calendar", data=ics)],
            )
            assert len(outbox) == 1
            attachments = list(outbox[0].iter_attachments())
            assert len(attachments) == 1
            part = attachments[0]
            assert part.get_content_type() == "text/calendar"
            assert part.get_filename() == "invite"
            assert base64.b64decode(part.get_payload()).decode("utf-8") == ics

    async def test_send_activity_emails_error(self):
        recipients = ["foo", "bar"]
        activities = [
            {"message": "error", "data": {"foo": 1}},
            {"message": "error", "data": {"bar": 1}},
        ]
        with patch.object(send_email, "delay", return_value=None, new_callable=AsyncMock) as sent:
            await send_activity_emails(activities[0], recipients)
            self.assertEqual(1, sent.call_count)
            await send_activity_emails(activities[0], recipients)
            self.assertEqual(1, sent.call_count)
            await send_activity_emails(activities[1], recipients)
            self.assertEqual(2, sent.call_count)
            await send_activity_emails(activities[1], recipients)
            self.assertEqual(2, sent.call_count)

    async def test_activity_message_is_plain_text_and_html_escaped(self):
        activity = {
            "message": "Item {{ name }} and <b>literal</b>",
            "data": {"name": "<news> {{ 7 * 7 }}"},
        }

        with patch.object(send_email, "delay", return_value=None, new_callable=AsyncMock) as sent:
            await send_activity_emails(activity, ["recipient@example.com"])

        text_body = sent.await_args.kwargs["text_body"]
        html_body = sent.await_args.kwargs["html_body"]
        self.assertIn("Item {{ name }} and <b>literal</b>", text_body)
        self.assertIn("Item {{ name }} and &lt;b&gt;literal&lt;/b&gt;", html_body)

    async def test_resolved_email_message_does_not_change_activity_data(self):
        user_list = [{}]
        with (
            patch("superdesk.activity.add_activity", new_callable=AsyncMock) as add_activity,
            patch("superdesk.activity.get_user_notification_preferences", return_value={"desktop": False}),
            patch("superdesk.activity.get_recipients", return_value=["recipient@example.com"]),
            patch("superdesk.activity.send_activity_emails", new_callable=AsyncMock) as send_emails,
            patch("superdesk.activity.get_current_app") as current_app,
        ):
            current_app.return_value.get_current_user_dict.return_value = {"display_name": "Editor"}
            await notify_and_add_activity(
                ACTIVITY_EVENT,
                "Provider {{name}}",
                user_list=user_list,
                email_message="Provider resolved <name>",
                name="<script>",
            )

        self.assertEqual(add_activity.await_args.kwargs["msg"], "Provider {{name}}")
        self.assertEqual(add_activity.await_args.kwargs["name"], "<script>")
        activity = send_emails.await_args.kwargs["activity"]
        self.assertEqual(activity["message"], "Editor Provider resolved <name>")
        self.assertEqual(activity["data"], {"name": "<script>"})

    async def test_send_translation_changed(self):
        item = {"_id": "test_id", "guid": "guid", "headline": "headline test"}
        with self.app.mail.record_messages() as outbox:
            assert len(outbox) == 0
            await send_translation_changed("admin", item, ["test@sd.io"])
            assert len(outbox) == 1
            assert outbox[0].subject == "The original item headline test has been changed"
            link = "http://localhost:9000/#/workspace?item=guid&action=edit"
            assert outbox[0].body.find(link) != -1
            assert outbox[0].html.find(link) != -1
