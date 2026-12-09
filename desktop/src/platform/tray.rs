//! System tray icon rendering, dynamic attention badge, menu management, and
//! event polling.

use image::imageops::FilterType;

use super::PlatformEvent;

const EMBEDDED_ICON_PNG: &[u8] = include_bytes!("../../../icon-192.png");
pub const TRAY_ICON_SIZE: u32 = 32;

/// Formats the tray icon tooltip string.
pub fn format_tray_tooltip(attention_count: usize, update_version: Option<&str>) -> String {
    let mut parts = vec!["Agent Hub".to_string()];
    if attention_count > 0 {
        parts.push(format!("{attention_count} needs you"));
    }
    if let Some(version) = update_version.map(str::trim).filter(|v| !v.is_empty()) {
        let normalized = version.strip_prefix('v').unwrap_or(version);
        parts.push(format!("Update v{normalized}"));
    }
    parts.join(" — ")
}

/// Formats the "Needs you" menu label.
pub fn format_needs_you_label(attention_count: usize) -> String {
    if attention_count > 0 {
        format!("Needs you ({attention_count})")
    } else {
        "Needs you".to_string()
    }
}

/// Formats the update check menu label.
pub fn format_update_label(update_version: Option<&str>) -> String {
    match update_version.map(str::trim).filter(|v| !v.is_empty()) {
        Some(version) => {
            let normalized = version.strip_prefix('v').unwrap_or(version);
            format!("Update available (v{normalized})")
        }
        None => "Check for updates".to_string(),
    }
}

/// Renders the embedded `icon-192.png` resized to 32x32 RGBA bytes, overlaying
/// a crisp red circular attention badge at the bottom-right when
/// `attention_count > 0`.
pub fn render_tray_icon_rgba(attention_count: usize) -> Result<(Vec<u8>, u32, u32), String> {
    let img = image::load_from_memory(EMBEDDED_ICON_PNG)
        .map_err(|e| format!("failed to decode embedded icon-192.png: {e}"))?;
    let resized = img
        .resize_exact(TRAY_ICON_SIZE, TRAY_ICON_SIZE, FilterType::Lanczos3)
        .to_rgba8();
    let mut rgba = resized.into_raw();
    if attention_count > 0 {
        overlay_attention_badge(&mut rgba, TRAY_ICON_SIZE, TRAY_ICON_SIZE);
    }
    Ok((rgba, TRAY_ICON_SIZE, TRAY_ICON_SIZE))
}

/// Composites an anti-aliased red circular attention dot with a subtle dark
/// outline at the bottom-right corner of an RGBA buffer.
pub fn overlay_attention_badge(rgba: &mut [u8], width: u32, height: u32) {
    let expected = (width as usize) * (height as usize) * 4;
    if rgba.len() != expected || width < 8 || height < 8 {
        return;
    }

    let cx = (width as f32) - 7.0;
    let cy = (height as f32) - 7.0;
    let inner_r = 4.8_f32;
    let outer_r = 6.2_f32;

    for y in 0..height {
        for x in 0..width {
            let dx = (x as f32 + 0.5) - cx;
            let dy = (y as f32 + 0.5) - cy;
            let dist = (dx * dx + dy * dy).sqrt();
            if dist > outer_r + 0.75 {
                continue;
            }

            let idx = ((y * width + x) * 4) as usize;
            let rim_alpha = ((outer_r + 0.5) - dist).clamp(0.0, 1.0);
            let dot_alpha = ((inner_r + 0.5) - dist).clamp(0.0, 1.0);

            // Composite dark border first so badge pops on both light and dark taskbars.
            if rim_alpha > 0.0 {
                blend_pixel(&mut rgba[idx..idx + 4], [24, 24, 27, 255], rim_alpha);
            }
            // Composite crisp red badge (#EC4842).
            if dot_alpha > 0.0 {
                blend_pixel(&mut rgba[idx..idx + 4], [236, 72, 66, 255], dot_alpha);
            }
        }
    }
}

fn blend_pixel(dst: &mut [u8], src: [u8; 4], coverage: f32) {
    let sa = (src[3] as f32 / 255.0) * coverage;
    let da = dst[3] as f32 / 255.0;
    let out_a = sa + da * (1.0 - sa);
    if out_a <= 0.0 {
        return;
    }
    for c in 0..3 {
        let sc = src[c] as f32;
        let dc = dst[c] as f32;
        let out_c = (sc * sa + dc * da * (1.0 - sa)) / out_a;
        dst[c] = out_c.round().clamp(0.0, 255.0) as u8;
    }
    dst[3] = (out_a * 255.0).round().clamp(0.0, 255.0) as u8;
}

/// Manages the Windows system tray icon and context menu.
pub struct TrayController {
    #[cfg(windows)]
    inner: win_impl::WinTrayController,
    #[cfg(not(windows))]
    last_attention: usize,
}

impl TrayController {
    /// Creates and displays the tray icon with the initial state.
    pub fn new(
        attention_count: usize,
        update_version: Option<&str>,
        autostart_enabled: bool,
    ) -> Result<Self, String> {
        #[cfg(windows)]
        {
            Ok(Self {
                inner: win_impl::WinTrayController::new(
                    attention_count,
                    update_version,
                    autostart_enabled,
                )?,
            })
        }
        #[cfg(not(windows))]
        {
            let _ = (update_version, autostart_enabled);
            Ok(Self {
                last_attention: attention_count,
            })
        }
    }

    /// Updates tooltip, icon badge, and menu item labels dynamically.
    pub fn update_state(
        &mut self,
        attention_count: usize,
        update_version: Option<&str>,
        autostart_enabled: bool,
    ) -> Result<(), String> {
        #[cfg(windows)]
        {
            self.inner
                .update_state(attention_count, update_version, autostart_enabled)
        }
        #[cfg(not(windows))]
        {
            let _ = (update_version, autostart_enabled);
            self.last_attention = attention_count;
            Ok(())
        }
    }

    /// Drains pending tray icon click and menu activation events.
    pub fn poll_events(&self) -> Vec<PlatformEvent> {
        #[cfg(windows)]
        {
            self.inner.poll_events()
        }
        #[cfg(not(windows))]
        {
            let _ = self.last_attention;
            Vec::new()
        }
    }
}

#[cfg(windows)]
mod win_impl {
    use tray_icon::menu::{CheckMenuItem, Menu, MenuEvent, MenuItem, PredefinedMenuItem};
    use tray_icon::{Icon, MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};

    use super::{
        format_needs_you_label, format_tray_tooltip, format_update_label, render_tray_icon_rgba,
        PlatformEvent,
    };

    const TRAY_GUID: u128 = 0x7a4e_21b9_5c30_4d8a_9e11_48a7_c5e2_9b01;

    pub struct WinTrayController {
        tray: TrayIcon,
        open_item: MenuItem,
        needs_you_item: MenuItem,
        update_item: MenuItem,
        autostart_item: CheckMenuItem,
        quit_item: MenuItem,
        last_badge_active: bool,
        last_attention_count: usize,
        last_update_version: Option<String>,
        last_autostart: bool,
        last_tooltip: String,
    }

    impl WinTrayController {
        pub fn new(
            attention_count: usize,
            update_version: Option<&str>,
            autostart_enabled: bool,
        ) -> Result<Self, String> {
            let open_item = MenuItem::new("Open Agent Hub", true, None);
            let needs_you_item =
                MenuItem::new(format_needs_you_label(attention_count), true, None);
            let sep1 = PredefinedMenuItem::separator();
            let update_item = MenuItem::new(format_update_label(update_version), true, None);
            let autostart_item = CheckMenuItem::new(
                "Launch at Windows login",
                true,
                autostart_enabled,
                None,
            );
            let sep2 = PredefinedMenuItem::separator();
            let quit_item = MenuItem::new("Quit", true, None);

            let menu = Menu::with_items(&[
                &open_item,
                &needs_you_item,
                &sep1,
                &update_item,
                &autostart_item,
                &sep2,
                &quit_item,
            ])
            .map_err(|e| format!("failed to build tray menu: {e}"))?;

            let (rgba, width, height) = render_tray_icon_rgba(attention_count)?;
            let icon =
                Icon::from_rgba(rgba, width, height).map_err(|e| format!("bad tray icon: {e}"))?;
            let tooltip = format_tray_tooltip(attention_count, update_version);

            let tray = TrayIconBuilder::new()
                .with_guid(TRAY_GUID)
                .with_tooltip(&tooltip)
                .with_icon(icon)
                .with_menu(Box::new(menu))
                .with_menu_on_left_click(false)
                .build()
                .map_err(|e| format!("failed to create tray icon: {e}"))?;

            Ok(Self {
                tray,
                open_item,
                needs_you_item,
                update_item,
                autostart_item,
                quit_item,
                last_badge_active: attention_count > 0,
                last_attention_count: attention_count,
                last_update_version: update_version.map(str::to_string),
                last_autostart: autostart_enabled,
                last_tooltip: tooltip,
            })
        }

        pub fn update_state(
            &mut self,
            attention_count: usize,
            update_version: Option<&str>,
            autostart_enabled: bool,
        ) -> Result<(), String> {
            let badge_active = attention_count > 0;
            if badge_active != self.last_badge_active {
                let (rgba, width, height) = render_tray_icon_rgba(attention_count)?;
                let icon = Icon::from_rgba(rgba, width, height)
                    .map_err(|e| format!("bad tray icon: {e}"))?;
                self.tray
                    .set_icon(Some(icon))
                    .map_err(|e| format!("failed to update tray icon: {e}"))?;
                self.last_badge_active = badge_active;
            }

            let tooltip = format_tray_tooltip(attention_count, update_version);
            if tooltip != self.last_tooltip {
                self.tray
                    .set_tooltip(Some(&tooltip))
                    .map_err(|e| format!("failed to update tray tooltip: {e}"))?;
                self.last_tooltip = tooltip;
            }

            if attention_count != self.last_attention_count {
                self.needs_you_item
                    .set_text(format_needs_you_label(attention_count));
                self.last_attention_count = attention_count;
            }

            let update_owned = update_version.map(str::to_string);
            if update_owned != self.last_update_version {
                self.update_item
                    .set_text(format_update_label(update_version));
                self.last_update_version = update_owned;
            }

            if autostart_enabled != self.last_autostart {
                self.autostart_item.set_checked(autostart_enabled);
                self.last_autostart = autostart_enabled;
            }

            Ok(())
        }

        pub fn poll_events(&self) -> Vec<PlatformEvent> {
            let mut events = Vec::new();

            while let Ok(event) = TrayIconEvent::receiver().try_recv() {
                match event {
                    TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    }
                    | TrayIconEvent::DoubleClick {
                        button: MouseButton::Left,
                        ..
                    } => {
                        events.push(PlatformEvent::ToggleWindow);
                    }
                    _ => {}
                }
            }

            while let Ok(event) = MenuEvent::receiver().try_recv() {
                let id = &event.id;
                if id == self.open_item.id() {
                    events.push(PlatformEvent::ToggleWindow);
                } else if id == self.needs_you_item.id() {
                    events.push(PlatformEvent::OpenInbox);
                } else if id == self.update_item.id() {
                    events.push(PlatformEvent::CheckUpdate);
                } else if id == self.autostart_item.id() {
                    events.push(PlatformEvent::ToggleAutostart);
                } else if id == self.quit_item.id() {
                    events.push(PlatformEvent::Quit);
                }
            }

            events
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renders_base_and_badged_32x32_rgba_icons() {
        let (base, w, h) = render_tray_icon_rgba(0).expect("base tray icon");
        assert_eq!((w, h), (32, 32));
        assert_eq!(base.len(), 32 * 32 * 4);

        let (badged, bw, bh) = render_tray_icon_rgba(3).expect("badged tray icon");
        assert_eq!((bw, bh), (32, 32));
        assert_eq!(badged.len(), 32 * 32 * 4);
        assert_ne!(base, badged);

        // Center of the badge at (25, 25) should be strongly red.
        let idx = (25 * 32 + 25) * 4;
        assert!(badged[idx] > 200, "red channel={}", badged[idx]);
        assert!(badged[idx + 1] < 100, "green channel={}", badged[idx + 1]);
        assert!(badged[idx + 3] > 200, "alpha channel={}", badged[idx + 3]);
    }

    #[test]
    fn formats_tooltip_and_menu_labels() {
        assert_eq!(format_tray_tooltip(0, None), "Agent Hub");
        assert_eq!(
            format_tray_tooltip(2, Some("0.2.0")),
            "Agent Hub — 2 needs you — Update v0.2.0"
        );
        assert_eq!(
            format_tray_tooltip(0, Some("v1.0.1")),
            "Agent Hub — Update v1.0.1"
        );
        assert_eq!(format_needs_you_label(0), "Needs you");
        assert_eq!(format_needs_you_label(5), "Needs you (5)");
        assert_eq!(format_update_label(None), "Check for updates");
        assert_eq!(
            format_update_label(Some("v0.2.0")),
            "Update available (v0.2.0)"
        );
        assert_eq!(
            format_update_label(Some("0.2.0")),
            "Update available (v0.2.0)"
        );
    }
}
