use super::*;
use serde_json::json;

#[test]
fn retired_media_settings_are_ignored_but_shared_accounts_survive() {
  let mut config: Config = serde_json::from_value(json!({
    "video_generation": {"order":["old"],"providers":{"old":{"preset":"runway_video","credential_id":"missing"}}},
    "audio_generation": {"providers":{"old":{"preset":"elevenlabs_speech"}}},
    "audio_transcription": {"providers":{"old":{"preset":"xai_asr"}}},
    "accounts": {"old":{"preset":"elevenlabs","api_key":"test-key"}},
    "defaults":{"tools":{
      "video_generate":true,"video_generate_delivery":"command",
      "audio_generate":true,"audio_generate_delivery":"tool",
      "audio_transcribe":true,"audio_transcribe_delivery":"command",
      "image_generate":true
    }}
  }))
  .unwrap();
  config.normalize_accounts().unwrap();
  config.validate().unwrap();
  assert!(config.build_accounts().unwrap().contains_key("account:old"));
  let saved = serde_json::to_value(&config).unwrap();
  assert_eq!(saved["accounts"]["old"]["api_key"], "test-key");
  for key in ["video_generation", "audio_generation", "audio_transcription"] {
    assert!(saved.get(key).is_none());
  }
  let tools = saved["defaults"]["tools"].as_object().unwrap();
  assert_eq!(tools["image_generate"], true);
  assert_eq!(tools["web_search_delivery"], "command");
  for key in ["video_generate", "audio_generate", "audio_transcribe"] {
    assert!(!tools.contains_key(key));
    assert!(!tools.contains_key(&format!("{key}_delivery")));
  }
  assert!(serde_json::from_value::<Config>(json!({"unknown_setting": null})).is_err());
}

#[test]
fn retired_media_switches_in_session_records_do_not_reappear() {
  let switches = Defaults::default().tools;
  let mut stored = serde_json::to_value(&switches).unwrap();
  stored["audio_generate"] = json!(true);
  stored["audio_generate_delivery"] = json!("command");
  assert_eq!(serde_json::from_value::<ToolSwitches>(stored.clone()).unwrap(), switches);
  stored["unknown_setting"] = json!(true);
  assert!(serde_json::from_value::<ToolSwitches>(stored).is_err());
}
