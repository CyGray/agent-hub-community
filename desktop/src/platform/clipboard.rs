//! Clipboard image capture (`arboard 3.7`), file picker (`rfd 0.18`), and
//! pure RGBA->PNG encoding.

use std::path::Path;

use image::codecs::png::PngEncoder;
use image::{ExtendedColorType, ImageEncoder};

/// Encodes an RGBA8 pixel buffer into PNG bytes.
pub fn rgba_to_png(width: u32, height: u32, rgba: &[u8]) -> Result<Vec<u8>, String> {
    if width == 0 || height == 0 {
        return Err("image dimensions must be non-zero".to_string());
    }
    let expected = (width as usize)
        .checked_mul(height as usize)
        .and_then(|px| px.checked_mul(4))
        .ok_or_else(|| "image dimensions overflow".to_string())?;
    if rgba.len() != expected {
        return Err(format!(
            "RGBA buffer length mismatch: expected {expected} bytes for {width}x{height}, got {}",
            rgba.len()
        ));
    }

    let mut out = Vec::new();
    PngEncoder::new(&mut out)
        .write_image(rgba, width, height, ExtendedColorType::Rgba8)
        .map_err(|e| format!("failed to encode PNG: {e}"))?;
    Ok(out)
}

/// Maps an image file extension to its MIME type.
pub fn mime_for_image_path(path: &Path) -> &'static str {
    match path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .as_deref()
    {
        Some("png") => "image/png",
        Some("jpg") | Some("jpeg") => "image/jpeg",
        Some("webp") => "image/webp",
        Some("gif") => "image/gif",
        _ => "application/octet-stream",
    }
}

/// Reads an image from the Windows clipboard and encodes it as `(filename, png_bytes)`.
/// Returns `Ok(None)` if the clipboard is empty or does not contain an image.
pub fn read_clipboard_image_png() -> Result<Option<(String, Vec<u8>)>, String> {
    #[cfg(windows)]
    {
        let mut clipboard = arboard::Clipboard::new()
            .map_err(|e| format!("failed to open Windows clipboard: {e}"))?;
        match clipboard.get_image() {
            Ok(img) => {
                let width = u32::try_from(img.width)
                    .map_err(|_| "clipboard image width overflows u32".to_string())?;
                let height = u32::try_from(img.height)
                    .map_err(|_| "clipboard image height overflows u32".to_string())?;
                let png = rgba_to_png(width, height, img.bytes.as_ref())?;
                Ok(Some(("clipboard.png".to_string(), png)))
            }
            Err(arboard::Error::ContentNotAvailable) => Ok(None),
            Err(err) => Err(format!("failed to read clipboard image: {err}")),
        }
    }
    #[cfg(not(windows))]
    {
        Ok(None)
    }
}

/// Opens a native Windows file dialog filtered to PNG/JPEG/WebP/GIF images and
/// returns `(filename, mime_type, file_bytes)` tuples.
pub fn pick_image_files() -> Vec<(String, String, Vec<u8>)> {
    #[cfg(windows)]
    {
        let Some(paths) = rfd::FileDialog::new()
            .add_filter("Images", &["png", "jpg", "jpeg", "webp", "gif"])
            .pick_files()
        else {
            return Vec::new();
        };

        let mut results = Vec::with_capacity(paths.len());
        for path in paths {
            let name = path
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("image.png")
                .to_string();
            let mime = mime_for_image_path(&path).to_string();
            match std::fs::read(&path) {
                Ok(bytes) => results.push((name, mime, bytes)),
                Err(err) => {
                    tracing::warn!(path = %path.display(), error = %err, "failed to read picked image");
                }
            }
        }
        results
    }
    #[cfg(not(windows))]
    {
        Vec::new()
    }
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;

    #[test]
    fn encodes_and_decodes_rgba_png_roundtrip() {
        let rgba = vec![
            255, 0, 0, 255, // red
            0, 255, 0, 255, // green
            0, 0, 255, 255, // blue
            255, 255, 255, 128, // semi-transparent white
        ];
        let png = rgba_to_png(2, 2, &rgba).expect("encode png");
        assert_eq!(&png[0..8], b"\x89PNG\r\n\x1a\n");

        let decoded = image::load_from_memory(&png).expect("decode png").to_rgba8();
        assert_eq!(decoded.dimensions(), (2, 2));
        assert_eq!(decoded.as_raw(), &rgba);
    }

    #[test]
    fn rejects_invalid_rgba_dimensions() {
        assert!(rgba_to_png(0, 2, &[]).is_err());
        assert!(rgba_to_png(2, 2, &[0, 0, 0, 0]).is_err());
    }

    #[test]
    fn resolves_image_mime_types() {
        assert_eq!(mime_for_image_path(&PathBuf::from("a.PNG")), "image/png");
        assert_eq!(mime_for_image_path(&PathBuf::from("b.jpg")), "image/jpeg");
        assert_eq!(mime_for_image_path(&PathBuf::from("c.jpeg")), "image/jpeg");
        assert_eq!(mime_for_image_path(&PathBuf::from("d.webp")), "image/webp");
        assert_eq!(mime_for_image_path(&PathBuf::from("e.gif")), "image/gif");
    }
}
