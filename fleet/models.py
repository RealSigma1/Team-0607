from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class Car(models.Model):
    class Status(models.TextChoices):
        AVAILABLE = "available", "Доступен"
        RENTED = "rented", "В аренде"
        INSPECTION = "inspection", "Ожидает осмотра"
        MAINTENANCE = "maintenance", "На обслуживании"
        RETIRED = "retired", "Выведен из эксплуатации"

    inventory_code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=120)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.AVAILABLE)
    odometer = models.PositiveBigIntegerField(default=0)

    def __str__(self):
        return self.name


class LoginAttempt(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    window_started_at = models.DateTimeField(db_index=True)
    failures = models.PositiveSmallIntegerField(default=0)
    blocked_reported = models.BooleanField(default=False)


class Booking(models.Model):
    """A half-open reservation interval, shared by booking and rental operations."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Активно"
        CANCELLED = "cancelled", "Отменено"
        USED = "used", "Использовано"
        COMPLETED = "completed", "Завершено"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    car = models.ForeignKey(Car, on_delete=models.PROTECT, related_name="bookings")
    start = models.DateTimeField()
    end = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(end__gt=F("start")), name="booking_positive_interval"),
            models.CheckConstraint(
                condition=Q(end__lte=F("start") + timedelta(hours=24)), name="booking_max_24h"
            ),
        ]
        indexes = [models.Index(fields=["car", "status", "start", "end"])]


class Rental(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Активна"
        INSPECTION = "inspection", "Ожидает подтверждения"
        COMPLETED = "completed", "Завершена"

    booking = models.OneToOneField(Booking, on_delete=models.PROTECT, related_name="rental")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    started_at = models.DateTimeField()
    returned_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    odometer_start = models.PositiveBigIntegerField()
    odometer_end = models.PositiveBigIntegerField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.PROTECT, related_name="confirmed_rentals",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(odometer_end__isnull=True) | Q(odometer_end__gte=F("odometer_start")),
                name="rental_odometer_monotonic",
            ),
        ]


class AuditEvent(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    booking = models.ForeignKey(Booking, null=True, blank=True, on_delete=models.PROTECT)
    car = models.ForeignKey(Car, null=True, blank=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=32)
    occurred_at = models.DateTimeField(auto_now_add=True)
    before = models.JSONField()
    after = models.JSONField()
    reason = models.CharField(max_length=500, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(Q(booking__isnull=False, car__isnull=True) | Q(booking__isnull=True, car__isnull=False)),
                name="audit_exactly_one_subject",
            ),
        ]
