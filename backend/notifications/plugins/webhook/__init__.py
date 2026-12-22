from typing import Dict, Optional, Any
import logging
import requests  # type: ignore
import io
import os
import json
from enum import IntEnum
import requests
from rest_framework.serializers import ValidationError
from datetime import datetime

from lib.public_address import is_public_host
from notifications.plugin import (
    BaseNotificationPlugin,
    FailureAlertContext,
    PrinterNotificationContext,
    TestMessageContext,
    UserContext,
)

LOGGER = logging.getLogger(__name__)


class WebhookException(Exception):
    pass

class WebhookNotificationPlugin(BaseNotificationPlugin):

    def validate_config(self, data: Dict) -> Dict:
        return self._validated_config(data, allow_private=False)

    def validate_config_for_user(self, data: Dict, user: UserContext) -> Dict:
        return self._validated_config(data, allow_private=user.is_superuser)

    def _validated_config(self, data: Dict, allow_private: bool) -> Dict:
        if 'custom_webhook_URL' in data:
            custom_webhook_URL = data['custom_webhook_URL'].strip()
            self._assert_safe_url(custom_webhook_URL, allow_private=allow_private)
            return {'custom_webhook_URL': custom_webhook_URL}
        raise ValidationError('custom_webhook_URL is missing from config')

    def _assert_safe_url(self, url: str, error=ValidationError, allow_private: bool = False) -> None:
        from urllib.parse import urlparse
        from urllib3.util import parse_url as urllib3_parse_url
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https'):
            raise error('Webhook URL must use http or https')

        # A backslash or embedded credentials let the host the check reads differ
        # from the host requests/urllib3 actually dials: urlparse treats
        # http://127.0.0.1:9999\@1.1.1.1/ as host 1.1.1.1, while the HTTP client
        # connects to 127.0.0.1. Refuse those, and validate the host the client
        # will truly use (parsed by the same library that sends the request).
        if '\\' in url or parsed.username is not None or parsed.password is not None:
            raise error('Webhook URL must not contain a backslash or embedded credentials')
        try:
            connect_host = urllib3_parse_url(url).host
        except Exception:
            connect_host = None
        if not connect_host:
            raise error('Webhook URL must have a valid hostname')
        public = is_public_host(connect_host)
        if public is None:
            raise error('Webhook URL hostname could not be resolved')
        # The server's admin may point a webhook at their own network, such as Home
        # Assistant on a self-hosted server. Nobody else may.
        if not public and not allow_private:
            raise error('Webhook URL must not point to a private or reserved address. '
                        'Only the server\'s admin (superuser) account can use one.')

    def get_webhook_URL_from_config(self, config: Dict) -> str:
        if config and 'custom_webhook_URL' in config:
            return config['custom_webhook_URL']
        return ''

    def i(self, s: str) -> str:
        return f"<i>{s}</i>"

    def b(self, s: str):
        return f"<b>{s}</b>"

    def u(self, s: str):
        return f"<u>{s}</u>"

    def execute_webhook(
        self,
        url: str,
        eventData: Dict,
        timeout: float = 5.0,
        allow_private: bool = False,
    ) -> None:

        # Checked again here: the channel may have been saved before the check
        # existed, or its host name may now resolve somewhere else. Redirects are
        # not followed, because the address they lead to was never checked.
        self._assert_safe_url(url, error=WebhookException, allow_private=allow_private)
        headers = {'content-type': 'application/json'}
        response = requests.post(url, json=eventData, headers=headers, timeout=timeout, allow_redirects=False)
        if response.is_redirect:
            raise WebhookException(
                f'Webhook URL answered with a redirect ({response.status_code}) and Obico does not follow redirects. '
                'Use the address it redirects to.')
        response.raise_for_status()

    def send_failure_alert(self, context: FailureAlertContext) -> None:

        webhook_URL = self.get_webhook_URL_from_config(context.config)
        if not webhook_URL:
            return

        printer: Dict[str, Any] = {
            "id": context.printer.id,
            "name": context.printer.name,
        }

        printStart = ""
        if context.print.started_at is not None:  printStart = context.print.started_at.timestamp()
        printEnd = ""
        if context.print.ended_at is not None: printEnd = context.print.ended_at.timestamp()

        printJob: Dict[str, Any] = {
            "id": context.print.id,
            "filename": context.print.filename,
            "started_at": printStart,
            "ended_at": printEnd,
        }

        event: Dict[str, Any] = {
            "type": "PrintFailure",
            "is_warning": context.is_warning,
            "print_paused": context.print_paused,
        }

        data: Dict[str, Any] = {
            "event": event,
            "printer": printer,
            "print": printJob,
            "img_url": context.img_url,
        }

        try:
            self.execute_webhook(
                url=webhook_URL,
                eventData=data,
                allow_private=context.user.is_superuser,
            )
        except:
            pass # Ignore errors on webhook failures

    def send_printer_notification(self, context: PrinterNotificationContext) -> None:

        webhook_URL = self.get_webhook_URL_from_config(context.config)
        if not webhook_URL:
            return

        event: Dict[str, Any] = {
            "type": context.notification_type,
        }

        printer: Dict[str, Any] = {
            "id": context.printer.id,
            "name": context.printer.name,
        }

        data: Dict[str, Any] = {
            "event": event,
            "printer": printer,
        }

        if context.print is not None:
            printStart = ""
            if context.print.started_at is not None:  printStart = context.print.started_at.timestamp()
            printEnd = ""
            if context.print.ended_at is not None: printEnd = context.print.ended_at.timestamp()

            printJob: Dict[str, Any] = {
                "id": context.print.id,
                "filename": context.print.filename,
                "started_at": printStart,
                "ended_at": printEnd,
            }

            data["print"] = printJob
            data["img_url"] = context.img_url

        try:
            self.execute_webhook(
                url=webhook_URL,
                eventData=data,
                allow_private=context.user.is_superuser,
            )
        except:
            pass # Ignore errors on webhook failures

    def send_test_message(self, context: TestMessageContext) -> None:
        webhook_URL = self.get_webhook_URL_from_config(context.config)
        if not webhook_URL:
            return

        data: Dict[str, Any] = {
            "event": "TestEvent",
        }

        self.execute_webhook(
            url=webhook_URL,
            eventData=data,
            allow_private=context.user.is_superuser,
        )


def __load_plugin__():
    return WebhookNotificationPlugin()
