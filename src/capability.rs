//! Stable built-in capability identities, names and command discovery.
//! Settings and executors attach policy to these identities instead of repeating name tables.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Capability {
  History,
  Perceive,
  Blob,
  Sessions,
  Shell,
  Script,
  Event,
  Task,
  Browser,
  AskUser,
  WebFetch,
  WebSearch,
  ImageGenerate,
  ExtensionDiscovery,
}
impl Capability {
  /// Stable advertisement order for a newly built generation.
  pub const ALL: [Self; 14] = [
    Self::History,
    Self::Perceive,
    Self::Blob,
    Self::Sessions,
    Self::Shell,
    Self::Script,
    Self::Event,
    Self::Task,
    Self::AskUser,
    Self::WebFetch,
    Self::WebSearch,
    Self::ImageGenerate,
    Self::ExtensionDiscovery,
    Self::Browser,
  ];
  pub fn from_tool(name: &str) -> Option<Self> {
    Some(match name {
      "history_read" | "history_query" => Self::History,
      "perceive" => Self::Perceive,
      "blob" => Self::Blob,
      "session" => Self::Sessions,
      "shell" | "shell_start" | "shell_edit" | "shell_poll" | "shell_write" | "shell_kill" => {
        Self::Shell
      }
      "event" => Self::Event,
      "script" => Self::Script,
      "task" => Self::Task,
      "browser" => Self::Browser,
      "ask_user" => Self::AskUser,
      "extension_tools" => Self::ExtensionDiscovery,
      _ => {
        return crate::extensions::catalog::find(name).map(|registration| {
          match registration.permission {
            crate::extensions::catalog::Permission::ImageGeneration => Self::ImageGenerate,
            crate::extensions::catalog::Permission::WebSearch => Self::WebSearch,
            crate::extensions::catalog::Permission::WebFetch => Self::WebFetch,
          }
        });
      }
    })
  }
  pub fn from_command(name: &str) -> Option<Self> {
    match name {
      "askuser" => Some(Self::AskUser),
      "websearch" => Some(Self::WebSearch),
      "webfetch" => Some(Self::WebFetch),
      "image_generate" => Some(Self::ImageGenerate),
      _ => Self::from_tool(name),
    }
  }
  pub fn command_backed(self) -> bool {
    !matches!(self, Self::Perceive | Self::Shell | Self::Script)
  }
  pub fn command_instruction(self) -> Option<&'static str> {
    Some(match self {
      Self::Event => "`wish event` — subscriptions, timers, inbox",
      Self::Sessions => "`wish session` — manage sessions",
      Self::Task => "`wish task` — background jobs and stdin",
      Self::Blob => "`wish blob` — session files",
      Self::WebSearch => "`wish websearch 'query'`",
      Self::WebFetch => "`wish webfetch 'URL'`",
      Self::ImageGenerate => {
        "`wish image generate 'prompt' [--reference BLOB_ID]` — paid; do not retry unknown outcomes"
      }
      Self::History => "`wish history` — read/query history",
      Self::Browser => "`wish browser` — browser control",
      Self::AskUser => "`wish askuser` — ask the user",
      _ => return None,
    })
  }
}
