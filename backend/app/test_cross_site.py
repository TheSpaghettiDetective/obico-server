"""Another website must not be able to act through a signed-in person's browser, while every version of the mobile app keeps working."""
import html
import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from allauth.account.models import EmailAddress
from api.test_paid_features import make_user
from app.models import NotificationSetting, Print, Printer
from lib.url_signing import new_signed_url
from notifications.handlers import handler
from notifications.plugin import FailureAlertContext
from notifications.plugins.email import EmailNotificationPlugin
from notifications.plugins.telegram import TelegramNotificationPlugin

BROWSER = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36'
# What the app's own requests carry on Android, on iPhone, and in versions from 2021 to 2024.
APPS = ('okhttp/4.9.2', 'Obico/2.46', 'Obico/339 CFNetwork/3896.200.61 Darwin/27.2.0', 'TSDApp-android/2.5.250.309')
PRINTER_ACTIONS = ('cancel_print', 'pause_print', 'resume_print', 'mute_current_print', 'acknowledge_alert')


# Pages name their static files without the list that collectstatic makes.
@override_settings(SITE_ID=1, STORAGES={
    **settings.STORAGES, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class CrossSiteTestCase(TestCase):

    def setUp(self):
        self.user, self.client = make_user('owner@example.invalid')
        self.printer = Printer.objects.create(user=self.user, name='p')
        self.print = Print.objects.create(
            user=self.user, printer=self.printer, filename='a.gcode', started_at=timezone.now(), ext_id=1)
        self.printer.current_print = self.print
        self.printer.save()
        patcher = patch('app.models.Printer.send_octoprint_command')
        self.command = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch('app.models.Printer.send_should_watch_status')
        patcher.start()
        self.addCleanup(patcher.stop)

    def commands(self):
        sent = [call.args[0] for call in self.command.call_args_list]
        self.command.reset_mock()
        return sent


class ApiTestCase(CrossSiteTestCase):

    def url(self, action):
        return f'/api/v1/printers/{self.printer.id}/{action}/'

    def test_a_browser_cannot_act_with_get(self):
        for action in PRINTER_ACTIONS:
            for method in (self.client.get, self.client.head):
                with self.subTest(action=action, method=method.__name__):
                    self.assertEqual(method(self.url(action), HTTP_USER_AGENT=BROWSER).status_code, 403)
        self.assertEqual(self.commands(), [])
        self.print.refresh_from_db()
        self.assertIsNone(self.print.alert_acknowledged_at)
        self.assertIsNone(self.print.alert_muted_at)

    def test_the_app_can_act_with_get(self):
        for user_agent in APPS:
            for action in PRINTER_ACTIONS:
                with self.subTest(action=action, user_agent=user_agent):
                    self.assertEqual(self.client.get(self.url(action), HTTP_USER_AGENT=user_agent).status_code, 200)
            self.assertEqual(self.commands(), ['cancel', 'pause', 'resume'])

    def test_a_browser_still_reads_with_get(self):
        for url in ('/api/v1/printers/', '/api/v1/users/me/'):
            response = self.client.get(url, HTTP_USER_AGENT=BROWSER, HTTP_SEC_FETCH_SITE='cross-site')
            self.assertEqual(response.status_code, 200)

    def post(self, **headers):
        status = self.client.post(self.url('cancel_print'), HTTP_USER_AGENT=BROWSER, **headers).status_code
        return status, self.commands()

    def test_post_from_our_own_pages(self):
        done = (200, ['cancel'])
        self.assertEqual(self.post(HTTP_SEC_FETCH_SITE='same-origin', HTTP_ORIGIN='http://testserver'), done)
        # Plain http, where browsers leave out Sec-Fetch-Site
        self.assertEqual(self.post(HTTP_ORIGIN='http://testserver'), done)
        # A proxy that changes the host name: the browser still says the page is ours
        self.assertEqual(self.post(HTTP_SEC_FETCH_SITE='same-origin', HTTP_ORIGIN='https://obico.example'), done)
        with override_settings(CSRF_TRUSTED_ORIGINS=['http://obico.example']):
            self.assertEqual(self.post(HTTP_ORIGIN='http://obico.example'), done)

    def test_post_from_another_site(self):
        refused = (403, [])
        self.assertEqual(self.post(HTTP_SEC_FETCH_SITE='cross-site', HTTP_ORIGIN='https://attacker.example'), refused)
        # A printer's own pages, in a tunnel on a subdomain of this server
        self.assertEqual(self.post(HTTP_SEC_FETCH_SITE='same-site', HTTP_ORIGIN='http://abc.tunnels.testserver'), refused)
        self.assertEqual(self.post(HTTP_ORIGIN='http://abc.tunnels.testserver'), refused)
        self.assertEqual(self.post(HTTP_ORIGIN='null'), refused)
        self.assertEqual(self.post(HTTP_SEC_FETCH_SITE='cross-site'), refused)

    def test_post_from_the_app(self):
        for user_agent in APPS:
            self.assertEqual(self.client.post(self.url('cancel_print'), HTTP_USER_AGENT=user_agent).status_code, 200)
            self.assertEqual(self.commands(), ['cancel'])


class LinkTestCase(CrossSiteTestCase):

    def test_an_unsigned_link_asks_first(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        for action in ('cancel', 'resume'):
            with self.subTest(action=action):
                url = f'/prints/{self.print.id}/{action}/'
                page = client.get(url, HTTP_USER_AGENT=BROWSER)
                self.assertContains(page, f'{action.capitalize()} the print "a.gcode" on p?')
                self.assertEqual(self.commands(), [])

                self.assertEqual(client.post(url, HTTP_USER_AGENT=BROWSER).status_code, 403)
                self.assertEqual(self.commands(), [])

                token = re.search(r'name="csrfmiddlewaretoken" value="(\w+)"', page.content.decode()).group(1)
                client.post(url, {'csrfmiddlewaretoken': token}, HTTP_USER_AGENT=BROWSER)
                self.assertEqual(self.commands(), [action])

    def test_a_signature_is_good_for_one_link_only(self):
        signed = new_signed_url(f'http://testserver/prints/{self.print.id}/resume/')
        self.client.get(signed.replace('/resume/', '/cancel/'), HTTP_USER_AGENT=BROWSER)
        self.assertEqual(self.commands(), [])

    def test_the_app_needs_no_confirmation(self):
        for user_agent in APPS:
            self.client.get(f'/prints/{self.print.id}/cancel/', HTTP_USER_AGENT=user_agent)
            self.assertEqual(self.commands(), ['cancel'])

    def follow(self, links):
        for link in links:
            self.client.get(link, HTTP_USER_AGENT=BROWSER, HTTP_SEC_FETCH_SITE='cross-site')
        return self.commands()

    def failure_alert(self, config):
        return FailureAlertContext(
            config=config,
            user=handler.get_user_context(self.user),
            printer=handler.get_printer_context(self.printer),
            print=handler.get_print_context(self.print),
            is_warning=False,
            print_paused=True,
            extra_context={},
            img_url='',
        )

    @override_settings(EMAIL_HOST='smtp.example.invalid')
    def test_the_links_in_an_alert_email_work_in_one_click(self):
        EmailAddress.objects.create(user=self.user, email=self.user.email, verified=True, primary=True)
        EmailNotificationPlugin().send_failure_alert(self.failure_alert({}))
        body = mail.outbox[0].body
        links = [html.unescape(link) for link in re.findall(r'href="([^"]*/prints/[^"]*)"', body)]
        self.assertEqual(self.follow(links), ['cancel', 'resume', 'resume'])
        self.assertEqual(parse_qs(urlsplit(links[2]).query)['mute_alert'], ['true'])

    def test_the_buttons_in_a_telegram_alert_work_in_one_click(self):
        markup = TelegramNotificationPlugin().inline_buttons(
            self.failure_alert({'chat_id': '1'}), ['cancel', 'resume', 'do_not_ask'])
        links = [button.url for row in markup.keyboard for button in row]
        self.assertEqual(self.follow(links), ['cancel', 'resume', 'resume'])
        self.assertEqual(parse_qs(urlsplit(links[2]).query)['mute_alert'], ['true'])

    def test_the_old_delete_page(self):
        url = f'/printers/{self.printer.id}/delete/'
        self.client.get(url, HTTP_USER_AGENT=BROWSER)
        self.assertTrue(Printer.objects.filter(id=self.printer.id).exists())
        self.client.get(url, HTTP_USER_AGENT=APPS[0])
        self.assertFalse(Printer.objects.filter(id=self.printer.id).exists())


@patch.dict('os.environ', {'SLACK_CLIENT_ID': '111.222', 'SLACK_CLIENT_SECRET': 'secret'})
@patch('app.views.web_views.requests.post')
class SlackTestCase(CrossSiteTestCase):

    def start(self, client):
        response = client.get('/slack_oauth_start/')
        address = urlsplit(response['Location'])
        self.assertEqual((address.netloc, address.path), ('slack.com', '/oauth/v2/authorize'))
        return {name: values[0] for name, values in parse_qs(address.query).items()}

    def come_back(self, **params):
        return self.client.get('/slack_oauth_callback/', {'code': 'c', **params}, follow=False)

    def connected(self):
        return NotificationSetting.objects.filter(user=self.user, name='slack').exists()

    def test_connects_the_person_who_started(self, post):
        post.return_value.json.return_value = {'access_token': 'xoxb-1'}
        asked = self.start(self.client)
        self.assertEqual(asked['client_id'], '111.222')
        self.come_back(state=asked['state'])
        self.assertEqual(NotificationSetting.objects.get(user=self.user, name='slack').config, {'access_token': 'xoxb-1'})
        # Slack refuses the code unless both requests name the same return address.
        self.assertEqual(post.call_args.kwargs['data']['redirect_uri'], asked['redirect_uri'])

    def test_refuses_a_link_someone_else_prepared(self, post):
        _, attacker = make_user('attacker@example.invalid')
        for params in ({}, {'state': ''}, {'state': 'made-up'}, {'state': self.start(attacker)['state']}):
            with self.subTest(params=params):
                self.assertRedirects(
                    self.come_back(**params), '/user_preferences/notification_slack/', fetch_redirect_response=False)
                self.assertFalse(self.connected())
        post.assert_not_called()

    def test_refuses_an_old_start(self, post):
        state = self.start(self.client)['state']
        with patch('app.views.web_views.SLACK_STATE_MAX_AGE', -1):
            self.come_back(state=state)
        self.assertFalse(self.connected())
        post.assert_not_called()
