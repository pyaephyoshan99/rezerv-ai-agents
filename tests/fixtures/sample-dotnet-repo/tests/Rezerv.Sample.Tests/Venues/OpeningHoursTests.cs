using Rezerv.Sample.Venues;

namespace Rezerv.Sample.Tests.Venues;

public class OpeningHoursTests
{
    private static readonly DateOnly Friday = new(2026, 12, 4);

    [Fact]
    public void A_window_inside_the_hours_is_covered()
    {
        var hours = new OpeningHours().Set(DayOfWeek.Friday, new TimeOnly(17, 0), new TimeOnly(23, 0));

        Assert.True(hours.Covers(Friday, new TimeOnly(18, 0), new TimeOnly(20, 0)));
    }

    [Fact]
    public void A_closed_day_covers_nothing()
    {
        var hours = new OpeningHours().Set(DayOfWeek.Monday, new TimeOnly(17, 0), new TimeOnly(23, 0));

        Assert.True(hours.IsClosedOn(DayOfWeek.Friday));
        Assert.False(hours.Covers(Friday, new TimeOnly(18, 0), new TimeOnly(20, 0)));
    }
}
