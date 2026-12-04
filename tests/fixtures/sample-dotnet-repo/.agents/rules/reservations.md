## Always compare booking times in the venue's time zone
- Use venue-local times for comparisons; never DateTime.Now or DateTime.UtcNow inside reservation logic.
- Why: example rule for tests.
- Applies to: src/Rezerv.Sample/Reservations/**
- Status: active

## Treat reservation windows as half-open intervals
- Start is inclusive and End is exclusive; touching windows do not overlap.
- Applies to: src/Rezerv.Sample/Reservations/**
- Status: proposed
