"""EDA (Event-Driven Automation) API views."""

import ipaddress
import logging
from datetime import timedelta
from hashlib import sha1

from django.conf import settings
from django.db.models import Q
from django.utils.timezone import now

from django.utils.encoding import force_bytes
from django.views.decorators.csrf import csrf_exempt

from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from forail.api.query_params import date_param, id_param
from forail.api.generics import ListCreateAPIView, RetrieveUpdateDestroyAPIView, ListAPIView, RetrieveAPIView, APIView
from forail.api.serializers.eda import (
    EventRuleSerializer,
    EventRuleListSerializer,
    EventLogSerializer,
    EventLogListSerializer,
    OutboundWebhookSerializer,
)
from forail.main.models import Organization
from forail.main.models.eda import EventRule, EventLog, OutboundWebhook

logger = logging.getLogger('forail.api.views.eda')


# ---------------------------------------------------------------------------
# EventRule CRUD
# ---------------------------------------------------------------------------

class EventRuleList(ListCreateAPIView):
    model = EventRule
    ordering = ('name',)

    def get_serializer_class(self):
        if self.request.method == 'GET':
            return EventRuleListSerializer
        return EventRuleSerializer

    def get_queryset(self):
        qs = self.request.user.get_queryset(EventRule)

        params = self.request.query_params
        if params.get('organization'):
            qs = qs.filter(organization_id=id_param(params, 'organization'))
        if params.get('source_type'):
            qs = qs.filter(source_type=params['source_type'])
        if params.get('enabled') is not None:
            enabled_val = params['enabled'].lower()
            if enabled_val in ('true', '1'):
                qs = qs.filter(enabled=True)
            elif enabled_val in ('false', '0'):
                qs = qs.filter(enabled=False)
        if params.get('search'):
            qs = qs.filter(name__icontains=params['search'])
        return qs


class EventRuleDetail(RetrieveUpdateDestroyAPIView):
    model = EventRule
    # No get_queryset: the full set, so an object outside the user's
    # organizations is a 403 from the access check, as in the AWX views.
    serializer_class = EventRuleSerializer

class EventRuleWebhookKey(APIView):
    """Get or rotate the webhook key for an EventRule."""
    permission_classes = [IsAuthenticated]
    key_model = EventRule

    def get_object(self):
        pk = self.kwargs['pk']
        try:
            obj = self.key_model.objects.get(pk=pk)
        except self.key_model.DoesNotExist:
            raise PermissionDenied
        # The key authenticates inbound webhooks: reading it is as good as
        # being able to fire the rule. Admins only -- not every member, and
        # not a system auditor.
        if not self.request.user.can_access(self.key_model, 'change', obj, None):
            raise PermissionDenied
        return obj

    def get(self, request, *args, **kwargs):
        obj = self.get_object()
        return Response({'webhook_key': obj.webhook_key})

    def post(self, request, *args, **kwargs):
        obj = self.get_object()
        obj.rotate_webhook_key()
        obj.save(update_fields=['webhook_key'])
        return Response({'webhook_key': obj.webhook_key}, status=status.HTTP_201_CREATED)


class EventRuleEventLogList(ListAPIView):
    """List event logs for a specific rule."""
    serializer_class = EventLogListSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        rule_pk = self.kwargs['pk']
        qs = EventLog.objects.filter(event_rule_id=rule_pk)
        user = self.request.user
        if not (user.is_superuser or getattr(user, 'is_system_auditor', False)):
            user_org_ids = user.organizations.values_list('id', flat=True)
            qs = qs.filter(organization_id__in=user_org_ids)
        return qs.order_by('-created')


class EventRuleTest(APIView):
    """Dry-run: evaluate conditions against a sample payload without firing actions."""
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        pk = self.kwargs['pk']
        try:
            rule = EventRule.objects.get(pk=pk)
        except EventRule.DoesNotExist:
            raise PermissionDenied
        if not request.user.can_access(EventRule, 'read', rule):
            raise PermissionDenied

        payload = request.data.get('payload', {})
        headers = request.data.get('headers', {})

        from forail.main.tasks.eda import _evaluate_conditions
        matched, results = _evaluate_conditions(rule.conditions, payload, headers)

        return Response({
            'matched': matched,
            'condition_results': results,
            'would_fire': matched and not rule.is_throttled(),
            'actions': rule.actions,
        })


class EventRuleToggle(APIView):
    """Enable or disable an EventRule."""
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        pk = self.kwargs['pk']
        action = self.kwargs.get('action')

        try:
            rule = EventRule.objects.get(pk=pk)
        except EventRule.DoesNotExist:
            raise PermissionDenied
        if not request.user.can_access(EventRule, 'change', rule, {'enabled': action == 'enable'}):
            raise PermissionDenied

        rule.enabled = (action == 'enable')
        rule.save(update_fields=['enabled'])

        return Response({'enabled': rule.enabled})


# ---------------------------------------------------------------------------
# EventLog (read-only)
# ---------------------------------------------------------------------------

class EventLogList(ListAPIView):
    model = EventLog
    permission_classes = [IsAuthenticated]
    ordering = ('-created',)

    def get_serializer_class(self):
        return EventLogListSerializer

    def get_queryset(self):
        qs = EventLog.objects.all()
        user = self.request.user
        if not (user.is_superuser or getattr(user, 'is_system_auditor', False)):
            user_org_ids = user.organizations.values_list('id', flat=True)
            qs = qs.filter(organization_id__in=user_org_ids)

        params = self.request.query_params
        if params.get('event_rule'):
            qs = qs.filter(event_rule_id=id_param(params, 'event_rule'))
        if params.get('status'):
            qs = qs.filter(status=params['status'])
        if params.get('source_type'):
            qs = qs.filter(source_type=params['source_type'])
        created_from = date_param(params, 'created__gte')
        if created_from:
            qs = qs.filter(created__gte=created_from)
        created_to = date_param(params, 'created__lte')
        if created_to:
            qs = qs.filter(created__lte=created_to)
        if params.get('search'):
            qs = qs.filter(event_rule_name__icontains=params['search'])
        return qs


class EventLogDetail(RetrieveAPIView):
    """One event with its payload and headers.

    The payload is whatever the sender posted -- a GitHub push, an alert
    with its labels and annotations -- so the detail is for the people who
    oversee the organization: its admins and auditors. Members still see
    the list, which carries no payload.
    """
    model = EventLog
    serializer_class = EventLogSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = EventLog.objects.all()
        user = self.request.user
        if not (user.is_superuser or getattr(user, 'is_system_auditor', False)):
            qs = qs.filter(organization_id__in=Organization.accessible_pk_qs(user, 'auditor_role'))
        return qs


# ---------------------------------------------------------------------------
# OutboundWebhook CRUD
# ---------------------------------------------------------------------------

class OutboundWebhookList(ListCreateAPIView):
    model = OutboundWebhook
    serializer_class = OutboundWebhookSerializer
    ordering = ('name',)

    def get_queryset(self):
        qs = self.request.user.get_queryset(OutboundWebhook)

        params = self.request.query_params
        if params.get('organization'):
            qs = qs.filter(organization_id=id_param(params, 'organization'))
        if params.get('search'):
            qs = qs.filter(name__icontains=params['search'])
        return qs


class OutboundWebhookDetail(RetrieveUpdateDestroyAPIView):
    model = OutboundWebhook
    # No get_queryset: the full set, so an object outside the user's
    # organizations is a 403 from the access check, as in the AWX views.
    serializer_class = OutboundWebhookSerializer

class OutboundWebhookKey(EventRuleWebhookKey):
    """Get or rotate the key an outbound webhook signs its payloads with.

    Every send carries X-Forail-Signature: sha256=HMAC(key, body), and the
    key was generated on save -- but no endpoint returned it, so no
    receiver could check a signature and the signing protected nothing.
    Same rules as an event rule's key: the organization's admins only.
    """

    key_model = OutboundWebhook


class OutboundWebhookTest(APIView):
    """Send a test payload to the outbound webhook URL."""
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        pk = self.kwargs['pk']
        try:
            webhook = OutboundWebhook.objects.get(pk=pk)
        except OutboundWebhook.DoesNotExist:
            raise PermissionDenied
        # Sends a request from the platform to the webhook's URL; checked by
        # pk alone, any user could make the platform call any configured URL.
        if not request.user.can_access(OutboundWebhook, 'change', webhook, None):
            raise PermissionDenied

        from forail.main.tasks.eda import send_outbound_webhook

        test_data = {
            'event_type': 'test',
            'timestamp': str(__import__('django.utils.timezone', fromlist=['now']).now()),
            'job': {
                'id': 0,
                'name': 'Test Job',
                'status': 'successful',
                'type': 'Job',
            },
            'message': 'This is a test webhook from Forail EDA.',
        }

        send_outbound_webhook.delay(webhook.pk, test_data)

        return Response({'message': 'Test webhook queued for delivery.'})


# ---------------------------------------------------------------------------
# Public webhook receiver (no auth required)
# ---------------------------------------------------------------------------

MAX_WEBHOOK_BYTES = 1_048_576
# How long a queued, not yet evaluated copy of an event blocks redeliveries.
RECEIVED_DEDUP_SECONDS = 600
MAX_HEADER_CHARS = 256
SIGNATURE_HEADERS = (
    'HTTP_X_HUB_SIGNATURE', 'HTTP_X_HUB_SIGNATURE_256',
    'HTTP_X_GITLAB_TOKEN', 'HTTP_X_GITLAB_EVENT',
    'HTTP_X_GITHUB_EVENT', 'HTTP_X_GITHUB_DELIVERY',
    'HTTP_X_FORAIL_SIGNATURE', 'CONTENT_TYPE',
    'HTTP_X_REQUEST_ID',
)
SECRET_HEADERS = {'X-Gitlab-Token'}


def _header_name(meta_key):
    return meta_key.replace('HTTP_', '').replace('_', '-').title()


def _source_ip(request):
    """The caller's address, by the platform's REMOTE_HOST_HEADERS, if it is one.

    The receiver used to trust the first X-Forwarded-For entry, which the
    caller writes: any string, so a recorded IP meant nothing -- and one
    that was not an address made the insert fail with a 500.
    """
    for key in getattr(settings, 'REMOTE_HOST_HEADERS', ['REMOTE_ADDR']):
        for candidate in str(request.META.get(key, '')).split(','):
            candidate = candidate.strip()
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
    return None

class EDAWebhookReceiver(APIView):
    """
    Public endpoint that receives inbound webhooks and dispatches them
    to the EDA rule engine for evaluation.

    URL: /api/v2/eda_webhooks/<webhook_path>/
    Method: POST
    Auth: None (signature verified via HMAC)
    """
    permission_classes = (AllowAny,)
    authentication_classes = ()

    @csrf_exempt
    def post(self, request, *args, **kwargs):
        webhook_path = self.kwargs.get('webhook_path', '')

        # Look up the rule
        try:
            rule = EventRule.objects.select_related('organization').get(
                webhook_path=webhook_path,
                enabled=True,
            )
        except EventRule.DoesNotExist:
            raise PermissionDenied

        # Size first: everything below, including the failure log, would
        # otherwise read and store whatever an anonymous caller sends.
        body = request.body
        if len(body) > MAX_WEBHOOK_BYTES:
            return Response(
                {'error': 'Payload too large (max 1MB).'},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        headers_for_check = {}
        for key in SIGNATURE_HEADERS:
            if key in request.META:
                headers_for_check[_header_name(key)] = request.META[key]
        # What is kept on the event log: never the GitLab token, which is the
        # rule's webhook key in plain text, and never an unbounded value.
        relevant_headers = {
            name: str(value)[:MAX_HEADER_CHARS] for name, value in headers_for_check.items() if name not in SECRET_HEADERS
        }
        source_ip = _source_ip(request)

        # Verify signature
        try:
            rule.check_signature(body, headers_for_check)
        except ValueError as e:
            # Record the attempt, not what the caller sent: anyone who knows
            # the path can post here, and each failure used to store the
            # whole body.
            EventLog.objects.create(
                event_rule=rule,
                source_ip=source_ip,
                payload={},
                headers=relevant_headers,
                status='signature_failed',
                error_detail=str(e)[:200],
            )
            raise PermissionDenied

        # Every source this receiver understands sends a JSON object; a list
        # or a string used to crash the field lookups below.
        if not isinstance(request.data, dict):
            return Response({'error': 'Payload must be a JSON object.'}, status=status.HTTP_400_BAD_REQUEST)

        # Extract event type and GUID based on source type
        event_type = self._extract_event_type(request, rule.source_type)
        event_guid = self._extract_event_guid(request, rule.source_type, body)

        # Compared as it will be stored: a GUID longer than the column used
        # never matched its own truncated copy.
        event_type = event_type[:128]
        event_guid = event_guid[:256]

        # Deduplication. 'received' counts too -- a redelivery that arrives
        # while the first copy is still queued used to fire twice -- but
        # only while it is fresh: if the dispatch was lost, the copy stays
        # 'received' for good and would have swallowed every redelivery.
        if event_guid and EventLog.objects.filter(
            Q(status__in=['matched', 'action_fired']) | Q(status='received', created__gte=now() - timedelta(seconds=RECEIVED_DEDUP_SECONDS)),
            event_rule=rule,
            event_guid=event_guid,
        ).exists():
            return Response(
                {'message': 'Event previously received.'},
                status=status.HTTP_202_ACCEPTED,
            )

        # Create event log
        event_log = EventLog.objects.create(
            event_rule=rule,
            source_ip=source_ip,
            event_type=event_type,
            event_guid=event_guid,
            payload=request.data,
            headers=relevant_headers,
            status='received',
        )

        # Dispatch to Celery for async evaluation
        from forail.main.tasks.eda import evaluate_event_rule
        evaluate_event_rule.delay(event_log.pk)

        return Response(
            {'message': 'Event received and queued for processing.'},
            status=status.HTTP_202_ACCEPTED,
        )

    def _extract_event_type(self, request, source_type):
        if source_type == 'webhook_github':
            return request.META.get('HTTP_X_GITHUB_EVENT', '')
        elif source_type == 'webhook_gitlab':
            return request.META.get('HTTP_X_GITLAB_EVENT', '')
        elif source_type == 'alertmanager':
            return str(request.data.get('status', 'alert'))
        elif source_type == 'pagerduty':
            messages = request.data.get('messages', []) if hasattr(request, 'data') else []
            if messages and isinstance(messages, list) and isinstance(messages[0], dict):
                return str(messages[0].get('event', ''))
            return ''
        return str(request.data.get('event_type', ''))

    def _extract_event_guid(self, request, source_type, body):
        if source_type == 'webhook_github':
            return request.META.get('HTTP_X_GITHUB_DELIVERY', '')
        elif source_type == 'webhook_gitlab':
            # GitLab doesn't provide a GUID, generate from body hash
            h = sha1()
            h.update(force_bytes(body))
            return h.hexdigest()
        elif source_type in ('alertmanager', 'pagerduty', 'datadog', 'cloudwatch'):
            return request.META.get('HTTP_X_REQUEST_ID', '')
        return request.META.get('HTTP_X_REQUEST_ID', '') or str(request.data.get('event_id', ''))
