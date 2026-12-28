//! Application configuration and use cases. Server adapters call this layer.
pub(crate) mod account_pool;
pub(crate) mod accounts;
pub(crate) mod app;
pub(crate) mod archives;
pub(crate) mod attachments;
pub(crate) mod background_tools;
pub(crate) mod bridge;
pub(crate) mod bridge_access;
pub(crate) mod browser;
pub(crate) mod browser_login;
pub(crate) mod chat_run_projection;
mod coding_plan;
pub(crate) mod compaction_item;
pub(crate) mod config;
pub(crate) mod config_file;
pub(crate) mod context;
pub(crate) mod copilot_login;
pub(crate) mod directory_queries;
mod draft_uploads;
pub(crate) mod elicit;
pub(crate) mod error;
pub(crate) mod events;
pub(crate) mod fetch;
pub(crate) mod folder_access;
pub(crate) mod history_queries;
pub(crate) mod input;
pub(crate) mod instructions;
pub(crate) mod library_tool;
pub(crate) mod mcp;
pub(crate) mod mcp_access;
pub(crate) mod model_observation;
pub(crate) mod naming;
pub(crate) mod peer_commands;
pub(crate) mod presets;
pub(crate) mod provider;
pub(crate) mod provider_operations;
pub(crate) mod quota;
pub(crate) mod runtime_access;
pub(crate) mod runtime_status;
pub(crate) mod sampling;
pub(crate) mod script;
pub(crate) mod script_policy;
pub(crate) mod search;
pub(crate) mod session;
pub(crate) mod session_access;
pub(crate) mod session_commands;
pub(crate) mod session_edit;
pub(crate) mod session_model;
pub(crate) mod session_queries;
pub(crate) mod session_questions;
pub(crate) mod settings;
mod shortcuts;
pub(crate) mod skill_access;
pub(crate) mod skills;
mod sound;
pub(crate) mod storage_cleanup;
pub(crate) mod storage_usage;
pub(crate) mod task_access;
pub(crate) mod terminal_access;
pub(crate) mod usage_queries;
pub(crate) mod web_services;

pub mod tool_commands;

pub mod command_trace;

mod pagination;
pub(crate) mod resource_preview;

mod session_creation;
mod session_reclaim;
pub(crate) mod session_temp;
mod workspace;

pub(crate) mod credentials;

mod model_images;
mod model_media;

mod capabilities;

mod identity;

pub mod image_generation;
mod legacy_media_jobs;

pub(crate) mod google_login;

pub(crate) mod library;
pub(crate) mod library_cleanup;
pub(crate) mod library_items;

mod env_aliases;

pub(crate) mod websites;
