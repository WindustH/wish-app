pub(super) fn review_fixture() {
  let now = Instant::now();
  let mut schedule = RefreshSchedule::default();
  let mut config = super::accounts::AccountConfig::default();
  config.refresh_token = Some("fixture-refresh".into());
  assert!(schedule.ready("account:a", &config, now));
  schedule.failed("account:a", &config, now);
  assert!(!schedule.ready("account:a", &config, now + Duration::from_secs(60)));
  assert!(schedule.ready("account:a", &config.clone(), now + Duration::from_secs(120)));
  for _ in 0..20 {
    schedule.failed("account:a", &config, now);
  }
  assert!(!schedule.ready("account:a", &config, now + Duration::from_secs(3599)));
  assert!(schedule.ready("account:a", &config, now + Duration::from_secs(3600)));
  config.refresh_token = Some("new-login".into());
  assert!(schedule.ready("account:a", &config, now));
  assert!(
    schedule.0.is_empty(),
    "new login clears the old failure budget"
  );
}
