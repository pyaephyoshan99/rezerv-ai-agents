using Rezerv.Sample.Common;
using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Payments;

/// <summary>
/// Whether a reservation needs a deposit, and how much. Changes here need a human (see .agents/config.yaml).
/// </summary>
public sealed class DepositPolicy
{
    private readonly int _minimumPartySize;
    private readonly Money _perGuest;

    public DepositPolicy(int minimumPartySize, Money perGuest)
    {
        _minimumPartySize = minimumPartySize;
        _perGuest = perGuest;
    }

    public Money? DepositFor(Reservation reservation) =>
        reservation.PartySize >= _minimumPartySize ? _perGuest.Multiply(reservation.PartySize) : null;
}
