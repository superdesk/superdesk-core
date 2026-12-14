# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import html
import logging

from datetime import timedelta
from superdesk.utc import utcnow
from superdesk.core import get_current_app, get_app_config
from superdesk.core.emails import send_email
from superdesk.core.utils import sha

from superdesk.flask import render_template
from superdesk.types import UsersResourceModel
from superdesk.utils import plaintext_filter

logger = logging.getLogger(__name__)
EMAIL_TIMESTAMP_RESOURCE = "email_timestamps"


async def send_activate_account_email(doc, activate_ttl):
    user = await UsersResourceModel.get_service().find_by_id_raw(doc["user"])
    first_name = user.get("first_name")
    app_name = get_app_config("APPLICATION_NAME")
    admins = get_app_config("ADMINS")
    client_url = get_app_config("CLIENT_URL").rstrip("/")
    url = "{}/#/reset-password?token={}".format(client_url, doc["token"])
    hours = activate_ttl * 24
    subject = await render_template("account_created_subject.txt", app_name=app_name)
    text_body = await render_template(
        "account_created.txt",
        app_name=app_name,
        user=user,
        first_name=first_name,
        instance_url=client_url,
        expires=hours,
        url=url,
    )
    html_body = await render_template(
        "account_created.html",
        app_name=app_name,
        user=user,
        first_name=first_name,
        instance_url=client_url,
        expires=hours,
        url=url,
    )
    await send_email.delay(
        subject=subject, sender=admins[0], recipients=[doc["email"]], text_body=text_body, html_body=html_body
    )


async def send_user_status_changed_email(recipients, status):
    admins = get_app_config("ADMINS")
    app_name = get_app_config("APPLICATION_NAME")
    subject = await render_template("account_status_changed_subject.txt", app_name=app_name, status=status)
    text_body = await render_template("account_status_changed.txt", app_name=app_name, status=status)
    html_body = await render_template("account_status_changed.html", app_name=app_name, status=status)
    await send_email.delay(
        subject=subject, sender=admins[0], recipients=recipients, text_body=text_body, html_body=html_body
    )


async def send_user_type_changed_email(recipients):
    admins = get_app_config("ADMINS")
    app_name = get_app_config("APPLICATION_NAME")
    subject = await render_template("account_type_changed_subject.txt", app_name=app_name)
    text_body = await render_template("account_type_changed.txt", app_name=app_name)
    html_body = await render_template("account_type_changed.html", app_name=app_name)
    await send_email.delay(
        subject=subject, sender=admins[0], recipients=recipients, text_body=text_body, html_body=html_body
    )


async def send_reset_password_email(doc, token_ttl):
    admins = get_app_config("ADMINS")
    client_url = get_app_config("CLIENT_URL").rstrip("/")
    app_name = get_app_config("APPLICATION_NAME")
    url = "{}/#/reset-password?token={}".format(client_url, doc["token"])
    hours = token_ttl * 24
    subject = await render_template("reset_password_subject.txt")
    text_body = await render_template(
        "reset_password.txt", email=doc["email"], expires=hours, url=url, app_name=app_name
    )
    html_body = await render_template(
        "reset_password.html", email=doc["email"], expires=hours, url=url, app_name=app_name
    )
    await send_email.delay(
        subject=subject, sender=admins[0], recipients=[doc["email"]], text_body=text_body, html_body=html_body
    )


async def send_user_mentioned_email(recipients, user_name, doc, url):
    logging.info("sending mention email to: %s", recipients)
    admins = get_app_config("ADMINS")
    app_name = get_app_config("APPLICATION_NAME")
    subject = await render_template("user_mention_subject.txt", username=user_name)
    text_body = await render_template(
        "user_mention.txt", text=doc["text"], username=user_name, link=url, app_name=app_name
    )
    html_body = await render_template(
        "user_mention.html", text=doc["text"], username=user_name, link=url, app_name=app_name
    )
    await send_email.delay(
        subject=subject, sender=admins[0], recipients=recipients, text_body=text_body, html_body=html_body
    )


async def send_activity_emails(activity, recipients):
    now = utcnow()
    message_id = sha(activity)
    # there is no resource for email timestamps registered,
    # so use users resoure to get pymongo db
    email_timestamps = get_current_app().data.mongo.pymongo("users").db[EMAIL_TIMESTAMP_RESOURCE]
    last_message_info = email_timestamps.find_one(message_id)
    resend_interval = get_app_config("EMAIL_NOTIFICATION_RESEND", 24)

    if last_message_info and last_message_info["_created"] + timedelta(hours=resend_interval) > now:
        return

    admins = get_app_config("ADMINS")
    app_name = get_app_config("APPLICATION_NAME")
    link = activity.get("data", {}).get("link", None)

    message = activity.get("message", "")
    notification = plaintext_filter(message)
    html_notification = html.escape(message)
    text_body = await render_template("notification.txt", notification=notification, app_name=app_name, link=link)
    html_body = await render_template(
        "notification.html", notification=html_notification, app_name=app_name, link=link
    )
    subject = await render_template("notification_subject.txt", notification=notification)

    await send_email.delay(
        subject=subject, sender=admins[0], recipients=recipients, text_body=text_body, html_body=html_body
    )
    email_timestamps.update_one({"_id": message_id}, {"$set": {"_id": message_id, "_created": now}}, upsert=True)


async def send_article_killed_email(article, recipients, transmitted_at):
    admins = get_app_config("ADMINS")
    app_name = get_app_config("APPLICATION_NAME")
    place = next(iter(article.get("place") or []), {})
    if place:
        place = place.get("qcode", "")
    body = article.get("body_html", "")

    subject = article.get("headline") or "Kill Notification"
    operation = article.get("operation")

    text_body = await render_template(
        "article_killed.txt", app_name=app_name, place=place, body=body, operation=operation
    )
    html_body = await render_template(
        "article_killed.html", app_name=app_name, place=place, body=body, operation=operation
    )

    await send_email.delay(
        subject=subject, sender=admins[0], recipients=recipients, text_body=text_body, html_body=html_body
    )


async def send_translation_changed(username, article, recipients):
    admins = get_app_config("ADMINS")
    app_name = get_app_config("APPLICATION_NAME")
    client_url = get_app_config("CLIENT_URL", "").rstrip("/")

    link = "{}/#/workspace?item={}&action=edit".format(client_url, article["guid"])
    headline = article.get("headline", link)

    subject = await render_template("translation_changed_subject.txt", headline=headline)
    text_body = await render_template(
        "translation_changed.txt", app_name=app_name, username=username, link=link, headline=headline
    )
    html_body = await render_template(
        "translation_changed.html", app_name=app_name, username=username, link=link, headline=headline
    )

    await send_email.delay(
        subject=subject, sender=admins[0], recipients=recipients, text_body=text_body, html_body=html_body
    )
