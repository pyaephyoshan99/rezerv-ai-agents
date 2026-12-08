namespace Rezerv.Sample.Venues;

/// <summary>
/// A place guests can book. Times at a venue are always in its own time zone.
/// </summary>
public sealed record Venue(Guid Id, string Name, string TimeZoneId, int Capacity, OpeningHours Hours)
{
    public TimeZoneInfo TimeZone => TimeZoneInfo.FindSystemTimeZoneById(TimeZoneId);
}
