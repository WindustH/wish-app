//! The only composition root which enumerates bundled suppliers.
use super::contract::{FixedRead, Package};

pub(super) const FIXED_READS: &[FixedRead] = &super::zai::coding::SERVICES;

pub(super) fn packages() -> &'static [Package] {
  &[
    super::alibaba::package::PACKAGE,
    super::bfl::package::PACKAGE,
    super::bocha::package::PACKAGE,
    super::brave::package::PACKAGE,
    super::deepseek::package::PACKAGE,
    super::exa::package::PACKAGE,
    super::fal::package::PACKAGE,
    super::google::package::PACKAGE,
    super::jimeng::package::PACKAGE,
    super::jina::package::PACKAGE,
    super::kimi::package::PACKAGE,
    super::metaso::package::PACKAGE,
    super::minimax::package::PACKAGE,
    super::novelai::package::PACKAGE,
    super::openai::package::PACKAGE,
    super::perplexity::package::PACKAGE,
    super::replicate::package::PACKAGE,
    super::runninghub::package::PACKAGE,
    super::searxng::package::PACKAGE,
    super::seedance::package::PACKAGE,
    super::serper::package::PACKAGE,
    super::siliconflow::package::PACKAGE,
    super::stability::package::PACKAGE,
    super::tavily::package::PACKAGE,
    super::together::package::PACKAGE,
    super::xai::package::PACKAGE,
    super::zai::package::PACKAGE,
    super::zai::package::CODING_CN,
    super::zai::package::CODING_GLOBAL,
  ]
}
