using Rezerv.Sample.Common;
using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Pricing;

/// <summary>
/// Takes a percentage off for large parties.
/// </summary>
public sealed class PartySizeDiscount : IPricingRule
{
    private readonly int _minimumPartySize;
    private readonly decimal _percent;

    public PartySizeDiscount(int minimumPartySize, decimal percent)
    {
        _minimumPartySize = minimumPartySize;
        _percent = percent;
    }

    public string Name => $"Parties of {_minimumPartySize}+ (-{_percent}%)";

    public Money Apply(Money price, Reservation reservation) =>
        reservation.PartySize >= _minimumPartySize ? price.Multiply(1 - (_percent / 100m)) : price;
}
