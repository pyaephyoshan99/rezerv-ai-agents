# Bookings that cross midnight are rejected

Venue staff report that they cannot create or edit a reservation that starts late in the evening and ends
after midnight, for example 23:00 to 01:00. The request fails with:

```
System.ArgumentException: End must be after start. (Parameter 'end')
   at Rezerv.Sample.Reservations.ReservationWindow..ctor(DateTime start, DateTime end)
   at Rezerv.Sample.Reservations.ReservationWindow.FromLocalTimes(DateOnly date, TimeOnly start, TimeOnly end)
```

Expected: a window from 23:00 to 01:00 on a given date is accepted and lasts two hours, ending the next day.
Windows where the end equals the start must still be rejected.
