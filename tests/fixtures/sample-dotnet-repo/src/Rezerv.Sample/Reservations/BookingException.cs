namespace Rezerv.Sample.Reservations;

/// <summary>
/// A booking request that cannot be accepted. The message is safe to show to the guest.
/// </summary>
public sealed class BookingException : Exception
{
    public BookingException(string message)
        : base(message)
    {
    }
}
