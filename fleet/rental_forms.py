from django import forms

from .models import Car


class ReturnForm(forms.Form):
    odometer = forms.IntegerField(label="Показание одометра", min_value=0, max_value=999999999)


class InspectionForm(ReturnForm):
    car_status = forms.ChoiceField(label="Результат осмотра", choices=[
        (Car.Status.AVAILABLE, "Доступен"), (Car.Status.MAINTENANCE, "На обслуживание"),
    ])
    reason = forms.CharField(label="Описание осмотра", max_length=500, widget=forms.Textarea)
