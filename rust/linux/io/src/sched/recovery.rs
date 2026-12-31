//! Gives a thread that was put back to normal scheduling its realtime priority again, once it is
//! seen asleep. SIGXCPU puts every thread back, also those that did nothing wrong.
//!
//! Once for each time a thread asks for the priority: a stream's threads ask when they start, and
//! after the capture or the encoder opened anew. One that works too long a second time stays an
//! ordinary one, so none gets the priority back again and again.
use super::{REALTIME, RESET_ON_FORK, make_realtime, set_policy};
use std::{
    sync::{
        Mutex, Once,
        atomic::{AtomicI32, Ordering},
    },
    time::Duration,
};

static WAKE: AtomicI32 = AtomicI32::new(-1);
// A guard clears its slot before restoring the original policy. Holding only
// the individual lock keeps a slow rtkit call off unrelated threads.
static RETRY: [Mutex<Retry>; REALTIME.len()] = [const {
    Mutex::new(Retry {
        priority: 0,
        tries: 0,
    })
}; REALTIME.len()];
struct Retry {
    priority: i32,
    /// What is left of [`TRIES`]; 0 once the thread has had its return.
    tries: u8,
}
/// How often a thread may be raised for its one return. It can wake meanwhile, and rtkit grants
/// 25 requests in 20 seconds.
const TRIES: u8 = 4;

/// Priority 0 for a thread that gives its own up.
pub(super) fn arm(slot: usize, priority: i32) {
    *RETRY[slot].lock().unwrap_or_else(|e| e.into_inner()) = Retry {
        priority,
        tries: if priority > 0 { TRIES } else { 0 },
    };
}

pub(super) fn start() {
    static START: Once = Once::new();
    START.call_once(|| {
        // SAFETY: eventfd returns a new descriptor or -1. The process owns it
        // for the lifetime of the signal handler.
        let fd = unsafe { libc::eventfd(0, libc::EFD_CLOEXEC) };
        if fd < 0 {
            return;
        }
        if std::thread::Builder::new()
            .name("rt-recovery".into())
            .spawn(move || monitor(fd))
            .is_ok()
        {
            WAKE.store(fd, Ordering::Release);
        } else {
            // SAFETY: the descriptor was never published.
            unsafe { libc::close(fd) };
        }
    });
}

/// Async-signal-safe. The handler restores errno.
pub(super) fn notify() {
    let fd = WAKE.load(Ordering::Acquire);
    if fd >= 0 {
        let one = 1_u64;
        // SAFETY: write takes the eight bytes of a live counter. An eventfd
        // cannot fill at one notification per realtime overrun.
        unsafe { libc::write(fd, (&raw const one).cast(), 8) };
    }
}

/// When the first look at the threads comes after one was put back, how often they are looked at
/// from then on, and for how long. A look every 50 ms would meet a stream of 60, 120 or 240 fps at
/// the same place of each picture, where its thread may always be at work.
const WAIT: Duration = Duration::from_millis(250);
const LOOK: Duration = Duration::from_millis(47);
const LOOKS: u32 = 38;

fn monitor(fd: i32) {
    let mut count = 0_u64;
    loop {
        // SAFETY: this is the only reader, with an eight-byte destination.
        if unsafe { libc::read(fd, (&raw mut count).cast(), 8) } < 0 {
            if std::io::Error::last_os_error().kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return;
        }
        std::thread::sleep(WAIT);
        let mut returned = 0;
        for _ in 0..LOOKS {
            let mut waits = false;
            for index in 0..REALTIME.len() {
                match look(index) {
                    Look::Nothing => {}
                    Look::Awake => waits = true,
                    Look::Returned => returned += 1,
                }
            }
            if !waits {
                break;
            }
            std::thread::sleep(LOOK);
        }
        tracing::warn!(
            count,
            returned,
            "realtime threads worked too long without a pause and went back to normal priority; one that was seen asleep since then has it again, once"
        );
    }
}

#[derive(Debug, PartialEq)]
enum Look {
    /// It is realtime, or has had its return.
    Nothing,
    /// It works. A thread that spins is never seen otherwise.
    Awake,
    Returned,
}
fn look(index: usize) -> Look {
    let mut retry = RETRY[index].lock().unwrap_or_else(|e| e.into_inner());
    let tid = REALTIME[index].load(Ordering::Acquire);
    // SAFETY: a departed thread simply returns an error.
    let policy = unsafe { libc::sched_getscheduler(tid) };
    if retry.tries == 0 || tid == 0 || policy & !RESET_ON_FORK != libc::SCHED_OTHER {
        return Look::Nothing;
    }
    if !asleep(tid) {
        return Look::Awake;
    }
    retry.tries -= 1;
    if !make_realtime(tid, retry.priority) {
        return Look::Nothing;
    }
    // The kernel forgets what a thread worked before only when it wakes as a realtime one. rtkit
    // takes a moment: raised after it woke, the thread would be over its limit at once.
    if !asleep(tid) {
        let _ = set_policy(tid, libc::SCHED_OTHER | RESET_ON_FORK, 0);
        return Look::Awake;
    }
    retry.tries = 0;
    Look::Returned
}
/// Runnable, stopped and uninterruptible threads are not.
fn asleep(tid: i32) -> bool {
    std::fs::read_to_string(format!("/proc/self/task/{tid}/stat")).is_ok_and(|stat| {
        stat.rsplit_once(") ")
            .is_some_and(|(_, fields)| fields.starts_with("S "))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sched::{Raised, tests::alone, thread_id};
    use std::time::Instant;

    fn realtime() -> bool {
        // SAFETY: 0 is the calling thread.
        unsafe { libc::sched_getscheduler(0) & !RESET_ON_FORK != libc::SCHED_OTHER }
    }
    fn work(time: Duration) {
        let start = Instant::now();
        while start.elapsed() < time {
            std::hint::black_box(0);
        }
    }
    /// What `run` tells on a realtime thread, or None, saying so, where there is no such priority.
    fn raised<T: Send + 'static>(run: impl FnOnce() -> T + Send + 'static) -> Option<T> {
        let _turn = alone();
        std::thread::spawn(|| {
            let raised = Raised::realtime(5);
            if !raised.is_realtime() {
                eprintln!("not run: no realtime priority here");
                return None;
            }
            Some(run())
        })
        .join()
        .unwrap()
    }

    /// At 120 pictures a second it is asleep for a fifth of the time, so one look often misses it.
    #[test]
    fn a_busy_stream_thread_is_realtime_again_after_one_long_stretch() {
        let back = raised(|| {
            work(Duration::from_millis(170));
            let lost = !realtime();
            let start = Instant::now();
            while !realtime() && start.elapsed() < Duration::from_secs(5) {
                work(Duration::from_micros(6500));
                std::thread::sleep(Duration::from_micros(1800));
            }
            (lost, realtime(), start.elapsed())
        });
        if let Some((lost, again, after)) = back {
            eprintln!("realtime again after {after:?}");
            assert!(lost && again);
        }
    }

    /// It sleeps in between, so every look could find it asleep.
    #[test]
    fn a_thread_that_works_too_long_again_and_again_returns_once() {
        let stretches = raised(|| {
            let start = Instant::now();
            let mut stretches = 0;
            while start.elapsed() < Duration::from_secs(4) {
                stretches += u32::from(realtime());
                work(Duration::from_millis(150));
                std::thread::sleep(Duration::from_millis(50));
            }
            stretches
        });
        if let Some(stretches) = stretches {
            assert_eq!(stretches, 2, "at the start, and after its one return");
        }
    }

    /// A return in vain counts too: the thread may wake while it is raised.
    #[test]
    fn a_thread_is_raised_a_bounded_number_of_times() {
        let _turn = alone();
        // The other tests' threads take the first free place, never this one.
        let index = REALTIME.len() - 1;
        let (end, wait) = std::sync::mpsc::channel::<()>();
        let (tell, told) = std::sync::mpsc::channel();
        let thread = std::thread::spawn(move || {
            tell.send(thread_id()).unwrap();
            let _ = wait.recv();
        });
        let tid = told.recv().unwrap();
        std::thread::sleep(Duration::from_millis(20));
        arm(index, 5);
        REALTIME[index].store(tid, Ordering::Release);
        let looks: Vec<_> = (0..10)
            .map(|_| {
                let seen = look(index);
                let _ = set_policy(tid, libc::SCHED_OTHER | RESET_ON_FORK, 0);
                seen
            })
            .collect();
        REALTIME[index].store(0, Ordering::Release);
        arm(index, 0);
        drop(end);
        thread.join().unwrap();
        let returns = looks.iter().filter(|look| **look == Look::Returned);
        assert!(returns.count() <= 1);
        assert!(
            looks[TRIES as usize..]
                .iter()
                .all(|look| *look == Look::Nothing)
        );
    }
}
