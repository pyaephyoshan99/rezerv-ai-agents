using Rezerv.Sample.Common;

namespace Rezerv.Sample.Venues;

/// <summary>
/// Converts between UTC and a venue's local time.
/// </summary>
public sealed class VenueClock
{
    private readonly IClock _clock;

    public VenueClock(IClock clock)
    {
        _clock = clock;
    }

    public DateTime LocalNow(Venue venue) => TimeZoneInfo.ConvertTimeFromUtc(_clock.UtcNow, venue.TimeZone);

    public DateTime ToUtc(Venue venue, DateTime local) =>
        TimeZoneInfo.ConvertTimeToUtc(DateTime.SpecifyKind(local, DateTimeKind.Unspecified), venue.TimeZone);
}
