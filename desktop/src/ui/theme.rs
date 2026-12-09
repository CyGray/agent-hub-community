//! Visual design tokens ported from the web shell: `polish.css` (surfaces, ink, accent)
//! layered over `app.css` (status colours), light and dark.
//!
//! Pure RGB/RGBA hex tokens compile on all targets; GPUI `Hsla` helpers and
//! `gpui-component` theme synchronization are enabled under `#[cfg(windows)]`.

use crate::config::ThemePreference;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HubColorsHex {
    pub canvas: u32,
    pub sidebar: u32,
    pub raised: u32,
    pub input: u32,
    /// Menus, popovers and dialogs (`--elev`).
    pub elev: u32,
    pub ink: u32,
    /// Secondary text, e.g. thread rows (`--ink-2`).
    pub ink_2: u32,
    pub muted: u32,
    /// Section labels and timestamps (`--faint`).
    pub faint: u32,
    pub line: u32,
    /// Hover border (`--line-2`).
    pub line_2: u32,
    /// Opaque approximation of the translucent `--hover` over the canvas.
    pub hover: u32,
    pub user_bubble: u32,
    pub accent: u32,
    /// Accent text and accent-button hover (`--accent-ink`).
    pub accent_ink: u32,
    pub on_accent: u32,
    pub green: u32,
    pub yellow: u32,
    pub red: u32,
    pub focus: u32,
    pub success_soft: u32,
    pub warning_soft: u32,
    pub danger_soft: u32,
    pub callout_note: u32,
    pub callout_tip: u32,
    pub callout_important: u32,
    pub callout_warning: u32,
    pub callout_caution: u32,
    pub dot_red: u32,
    pub dot_yellow: u32,
    pub dot_green: u32,
}

pub const DARK_HEX: HubColorsHex = HubColorsHex {
    canvas: 0x262624,
    sidebar: 0x1f1e1d,
    raised: 0x30302e,
    input: 0x30302e,
    elev: 0x34342f,
    ink: 0xf5f4ef,
    ink_2: 0xd6d4cc,
    muted: 0xa29f95,
    faint: 0x77756d,
    line: 0x3a3935,
    line_2: 0x4a4943,
    hover: 0x323230,
    user_bubble: 0x1a1918,
    accent: 0xd97757,
    accent_ink: 0xe9906f,
    on_accent: 0xffffff,
    green: 0x49b97b,
    yellow: 0xd8b25b,
    red: 0xec817b,
    focus: 0xd97757,
    success_soft: 0x153523,
    warning_soft: 0x3a2b0e,
    danger_soft: 0x3b1b1b,
    callout_note: 0x58a6ff,
    callout_tip: 0x3fb950,
    callout_important: 0xbc8cff,
    callout_warning: 0xd29922,
    callout_caution: 0xf85149,
    dot_red: 0xff5f56,
    dot_yellow: 0xffbd2e,
    dot_green: 0x27c93f,
};

pub const LIGHT_HEX: HubColorsHex = HubColorsHex {
    canvas: 0xfaf9f5,
    sidebar: 0xf3f1ea,
    raised: 0xffffff,
    input: 0xffffff,
    elev: 0xffffff,
    ink: 0x1f1e1b,
    ink_2: 0x3d3b36,
    muted: 0x7a776e,
    faint: 0xa8a59b,
    line: 0xe7e4da,
    line_2: 0xd9d5c8,
    hover: 0xedebe6,
    user_bubble: 0xefece3,
    accent: 0xc96442,
    accent_ink: 0xb4532f,
    on_accent: 0xffffff,
    green: 0x238454,
    yellow: 0xb77d12,
    red: 0xc34842,
    focus: 0xc96442,
    success_soft: 0xe5f5eb,
    warning_soft: 0xfff4d9,
    danger_soft: 0xfff0ef,
    callout_note: 0x0969da,
    callout_tip: 0x1a7f37,
    callout_important: 0x8250df,
    callout_warning: 0x9a6700,
    callout_caution: 0xcf222e,
    dot_red: 0xff5f56,
    dot_yellow: 0xffbd2e,
    dot_green: 0x27c93f,
};

pub fn hex_for(dark: bool) -> HubColorsHex {
    if dark { DARK_HEX } else { LIGHT_HEX }
}

pub fn next_theme_preference(current: ThemePreference) -> ThemePreference {
    match current {
        ThemePreference::System => ThemePreference::Dark,
        ThemePreference::Dark => ThemePreference::Light,
        ThemePreference::Light => ThemePreference::System,
    }
}

#[cfg(windows)]
pub mod gpui_theme {
    use super::*;
    use gpui::{App, Hsla, Window, rgb};
    use gpui_component::{ActiveTheme as _, Theme, ThemeMode};

    #[derive(Debug, Clone, Copy)]
    pub struct HubPalette {
        pub is_dark: bool,
        pub canvas: Hsla,
        pub sidebar: Hsla,
        pub raised: Hsla,
        pub input: Hsla,
        pub elev: Hsla,
        pub ink: Hsla,
        pub ink_2: Hsla,
        pub muted: Hsla,
        pub faint: Hsla,
        pub line: Hsla,
        pub line_2: Hsla,
        /// Translucent tint, so it reads the same over sidebar, canvas and cards.
        pub hover: Hsla,
        /// Pressed state, a stronger tint than `hover`.
        pub press: Hsla,
        pub user_bubble: Hsla,
        pub accent: Hsla,
        pub accent_ink: Hsla,
        /// Accent at 12 %: selected toggles, the "working" pill.
        pub accent_soft: Hsla,
        /// Accent at 24 %: focus rings.
        pub ring: Hsla,
        pub on_accent: Hsla,
        pub green: Hsla,
        pub yellow: Hsla,
        pub red: Hsla,
        pub focus: Hsla,
        pub success_soft: Hsla,
        pub warning_soft: Hsla,
        pub danger_soft: Hsla,
        pub callout_note: Hsla,
        pub callout_tip: Hsla,
        pub callout_important: Hsla,
        pub callout_warning: Hsla,
        pub callout_caution: Hsla,
        pub dot_red: Hsla,
        pub dot_yellow: Hsla,
        pub dot_green: Hsla,
    }

    impl HubPalette {
        pub fn from_dark(is_dark: bool) -> Self {
            let h = hex_for(is_dark);
            let tint: Hsla = if is_dark { rgb(0xffffff).into() } else { rgb(h.ink).into() };
            let accent: Hsla = rgb(h.accent).into();
            Self {
                is_dark,
                canvas: rgb(h.canvas).into(),
                sidebar: rgb(h.sidebar).into(),
                raised: rgb(h.raised).into(),
                input: rgb(h.input).into(),
                elev: rgb(h.elev).into(),
                ink: rgb(h.ink).into(),
                ink_2: rgb(h.ink_2).into(),
                muted: rgb(h.muted).into(),
                faint: rgb(h.faint).into(),
                line: rgb(h.line).into(),
                line_2: rgb(h.line_2).into(),
                hover: tint.opacity(if is_dark { 0.06 } else { 0.055 }),
                press: tint.opacity(if is_dark { 0.10 } else { 0.09 }),
                user_bubble: rgb(h.user_bubble).into(),
                accent,
                accent_ink: rgb(h.accent_ink).into(),
                accent_soft: accent.opacity(0.12),
                ring: accent.opacity(0.24),
                on_accent: rgb(h.on_accent).into(),
                green: rgb(h.green).into(),
                yellow: rgb(h.yellow).into(),
                red: rgb(h.red).into(),
                focus: rgb(h.focus).into(),
                success_soft: rgb(h.success_soft).into(),
                warning_soft: rgb(h.warning_soft).into(),
                danger_soft: rgb(h.danger_soft).into(),
                callout_note: rgb(h.callout_note).into(),
                callout_tip: rgb(h.callout_tip).into(),
                callout_important: rgb(h.callout_important).into(),
                callout_warning: rgb(h.callout_warning).into(),
                callout_caution: rgb(h.callout_caution).into(),
                dot_red: rgb(h.dot_red).into(),
                dot_yellow: rgb(h.dot_yellow).into(),
                dot_green: rgb(h.dot_green).into(),
            }
        }

        pub fn current(cx: &App) -> Self {
            Self::from_dark(cx.theme().mode.is_dark())
        }
    }

    /// Synchronize `gpui-component`'s active `Theme` with `app.css` dark/light tokens.
    pub fn apply_hub_theme(pref: ThemePreference, window: Option<&mut Window>, cx: &mut App) {
        match pref {
            ThemePreference::System => Theme::sync_system_appearance(window, cx),
            ThemePreference::Dark => Theme::change(ThemeMode::Dark, window, cx),
            ThemePreference::Light => Theme::change(ThemeMode::Light, window, cx),
        }
        let is_dark = cx.theme().mode.is_dark();
        let p = HubPalette::from_dark(is_dark);
        Theme::update(cx, |theme| {
            let c = &mut theme.colors;
            c.background = p.canvas;
            c.foreground = p.ink;
            c.muted = p.hover;
            c.muted_foreground = p.muted;
            c.border = p.line;
            c.input = p.line;
            c.popover = p.elev;
            c.popover_foreground = p.ink;
            c.primary = p.accent;
            c.primary_hover = p.accent_ink;
            c.primary_active = p.accent_ink;
            c.primary_foreground = p.on_accent;
            c.button_primary = p.accent;
            c.button_primary_hover = p.accent_ink;
            c.button_primary_active = p.accent_ink;
            c.button_primary_foreground = p.on_accent;
            c.secondary = p.raised;
            c.secondary_hover = p.hover;
            c.secondary_active = p.press;
            c.secondary_foreground = p.ink;
            c.accent = p.hover;
            c.accent_foreground = p.ink;
            c.list_hover = p.hover;
            c.list_active = p.accent_soft;
            c.list_active_border = p.accent.opacity(0.0);
            c.selection = p.accent.opacity(0.30);
            c.caret = p.accent;
            c.link = p.accent_ink;
            c.link_hover = p.accent;
            c.sidebar = p.sidebar;
            c.sidebar_foreground = p.ink;
            c.sidebar_border = p.line;
            c.sidebar_accent = p.hover;
            c.sidebar_accent_foreground = p.ink;
            c.sidebar_primary = p.accent;
            c.sidebar_primary_foreground = p.on_accent;
            c.ring = p.ring;
            c.danger = p.red;
            c.success = p.green;
            c.warning = p.yellow;
            c.info = p.callout_note;
            c.overlay = gpui::hsla(40.0 / 360.0, 0.03, 0.08, 0.45);
            theme.radius = gpui::px(10.0);
            theme.radius_lg = gpui::px(14.0);
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dark_and_light_tokens_match_polish_css() {
        assert_eq!(DARK_HEX.canvas, 0x262624);
        assert_eq!(DARK_HEX.sidebar, 0x1f1e1d);
        assert_eq!(DARK_HEX.raised, 0x30302e);
        assert_eq!(DARK_HEX.line, 0x3a3935);
        assert_eq!(DARK_HEX.accent, 0xd97757);
        assert_eq!(LIGHT_HEX.canvas, 0xfaf9f5);
        assert_eq!(LIGHT_HEX.sidebar, 0xf3f1ea);
        assert_eq!(LIGHT_HEX.accent, 0xc96442);
        // Status colours still come from app.css.
        assert_eq!(DARK_HEX.green, 0x49b97b);
        assert_eq!(LIGHT_HEX.red, 0xc34842);
    }

    #[test]
    fn theme_cycle_orders_system_dark_light() {
        assert_eq!(next_theme_preference(ThemePreference::System), ThemePreference::Dark);
        assert_eq!(next_theme_preference(ThemePreference::Dark), ThemePreference::Light);
        assert_eq!(next_theme_preference(ThemePreference::Light), ThemePreference::System);
    }
}
