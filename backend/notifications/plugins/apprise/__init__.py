from typing import Dict, Optional
import contextlib
import logging

import apprise  # type: ignore
from rest_framework.serializers import ValidationError

from lib import syndicate
from lib.public_address import is_public_host, only_public_connections

from notifications.plugin import (
    BaseNotificationPlugin,
    FailureAlertContext,
    PrinterNotificationContext,
    TestMessageContext,
    UserContext,
)

LOGGER = logging.getLogger(__name__)


class AppriseException(Exception):
    pass


class AppriseNotificationPlugin(BaseNotificationPlugin):
    """Send notifications through Apprise (https://github.com/caronc/apprise).

    Apprise turns a single URL into a notification to one of ~100 services
    (ntfy, Matrix, Gotify, Home Assistant, and many more). The user configures
    one Apprise URL and Obico forwards every enabled event to it, so we don't
    have to add code for each service one by one.
    """

    PRIVATE_ADDRESS_REFUSED = ('apprise_url must not point to a private or reserved address. '
                               'Only the server\'s admin (superuser) account can use one.')
    FILE_REFUSED = ('apprise_url must not name a file or address for the server to load, such as template= or keyfile=. '
                    'Only the server\'s admin (superuser) account can use one.')

    def validate_config(self, data: Dict) -> Dict:
        return self._validated_config(data, allow_private=False)

    def validate_config_for_user(self, data: Dict, user: UserContext) -> Dict:
        return self._validated_config(data, allow_private=user.is_superuser)

    def _validated_config(self, data: Dict, allow_private: bool) -> Dict:
        if 'apprise_url' not in data:
            raise ValidationError('apprise_url is missing from config')

        apprise_url = data['apprise_url'].strip()

        # Apprise.add() returns False when it can't parse the URL into a known
        # service. Reject it here so the user gets immediate feedback instead of
        # a silent no-op when a notification is later sent. Some services load a
        # file or address named in the URL as soon as they are added.
        with contextlib.nullcontext([]) if allow_private else only_public_connections() as refused:
            valid = not apprise_url or apprise.Apprise().add(apprise_url)
        if refused:
            raise ValidationError(self.PRIVATE_ADDRESS_REFUSED)
        if not valid:
            raise ValidationError('apprise_url is not a valid Apprise URL')
        # The server's admin may use a service on their own network, such as ntfy
        # or Gotify on a self-hosted server. Nobody else may.
        if apprise_url and not allow_private:
            self._refuse_unsafe(apprise_url)

        return {'apprise_url': apprise_url}

    def _refuse_unsafe(self, apprise_url: str) -> None:
        with only_public_connections():
            if self.loads_a_file(apprise_url):
                raise ValidationError(self.FILE_REFUSED)
            if self.points_inward(apprise_url):
                raise ValidationError(self.PRIVATE_ADDRESS_REFUSED)

    def loads_a_file(self, apprise_url: str) -> bool:
        # Some services take the path or address of a file that the server itself
        # opens: ?template= (Slack, Discord, Telegram, Workflows), ?keyfile= (FCM)
        # and ?pgppub= (email). Apprise holds each one as an AppriseAttachment, on
        # the service or on a helper object of the service. Vapid holds the paths
        # of its ?keyfile= and ?subfile= as they are.
        service = apprise.Apprise.instantiate(apprise_url)
        if not service:
            return False
        if getattr(service, 'keyfile', None) or getattr(service, 'subfile', None):
            return True
        held = list(vars(service).values())
        for helper in list(held):
            if type(helper).__module__.startswith('apprise.') and hasattr(helper, '__dict__'):
                held.extend(vars(helper).values())
        return any(isinstance(value, apprise.AppriseAttachment) and len(value) for value in held)

    def points_inward(self, apprise_url: str) -> bool:
        # For services Apprise reaches at a host the user names (json://, ntfy://,
        # gotify://, ...), that host must be on the public internet. Their URL
        # templates name a {host}. Services at a fixed address (tgram://, discord://,
        # ...) carry an id or token where the host would be, and are never sent there:
        # a Telegram bot id such as 4012345678 also reads as the address 239.39.137.78.
        service = apprise.Apprise.instantiate(apprise_url)
        if not service:
            return False

        hosts = []
        if any('{host}' in template for template in getattr(service, 'templates', ())):
            host = getattr(service, 'host', None)
            if host:
                hosts.append(host)
        # Email services (mailto://, mailtos://) open an SMTP session to a server
        # that can be named separately with ?smtp=, which is not the service host.
        # mailto://user:pass@example.com?smtp=127.0.0.1 passes a {host} check on
        # example.com while the SMTP session goes to 127.0.0.1, so check it too.
        smtp_host = getattr(service, 'smtp_host', None)
        if smtp_host:
            hosts.append(smtp_host)

        return any(is_public_host(host) is False for host in hosts)

    def get_apprise_url_from_config(self, config: Dict) -> str:
        if config and 'apprise_url' in config:
            return config['apprise_url']
        return ''

    def i(self, s: str) -> str:
        return f"<i>{s}</i>"

    def b(self, s: str) -> str:
        return f"<b>{s}</b>"

    def u(self, s: str) -> str:
        return f"<u>{s}</u>"

    def send_notification(
        self,
        apprise_url: str,
        title: str,
        body: str,
        img_url: Optional[str] = None,
        allow_private: bool = False,
    ) -> None:
        # Checked again here, for channels saved before the check existed and
        # host names that now resolve somewhere else.
        if not allow_private:
            self._refuse_unsafe(apprise_url)

        # Apprise fetches the image from this URL and forwards it as an
        # attachment to services that support attachments; others ignore it. The
        # URL is this server's own, which may be private on a self-hosted server,
        # so the image is fetched before connections are limited below.
        image = None
        if img_url:
            image = apprise.AppriseAttachment(img_url)
            for attachment in image:
                attachment.exists()

        # The checks above see only the host named in the URL. This one sees every
        # address Apprise connects to, such as one that host redirects to.
        with contextlib.nullcontext([]) if allow_private else only_public_connections() as refused:
            apobj = apprise.Apprise()
            if not apobj.add(apprise_url):
                LOGGER.warning('Ignoring notification: Apprise could not parse the configured URL')
                return
            # The title/body helpers on the base plugin emit <b>/<i>/<u> tags, so
            # tell Apprise to treat the body as HTML.
            apobj.notify(
                title=title,
                body=body,
                body_format=apprise.NotifyFormat.HTML,
                attach=image,
            )
        if refused:
            raise AppriseException(self.PRIVATE_ADDRESS_REFUSED)

    def send_failure_alert(self, context: FailureAlertContext) -> None:
        apprise_url = self.get_apprise_url_from_config(context.config)
        if not apprise_url:
            return

        link = syndicate.build_full_url_for_syndicate('/', context.user.syndicate_name)
        title = self.get_failure_alert_title(context=context, link=link)
        body = self.get_failure_alert_text(context=context, link=link)
        if not title or not body:
            return

        self.send_notification(
            apprise_url=apprise_url,
            title=title,
            body=body,
            img_url=context.img_url,
            allow_private=context.user.is_superuser,
        )

    def send_printer_notification(self, context: PrinterNotificationContext) -> None:
        apprise_url = self.get_apprise_url_from_config(context.config)
        if not apprise_url:
            return

        title = self.get_printer_notification_title(context=context)
        body = self.get_printer_notification_text(context=context)
        if not title or not body:
            return

        self.send_notification(
            apprise_url=apprise_url,
            title=title,
            body=body,
            img_url=context.img_url,
            allow_private=context.user.is_superuser,
        )

    def send_test_message(self, context: TestMessageContext) -> None:
        apprise_url = self.get_apprise_url_from_config(context.config)
        if not apprise_url:
            return

        self.send_notification(
            apprise_url=apprise_url,
            title='Test Notification',
            body='It works!',
            allow_private=context.user.is_superuser,
        )


def __load_plugin__():
    return AppriseNotificationPlugin()
