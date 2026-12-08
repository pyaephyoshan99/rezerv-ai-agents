using Rezerv.Sample.Common;

namespace Rezerv.Sample.Pricing;

/// <summary>
/// The price of a reservation, with one line per rule that changed it.
/// </summary>
public sealed record PriceQuote(Money Total, IReadOnlyList<string> Lines);
