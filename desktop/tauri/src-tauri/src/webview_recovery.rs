use std::{
    collections::VecDeque,
    time::{Duration, Instant},
};

pub(super) fn recent(now: Instant, previous: Option<Instant>) -> bool {
    previous.is_some_and(|at| now.saturating_duration_since(at) < Duration::from_secs(60))
}

pub(super) struct FailureEpisode {
    reports: VecDeque<Instant>,
    threshold: usize,
    offered_restart: bool,
}

impl FailureEpisode {
    pub(super) fn new(threshold: usize) -> Self {
        Self {
            reports: VecDeque::with_capacity(threshold),
            threshold,
            offered_restart: false,
        }
    }

    pub(super) fn should_offer(&mut self, now: Instant, foreground: bool) -> bool {
        self.reports.retain(|&at| recent(now, Some(at)));
        if self.reports.is_empty() {
            self.offered_restart = false;
        }
        if self.reports.len() == self.threshold {
            self.reports.pop_front();
        }
        self.reports.push_back(now);
        if self.reports.len() < self.threshold || !foreground || self.offered_restart {
            return false;
        }
        self.offered_restart = true;
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn transient_and_background_hangs_stay_quiet_and_each_persistent_hang_offers_once() {
        let mut hang = FailureEpisode::new(2);
        let start = Instant::now();
        let at = |seconds| start + Duration::from_secs(seconds);
        assert!(!hang.should_offer(at(0), true));
        assert!(!hang.should_offer(at(15), false));
        assert!(hang.should_offer(at(30), true));
        assert!(!hang.should_offer(at(45), true));
        assert!(!hang.should_offer(at(120), true));
        assert!(hang.should_offer(at(135), true));
    }

    #[test]
    fn gpu_exits_require_three_in_a_minute_and_a_quiet_period_to_offer_again() {
        let mut gpu = FailureEpisode::new(3);
        let start = Instant::now();
        let at = |seconds| start + Duration::from_secs(seconds);
        assert!(!gpu.should_offer(at(0), true));
        assert!(!gpu.should_offer(at(40), true));
        assert!(!gpu.should_offer(at(70), true));
        assert!(gpu.should_offer(at(80), true));
        assert!(!gpu.should_offer(at(85), true));
        assert!(!gpu.should_offer(at(150), true));
        assert!(!gpu.should_offer(at(155), true));
        assert!(gpu.should_offer(at(160), true));
    }
}
