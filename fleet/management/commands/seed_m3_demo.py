"""Create new, isolated training records; never resets or deletes existing records."""
import json
import secrets
import sys
from datetime import timedelta
from getpass import getpass

from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from fleet.access import CLIENT_GROUP, DISPATCHER_GROUP
from fleet.models import Booking, Car


class Command(BaseCommand):
    help = "Create M3-only training accounts, a car and a current booking (M2 integration fixture)."

    def add_arguments(self, parser):
        parser.add_argument("--password-stdin", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        password = sys.stdin.readline().rstrip("\r\n") if options["password_stdin"] else getpass("Demo password: ")
        if not password.strip():
            raise CommandError("A non-empty training password is required.")
        password_validation.validate_password(password)
        prefix = "m3-" + secrets.token_hex(4)
        result = {"accounts": {}}
        for label, role in [("client_a", CLIENT_GROUP), ("client_b", CLIENT_GROUP), ("dispatcher", DISPATCHER_GROUP)]:
            user = get_user_model().objects.create_user(f"{prefix}-{label}", password=password)
            group, _ = Group.objects.get_or_create(name=role)
            user.groups.add(group)
            result["accounts"][label] = user.username
            if label == "client_a":
                owner = user
        car = Car.objects.create(inventory_code=prefix, name="Учебный автомобиль M3", odometer=1000)
        now = timezone.now()
        booking = Booking.objects.create(owner=owner, car=car, start=now - timedelta(minutes=5), end=now + timedelta(hours=1))
        result.update(booking_id=booking.pk, car_id=car.pk, odometer=car.odometer)
        self.stdout.write(json.dumps(result, ensure_ascii=False))
