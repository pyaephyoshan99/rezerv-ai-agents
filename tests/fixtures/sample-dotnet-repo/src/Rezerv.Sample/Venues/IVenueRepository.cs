namespace Rezerv.Sample.Venues;

public interface IVenueRepository
{
    Venue? Find(Guid id);

    void Save(Venue venue);
}
