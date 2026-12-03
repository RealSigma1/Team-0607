import logging
from datetime import timedelta

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm, UsernameField
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .access import DISPATCHER_GROUP, role_required
from .models import Car, LoginAttempt, Rental


logger = logging.getLogger(__name__)
FAILURE_LIMIT = 5
WINDOW = timedelta(minutes=10)


class SignInForm(AuthenticationForm):
    username = UsernameField(max_length=150)

    def clean(self):
        # Authentication is done under the attempt row lock in sign_in.
        return self.cleaned_data


def authenticate_with_limit(request, username, password):
    key = salted_hmac("drivepoint.login.attempt", username.casefold(), algorithm="sha256").hexdigest()
    with transaction.atomic():
        attempt, _ = LoginAttempt.objects.select_for_update().get_or_create(
            key=key, defaults={"window_started_at": timezone.now}
        )
        now = timezone.now()
        if now >= attempt.window_started_at + WINDOW:
            attempt.window_started_at = now
            attempt.failures = 0
            attempt.blocked_reported = False
        if attempt.failures >= FAILURE_LIMIT:
            if not attempt.blocked_reported:
                attempt.blocked_reported = True
                attempt.save(update_fields=["blocked_reported"])
                transaction.on_commit(lambda: logger.warning("login_attempt_blocked"))
            return None

        user = authenticate(request, username=username, password=password)
        if user is not None:
            attempt.delete()
            return user

        attempt.failures += 1
        attempt.save(update_fields=["window_started_at", "failures", "blocked_reported"])
        if attempt.failures == FAILURE_LIMIT:
            transaction.on_commit(lambda: logger.warning("login_failure_threshold_reached"))
        return None


@never_cache
@require_http_methods(["GET", "POST"])
def sign_in(request):
    if request.user.is_authenticated:
        return redirect("account")

    form = SignInForm(request, data=request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        user = authenticate_with_limit(request, form.cleaned_data["username"], form.cleaned_data["password"])
        if user is not None:
            login(request, user)
            return redirect("account")
        form.add_error(None, "Не удалось войти. Проверьте данные или попробуйте позже.")
    return render(request, "fleet/login.html", {"form": form})


@require_POST
@login_required
def sign_out(request):
    logout(request)
    return redirect("catalog")


@never_cache
@require_GET
@login_required
def account(request):
    dispatcher = request.user.groups.filter(name=DISPATCHER_GROUP).exists()
    return render(request, "fleet/account.html", {"dispatcher": dispatcher})


@never_cache
@require_GET
@role_required(DISPATCHER_GROUP)
def dispatcher(request):
    rentals = Rental.objects.filter(status=Rental.Status.INSPECTION).select_related("booking__car")
    cars = Car.objects.filter(status__in=[Car.Status.AVAILABLE, Car.Status.MAINTENANCE]).order_by("inventory_code")
    return render(request, "fleet/dispatcher.html", {"rentals": rentals, "cars": cars})
