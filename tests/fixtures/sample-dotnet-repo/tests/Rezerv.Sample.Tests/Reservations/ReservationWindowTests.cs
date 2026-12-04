using Rezerv.Sample.Reservations;

namespace Rezerv.Sample.Tests.Reservations;

public class ReservationWindowTests
{
    private static readonly DateOnly Day = new(2026, 12, 4);

    [Fact]
    public void Overlapping_windows_overlap()
    {
        var a = ReservationWindow.FromLocalTimes(Day, new TimeOnly(18, 0), new TimeOnly(20, 0));
        var b = ReservationWindow.FromLocalTimes(Day, new TimeOnly(19, 0), new TimeOnly(21, 0));

        Assert.True(a.Overlaps(b));
        Assert.True(b.Overlaps(a));
    }

    [Fact]
    public void Touching_windows_do_not_overlap()
    {
        var a = ReservationWindow.FromLocalTimes(Day, new TimeOnly(18, 0), new TimeOnly(20, 0));
        var b = ReservationWindow.FromLocalTimes(Day, new TimeOnly(20, 0), new TimeOnly(22, 0));

        Assert.False(a.Overlaps(b));
    }

    [Fact]
    public void End_before_start_is_rejected()
    {
        Assert.Throws<ArgumentException>(
            () => new ReservationWindow(new DateTime(2026, 12, 4, 20, 0, 0), new DateTime(2026, 12, 4, 18, 0, 0)));
    }

    [Fact]
    public void Duration_is_end_minus_start()
    {
        var w = ReservationWindow.FromLocalTimes(Day, new TimeOnly(18, 30), new TimeOnly(20, 0));

        Assert.Equal(TimeSpan.FromMinutes(90), w.Duration);
    }
}
