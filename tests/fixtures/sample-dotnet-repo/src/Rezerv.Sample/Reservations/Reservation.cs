namespace Rezerv.Sample.Reservations;

/// <summary>
/// A guest's booking at a venue. The window is in venue-local time.
/// </summary>
public sealed record Reservation(
    Guid Id,
    Guid VenueId,
    Guid GuestId,
    ReservationWindow Window,
    int PartySize,
    ReservationStatus Status)
{
    public bool IsActive => Status == ReservationStatus.Confirmed;

    public Reservation Cancel() => this with { Status = ReservationStatus.Cancelled };

    public Reservation MoveTo(ReservationWindow window) => this with { Window = window };
}
