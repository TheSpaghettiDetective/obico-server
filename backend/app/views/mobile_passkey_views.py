"""Signing in with a passkey on the mobile apps' sign-in page.

Mounted only on a server that installs allauth's multi-factor module
(allauth.mfa) with passkey sign-in turned on; importing this module needs it.
"""
from django.http import HttpResponseRedirect
from django.urls import reverse
from allauth.account.models import Login
from allauth.mfa.webauthn.internal import flows
from allauth.mfa.webauthn.views import LoginWebAuthnView


class MobilePasskeyLoginView(LoginWebAuthnView):
    """allauth's passkey sign-in, but it ends where the app expects: on the
    page that hands the session to the app, or back on the app's sign-in page,
    with allauth's message, when the passkey is refused."""

    def form_valid(self, form):
        authenticator = form.cleaned_data['credential']
        login = Login(user=authenticator.user, redirect_url=reverse('mobile_auth_fetch'))
        return flows.perform_passwordless_login(self.request, authenticator, login)

    def form_invalid(self, form):
        super().form_invalid(form)
        return HttpResponseRedirect(reverse('mobile_auth_login'))


passkey_login = MobilePasskeyLoginView.as_view()
