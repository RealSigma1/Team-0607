import logging
from datetime import timezone
from functools import wraps
from urllib.parse import urlencode

from django.db import DatabaseError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from .access import CLIENT_GROUP, DISPATCHER_GROUP, owned_or_404, role_required
from .booking_forms import DispatcherCancellationForm, IntervalForm, SearchForm
from .booking_services import BookingError, available_cars, cancel_booking, create_booking
from .models import AuditEvent, Booking, Car


logger = logging.getLogger(__name__)


def database_errors(view):
    @wraps(view)
    def guarded(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except DatabaseError:
            return HttpResponse("Операция временно недоступна. Повторите позже.", status=503,
                                content_type="text/plain; charset=utf-8")
    return guarded


@never_cache
@database_errors
@require_GET
@role_required(CLIENT_GROUP)
def search(request):
    form = SearchForm(request.GET if request.GET else None)
    context = {"form": form}
    status = 200
    if form.is_bound:
        if form.is_valid():
            try:
                cars = list(available_cars(**form.cleaned_data))
                query = urlencode({key: form.cleaned_data[key].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
                                   for key in ["start", "end"]})
                context["choices"] = [(car, reverse("booking-create", args=[car.pk]) + "?" + query) for car in cars]
            except BookingError as error:
                form.add_error(None, str(error))
                status = 400
            except DatabaseError:
                context["error"] = "Поиск временно недоступен. Повторите позже."
                status = 503
        else:
            logger.warning("booking_validation_denied action=search actor_id=%s", request.user.pk)
            status = 400
    return render(request, "fleet/booking_search.html", context, status=status)


@never_cache
@database_errors
@require_http_methods(["GET", "POST"])
@role_required(CLIENT_GROUP)
def create(request, pk):
    car = get_object_or_404(Car, pk=pk)
    form = IntervalForm(request.POST if request.method == "POST" else None, initial=request.GET)
    context = {"car": car, "form": form}
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                booking = create_booking(request.user, pk, **form.cleaned_data)
                return redirect("booking-detail", pk=booking.pk)
            except BookingError as error:
                context["error"] = str(error)
                status = 409
            except DatabaseError:
                context["error"] = "Операция временно недоступна. Повторите позже."
                status = 503
        else:
            logger.warning("booking_validation_denied actor_id=%s car_id=%s", request.user.pk, pk)
            status = 400
    return render(request, "fleet/booking_create.html", context, status=status)


@never_cache
@database_errors
@require_GET
@role_required(CLIENT_GROUP)
def detail(request, pk):
    booking = owned_or_404(Booking.objects.select_related("car"), request.user, pk=pk)
    cancellation = AuditEvent.objects.filter(booking=booking, action="dispatcher_cancel").order_by("-occurred_at").first()
    return render(request, "fleet/booking_detail.html", {"booking": booking, "cancellation": cancellation})


def cancellation(request, pk, dispatcher=False):
    booking = (get_object_or_404(Booking.objects.select_related("car"), pk=pk) if dispatcher else
               owned_or_404(Booking.objects.select_related("car"), request.user, pk=pk))
    form = DispatcherCancellationForm(request.POST if request.method == "POST" else None) if dispatcher else None
    context = {"booking": booking, "form": form, "dispatcher": dispatcher}
    status = 200
    if request.method == "POST":
        if form is None or form.is_valid():
            try:
                cancel_booking(request.user, pk, **(form.cleaned_data if form else {}))
                return redirect("dispatcher-bookings" if dispatcher else "my-bookings")
            except BookingError as error:
                context["error"] = str(error)
                status = 409
            except DatabaseError:
                context["error"] = "Операция временно недоступна. Повторите позже."
                status = 503
        else:
            logger.warning("booking_validation_denied action=dispatcher_cancel actor_id=%s booking_id=%s", request.user.pk, pk)
            status = 400
    return render(request, "fleet/booking_cancel.html", context, status=status)


@never_cache
@database_errors
@require_http_methods(["GET", "POST"])
@role_required(CLIENT_GROUP)
def cancel(request, pk):
    return cancellation(request, pk)


@never_cache
@database_errors
@require_http_methods(["GET", "POST"])
@role_required(DISPATCHER_GROUP)
def dispatcher_cancel(request, pk):
    return cancellation(request, pk, dispatcher=True)


@never_cache
@database_errors
@require_GET
@role_required(DISPATCHER_GROUP)
def dispatcher_bookings(request):
    bookings = Booking.objects.filter(status=Booking.Status.ACTIVE).select_related("car").order_by("start")
    return render(request, "fleet/dispatcher_bookings.html", {"bookings": bookings})
