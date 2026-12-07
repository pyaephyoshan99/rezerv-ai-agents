# Rezerv.Sample

A tiny .NET 8 solution used as the target repo in `rezerv-agents` tests. It stands in for `rezerv-backend`.

## Layout
- `src/Rezerv.Sample/`: class library. `Reservations/ReservationWindow.cs` models a booked time window.
- `tests/Rezerv.Sample.Tests/`: xUnit tests, mirroring the `src` folder structure.

## Commands
- Build: `dotnet build --nologo`
- Test: `dotnet test --nologo`
- Format check: `dotnet format --verify-no-changes`

## Conventions
- Nullable reference types are on and warnings are errors.
- Test names describe behaviour in snake_case sentences, e.g. `Touching_windows_do_not_overlap`.
- One test class per production class, in the matching folder.
