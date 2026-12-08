using Rezerv.Sample.Common;

namespace Rezerv.Sample.Tests.Common;

public class MoneyTests
{
    [Fact]
    public void Multiply_rounds_half_away_from_zero()
    {
        Assert.Equal(new Money(0.13m, "EUR"), new Money(0.25m, "EUR").Multiply(0.5m));
    }

    [Fact]
    public void Adding_different_currencies_is_refused()
    {
        Assert.Throws<InvalidOperationException>(() => new Money(1m, "EUR").Add(new Money(1m, "GBP")));
    }
}
