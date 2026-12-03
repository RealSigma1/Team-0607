"""M3 lifecycle. Every writer locks Car first, as required by D-02."""
import logging
from functools import wraps

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from .access import CLIENT_GROUP, DISPATCHER_GROUP, owned_or_404
from .models import AuditEvent, Booking, Car, Rental


logger = logging.getLogger(__name__)


class TransitionError(Exception):
    pass


def operation(function):
    @wraps(function)
    def run(actor, object_id, *args, **kwargs):
        try:
            with transaction.atomic():
                return function(actor, object_id, *args, **kwargs)
        except (TransitionError, PermissionDenied, Http404):
            # Outside the rolled back transaction; no user supplied text/secrets.
            logger.warning("fleet_operation_denied action=%s actor_id=%s object_id=%s",
                           function.__name__, actor.pk, object_id)
            raise
    return run


def require_role(actor, group):
    if not actor.is_authenticated or not actor.groups.filter(name=group).exists():
        raise PermissionDenied


def snapshot(booking, car, rental=None):
    return {"booking": booking.status, "car": car.status, "odometer": car.odometer,
            "rental": rental.status if rental else None,
            "rental_odometer_end": rental.odometer_end if rental else None}


def audit(actor, booking, action, before, car, rental, reason=""):
    AuditEvent.objects.create(actor=actor, booking=booking, action=action,
                              before=before, after=snapshot(booking, car, rental), reason=reason)


def locked_rental(actor, rental_id, dispatcher=False):
    lookup = Rental.objects.select_related("booking").filter(pk=rental_id)
    if not dispatcher:
        lookup = lookup.filter(booking__owner=actor)
    initial = lookup.first()
    if initial is None:
        raise Http404
    car = Car.objects.select_for_update().get(pk=initial.booking.car_id)
    rental = Rental.objects.get(pk=rental_id)
    booking = Booking.objects.get(pk=rental.booking_id)
    if not dispatcher and booking.owner_id != actor.pk:
        raise Http404
    return rental, booking, car


def check_odometer(value, minimum):
    if type(value) is not int or not minimum <= value <= 999999999:
        raise TransitionError("Показание одометра должно быть целым числом не ниже прежнего.")


@operation
def start_rental(actor, booking_id):
    require_role(actor, CLIENT_GROUP)
    initial = owned_or_404(Booking.objects.all(), actor, pk=booking_id)
    car = Car.objects.select_for_update().get(pk=initial.car_id)
    booking = owned_or_404(Booking.objects.all(), actor, pk=booking_id)
    # Read the clock AFTER waiting for the common lock, not when the request arrived.
    now = timezone.now()
    if (booking.status != Booking.Status.ACTIVE or car.status != Car.Status.AVAILABLE
            or not booking.start <= now < booking.end
            or Rental.objects.filter(booking=booking).exists()
            or Rental.objects.filter(booking__car=car, status__in=[
                Rental.Status.ACTIVE, Rental.Status.INSPECTION]).exists()):
        raise TransitionError("Начать аренду сейчас нельзя. Проверьте бронь и готовность автомобиля.")
    before = snapshot(booking, car)
    rental = Rental.objects.create(booking=booking, started_at=now, odometer_start=car.odometer)
    booking.status = Booking.Status.USED
    booking.save(update_fields=["status"])
    car.status = Car.Status.RENTED
    car.save(update_fields=["status"])
    audit(actor, booking, "start", before, car, rental)
    return rental


@operation
def return_rental(actor, rental_id, odometer):
    require_role(actor, CLIENT_GROUP)
    rental, booking, car = locked_rental(actor, rental_id)
    if (rental.status != Rental.Status.ACTIVE or booking.status != Booking.Status.USED
            or car.status != Car.Status.RENTED):
        raise TransitionError("Возврат возможен только для активной аренды.")
    check_odometer(odometer, max(rental.odometer_start, car.odometer))
    before = snapshot(booking, car, rental)
    rental.status = Rental.Status.INSPECTION
    rental.odometer_end = odometer
    rental.returned_at = timezone.now()
    rental.save(update_fields=["status", "odometer_end", "returned_at"])
    car.status = Car.Status.INSPECTION
    car.save(update_fields=["status"])
    audit(actor, booking, "return", before, car, rental)
    return rental


@operation
def confirm_return(actor, rental_id, odometer, car_status, reason):
    require_role(actor, DISPATCHER_GROUP)
    rental, booking, car = locked_rental(actor, rental_id, dispatcher=True)
    if (rental.status != Rental.Status.INSPECTION or booking.status != Booking.Status.USED
            or car.status != Car.Status.INSPECTION):
        raise TransitionError("Подтверждать можно только возвращённый автомобиль, ожидающий осмотра.")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise TransitionError("Укажите результат осмотра (до 500 символов).")
    if car_status not in [Car.Status.AVAILABLE, Car.Status.MAINTENANCE]:
        raise TransitionError("Выберите доступность или обслуживание.")
    check_odometer(odometer, max(rental.odometer_end, car.odometer))
    if car_status == Car.Status.MAINTENANCE and Booking.objects.filter(
            car=car, status=Booking.Status.ACTIVE, end__gt=timezone.now()).exclude(pk=booking.pk).exists():
        raise TransitionError("Сначала отмените несовместимые брони с причиной через операцию M2.")
    before = snapshot(booking, car, rental)
    rental.status = Rental.Status.COMPLETED
    rental.odometer_end = odometer
    rental.confirmed_at = timezone.now()
    rental.confirmed_by = actor
    rental.save(update_fields=["status", "odometer_end", "confirmed_at", "confirmed_by"])
    booking.status = Booking.Status.COMPLETED
    booking.save(update_fields=["status"])
    car.status = car_status
    car.odometer = odometer
    car.save(update_fields=["status", "odometer"])
    audit(actor, booking, "confirm", before, car, rental, reason.strip())
    return rental


@operation
def change_car_status(actor, car_id, status, reason):
    require_role(actor, DISPATCHER_GROUP)
    car = get_locked_car(car_id)
    allowed = {
        Car.Status.AVAILABLE: (Car.Status.MAINTENANCE, Car.Status.RETIRED),
        Car.Status.MAINTENANCE: (Car.Status.AVAILABLE, Car.Status.RETIRED),
    }
    if status not in allowed.get(car.status, ()):
        raise TransitionError("Этот переход состояния недоступен.")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise TransitionError("Укажите причину (до 500 символов).")
    if status != Car.Status.AVAILABLE and car.bookings.filter(
        status=Booking.Status.ACTIVE, end__gt=timezone.now(),
    ).exists():
        raise TransitionError("Сначала отмените действующие бронирования с указанием причины.")
    before = {"car": car.status}
    car.status = status
    car.save(update_fields=["status"])
    AuditEvent.objects.create(
        actor=actor, car=car, action="car_status", before=before,
        after={"car": car.status}, reason=reason.strip(),
    )


def get_locked_car(car_id):
    car = Car.objects.select_for_update().filter(pk=car_id).first()
    if car is None:
        raise Http404
    return car
