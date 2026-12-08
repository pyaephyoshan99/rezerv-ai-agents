using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Notifications;

/// <summary>
/// Tells guests about changes to their reservations.
/// </summary>
public sealed class ReservationNotifier
{
    private readonly INotificationSender _sender;

    public ReservationNotifier(INotificationSender sender)
    {
        _sender = sender;
    }

    public void Confirmed(Reservation reservation) =>
        _sender.Send(reservation.GuestId, "Your reservation is confirmed", Describe(reservation));

    public void Rescheduled(Reservation reservation) =>
        _sender.Send(reservation.GuestId, "Your reservation has moved", Describe(reservation));

    public void Cancelled(Reservation reservation) =>
        _sender.Send(reservation.GuestId, "Your reservation is cancelled", Describe(reservation));

    private static string Describe(Reservation reservation) =>
        $"{reservation.PartySize} guests, {reservation.Window.Start:yyyy-MM-dd HH:mm} to {reservation.Window.End:HH:mm}";
}
