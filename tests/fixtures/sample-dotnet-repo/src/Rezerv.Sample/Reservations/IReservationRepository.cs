namespace Rezerv.Sample.Reservations;

public interface IReservationRepository
{
    Reservation? Find(Guid id);

    IReadOnlyList<Reservation> ForVenueOn(Guid venueId, DateOnly date);

    void Save(Reservation reservation);
}
