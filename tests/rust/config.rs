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

#[test]
fn builtin_extensions_only_offer_native_model_accounts() {
  for category in ["fetch", "search", "image"] {
    for preset in crate::extensions::catalog::presets(category) {
      let ids = preset["account_presets"].as_array().or_else(|| preset["borrows_from"].as_array());
      let accounts = ids
        .map(|a| a.iter().collect::<Vec<_>>())
        .unwrap_or_else(|| vec![&preset["account_preset"]]);
      assert!(!accounts.is_empty());
      for id in accounts {
        assert!(
          super::super::presets::find_provider(id.as_str().unwrap()).is_some(),
          "{category} {}: {id}",
          preset["id"]
        );
      }
    }
  }
}
#[test]
fn only_retired_bindings_leave_stored_config() {
  let config:Config=serde_json::from_value(json!({
    "accounts":{"a":{"preset":"openai_codex","api_key":"test"}},
    "search":{"providers":{"old":{"preset":"brave"},"live":{"preset":"openai_codex_search","credential_id":"a"}},"order":["old","live"]},
    "fetch":{"providers":{"reader":{"preset":"jina_reader"}},"order":["reader"]},
    "image_generation":{"providers":{"old":{"preset":"seedream_images","model":"test"}},"order":["old"]},
    "defaults":{"tools":{"audio_generate":true}}
  })).unwrap();
  assert!(config.validate().is_err());
  let (new, changed) = super::super::config_file::ConfigFile::normalize_stored(&config).unwrap();
  assert!(changed);
  new.validate().unwrap();
  assert_eq!(new.search.order, ["live"]);
  assert!(new.fetch.order.is_empty());
  assert!(new.image_generation.providers.is_empty());
  assert_eq!(new.accounts["a"].api_key.as_deref(), Some("test"));
  assert!(!new.defaults.tools.sound);
  assert!(!super::super::config_file::ConfigFile::normalize_stored(&new).unwrap().1);
}

#[test]
fn sound_imports_each_enabled_model_account_once_and_respects_explicit_empty_settings() {
  use super::super::config_file::ConfigFile;
  let old:Config=serde_json::from_value(json!({
    "accounts":{"a":{"preset":"openai_codex","api_key":"a","proxy_enabled":false},"b":{"preset":"openai_codex","api_key":"b"},"c":{"preset":"openai_codex"},"other":{"preset":"deepseek"}},
    "providers":{"first":{"preset":"openai_codex","protocol":"codex_responses","base_url":"https://example.org","path":"/responses","credential_ids":["a","b"]},"default":{"preset":"openai_codex","protocol":"codex_responses","base_url":"https://example.org","path":"/responses","credential_id":"b"},"off":{"enabled":false,"preset":"openai_codex","protocol":"codex_responses","base_url":"https://example.org","path":"/responses","credential_id":"c"}},
    "defaults":{"provider":"default"}
  })).unwrap();
  let (mut new, migrated) = ConfigFile::normalize_stored(&old).unwrap();
  assert!(!migrated);
  new.validate().unwrap();
  let services = new.sound.as_ref().unwrap();
  assert_eq!(services.order, ["b", "a"]);
  assert!(!services.providers["a"].proxy_enabled);
  let mut bad = services.clone();
  bad.providers.get_mut("a").unwrap().credential_id = "other".into();
  assert!(bad.validate(&new.accounts).is_err());
  bad.providers.get_mut("a").unwrap().credential_id = "b".into();
  assert!(bad.validate(&new.accounts).is_err());
  let mut bad = services.clone();
  bad.order[1] = "b".into();
  assert!(bad.validate(&new.accounts).is_err());
  new.sound = Some(Default::default());
  assert!(ConfigFile::normalize_stored(&new).unwrap().0.sound.unwrap().providers.is_empty());
  assert!(!new.defaults.tools.sound);
}
