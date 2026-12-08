namespace Rezerv.Sample.Guests;

/// <summary>
/// Guests by id. Emails are unique, compared case-insensitively.
/// </summary>
public sealed class GuestDirectory
{
    private readonly Dictionary<Guid, Guest> _guests = new();

    public Guest Register(string name, string email, bool isVip = false)
    {
        if (_guests.Values.Any(g => string.Equals(g.Email, email, StringComparison.OrdinalIgnoreCase)))
        {
            throw new InvalidOperationException($"A guest with email {email} already exists.");
        }

        var guest = new Guest(Guid.NewGuid(), name, email, isVip);
        _guests[guest.Id] = guest;
        return guest;
    }

    public Guest? Find(Guid id) => _guests.GetValueOrDefault(id);
}
