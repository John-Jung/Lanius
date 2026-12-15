//! Coordinate native close requests with the webview's final workspace save.

#[cfg(target_os = "macos")]
pub const QUIT_MENU_ID: &str = "lanius-quit";

#[cfg(target_os = "macos")]
pub fn menu(app: &tauri::AppHandle) -> tauri::Result<tauri::menu::Menu<tauri::Wry>> {
    use tauri::menu::{Menu, MenuItem, MenuItemKind, PredefinedMenuItem};

    let menu = Menu::default(app)?;
    let quit_text = PredefinedMenuItem::quit(app, None)?.text()?;
    // The default macOS Quit item calls NSApplication.terminate directly,
    // bypassing the runtime's cancellable ExitRequested event. Replace that
    // item in the default menu while retaining native editing/window items.
    for item in menu.items()? {
        if let MenuItemKind::Submenu(submenu) = item {
            for (index, child) in submenu.items()?.into_iter().enumerate() {
                if let MenuItemKind::Predefined(predefined) = child {
                    if predefined.text()? == quit_text {
                        let quit = MenuItem::with_id(
                            app,
                            QUIT_MENU_ID,
                            &quit_text,
                            true,
                            Some("CmdOrCtrl+Q"),
                        )?;
                        submenu.remove_at(index)?;
                        submenu.insert(&quit, index)?;
                    }
                }
            }
        }
    }
    Ok(menu)
}

use std::time::{Duration, Instant};

/// How long the UI may hold a close request before another Close/Quit
/// overrides it. Longer than the UI's own save timeout, so a working UI
/// always gets to report its failure first.
pub const FORCE_AFTER: Duration = Duration::from_secs(20);

#[derive(Default)]
pub struct Shutdown {
    ui_ready: bool,
    requested: bool,
    requested_at: Option<Instant>,
    confirming: bool,
    finishing: bool,
    pub approved: bool,
}

impl Shutdown {
    /// A request made during startup is delivered when the UI registers.
    pub fn request(&mut self) -> bool {
        if self.requested {
            return false;
        }
        self.requested = true;
        self.requested_at = Some(Instant::now());
        self.ui_ready
    }

    /// A repeated close request after the UI has held the first one for
    /// FORCE_AFTER. A hung webview or a save that keeps failing must not
    /// leave the window impossible to close.
    pub fn force_due(&self, now: Instant) -> bool {
        self.requested
            && !self.finishing
            && !self.confirming
            && self
                .requested_at
                .is_some_and(|at| now.saturating_duration_since(at) >= FORCE_AFTER)
    }

    pub fn ready(&mut self) -> bool {
        self.ui_ready = true;
        self.requested && !self.finishing
    }

    pub fn hold_for_confirmation(&mut self) {
        if self.requested && !self.finishing {
            self.confirming = true;
        }
    }

    pub fn cancel(&mut self) -> Result<(), String> {
        if self.finishing {
            return Err("the engine is already shutting down".to_string());
        }
        self.requested = false;
        self.requested_at = None;
        self.confirming = false;
        Ok(())
    }

    pub fn begin_finish(&mut self) -> Result<(), String> {
        if !self.requested || self.finishing {
            return Err("no pending close request".to_string());
        }
        self.finishing = true;
        Ok(())
    }

    pub fn finish_failed(&mut self) {
        self.finishing = false;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn closing_during_startup_waits_for_the_ui() {
        let mut shutdown = Shutdown::default();
        assert!(!shutdown.request());
        assert!(!shutdown.approved);
        assert!(shutdown.ready());
        assert!(!shutdown.request());
    }

    #[test]
    fn repeated_requests_do_not_start_multiple_saves() {
        let mut shutdown = Shutdown::default();
        assert!(!shutdown.ready());
        assert!(shutdown.request());
        assert!(!shutdown.request());
        shutdown.cancel().unwrap();
        assert!(shutdown.request());
    }

    #[test]
    fn cleanup_only_starts_once_after_a_close_request() {
        let mut shutdown = Shutdown::default();
        assert!(shutdown.begin_finish().is_err());
        shutdown.request();
        shutdown.begin_finish().unwrap();
        assert!(shutdown.begin_finish().is_err());
        assert!(shutdown.cancel().is_err());
        assert!(!shutdown.ready());
        assert!(!shutdown.approved);
        shutdown.finish_failed();
        shutdown.begin_finish().unwrap();
    }

    #[test]
    fn a_stuck_close_request_can_be_forced_later() {
        let mut shutdown = Shutdown::default();
        let later = Instant::now() + FORCE_AFTER;
        assert!(!shutdown.force_due(later));
        shutdown.request();
        assert!(!shutdown.force_due(Instant::now()));
        assert!(shutdown.force_due(later + Duration::from_millis(1)));
        // Returning to the project resets the clock.
        shutdown.cancel().unwrap();
        assert!(!shutdown.force_due(later));
        // Cleanup that is already running is left to finish.
        shutdown.request();
        shutdown.begin_finish().unwrap();
        assert!(!shutdown.force_due(Instant::now() + FORCE_AFTER * 2));
    }

    #[test]
    fn repeated_quit_cannot_discard_while_waiting_for_a_save_decision() {
        let mut shutdown = Shutdown::default();
        shutdown.ready();
        assert!(shutdown.request());
        shutdown.hold_for_confirmation();
        assert!(!shutdown.force_due(Instant::now() + FORCE_AFTER * 2));
        assert!(!shutdown.request());
        shutdown.cancel().unwrap();
        assert!(shutdown.request());
        assert!(shutdown.force_due(Instant::now() + FORCE_AFTER * 2));
    }
}
