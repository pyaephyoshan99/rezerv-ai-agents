using Rezerv.Sample.Common;
using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Pricing;

/// <summary>
/// Adds a percentage when the reservation starts within peak hours (venue-local time).
/// </summary>
public sealed class PeakHourSurcharge : IPricingRule
{
    private readonly TimeOnly _from;
    private readonly TimeOnly _to;
    private readonly decimal _percent;

    public PeakHourSurcharge(TimeOnly from, TimeOnly to, decimal percent)
    {
        _from = from;
        _to = to;
        _percent = percent;
    }

    public string Name => $"Peak hours {_from:HH:mm}-{_to:HH:mm} (+{_percent}%)";

    public Money Apply(Money price, Reservation reservation)
    {
        var start = TimeOnly.FromDateTime(reservation.Window.Start);
        return start >= _from && start < _to ? price.Multiply(1 + (_percent / 100m)) : price;
    }
}
