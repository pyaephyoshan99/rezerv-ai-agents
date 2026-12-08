using Rezerv.Sample.Common;
using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Pricing;

/// <summary>
/// Prices a reservation: a cover charge per guest, then each pricing rule in order.
/// </summary>
public sealed class PriceCalculator
{
    private readonly Money _coverCharge;
    private readonly IReadOnlyList<IPricingRule> _rules;

    public PriceCalculator(Money coverCharge, IReadOnlyList<IPricingRule> rules)
    {
        _coverCharge = coverCharge;
        _rules = rules;
    }

    public PriceQuote Quote(Reservation reservation)
    {
        var price = _coverCharge.Multiply(reservation.PartySize);
        var lines = new List<string> { $"Cover charge x{reservation.PartySize}: {price.Amount}" };
        foreach (var rule in _rules)
        {
            var next = rule.Apply(price, reservation);
            if (next != price)
            {
                lines.Add($"{rule.Name}: {next.Amount}");
            }

            price = next;
        }

        return new PriceQuote(price, lines);
    }
}
