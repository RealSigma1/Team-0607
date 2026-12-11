from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, connections, transaction
from django.http import Http404
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .access import CLIENT_GROUP, DISPATCHER_GROUP
from .booking_services import BookingError, available_cars, cancel_booking, create_booking, validate_interval
from .models import AuditEvent, Booking, Car, Rental
from .rental_services import TransitionError, confirm_return, return_rental, start_rental


class BookingFixture:
    def setUp(self):
        super().setUp()
        users = get_user_model().objects
        self.owner = users.create_user("booking-owner")
        self.other = users.create_user("booking-other")
        self.operator = users.create_user("booking-dispatcher")
        clients, _ = Group.objects.get_or_create(name=CLIENT_GROUP)
        dispatchers, _ = Group.objects.get_or_create(name=DISPATCHER_GROUP)
        self.owner.groups.add(clients)
        self.other.groups.add(clients)
        self.operator.groups.add(dispatchers)
        self.car = Car.objects.create(inventory_code="BOOK-01", name="Учебный автомобиль")
        self.start = timezone.now() + timedelta(hours=2)
        self.start = self.start.replace(second=0, microsecond=0)
        self.end = self.start + timedelta(hours=1)

    def booking(self, **values):
        return Booking.objects.create(**{
            "owner": self.owner, "car": self.car, "start": self.start, "end": self.end, **values,
        })

    def payload(self, **values):
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), **values}

    def state(self):
        return (list(Car.objects.values()), list(Booking.objects.values()),
                list(Rental.objects.values()), list(AuditEvent.objects.values()))


class BookingServiceTests(BookingFixture, TestCase):
    def test_create_cancel_and_rebook_frees_the_interval(self):
        booking = create_booking(self.owner, self.car.pk, self.start, self.end)
        self.assertEqual((booking.owner_id, booking.car_id, booking.status),
                         (self.owner.pk, self.car.pk, Booking.Status.ACTIVE))
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.AVAILABLE)
        self.assertFalse(available_cars(self.start, self.end).filter(pk=self.car.pk).exists())
        cancel_booking(self.owner, booking.pk)
        self.assertTrue(available_cars(self.start, self.end).filter(pk=self.car.pk).exists())
        replacement = create_booking(self.other, self.car.pk, self.start, self.end)
        self.assertEqual(replacement.owner_id, self.other.pk)
        self.assertEqual(Booking.objects.filter(status=Booking.Status.ACTIVE).count(), 1)
        self.assertEqual(list(AuditEvent.objects.values_list("action", flat=True)), ["book", "cancel", "book"])

    def test_overlapping_active_and_used_bookings_block_creation(self):
        for status in [Booking.Status.ACTIVE, Booking.Status.USED]:
            with self.subTest(status=status):
                existing = self.booking(status=status)
                before = self.state()
                with self.assertRaises(BookingError):
                    create_booking(self.other, self.car.pk, self.start + timedelta(minutes=10), self.end)
                self.assertEqual(self.state(), before)
                self.assertFalse(available_cars(self.start, self.end).filter(pk=self.car.pk).exists())
                existing.delete()

    def test_adjacent_intervals_are_accepted_but_containing_overlap_is_not(self):
        self.booking()
        before = create_booking(self.other, self.car.pk, self.start - timedelta(hours=1), self.start)
        after = create_booking(self.other, self.car.pk, self.end, self.end + timedelta(hours=1))
        self.assertEqual(Booking.objects.filter(status=Booking.Status.ACTIVE).count(), 3)
        self.assertLessEqual(before.end, self.start)
        self.assertGreaterEqual(after.start, self.end)
        with self.assertRaises(BookingError):
            create_booking(self.owner, self.car.pk, self.start - timedelta(minutes=1), self.end + timedelta(minutes=1))

    def test_cancelled_and_completed_intervals_do_not_reserve_the_calendar(self):
        self.booking(status=Booking.Status.CANCELLED)
        self.booking(status=Booking.Status.COMPLETED)
        booking = create_booking(self.other, self.car.pk, self.start, self.end)
        self.assertEqual(booking.status, Booking.Status.ACTIVE)

    def test_bad_intervals_rejected_without_writes_including_direct_service_calls(self):
        now = timezone.now()
        intervals = [
            (now - timedelta(minutes=1), self.end),
            (now, self.end),
            (self.start, self.start),
            (self.end, self.start),
            (self.start, self.start + timedelta(hours=24, seconds=1)),
            (self.start.replace(tzinfo=None), self.end),
            (self.start, self.end.replace(tzinfo=None)),
            (None, self.end),
            ("tomorrow", self.end),
        ]
        for start, end in intervals:
            with self.subTest(start=start, end=end), patch("fleet.booking_services.timezone.now", return_value=now):
                before = self.state()
                with self.assertRaises(BookingError):
                    validate_interval(start, end)
                with self.assertRaises(BookingError):
                    create_booking(self.owner, self.car.pk, start, end)
                self.assertEqual(self.state(), before)

    def test_exactly_24_hours_is_accepted(self):
        booking = create_booking(self.owner, self.car.pk, self.start, self.start + timedelta(hours=24))
        self.assertEqual(booking.end - booking.start, timedelta(hours=24))

    def test_every_unavailable_car_state_rejects_stale_search_results(self):
        self.assertTrue(available_cars(self.start, self.end).filter(pk=self.car.pk).exists())
        for status in [Car.Status.RENTED, Car.Status.INSPECTION, Car.Status.MAINTENANCE, Car.Status.RETIRED]:
            with self.subTest(status=status):
                Car.objects.filter(pk=self.car.pk).update(status=status)
                before = self.state()
                with self.assertRaises(BookingError):
                    create_booking(self.owner, self.car.pk, self.start, self.end)
                self.assertEqual(self.state(), before)
                self.assertFalse(available_cars(self.start, self.end).filter(pk=self.car.pk).exists())

    def test_service_checks_roles_and_owner_even_without_a_view(self):
        booking = self.booking()
        for actor in [AnonymousUser(), self.operator]:
            with self.subTest(actor=actor), self.assertRaises(PermissionDenied):
                create_booking(actor, self.car.pk, self.end, self.end + timedelta(hours=1))
        before = self.state()
        with self.assertRaises(Http404):
            cancel_booking(self.other, booking.pk)
        with self.assertRaises(Http404):
            create_booking(self.owner, self.car.pk + 10000, self.start, self.end)
        self.assertEqual(self.state(), before)

    def test_cancellation_rejects_repeated_used_and_completed_transitions(self):
        for status in [Booking.Status.CANCELLED, Booking.Status.USED, Booking.Status.COMPLETED]:
            with self.subTest(status=status):
                booking = self.booking(status=status)
                before = self.state()
                with self.assertRaises(BookingError):
                    cancel_booking(self.owner, booking.pk)
                self.assertEqual(self.state(), before)

    def test_dispatcher_cancellation_requires_reason_and_records_full_audit(self):
        booking = self.booking()
        for reason in ["", "   ", "x" * 501]:
            with self.subTest(reason=reason):
                before = self.state()
                with self.assertRaises(BookingError):
                    cancel_booking(self.operator, booking.pk, reason=reason)
                self.assertEqual(self.state(), before)
        cancel_booking(self.operator, booking.pk, reason="  Техническое обслуживание  ")
        booking.refresh_from_db()
        event = AuditEvent.objects.get(action="dispatcher_cancel")
        self.assertEqual(booking.status, Booking.Status.CANCELLED)
        self.assertEqual((event.actor_id, event.booking_id), (self.operator.pk, booking.pk))
        self.assertEqual(event.reason, "Техническое обслуживание")
        self.assertIsNotNone(event.occurred_at)
        self.assertEqual(event.before["booking"], Booking.Status.ACTIVE)
        self.assertEqual(event.after["booking"], Booking.Status.CANCELLED)

    def test_creation_and_cancellation_roll_back_when_audit_cannot_be_saved(self):
        before = self.state()
        with patch("fleet.models.AuditEvent.objects.create", side_effect=DatabaseError("private-sql-detail")):
            with self.assertRaises(DatabaseError):
                create_booking(self.owner, self.car.pk, self.start, self.end)
        self.assertEqual(self.state(), before)
        booking = self.booking()
        before = self.state()
        with patch("fleet.models.AuditEvent.objects.create", side_effect=DatabaseError("private-sql-detail")):
            with self.assertRaises(DatabaseError):
                cancel_booking(self.operator, booking.pk, reason="Осмотр")
        self.assertEqual(self.state(), before)

    def test_created_booking_passes_the_complete_rental_lifecycle(self):
        booking = create_booking(self.owner, self.car.pk, self.start, self.end)
        with patch("fleet.rental_services.timezone.now", return_value=self.start):
            rental = start_rental(self.owner, booking.pk)
        with patch("fleet.rental_services.timezone.now", return_value=self.start + timedelta(minutes=15)):
            return_rental(self.owner, rental.pk, 10)
        with patch("fleet.rental_services.timezone.now", return_value=self.start + timedelta(minutes=16)):
            confirm_return(self.operator, rental.pk, 10, Car.Status.AVAILABLE, "Осмотр завершён")
        booking.refresh_from_db()
        rental.refresh_from_db()
        self.car.refresh_from_db()
        self.assertEqual((booking.status, rental.status, self.car.status, self.car.odometer),
                         (Booking.Status.COMPLETED, Rental.Status.COMPLETED, Car.Status.AVAILABLE, 10))
        self.assertEqual(list(AuditEvent.objects.values_list("action", flat=True)), ["book", "start", "return", "confirm"])

    def test_dispatcher_cancels_future_booking_before_confirming_maintenance(self):
        booking = create_booking(self.owner, self.car.pk, self.start, self.end)
        following = create_booking(self.other, self.car.pk, self.end, self.end + timedelta(hours=1))
        with patch("fleet.rental_services.timezone.now", return_value=self.start):
            rental = start_rental(self.owner, booking.pk)
        with patch("fleet.rental_services.timezone.now", return_value=self.start + timedelta(minutes=15)):
            return_rental(self.owner, rental.pk, 10)
            before = self.state()
            with self.assertRaises(TransitionError):
                confirm_return(self.operator, rental.pk, 10, Car.Status.MAINTENANCE, "Нужен ремонт")
            self.assertEqual(self.state(), before)
            cancel_booking(self.operator, following.pk, reason="Автомобиль отправляется на обслуживание")
            confirm_return(self.operator, rental.pk, 10, Car.Status.MAINTENANCE, "Нужен ремонт")
        following.refresh_from_db()
        rental.refresh_from_db()
        self.car.refresh_from_db()
        self.assertEqual(following.status, Booking.Status.CANCELLED)
        self.assertEqual(rental.status, Rental.Status.COMPLETED)
        self.assertEqual(self.car.status, Car.Status.MAINTENANCE)
        self.assertEqual(AuditEvent.objects.filter(action="dispatcher_cancel").count(), 1)
        self.assertEqual(AuditEvent.objects.filter(action="confirm").count(), 1)


class BookingHttpTests(BookingFixture, TestCase):
    def subminute_intervals(self):
        from datetime import timezone as datetime_timezone

        offset_start = self.start.astimezone(datetime_timezone(timedelta(seconds=30))).replace(second=0)
        return [
            (self.start.replace(second=10), self.start.replace(second=20)),
            (self.start.replace(microsecond=1), self.end),
            (offset_start, offset_start + timedelta(hours=1)),
        ]

    def test_search_rejects_subminute_intervals_before_offering_cars(self):
        self.client.force_login(self.owner)
        before = self.state()
        for start, end in self.subminute_intervals():
            with self.subTest(start=start, end=end):
                response = self.client.get(reverse("booking-search"), {
                    "start": start.isoformat(), "end": end.isoformat(),
                })
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, "точностью до минуты", status_code=400)
                self.assertNotIn("choices", response.context)
                self.assertEqual(self.state(), before)

    def test_creation_rejects_subminute_intervals_without_writes(self):
        self.client.force_login(self.owner)
        before = self.state()
        for start, end in self.subminute_intervals():
            with self.subTest(start=start, end=end):
                response = self.client.post(reverse("booking-create", args=[self.car.pk]), {
                    "start": start.isoformat(), "end": end.isoformat(),
                })
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, "точностью до минуты", status_code=400)
                self.assertEqual(self.state(), before)

    def test_search_normalizes_explicit_offset_to_the_utc_confirmation_form(self):
        from datetime import timezone as datetime_timezone
        from urllib.parse import parse_qs, urlsplit

        self.client.force_login(self.owner)
        offset = datetime_timezone(timedelta(hours=5))
        response = self.client.get(reverse("booking-search"), {
            "start": self.start.astimezone(offset).isoformat(),
            "end": self.end.astimezone(offset).isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        query = parse_qs(urlsplit(response.context["choices"][0][1]).query)
        self.assertEqual(query["start"], [self.start.strftime("%Y-%m-%dT%H:%M")])
        self.assertEqual(query["end"], [self.end.strftime("%Y-%m-%dT%H:%M")])

    def test_search_filters_name_and_treats_sql_like_text_literally(self):
        self.car.name = "Atlas"
        self.car.save(update_fields=["name"])
        Car.objects.create(inventory_code="BOOK-02", name="Metro")
        self.client.force_login(self.owner)
        url = reverse("booking-search")
        before = self.state()
        response = self.client.get(url, self.payload(q="tla"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([car.pk for car, _ in response.context["choices"]], [self.car.pk])
        for value in ["' OR 1=1 --", "%", "_", '<script>window.__drivepoint_xss = true</script>']:
            with self.subTest(value=value):
                response = self.client.get(url, self.payload(q=value))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["choices"], [])
                self.assertNotContains(response, "<script>")
        self.assertEqual(self.state(), before)

    def test_search_rejects_an_overlong_name_without_writing(self):
        self.client.force_login(self.owner)
        before = self.state()
        response = self.client.get(reverse("booking-search"), self.payload(q="x" * 121))
        self.assertEqual(response.status_code, 400)
        self.assertIn("q", response.context["form"].errors)
        self.assertEqual(self.state(), before)

    def test_owner_can_find_create_read_and_cancel_a_booking(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("booking-search"), self.payload())
        self.assertContains(response, self.car.name)
        response = self.client.post(reverse("booking-create", args=[self.car.pk]), self.payload())
        booking = Booking.objects.get()
        self.assertRedirects(response, reverse("booking-detail", args=[booking.pk]))
        self.assertContains(self.client.get(reverse("booking-detail", args=[booking.pk])), self.car.name)
        self.assertContains(self.client.get(reverse("my-bookings")), self.car.name)
        self.assertEqual(self.client.post(reverse("booking-cancel", args=[booking.pk])).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CANCELLED)

    def test_creation_ignores_forged_owner_car_status_and_role(self):
        other_car = Car.objects.create(inventory_code="BOOK-02", name="Другой автомобиль")
        self.client.force_login(self.owner)
        response = self.client.post(reverse("booking-create", args=[self.car.pk]), self.payload(
            owner=self.other.pk, owner_id=self.other.pk, car=other_car.pk,
            car_id=other_car.pk, status=Booking.Status.COMPLETED, role=DISPATCHER_GROUP))
        self.assertEqual(response.status_code, 302)
        booking = Booking.objects.get()
        self.assertEqual((booking.owner_id, booking.car_id, booking.status),
                         (self.owner.pk, self.car.pk, Booking.Status.ACTIVE))

    def test_anonymous_and_dispatcher_cannot_use_client_operations(self):
        booking = self.booking()
        urls = [reverse("booking-search"), reverse("booking-create", args=[self.car.pk]),
                reverse("booking-detail", args=[booking.pk]), reverse("booking-cancel", args=[booking.pk])]
        before = self.state()
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 302)
                if url in [reverse("booking-create", args=[self.car.pk]), reverse("booking-cancel", args=[booking.pk])]:
                    self.assertEqual(self.client.post(url, self.payload()).status_code, 302)
        self.client.force_login(self.operator)
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.state(), before)

    def test_other_client_cannot_read_or_cancel_owner_booking(self):
        booking = self.booking()
        self.client.force_login(self.other)
        before = self.state()
        detail = reverse("booking-detail", args=[booking.pk])
        cancel = reverse("booking-cancel", args=[booking.pk])
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(cancel).status_code, 404)
        self.assertEqual(self.client.post(cancel).status_code, 404)
        self.assertNotContains(self.client.get(reverse("my-bookings")), self.car.name)
        self.assertEqual(self.state(), before)

    def test_get_forms_leave_all_objects_unchanged(self):
        booking = self.booking()
        self.client.force_login(self.owner)
        before = self.state()
        for url in [reverse("booking-create", args=[self.car.pk]), reverse("booking-cancel", args=[booking.pk])]:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(reverse("dispatcher-booking-cancel", args=[booking.pk])).status_code, 200)
        self.assertEqual(self.state(), before)

    def test_invalid_form_and_conflict_do_not_create_records(self):
        self.client.force_login(self.owner)
        url = reverse("booking-create", args=[self.car.pk])
        for values in [self.payload(start="not-a-date"), self.payload(end=self.start.isoformat()),
                       self.payload(start=(timezone.now() - timedelta(hours=1)).isoformat()),
                       self.payload(end=(self.start + timedelta(hours=25)).isoformat())]:
            with self.subTest(values=values):
                before = self.state()
                self.assertEqual(self.client.post(url, values).status_code, 400)
                self.assertEqual(self.state(), before)
        self.booking()
        before = self.state()
        self.assertEqual(self.client.post(url, self.payload()).status_code, 409)
        self.assertEqual(self.state(), before)

    def test_csrf_required_for_create_and_both_cancellation_routes(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        url = reverse("booking-create", args=[self.car.pk])
        before = self.state()
        self.assertEqual(client.post(url, self.payload()).status_code, 403)
        self.assertEqual(self.state(), before)
        client.get(url)
        response = client.post(url, self.payload(), HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value)
        self.assertEqual(response.status_code, 302)
        booking = Booking.objects.get()
        url = reverse("booking-cancel", args=[booking.pk])
        before = self.state()
        self.assertEqual(client.post(url).status_code, 403)
        self.assertEqual(self.state(), before)
        client.get(url)
        self.assertEqual(client.post(url, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value).status_code, 302)
        another = self.booking()
        client.force_login(self.operator)
        url = reverse("dispatcher-booking-cancel", args=[another.pk])
        before = self.state()
        self.assertEqual(client.post(url, {"reason": "Обслуживание"}).status_code, 403)
        self.assertEqual(self.state(), before)
        client.get(url)
        self.assertEqual(client.post(url, {"reason": "Обслуживание"},
                                     HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value).status_code, 302)

    def test_client_cannot_cancel_as_dispatcher_and_reason_is_mandatory(self):
        booking = self.booking()
        url = reverse("dispatcher-booking-cancel", args=[booking.pk])
        self.client.force_login(self.owner)
        before = self.state()
        self.assertEqual(self.client.get(reverse("dispatcher-bookings")).status_code, 403)
        self.assertEqual(self.client.post(url, {"reason": "Обслуживание"}).status_code, 403)
        self.client.force_login(self.operator)
        self.assertContains(self.client.get(reverse("dispatcher-bookings")), self.car.name)
        with self.assertLogs("fleet.booking_views", level="WARNING") as captured:
            self.assertEqual(self.client.post(url, {"reason": ""}).status_code, 400)
        self.assertTrue(any("booking_validation_denied" in line for line in captured.output))
        self.assertEqual(self.state(), before)

    def test_user_text_is_escaped_in_car_name(self):
        marker = '<script>window.__drivepoint_xss = true</script>'
        self.car.name = marker
        self.car.save(update_fields=["name"])
        booking = self.booking()
        cancel_booking(self.operator, booking.pk, reason=marker)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("booking-detail", args=[booking.pk]))
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, marker)

    def test_saved_dispatcher_cancellation_reason_is_displayed_as_text(self):
        marker = '<script>window.__drivepoint_xss = true</script>'
        booking = self.booking()
        cancel_booking(self.operator, booking.pk, reason=marker)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("booking-detail", args=[booking.pk]))
        self.assertContains(response, "&lt;script&gt;window.__drivepoint_xss = true&lt;/script&gt;")
        self.assertNotContains(response, marker)

    def test_database_failure_has_safe_response_and_no_partial_booking(self):
        self.client.force_login(self.owner)
        before = self.state()
        with patch("fleet.models.AuditEvent.objects.create", side_effect=DatabaseError("private-sql-detail")):
            response = self.client.post(reverse("booking-create", args=[self.car.pk]), self.payload())
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, "private-sql-detail", status_code=503)
        self.assertEqual(self.state(), before)

    def test_database_failure_during_initial_object_lookup_also_has_safe_503(self):
        self.client.force_login(self.owner)
        before = self.state()
        with patch("fleet.booking_views.get_object_or_404", side_effect=DatabaseError("private-sql-detail")):
            response = self.client.get(reverse("booking-create", args=[self.car.pk]))
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, "private-sql-detail", status_code=503)
        self.assertEqual(self.state(), before)


@skipUnless(connection.vendor == "postgresql", "Requires real PostgreSQL row locks")
class BookingConcurrencyTests(BookingFixture, TransactionTestCase):
    def concurrent_creations(self, intervals):
        barrier = Barrier(2)

        def reserve(values):
            actor_id, start, end = values
            try:
                actor = get_user_model().objects.get(pk=actor_id)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pid = cursor.fetchone()[0]
                barrier.wait(timeout=10)
                try:
                    create_booking(actor, self.car.pk, start, end)
                    return "ok", backend_pid
                except BookingError:
                    return "conflict", backend_pid
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, intervals, timeout=30))
        self.assertEqual(len({pid for _, pid in results}), 2, "Connections must be independent")
        return [result for result, _ in results]

    def test_two_independent_connections_cannot_book_overlapping_intervals(self):
        results = self.concurrent_creations([
            (self.owner.pk, self.start, self.end),
            (self.other.pk, self.start + timedelta(minutes=10), self.end + timedelta(minutes=10)),
        ])
        self.assertCountEqual(results, ["ok", "conflict"])
        self.assertEqual(Booking.objects.filter(car=self.car, status=Booking.Status.ACTIVE).count(), 1)
        self.assertEqual(AuditEvent.objects.filter(action="book").count(), 1)
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.AVAILABLE)

    def test_two_independent_connections_accept_adjacent_intervals(self):
        results = self.concurrent_creations([
            (self.owner.pk, self.start, self.end),
            (self.other.pk, self.end, self.end + timedelta(hours=1)),
        ])
        self.assertCountEqual(results, ["ok", "ok"])
        self.assertEqual(Booking.objects.filter(status=Booking.Status.ACTIVE).count(), 2)
        self.assertEqual(AuditEvent.objects.filter(action="book").count(), 2)

    def waiting_creation(self, update, clock_after_wait=False):
        waiting = Event()
        acquired = Event()

        def watch(execute, sql, params, many, context):
            if "FOR UPDATE" not in sql:
                return execute(sql, params, many, context)
            waiting.set()
            result = execute(sql, params, many, context)
            acquired.set()
            return result

        def reserve():
            try:
                actor = get_user_model().objects.get(pk=self.other.pk)
                with connection.execute_wrapper(watch):
                    if clock_after_wait:
                        with patch("fleet.booking_services.timezone.now",
                                   side_effect=lambda: self.start if acquired.is_set() else self.start - timedelta(seconds=1)):
                            with self.assertRaises(BookingError):
                                create_booking(actor, self.car.pk, self.start, self.end)
                    else:
                        with self.assertRaises(BookingError):
                            create_booking(actor, self.car.pk, self.start, self.end)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Car.objects.select_for_update().get(pk=self.car.pk)
                update()
                task = pool.submit(reserve)
                self.assertTrue(waiting.wait(timeout=10), "Creation did not attempt the shared car lock")
            task.result(timeout=20)
        self.assertFalse(AuditEvent.objects.filter(actor=self.other, action="book").exists())

    def test_waiting_creation_reads_newly_committed_booking(self):
        self.waiting_creation(lambda: self.booking())
        self.assertEqual(Booking.objects.count(), 1)
        self.assertEqual(Booking.objects.get().owner_id, self.owner.pk)

    def test_waiting_creation_rechecks_committed_car_state(self):
        self.waiting_creation(lambda: Car.objects.filter(pk=self.car.pk).update(status=Car.Status.MAINTENANCE))
        self.assertFalse(Booking.objects.exists())
        self.car.refresh_from_db()
        self.assertEqual(self.car.status, Car.Status.MAINTENANCE)

    def test_waiting_creation_checks_clock_after_acquiring_the_car_lock(self):
        self.waiting_creation(lambda: None, clock_after_wait=True)
        self.assertFalse(Booking.objects.exists())
