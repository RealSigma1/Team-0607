from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import DatabaseError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .access import DISPATCHER_GROUP
from .models import AuditEvent, Booking, Car


class CarStatusTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.customer = users.create_user("customer")
        cls.dispatcher = users.create_user("dispatcher")
        cls.dispatcher.groups.add(Group.objects.create(name=DISPATCHER_GROUP))
        cls.car = Car.objects.create(inventory_code="TEST-CAR", name="Учебный автомобиль")

    def test_requires_dispatcher_csrf_and_reason(self):
        url = reverse("car-status", args=[self.car.pk])
        data = {"status": Car.Status.MAINTENANCE, "reason": "Осмотр"}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.dispatcher)
        self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.post(url, data).status_code, 403)
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        with self.assertLogs("fleet.rental_views", level="WARNING"):
            self.assertEqual(client.post(url, {**data, "reason": ""}, HTTP_X_CSRFTOKEN=token).status_code, 400)
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.AVAILABLE)
        self.assertFalse(AuditEvent.objects.exists())
        self.assertRedirects(client.post(url, data, HTTP_X_CSRFTOKEN=token), reverse("dispatcher"))
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.MAINTENANCE)
        event = AuditEvent.objects.get(car=self.car)
        self.assertEqual(event.actor, self.dispatcher)
        self.assertEqual(event.before, {"car": Car.Status.AVAILABLE})
        self.assertEqual(event.after, {"car": Car.Status.MAINTENANCE})
        self.assertEqual(event.reason, "Осмотр")

    def test_protects_bookings_and_rolls_back_without_audit(self):
        self.client.force_login(self.dispatcher)
        url = reverse("car-status", args=[self.car.pk])
        now = timezone.now()
        booking = Booking.objects.create(owner=self.customer, car=self.car, start=now, end=now + timedelta(hours=1))
        self.assertEqual(self.client.post(url, {"status": Car.Status.RETIRED, "reason": "Списание"}).status_code, 409)
        booking.status = Booking.Status.CANCELLED
        booking.save(update_fields=["status"])
        with patch("fleet.rental_services.AuditEvent.objects.create", side_effect=DatabaseError):
            self.assertEqual(self.client.post(url, {"status": Car.Status.MAINTENANCE, "reason": "Осмотр"}).status_code, 503)
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.AVAILABLE)
        self.assertFalse(AuditEvent.objects.exists())
        self.car.status = Car.Status.MAINTENANCE
        self.car.save(update_fields=["status"])
        self.assertRedirects(self.client.post(url, {"status": Car.Status.AVAILABLE, "reason": "Готово"}), reverse("dispatcher"))
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.AVAILABLE)
