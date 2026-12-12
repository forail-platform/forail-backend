"""
Self-Service Portal models for Forail.

ServiceCatalogItem wraps a JobTemplate or WorkflowJobTemplate with
portal-friendly metadata. ServiceRequest tracks an end-user's request
through its lifecycle (pending_approval -> approved/rejected ->
running -> successful/failed/canceled).
"""

import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django.utils.timezone import now

from forail.api.versioning import reverse
from forail.main.models.base import CommonModelNameNotUnique, CreatedModifiedModel
from forail.main.utils.encryption import decrypt_value, encrypt_value, get_encryption_key, is_encrypted

logger = logging.getLogger('forail.main.models.service_catalog')

__all__ = ['ServiceCatalogItem', 'ServiceRequest']


class ServiceCatalogItem(CommonModelNameNotUnique):
    """A curated portal entry that wraps an existing JT or WFJT."""

    class Meta:
        app_label = 'main'
        unique_together = ('organization', 'name')
        ordering = ('category', 'name')
        indexes = [
            models.Index(fields=['category']),
            models.Index(fields=['enabled']),
        ]

    organization = models.ForeignKey(
        'Organization',
        null=True,
        on_delete=models.CASCADE,
        related_name='service_catalog_items',
    )
    icon = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text=_('Lucide icon name shown in the portal card.'),
    )
    category = models.CharField(
        max_length=128,
        blank=True,
        default='',
        db_index=True,
    )
    tags = models.JSONField(
        default=list,
        blank=True,
        help_text=_('Free-form tags for filtering.'),
    )

    job_template = models.ForeignKey(
        'JobTemplate',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='service_catalog_items',
    )
    workflow_job_template = models.ForeignKey(
        'WorkflowJobTemplate',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='service_catalog_items',
    )

    requires_approval = models.BooleanField(default=False)
    approver_team = models.ForeignKey(
        'Team',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='approvable_service_catalog_items',
        help_text=_('Team allowed to approve requests. If null, falls back to org admins.'),
    )

    enabled = models.BooleanField(default=True)

    def clean(self):
        super().clean()
        if bool(self.job_template) == bool(self.workflow_job_template):
            raise ValidationError(
                _('Exactly one of job_template or workflow_job_template must be set.')
            )

    @property
    def underlying_template(self):
        return self.job_template or self.workflow_job_template

    @property
    def is_workflow(self):
        return self.workflow_job_template_id is not None

    def survey_password_variables(self):
        """Survey questions of type password on the underlying template."""
        tpl = self.underlying_template
        if tpl is None or not hasattr(tpl, 'survey_password_variables'):
            return []
        return tpl.survey_password_variables()

    def node_survey_password_variables(self):
        """{node key: [password variables]} for a workflow's node surveys.

        A node is addressed by its identifier, or by its id when it has none
        -- the keys launch_data hands the UI for node_survey_data.
        """
        if not self.is_workflow or self.workflow_job_template is None:
            return {}
        out = {}
        for node in self.workflow_job_template.workflow_job_template_nodes.filter(survey_enabled=True):
            names = [q.get('variable') for q in (node.survey_spec or {}).get('spec', []) if q.get('type') == 'password']
            if names:
                for key in {node.identifier, str(node.id)} - {None, ''}:
                    out[key] = names
        return out

    def get_absolute_url(self, request=None):
        return reverse('api:service_catalog_item_detail', kwargs={'pk': self.pk}, request=request)

    def __str__(self):
        return self.name


class ServiceRequest(CreatedModifiedModel):
    """A user's request to launch a catalog item, with optional approval."""

    STATUS_CHOICES = [
        ('pending_approval', _('Pending Approval')),
        ('approved', _('Approved')),
        ('rejected', _('Rejected')),
        ('running', _('Running')),
        ('successful', _('Successful')),
        ('failed', _('Failed')),
        ('canceled', _('Canceled')),
    ]

    TERMINAL_STATUSES = ('rejected', 'successful', 'failed', 'canceled')

    class Meta:
        app_label = 'main'
        ordering = ('-created',)
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['requested_by', '-created']),
            models.Index(fields=['catalog_item', '-created']),
        ]

    catalog_item = models.ForeignKey(
        ServiceCatalogItem,
        on_delete=models.CASCADE,
        related_name='requests',
    )
    requested_by = models.ForeignKey(
        'auth.User',
        null=True,
        on_delete=models.SET_NULL,
        related_name='service_requests',
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending_approval',
        db_index=True,
    )

    extra_vars = models.JSONField(default=dict, blank=True)
    node_survey_data = models.JSONField(default=dict, blank=True)
    justification = models.TextField(blank=True, default='')

    approved_by = models.ForeignKey(
        'auth.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='approved_service_requests',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default='')

    unified_job = models.ForeignKey(
        'UnifiedJob',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='service_requests',
    )

    def get_absolute_url(self, request=None):
        return reverse('api:service_request_detail', kwargs={'pk': self.pk}, request=request)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def submit(self):
        """Initial submission. Auto-approves and launches if no approval needed."""
        if self.catalog_item.requires_approval:
            self.status = 'pending_approval'
            self.save(update_fields=['status', 'modified'])
        else:
            # auto-approve and launch
            self.status = 'approved'
            self.approved_at = now()
            self.save(update_fields=['status', 'approved_at', 'modified'])
            self._launch()
        return self

    # ------------------------------------------------------------------
    # Who may see and act on a request
    # ------------------------------------------------------------------

    @classmethod
    def visible_to(cls, user, qs=None):
        """Requests ``user`` may read: their own, those they approve, and their organization's if they oversee it.

        A request holds the requester's answers. Until 2026-11 every member
        of the item's organization could read every request in it.
        """
        qs = cls.objects.all() if qs is None else qs
        if user.is_superuser or getattr(user, 'is_system_auditor', False):
            return qs
        from forail.main.models import Organization, Team

        # An org auditor reads everything in the organization in AWX; an
        # org admin administers it.
        overseen = Organization.accessible_pk_qs(user, 'auditor_role')
        teams = Team.objects.filter(member_role__members=user).values('pk')
        return qs.filter(
            Q(requested_by=user)
            | Q(catalog_item__organization__in=overseen)
            | Q(catalog_item__approver_team__in=teams)
        )

    def can_user_manage(self, user):
        """Withdraw or delete: the requester, an org admin, or a superuser."""
        if user.is_superuser or self.requested_by_id == user.pk:
            return True
        org = self.catalog_item.organization
        # `in admin_role`, not admin_role.members: an admin through a team
        # has no row of their own there.
        return org is not None and user in org.admin_role

    def can_user_approve(self, user):
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        team = self.catalog_item.approver_team
        if team is not None:
            # The named team's own members: `in team.member_role` would also
            # match every org admin, through the team's implicit parents,
            # and the item named a team precisely to narrow that.
            return team.member_role.members.filter(pk=user.pk).exists()
        org = self.catalog_item.organization
        if org is None:
            return False
        return user in org.admin_role

    def _check_decider(self, user, verb):
        if not self.can_user_approve(user):
            raise PermissionDenied(_('User is not allowed to %s this request.') % verb)
        # Four eyes: an approver who asks for something needs someone else
        # to sign it off. A superuser could launch the template anyway.
        if self.requested_by_id == user.pk and not user.is_superuser:
            raise PermissionDenied(_('A request cannot be decided by the user who made it.'))

    def approve(self, user):
        self._check_decider(user, 'approve')
        if self.status != 'pending_approval':
            raise ValidationError(_('Only pending requests can be approved.'))
        self.approved_by = user
        self.approved_at = now()
        self.status = 'approved'
        self.save(update_fields=['approved_by', 'approved_at', 'status', 'modified'])
        self._launch()
        return self

    def reject(self, user, reason=''):
        self._check_decider(user, 'reject')
        if self.status != 'pending_approval':
            raise ValidationError(_('Only pending requests can be rejected.'))
        self.approved_by = user
        self.approved_at = now()
        self.rejection_reason = reason or ''
        self.status = 'rejected'
        self.save(update_fields=[
            'approved_by', 'approved_at', 'rejection_reason', 'status', 'modified',
        ])
        return self

    # ------------------------------------------------------------------
    # Survey passwords
    # ------------------------------------------------------------------

    @staticmethod
    def _encrypt(values, names):
        out = dict(values or {})
        for var in names:
            value = out.get(var)
            if value in (None, ''):
                continue
            if is_encrypted(value):
                # Only this model encrypts. A value that arrives encrypted is
                # either garbage -- which made approve() crash with a 500 --
                # or a ciphertext lifted from somewhere else to be decrypted
                # into someone's job.
                raise ValidationError(_('Survey answer %s cannot be submitted already encrypted.') % var)
            out[var] = encrypt_value(str(value))
        return out

    @staticmethod
    def _decrypt(values, names, key_holder):
        out = dict(values or {})
        for var in names:
            if is_encrypted(out.get(var)):
                key_holder.setdefault('key', get_encryption_key('value', pk=None))
                out[var] = decrypt_value(key_holder['key'], out[var])
        return out

    def encrypt_survey_passwords(self):
        """Encrypt survey password answers before the request is stored.

        The request waits for an approver with the answers in it. They used
        to sit in the database in plaintext, and the API returned them to
        anyone who could read the request. Workflow node surveys included.
        """
        self.extra_vars = self._encrypt(self.extra_vars, self.catalog_item.survey_password_variables())
        nodes = self.catalog_item.node_survey_password_variables()
        if nodes and isinstance(self.node_survey_data, dict):
            self.node_survey_data = {
                node: self._encrypt(answers, nodes.get(str(node), [])) if isinstance(answers, dict) else answers
                for node, answers in self.node_survey_data.items()
            }

    def decrypted_extra_vars(self):
        return self._decrypt(self.extra_vars, self.catalog_item.survey_password_variables(), {})

    def decrypted_node_survey_data(self):
        nodes = self.catalog_item.node_survey_password_variables()
        if not nodes or not isinstance(self.node_survey_data, dict):
            return self.node_survey_data
        holder = {}
        return {
            node: self._decrypt(answers, nodes.get(str(node), []), holder) if isinstance(answers, dict) else answers
            for node, answers in self.node_survey_data.items()
        }

    def _launch(self):
        """Launch the underlying JT/WFJT and link the resulting UnifiedJob."""
        template = self.catalog_item.underlying_template
        if template is None:
            self.status = 'failed'
            self.save(update_fields=['status', 'modified'])
            return None

        kwargs = {
            'extra_vars': self.decrypted_extra_vars(),
            '_eager_fields': {'launch_type': 'manual', 'created_by': self.requested_by},
        }
        if self.catalog_item.is_workflow and self.node_survey_data:
            kwargs['node_survey_data'] = self.decrypted_node_survey_data()

        try:
            new_job = template.create_unified_job(**kwargs)
        except TypeError:
            # node_survey_data not supported on this template type
            kwargs.pop('node_survey_data', None)
            new_job = template.create_unified_job(**kwargs)

        if new_job is None:
            self.status = 'failed'
            self.save(update_fields=['status', 'modified'])
            return None

        self.unified_job = new_job
        self.status = 'running'
        self.save(update_fields=['unified_job', 'status', 'modified'])
        try:
            new_job.signal_start()
        except Exception:
            logger.exception('Failed to start unified job for service request %s', self.pk)
        return new_job

    def sync_status_from_job(self):
        """Called by the post-run signal hook to mirror UJ terminal status."""
        if self.status in self.TERMINAL_STATUSES:
            return
        if self.unified_job is None:
            return
        uj_status = self.unified_job.status
        mapping = {
            'successful': 'successful',
            'failed': 'failed',
            'error': 'failed',
            'canceled': 'canceled',
        }
        if uj_status in mapping:
            self.status = mapping[uj_status]
            self.save(update_fields=['status', 'modified'])

    def __str__(self):
        return f'ServiceRequest #{self.pk} [{self.status}] {self.catalog_item_id}'


# ----------------------------------------------------------------------
# Status propagation: when a UnifiedJob enters a terminal state, mirror
# it onto any linked ServiceRequest. Connected via post_save so both
# regular jobs and workflow jobs are covered without touching task code.
# ----------------------------------------------------------------------

from django.db.models.signals import post_save  # noqa: E402
from django.dispatch import receiver  # noqa: E402


@receiver(post_save, sender=None)
def _service_request_sync_on_uj_save(sender, instance, **kwargs):  # pragma: no cover - signal
    if sender is None:
        return
    # Only react to UnifiedJob subclasses
    try:
        from forail.main.models.unified_jobs import UnifiedJob
    except Exception:
        return
    if not isinstance(instance, UnifiedJob):
        return
    if instance.status not in ('successful', 'failed', 'error', 'canceled'):
        return
    try:
        for sr in ServiceRequest.objects.filter(unified_job=instance).exclude(status__in=ServiceRequest.TERMINAL_STATUSES):
            sr.sync_status_from_job()
    except Exception:
        logger.exception('Failed to sync service request status from UJ %s', getattr(instance, 'pk', None))


# Connect the receiver to the generic post_save and filter inside the handler.
post_save.connect(_service_request_sync_on_uj_save)
