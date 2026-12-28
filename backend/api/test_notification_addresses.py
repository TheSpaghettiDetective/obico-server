"""A notification channel must never make the server send requests to internal addresses,
whichever way its settings are saved."""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import requests
from django.test import Client, TestCase, override_settings

from app.models import NotificationSetting, User
from notifications.handlers import handler
from .tests import setup_syndicate


# What the made-up host names in these tests resolve to.
DNS = {
    'hooks.example': '93.184.216.34',
    'internal.example': '10.1.2.3',
    'localhost': '127.0.0.1',
}


REAL_GETADDRINFO = socket.getaddrinfo


def fake_getaddrinfo(host, port=None, *args, **kwargs):
    if host in ('redis', 'db'):  # the test's own services, where they run under those names
        return REAL_GETADDRINFO(host, port, *args, **kwargs)
    try:
        # Like the real resolver, read every form of an IPv4 address, including a bare number
        # ('2130706433' is 127.0.0.1) and short forms ('127.1').
        addr = socket.inet_ntoa(socket.inet_aton(host))
    except OSError:
        if host not in DNS:
            raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
        addr = DNS[host]
    # The port asked for: the test's Redis can be at localhost, and has to be reachable there.
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (addr, int(port or 0)))]


def fake_gethostbyname(host):
    return fake_getaddrinfo(host)[0][4][0]


@override_settings(SITE_ID=1)
@patch('socket.gethostbyname', side_effect=fake_gethostbyname)
@patch('socket.getaddrinfo', side_effect=fake_getaddrinfo)
class NotificationAddressTestCase(TestCase):

    def setUp(self):
        self.user = User.objects.create(email='ssrf@example.invalid', syndicate=setup_syndicate())
        self.client = Client()
        self.client.force_login(self.user)
        # The limit on test messages is not what these tests are about.
        unlimited = patch('api.viewsets.NotificationTestMessageThrottle.allow_request', return_value=True)
        unlimited.start()
        self.addCleanup(unlimited.stop)

    def create(self, name, config):
        return self.client.post('/api/v1/notification_settings/', json.dumps({'name': name, 'config': config}),
                                content_type='application/json')

    def patch_setting(self, setting_id, body):
        return self.client.patch(f'/api/v1/notification_settings/{setting_id}/', json.dumps(body),
                                 content_type='application/json')

    def send_test(self, setting_id):
        return self.client.post(f'/api/v1/notification_settings/{setting_id}/send_test_message/')

    # Changing a channel's type runs the new type's check on the stored settings.

    def test_a_channel_cannot_become_a_webhook_to_an_internal_address(self, *_):
        twilio = self.create('twilio', {'phone_country_code': '', 'phone_number': '',
                                        'custom_webhook_URL': 'http://127.0.0.1:9/hook'}).json()
        response = self.patch_setting(twilio['id'], {'name': 'webhook'})
        self.assertEqual(NotificationSetting.objects.get(id=twilio['id']).name, 'twilio')
        self.assertEqual(response.status_code, 400)

    def test_the_email_channel_cannot_become_a_webhook_to_an_internal_address(self, *_):
        email = NotificationSetting.objects.get(user=self.user, name='email')  # every account has one
        self.patch_setting(email.id, {'config': {'custom_webhook_URL': 'http://127.0.0.1:9/hook'}})
        response = self.patch_setting(email.id, {'name': 'webhook'})
        self.assertEqual(NotificationSetting.objects.get(id=email.id).name, 'email')
        self.assertEqual(response.status_code, 400)

    def test_a_channel_cannot_become_discord_with_any_address(self, *_):
        twilio = self.create('twilio', {'phone_country_code': '', 'phone_number': '',
                                        'webhook_url': 'http://127.0.0.1:9/hook'}).json()
        response = self.patch_setting(twilio['id'], {'name': 'discord'})
        self.assertEqual(NotificationSetting.objects.get(id=twilio['id']).name, 'twilio')
        self.assertEqual(response.status_code, 400)

    def test_each_type_keeps_only_its_own_settings(self, *_):
        email = NotificationSetting.objects.get(user=self.user, name='email')
        twilio = self.create('twilio', {'phone_country_code': '', 'phone_number': '', 'custom_webhook_URL': 'x'})
        self.assertEqual(twilio.status_code, 201)
        self.assertEqual(self.patch_setting(email.id, {'config': {'custom_webhook_URL': 'x', 'webhook_url': 'y'}}).status_code, 200)
        for name, setting_id in (('twilio', twilio.json()['id']), ('email', email.id)):
            stored = NotificationSetting.objects.get(id=setting_id).config
            self.assertNotIn('custom_webhook_URL', stored, name)
            self.assertNotIn('webhook_url', stored, name)

    # The webhook check refuses every address that is not on the public internet.

    def test_webhook_refuses_internal_addresses(self, *_):
        for url in ('http://127.0.0.1:9/hook', 'http://169.254.169.254/', 'http://10.0.0.1/',
                    'http://100.64.0.1/', 'http://internal.example/', 'http://[::1]/', 'http://0.0.0.0/'):
            self.assertEqual(self.create('webhook', {'custom_webhook_URL': url}).status_code, 400, url)
        self.assertFalse(NotificationSetting.objects.filter(name='webhook').exists())

    def test_webhook_accepts_a_public_address(self, *_):
        self.assertEqual(self.create('webhook', {'custom_webhook_URL': 'https://hooks.example/x'}).status_code, 201)

    @patch('notifications.plugins.webhook.requests.post')
    def test_webhook_does_not_follow_redirects(self, post, *_):
        post.return_value.is_redirect = False
        setting = self.create('webhook', {'custom_webhook_URL': 'https://hooks.example/x'}).json()
        self.send_test(setting['id'])
        self.assertEqual(post.call_count, 1)
        self.assertIs(post.call_args.kwargs.get('allow_redirects'), False)

    @patch('notifications.plugins.webhook.requests.post')
    def test_webhook_checks_the_address_again_when_sending(self, post, *_):
        # Saved before the check existed, or the name now resolves somewhere else.
        setting = NotificationSetting.objects.create(user=self.user, name='webhook',
                                                     config_json=json.dumps({'custom_webhook_URL': 'http://internal.example/'}))
        response = self.send_test(setting.id)
        post.assert_not_called()
        self.assertNotEqual(response.json().get('status'), 'sent')

    # Apprise addresses get the same internal-address check.

    def test_apprise_refuses_internal_addresses(self, *_):
        for url in ('json://127.0.0.1:9/hook', 'json://10.1.2.3/', 'json://internal.example/',
                    'ntfy://100.64.0.1/topic', 'xml://localhost/'):
            self.assertEqual(self.create('apprise', {'apprise_url': url}).status_code, 400, url)
        self.assertFalse(NotificationSetting.objects.filter(name='apprise').exists())

    def test_apprise_accepts_public_and_service_addresses(self, *_):
        for url in ('json://hooks.example/x', 'tgram://123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawX/12345'):
            response = self.create('apprise', {'apprise_url': url})
            self.assertEqual(response.status_code, 201, (url, response.content))
            NotificationSetting.objects.filter(name='apprise').delete()

    # Telegram's bot id and Discord's webhook id stand where a host would be, and can be a number
    # that also reads as an address: 4012345678 is 239.39.137.78, 170000000 is 10.33.254.128.
    # Apprise sends these to Telegram and Discord, never to that address.
    def test_apprise_accepts_service_ids_that_read_as_internal_addresses(self, *_):
        for url in ('tgram://4012345678:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawX/12345',
                    'tgram://170000000:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawX/12345',
                    'discord://4174216298/JHMHI8qBe7bk2ZwO5U711o3dV_js'):
            response = self.create('apprise', {'apprise_url': url})
            self.assertEqual(response.status_code, 201, (url, response.content))
            NotificationSetting.objects.filter(name='apprise').delete()

    def test_internal_addresses_written_as_numbers_are_refused(self, *_):
        for url in ('json://2130706433/hook', 'json://167772161/', 'json://127.1/', 'ntfy://2130706433/topic'):
            self.assertEqual(self.create('apprise', {'apprise_url': url}).status_code, 400, url)
        for url in ('http://2130706433/hook', 'http://127.1/', 'http://0x7f000001/'):
            self.assertEqual(self.create('webhook', {'custom_webhook_URL': url}).status_code, 400, url)
        self.assertFalse(NotificationSetting.objects.filter(name__in=('apprise', 'webhook')).exists())

    @patch('apprise.Apprise.notify')
    def test_apprise_checks_the_address_again_when_sending(self, notify, *_):
        setting = NotificationSetting.objects.create(user=self.user, name='apprise',
                                                     config_json=json.dumps({'apprise_url': 'json://internal.example/'}))
        response = self.send_test(setting.id)
        notify.assert_not_called()
        self.assertNotEqual(response.json().get('status'), 'sent')

    # The host in the URL is not the only address Apprise connects to.

    def internal_server(self):
        """A real server on this machine. Returns its port and the list of requests it got."""
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                received.append((self.command, self.path))
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')
            do_POST = do_GET

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port, received

    def hooks_example_answers(self, status, location=None):
        """hooks.example answers without a connection. Every other address is really connected to."""
        real_send = requests.adapters.HTTPAdapter.send

        def send(adapter, request, **kwargs):
            if '//hooks.example' not in request.url:
                return real_send(adapter, request, **kwargs)
            response = requests.Response()
            response.status_code = status
            response.url = request.url
            response.request = request
            response._content = b''
            if location:
                response.headers['Location'] = location
            return response
        return patch.object(requests.adapters.HTTPAdapter, 'send', send)

    def test_apprise_does_not_follow_a_redirect_to_an_internal_address(self, *_):
        port, received = self.internal_server()
        for status in (302, 307):
            for url in ('json://hooks.example/x', 'json://hooks.example/x?redirect=yes'):
                setting = self.create('apprise', {'apprise_url': url}).json()
                with self.hooks_example_answers(status, f'http://127.0.0.1:{port}/internal'):
                    response = self.send_test(setting['id'])
                self.assertEqual(response.json().get('status'), 'error', (status, url))
                self.assertIn('private or reserved address', response.json()['detail'])
                NotificationSetting.objects.filter(name='apprise').delete()
        self.assertEqual(received, [])

    def test_apprise_does_not_connect_when_the_name_changes_to_an_internal_address(self, *_):
        port, received = self.internal_server()
        setting = self.create('apprise', {'apprise_url': f'json://hooks.example:{port}/x'}).json()
        # The checks saw a public address, and the name is internal by the time Apprise looks it up.
        plugin = handler.notification_plugin_by_name('apprise').instance
        with patch.dict(DNS, {'hooks.example': '127.0.0.1'}), patch.object(plugin, 'points_inward', return_value=False):
            response = self.send_test(setting['id'])
        self.assertEqual(response.json().get('status'), 'error')
        self.assertEqual(received, [])

    def test_apprise_still_sends_to_a_public_address(self, *_):
        setting = self.create('apprise', {'apprise_url': 'json://hooks.example/x'}).json()
        with self.hooks_example_answers(200):
            self.assertEqual(self.send_test(setting['id']).json().get('status'), 'sent')

    def test_apprise_refuses_a_file_for_the_server_to_load(self, *_):
        port, received = self.internal_server()
        services = (
            f'workflows://hooks.example/{"a" * 32}/{"b" * 43}/?template=',
            f'tgram://123456789:{"A" * 35}/12345/?template=',
            f'discord://{"1" * 18}/{"a" * 64}/?template=',
            f'slack://T1JJ3T3L2/A1BRTD4JD/{"T" * 24}/?template=',
            'fcm://project/device/?keyfile=',
            'mailto://user:pass@hooks.example?pgppub=',
            'vapid://user@example.com/user@example.com?subfile=',
        )
        for service in services:
            for target in ('/etc/hostname', f'http://127.0.0.1:{port}/internal'):
                self.assertEqual(self.create('apprise', {'apprise_url': service + target}).status_code, 400,
                                 service + target)
                # Saved before the check existed.
                setting = NotificationSetting.objects.create(
                    user=self.user, name='apprise', config_json=json.dumps({'apprise_url': service + target}))
                self.assertEqual(self.send_test(setting.id).json().get('status'), 'error', service + target)
                setting.delete()
        self.assertEqual(received, [])

    def test_the_admin_can_follow_a_redirect_to_a_private_address(self, *_):
        port, received = self.internal_server()
        self.make_admin()
        setting = self.create('apprise', {'apprise_url': 'json://hooks.example/x'}).json()
        with self.hooks_example_answers(307, f'http://127.0.0.1:{port}/internal'):
            self.assertEqual(self.send_test(setting['id']).json().get('status'), 'sent')
        self.assertEqual(received, [('POST', '/internal')])

    # The server's admin (a superuser) may use addresses on the server's own network, such as
    # Home Assistant or ntfy on a self-hosted server. Everyone else is refused, as above.

    def make_admin(self):
        self.user.is_superuser = True
        self.user.save()

    def test_the_refusal_says_only_the_admin_can_use_a_private_address(self, *_):
        for name, key, url in (('webhook', 'custom_webhook_URL', 'http://192.168.1.100:8123/hook'),
                               ('apprise', 'apprise_url', 'json://192.168.1.100:8123/hook')):
            response = self.create(name, {key: url})
            self.assertEqual(response.status_code, 400, name)
            self.assertIn("Only the server's admin (superuser) account can use one.", json.dumps(response.json()), name)

    @patch('notifications.plugins.webhook.requests.post')
    def test_the_admin_can_send_a_webhook_to_a_private_address(self, post, *_):
        post.return_value.is_redirect = False
        self.make_admin()
        for url in ('http://192.168.1.100:8123/hook', 'http://127.0.0.1:1880/', 'http://internal.example/'):
            response = self.create('webhook', {'custom_webhook_URL': url})
            self.assertEqual(response.status_code, 201, (url, response.content))
            self.assertEqual(self.send_test(response.json()['id']).json().get('status'), 'sent', url)
            self.assertEqual(post.call_args.args[0], url)
            NotificationSetting.objects.filter(name='webhook').delete()
        self.assertEqual(post.call_count, 3)

    @patch('apprise.Apprise.notify')
    def test_the_admin_can_send_through_apprise_to_a_private_address(self, notify, *_):
        self.make_admin()
        for url in ('json://192.168.1.100:8123/hook', 'ntfy://internal.example/topic'):
            response = self.create('apprise', {'apprise_url': url})
            self.assertEqual(response.status_code, 201, (url, response.content))
            self.assertEqual(self.send_test(response.json()['id']).json().get('status'), 'sent', url)
            NotificationSetting.objects.filter(name='apprise').delete()
        self.assertEqual(notify.call_count, 2)

    @patch('notifications.plugins.webhook.requests.post')
    def test_a_private_address_stops_working_when_its_owner_is_no_longer_admin(self, post, *_):
        post.return_value.is_redirect = False
        self.make_admin()
        setting = self.create('webhook', {'custom_webhook_URL': 'http://192.168.1.100:8123/hook'}).json()
        self.user.is_superuser = False
        self.user.save()
        response = self.send_test(setting['id'])
        post.assert_not_called()
        self.assertNotEqual(response.json().get('status'), 'sent')

    def test_admin_status_does_not_lift_the_other_address_checks(self, *_):
        self.make_admin()
        for url in ('ftp://192.168.1.100/hook', 'http://no-such-host.example/', 'http://127.0.0.1:9999\\@1.1.1.1/'):
            self.assertEqual(self.create('webhook', {'custom_webhook_URL': url}).status_code, 400, url)

    # Requests that used to crash the endpoint with HTTP 500.

    def test_a_patch_without_a_type_does_not_crash(self, *_):
        setting = self.create('webhook', {'custom_webhook_URL': 'https://hooks.example/x'}).json()
        self.assertEqual(self.patch_setting(setting['id'], {'enabled': False}).status_code, 200)
        self.assertEqual(self.patch_setting(setting['id'], {'config': {'custom_webhook_URL': 'http://10.0.0.1/'}}).status_code, 400)
        self.assertEqual(NotificationSetting.objects.get(id=setting['id']).config['custom_webhook_URL'], 'https://hooks.example/x')

    def test_an_unknown_type_is_refused(self, *_):
        self.assertEqual(self.create('no-such-plugin', {}).status_code, 400)

    def test_an_address_that_is_not_text_is_refused(self, *_):
        for name, key in (('webhook', 'custom_webhook_URL'), ('apprise', 'apprise_url'), ('discord', 'webhook_url')):
            self.assertEqual(self.create(name, {key: ['http://10.0.0.1/']}).status_code, 400, name)
