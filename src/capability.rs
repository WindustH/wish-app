//! Stable built-in capability identities, names and command discovery.
//! Settings and executors attach policy to these identities instead of repeating name tables.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Capability {
  History,
  Perceive,
  Library,
  Sessions,
  Shell,
  Script,
  Context,
  Task,
  Browser,
  AskUser,
  Elicit,
  WebFetch,
  WebSearch,
  ImageGenerate,
  AudioGenerate,
  ExtensionDiscovery,
}
impl Capability {
  /// Stable advertisement order for a newly built generation.
  pub const ALL: [Self; 16] = [
    Self::History,
    Self::Perceive,
    Self::Library,
    Self::Sessions,
    Self::Shell,
    Self::Script,
    Self::Context,
    Self::Task,
    Self::AskUser,
    Self::Elicit,
    Self::WebFetch,
    Self::WebSearch,
    Self::ImageGenerate,
    Self::AudioGenerate,
    Self::ExtensionDiscovery,
    Self::Browser,
  ];
  pub fn from_tool(name: &str) -> Option<Self> {
    Some(match name {
      "history_read" | "history_query" => Self::History,
      "perceive" => Self::Perceive,
      "library" => Self::Library,
      "session" => Self::Sessions,
      "shell" | "shell_start" | "shell_edit" | "shell_poll" | "shell_write" | "shell_kill" => {
        Self::Shell
      }
      "script" => Self::Script,
      "context" => Self::Context,
      "task" => Self::Task,
      "browser" => Self::Browser,
      "elicit" => Self::Elicit,
      "ask_user" => Self::AskUser,
      "extension_tools" => Self::ExtensionDiscovery,
      _ => {
        return crate::extensions::catalog::find(name).map(|r| Self::from_permission(r.permission));
      }
    })
  }
  pub(crate) fn from_permission(permission: crate::extensions::catalog::Permission) -> Self {
    use crate::extensions::catalog::Permission;
    match permission {
      Permission::ImageGeneration => Self::ImageGenerate,
      Permission::AudioGeneration => Self::AudioGenerate,
      Permission::WebSearch => Self::WebSearch,
      Permission::WebFetch => Self::WebFetch,
    }
  }
  pub fn from_command(name: &str) -> Option<Self> {
    match name {
      "web_search" => Some(Self::WebSearch),
      "web_fetch" => Some(Self::WebFetch),
      "image_generate" => Some(Self::ImageGenerate),
      "audio_generate" => Some(Self::AudioGenerate),
      _ => Self::from_tool(name),
    }
  }
  pub fn command_backed(self) -> bool {
    !matches!(self, Self::Perceive | Self::Shell | Self::Script | Self::Context)
  }
  pub fn command_instruction(self) -> Option<&'static str> {
    Some(match self {
      Self::Sessions => "`wish session` — manage sessions",
      Self::Task => "`wish task` — background jobs and stdin",
      Self::Library => {
        "`wish library` — Wish Library: files, links, Elicit documents and local websites. Add a website only once; reuse its ID with `wish library mention ID`."
      }
      Self::WebSearch => "`wish web_search 'query'`",
      Self::WebFetch => "`wish web_fetch 'URL'`",
      Self::AudioGenerate => {
        "`wish audio_generate 'description' --seconds N` — ChatGPT Sound. Speech: see --help. Uses quota; never repeat an uncertain submission."
      }
      Self::ImageGenerate => {
        "`wish image_generate 'prompt' [--reference RESOURCE_ID]` — paid; do not retry unknown outcomes"
      }
      Self::History => "`wish history` — read/query history",
      Self::Browser => "`wish browser` — browser control",
      Self::Elicit => {
        "`wish elicit` — build an interactive preference document with the user. When intent is vague, use branching questions to clarify what they want. Plan multiple paths ahead. Choices are relative preferences, not instructions."
      }
      Self::AskUser => "`wish ask_user` — ask the user",
      _ => return None,
    })
  }
}
