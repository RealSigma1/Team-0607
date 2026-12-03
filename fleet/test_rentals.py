from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import DatabaseError, connection, connections, transaction
from django.http import Http404
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .access import CLIENT_GROUP, DISPATCHER_GROUP
from .models import AuditEvent, Booking, Car, Rental
from .rental_services import TransitionError, confirm_return, return_rental, start_rental


class RentalFixture:
    def setUp(self):
        super().setUp()
        self.owner = get_user_model().objects.create_user("rental-owner", password="training-test-password")
        self.other = get_user_model().objects.create_user("rental-other", password="training-test-password")
        self.operator = get_user_model().objects.create_user("rental-operator", password="training-test-password")
        client_group, _ = Group.objects.get_or_create(name=CLIENT_GROUP)
        dispatch_group, _ = Group.objects.get_or_create(name=DISPATCHER_GROUP)
        self.owner.groups.add(client_group)
        self.other.groups.add(client_group)
        self.operator.groups.add(dispatch_group)
        self.car = Car.objects.create(inventory_code="M3-TEST", name="Training car", odometer=1000)
        self.now = timezone.now()
        self.booking = Booking.objects.create(owner=self.owner, car=self.car,
            start=self.now - timedelta(minutes=5), end=self.now + timedelta(hours=1))

    def state(self):
        return (list(Car.objects.values()), list(Booking.objects.values()),
                list(Rental.objects.values()), list(AuditEvent.objects.values()))

    def returned(self):
        rental = start_rental(self.owner, self.booking.pk)
        return return_rental(self.owner, rental.pk, 1050)


class LifecycleTests(RentalFixture, TestCase):
    def test_complete_lifecycle_and_audit(self):
        rental = self.returned()
        self.car.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.INSPECTION)
        self.assertEqual(self.booking.status, Booking.Status.USED)
        rental = confirm_return(self.operator, rental.pk, 1051, Car.Status.AVAILABLE, "Осмотр завершён")
        self.car.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.car.status, self.car.odometer), (Car.Status.AVAILABLE, 1051))
        self.assertEqual(self.booking.status, Booking.Status.COMPLETED)
        self.assertEqual(rental.status, Rental.Status.COMPLETED)
        self.assertEqual(rental.confirmed_by, self.operator)
        self.assertIsNotNone(rental.returned_at)
        self.assertIsNotNone(rental.confirmed_at)
        self.assertEqual(list(AuditEvent.objects.values_list("action", flat=True)), ["start", "return", "confirm"])
        event = AuditEvent.objects.get(action="confirm")
        self.assertEqual(event.actor, self.operator)
        self.assertEqual(event.reason, "Осмотр завершён")
        self.assertEqual(event.before["car"], Car.Status.INSPECTION)
        self.assertEqual(event.after["car"], Car.Status.AVAILABLE)

    def test_start_rejects_cancelled_used_completed_and_closed_window(self):
        for status in [Booking.Status.CANCELLED, Booking.Status.USED, Booking.Status.COMPLETED]:
            with self.subTest(status=status):
                Booking.objects.filter(pk=self.booking.pk).update(status=status)
                before = self.state()
                with self.assertRaises(TransitionError):
                    start_rental(self.owner, self.booking.pk)
                self.assertEqual(self.state(), before)
        Booking.objects.filter(pk=self.booking.pk).update(status=Booking.Status.ACTIVE)
        for now in [self.booking.start - timedelta(seconds=1), self.booking.end]:
            with self.subTest(now=now), patch("fleet.rental_services.timezone.now", return_value=now):
                before = self.state()
                with self.assertRaises(TransitionError):
                    start_rental(self.owner, self.booking.pk)
                self.assertEqual(self.state(), before)

    def test_unavailable_car_rejects_start(self):
        for status in [Car.Status.RENTED, Car.Status.INSPECTION, Car.Status.MAINTENANCE, Car.Status.RETIRED]:
            with self.subTest(status=status):
                Car.objects.filter(pk=self.car.pk).update(status=status)
                before = self.state()
                with self.assertRaises(TransitionError):
                    start_rental(self.owner, self.booking.pk)
                self.assertEqual(self.state(), before)

    def test_repeat_each_transition_has_no_effect(self):
        rental = start_rental(self.owner, self.booking.pk)
        before = self.state()
        with self.assertRaises(TransitionError):
            start_rental(self.owner, self.booking.pk)
        self.assertEqual(self.state(), before)
        return_rental(self.owner, rental.pk, 1050)
        before = self.state()
        with self.assertRaises(TransitionError):
            return_rental(self.owner, rental.pk, 1050)
        self.assertEqual(self.state(), before)
        confirm_return(self.operator, rental.pk, 1050, Car.Status.AVAILABLE, "Осмотр")
        before = self.state()
        with self.assertRaises(TransitionError):
            confirm_return(self.operator, rental.pk, 1050, Car.Status.AVAILABLE, "Повтор")
        self.assertEqual(self.state(), before)

    def test_bad_odometer_and_inspection_do_not_change_state(self):
        rental = start_rental(self.owner, self.booking.pk)
        for value in [-1, 999, 1000.5, "1050", True, 1000000000]:
            with self.subTest(value=value):
                before = self.state()
                with self.assertRaises(TransitionError):
                    return_rental(self.owner, rental.pk, value)
                self.assertEqual(self.state(), before)
        return_rental(self.owner, rental.pk, 1050)
        for odometer, state, reason in [(1049, Car.Status.AVAILABLE, "Осмотр"),
                (1050, Car.Status.RENTED, "Осмотр"), (1050, Car.Status.AVAILABLE, " ")]:
            before = self.state()
            with self.assertRaises(TransitionError):
                confirm_return(self.operator, rental.pk, odometer, state, reason)
            self.assertEqual(self.state(), before)

    def test_confirm_before_return_is_rejected(self):
        rental = start_rental(self.owner, self.booking.pk)
        before = self.state()
        with self.assertRaises(TransitionError):
            confirm_return(self.operator, rental.pk, 1000, Car.Status.AVAILABLE, "Осмотр")
        self.assertEqual(self.state(), before)

    def test_service_checks_owner_and_role(self):
        before = self.state()
        with self.assertRaises(Http404):
            start_rental(self.other, self.booking.pk)
        with self.assertRaises(PermissionDenied):
            start_rental(self.operator, self.booking.pk)
        self.assertEqual(self.state(), before)
        rental = self.returned()
        before = self.state()
        with self.assertRaises(Http404):
            return_rental(self.other, rental.pk, 1050)
        with self.assertRaises(PermissionDenied):
            confirm_return(self.owner, rental.pk, 1050, Car.Status.AVAILABLE, "Подмена")
        self.assertEqual(self.state(), before)

    def test_audit_failure_rolls_back_every_transition(self):
        before = self.state()
        with patch("fleet.rental_services.audit", side_effect=DatabaseError("test-only")):
            with self.assertRaises(DatabaseError):
                start_rental(self.owner, self.booking.pk)
        self.assertEqual(self.state(), before)
        rental = start_rental(self.owner, self.booking.pk)
        before = self.state()
        with patch("fleet.rental_services.audit", side_effect=DatabaseError("test-only")):
            with self.assertRaises(DatabaseError):
                return_rental(self.owner, rental.pk, 1050)
        self.assertEqual(self.state(), before)
        return_rental(self.owner, rental.pk, 1050)
        before = self.state()
        with patch("fleet.rental_services.audit", side_effect=DatabaseError("test-only")):
            with self.assertRaises(DatabaseError):
                confirm_return(self.operator, rental.pk, 1050, Car.Status.AVAILABLE, "Осмотр")
        self.assertEqual(self.state(), before)

    def test_late_return_inspection_and_adjacent_booking(self):
        Booking.objects.filter(pk=self.booking.pk).update(end=self.now)
        following = Booking.objects.create(owner=self.other, car=self.car,
            start=self.now, end=self.now + timedelta(hours=2))
        with patch("fleet.rental_services.timezone.now", return_value=self.now - timedelta(minutes=1)):
            rental = start_rental(self.owner, self.booking.pk)
        for returned in [False, True]:
            if returned:
                return_rental(self.owner, rental.pk, 1050)
            before = self.state()
            with self.assertRaises(TransitionError):
                start_rental(self.other, following.pk)
            self.assertEqual(self.state(), before)
        confirm_return(self.operator, rental.pk, 1050, Car.Status.AVAILABLE, "Осмотр")
        self.assertEqual(start_rental(self.other, following.pk).status, Rental.Status.ACTIVE)

    def test_maintenance_requires_cancellation_of_future_bookings(self):
        rental = self.returned()
        following = Booking.objects.create(owner=self.other, car=self.car,
            start=self.now + timedelta(hours=2), end=self.now + timedelta(hours=3))
        before = self.state()
        with self.assertRaises(TransitionError):
            confirm_return(self.operator, rental.pk, 1050, Car.Status.MAINTENANCE, "Неисправность")
        self.assertEqual(self.state(), before)
        # M2's cancellation service will make this change under the same Car lock.
        following.status = Booking.Status.CANCELLED
        following.save(update_fields=["status"])
        confirm_return(self.operator, rental.pk, 1050, Car.Status.MAINTENANCE, "Неисправность")
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.MAINTENANCE)


class RentalHttpTests(RentalFixture, TestCase):
    def test_security_headers_cover_public_private_and_error_responses(self):
        for path in ["/", "/login/", "/unknown/"]:
            response = self.client.get(path)
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        response = self.client.get("/login/")
        self.assertTrue(response.cookies["csrftoken"]["httponly"])
        self.client.force_login(self.owner)
        response = self.client.get(reverse("rental-start", args=[self.booking.pk]))
        self.assertIn("form-action 'self'", response.headers["Content-Security-Policy"])

    def test_owner_can_complete_workflow_and_other_user_cannot_read_or_write(self):
        self.client.force_login(self.owner)
        start = reverse("rental-start", args=[self.booking.pk])
        self.assertContains(self.client.get(reverse("my-bookings")), self.car.name)
        self.assertEqual(self.client.post(start, {"owner_id": self.other.pk}).status_code, 302)
        rental = Rental.objects.get(booking=self.booking)
        before = self.state()
        self.client.force_login(self.other)
        for name in ["rental-detail", "rental-return"]:
            self.assertEqual(self.client.get(reverse(name, args=[rental.pk])).status_code, 404)
        self.assertEqual(self.client.post(start).status_code, 404)
        self.assertEqual(self.client.post(reverse("rental-return", args=[rental.pk]), {"odometer": 1050}).status_code, 404)
        self.assertEqual(self.client.post(reverse("rental-confirm", args=[rental.pk]), {}).status_code, 403)
        self.assertEqual(self.state(), before)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(reverse("rental-return", args=[rental.pk]), {"odometer": 1050}).status_code, 302)
        self.client.force_login(self.operator)
        self.assertContains(self.client.get(reverse("dispatcher")), f"№{rental.pk}")
        self.assertEqual(self.client.post(reverse("rental-confirm", args=[rental.pk]), {
            "odometer": 1050, "car_status": "available", "reason": "Осмотр"}).status_code, 302)

    def test_get_and_invalid_posts_leave_state_unchanged(self):
        self.client.force_login(self.owner)
        before = self.state()
        self.assertEqual(self.client.get(reverse("rental-start", args=[self.booking.pk])).status_code, 200)
        self.assertEqual(self.state(), before)
        rental = start_rental(self.owner, self.booking.pk)
        before = self.state()
        url = reverse("rental-return", args=[rental.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        for value in ["-1", "1.5", "", "nan"]:
            self.assertEqual(self.client.post(url, {"odometer": value}).status_code, 400)
        self.assertEqual(self.state(), before)

    def test_csrf_required_for_start_return_and_confirmation(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        url = reverse("rental-start", args=[self.booking.pk])
        before = self.state()
        self.assertEqual(client.post(url).status_code, 403)
        self.assertEqual(self.state(), before)
        client.get(url)
        self.assertEqual(client.post(url, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value).status_code, 302)
        rental = Rental.objects.get(booking=self.booking)
        url = reverse("rental-return", args=[rental.pk])
        before = self.state()
        self.assertEqual(client.post(url, {"odometer": 1050}).status_code, 403)
        self.assertEqual(self.state(), before)
        client.get(url)
        self.assertEqual(client.post(url, {"odometer": 1050}, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value).status_code, 302)
        client.force_login(self.operator)
        url = reverse("rental-confirm", args=[rental.pk])
        before = self.state()
        self.assertEqual(client.post(url, {"odometer": 1050}).status_code, 403)
        self.assertEqual(self.state(), before)
        client.get(url)
        self.assertEqual(client.post(url, {"odometer": 1050, "car_status": "available", "reason": "Осмотр"},
                                     HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value).status_code, 302)

    def test_anonymous_cannot_open_private_routes(self):
        for url in [reverse("my-bookings"), reverse("rental-start", args=[self.booking.pk]),
                    reverse("rental-detail", args=[1]), reverse("rental-return", args=[1]),
                    reverse("rental-confirm", args=[1]), reverse("dispatcher")]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 302)

    def test_create_demo_user_validates_after_password_is_available(self):
        with patch("fleet.management.commands.create_demo_user.getpass", return_value="Long-random-training-8937!"):
            call_command("create_demo_user", "command-demo", "client", stdout=StringIO())
        user = get_user_model().objects.get(username="command-demo")
        self.assertTrue(user.check_password("Long-random-training-8937!"))
        self.assertTrue(user.groups.filter(name="client").exists())

    def test_database_failure_has_safe_503_and_rolls_back(self):
        self.client.force_login(self.owner)
        before = self.state()
        with patch("fleet.rental_services.audit", side_effect=DatabaseError("private-sql-detail")):
            response = self.client.post(reverse("rental-start", args=[self.booking.pk]))
        self.assertContains(response, "Операция временно недоступна", status_code=503)
        self.assertNotContains(response, "private-sql-detail", status_code=503)
        self.assertEqual(self.state(), before)


@skipUnless(connection.vendor == "postgresql", "Requires real PostgreSQL row locks")
class RentalConcurrencyTests(RentalFixture, TransactionTestCase):
    def test_waiting_start_sees_committed_inspection(self):
        rental = self.returned()
        following = Booking.objects.create(owner=self.other, car=self.car,
            start=self.now, end=self.now + timedelta(hours=2))
        waiting = Event()
        def watch(execute, sql, params, many, context):
            if "FOR UPDATE" in sql:
                waiting.set()
            return execute(sql, params, many, context)
        def start():
            try:
                with connection.execute_wrapper(watch):
                    return start_rental(self.other, following.pk).pk
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Car.objects.select_for_update().get(pk=self.car.pk)
                confirm_return(self.operator, rental.pk, 1050, Car.Status.AVAILABLE, "Осмотр")
                task = pool.submit(start)
                self.assertTrue(waiting.wait(timeout=10))
            next_rental = task.result(timeout=20)
        self.assertEqual(Rental.objects.get(pk=next_rental).status, Rental.Status.ACTIVE)
        self.assertEqual(AuditEvent.objects.filter(action="confirm").count(), 1)

    def test_two_independent_connections_start_exactly_one_rental(self):
        barrier = Barrier(2)
        def start(_):
            try:
                actor = get_user_model().objects.get(pk=self.owner.pk)
                barrier.wait(timeout=10)
                try:
                    start_rental(actor, self.booking.pk)
                    return "ok"
                except TransitionError:
                    return "conflict"
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(start, range(2), timeout=30)), ["ok", "conflict"])
        self.assertEqual(Rental.objects.count(), 1)
        self.assertEqual(AuditEvent.objects.filter(action="start").count(), 1)

    def test_clock_is_checked_after_waiting_for_car_lock(self):
        waiting = Event()
        acquired = Event()
        def watch_lock(execute, sql, params, many, context):
            if "FOR UPDATE" not in sql:
                return execute(sql, params, many, context)
            waiting.set()
            result = execute(sql, params, many, context)
            acquired.set()
            return result
        def start():
            try:
                actor = get_user_model().objects.get(pk=self.owner.pk)
                with connection.execute_wrapper(watch_lock), patch(
                        "fleet.rental_services.timezone.now",
                        side_effect=lambda: self.booking.end if acquired.is_set() else self.now):
                    with self.assertRaises(TransitionError):
                        start_rental(actor, self.booking.pk)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Car.objects.select_for_update().get(pk=self.car.pk)
                task = pool.submit(start)
                self.assertTrue(waiting.wait(timeout=10))
            task.result(timeout=20)
        self.assertFalse(Rental.objects.exists())

    def test_concurrent_confirm_and_start_use_current_inspection_state(self):
        rental = self.returned()
        second = Booking.objects.create(owner=self.other, car=self.car,
            start=self.now, end=self.now + timedelta(hours=2))
        barrier = Barrier(2)
        def work(action):
            try:
                barrier.wait(timeout=10)
                if action == "confirm":
                    return confirm_return(self.operator, rental.pk, 1050, Car.Status.AVAILABLE, "Осмотр").status
                try:
                    return start_rental(self.other, second.pk).status
                except TransitionError:
                    return "conflict"
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(work, ["confirm", "start"], timeout=30))
        self.assertEqual(results[0], Rental.Status.COMPLETED)
        if results[1] == "conflict":
            start_rental(self.other, second.pk)
        self.assertEqual(Rental.objects.filter(status=Rental.Status.ACTIVE).count(), 1)
        self.assertEqual(AuditEvent.objects.filter(action="confirm").count(), 1)
