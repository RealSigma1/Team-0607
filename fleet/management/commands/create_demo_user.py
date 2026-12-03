from getpass import getpass

from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from fleet.access import CLIENT_GROUP, DISPATCHER_GROUP


class Command(BaseCommand):
    help = "Create a local training account and assign a DrivePoint role."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("role", choices=[CLIENT_GROUP, DISPATCHER_GROUP])

    def handle(self, *args, **options):
        user_model = get_user_model()
        username = user_model.normalize_username(options["username"].strip())
        user = user_model(username=username)
        try:
            user.full_clean(exclude=["password"])
            password = getpass("Password: ")
            if password != getpass("Repeat password: "):
                raise CommandError("Passwords do not match.")
            if not password.strip():
                raise CommandError("Password cannot be empty.")
            password_validation.validate_password(password, user)
            with transaction.atomic():
                user.set_password(password)
                user.save(force_insert=True)
                group, _ = Group.objects.get_or_create(name=options["role"])
                user.groups.add(group)
        except ValidationError as error:
            raise CommandError(str(error)) from error
        except IntegrityError as error:
            raise CommandError("Could not create the account. Check that the username is unused.") from error
        self.stdout.write(self.style.SUCCESS("Training account created."))
