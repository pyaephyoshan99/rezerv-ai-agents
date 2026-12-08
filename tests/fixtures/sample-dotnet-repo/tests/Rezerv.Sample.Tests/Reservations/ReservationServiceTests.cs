using Rezerv.Sample.Notifications;
using Rezerv.Sample.Reservations;
using Rezerv.Sample.Venues;

namespace Rezerv.Sample.Tests.Reservations;

public class ReservationServiceTests
{
    private static readonly DateOnly Friday = new(2026, 12, 4);

    private sealed class RecordingSender : INotificationSender
    {
        public List<string> Subjects { get; } = new();

        public void Send(Guid guestId, string subject, string body) => Subjects.Add(subject);
    }

    private static (ReservationService Service, Venue Venue, RecordingSender Sender) Setup(int capacity = 10)
    {
        var venues = new InMemoryVenueRepository();
        var venue = new Venue(
            Guid.NewGuid(),
            "Harbour Kitchen",
            "Europe/London",
            capacity,
            new OpeningHours().Set(DayOfWeek.Friday, new TimeOnly(12, 0), new TimeOnly(23, 0)));
        venues.Save(venue);
        var sender = new RecordingSender();
        var service = new ReservationService(
            venues, new InMemoryReservationRepository(), new ReservationNotifier(sender));
        return (service, venue, sender);
    }

    [Fact]
    public void Booking_confirms_and_notifies_the_guest()
    {
        var (service, venue, sender) = Setup();

        var reservation = service.Book(venue.Id, Guid.NewGuid(), Friday, new TimeOnly(19, 0), new TimeOnly(21, 0), 4);

        Assert.Equal(ReservationStatus.Confirmed, reservation.Status);
        Assert.Equal(new[] { "Your reservation is confirmed" }, sender.Subjects);
    }

    [Fact]
    public void Booking_outside_opening_hours_is_refused()
    {
        var (service, venue, _) = Setup();

        Assert.Throws<BookingException>(
            () => service.Book(venue.Id, Guid.NewGuid(), Friday, new TimeOnly(9, 0), new TimeOnly(10, 0), 2));
    }

    [Fact]
    public void Booking_beyond_capacity_is_refused()
    {
        var (service, venue, _) = Setup(capacity: 6);
        service.Book(venue.Id, Guid.NewGuid(), Friday, new TimeOnly(19, 0), new TimeOnly(21, 0), 4);

        Assert.Throws<BookingException>(
            () => service.Book(venue.Id, Guid.NewGuid(), Friday, new TimeOnly(20, 0), new TimeOnly(22, 0), 4));
    }

    [Fact]
    public void Cancelled_reservations_free_their_seats()
    {
        var (service, venue, _) = Setup(capacity: 6);
        var first = service.Book(venue.Id, Guid.NewGuid(), Friday, new TimeOnly(19, 0), new TimeOnly(21, 0), 4);
        service.Cancel(first.Id);

        var second = service.Book(venue.Id, Guid.NewGuid(), Friday, new TimeOnly(19, 0), new TimeOnly(21, 0), 4);

        Assert.True(second.IsActive);
    }
}
