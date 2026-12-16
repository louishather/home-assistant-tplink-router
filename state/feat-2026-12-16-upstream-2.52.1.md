# feat/2026-12-16-upstream-2.52.1

Merge upstream v2.52.1 into the fork, no version bump (stays 2.48.0-lh.2; release is a separate step).

## Done
- Merge commit: conflicts resolved (keep both in __init__, config_flow, en.json, README, CHANGELOG,
  requirements_test, manifest -> lib 5.46.0).
- coordinator: upstream collect()/Wi-Fi password read runs inside `_session_request` (held login);
  slow/fast split kept. Repeater, mesh clients and Wi-Fi passwords are slow data. Fast polls
  re-apply the cached mesh client list so ap_name/signal stay.
- collect_status tuple order: ... mesh_nodes, mesh_ap_list, led, ac, blocked, dhcp_leases, repeater_status.
- DHCP Leases sensor: translation_key + stable object id "DHCP Leases" (sensor.*_dhcp_leases), unique_id unchanged.

## Next
- Fix fork tests (dhcp_leases, slow_scan, hold_session, failure_cooldown), full pytest on 3.14, PR.
