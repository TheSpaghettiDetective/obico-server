"""Tells a request our own pages or the mobile app made from one another website made.

A browser sends the session cookie along when another site opens one of our addresses, so being
signed in does not show that the person asked for what the address does.
"""
from rest_framework.authentication import CSRFCheck


def is_from_browser(request) -> bool:
    """
    False for the mobile app's own requests, which any app version may still send as GET where
    browsers have to POST. Their User-Agent is the phone's HTTP library ("okhttp/4.9.2",
    "Obico/339 CFNetwork/..."), "Obico/2.46" on Android from that version on, or, in versions
    from 2021 to 2024, "TSDApp-android/2.5...". Every browser's has "Mozilla/", the app's web
    views included, and a page cannot change it for an address it opens.
    """
    return 'Mozilla/' in request.headers.get('User-Agent', '') or 'Sec-Fetch-Site' in request.headers


def is_from_another_site(request) -> bool:
    """
    True when the browser says a page that is not ours sent this request. Only for methods other
    than GET and HEAD: browsers leave Origin out of those.

    The mobile app sends neither header. Browsers leave out Sec-Fetch-Site when our address is
    plain http, as on most self-hosted servers, but send Origin with every POST. Origin is
    compared the way Django does it for its forms, the sign-in form included, so a server behind a
    proxy needs no more than the CSRF_TRUSTED_ORIGINS it already needs for signing in.
    """
    fetch_site = request.headers.get('Sec-Fetch-Site')
    if fetch_site in ('same-origin', 'none'):
        return False
    if 'Origin' not in request.headers:
        return fetch_site is not None
    return not CSRFCheck(lambda _: None)._origin_verified(request)
