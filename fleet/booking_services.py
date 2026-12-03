"""Booking operations share the Car lock with the rental lifecycle (D-02)."""
import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .access import CLIENT_GROUP, DISPATCHER_GROUP, owned_or_404
from .models import AuditEvent, Booking, Car
from .rental_services import require_role


logger = logging.getLogger(__name__)
RESERVING_STATUSES = [Booking.Status.ACTIVE, Booking.Status.USED]


class BookingError(Exception):
    pass


def validate_interval(start, end, now=None):
    if (not isinstance(start, datetime) or not isinstance(end, datetime)
            or timezone.is_naive(start) or timezone.is_naive(end)):
        raise BookingError("Укажите начало и окончание с часовым поясом.")
    if start <= (now if now is not None else timezone.now()):
        raise BookingError("Начало бронирования должно быть в будущем.")
    if not start < end <= start + timedelta(hours=24):
        raise BookingError("Окончание должно быть позже начала; длительность — не более 24 часов.")


def overlaps(start, end):
    return Booking.objects.filter(status__in=RESERVING_STATUSES, start__lt=end, end__gt=start)


def available_cars(start, end, q=""):
    validate_interval(start, end)
    return Car.objects.filter(status=Car.Status.AVAILABLE, name__icontains=q).exclude(
        pk__in=overlaps(start, end).values("car_id")).order_by("inventory_code")


def record(actor, booking, action, before, car, reason=""):
    AuditEvent.objects.create(
        actor=actor, booking=booking, action=action, before=before,
        after={"booking": booking.status, "car": car.status}, reason=reason)


def create_booking(actor, car_id, start, end):
    require_role(actor, CLIENT_GROUP)
    try:
        with transaction.atomic():
            car = get_object_or_404(Car.objects.select_for_update(), pk=car_id)
            validate_interval(start, end, now=timezone.now())
            if car.status != Car.Status.AVAILABLE or overlaps(start, end).filter(car=car).exists():
                raise BookingError("Автомобиль уже недоступен на этот интервал. Повторите поиск.")
            booking = Booking.objects.create(owner=actor, car=car, start=start, end=end)
            record(actor, booking, "book", {"booking": None, "car": car.status}, car)
            return booking
    except BookingError:
        logger.warning("booking_denied action=create actor_id=%s car_id=%s", actor.pk, car_id)
        raise


def cancel_booking(actor, booking_id, reason=""):
    dispatcher = actor.is_authenticated and actor.groups.filter(name=DISPATCHER_GROUP).exists()
    require_role(actor, DISPATCHER_GROUP if dispatcher else CLIENT_GROUP)
    lookup = Booking.objects.all()
    initial = get_object_or_404(lookup, pk=booking_id) if dispatcher else owned_or_404(lookup, actor, pk=booking_id)
    try:
        with transaction.atomic():
            car = Car.objects.select_for_update().get(pk=initial.car_id)
            booking = (get_object_or_404(Booking, pk=booking_id) if dispatcher
                       else owned_or_404(Booking.objects.all(), actor, pk=booking_id))
            if booking.status != Booking.Status.ACTIVE:
                raise BookingError("Отменить можно только активное бронирование.")
            if dispatcher and (not isinstance(reason, str) or not reason.strip() or len(reason) > 500):
                raise BookingError("Укажите причину служебной отмены (до 500 символов).")
            before = {"booking": booking.status, "car": car.status}
            booking.status = Booking.Status.CANCELLED
            booking.save(update_fields=["status"])
            record(actor, booking, "dispatcher_cancel" if dispatcher else "cancel", before, car,
                   reason.strip() if dispatcher else "")
            return booking
    except BookingError:
        logger.warning("booking_denied action=cancel actor_id=%s booking_id=%s", actor.pk, booking_id)
        raise
