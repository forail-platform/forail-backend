# Copyright (c) 2015 Ansible, Inc.
# All Rights Reserved.

# Python
import logging

# Django
from django.conf import settings
from django.utils.encoding import smart_str

# Django REST Framework
from rest_framework import authentication, exceptions

# Django-OAuth-Toolkit
from oauth2_provider.contrib.rest_framework import OAuth2Authentication

logger = logging.getLogger('forail.api.authentication')


class LoggedBasicAuthentication(authentication.BasicAuthentication):
    def authenticate(self, request):
        if not settings.AUTH_BASIC_ENABLED:
            return
        ret = super(LoggedBasicAuthentication, self).authenticate(request)
        if ret and ret[0] is not None:
            # A password alone is what an organization that requires a
            # security key has ruled out. The MFA middleware only ever sees
            # session logins -- Basic auth is resolved here, inside DRF -- so
            # this was a way around it. Automation should use an OAuth2
            # token, created from a session that completed the challenge.
            from forail.main.models.webauthn import webauthn_required_for

            if webauthn_required_for(ret[0]):
                logger.warning('Basic authentication refused for %s: an organization requires a security key', ret[0].username)
                raise exceptions.AuthenticationFailed(
                    'Your organization requires a security key; Basic authentication is not accepted. Use an OAuth2 token.'
                )
        if ret:
            username = ret[0].username if ret[0] else '<none>'
            logger.info(smart_str(u"User {} performed a {} to {} through the API".format(username, request.method, request.path)))
        return ret

    def authenticate_header(self, request):
        if not settings.AUTH_BASIC_ENABLED:
            return
        return super(LoggedBasicAuthentication, self).authenticate_header(request)


class SessionAuthentication(authentication.SessionAuthentication):
    def authenticate_header(self, request):
        return 'Session'


class LoggedOAuth2Authentication(OAuth2Authentication):
    def authenticate(self, request):
        ret = super(LoggedOAuth2Authentication, self).authenticate(request)
        if ret:
            user, token = ret
            username = user.username if user else '<none>'
            logger.info(
                smart_str(u"User {} performed a {} to {} through the API using OAuth 2 token {}.".format(username, request.method, request.path, token.pk))
            )
            setattr(user, 'oauth_scopes', [x for x in token.scope.split() if x])
        return ret
