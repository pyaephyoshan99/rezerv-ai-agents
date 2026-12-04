namespace Rezerv.Sample.Reservations;

/// <summary>
/// A booked time window at a venue. Start is inclusive, End is exclusive.
/// </summary>
public sealed record ReservationWindow
{
    public ReservationWindow(DateTime start, DateTime end)
    {
        if (end <= start)
        {
            throw new ArgumentException("End must be after start.", nameof(end));
        }

        Start = start;
        End = end;
    }

    public DateTime Start { get; }

    public DateTime End { get; }

    public TimeSpan Duration => End - Start;

    /// <summary>
    /// Builds a window from a venue-local date and start/end times of day.
    /// </summary>
    public static ReservationWindow FromLocalTimes(DateOnly date, TimeOnly start, TimeOnly end)
    {
        return new ReservationWindow(date.ToDateTime(start), date.ToDateTime(end));
    }

    /// <summary>
    /// True if the two windows share any moment in time. Touching windows (one ends when the other starts)
    /// do not overlap.
    /// </summary>
    public bool Overlaps(ReservationWindow other)
    {
        ArgumentNullException.ThrowIfNull(other);
        return Start < other.End && other.Start < End;
    }
}
