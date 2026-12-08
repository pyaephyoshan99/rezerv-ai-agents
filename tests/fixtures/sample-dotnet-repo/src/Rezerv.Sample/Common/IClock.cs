namespace Rezerv.Sample.Common;

/// <summary>
/// The current time. Inject it instead of reading DateTime.UtcNow, so tests can control time.
/// </summary>
public interface IClock
{
    DateTime UtcNow { get; }
}
