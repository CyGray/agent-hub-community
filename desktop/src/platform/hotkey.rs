//! Pure global hotkey parser and Windows `global-hotkey` controller.

use super::PlatformEvent;

/// Modifier keys supported by [`parse_hotkey`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub struct HotkeyModifiers {
    pub ctrl: bool,
    pub alt: bool,
    pub shift: bool,
    pub meta: bool,
}

/// Primary key codes supported by [`parse_hotkey`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum HotkeyCode {
    Letter(char),
    Digit(char),
    Function(u8),
    Space,
    Enter,
    Tab,
    Escape,
    Backspace,
    Delete,
    Insert,
    Home,
    End,
    PageUp,
    PageDown,
    Up,
    Down,
    Left,
    Right,
    Minus,
    Equal,
    BracketLeft,
    BracketRight,
    Backslash,
    Semicolon,
    Quote,
    Comma,
    Period,
    Slash,
    Backquote,
}

/// Cross-platform parsed hotkey descriptor.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedHotkey {
    pub modifiers: HotkeyModifiers,
    pub code: HotkeyCode,
    pub canonical: String,
}

/// Parses a hotkey string such as `"Ctrl+Alt+Space"`, `"Ctrl+Shift+M"`,
/// `"Alt+H"`, `"Ctrl+Alt+F12"`, or `"Ctrl+Enter"`.
pub fn parse_hotkey(spec: &str) -> Result<ParsedHotkey, String> {
    let trimmed = spec.trim();
    if trimmed.is_empty() {
        return Err("hotkey specification cannot be empty".to_string());
    }

    let mut modifiers = HotkeyModifiers::default();
    let mut key: Option<HotkeyCode> = None;

    for raw in trimmed.split('+') {
        let token = raw.trim();
        if token.is_empty() {
            return Err(format!("empty token in hotkey '{spec}'"));
        }
        if key.is_some() {
            return Err(format!(
                "invalid hotkey '{spec}': modifiers must precede a single key"
            ));
        }

        let upper = token.to_ascii_uppercase();
        match upper.as_str() {
            "CTRL" | "CONTROL" | "CMDORCTRL" | "COMMANDORCONTROL" => {
                if modifiers.ctrl {
                    return Err(format!("duplicate Ctrl modifier in '{spec}'"));
                }
                modifiers.ctrl = true;
            }
            "ALT" | "OPTION" => {
                if modifiers.alt {
                    return Err(format!("duplicate Alt modifier in '{spec}'"));
                }
                modifiers.alt = true;
            }
            "SHIFT" => {
                if modifiers.shift {
                    return Err(format!("duplicate Shift modifier in '{spec}'"));
                }
                modifiers.shift = true;
            }
            "WIN" | "SUPER" | "META" | "CMD" | "COMMAND" => {
                if modifiers.meta {
                    return Err(format!("duplicate Win/Meta modifier in '{spec}'"));
                }
                modifiers.meta = true;
            }
            _ => {
                key = Some(parse_key_token(&upper, token)?);
            }
        }
    }

    let code = key.ok_or_else(|| format!("hotkey '{spec}' is missing a main key"))?;
    let canonical = format_canonical(modifiers, code);

    Ok(ParsedHotkey {
        modifiers,
        code,
        canonical,
    })
}

fn parse_key_token(upper: &str, original: &str) -> Result<HotkeyCode, String> {
    if upper.len() == 1 {
        let ch = upper.chars().next().unwrap();
        if ch.is_ascii_uppercase() {
            return Ok(HotkeyCode::Letter(ch));
        }
        if ch.is_ascii_digit() {
            return Ok(HotkeyCode::Digit(ch));
        }
    }

    if let Some(rest) = upper.strip_prefix("KEY") {
        if rest.len() == 1 {
            let ch = rest.chars().next().unwrap();
            if ch.is_ascii_uppercase() {
                return Ok(HotkeyCode::Letter(ch));
            }
        }
    }

    if let Some(rest) = upper.strip_prefix("DIGIT") {
        if rest.len() == 1 {
            let ch = rest.chars().next().unwrap();
            if ch.is_ascii_digit() {
                return Ok(HotkeyCode::Digit(ch));
            }
        }
    }

    if let Some(rest) = upper.strip_prefix('F') {
        if let Ok(num) = rest.parse::<u8>() {
            if (1..=12).contains(&num) {
                return Ok(HotkeyCode::Function(num));
            }
        }
    }

    match upper {
        "SPACE" => Ok(HotkeyCode::Space),
        "ENTER" | "RETURN" => Ok(HotkeyCode::Enter),
        "TAB" => Ok(HotkeyCode::Tab),
        "ESC" | "ESCAPE" => Ok(HotkeyCode::Escape),
        "BACKSPACE" => Ok(HotkeyCode::Backspace),
        "DEL" | "DELETE" => Ok(HotkeyCode::Delete),
        "INS" | "INSERT" => Ok(HotkeyCode::Insert),
        "HOME" => Ok(HotkeyCode::Home),
        "END" => Ok(HotkeyCode::End),
        "PAGEUP" | "PGUP" => Ok(HotkeyCode::PageUp),
        "PAGEDOWN" | "PGDN" => Ok(HotkeyCode::PageDown),
        "UP" | "ARROWUP" => Ok(HotkeyCode::Up),
        "DOWN" | "ARROWDOWN" => Ok(HotkeyCode::Down),
        "LEFT" | "ARROWLEFT" => Ok(HotkeyCode::Left),
        "RIGHT" | "ARROWRIGHT" => Ok(HotkeyCode::Right),
        "MINUS" | "-" => Ok(HotkeyCode::Minus),
        "EQUAL" | "=" => Ok(HotkeyCode::Equal),
        "BRACKETLEFT" | "[" => Ok(HotkeyCode::BracketLeft),
        "BRACKETRIGHT" | "]" => Ok(HotkeyCode::BracketRight),
        "BACKSLASH" | "\\" => Ok(HotkeyCode::Backslash),
        "SEMICOLON" | ";" => Ok(HotkeyCode::Semicolon),
        "QUOTE" | "'" => Ok(HotkeyCode::Quote),
        "COMMA" | "," => Ok(HotkeyCode::Comma),
        "PERIOD" | "." => Ok(HotkeyCode::Period),
        "SLASH" | "/" => Ok(HotkeyCode::Slash),
        "BACKQUOTE" | "`" => Ok(HotkeyCode::Backquote),
        _ => Err(format!("unsupported hotkey key '{original}'")),
    }
}

fn format_canonical(mods: HotkeyModifiers, code: HotkeyCode) -> String {
    let mut parts = Vec::new();
    if mods.ctrl {
        parts.push("Ctrl".to_string());
    }
    if mods.alt {
        parts.push("Alt".to_string());
    }
    if mods.shift {
        parts.push("Shift".to_string());
    }
    if mods.meta {
        parts.push("Win".to_string());
    }
    let key_str = match code {
        HotkeyCode::Letter(c) | HotkeyCode::Digit(c) => c.to_string(),
        HotkeyCode::Function(n) => format!("F{n}"),
        HotkeyCode::Space => "Space".to_string(),
        HotkeyCode::Enter => "Enter".to_string(),
        HotkeyCode::Tab => "Tab".to_string(),
        HotkeyCode::Escape => "Escape".to_string(),
        HotkeyCode::Backspace => "Backspace".to_string(),
        HotkeyCode::Delete => "Delete".to_string(),
        HotkeyCode::Insert => "Insert".to_string(),
        HotkeyCode::Home => "Home".to_string(),
        HotkeyCode::End => "End".to_string(),
        HotkeyCode::PageUp => "PageUp".to_string(),
        HotkeyCode::PageDown => "PageDown".to_string(),
        HotkeyCode::Up => "Up".to_string(),
        HotkeyCode::Down => "Down".to_string(),
        HotkeyCode::Left => "Left".to_string(),
        HotkeyCode::Right => "Right".to_string(),
        HotkeyCode::Minus => "-".to_string(),
        HotkeyCode::Equal => "=".to_string(),
        HotkeyCode::BracketLeft => "[".to_string(),
        HotkeyCode::BracketRight => "]".to_string(),
        HotkeyCode::Backslash => "\\".to_string(),
        HotkeyCode::Semicolon => ";".to_string(),
        HotkeyCode::Quote => "'".to_string(),
        HotkeyCode::Comma => ",".to_string(),
        HotkeyCode::Period => ".".to_string(),
        HotkeyCode::Slash => "/".to_string(),
        HotkeyCode::Backquote => "`".to_string(),
    };
    parts.push(key_str);
    parts.join("+")
}

/// Manages global system hotkeys (summon window + push-to-talk voice toggle).
pub struct HotkeyController {
    #[cfg(windows)]
    inner: win_impl::WinHotkeyController,
    #[cfg(not(windows))]
    summon_spec: String,
    #[cfg(not(windows))]
    voice_spec: String,
}

impl HotkeyController {
    /// Registers the initial summon and voice global hotkeys.
    pub fn new(summon_spec: &str, voice_spec: &str) -> Result<Self, String> {
        #[cfg(windows)]
        {
            Ok(Self {
                inner: win_impl::WinHotkeyController::new(summon_spec, voice_spec)?,
            })
        }
        #[cfg(not(windows))]
        {
            let summon = parse_hotkey(summon_spec)?;
            let voice = parse_hotkey(voice_spec)?;
            if summon.canonical == voice.canonical {
                return Err("summon and voice hotkeys must be different".to_string());
            }
            Ok(Self {
                summon_spec: summon.canonical,
                voice_spec: voice.canonical,
            })
        }
    }

    /// Dynamically re-registers hotkeys when settings change.
    pub fn update_hotkeys(&mut self, summon_spec: &str, voice_spec: &str) -> Result<(), String> {
        #[cfg(windows)]
        {
            self.inner.update_hotkeys(summon_spec, voice_spec)
        }
        #[cfg(not(windows))]
        {
            let summon = parse_hotkey(summon_spec)?;
            let voice = parse_hotkey(voice_spec)?;
            if summon.canonical == voice.canonical {
                return Err("summon and voice hotkeys must be different".to_string());
            }
            self.summon_spec = summon.canonical;
            self.voice_spec = voice.canonical;
            Ok(())
        }
    }

    /// Polls pending global hotkey press events.
    pub fn poll_events(&self) -> Vec<PlatformEvent> {
        #[cfg(windows)]
        {
            self.inner.poll_events()
        }
        #[cfg(not(windows))]
        {
            let _ = (&self.summon_spec, &self.voice_spec);
            Vec::new()
        }
    }
}

#[cfg(windows)]
mod win_impl {
    use global_hotkey::hotkey::{Code, HotKey, Modifiers};
    use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};

    use super::{parse_hotkey, HotkeyCode, ParsedHotkey, PlatformEvent};

    fn to_global_hotkey(parsed: &ParsedHotkey) -> HotKey {
        let mut mods = Modifiers::empty();
        if parsed.modifiers.ctrl {
            mods |= Modifiers::CONTROL;
        }
        if parsed.modifiers.alt {
            mods |= Modifiers::ALT;
        }
        if parsed.modifiers.shift {
            mods |= Modifiers::SHIFT;
        }
        if parsed.modifiers.meta {
            mods |= Modifiers::META;
        }

        let code = match parsed.code {
            HotkeyCode::Letter(c) => match c {
                'A' => Code::KeyA,
                'B' => Code::KeyB,
                'C' => Code::KeyC,
                'D' => Code::KeyD,
                'E' => Code::KeyE,
                'F' => Code::KeyF,
                'G' => Code::KeyG,
                'H' => Code::KeyH,
                'I' => Code::KeyI,
                'J' => Code::KeyJ,
                'K' => Code::KeyK,
                'L' => Code::KeyL,
                'M' => Code::KeyM,
                'N' => Code::KeyN,
                'O' => Code::KeyO,
                'P' => Code::KeyP,
                'Q' => Code::KeyQ,
                'R' => Code::KeyR,
                'S' => Code::KeyS,
                'T' => Code::KeyT,
                'U' => Code::KeyU,
                'V' => Code::KeyV,
                'W' => Code::KeyW,
                'X' => Code::KeyX,
                'Y' => Code::KeyY,
                'Z' => Code::KeyZ,
                _ => unreachable!(),
            },
            HotkeyCode::Digit(d) => match d {
                '0' => Code::Digit0,
                '1' => Code::Digit1,
                '2' => Code::Digit2,
                '3' => Code::Digit3,
                '4' => Code::Digit4,
                '5' => Code::Digit5,
                '6' => Code::Digit6,
                '7' => Code::Digit7,
                '8' => Code::Digit8,
                '9' => Code::Digit9,
                _ => unreachable!(),
            },
            HotkeyCode::Function(n) => match n {
                1 => Code::F1,
                2 => Code::F2,
                3 => Code::F3,
                4 => Code::F4,
                5 => Code::F5,
                6 => Code::F6,
                7 => Code::F7,
                8 => Code::F8,
                9 => Code::F9,
                10 => Code::F10,
                11 => Code::F11,
                12 => Code::F12,
                _ => unreachable!(),
            },
            HotkeyCode::Space => Code::Space,
            HotkeyCode::Enter => Code::Enter,
            HotkeyCode::Tab => Code::Tab,
            HotkeyCode::Escape => Code::Escape,
            HotkeyCode::Backspace => Code::Backspace,
            HotkeyCode::Delete => Code::Delete,
            HotkeyCode::Insert => Code::Insert,
            HotkeyCode::Home => Code::Home,
            HotkeyCode::End => Code::End,
            HotkeyCode::PageUp => Code::PageUp,
            HotkeyCode::PageDown => Code::PageDown,
            HotkeyCode::Up => Code::ArrowUp,
            HotkeyCode::Down => Code::ArrowDown,
            HotkeyCode::Left => Code::ArrowLeft,
            HotkeyCode::Right => Code::ArrowRight,
            HotkeyCode::Minus => Code::Minus,
            HotkeyCode::Equal => Code::Equal,
            HotkeyCode::BracketLeft => Code::BracketLeft,
            HotkeyCode::BracketRight => Code::BracketRight,
            HotkeyCode::Backslash => Code::Backslash,
            HotkeyCode::Semicolon => Code::Semicolon,
            HotkeyCode::Quote => Code::Quote,
            HotkeyCode::Comma => Code::Comma,
            HotkeyCode::Period => Code::Period,
            HotkeyCode::Slash => Code::Slash,
            HotkeyCode::Backquote => Code::Backquote,
        };

        let opt_mods = if mods.is_empty() { None } else { Some(mods) };
        HotKey::new(opt_mods, code)
    }

    pub struct WinHotkeyController {
        manager: GlobalHotKeyManager,
        summon: Option<HotKey>,
        voice: Option<HotKey>,
    }

    impl WinHotkeyController {
        pub fn new(summon_spec: &str, voice_spec: &str) -> Result<Self, String> {
            let manager = GlobalHotKeyManager::new()
                .map_err(|e| format!("failed to initialize GlobalHotKeyManager: {e}"))?;
            let mut controller = Self {
                manager,
                summon: None,
                voice: None,
            };
            controller.update_hotkeys(summon_spec, voice_spec)?;
            Ok(controller)
        }

        pub fn update_hotkeys(&mut self, summon_spec: &str, voice_spec: &str) -> Result<(), String> {
            let parsed_summon = parse_hotkey(summon_spec)?;
            let parsed_voice = parse_hotkey(voice_spec)?;
            if parsed_summon.canonical == parsed_voice.canonical {
                return Err("summon and voice hotkeys must be different".to_string());
            }

            let new_summon = to_global_hotkey(&parsed_summon);
            let new_voice = to_global_hotkey(&parsed_voice);

            if self.summon == Some(new_summon) && self.voice == Some(new_voice) {
                return Ok(());
            }

            if let Some(old) = self.summon.take() {
                let _ = self.manager.unregister(old);
            }
            if let Some(old) = self.voice.take() {
                let _ = self.manager.unregister(old);
            }

            self.manager
                .register(new_summon)
                .map_err(|e| format!("failed to register summon hotkey '{}': {e}", parsed_summon.canonical))?;
            if let Err(e) = self.manager.register(new_voice) {
                let _ = self.manager.unregister(new_summon);
                return Err(format!(
                    "failed to register voice hotkey '{}': {e}",
                    parsed_voice.canonical
                ));
            }

            self.summon = Some(new_summon);
            self.voice = Some(new_voice);
            Ok(())
        }

        pub fn poll_events(&self) -> Vec<PlatformEvent> {
            let mut events = Vec::new();
            while let Ok(ev) = GlobalHotKeyEvent::receiver().try_recv() {
                if ev.state != HotKeyState::Pressed {
                    continue;
                }
                if self.summon.is_some_and(|hk| hk.id() == ev.id) {
                    events.push(PlatformEvent::ToggleWindow);
                } else if self.voice.is_some_and(|hk| hk.id() == ev.id) {
                    events.push(PlatformEvent::VoiceToggle);
                }
            }
            events
        }
    }

    impl Drop for WinHotkeyController {
        fn drop(&mut self) {
            if let Some(hk) = self.summon.take() {
                let _ = self.manager.unregister(hk);
            }
            if let Some(hk) = self.voice.take() {
                let _ = self.manager.unregister(hk);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_standard_combinations() {
        let summon = parse_hotkey("Ctrl+Alt+Space").unwrap();
        assert_eq!(
            summon.modifiers,
            HotkeyModifiers {
                ctrl: true,
                alt: true,
                shift: false,
                meta: false
            }
        );
        assert_eq!(summon.code, HotkeyCode::Space);
        assert_eq!(summon.canonical, "Ctrl+Alt+Space");

        let voice = parse_hotkey("ctrl + shift + m").unwrap();
        assert_eq!(voice.code, HotkeyCode::Letter('M'));
        assert_eq!(voice.canonical, "Ctrl+Shift+M");

        let alt_h = parse_hotkey("Alt+H").unwrap();
        assert_eq!(alt_h.code, HotkeyCode::Letter('H'));
        assert_eq!(alt_h.canonical, "Alt+H");

        let f_key = parse_hotkey("Ctrl+Alt+F12").unwrap();
        assert_eq!(f_key.code, HotkeyCode::Function(12));
        assert_eq!(f_key.canonical, "Ctrl+Alt+F12");

        let enter = parse_hotkey("Ctrl+Enter").unwrap();
        assert_eq!(enter.code, HotkeyCode::Enter);

        let tab = parse_hotkey("Alt+Tab").unwrap();
        assert_eq!(tab.code, HotkeyCode::Tab);
    }

    #[test]
    fn parses_all_letters_a_to_z_and_f1_to_f12() {
        for ch in 'A'..='Z' {
            let parsed = parse_hotkey(&format!("Ctrl+Alt+{ch}")).unwrap();
            assert_eq!(parsed.code, HotkeyCode::Letter(ch));
        }
        for n in 1..=12 {
            let parsed = parse_hotkey(&format!("Ctrl+F{n}")).unwrap();
            assert_eq!(parsed.code, HotkeyCode::Function(n));
        }
    }

    #[test]
    fn rejects_invalid_hotkey_specs() {
        assert!(parse_hotkey("").is_err());
        assert!(parse_hotkey("Ctrl+Alt").is_err());
        assert!(parse_hotkey("Ctrl+A+Alt").is_err());
        assert!(parse_hotkey("Ctrl++Space").is_err());
        assert!(parse_hotkey("Ctrl+F13").is_err());
        assert!(parse_hotkey("Ctrl+Ctrl+A").is_err());
        assert!(parse_hotkey("Ctrl+UnknownKey").is_err());
    }
}
