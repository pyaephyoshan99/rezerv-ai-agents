using Rezerv.Sample.Notifications;
using Rezerv.Sample.Venues;

namespace Rezerv.Sample.Reservations;

/// <summary>
/// Books, moves and cancels reservations. Checks opening hours and capacity, and notifies the guest.
/// </summary>
public sealed class ReservationService
{
    private readonly IVenueRepository _venues;
    private readonly IReservationRepository _reservations;
    private readonly ReservationNotifier _notifier;

    public ReservationService(
        IVenueRepository venues,
        IReservationRepository reservations,
        ReservationNotifier notifier)
    {
        _venues = venues;
        _reservations = reservations;
        _notifier = notifier;
    }

    public Reservation Book(Guid venueId, Guid guestId, DateOnly date, TimeOnly start, TimeOnly end, int partySize)
    {
        var venue = _venues.Find(venueId) ?? throw new BookingException("Unknown venue.");
        if (partySize <= 0)
        {
            throw new BookingException("Party size must be at least 1.");
        }

        if (!venue.Hours.Covers(date, start, end))
        {
            throw new BookingException("The venue is closed at that time.");
        }

        var window = ReservationWindow.FromLocalTimes(date, start, end);
        EnsureCapacity(venue, window, partySize, ignore: null);

        var reservation = new Reservation(
            Guid.NewGuid(), venueId, guestId, window, partySize, ReservationStatus.Confirmed);
        _reservations.Save(reservation);
        _notifier.Confirmed(reservation);
        return reservation;
    }

    public Reservation Reschedule(Guid reservationId, DateOnly date, TimeOnly start, TimeOnly end)
    {
        var existing = _reservations.Find(reservationId) ?? throw new BookingException("Unknown reservation.");
        var venue = _venues.Find(existing.VenueId) ?? throw new BookingException("Unknown venue.");
        if (!venue.Hours.Covers(date, start, end))
        {
            throw new BookingException("The venue is closed at that time.");
        }

        var window = ReservationWindow.FromLocalTimes(date, start, end);
        EnsureCapacity(venue, window, existing.PartySize, ignore: existing.Id);

        var moved = existing.MoveTo(window);
        _reservations.Save(moved);
        _notifier.Rescheduled(moved);
        return moved;
    }

    public Reservation Cancel(Guid reservationId)
    {
        var existing = _reservations.Find(reservationId) ?? throw new BookingException("Unknown reservation.");
        var cancelled = existing.Cancel();
        _reservations.Save(cancelled);
        _notifier.Cancelled(cancelled);
        return cancelled;
    }

    private void EnsureCapacity(Venue venue, ReservationWindow window, int partySize, Guid? ignore)
    {
        var seated = _reservations
            .ForVenueOn(venue.Id, DateOnly.FromDateTime(window.Start))
            .Where(r => r.IsActive && r.Id != ignore && r.Window.Overlaps(window))
            .Sum(r => r.PartySize);
        if (seated + partySize > venue.Capacity)
        {
            throw new BookingException("The venue is full at that time.");
        }
    }
}
