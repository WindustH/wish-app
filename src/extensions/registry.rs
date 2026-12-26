//! The only composition root which enumerates bundled suppliers.
use super::contract::{FixedRead, Package};

pub(super) const FIXED_READS: &[FixedRead] = &super::zai::coding::SERVICES;

pub(super) fn packages() -> &'static [Package] {
  &[
    super::alibaba::package::PACKAGE,
    super::deepseek::package::PACKAGE,
    super::google::package::PACKAGE,
    super::kimi::package::PACKAGE,
    super::minimax::package::PACKAGE,
    super::openai::package::PACKAGE,
    super::siliconflow::package::PACKAGE,
    super::zai::package::PACKAGE,
    super::zai::package::CODING_CN,
    super::zai::package::CODING_GLOBAL,
  ]
}
