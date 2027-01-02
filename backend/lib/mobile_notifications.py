import os
from datetime import timedelta
from django.db.models import Q
from firebase_admin.exceptions import InvalidArgumentError
from firebase_admin.messaging import Message, send, Notification, AndroidConfig, APNSConfig, APNSPayload, Aps, ApsAlert, UnregisteredError, SenderIdMismatchError
import firebase_admin
from django.utils.timezone import now
import glob
from sentry_sdk import capture_exception

from .utils import shortform_duration, shortform_localtime, get_rotated_pic_url
from app.models import MobileDevice, PrintCard, PrinterEvent
from lib import cache

PRINT_EVENT_MAP = {
    PrinterEvent.RESUMED: 'PrintResumed',
    PrinterEvent.PAUSED: 'PrintPaused',
    PrinterEvent.ENDED: 'PrintDone',
    PrinterEvent.STARTED: 'PrintStarted',
    PrinterEvent.FILAMENT_CHANGE: 'FilamentChange',
}
PRINT_PROGRESS_PUSH_INTERVAL = {'android': 60*5, 'ios': 60*20}

PRINT_CARD_PUSH_INTERVAL = 60*5
# iOS stops updating a card 8 hours after it was started, but can leave it on the lock screen with its old numbers for
# another 4. The job that takes it down runs every few minutes, and Apple may deliver late.
PRINT_CARD_MAX_AGE = timedelta(hours=7, minutes=45)
# When the printer has gone quiet, its card only shows old numbers. The Android app uses the same time.
PRINT_CARD_MAX_SILENCE = timedelta(minutes=30)

firebase_apps = {}
key_files = glob.glob(os.path.join('/var/secrets/gcp-key', '*-firebase-admin-key.json'))

for key_file in key_files:
    key_name = os.path.basename(key_file).split('-firebase-admin-key.json')[0]
    app = firebase_admin.initialize_app(
        firebase_admin.credentials.Certificate(key_file),
        name=key_name
    )
    firebase_apps[key_name] = app



def send_failure_alert(_print, rotated_jpg_url, is_warning, print_paused):
    for mobile_device in MobileDevice.objects.prefetch_related('user__syndicate').filter(user=_print.printer.user):
        data = dict(
            type='failureAlert',
            title=f'{"🟠 Print is fishy." if is_warning else "🔴 Failure is detected."} Printer {"" if print_paused else "not"} paused.',
            body=_print.filename,
            picUrl=rotated_jpg_url,
            printerId=str(_print.printer.id),
        )

        send_to_device(data, mobile_device)

    # So that the card turns red with the next status from the printer, not up to 5 minutes later
    cache.print_card_push_set(_print.id, 'failure alert', PRINT_CARD_PUSH_INTERVAL)


def send_print_event(_print, printer_event, rotated_jpg_url):

    if printer_event.event_type == PrinterEvent.ENDED:
        end_print_cards(_print)
    elif printer_event.event_type == PrinterEvent.STARTED and _print.user.notification_enabled:
        start_print_cards(_print)

    event_type = PRINT_EVENT_MAP.get(printer_event.event_type)
    ## HACK: 'PrintCancelled' was converted to 'ENDED'. Was probably a bad design
    if printer_event.event_type == PrinterEvent.ENDED and printer_event.event_class == PrinterEvent.WARNING:
        event_type = 'PrintCancelled'
    if not _print.user.notification_enabled or not event_type:
        return

    title = event_type.replace('Print', '')
    if event_type == 'FilamentChange':
        title = '🟠 Filament'

    for mobile_device in MobileDevice.objects.prefetch_related('user__syndicate').filter(user_id=_print.user_id):
        data = dict(
            type='printEvent',
            eventType=event_type,
            printId=str(_print.id),
            printerId=str(_print.printer.id),
            title=f"{title} | {_print.printer.name}",
            body=_print.filename,
            picUrl='',
        )
        if rotated_jpg_url:
            data['picUrl'] = rotated_jpg_url

        send_to_device(data, mobile_device)


def send_heater_event(printer, event, heater_name, actual_temperature):
    from lib.heater_trackers import HeaterEventType

    event_str = {
        HeaterEventType.TARGET_REACHED.value: 'Target reached',
        HeaterEventType.COOLED_DOWN.value: 'Cooled down'
    }[event]

    for mobile_device in MobileDevice.objects.prefetch_related('user__syndicate').filter(user=printer.user):
        data = dict(
            type='heaterEvent',
            eventType=event,
            printerId=str(printer.id),
            title=f'{heater_name} | {actual_temperature} ℃ | {event_str}',
            body=printer.name,
        )

        send_to_device(data, mobile_device)


def print_progress_facts(_print, op_data):
    facts = dict(
        state=op_data.get('state', {}).get('text', ''),
        completion=0,
        finishAt=None,     # Unix seconds. None when the printer doesn't know how long is left.
        failureRisk=None,  # low, medium or high. None when AI failure detection isn't watching.
    )

    progress = op_data.get('progress') or {}
    facts['completion'] = max(0, min(100, int(round(progress.get('completion') or 0))))
    seconds_left = progress.get('printTimeLeft') or 0
    if isinstance(seconds_left, (int, float)) and seconds_left > 0:
        facts['finishAt'] = int(now().timestamp() + seconds_left)

    if not _print.printer.not_watching_reason():
        p = _print.printer.printerprediction.normalized_p
        facts['failureRisk'] = 'low' if p < 0.33 else 'medium' if p < 0.66 else 'high'

    return facts


def send_print_progress(_print, op_data):
    if not _print.user.notification_enabled:
        return

    update_print_cards(_print, op_data)

    rotated_jpg_url = get_rotated_pic_url(_print.printer, missing_ok=True)

    pushed_platforms = set()

    for mobile_device in MobileDevice.objects.prefetch_related('user__syndicate').filter(user=_print.user):
        if cache.print_status_mobile_push_get(_print.id, mobile_device.platform):
            continue
        pushed_platforms.add(mobile_device.platform)

        data = dict(
            type='printProgress',
            printId=str(_print.id),
            printerId=str(_print.printer.id),
            title='',
            body=_print.filename,
            picUrl='',
            # For apps that word and lay out the progress themselves. `title` has to stay for the apps that show it
            # as is. Firebase requires strings, so an unknown fact is empty.
            printerName=_print.printer.name,
            **{name: '' if fact is None else str(fact) for name, fact in print_progress_facts(_print, op_data).items()},
        )

        state_text = data['state']
        data['title'] += state_text if state_text.lower() != 'printing' else ''
        progress = op_data.get('progress')
        if progress:
            data['title'] += f' {data["completion"] if progress.get("completion") else "-"}%'
            seconds_left = progress.get("printTimeLeft") or 0
            if (
                isinstance(seconds_left, int) or
                isinstance(seconds_left, float)
            ):
                data['title'] += f' | ⏱{shortform_duration(seconds_left)}'
                if mobile_device.preferred_timezone:
                    data['title'] += f' | 🏁{shortform_localtime(seconds_left, mobile_device.preferred_timezone)}'

        data['title'] += {'': ' | 💤', 'low': ' | 🟢', 'medium': ' | 🟠', 'high': ' | 🔴'}[data['failureRisk']]

        if not rotated_jpg_url:
            rotated_jpg_url = get_rotated_pic_url(_print.printer, missing_ok=True)
        if rotated_jpg_url:
            data['picUrl'] = rotated_jpg_url

        send_to_device(data, mobile_device)

    for pushed_platform in pushed_platforms:
        cache.print_status_mobile_push_set(_print.id, pushed_platform, PRINT_PROGRESS_PUSH_INTERVAL[pushed_platform])


def print_cards_enabled(user):
    return user.notification_enabled and user.syndicate.name in firebase_apps


def start_print_cards(_print):
    devices = MobileDevice.objects.select_related('user__syndicate') \
        .filter(user_id=_print.user_id).exclude(print_card_start_token='')
    for mobile_device in devices:
        card, created = PrintCard.objects.get_or_create(mobile_device=mobile_device, print=_print)
        if not created:
            continue

        # Shortened because Apple refuses messages over 4 KB. The card has one line for each.
        printer_name, filename = _print.printer.name[:100], _print.filename[:100]
        # iOS doesn't show the card without an alert, and lights up the screen for it. The sound is the app's own silent
        # one, because progress has never made a sound.
        alert = ApsAlert(title=printer_name, body=filename, custom_data={'sound': 'silent.wav'})
        started = push_to_print_card(card, mobile_device.print_card_start_token, 'start', dict(state='Printing', completion=0), alert=alert, **{
            'attributes-type': 'PrintCardAttributes',  # the name of the Swift type
            'attributes': dict(printId=str(_print.id), printerName=printer_name, fileName=filename),
            'input-push-token': 1,
        })
        if not started:
            card.delete()


def update_print_cards(_print, op_data):
    state_text = op_data.get('state', {}).get('text', '')
    if state_text == cache.print_card_push_get(_print.id):
        return

    for card in PrintCard.objects.select_related('print', 'mobile_device__user__syndicate').filter(print=_print).exclude(push_token=''):
        facts = {name: fact for name, fact in print_progress_facts(_print, op_data).items() if fact is not None}
        if push_to_print_card(card, card.push_token, 'update', facts):
            card.save()

    cache.print_card_push_set(_print.id, state_text, PRINT_CARD_PUSH_INTERVAL)


def end_print_cards(_print):
    for card in PrintCard.objects.select_related('print', 'mobile_device__user__syndicate').filter(print=_print):
        if _print.is_canceled():
            take_down_print_card(card)
        elif not card.push_token or push_to_print_card(
            # iOS leaves it on the lock screen for up to 4 hours, or until the user swipes it away.
            card, card.push_token, 'end', dict(state='', completion=100, finishedAt=int(_print.ended_at().timestamp()))
        ):
            card.delete()


def take_down_print_card(card):
    # A card without a token can't be reached. When the phone reports one later, it is taken down then if the print is over.
    if not card.push_token or push_to_print_card(
        card, card.push_token, 'end', dict(state='', completion=0), **{'dismissal-date': int(now().timestamp()) - 60}
    ):
        PrintCard.objects.filter(id=card.id).delete()


def take_down_outdated_print_cards():
    outdated = Q(created_at__lt=now() - PRINT_CARD_MAX_AGE) \
        | Q(updated_at__lt=now() - PRINT_CARD_MAX_SILENCE) & ~Q(push_token='') \
        | Q(mobile_device__user__notification_enabled=False)
    for card in PrintCard.objects.select_related('print', 'mobile_device__user__syndicate').filter(outdated):
        take_down_print_card(card)

    # iOS takes no more changes after 8 hours, so there is no use in trying again.
    PrintCard.objects.filter(created_at__lt=now() - timedelta(hours=8)).delete()


def push_to_print_card(card, token, event, content_state, alert=None, **aps):
    """
    Returns whether it was sent. If not, `card` may have been deleted because the phone no longer has it.
    """
    mobile_device = card.mobile_device
    firebase_app = firebase_apps.get(mobile_device.user.syndicate.name)
    if not firebase_app:
        return False

    message = Message(
        token=mobile_device.device_token,
        apns=APNSConfig(
            live_activity_token=token,
            # '5' would be for updates that can wait, but those didn't show up for minutes, even with the screen on. iOS
            # limits how many a card gets with '10' (60 an hour on iOS 26). Every 5 minutes is well within that.
            headers={'apns-push-type': 'liveactivity', 'apns-priority': '10'},
            payload=APNSPayload(aps=Aps(alert=alert, custom_data={
                'timestamp': int(now().timestamp()),
                'event': event,
                # iOS shows the card with the highest score on top. That must not be an earlier print that has finished,
                # whose card can stay for hours.
                'relevance-score': int(card.print.started_at.timestamp()),
                'content-state': content_state,
                **aps,
            })),
        ),
    )
    try:
        send(message, app=firebase_app)
        return True
    except (UnregisteredError, SenderIdMismatchError, InvalidArgumentError) as e:
        # Firebase doesn't say which of the two tokens is dead, so this leaves the device itself to `send_to_device`.
        if isinstance(e, InvalidArgumentError):  # Not a normal end for a token. The same message would fail again.
            capture_exception()
        if event == 'start':
            MobileDevice.objects.filter(id=mobile_device.id, print_card_start_token=token).update(print_card_start_token='')
        else:
            PrintCard.objects.filter(id=card.id).delete()
        return False
    except Exception:
        capture_exception()
        return False


def send_to_device(msg, mobile_device):
    firebase_app = firebase_apps.get(mobile_device.user.syndicate.name)
    if not firebase_app:
        return

    kwargs = dict(
        data=msg,
        android=AndroidConfig(priority='high'),
        apns=APNSConfig(
            headers={'apns-push-type': 'background', 'apns-priority': '5'},
            payload=APNSPayload(
                aps=Aps(content_available=True, category='post'))
        ),
        token=mobile_device.device_token
    )

    try:
        message = Message(**kwargs)
        return send(message, app=firebase_app)
    except (UnregisteredError, SenderIdMismatchError, firebase_admin.exceptions.InternalError):
        MobileDevice.objects.filter(device_token=mobile_device.device_token).update(deactivated_at=now())
    except Exception:
        import traceback; traceback.print_exc()
        capture_exception()


if __name__ == '__main__':
    import json
    import sys
    with open(sys.argv[1], 'r') as json_file:
        msg = json.load(json_file)
    print(send_to_device(device_token=sys.argv[2],msg=msg))
