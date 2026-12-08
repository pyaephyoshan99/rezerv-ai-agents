namespace Rezerv.Sample.Reservations;

public sealed class InMemoryReservationRepository : IReservationRepository
{
    private readonly Dictionary<Guid, Reservation> _reservations = new();

    public Reservation? Find(Guid id) => _reservations.GetValueOrDefault(id);

    public IReadOnlyList<Reservation> ForVenueOn(Guid venueId, DateOnly date) =>
        _reservations.Values
            .Where(r => r.VenueId == venueId && DateOnly.FromDateTime(r.Window.Start) == date)
            .ToList();

    public void Save(Reservation reservation) => _reservations[reservation.Id] = reservation;
}
