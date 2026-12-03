from django.urls import path

from fleet.views import catalog, health
from fleet.accounts import account, dispatcher, sign_in, sign_out
from fleet import booking_views, rental_views


urlpatterns = [
    path("", catalog, name="catalog"),
    path("health/", health, name="health"),
    path("login/", sign_in, name="login"),
    path("logout/", sign_out, name="logout"),
    path("account/", account, name="account"),
    path("dispatcher/", dispatcher, name="dispatcher"),
    path("dispatcher/cars/<int:pk>/status/", rental_views.car_status, name="car-status"),
    path("bookings/", rental_views.my_bookings, name="my-bookings"),
    path("bookings/search/", booking_views.search, name="booking-search"),
    path("bookings/new/<int:pk>/", booking_views.create, name="booking-create"),
    path("bookings/<int:pk>/", booking_views.detail, name="booking-detail"),
    path("bookings/<int:pk>/cancel/", booking_views.cancel, name="booking-cancel"),
    path("dispatcher/bookings/", booking_views.dispatcher_bookings, name="dispatcher-bookings"),
    path("dispatcher/bookings/<int:pk>/cancel/", booking_views.dispatcher_cancel, name="dispatcher-booking-cancel"),
    path("bookings/<int:pk>/start/", rental_views.rental_start, name="rental-start"),
    path("rentals/<int:pk>/", rental_views.rental_detail, name="rental-detail"),
    path("rentals/<int:pk>/return/", rental_views.rental_return, name="rental-return"),
    path("rentals/<int:pk>/confirm/", rental_views.rental_confirm, name="rental-confirm"),
]
