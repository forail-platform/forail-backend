"""What an event rule may pass to the template it launches.

A rule fires from an unauthenticated webhook and launches as the system,
so its own extra_vars used to reach the job whatever the template allowed.
They now get the treatment /launch/ gives a user's: accepted only if the
template prompts for variables or its survey asks for them.
"""

import json

import pytest

from forail.main.models import JobTemplate, Project
from forail.main.models.eda import EventLog, EventRule
from forail.main.models.unified_jobs import UnifiedJob
from forail.main.tasks import eda as eda_tasks

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_dispatch(mocker):
    mocker.patch.object(UnifiedJob, 'signal_start', return_value=True)


@pytest.fixture
def jt(organization):
    project = Project.objects.create(name='p', organization=organization, scm_type='git', scm_url='localhost')
    return JobTemplate.objects.create(name='restart', project=project, playbook='x.yml', extra_vars='target_hosts: web')


@pytest.fixture
def rule_and_event(organization):
    rule = EventRule.objects.create(name='r', organization=organization, webhook_path='r', actions=[], conditions=[])
    return rule, EventLog.objects.create(event_rule=rule, event_type='alert', event_guid='g1', payload={'a': 1})


def _launched_vars(jt, author_vars, rule_and_event):
    rule, event = rule_and_event
    job_id = eda_tasks._launch_job_template(jt.pk, author_vars, event, rule)
    return json.loads(UnifiedJob.objects.get(pk=job_id).get_real_instance().extra_vars)


def test_template_without_prompting_keeps_its_variables(jt, rule_and_event):
    got = _launched_vars(jt, {'target_hosts': 'all'}, rule_and_event)
    assert got['target_hosts'] == 'web'  # the template's own value, not the rule's
    assert got['forail_eda_event_type'] == 'alert'
    assert got['forail_eda_payload'] == {'a': 1}


def test_template_that_prompts_takes_the_rules_variables(jt, rule_and_event):
    jt.ask_variables_on_launch = True
    jt.save()
    assert _launched_vars(jt, {'target_hosts': 'db'}, rule_and_event)['target_hosts'] == 'db'


def test_survey_answers_are_accepted_and_others_dropped(jt, rule_and_event):
    jt.survey_enabled = True
    jt.survey_spec = {'name': '', 'description': '', 'spec': [
        {'type': 'text', 'variable': 'service', 'question_name': 'Service', 'required': False, 'default': ''},
    ]}
    jt.save()
    got = _launched_vars(jt, {'service': 'nginx', 'target_hosts': 'all'}, rule_and_event)
    assert got['service'] == 'nginx'
    assert got['target_hosts'] == 'web'
