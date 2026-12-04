import logging

from django import forms
from django.db import DatabaseError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from .access import CLIENT_GROUP, DISPATCHER_GROUP, owned_or_404, role_required
from .models import Booking, Car, Rental
from .rental_forms import InspectionForm, ReturnForm
from .rental_services import TransitionError, change_car_status, confirm_return, return_rental, start_rental


logger = logging.getLogger(__name__)


def perform(request, service, object_id, context, template, **values):
    try:
        rental = service(request.user, object_id, **values)
    except TransitionError as error:
        context["error"] = str(error)
        return render(request, template, context, status=409)
    except DatabaseError:
        context["error"] = "Операция временно недоступна. Повторите позже."
        return render(request, template, context, status=503)
    return redirect("rental-detail", pk=rental.pk)


@never_cache
@require_GET
@role_required(CLIENT_GROUP)
def my_bookings(request):
    bookings = Booking.objects.filter(owner=request.user).select_related("car").order_by("-start")
    return render(request, "fleet/bookings.html", {"bookings": bookings})


@never_cache
@require_http_methods(["GET", "POST"])
@role_required(CLIENT_GROUP)
def rental_start(request, pk):
    booking = owned_or_404(Booking.objects.select_related("car"), request.user, pk=pk)
    context = {"booking": booking}
    if request.method == "POST":
        return perform(request, start_rental, pk, context, "fleet/rental_start.html")
    return render(request, "fleet/rental_start.html", context)


def visible_rental(request, pk):
    if request.user.groups.filter(name=DISPATCHER_GROUP).exists():
        return get_object_or_404(Rental.objects.select_related("booking__car"), pk=pk)
    booking = owned_or_404(Booking.objects.all(), request.user, rental__pk=pk)
    return get_object_or_404(Rental.objects.select_related("booking__car"), booking=booking)


@never_cache
@require_GET
def rental_detail(request, pk):
    if not request.user.is_authenticated:
        return redirect("login")
    if not request.user.groups.filter(name__in=[CLIENT_GROUP, DISPATCHER_GROUP]).exists():
        raise Http404
    rental = visible_rental(request, pk)
    return render(request, "fleet/rental_detail.html", {
        "rental": rental,
        "is_dispatcher": request.user.groups.filter(name=DISPATCHER_GROUP).exists(),
    })


@never_cache
@require_http_methods(["GET", "POST"])
@role_required(CLIENT_GROUP)
def rental_return(request, pk):
    booking = owned_or_404(Booking.objects.all(), request.user, rental__pk=pk)
    rental = get_object_or_404(Rental, booking=booking)
    form = ReturnForm(request.POST if request.method == "POST" else None)
    context = {"rental": rental, "form": form, "title": "Завершить аренду"}
    if request.method == "POST":
        if form.is_valid():
            return perform(request, return_rental, pk, context, "fleet/rental_form.html", **form.cleaned_data)
        logger.warning("rental_validation_denied action=return actor_id=%s object_id=%s", request.user.pk, pk)
        return render(request, "fleet/rental_form.html", context, status=400)
    return render(request, "fleet/rental_form.html", context)


@never_cache
@require_http_methods(["GET", "POST"])
@role_required(DISPATCHER_GROUP)
def rental_confirm(request, pk):
    rental = get_object_or_404(Rental, pk=pk)
    form = InspectionForm(request.POST if request.method == "POST" else None)
    context = {"rental": rental, "form": form, "title": "Подтвердить возврат"}
    if request.method == "POST":
        if form.is_valid():
            return perform(request, confirm_return, pk, context, "fleet/rental_form.html", **form.cleaned_data)
        logger.warning("rental_validation_denied action=confirm actor_id=%s object_id=%s", request.user.pk, pk)
        return render(request, "fleet/rental_form.html", context, status=400)
    return render(request, "fleet/rental_form.html", context)


class CarStatusForm(forms.Form):
    status = forms.ChoiceField(label="Новое состояние", choices=[
        (status, status.label) for status in (Car.Status.AVAILABLE, Car.Status.MAINTENANCE, Car.Status.RETIRED)
    ])
    reason = forms.CharField(label="Причина", max_length=500, widget=forms.Textarea)


@never_cache
@require_http_methods(["GET", "POST"])
@role_required(DISPATCHER_GROUP)
def car_status(request, pk):
    car = get_object_or_404(Car, pk=pk)
    form = CarStatusForm(request.POST if request.method == "POST" else None)
    context = {"car": car, "form": form}
    template = "fleet/car_status.html"
    if request.method == "GET":
        return render(request, template, context)
    if not form.is_valid():
        logger.warning("car_status_validation_denied actor_id=%s object_id=%s", request.user.pk, pk)
        return render(request, template, context, status=400)
    try:
        change_car_status(request.user, pk, **form.cleaned_data)
    except TransitionError as error:
        context["error"] = str(error)
        return render(request, template, context, status=409)
    except DatabaseError:
        context["error"] = "Операция временно недоступна."
        return render(request, template, context, status=503)
    return redirect("dispatcher")
