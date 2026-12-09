#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

#[cfg(windows)]
fn run_windows_desktop() {
    use std::time::Duration;

    use gpui::{App, QuitMode};
    use gpui_kit_assets::Assets;

    use agent_hub_desktop::config::AppConfig;
    use agent_hub_desktop::daemon::DaemonHandle;
    use agent_hub_desktop::platform::single_instance::SingleInstanceGuard;
    use agent_hub_desktop::ui::WindowManager;
    use agent_hub_desktop::ui::theme::gpui_theme::apply_hub_theme;

    use agent_hub_desktop::daemon::updater;

    let start_minimized = std::env::args().any(|arg| arg == "--minimized");
    let after_update = std::env::args().any(|arg| arg == updater::AFTER_UPDATE_FLAG);

    agent_hub_desktop::platform::toast::init_app_user_model_id();

    let acquired = if after_update {
        SingleInstanceGuard::acquire_after_update(Duration::from_secs(20))
    } else {
        SingleInstanceGuard::acquire()
    };
    let single_instance = match acquired {
        Ok(SingleInstanceGuard::Primary(handle)) => handle,
        Ok(SingleInstanceGuard::AlreadyRunning) => {
            // Signaled the resident instance to open/focus its window.
            return;
        }
        Err(err) => {
            tracing::error!(error = %err, "Failed to acquire single-instance mutex");
            return;
        }
    };

    tracing::info!(version = updater::current_version(), after_update, "agent-hub-desktop starting");
    if let Ok(exe) = std::env::current_exe() {
        // The previous exe may take a few seconds to exit fully after an update.
        std::thread::spawn(move || {
            updater::cleanup_update_leftovers(&exe, &updater::update_staging_dir());
            std::thread::sleep(Duration::from_secs(15));
            updater::cleanup_update_leftovers(&exe, &updater::update_staging_dir());
        });
    }

    let config = AppConfig::load().unwrap_or_else(|err| {
        tracing::warn!(error = %err, "Failed to load config.toml; using defaults");
        AppConfig::default()
    });

    let daemon = match DaemonHandle::start(config.clone()) {
        Ok(handle) => handle,
        Err(err) => {
            tracing::error!(error = %err, "Failed to start background daemon");
            return;
        }
    };

    let app = gpui_platform::application()
        .with_quit_mode(QuitMode::Explicit)
        .with_assets(Assets);

    let daemon_on_exit = daemon.clone();
    app.run(move |cx: &mut App| {
        gpui_component::init(cx);
        apply_hub_theme(config.theme, None, cx);

        let mgr = match WindowManager::new(daemon.clone(), single_instance) {
            Ok(mgr) => mgr,
            Err(err) => {
                tracing::error!(error = %err, "Failed to initialize WindowManager");
                daemon.shutdown();
                cx.quit();
                return;
            }
        };

        let mgr_on_close = std::rc::Rc::clone(&mgr);
        cx.on_window_closed(move |_cx, window_id| {
            WindowManager::on_window_closed(&mgr_on_close, window_id);
        })
        .detach();

        if !start_minimized {
            WindowManager::open_or_focus(&mgr, None, cx);
        }

        let mgr_tick = std::rc::Rc::clone(&mgr);
        cx.spawn(async move |cx| {
            loop {
                cx.background_executor()
                    .timer(Duration::from_millis(50))
                    .await;
                cx.update(|cx| {
                    WindowManager::tick(&mgr_tick, cx);
                });
            }
        })
        .detach();
    });

    daemon_on_exit.shutdown();
    tracing::info!("agent-hub-desktop exiting");
    // Don't let runtime/thread teardown keep a windowless process (and the single-instance
    // lock) alive after the user quit; the OS releases every handle.
    std::process::exit(0);
}

fn main() {
    agent_hub_desktop::logging::init();

    #[cfg(windows)]
    {
        run_windows_desktop();
    }

    #[cfg(not(windows))]
    {
        let args: Vec<String> = std::env::args().skip(1).collect();
        if args.iter().any(|a| a == "--help" || a == "-h") {
            println!("agent-hub-desktop (Windows GPUI desktop client)");
            println!("Flags: --minimized  Start in system tray without opening a window");
            return;
        }
        println!(
            "agent-hub-desktop targets Windows x86_64 (build with: cargo xwin build --target x86_64-pc-windows-msvc)."
        );
    }
}
