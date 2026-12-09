import socket
from unittest.mock import patch

import requests
import telebot.apihelper

from django.test import TestCase
from django.test.utils import override_settings
from rest_framework.serializers import ValidationError

from allauth.account.models import EmailAddress
from django.contrib.sites.models import Site
from django.core import mail

from app.models import SiteSyndicate, User
from app.models.syndicate_models import Syndicate
from notifications.handlers import handler
from notifications.plugins.discord import DiscordNotificationPlugin
from notifications.plugins.email import EmailNotificationPlugin
from notifications.plugins.telegram import TelegramNotificationPlugin
from notifications.plugins.twilio import TwillioNotificationPlugin


# TWILIO_COUNTRY_CODES restricts which destination countries Twilio is used for;
# the empty default in settings places no restriction, so the Finland asserts need
# a serviced list that excludes it.
@override_settings(TWILIO_COUNTRY_CODES=[1])
class TwilioCountryCodeTestCase(TestCase):

    def setUp(self):
        self.plugin = TwillioNotificationPlugin()

    def test_validate_config_rejects_finland_country_code(self):
        with self.assertRaises(ValidationError):
            self.plugin.validate_config({
                'phone_country_code': '358',
                'phone_number': '401234567',
            })

    @patch('notifications.plugins.twilio.Client')
    def test_send_sms_skips_twilio_for_existing_finland_number(self, mock_client_cls):
        self.plugin.send_sms(body='test', to_number='+358401234567')

        mock_client_cls.assert_not_called()


# A deployment's TWILIO_COUNTRY_CODES may leave out the UK (+44), whose numbers these tests
# send to; no restriction keeps them about the number's form alone.
@override_settings(TWILIO_COUNTRY_CODES=[])
class TwilioNumberNormalizationTestCase(TestCase):

    def setUp(self):
        self.plugin = TwillioNotificationPlugin()

    @patch.dict('os.environ', {'TWILIO_ACCOUNT_SID': 'sid', 'TWILIO_AUTH_TOKEN': 'token', 'TWILIO_FROM_NUMBER': '+15550100'})
    @patch('notifications.plugins.twilio.Client')
    def test_send_sms_drops_the_national_trunk_prefix_kept_after_the_country_code(self, mock_client_cls):
        self.plugin.send_sms(body='test', to_number='+4407786011234')

        mock_client_cls.return_value.messages.create.assert_called_once_with(
            body='test', to='+447786011234', from_='+15550100')

    @patch.dict('os.environ', {'TWILIO_ACCOUNT_SID': 'sid', 'TWILIO_AUTH_TOKEN': 'token', 'TWILIO_FROM_NUMBER': '+15550100'})
    @patch('notifications.plugins.twilio.Client')
    def test_send_sms_leaves_a_normal_number_unchanged(self, mock_client_cls):
        self.plugin.send_sms(body='test', to_number='+14155550132')

        mock_client_cls.return_value.messages.create.assert_called_once_with(
            body='test', to='+14155550132', from_='+15550100')


class DiscordWebhookUrlTestCase(TestCase):

    def setUp(self):
        self.plugin = DiscordNotificationPlugin()

    def test_validate_config_rejects_text_that_is_not_a_webhook_url(self):
        for bad in ('3d Ender printer', 'https://example.com/api/webhooks/1/abc', 'http://discord.com/api/webhooks/1/abc',
                    'https://discord.com/api/webhooks/abc/def'):
            with self.subTest(url=bad):
                with self.assertRaises(ValidationError):
                    self.plugin.validate_config({'webhook_url': bad})

    def test_validate_config_accepts_discord_webhook_urls(self):
        for good in ('https://discord.com/api/webhooks/123456/abc-DEF_123',
                     'https://discordapp.com/api/webhooks/123456/abc',
                     'https://canary.discord.com/api/v10/webhooks/123456/abc',
                     '  https://discord.com/api/webhooks/123456/abc  '):
            with self.subTest(url=good):
                self.assertEqual(
                    self.plugin.validate_config({'webhook_url': good})['webhook_url'], good.strip())

    def test_validate_config_still_allows_clearing_the_url(self):
        self.assertEqual(self.plugin.validate_config({'webhook_url': ''}), {'webhook_url': ''})


@override_settings(EMAIL_HOST='smtp.example.com')
class EmailUnsubscribeHeadersTestCase(TestCase):
    """Gmail and Yahoo require bulk senders to support one-click unsubscribe
    (RFC 8058): an https List-Unsubscribe URL plus List-Unsubscribe-Post."""

    def setUp(self):
        syndicate, _ = Syndicate.objects.get_or_create(id=1, defaults={'name': 'base'})
        site, _ = Site.objects.get_or_create(domain='testserver', defaults={'name': 'testserver'})
        SiteSyndicate.objects.update_or_create(site=site, defaults={'syndicate': syndicate})
        self.user = User.objects.create(email='headers@example.com', syndicate=syndicate)
        EmailAddress.objects.create(user=self.user, email=self.user.email, verified=True, primary=True)

    def test_notification_email_offers_one_click_unsubscribe(self):
        EmailNotificationPlugin().send_emails(
            user=handler.get_user_context(self.user),
            subject='Test',
            mailing_list='print_done',
            template_path='email/test_email.html',
            ctx={},
        )
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0].message()
        self.assertEqual(message['List-Unsubscribe-Post'], 'List-Unsubscribe=One-Click')
        self.assertIn(
            f'/unsubscribe_email/?unsub_token={self.user.unsub_token}&list=print_done>',
            message['List-Unsubscribe'])


@patch.dict('os.environ', {'TELEGRAM_BOT_TOKEN': '123456:test-bot-secret'})
class TelegramErrorWithoutTokenTestCase(TestCase):
    """The Telegram request address holds the bot token. A failed request's error must not."""

    def refused(self, *args, **kwargs):
        raise ConnectionRefusedError(111, 'Connection refused')

    def resolved(self, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.0.2.1', 443))]

    def test_connection_failure_does_not_show_the_token(self):
        telebot.apihelper._get_req_session(reset=True)  # no pooled connection
        # Nothing leaves the test: name lookup is answered locally and every connect is refused.
        with patch('socket.getaddrinfo', self.resolved), patch('socket.socket.connect', self.refused):
            with self.assertRaises(requests.exceptions.ConnectionError) as raised:
                TelegramNotificationPlugin().call_telegram(chat_id='1', message='It works!')

        self.assertIn('/bot<TELEGRAM_BOT_TOKEN>/sendMessage', str(raised.exception))
        self.assertNotIn('test-bot-secret', str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)


class WebhookSsrfGuardTestCase(TestCase):
    """The webhook URL check must look at the host the HTTP client will truly
    connect to, not a host that only urllib.parse reports."""

    def setUp(self):
        from notifications.plugins.webhook import WebhookNotificationPlugin
        self.plugin = WebhookNotificationPlugin()

    def test_backslash_userinfo_internal_host_is_rejected(self):
        # urllib.parse reads the host as 1.1.1.1, but requests connects to 127.0.0.1.
        with self.assertRaises(ValidationError):
            self.plugin.validate_config({'custom_webhook_URL': 'http://127.0.0.1:9999\\@1.1.1.1/'})

    def test_plain_loopback_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.plugin.validate_config({'custom_webhook_URL': 'http://127.0.0.1:9999/'})

    def test_public_url_is_allowed(self):
        cfg = self.plugin.validate_config({'custom_webhook_URL': 'https://example.com/hook'})
        self.assertEqual(cfg['custom_webhook_URL'], 'https://example.com/hook')


class AppriseSsrfGuardTestCase(TestCase):
    """points_inward must check every host the Apprise service will contact,
    including the SMTP server a mailto URL names with ?smtp=."""

    def setUp(self):
        from notifications.plugins.apprise import AppriseNotificationPlugin
        self.plugin = AppriseNotificationPlugin()

    def test_mailto_with_internal_smtp_is_inward(self):
        self.assertTrue(self.plugin.points_inward(
            'mailto://user:pass@example.com?smtp=127.0.0.1&to=victim@example.com'))

    def test_mailto_validate_config_rejects_internal_smtp(self):
        with self.assertRaises(ValidationError):
            self.plugin.validate_config(
                {'apprise_url': 'mailto://user:pass@example.com?smtp=127.0.0.1&to=victim@example.com'})

    def test_json_to_public_host_is_not_inward(self):
        self.assertFalse(self.plugin.points_inward('json://example.com/path'))

    def test_json_to_loopback_is_inward(self):
        self.assertTrue(self.plugin.points_inward('json://127.0.0.1/path'))
