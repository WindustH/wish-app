//! Work on a bounded private snapshot. No container sniffing by filename, playlists,
//! remote protocols, packet-copy clipping or provider-side range hints.
use super::{Kind, Policy, Prepared};
use crate::{application::blob_preview, tool::perceive::Selection, utils::bounded_file};
use serde_json::{Value, json};
use std::{path::Path, process::Stdio, time::Duration};
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore};
static WORK: Semaphore = Semaphore::const_new(2);
const MAX_SOURCE: u64 = 256 * 1024 * 1024;
const DEMUXERS: &str = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,wav,flac,ogg,aac,avi";
fn error(e: impl std::fmt::Display) -> String {
  e.to_string()
}

pub(crate) async fn signature(path: &Path) -> Result<Vec<u8>, String> {
  if !path.is_absolute() {
    return Err("path must be absolute".into());
  }
  let stat = tokio::fs::metadata(path).await.map_err(error)?;
  if !stat.is_file() {
    return Err("path must refer to a regular file".into());
  }
  let mut bytes = Vec::new();
  tokio::fs::File::open(path)
    .await
    .map_err(error)?
    .take(256)
    .read_to_end(&mut bytes)
    .await
    .map_err(error)?;
  Ok(bytes)
}

pub(crate) async fn prepare(sel: &Selection, policy: &Policy) -> Result<Prepared, String> {
  let _permit = WORK.acquire().await.map_err(error)?;
  let dir = tempfile::tempdir().map_err(error)?;
  let src = dir.path().join("source");
  if !sel.path.is_absolute() || !tokio::fs::metadata(&sel.path).await.map_err(error)?.is_file() {
    return Err("expected an absolute path to a regular local file".into());
  }
  let mut original = tokio::fs::File::open(&sel.path).await.map_err(error)?;
  let stat = original.metadata().await.map_err(error)?;
  if !stat.is_file() || stat.len() > MAX_SOURCE {
    return Err("expected a regular file up to 256 MiB; select a smaller source".into());
  }
  let mut file = tokio::fs::File::create(&src).await.map_err(error)?;
  let len =
    tokio::io::copy(&mut (&mut original).take(MAX_SOURCE + 1), &mut file).await.map_err(error)?;
  tokio::io::AsyncWriteExt::flush(&mut file).await.map_err(error)?;
  drop(file);
  if len != stat.len()
    || len == 0
    || original.metadata().await.map_err(error)?.modified().ok() != stat.modified().ok()
  {
    return Err("empty or changed media source".into());
  }
  let header = signature(&src).await?;
  if !header.starts_with(b"%PDF-")
    && crate::utils::media_format::mime(&header).is_none()
    && !(header.starts_with(b"RIFF") && header.get(8..12) == Some(b"AVI "))
  {
    return Err(
      "unsupported media; use a PNG/JPEG, PDF, WAV/MP3/FLAC, MP4/MOV or WebM file".into(),
    );
  }
  let mut result = if header.starts_with(b"%PDF-") {
    policy.supports(Kind::Pdf).map_err(str::to_owned)?;
    if sel.start_s.is_some() {
      return Err("PDF accepts pages, not a time range".into());
    }
    pdf(&src, sel, policy).await?
  } else {
    if sel.pages.is_some() {
      return Err("pages is only valid for PDF".into());
    }
    if policy.supports(Kind::Audio).is_err() && policy.supports(Kind::Video).is_err() {
      return Err(
        "audio/video input unavailable; check the model input settings and deployment".into(),
      );
    }
    av(&src, sel, policy, len).await?
  };
  result.details["original_byte_count"] = json!(len);
  Ok(result)
}

// The child has no stdin, inherited credentials or network input. Bound output even
// for a malformed input for which the demuxer reports plausible dimensions.
async fn run(exe: &str, cmd: &mut Command, limit: usize) -> Result<Vec<u8>, String> {
  let path = std::env::var_os("PATH").unwrap_or_default();
  cmd
    .env_clear()
    .env("PATH", path)
    .stdin(Stdio::null())
    .stdout(Stdio::piped())
    .stderr(Stdio::null())
    .kill_on_drop(true);
  #[cfg(unix)]
  // SAFETY: only async-signal-safe resource limit syscalls in the child.
  unsafe {
    cmd.pre_exec(|| {
      for (resource, n) in
        [(libc::RLIMIT_AS, 2_000_000_000), (libc::RLIMIT_CPU, 45), (libc::RLIMIT_FSIZE, 10_000_000)]
      {
        let limits = libc::rlimit { rlim_cur: n, rlim_max: n };
        if libc::setrlimit(resource, &limits) != 0 {
          return Err(std::io::Error::last_os_error());
        }
      }
      Ok(())
    });
  }
  let mut child = cmd.spawn().map_err(|e| format!("{exe} required for this media: {e}"))?;
  tokio::time::timeout(Duration::from_secs(60), async {
    let mut data = vec![];
    child
      .stdout
      .take()
      .unwrap()
      .take(limit as u64 + 1)
      .read_to_end(&mut data)
      .await
      .map_err(error)?;
    if data.len() > limit {
      return Err("media output exceeds budget; select a shorter range".to_string());
    }
    if !child.wait().await.map_err(error)?.success() {
      return Err(format!("{exe} failed to process this media; check format, range or size"));
    }
    Ok(data)
  })
  .await
  .map_err(|_| format!("{exe} timed out; select a smaller range"))?
}
async fn pdf(src: &Path, sel: &Selection, policy: &Policy) -> Result<Prepared, String> {
  let info =
    blob_preview::execute(blob_preview::command("pdf-info", src).map_err(error)?, 2 * 1024 * 1024)
      .await
      .map_err(error)?;
  let total = serde_json::from_slice::<Value>(&info).map_err(error)?["pages"]
    .as_u64()
    .ok_or("invalid PDF")?;
  let Some(pages) = &sel.pages else {
    if total > u64::from(super::MAX_PAGES) {
      return Err(format!("PDF has {total} pages; choose up to 8 with pages"));
    }
    let bytes = bounded_file::read(src, policy.max_bytes())
      .await
      .map_err(|_| "PDF exceeds inline budget; select pages")?;
    return Ok(Prepared {
      bytes,
      mime: "application/pdf",
      units: total as u32,
      label: format!("PDF · {total} pages"),
      details: json!({"page_count":total,"processing":"original"}),
    });
  };
  // A PDF page tree may refer to any other object in the original. Build a new PDF
  // solely from selected pixels; never copy a cross-page resource dictionary.
  let mut selected = Vec::new();
  let mut frames = Vec::new();
  let mut remaining = policy.max_bytes();
  for page in pages {
    if u64::from(*page) > total {
      return Err(format!("page {page} exceeds PDF length {total}"));
    }
    if selected.contains(page) {
      continue;
    }
    selected.push(*page);
    let n = page.to_string();
    let bytes = run(
      "pdftoppm",
      Command::new("pdftoppm")
        .args([
          "-f",
          &n,
          "-l",
          &n,
          "-singlefile",
          "-scale-to",
          "2000",
          "-jpeg",
          "-jpegopt",
          "quality=88",
        ])
        .arg(src),
      remaining,
    )
    .await?;
    remaining -= bytes.len();
    frames.push(bytes);
  }
  let bytes = crate::utils::blocking::cpu(move || visual_pdf(frames)).await.map_err(error)??;
  Ok(Prepared {
    bytes,
    mime: "application/pdf",
    units: selected.len() as u32,
    label: format!("Visual PDF · source pages {selected:?} in order, no text layer"),
    details: json!({"pages":selected,"page_count":total,"processing":"rendered_pages"}),
  })
}
fn visual_pdf(frames: Vec<Vec<u8>>) -> Result<Vec<u8>, String> {
  use lopdf::{Document, Object, Stream, dictionary};
  let mut doc = Document::with_version("1.5");
  let pages = doc.new_object_id();
  let mut kids: Vec<Object> = vec![];
  for data in frames {
    let (w, h) =
      image::ImageReader::with_format(std::io::Cursor::new(&data), image::ImageFormat::Jpeg)
        .into_dimensions()
        .map_err(error)?;
    let img = doc.add_object(Stream::new(
      dictionary! {
        "Type"=>"XObject", "Subtype"=>"Image", "Width"=>w, "Height"=>h,
        "ColorSpace"=>"DeviceRGB", "BitsPerComponent"=>8, "Filter"=>"DCTDecode"
      },
      data,
    ));
    let content = doc.add_object(Stream::new(
      dictionary! {},
      format!("q {w} 0 0 {h} 0 0 cm /I Do Q").into_bytes(),
    ));
    let page = doc.add_object(dictionary! {
      "Type"=>"Page", "Parent"=>pages, "MediaBox"=>vec![0.into(),0.into(),w.into(),h.into()],
      "Resources"=>dictionary!{"XObject"=>dictionary!{"I"=>img}}, "Contents"=>content
    });
    kids.push(page.into());
  }
  doc
    .objects
    .insert(pages, dictionary! {"Type"=>"Pages","Count"=>kids.len() as i64,"Kids"=>kids}.into());
  let root = doc.add_object(dictionary! {"Type"=>"Catalog","Pages"=>pages});
  doc.trailer.set("Root", root);
  let mut out = vec![];
  doc.save_to(&mut out).map_err(error)?;
  Ok(out)
}

struct Tracks {
  audio_compatible: bool,
  duration: f64,
  video: bool,
  audio: bool,
  codec: String,
  format: String,
  width: u64,
  height: u64,
  streams: usize,
  channels: u64,
}
fn input<'a>(cmd: &'a mut Command, src: &Path) -> &'a mut Command {
  cmd
    .args([
      "-v",
      "error",
      "-protocol_whitelist",
      "file",
      "-format_whitelist",
      DEMUXERS,
      "-threads",
      "2",
      "-i",
    ])
    .arg(src)
}
async fn probe(src: &Path) -> Result<Tracks, String> {
  let mut cmd = Command::new("ffprobe");
  input(&mut cmd, src).args([
    "-of",
    "json",
    "-show_entries",
    concat!(
      "format=duration,format_name:stream=codec_type,codec_name,width,height,channels:",
      "stream_disposition=attached_pic"
    ),
  ]);
  let data = run("ffprobe", &mut cmd, 65536).await?;
  let info: Value = serde_json::from_slice(&data).map_err(error)?;
  let streams = info["streams"].as_array().ok_or("no streams")?;
  let mut v = None;
  let mut a = None;
  for stream in streams {
    if stream["codec_type"] == "audio" && a.replace(stream).is_some() {
      return Err("multiple audio tracks; select one before perception".into());
    }
    if stream["codec_type"] == "video"
      && stream["disposition"]["attached_pic"] != 1
      && v.replace(stream).is_some()
    {
      return Err("multiple video tracks; select one before perception".into());
    }
  }
  let duration = info["format"]["duration"]
    .as_str()
    .and_then(|s| s.parse::<f64>().ok())
    .filter(|n| n.is_finite() && *n > 0.0)
    .ok_or("missing media duration")?;
  let first = v.or(a).ok_or("no audio or video track")?;
  let width = first["width"].as_u64().unwrap_or(0);
  let height = first["height"].as_u64().unwrap_or(0);
  let channels = a.and_then(|t| t["channels"].as_u64()).unwrap_or_default();
  if width > 8192 || height > 8192 || channels > 2 {
    return Err("unsupported dimensions or multichannel audio; prepare a smaller copy".into());
  }
  Ok(Tracks {
    audio_compatible: a.is_none_or(|t| t["codec_name"] == "aac"),
    duration,
    video: v.is_some(),
    audio: a.is_some(),
    codec: first["codec_name"].as_str().unwrap_or_default().to_owned(),
    format: info["format"]["format_name"].as_str().unwrap_or_default().to_owned(),
    width,
    height,
    streams: streams.len(),
    channels,
  })
}
async fn av(src: &Path, sel: &Selection, policy: &Policy, len: u64) -> Result<Prepared, String> {
  let tracks = probe(src).await?;
  let kind = if tracks.video { Kind::Video } else { Kind::Audio };
  policy.supports(kind).map_err(|e| format!("{}: {e}", kind.id()))?;
  let (start, end) = (sel.start_s.unwrap_or(0.), sel.end_s.unwrap_or(tracks.duration));
  let seconds = end - start;
  if end > tracks.duration + 0.001 || seconds < 0.1 || seconds > f64::from(kind.limit()) {
    return Err(format!(
      "source is {:.3}s; select a valid 0.1–{}s range",
      tracks.duration,
      kind.limit()
    ));
  }
  let original = match (tracks.format.as_str(), tracks.codec.as_str()) {
    ("wav", "pcm_s16le") => Some("audio/wav"),
    ("mp3", "mp3") => Some("audio/mpeg"),
    ("flac", "flac") if policy.flac() => Some("audio/flac"),
    _ => None,
  };
  let (bytes, mime, output, processing) = if let Some(mime) = original
    && tracks.streams == 1
    && sel.start_s.is_none()
    && len <= policy.max_bytes() as u64
  {
    (bounded_file::read(src, policy.max_bytes()).await.map_err(error)?, mime, tracks, "original")
  } else {
    let mut cmd = Command::new("ffmpeg");
    cmd.args(["-nostdin", "-xerror", "-filter_threads", "2", "-ss", &format!("{start:.6}")]);
    input(&mut cmd, src).args([
      "-t",
      &format!("{seconds:.6}"),
      "-map_metadata",
      "-1",
      "-map_chapters",
      "-1",
      "-sn",
      "-dn",
    ]);
    // For an untrimmed compatible track, remux rather than introduce another
    // lossy generation. Do not stream-copy a selection: the preceding keyframe leaks.
    let remux = tracks.video
      && tracks.codec == "h264"
      && tracks.width <= 1920
      && tracks.height <= 1920
      && len <= policy.max_bytes() as u64
      && sel.start_s.is_none()
      && tracks.audio_compatible;
    let (ext, mime) = if remux {
      cmd.args(["-map", "0:V:0", "-map", "0:a:0?", "-c", "copy"]);
      ("mp4", "video/mp4")
    } else if tracks.video {
      let rate = (policy.max_bytes() as f64 * 0.88 * 8.0 / seconds / 1000.0) as u32;
      let rate = rate.saturating_sub(if tracks.audio { 160 } else { 0 }).min(4500);
      if rate < 360 {
        return Err("insufficient video bitrate; choose a shorter range".into());
      }
      let size = if rate >= 1500 { 1920 } else { 1280 };
      let scale = format!(
        "scale=w='min({size},iw)':h='min({size},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
      );
      cmd.args([
        "-map",
        "0:V:0",
        "-map",
        "0:a:0?",
        "-vf",
        &scale,
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "22",
        "-maxrate",
        &format!("{rate}k"),
        "-bufsize",
        &format!("{}k", rate * 2),
        "-c:a",
        "aac",
        "-b:a",
        "160k",
      ]);
      ("mp4", "video/mp4")
    } else {
      cmd.args(["-map", "0:a:0", "-vn"]);
      if policy.flac() && seconds <= 30.0 {
        cmd.args(["-c:a", "flac"]);
        ("flac", "audio/flac")
      } else {
        let rate = ((policy.max_bytes() as f64 * 0.9 * 8.0 / seconds / 1000.0) as u32).min(192);
        let rate = [192, 160, 128, 112, 96]
          .into_iter()
          .find(|r| *r <= rate)
          .ok_or("choose a shorter audio range")?;
        cmd.args(["-c:a", "libmp3lame", "-b:a", &format!("{rate}k")]);
        ("mp3", "audio/mpeg")
      }
    };
    let dest = src.with_extension(ext);
    cmd.arg(&dest);
    run("ffmpeg", &mut cmd, 4096).await?;
    let output = probe(&dest).await?;
    if tracks.video != output.video
      || tracks.audio != output.audio
      || tracks.channels != output.channels
      || (output.duration - seconds).abs() > 0.15
    {
      return Err("could not verify duration or tracks of the prepared clip".into());
    }
    (
      bounded_file::read(&dest, policy.max_bytes())
        .await
        .map_err(|_| "media exceeds inline budget; select a shorter range")?,
      mime,
      output,
      if remux { "remuxed" } else { "transcoded" },
    )
  };
  let label = format!(
    "{mime} · source {start:.3}–{end:.3}s · {processing} · {}",
    if output.audio { "audio present" } else { "no audio" }
  );
  let details = json!({"start_s":start,"end_s":end,"has_audio":output.audio,"width":output.width,"height":output.height,"processing":processing,"duration_s":output.duration});
  Ok(Prepared { bytes, mime, units: seconds.ceil() as u32, label, details })
}
