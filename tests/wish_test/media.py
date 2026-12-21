"""Synthetic audio/video bytes for resource upload, download, and playback tests."""
import io
import wave

buf = io.BytesIO()
with wave.open(buf, 'wb') as audio:
    audio.setnchannels(1); audio.setsampwidth(2); audio.setframerate(16000); audio.writeframes(b'\0\0' * 1600)
WAV = buf.getvalue()
MP4 = b'\x00\x00\x00\x18ftypmp42' + b'\0' * 120000
