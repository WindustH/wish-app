//! Independent capabilities beyond the conversational LLM protocol.
//! Each extension owns its provider formats and feature-specific input/output contracts.
//! Application composition supplies accounts and policy; shared infrastructure does not
//! impose a universal generation request on unrelated capabilities.
pub mod catalog;
pub(crate) mod shared;

pub mod alibaba;
pub mod deepseek;
pub mod google;
pub mod kimi;
pub mod minimax;
pub mod openai;
pub mod siliconflow;
pub mod zai;

pub(crate) mod read_registry;

pub(crate) mod image_registry;
pub(crate) mod image_runtime;

pub(crate) mod invocation;

mod contract;
mod registry;

mod web_tool;
