from functools import wraps
import logging

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404


CLIENT_GROUP = "client"
DISPATCHER_GROUP = "dispatcher"
logger = logging.getLogger(__name__)


def role_required(group):
    def decorate(view):
        @login_required
        @wraps(view)
        def guarded(request, *args, **kwargs):
            if not request.user.groups.filter(name=group).exists():
                logger.warning("role_denied actor_id=%s object_id=%s required=%s",
                               request.user.pk, kwargs.get("pk"), group)
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return guarded

    return decorate


def owned_or_404(queryset, user, **lookup):
    # Pass a queryset with the appropriate owner joins/locks for the operation.
    if not user.is_authenticated:
        raise Http404
    try:
        return get_object_or_404(queryset, owner_id=user.pk, **lookup)
    except Http404:
        logger.warning("owner_denied actor_id=%s object_id=%s", user.pk, lookup.get("pk", lookup.get("rental__pk")))
        raise
