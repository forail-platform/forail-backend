"""IaC Scanner API views."""

import logging

from django.db.models import Q

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from forail.api.query_params import date_param
from forail.api.generics import (
    ListCreateAPIView,
    RetrieveUpdateDestroyAPIView,
    ListAPIView,
    RetrieveAPIView,
    APIView,
)
from forail.api.serializers.scanner import (
    ScannerSerializer,
    ScannerListSerializer,
    ScanResultSerializer,
    ScanResultListSerializer,
)
from forail.main.models import UnifiedJob, UnifiedJobTemplate
from forail.main.models.scanner import Scanner, ScanResult

logger = logging.getLogger('forail.api.views.scanner')


def _org_filtered(qs, user, org_field='organization_id'):
    if user.is_superuser or getattr(user, 'is_system_auditor', False):
        return qs
    user_org_ids = user.organizations.values_list('id', flat=True)
    return qs.filter(Q(**{f'{org_field}__in': user_org_ids}) | Q(**{f'{org_field}__isnull': True}))


def _results_filtered(qs, user):
    """Scan results follow the job they scanned, as job output does in AWX.

    Findings and raw output quote the project's files. Until 2026-11 any
    member of the organization could read them, and a result with no
    organization was visible to everyone. A result whose launch the scanner
    blocked has no job; it follows the template instead.
    """
    if user.is_superuser or getattr(user, 'is_system_auditor', False):
        return qs
    jobs = user.get_queryset(UnifiedJob).values('pk')
    templates = UnifiedJobTemplate.accessible_pk_qs(user, 'read_role')
    return qs.filter(Q(unified_job__in=jobs) | Q(unified_job__isnull=True, unified_job_template__in=templates))


class ScannerList(ListCreateAPIView):
    # Read by get_queryset, not model fields: keep the generic filter off them.
    rest_filters_reserved_names = ('applies_to',)
    model = Scanner
    ordering = ('name',)

    def get_serializer_class(self):
        if self.request.method == 'GET':
            return ScannerListSerializer
        return ScannerSerializer

    def get_queryset(self):
        qs = self.request.user.get_queryset(Scanner)
        params = self.request.query_params
        if params.get('enabled') is not None:
            v = params['enabled'].lower()
            if v in ('true', '1'):
                qs = qs.filter(enabled=True)
            elif v in ('false', '0'):
                qs = qs.filter(enabled=False)
        if params.get('search'):
            qs = qs.filter(name__icontains=params['search'])
        if params.get('organization'):
            qs = qs.filter(organization_id=params['organization'])
        if params.get('tool'):
            qs = qs.filter(tool=params['tool'])
        if params.get('applies_to'):
            qs = qs.filter(applies_to__contains=[params['applies_to']])
        return qs


class ScannerDetail(RetrieveUpdateDestroyAPIView):
    model = Scanner
    # No get_queryset: the full set, so an object outside the user's
    # organizations is a 403 from the access check, as in the AWX views.
    serializer_class = ScannerSerializer

class ScannerToggle(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        action = self.kwargs.get('action')
        try:
            scanner = _org_filtered(Scanner.objects.all(), request.user).get(pk=self.kwargs['pk'])
        except Scanner.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if not request.user.can_access(Scanner, 'change', scanner, {'enabled': action == 'enable'}):
            raise PermissionDenied
        scanner.enabled = (action == 'enable')
        scanner.save(update_fields=['enabled', 'modified'])
        return Response({'enabled': scanner.enabled})


class ScanResultList(ListAPIView):
    # Read by get_queryset, not model fields: keep the generic filter off them.
    rest_filters_reserved_names = ('since',)
    model = ScanResult
    permission_classes = [IsAuthenticated]
    ordering = ('-created',)

    def get_serializer_class(self):
        return ScanResultListSerializer

    def get_queryset(self):
        qs = ScanResult.objects.select_related('scanner', 'unified_job', 'triggered_by').all()
        qs = _results_filtered(qs, self.request.user)
        params = self.request.query_params
        if params.get('status'):
            qs = qs.filter(status=params['status'])
        if params.get('scanner'):
            qs = qs.filter(scanner_id=params['scanner'])
        if params.get('unified_job'):
            qs = qs.filter(unified_job_id=params['unified_job'])
        since = date_param(params, 'since')
        if since:
            qs = qs.filter(created__gte=since)
        return qs


class ScanResultDetail(RetrieveAPIView):
    model = ScanResult
    serializer_class = ScanResultSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return _results_filtered(
            ScanResult.objects.prefetch_related('findings').all(),
            self.request.user,
        )
