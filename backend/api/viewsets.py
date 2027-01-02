from django.shortcuts import get_object_or_404
from django.http import Http404
import os
import time
import logging
from binascii import hexlify
from rest_framework import viewsets, mixins
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError, Throttled, PermissionDenied as APIPermissionDenied
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework import status
from rest_framework.views import APIView
from django.utils import timezone
from django.http import JsonResponse
from django.conf import settings
from django.http import HttpRequest
from django.shortcuts import render
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
import secrets
from django.core.cache import cache as django_cache
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.pagination import PageNumberPagination
import requests
import math
from lib.client_ip import client_ip as get_client_ip
import json
import pytz
from django.utils.dateparse import parse_datetime

from .utils import report_validationerror
from .authentication import CsrfExemptSessionAuthentication, ScopedOAuth2Authentication
from .pagination import GCodeFilePagination
from .print_stats import stats_parameters, summarize_prints
from app.models import (
    User, Print, Printer, GCodeFile, PrintShotFeedback, PrinterPrediction, MobileDevice, PrintCard, OneTimeVerificationCode,
    SharedResource, OctoPrintTunnel, NotificationSetting, PrinterEvent, GCodeFolder, FirstLayerInspectionImage)
from lib.failure_detection import calc_normalized_p
from .serializers import (
    UserSerializer, GCodeFileSerializer, GCodeFileDeSerializer, PrinterSerializer, PrintSerializer, MobileDeviceSerializer, PrintCardSerializer,
    PrintShotFeedbackSerializer, OneTimeVerificationCodeSerializer, SharedResourceSerializer, OctoPrintTunnelSerializer,
    NotificationSettingSerializer, PrinterEventSerializer, GCodeFolderDeSerializer, GCodeFolderSerializer, FirstLayerInspectionImageSerializer
)
from lib.channels import send_status_to_web
from lib import cache, gcode_metadata, mobile_notifications
from lib.view_helpers import get_printer_or_404
from config.celery import celery_app
from lib.file_storage import save_file_obj, delete_file
from lib.printer_discovery import (
    push_message_for_device,
    get_active_devices_for_client_ip,
    is_secret_of_device,
    DeviceMessage,
)
from lib.one_time_passcode import check_one_time_passcode
from notifications.handlers import handler

LOGGER = logging.getLogger(__file__)

PREDICTION_FETCH_TIMEOUT = 20
INVALID_GCODE_FILE_ERROR = 'Invalid G-code file. Please upload a valid text G-code file.'


def filter_by_parent_folder(qs, request):
    if 'parent_folder' not in request.GET:
        return qs

    parent_folder = request.GET.get('parent_folder')
    if parent_folder == 'null' or parent_folder == '':
        return qs.filter(parent_folder__isnull=True)

    try:
        return qs.filter(parent_folder_id=int(parent_folder))
    except ValueError:
        raise ValidationError({'parent_folder': 'Must be a folder id, or "null" for the root folder.'})


def validated_parent_folder_id(request):
    # The destination folder for a bulk move must belong to the requesting user.
    # Without this check a user can move their items under another account's
    # folder id, which also surfaces that folder's name back to them through the
    # nested parent_folder in later list/detail responses.
    parent_folder = request.data.get('parent_folder') or None
    if parent_folder is None:
        return None
    if not GCodeFolder.objects.filter(id=parent_folder, user=request.user).exists():
        raise ValidationError({'parent_folder': 'Must be a folder id you own, or empty for the root folder.'})
    return parent_folder


class StandardResultsSetPagination(PageNumberPagination):
    page_size = 6
    page_size_query_param = 'page_size'


class UserViewSet(viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = UserSerializer

    @action(detail=False, methods=['get', 'patch'])
    def me(self, request):
        user = request.user
        if request.method == 'PATCH':
            serializer = self.serializer_class(user, data=request.data, partial=True)  # set partial=True to update a data partially
            if serializer.is_valid(raise_exception=True):
                serializer.save()
                user.refresh_from_db()
        else:
            serializer = self.serializer_class(user, many=False)

        return Response(serializer.data)


class PrinterViewSet(
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet
):

    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    required_scopes = []  # in the API for apps: see ScopedOAuth2Authentication
    serializer_class = PrinterSerializer

    def get_queryset(self):
        if self.request.query_params.get('with_archived') == 'true':
            qs = Printer.with_archived.filter(user=self.request.user)
        else:
            qs = Printer.objects.filter(user=self.request.user)

        return qs.select_related('current_print', 'printerprediction', 'user')

    def perform_create(self, serializer):
        """Create a new printer with generated auth token."""
        auth_token = hexlify(os.urandom(10)).decode()
        serializer.save(user=self.request.user, auth_token=auth_token)

    @action(detail=True, methods=['post'])
    def archive(self, request, pk=None):
        printer = get_printer_or_404(pk, request)
        printer.archived_at = timezone.now()
        printer.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

    # The mobile app sends these as GET. A browser may only POST them: see CsrfExemptSessionAuthentication.

    @action(detail=True, methods=['post', 'get'])
    def cancel_print(self, request, pk=None):
        printer = get_printer_or_404(pk, request)
        succeeded = printer.cancel_print(initiator='api')

        return self.send_command_response(printer, succeeded)

    @action(detail=True, methods=['post', 'get'])
    def pause_print(self, request, pk=None):
        printer = get_printer_or_404(pk, request)
        succeeded = printer.pause_print(initiator='api')

        return self.send_command_response(printer, succeeded)

    @action(detail=True, methods=['post', 'get'])
    def resume_print(self, request, pk=None):
        printer = get_printer_or_404(pk, request)
        succeeded = printer.resume_print(initiator='api')

        return self.send_command_response(printer, succeeded)

    @action(detail=True, methods=['post', 'get'])
    def mute_current_print(self, request, pk=None):
        printer = get_printer_or_404(pk, request)
        if not printer.current_print:
            # The print ended while its alert was still on screen; nothing to
            # mute, and the status sent back updates that page.
            return self.send_command_response(printer, False)
        printer.mute_current_print(request.GET.get('mute_alert', 'false').lower() == 'true')

        return self.send_command_response(printer, True)

    @action(detail=True, methods=['post', 'get'])
    def acknowledge_alert(self, request, pk=None):
        printer = get_printer_or_404(pk, request)
        if not printer.current_print:
            raise Http404('Not currently printing')

        printer.current_print.alert_acknowledged(request.GET.get('alert_overwrite'))
        return self.send_command_response(printer, True)

    @action(detail=True, methods=['post'])
    def start_print(self, request, pk=None):
        """
        Start a new print session for this printer.
        This is for OAuth apps that manage prints directly without an Agent.

        If a print is already in progress, it will be automatically finished
        before starting the new one.

        Request body:
            - filename (required): The name of the file being printed.
        """
        printer = get_printer_or_404(pk, request)

        filename = request.data.get('filename')
        if not filename:
            raise ValidationError({'filename': 'This field is required.'})

        # Auto-close any existing print before starting a new one
        if printer.current_print:
            printer.unset_current_print()
            printer.refresh_from_db()

        # Use current timestamp as ext_id for direct API prints
        # If a print with this timestamp already exists, increment to find a unique one
        current_print_ts = int(timezone.now().timestamp())
        while Print.objects.filter(printer=printer, ext_id=current_print_ts).exists():
            current_print_ts += 1
        printer.set_current_print(filename, g_code_file_id=None, current_print_ts=current_print_ts)
        printer.refresh_from_db()

        return self.send_command_response(printer, True)

    @action(detail=True, methods=['post'])
    def finish_print(self, request, pk=None):
        """
        Finish the current print session for this printer.
        This is for OAuth apps that manage prints directly without an Agent.

        Request body:
            - status (optional): 'success' (default) or 'cancelled'.
        """
        printer = get_printer_or_404(pk, request)

        if not printer.current_print:
            raise Http404('Printer is not currently printing.')

        print_status = request.data.get('status', 'success')
        if print_status == 'cancelled':
            printer.current_print.cancelled()
        printer.unset_current_print()
        printer.refresh_from_db()

        return self.send_command_response(printer, True)

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, FormParser])
    def predict(self, request, pk=None):
        """
        Submit an image for failure detection on the current print.
        This is for OAuth apps that manage prints directly without an Agent.

        Request body (multipart/form-data):
            - img (required): The image file to analyze (JPEG format).

        Returns:
            - result.p: Failure probability (0-1)
            - result.temporal_stats: Stats for smoothing detection noise
            - result.detections: List of [confidence, [xc, yc, w, h]] tuples

        Detections follow the same rules as pictures from a printer's agent (Printer.start_detection):
        403 with the reason when detection is off for the print or the account is out of AI hours,
        429 when the last detection was less than MIN_DETECTION_INTERVAL ago. Each detection counts toward the print's AI hours.
        """
        printer = get_printer_or_404(pk, request)

        if not printer.current_print:
            raise Http404('Printer is not currently printing.')

        if not request.FILES.get('img'):
            raise ValidationError({'img': 'This field is required.'})

        img = request.FILES['img']

        prediction, refusal = printer.start_detection()
        if refusal and refusal.reason:
            raise APIPermissionDenied(refusal.reason)
        if refusal:
            raise Throttled(wait=math.ceil(refusal.wait_secs))

        # Call ML API for detection
        pic_id = str(timezone.now().timestamp())
        pic_path = f'raw/{printer.id}/{printer.current_print.id}/{pic_id}.jpg'
        internal_url, external_url = save_file_obj(pic_path, img, settings.PICS_CONTAINER, request.user.syndicate.name, long_term_storage=False)

        from lib.utils import ml_api_auth_headers
        from lib.prediction import update_prediction_with_detections

        req = requests.get(settings.ML_API_HOST + '/p/', params={'img': internal_url}, headers=ml_api_auth_headers(), verify=False, timeout=settings.ML_API_TIMEOUT)
        req.raise_for_status()
        detections = req.json()['detections']

        update_prediction_with_detections(prediction, detections, settings.FD_1ST_GEN_PARAMS, bending_factor=printer.detection_bending_factor)
        prediction.save()

        send_status_to_web(printer.id)
        return Response({
            'result': {
                'p': prediction.current_p,
                'temporal_stats': {
                    'ewm_mean': prediction.ewm_mean,
                    'rolling_mean_short': prediction.rolling_mean_short,
                    'rolling_mean_long': prediction.rolling_mean_long,
                    'prediction_num': prediction.current_frame_num,
                    'prediction_num_lifetime': prediction.lifetime_frame_num,
                },
                'detections': detections,
            }
        })


    def partial_update(self, request, pk=None):
        printer = get_printer_or_404(pk, request)
        serializer = self.get_serializer(printer, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        # Write only the validated columns, so a concurrent agent update of current_print isn't overwritten
        self.get_queryset().filter(pk=pk).update(**serializer.validated_data)
        printer.send_should_watch_status()

        return self.send_command_response(printer, True)

    def send_command_response(self, printer, succeeded):
        send_status_to_web(printer.id)
        serializer = self.serializer_class(printer)

        return Response(dict(succeeded=succeeded, printer=serializer.data))


class PrintViewSet(
    # no create
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet
):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    required_scopes = []  # in the API for apps: see ScopedOAuth2Authentication
    serializer_class = PrintSerializer

    def get_queryset(self, date_range=None):
        with_deleted = self.request.GET.get('with_deleted', None) is not None
        queryset = Print.objects.all_with_deleted() if with_deleted else Print.objects
        queryset = queryset.filter(
            user=self.request.user,
            )

        filter = self.request.GET.get('filter', 'none')
        if filter == 'cancelled':
            queryset = queryset.filter(cancelled_at__isnull=False)
        if filter == 'finished':
            queryset = queryset.filter(finished_at__isnull=False)
        # FIXME: remove when mobile app will use separate filters (below) for feedback_needed:
        if filter == 'need_alert_overwrite':
            queryset = queryset.filter(alert_overwrite__isnull=True, tagged_video_url__isnull=False)
        if filter == 'need_print_shot_feedback':
            queryset = queryset.filter(printshotfeedback__isnull=False, printshotfeedback__answered_at__isnull=True).distinct()

        feedback_filter = self.request.GET.get('feedback_needed', 'none')
        if feedback_filter == 'need_alert_overwrite':
            queryset = queryset.filter(alert_overwrite__isnull=True, tagged_video_url__isnull=False)
        if feedback_filter == 'need_print_shot_feedback':
            queryset = queryset.filter(printshotfeedback__isnull=False, printshotfeedback__answered_at__isnull=True).distinct()

        if 'from_date' in self.request.GET:
            if date_range is None:
                tz = pytz.timezone(self.request.GET['timezone'])
                from_date = timezone.make_aware(parse_datetime(f'{self.request.GET["from_date"]}T00:00:00'), timezone=tz)
                to_date = timezone.make_aware(parse_datetime(f'{self.request.GET["to_date"]}T23:59:59'), timezone=tz)
            else:
                from_date, to_date = date_range
            queryset = queryset.filter(started_at__range=[from_date, to_date])

        filter_by_printer_ids = self.request.GET.getlist('filter_by_printer_ids[]')
        if filter_by_printer_ids:
            queryset = queryset.filter(printer_id__in=filter_by_printer_ids)

        return queryset

    def list(self, request):
        queryset = self.get_queryset().prefetch_related('printshotfeedback_set'
            ).select_related('printer', 'g_code_file', 'printer__user'
            )

        sorting = request.GET.get('sorting', 'date_desc')
        if sorting == 'date_asc':
            queryset = queryset.order_by('id')
        else:
            queryset = queryset.order_by('-id')

        start = int(request.GET.get('start', '0'))
        limit = int(request.GET.get('limit', '12'))
        # The "right" way to do it is `queryset[start:start+limit]`. However, it slows down the query by 100x because of the "offset 12 limit 12" clause. Weird.
        # Maybe related to https://stackoverflow.com/questions/21385555/postgresql-query-very-slow-with-limit-1
        results = list(queryset)[start:start + limit]

        serializer = self.serializer_class(results, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def bulk_delete(self, request):
        select_prints_ids = request.data.get('print_ids', [])
        self.get_queryset().filter(id__in=select_prints_ids).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get'])
    def prediction_json(self, request, pk) -> Response:
        p: Print = get_object_or_404(
            self.get_queryset().select_related('printer'),
            pk=pk)

        # check as it's null=True
        if not p.prediction_json_url:
            return Response([])

        headers = {
            'If-Modified-Since': request.headers.get('if-modified-since'),
            'If-None-Match': request.headers.get('if-none-match'),
        }

        r = requests.get(url=p.prediction_json_url,
                         timeout=PREDICTION_FETCH_TIMEOUT,
                         headers={k: v for k, v in headers.items() if v is not None})
        r.raise_for_status()

        resp_headers = {
            'Last-Modified': r.headers.get('Last-Modified'),
            'Etag': r.headers.get('Etag')
        }

        # might be cached already
        if r.status_code == 304:
            return Response(
                None,
                status=304,
                headers={k: v for k, v in resp_headers.items() if v is not None}
            )

        data = r.json()

        detective_sensitivity: float = (
            p.printer.detective_sensitivity
            if p.printer is not None else
            Printer._meta.get_field('detective_sensitivity').get_default()
        )

        for raw_pred in data:
            # compile_timelapse (app/tasks.py) writes {} for a frame whose own
            # prediction file was missing or empty, so that this list stays in
            # step with the frames of the tagged timelapse. Such a frame shows
            # as 0. (Removed once in 2024 as unexplained; on 2026-12-07 a
            # storage fault left empty prediction files and every print it
            # touched failed to load here.)
            if 'fields' not in raw_pred:
                raw_pred['fields'] = {'normalized_p': 0.0}
                continue
            # Use stored normalized_p if present, otherwise calculate (backward compatibility)
            if 'normalized_p' not in raw_pred['fields']:
                pred = PrinterPrediction(**raw_pred['fields'])
                raw_pred['fields']['normalized_p'] = calc_normalized_p(
                    detective_sensitivity, pred, settings.FD_1ST_GEN_PARAMS)

        return Response(
            data,
            headers={k: v for k, v in resp_headers.items() if v is not None}
        )

    @action(detail=False, methods=['get', ])
    def stats(self, request):
        tz, from_date, to_date, periods = stats_parameters(request.query_params)
        queryset = self.get_queryset(date_range=(from_date, to_date))
        return Response(summarize_prints(queryset, tz, periods))

class GCodeFolderViewSet(viewsets.ModelViewSet):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    required_scopes = []  # in the API for apps: see ScopedOAuth2Authentication
    pagination_class = StandardResultsSetPagination

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve']:
            return GCodeFolderSerializer
        else:
            return GCodeFolderDeSerializer

    def get_queryset(self):
        return GCodeFolder.objects.filter(user=self.request.user,)

    def list(self, request):
        qs = self.get_queryset().select_related(
            'parent_folder')

        sorting = request.GET.get('sorting', 'created_at_desc')
        if sorting == 'created_at_asc':
            qs = qs.order_by('id')
        elif sorting == 'created_at_desc':
            qs = qs.order_by('-id')
        elif sorting == 'name_asc':
            qs = qs.order_by('name')
        elif sorting == 'name_desc':
            qs = qs.order_by('-name')

        qs = filter_by_parent_folder(qs, request)

        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def bulk_delete(self, request):
        folder_ids = request.data.get('folder_ids', [])
        self.get_queryset().filter(id__in=folder_ids).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['post'])
    def bulk_move(self, request):
        folder_ids = request.data.get('folder_ids', [])
        self.get_queryset().filter(id__in=folder_ids).update(
            parent_folder_id=validated_parent_folder_id(request))
        return Response(status=status.HTTP_204_NO_CONTENT)

class GCodeFileViewSet(viewsets.ModelViewSet):
    parser_classes = (MultiPartParser, FormParser, JSONParser)
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    required_scopes = []  # in the API for apps: see ScopedOAuth2Authentication
    pagination_class = GCodeFilePagination

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve']:
            return GCodeFileSerializer
        else:
            return GCodeFileDeSerializer

    def get_queryset(self):
        qs = GCodeFile.objects
        if 'pk' in self.kwargs:
            qs = qs.all_with_deleted()
        return qs.filter(user=self.request.user)

    def list(self, request):
        qs = self.get_queryset().select_related(
            'parent_folder').prefetch_related(
            'print_set__printer')

        sorting = request.GET.get('sorting', 'created_at_desc')
        if sorting == 'created_at_asc':
            qs = qs.order_by('id')
        elif sorting == 'created_at_desc':
            qs = qs.order_by('-id')
        elif sorting == 'num_bytes_asc':
            qs = qs.order_by('num_bytes')
        elif sorting == 'num_bytes_desc':
            qs = qs.order_by('-num_bytes')
        elif sorting == 'filename_asc':
            qs = qs.order_by('filename')
        elif sorting == 'filename_desc':
            qs = qs.order_by('-filename')

        q = request.GET.get('q')
        if q:
            qs = qs.filter(safe_filename__icontains=q)

        qs = filter_by_parent_folder(qs, request)

        if 'safe_filename' in request.GET and 'agent_signature' in request.GET:
            qs = qs.filter(agent_signature=request.GET.get('agent_signature'),
                           safe_filename=request.GET.get('safe_filename'))

        resident_printer = request.GET.get('resident_printer')
        if resident_printer:
            qs = qs.filter(resident_printer=resident_printer)
        else:
            qs = qs.filter(resident_printer__isnull=True)

        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def bulk_delete(self, request):
        file_ids = request.data.get('file_ids', [])
        self.get_queryset().filter(id__in=file_ids).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['post'])
    def bulk_move(self, request):
        file_ids = request.data.get('file_ids', [])
        self.get_queryset().filter(id__in=file_ids).update(
            parent_folder_id=validated_parent_folder_id(request))
        return Response(status=status.HTTP_204_NO_CONTENT)

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data

        uploaded_file = request.FILES.get('file')
        parsed_metadata = None
        num_bytes = None

        if uploaded_file:
            file_size_limit = 500 * 1024 * 1024 if request.user.is_pro else 50 * 1024 * 1024
            num_bytes = uploaded_file.size
            if num_bytes > file_size_limit:
                return Response({'error': 'File size too large'}, status=413)

            try:
                parsed_metadata = gcode_metadata.parse(
                    uploaded_file,
                    num_bytes,
                    request.encoding or settings.DEFAULT_CHARSET,
                )
            except UnicodeDecodeError:
                return Response({'error': INVALID_GCODE_FILE_ERROR}, status=status.HTTP_400_BAD_REQUEST)

        gcode_file = GCodeFile.objects.create(**validated_data)

        if uploaded_file:
            self.set_metadata(gcode_file, *parsed_metadata, request.user.syndicate.name)

            uploaded_file.seek(0)
            _, ext_url = save_file_obj(
                self.path_in_storage(gcode_file),
                uploaded_file,
                settings.GCODE_CONTAINER,
                request.user.syndicate.name,
            )
            gcode_file.url = ext_url
            gcode_file.num_bytes = num_bytes
            gcode_file.save()

        return Response(self.get_serializer(instance=gcode_file, many=False).data, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        gcode_file = self.get_object()

        # Delete the file from storage, and set url to None before soft-deleting a g-code file
        delete_file(self.path_in_storage(gcode_file), settings.GCODE_CONTAINER)
        gcode_file.url = None
        gcode_file.save()

        gcode_file.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def set_metadata(self, gcode_file, metadata, thumbnails, syndicate_name):
        gcode_file.metadata_json = json.dumps(metadata)
        for key in ['estimated_time', 'filament_total']:
            setattr(gcode_file, key, metadata.get(key))

        thumb_num = 0
        for thumb in sorted(thumbnails, key=lambda x: x.getbuffer().nbytes, reverse=True):
            thumb_num += 1
            if thumb_num > 3:
                continue
            _, ext_url = save_file_obj(f'gcode_thumbnails/{gcode_file.user.id}/{gcode_file.id}/{thumb_num}.png', thumb, settings.TIMELAPSE_CONTAINER, syndicate_name)
            setattr(gcode_file, f'thumbnail{thumb_num}_url', ext_url)

    def path_in_storage(self, gcode_file):
        return f'{gcode_file.user.id}/{gcode_file.id}'


class PrintShotFeedbackViewSet(mixins.RetrieveModelMixin,
                               mixins.UpdateModelMixin,
                               mixins.ListModelMixin,
                               viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = PrintShotFeedbackSerializer

    def get_queryset(self):
        try:
            print_id = int(self.request.query_params.get('print_id'))
        except (ValueError, TypeError):
            print_id = None

        qs = PrintShotFeedback.objects.filter(
            print__user=self.request.user
        ).select_related('print__user')

        if print_id:
            qs = qs.filter(print_id=print_id)

        return qs

    def update(self, request, *args, **kwargs):
        unanswered_print_shots = self.get_queryset().filter(answered_at__isnull=True)
        last_unanswered = unanswered_print_shots.first() if len(unanswered_print_shots) == 1 else None
        was_last_unanswered = last_unanswered is not None and last_unanswered.id == int(kwargs['pk'])

        resp = super(PrintShotFeedbackViewSet, self).update(request, *args, **kwargs)

        # Credit only an update that really answered the print's last unanswered shot
        should_credit = was_last_unanswered and bool(resp.data.get('answer')) and resp.data.get('answered_at') is not None
        if should_credit:
            _print = last_unanswered.print
            celery_app.send_task('app_ent.tasks.base_tasks.credit_dh_for_contribution',
                                 args=[request.user.id, 2, f'Credit | Focused Feedback - "{_print.filename[:100]}"', f'ff:p:{_print.id}']
                                 )

        return Response({'instance': resp.data, 'credited_dhs': 2 if should_credit else 0})


class OctoPrintTunnelViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = OctoPrintTunnelSerializer

    def get_queryset(self):
        return OctoPrintTunnel.objects.filter(printer__user=self.request.user)

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data

        printer = get_printer_or_404(validated_data['target_printer_id'], request)
        app_name = validated_data['app_name']

        if not app_name or app_name == OctoPrintTunnel.INTERNAL_APP:
            raise PermissionDenied

        tunnel = OctoPrintTunnel.create(printer, app_name)
        tunnel_endpoint = tunnel.get_basicauth_url(request, tunnel.plain_basicauth_password)
        return Response({'tunnel_endpoint': tunnel_endpoint}, status=status.HTTP_201_CREATED)


class OctoPrintTunnelUsageViewSet(mixins.ListModelMixin,
                                  viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)

    def list(self, request, *args, **kwargs):
        return Response({
            'total': cache.octoprinttunnel_get_stats(self.request.user.id),
            'monthly_cap': self.request.user.tunnel_cap(),
            })


class MobileDeviceViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet
):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = MobileDeviceSerializer

    def get_queryset(self):
        return MobileDevice.objects.filter(user=self.request.user)

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        device, _ = MobileDevice.with_inactive.get_or_create(
            user=request.user,
            device_token=serializer.validated_data['device_token'],
            defaults=serializer.validated_data,
        )

        start_token = serializer.validated_data.get('print_card_start_token', device.print_card_start_token)
        if device.deactivated_at or device.app_version != request.data['app_version'] or device.print_card_start_token != start_token:
            device.deactivated_at = None
            for attr, value in serializer.validated_data.items():
                setattr(device, attr, value)
            device.save()

        return Response(
            {**self.serializer_class(device, many=False).data, 'print_cards_enabled': mobile_notifications.print_cards_enabled(request.user)},
            status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'])
    def print_cards(self, request):
        '''The phone reports the token that Apple gave it for a print card, which lets the server change that card.'''
        serializer = PrintCardSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        device = get_object_or_404(self.get_queryset(), device_token=serializer.validated_data['device_token'])
        _print = get_object_or_404(Print.objects.all_with_deleted(), id=serializer.validated_data['print_id'], user=request.user)
        card_id, push_token = serializer.validated_data['card_id'], serializer.validated_data['push_token']

        if _print.ended_at():
            # The print was over before the phone had a token to report.
            mobile_notifications.take_down_print_card(PrintCard(mobile_device=device, print=_print, push_token=push_token))
            return Response(status=status.HTTP_204_NO_CONTENT)

        card, _ = PrintCard.objects.get_or_create(mobile_device=device, print=_print)
        if (card.card_id, card.push_token) != (card_id, push_token):
            if card.card_id and card.card_id != card_id:
                # The user swiped away the previous one, and the app put up another. iOS gives that one its own 8 hours.
                card.created_at = timezone.now()
            card.card_id, card.push_token = card_id, push_token
            card.save()
            # So that the card shows the progress with the next status from the printer, not up to 5 minutes later. Its
            # camera picture comes with the progress message to the app.
            cache.print_card_push_set(_print.id, 'new card', mobile_notifications.PRINT_CARD_PUSH_INTERVAL)
            cache.print_status_mobile_push_clear(_print.id, device.platform)
        return Response(status=status.HTTP_204_NO_CONTENT)


class OneTimeVerificationCodeViewSet(mixins.ListModelMixin,
                                     mixins.RetrieveModelMixin,
                                     viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = OneTimeVerificationCodeSerializer

    def list(self, request, *args, **kwargs):
        printer_id_to_link = request.GET.get('printer_id')
        if printer_id_to_link:
            # The response includes the printer's auth_token, and verifying the code resets it
            get_printer_or_404(printer_id_to_link, request, with_archived=True)
            code = OneTimeVerificationCode.objects.select_related('printer').filter(
                printer_id=printer_id_to_link,
                user=request.user
            ).first()
        else:
            code = OneTimeVerificationCode.objects.select_related('printer').filter(
                printer__isnull=True,
                user=request.user
            ).first()

        if not code:
            while True:
                new_code = '%06d' % secrets.randbelow(1000000)
                if not OneTimeVerificationCode.objects.filter(code=new_code):    # doesn't collide with existing code
                    break

            code = OneTimeVerificationCode.objects.create(user=request.user, code=new_code, printer_id=printer_id_to_link)

        return Response(self.serializer_class(code, many=False).data)

    def retrieve(self, request, *args, **kwargs):
        code = get_object_or_404(
            OneTimeVerificationCode.with_expired.select_related('printer').filter(user=request.user),
            pk=kwargs["pk"])
        return Response(self.serializer_class(code, many=False).data)


class SharedResourceViewSet(mixins.ListModelMixin,
                            mixins.CreateModelMixin,
                            mixins.DestroyModelMixin,
                            viewsets.GenericViewSet):
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    permission_classes = (IsAuthenticated,)
    serializer_class = SharedResourceSerializer

    def list(self, request):
        return self.response_from_printer(request)

    def create(self, request):
        printer = get_printer_or_404(request.GET.get('printer_id'), request)
        if not request.user.is_pro:
            # Sharing is a paid-plan feature: the share page and its websockets only serve printers of paid-plan users
            raise PermissionDenied
        # When the GET API is slow, the user may try to turn on the sharing toggle when it's on already
        SharedResource.objects.get_or_create(printer=printer, defaults={'share_token': hexlify(os.urandom(18)).decode()})
        return self.response_from_printer(request)

    def destroy(self, request, pk):
        get_object_or_404(SharedResource.objects.filter(printer__user=request.user), pk=pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def response_from_printer(self, request):
        printer = get_printer_or_404(request.GET.get('printer_id'), request)
        return Response(self.serializer_class(
            SharedResource.objects.select_related('printer').filter(printer=printer),
            many=True)
            .data)


# Wrong passcodes one account may try in an hour
ONE_TIME_PASSCODE_MAX_FAILURES_PER_USER = 10
ONE_TIME_PASSCODE_FAILURE_WINDOW_SECS = 60 * 60


class OneTimePasscodeViewSet(
    mixins.CreateModelMixin,
    viewsets.GenericViewSet):
    authentication_classes = (CsrfExemptSessionAuthentication,)
    permission_classes = (IsAuthenticated,)

    def create(self, request):
        verification_code = request.data.get('verification_code')
        one_time_passcode = request.data.get('one_time_passcode')

        failures_key = f'one_time_passcode_failures:{request.user.id}'
        if django_cache.get(failures_key, 0) >= ONE_TIME_PASSCODE_MAX_FAILURES_PER_USER:
            raise Throttled()

        verification_code_obj = get_object_or_404(OneTimeVerificationCode, user=request.user, code=verification_code)

        if not check_one_time_passcode(one_time_passcode, verification_code_obj.code):
            django_cache.add(failures_key, 0, timeout=ONE_TIME_PASSCODE_FAILURE_WINDOW_SECS)
            django_cache.incr(failures_key)
            return JsonResponse({'detail': 'Not Found'}, status=status.HTTP_404_NOT_FOUND)

        return JsonResponse({'detail': 'OK'}, status=status.HTTP_200_OK)


class PrinterDiscoveryViewSet(viewsets.ViewSet):
    authentication_classes = (CsrfExemptSessionAuthentication,)
    permission_classes = (IsAuthenticated,)

    def list(self, request):
        MAX_UNLINKED_PRINTERS_PER_IP = 2

        client_ip = get_client_ip(request)

        # must guard against possible None or blank value as client_ip
        if not client_ip:
            raise ImproperlyConfigured("cannot determine client_ip")

        devices = get_active_devices_for_client_ip(client_ip)
        if len(devices) > MAX_UNLINKED_PRINTERS_PER_IP:
            return Response([])
        return Response([device for device in devices])

    @report_validationerror
    def create(self, request):
        client_ip = get_client_ip(request)

        # must guard against possible None or blank value as client_ip
        if not client_ip:
            raise ImproperlyConfigured("cannot determine client_ip")

        code = self.request.data.get('code')
        if code is None:
            raise ValidationError({'code': "missing param"})

        device_id = self.request.data.get('device_id')
        if device_id is None:
            raise ValidationError({'device_id': "missing param"})

        device_secret = self.request.data.get('device_secret')
        if device_secret is None:
            raise ValidationError({'device_secret': "missing param"})

        # The code goes only to a device that holds this secret
        if not is_secret_of_device(client_ip, device_id, device_secret):
            raise ValidationError({'device_secret': "does not match the device"})

        push_message_for_device(
            client_ip,
            device_id,
            DeviceMessage.from_dict({
                'device_id': device_id,
                'type': 'verify_code',
                'data': {'code': code, 'secret': device_secret}})
        )

        return Response({'queued': True})


class NotificationTestMessageThrottle(UserRateThrottle):
    # A test message can be an SMS that the server's Twilio account pays for
    scope = 'notification_test_message'
    rate = '10/hour'


class NotificationSettingsViewSet(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet
):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = NotificationSettingSerializer

    def get_queryset(self):
        assert self.request.user.is_anonymous is False
        loaded = (plugin.name for plugin in handler.notification_plugins())
        return NotificationSetting.objects.filter(user=self.request.user, name__in=loaded)

    @action(detail=False, methods=['get', ])
    def available_plugins(self, request):
        loaded = {}
        for plugin in handler.notification_plugins():
            try:
                loaded[plugin.name] = {
                    'features': [
                        feature.name
                        for feature in plugin.instance.supported_features()
                    ],
                    'env_vars': plugin.instance.env_vars(),
                }
            except Exception:
                LOGGER.exception("could not get plugin details")

        return Response({"plugins": loaded})

    @action(detail=True, methods=['post', ], throttle_classes=[NotificationTestMessageThrottle])
    def send_test_message(self, request, pk):
        obj = self.get_object()
        try:
            handler.send_test_message(obj)
        except Exception as e:
            LOGGER.exception("cannot test message")
            return Response({"status": "error", "detail": str(e)}, status=418)
        return Response({"status": "sent"})


class PrinterEventViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet
):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = PrinterEventSerializer
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        return PrinterEvent.objects.filter(printer__user=self.request.user).order_by('-id')

    def list(self, request):
        queryset = self.get_queryset()

        filter_by_classes = request.GET.getlist('filter_by_classes[]', [])
        queryset = queryset.filter(event_class__in=filter_by_classes)

        filter_by_types = []
        for type_filter in request.GET.getlist('filter_by_types[]', []):
            if type_filter == 'ALERT':
                filter_by_types += [PrinterEvent.FAILURE_ALERTED, PrinterEvent.ALERT_MUTED, PrinterEvent.ALERT_UNMUTED,]
            elif type_filter == 'PAUSE_RESUME':
                filter_by_types += [PrinterEvent.PAUSED, PrinterEvent.RESUMED,]
            else:
                filter_by_types += [type_filter,]
        queryset = queryset.filter(event_type__in=filter_by_types)

        start = int(request.GET.get('start', '0'))
        limit = int(request.GET.get('limit', '12'))
        # The "right" way to do it is `queryset[start:start+limit]`. However, it slows down the query by 100x because of the "offset 12 limit 12" clause. Weird.
        # Maybe related to https://stackoverflow.com/questions/21385555/postgresql-query-very-slow-with-limit-1
        results = list(queryset)[start:start + limit]

        serializer = self.serializer_class(results, many=True)
        return Response(serializer.data)


class FirstLayerInspectionImageViewSet(
    mixins.ListModelMixin,
    mixins.UpdateModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet
):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    serializer_class = FirstLayerInspectionImageSerializer

    def get_queryset(self):
        queryset = FirstLayerInspectionImage.objects.filter(first_layer_inspection__print__user=self.request.user)
        print_id = self.request.GET.get('print_id', None)

        if print_id:
            queryset = queryset.filter(first_layer_inspection__print_id=print_id)

        return queryset


class ApiVersionView(APIView):
    permission_classes = (IsAuthenticated,)
    authentication_classes = (CsrfExemptSessionAuthentication, ScopedOAuth2Authentication)
    required_scopes = []  # in the API for apps: see ScopedOAuth2Authentication

    def get(self, request, format=None):
        return Response({'version': '1.0.0'})
