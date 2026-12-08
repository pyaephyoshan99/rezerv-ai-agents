namespace Rezerv.Sample.Venues;

public sealed class InMemoryVenueRepository : IVenueRepository
{
    private readonly Dictionary<Guid, Venue> _venues = new();

    public Venue? Find(Guid id) => _venues.GetValueOrDefault(id);

    public void Save(Venue venue) => _venues[venue.Id] = venue;
}
