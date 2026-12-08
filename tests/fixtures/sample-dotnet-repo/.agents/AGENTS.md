# Rezerv.Sample

A tiny .NET 8 solution used as the target repo in `rezerv-agents` tests. It stands in for `rezerv-backend`.

## Layout
- `src/Rezerv.Sample/`: class library, one folder per area:
  - `Reservations/`: booking, moving and cancelling (`ReservationService`); `ReservationWindow` is a booked time window.
  - `Venues/`: venues, opening hours and venue-local time.
  - `Pricing/`: cover charge plus pricing rules (peak hours, large parties).
  - `Guests/`, `Notifications/`, `Common/` (`Money`, `IClock`).
  - `Payments/`: deposits. Changes here need a human.
- `tests/Rezerv.Sample.Tests/`: xUnit tests, mirroring the `src` folder structure.

## Commands
- Build: `dotnet build --nologo`
- Test: `dotnet test --nologo`
- Format check: `dotnet format --verify-no-changes`

## Conventions
- Nullable reference types are on and warnings are errors.
- Test names describe behaviour in snake_case sentences, e.g. `Touching_windows_do_not_overlap`.
- One test class per production class, in the matching folder.
