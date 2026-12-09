//! Native microphone capture (`cpal 0.16`) and pure 16 kHz mono PCM WAV
//! encoder with downmixing and linear resampling.

use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex};

pub const TARGET_SAMPLE_RATE: u32 = 16_000;
/// Maximum voice recording duration (300 seconds -> 4,800,000 samples @ 16 kHz -> ~9.6 MB WAV).
pub const MAX_RECORDING_SECONDS: usize = 300;
/// Maximum number of 16 kHz mono output samples encoded into a single WAV payload.
pub const MAX_OUTPUT_SAMPLES_16K: usize = (TARGET_SAMPLE_RATE as usize) * MAX_RECORDING_SECONDS;

/// Downmixes interleaved `f32` samples from `src_channels` @ `src_sample_rate`
/// to mono, linearly resamples to 16 kHz, caps at [`MAX_OUTPUT_SAMPLES_16K`]
/// (~300 seconds / ~9.6 MB WAV), and encodes a standard 16-bit PCM RIFF/WAVE payload.
pub fn encode_wav_16k_mono(
    samples_f32: &[f32],
    src_sample_rate: u32,
    src_channels: u16,
) -> Vec<u8> {
    let mono = if src_channels == 0 || src_sample_rate == 0 || samples_f32.is_empty() {
        Vec::new()
    } else {
        let max_src_frames = (src_sample_rate as usize).saturating_mul(MAX_RECORDING_SECONDS);
        let ch = src_channels as usize;
        let frames = (samples_f32.len() / ch).min(max_src_frames);
        if src_channels == 1 {
            samples_f32[..frames].to_vec()
        } else {
            let mut out = Vec::with_capacity(frames);
            for frame in samples_f32[..frames * ch].chunks_exact(ch) {
                let sum: f32 = frame.iter().copied().sum();
                out.push(sum / (ch as f32));
            }
            out
        }
    };

    let mut resampled = if mono.is_empty() || src_sample_rate == TARGET_SAMPLE_RATE {
        mono
    } else {
        resample_linear(&mono, src_sample_rate, TARGET_SAMPLE_RATE)
    };
    if resampled.len() > MAX_OUTPUT_SAMPLES_16K {
        resampled.truncate(MAX_OUTPUT_SAMPLES_16K);
    }

    let data_bytes = (resampled.len() * 2) as u32;
    let riff_chunk_size = 36_u32.saturating_add(data_bytes);
    let byte_rate: u32 = TARGET_SAMPLE_RATE * 2; // 16_000 * 1 channel * 2 bytes

    let mut wav = Vec::with_capacity(44 + resampled.len() * 2);
    wav.extend_from_slice(b"RIFF");
    wav.extend_from_slice(&riff_chunk_size.to_le_bytes());
    wav.extend_from_slice(b"WAVE");
    wav.extend_from_slice(b"fmt ");
    wav.extend_from_slice(&16_u32.to_le_bytes()); // PCM fmt chunk size
    wav.extend_from_slice(&1_u16.to_le_bytes()); // AudioFormat = 1 (PCM)
    wav.extend_from_slice(&1_u16.to_le_bytes()); // NumChannels = 1 (mono)
    wav.extend_from_slice(&TARGET_SAMPLE_RATE.to_le_bytes());
    wav.extend_from_slice(&byte_rate.to_le_bytes());
    wav.extend_from_slice(&2_u16.to_le_bytes()); // BlockAlign = 2
    wav.extend_from_slice(&16_u16.to_le_bytes()); // BitsPerSample = 16
    wav.extend_from_slice(b"data");
    wav.extend_from_slice(&data_bytes.to_le_bytes());

    for sample in resampled {
        let clamped = sample.clamp(-1.0, 1.0);
        let quantized = (clamped * 32767.0).round() as i16;
        wav.extend_from_slice(&quantized.to_le_bytes());
    }

    wav
}

fn resample_linear(mono: &[f32], src_rate: u32, dst_rate: u32) -> Vec<f32> {
    if mono.is_empty() || src_rate == 0 || dst_rate == 0 {
        return Vec::new();
    }
    if mono.len() == 1 {
        return vec![mono[0]];
    }

    let out_len = (((mono.len() as f64) * (dst_rate as f64)) / (src_rate as f64))
        .round()
        .max(1.0) as usize;
    let ratio = (src_rate as f64) / (dst_rate as f64);
    let last_idx = mono.len() - 1;

    let mut out = Vec::with_capacity(out_len);
    for i in 0..out_len {
        let pos = (i as f64) * ratio;
        let idx0 = (pos.floor() as usize).min(last_idx);
        let idx1 = (idx0 + 1).min(last_idx);
        let frac = (pos - (idx0 as f64)) as f32;
        out.push(mono[idx0] + (mono[idx1] - mono[idx0]) * frac);
    }
    out
}

/// Zero-allocation audio callback helper: computes RMS amplitude and pushes
/// converted `f32` samples into `samples` via `try_lock()`, enforcing `max_raw_samples`.
#[cfg_attr(not(windows), allow(dead_code))]
pub(crate) fn push_converted_samples<T: Copy, F: Fn(T) -> f32>(
    chunk: &[T],
    samples: &Arc<Mutex<Vec<f32>>>,
    rms_bits: &Arc<AtomicU32>,
    max_raw_samples: usize,
    to_f32: F,
) {
    if chunk.is_empty() {
        return;
    }

    let mut sum_sq = 0.0_f32;
    for &sample in chunk {
        let s = to_f32(sample);
        sum_sq += s * s;
    }
    let rms = (sum_sq / (chunk.len() as f32)).sqrt().clamp(0.0, 1.0);
    rms_bits.store(rms.to_bits(), Ordering::Relaxed);

    if let Ok(mut buf) = samples.try_lock() {
        let remaining = max_raw_samples.saturating_sub(buf.len());
        if remaining > 0 {
            buf.extend(chunk.iter().take(remaining).map(|&s| to_f32(s)));
        }
    }
}

/// Captures microphone audio on Windows into an in-memory buffer and outputs
/// 16 kHz mono WAV bytes on [`MicRecorder::stop`].
pub struct MicRecorder {
    #[cfg(windows)]
    inner: win_impl::WinMicRecorder,
    #[cfg(not(windows))]
    recording: bool,
}

impl Default for MicRecorder {
    fn default() -> Self {
        Self::new()
    }
}

impl MicRecorder {
    /// Creates an idle microphone recorder.
    pub fn new() -> Self {
        Self {
            #[cfg(windows)]
            inner: win_impl::WinMicRecorder::new(),
            #[cfg(not(windows))]
            recording: false,
        }
    }

    /// Starts capturing audio from the default input device.
    pub fn start(&mut self) -> Result<(), String> {
        #[cfg(windows)]
        {
            self.inner.start()
        }
        #[cfg(not(windows))]
        {
            self.recording = true;
            Err("microphone recording is only supported on Windows".to_string())
        }
    }

    /// Stops capturing and returns the recorded audio encoded as 16 kHz mono WAV.
    pub fn stop(&mut self) -> Result<Vec<u8>, String> {
        #[cfg(windows)]
        {
            self.inner.stop()
        }
        #[cfg(not(windows))]
        {
            self.recording = false;
            Ok(encode_wav_16k_mono(&[], TARGET_SAMPLE_RATE, 1))
        }
    }

    /// Returns `true` if a capture stream is currently active.
    pub fn is_recording(&self) -> bool {
        #[cfg(windows)]
        {
            self.inner.is_recording()
        }
        #[cfg(not(windows))]
        {
            self.recording
        }
    }

    /// Returns the latest normalized RMS amplitude (`0.0..=1.0`) for UI waveforms.
    pub fn rms_level(&self) -> f32 {
        #[cfg(windows)]
        {
            self.inner.rms_level()
        }
        #[cfg(not(windows))]
        {
            0.0
        }
    }
}

#[cfg(windows)]
mod win_impl {
    use std::sync::atomic::{AtomicU32, Ordering};
    use std::sync::{Arc, Mutex};

    use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
    use cpal::{Sample, SampleFormat, Stream};

    use super::{encode_wav_16k_mono, push_converted_samples, MAX_RECORDING_SECONDS};

    struct ActiveCapture {
        _stream: Stream,
        sample_rate: u32,
        channels: u16,
    }

    pub struct WinMicRecorder {
        active: Mutex<Option<ActiveCapture>>,
        samples: Arc<Mutex<Vec<f32>>>,
        rms_bits: Arc<AtomicU32>,
    }

    impl WinMicRecorder {
        pub fn new() -> Self {
            Self {
                active: Mutex::new(None),
                samples: Arc::new(Mutex::new(Vec::new())),
                rms_bits: Arc::new(AtomicU32::new(0.0_f32.to_bits())),
            }
        }

        pub fn start(&mut self) -> Result<(), String> {
            let mut active = self
                .active
                .lock()
                .map_err(|_| "mic recorder lock poisoned".to_string())?;
            if active.is_some() {
                return Err("microphone recording is already active".to_string());
            }

            let host = cpal::default_host();
            let device = host
                .default_input_device()
                .ok_or_else(|| "no default microphone input device found".to_string())?;
            let supported_config = device
                .default_input_config()
                .map_err(|e| format!("failed to query default input config: {e}"))?;

            let sample_format = supported_config.sample_format();
            let stream_config = supported_config.config();
            let sample_rate = stream_config.sample_rate.0;
            let channels = stream_config.channels;
            let max_raw_samples = (sample_rate as usize)
                .saturating_mul(channels as usize)
                .saturating_mul(MAX_RECORDING_SECONDS);

            if let Ok(mut buf) = self.samples.lock() {
                buf.clear();
            }
            self.rms_bits.store(0.0_f32.to_bits(), Ordering::Relaxed);

            let samples_buf = Arc::clone(&self.samples);
            let rms_bits = Arc::clone(&self.rms_bits);
            let err_fn = |err| {
                tracing::warn!(error = %err, "microphone input stream error");
            };

            let stream = match sample_format {
                SampleFormat::F32 => device.build_input_stream(
                    &stream_config,
                    move |data: &[f32], _| {
                        push_converted_samples(data, &samples_buf, &rms_bits, max_raw_samples, |s| s);
                    },
                    err_fn,
                    None,
                ),
                SampleFormat::I16 => device.build_input_stream(
                    &stream_config,
                    move |data: &[i16], _| {
                        push_converted_samples(
                            data,
                            &samples_buf,
                            &rms_bits,
                            max_raw_samples,
                            |s| s.to_sample::<f32>(),
                        );
                    },
                    err_fn,
                    None,
                ),
                SampleFormat::U16 => device.build_input_stream(
                    &stream_config,
                    move |data: &[u16], _| {
                        push_converted_samples(
                            data,
                            &samples_buf,
                            &rms_bits,
                            max_raw_samples,
                            |s| s.to_sample::<f32>(),
                        );
                    },
                    err_fn,
                    None,
                ),
                SampleFormat::I32 => device.build_input_stream(
                    &stream_config,
                    move |data: &[i32], _| {
                        push_converted_samples(
                            data,
                            &samples_buf,
                            &rms_bits,
                            max_raw_samples,
                            |s| s.to_sample::<f32>(),
                        );
                    },
                    err_fn,
                    None,
                ),
                other => {
                    return Err(format!("unsupported microphone sample format: {other:?}"));
                }
            }
            .map_err(|e| format!("failed to build microphone input stream: {e}"))?;

            stream
                .play()
                .map_err(|e| format!("failed to start microphone stream: {e}"))?;

            *active = Some(ActiveCapture {
                _stream: stream,
                sample_rate,
                channels,
            });
            Ok(())
        }

        pub fn stop(&mut self) -> Result<Vec<u8>, String> {
            let capture = self
                .active
                .lock()
                .map_err(|_| "mic recorder lock poisoned".to_string())?
                .take()
                .ok_or_else(|| "microphone recording is not active".to_string())?;

            let (sample_rate, channels) = (capture.sample_rate, capture.channels);
            drop(capture);

            self.rms_bits.store(0.0_f32.to_bits(), Ordering::Relaxed);
            let drained = {
                let mut buf = self
                    .samples
                    .lock()
                    .map_err(|_| "mic sample buffer lock poisoned".to_string())?;
                std::mem::take(&mut *buf)
            };

            Ok(encode_wav_16k_mono(&drained, sample_rate, channels))
        }

        pub fn is_recording(&self) -> bool {
            self.active.lock().map(|g| g.is_some()).unwrap_or(false)
        }

        pub fn rms_level(&self) -> f32 {
            f32::from_bits(self.rms_bits.load(Ordering::Relaxed))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encodes_valid_16k_mono_wav_header_and_resamples_stereo_48k() {
        // 1 second of 48 kHz stereo alternating +0.5 / -0.5 -> averages to 0.0;
        // also test a constant +0.5 signal across 4800 stereo frames (0.1 s).
        let frames = 4_800;
        let mut stereo = Vec::with_capacity(frames * 2);
        for _ in 0..frames {
            stereo.push(0.5);
            stereo.push(0.5);
        }

        let wav = encode_wav_16k_mono(&stereo, 48_000, 2);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(&wav[8..12], b"WAVE");
        assert_eq!(&wav[12..16], b"fmt ");
        assert_eq!(u32::from_le_bytes(wav[16..20].try_into().unwrap()), 16);
        assert_eq!(u16::from_le_bytes(wav[20..22].try_into().unwrap()), 1); // PCM
        assert_eq!(u16::from_le_bytes(wav[22..24].try_into().unwrap()), 1); // mono
        assert_eq!(
            u32::from_le_bytes(wav[24..28].try_into().unwrap()),
            16_000
        );
        assert_eq!(
            u32::from_le_bytes(wav[28..32].try_into().unwrap()),
            32_000
        );
        assert_eq!(u16::from_le_bytes(wav[32..34].try_into().unwrap()), 2);
        assert_eq!(u16::from_le_bytes(wav[34..36].try_into().unwrap()), 16);
        assert_eq!(&wav[36..40], b"data");

        // 0.1s at 16 kHz = 1600 samples = 3200 PCM bytes.
        let data_len = u32::from_le_bytes(wav[40..44].try_into().unwrap());
        assert_eq!(data_len, 3_200);
        assert_eq!(wav.len(), 44 + 3_200);
        assert_eq!(
            u32::from_le_bytes(wav[4..8].try_into().unwrap()),
            36 + data_len
        );

        let first_sample = i16::from_le_bytes(wav[44..46].try_into().unwrap());
        assert!((first_sample - 16_384).abs() <= 2);
    }

    #[test]
    fn encodes_empty_input_cleanly() {
        let wav = encode_wav_16k_mono(&[], 44_100, 2);
        assert_eq!(wav.len(), 44);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(u32::from_le_bytes(wav[40..44].try_into().unwrap()), 0);
    }

    #[test]
    fn clamps_samples_outside_unit_range() {
        let wav = encode_wav_16k_mono(&[2.5, -2.5], 16_000, 1);
        assert_eq!(wav.len(), 48);
        let s0 = i16::from_le_bytes(wav[44..46].try_into().unwrap());
        let s1 = i16::from_le_bytes(wav[46..48].try_into().unwrap());
        assert_eq!(s0, 32_767);
        assert_eq!(s1, -32_767);
    }

    #[test]
    fn enforces_max_recording_duration_cap_on_encode_and_push() {
        // Exceeding 300s at 16 kHz (4,800,000 samples) must cap output at 9,600,044 bytes (~9.6 MB).
        let oversized = vec![0.25_f32; MAX_OUTPUT_SAMPLES_16K + 10_000];
        let wav = encode_wav_16k_mono(&oversized, TARGET_SAMPLE_RATE, 1);
        let expected_data_bytes = MAX_OUTPUT_SAMPLES_16K * 2;
        assert_eq!(
            u32::from_le_bytes(wav[40..44].try_into().unwrap()) as usize,
            expected_data_bytes
        );
        assert_eq!(wav.len(), 44 + expected_data_bytes);

        // Zero-alloc callback helper also enforces max_raw_samples and skips contended locks.
        let samples = Arc::new(Mutex::new(Vec::new()));
        let rms_bits = Arc::new(AtomicU32::new(0));
        let chunk = [16_384_i16; 8];
        push_converted_samples(&chunk, &samples, &rms_bits, 5, |s| (s as f32) / 32768.0);
        assert_eq!(samples.lock().unwrap().len(), 5);
        assert!((f32::from_bits(rms_bits.load(Ordering::Relaxed)) - 0.5).abs() < 0.01);

        // When buffer is already locked elsewhere, try_lock skips blocking without panicking.
        let guard = samples.lock().unwrap();
        push_converted_samples(&chunk, &samples, &rms_bits, 10, |s| (s as f32) / 32768.0);
        assert_eq!(guard.len(), 5);
    }
}
