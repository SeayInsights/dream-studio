//! A UTC instant that prints the way Python's `datetime.isoformat()` does.

/// Whole seconds since the epoch plus microseconds, as `datetime.now(UTC)` carries them.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Instant {
    pub secs: i64,
    pub micros: u32,
}

impl Instant {
    pub fn new(secs: i64, micros: u32) -> Self {
        Instant { secs, micros }
    }

    pub fn now() -> Self {
        let d = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default();
        Instant::new(d.as_secs() as i64, d.subsec_micros())
    }

    /// `now + timedelta(seconds=seconds)`; the delay rounds to a whole microsecond, ties to even,
    /// as `timedelta` does.
    pub fn plus_seconds(self, seconds: f64) -> Self {
        let delta = (seconds * 1e6).round_ties_even() as i64;
        let total = self.secs * 1_000_000 + i64::from(self.micros) + delta;
        Instant::new(
            total.div_euclid(1_000_000),
            total.rem_euclid(1_000_000) as u32,
        )
    }

    /// `datetime.isoformat()` of a UTC datetime: `+00:00`, fractional part only when non-zero.
    pub fn isoformat(self) -> String {
        ds_events::writer::isoformat(self.secs, self.micros)
    }
}
