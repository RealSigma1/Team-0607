from django.db import models


class Car(models.Model):
    inventory_code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=120)

    def __str__(self):
        return self.name


class LoginAttempt(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    window_started_at = models.DateTimeField(db_index=True)
    failures = models.PositiveSmallIntegerField(default=0)
    blocked_reported = models.BooleanField(default=False)
