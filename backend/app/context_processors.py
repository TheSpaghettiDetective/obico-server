import re
import logging
from django.utils import translation
from django.conf import settings

from lib.syndicate import brand_from_request, brand_settings


RE_TSD_APP_PLATFORM = re.compile(r'TSDApp-(?P<platform>\w+)')
# Apps that can make and use passkeys in their web views say so after their
# version: "TSDApp-ios/2.44.338.1 Passkeys". Older apps can't, and get no
# passkey buttons.
RE_TSD_APP_PASSKEYS = re.compile(r'TSDApp-\w+/\S+ Passkeys\b')

def additional_context_export(request):

    app_identity = request.headers.get('X-TSD-Platform', '') or request.headers.get('user-agent', '')
    platform = request.GET.get('platform', None)      # Allow get parameter to override for debugging purpose
    if not platform:
        m = RE_TSD_APP_PLATFORM.match(app_identity)
        platform = m.groupdict()['platform'] if m else ''

    # Named 'syndicate' in the templates and the frontend, but it is the brand.
    brand = brand_from_request(request)
    syndicate_settings = dict(brand_settings(brand), name=brand)

    language = request.GET.get('lang') or request.META.get('HTTP_ACCEPT_LANGUAGE', 'en-US')


    return {
        'page_context': {
            'app_platform': platform,
            'app_supports_passkeys': bool(RE_TSD_APP_PASSKEYS.match(app_identity)),
            'syndicate': syndicate_settings,
            'language': language,
        }
    }


def additional_settings_export(request):
    settings_dict = {
        'TWILIO_COUNTRY_CODES': settings.TWILIO_COUNTRY_CODES,
    }

    return settings_dict