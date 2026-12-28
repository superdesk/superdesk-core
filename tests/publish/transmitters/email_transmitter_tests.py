# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import os
from email import policy
from email.parser import BytesParser
from unittest.mock import Mock, patch

from superdesk.emails import SuperdeskMessage
from superdesk.publish.transmitters.email import EmailPublishService
from superdesk.tests import TestCase


class MockMediaFS:
    """Simple Mocked Media FS"""

    def __init__(self):
        self.get = Mock()
        self.get.side_effect = self._get
        self.read = Mock()
        self.read.side_effect = self._read

    name = "filename"
    content_type = "image/jpeg"

    def _get(self, id, resource):
        return self

    def _read(self):
        dirname = os.path.dirname(os.path.realpath(__file__))
        fixture = os.path.normpath(os.path.join(dirname, "../fixtures", "IPTC-PhotometadataRef-Std2017.1.jpg"))
        with open(fixture, "rb") as f:
            return f.read()


class EmailPublishServiceTest(TestCase):
    filename = "IPTC-PhotometadataRef-Std2017.1.jpg"

    def test_attachment(self):
        queue_item = {
            "item_id": "123",
            "destination": {
                "delivery_type": "email",
                "config": {
                    "media_cid": "MainImage",
                    "media_rendition": "viewImage",
                    "recipients": "a@b.c.d",
                    "attach_media": True,
                    "watermark": True,
                },
                "name": "Email",
                "format": "Email",
            },
            "formatted_item": '{"message_text": "Test", "message_html": "<p>Test</p>", '
            '"message_subject": "Test Subject", "renditions": {"viewImage": {"media": "1234"}}}',
        }

        transmitter = EmailPublishService()
        with (
            patch.object(self.app, "media", MockMediaFS()),
            patch("superdesk.publish.transmitters.email.send_email") as send_email,
        ):
            transmitter._transmit(queue_item=queue_item, subscriber={})

        send_email.assert_called_once()
        email_args = send_email.call_args.kwargs
        self.assertEqual(email_args["subject"], "Test Subject")
        self.assertEqual(len(email_args["attachments"]), 1)
        message = SuperdeskMessage(
            email_args["subject"],
            sender=email_args["sender"],
            recipients=email_args["recipients"],
            body=email_args["text_body"],
            html=email_args["html_body"],
            bcc=email_args["bcc"],
            attachments=email_args["attachments"],
        )
        parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
        attachments = list(parsed.iter_attachments())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["Content-ID"], "MainImage")
        self.assertEqual(attachments[0].get_content_type(), "image/jpeg")
        self.assertTrue(attachments[0].get_payload(decode=True))
