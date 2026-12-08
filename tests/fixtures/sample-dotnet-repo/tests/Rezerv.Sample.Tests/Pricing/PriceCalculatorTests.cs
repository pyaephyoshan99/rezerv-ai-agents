using Rezerv.Sample.Common;
using Rezerv.Sample.Pricing;
using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Tests.Pricing;

public class PriceCalculatorTests
{
    private static Reservation At(int hour, int partySize) => new(
        Guid.NewGuid(),
        Guid.NewGuid(),
        Guid.NewGuid(),
        ReservationWindow.FromLocalTimes(new DateOnly(2026, 12, 4), new TimeOnly(hour, 0), new TimeOnly(hour + 2, 0)),
        partySize,
        ReservationStatus.Confirmed);

    [Fact]
    public void Peak_hours_add_a_surcharge()
    {
        var calculator = new PriceCalculator(
            new Money(10m, "EUR"),
            new IPricingRule[] { new PeakHourSurcharge(new TimeOnly(19, 0), new TimeOnly(21, 0), 20m) });

        Assert.Equal(new Money(48m, "EUR"), calculator.Quote(At(19, 4)).Total);
        Assert.Equal(new Money(40m, "EUR"), calculator.Quote(At(17, 4)).Total);
    }

    [Fact]
    public void Large_parties_get_a_discount()
    {
        var calculator = new PriceCalculator(
            new Money(10m, "EUR"), new IPricingRule[] { new PartySizeDiscount(8, 10m) });

        Assert.Equal(new Money(72m, "EUR"), calculator.Quote(At(12, 8)).Total);
    }
}
