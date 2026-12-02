from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404


CLIENT_GROUP = "client"
DISPATCHER_GROUP = "dispatcher"


def role_required(group):
    def decorate(view):
        @login_required
        @wraps(view)
        def guarded(request, *args, **kwargs):
            if not request.user.groups.filter(name=group).exists():
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return guarded

    return decorate


def owned_or_404(queryset, user, **lookup):
    # Pass a queryset with the appropriate owner joins/locks for the operation.
    if not user.is_authenticated:
        raise Http404
    return get_object_or_404(queryset, owner_id=user.pk, **lookup)
