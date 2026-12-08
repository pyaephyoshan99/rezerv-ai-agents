using Rezerv.Sample.Common;
using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Pricing;

/// <summary>
/// Adjusts a running price. Rules run in the order they are registered.
/// </summary>
public interface IPricingRule
{
    string Name { get; }

    Money Apply(Money price, Reservation reservation);
}
