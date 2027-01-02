from rest_framework.authentication import SessionAuthentication, BasicAuthentication
from django.core.exceptions import ObjectDoesNotExist
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from channels.auth import AuthMiddlewareStack
from oauth2_provider.contrib.rest_framework import OAuth2Authentication
from oauth2_provider.contrib.rest_framework.permissions import TokenHasReadWriteScope

from app.models import Printer
from lib.cross_site import is_from_another_site, is_from_browser


class PrinterAuthentication(TokenAuthentication):
    def authenticate_credentials(self, key, request=None):
        try:
            # A disabled account's printer token is refused like a wrong one.
            printer = Printer.objects.select_related('user').get(auth_token=key, user__is_active=True)
        except ObjectDoesNotExist:
            raise AuthenticationFailed({'error': 'Invalid or Inactive Token', 'is_authenticated': False})

        return printer.user, printer


def TokenAuthMiddlewareStack(inner): return AuthMiddlewareStack(inner)


class CsrfExemptSessionAuthentication(SessionAuthentication):
    """The session cookie, without Django's CSRF token, which the mobile app does not send.

    Requests that another website made a signed-in person's browser send are refused instead."""

    def enforce_csrf(self, request):
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            # An action that does the same for GET as for POST changes something. GET is there
            # for the mobile app; our pages POST.
            actions = getattr(request.parser_context.get('view'), 'action_map', None) or {}
            refused = 'post' in actions and actions.get('get') == actions['post'] and is_from_browser(request)
        else:
            refused = is_from_another_site(request)
        if refused:
            raise PermissionDenied('This request did not come from a page on this server.')


class ScopedOAuth2Authentication(OAuth2Authentication):
    """OAuth tokens, denied by default.

    A token signs a request in only on a view that declares `required_scopes`,
    which is what puts the view in the API for apps (website/docs/api/), and
    only when the token holds those scopes and also `read` to read or `write`
    to change anything. A view that also names `oauth_client_ids` takes only
    tokens issued to those apps. Everywhere else the token is ignored and the
    request counts as signed out; a browser session is not affected. A new view
    is therefore closed to apps until it declares its scopes."""

    def authenticate(self, request):
        view = (request.parser_context or {}).get('view')
        if not hasattr(view, 'required_scopes'):
            return None
        signed_in = super().authenticate(request)
        if signed_in is None:
            return None
        user, token = signed_in
        if user is None or not user.is_active:
            return None
        if not token.is_valid(TokenHasReadWriteScope().get_scopes(request, view)):
            return None
        client_ids = getattr(view, 'oauth_client_ids', None)
        if client_ids is not None and token.application.client_id not in client_ids:
            return None
        return signed_in
