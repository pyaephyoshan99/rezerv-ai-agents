namespace Rezerv.Sample.Venues;

/// <summary>
/// Opening hours per day of the week, in venue-local time. A day without hours is closed.
/// </summary>
public sealed class OpeningHours
{
    private readonly Dictionary<DayOfWeek, (TimeOnly Open, TimeOnly Close)> _days = new();

    public OpeningHours Set(DayOfWeek day, TimeOnly open, TimeOnly close)
    {
        _days[day] = (open, close);
        return this;
    }

    public bool IsClosedOn(DayOfWeek day) => !_days.ContainsKey(day);

    /// <summary>
    /// True if the venue is open for the whole local window from start to end on the given date.
    /// </summary>
    public bool Covers(DateOnly date, TimeOnly start, TimeOnly end)
    {
        if (!_days.TryGetValue(date.DayOfWeek, out var hours))
        {
            return false;
        }

        return start >= hours.Open && end <= hours.Close;
    }
}
