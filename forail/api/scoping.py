"""Visibility for records that Forail attaches to a job.

Scan results and policy decisions are written when a job launches, and
both quote it: a scan result quotes the project's files, a policy decision
carries the launch's extra_vars as its OPA input. In AWX a job and its
output are visible to whoever can read its template, so these follow the
job. A record whose launch was blocked has no job and follows the
template instead.
"""

from django.db.models import Q

from forail.main.models import UnifiedJob, UnifiedJobTemplate


def job_scoped(qs, user):
    if user.is_superuser or getattr(user, 'is_system_auditor', False):
        return qs
    jobs = user.get_queryset(UnifiedJob).values('pk')
    templates = UnifiedJobTemplate.accessible_pk_qs(user, 'read_role')
    return qs.filter(Q(unified_job__in=jobs) | Q(unified_job__isnull=True, unified_job_template__in=templates))
