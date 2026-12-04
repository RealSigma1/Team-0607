from django import forms

from .booking_services import BookingError, validate_interval


class IntervalForm(forms.Form):
    start = forms.DateTimeField(label="Начало (UTC)", input_formats=["%Y-%m-%dT%H:%M"],
                               widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    end = forms.DateTimeField(label="Окончание (UTC)", input_formats=["%Y-%m-%dT%H:%M"],
                             widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))

    def clean(self):
        data = super().clean()
        if "start" in data and "end" in data:
            try:
                validate_interval(data["start"], data["end"])
            except BookingError as error:
                raise forms.ValidationError(str(error)) from error
        return data


class DispatcherCancellationForm(forms.Form):
    reason = forms.CharField(label="Причина отмены", max_length=500, widget=forms.Textarea)


class SearchForm(IntervalForm):
    q = forms.CharField(label="Название автомобиля (необязательно)", max_length=120, required=False)
