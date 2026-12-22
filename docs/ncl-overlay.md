# NeuralCrew Labs — Core Engine Overlay Manifest (`docs/ncl-overlay.md`)

This manifest is the single source of truth for:
1. **Mandatory SDD & Boundary Paths** that MUST survive every upstream rebase or port.
2. **Custom Engine Patches** maintained on top of `NousResearch/hermes-agent` across DEV (`systemd`) and PROD (`Docker` + `s6-overlay`).

```yaml
mandatory_sdd_paths:
  - .agents/rules/01-sdd-workflow.md
  - .agents/rules/02-vps-guardrails.md
  - .agents/rules/03-code-standards.md
  - .agents/rules/04-memory-and-reuse.md
  - .skills
  - .atl/skill-registry.md
  - AGENTS.md
  - ARCHITECTURE.md
  - PROJECT_MEMORY.md
  - docs/ncl-overlay.md

engine_patches:
  - id: progress_replace_and_heartbeat
    env: both
    files:
      - gateway/run_turn_progress.py
      - gateway/run_turn.py
    summary: "Restore is_replace, suppress_replace_updates, _ProgressStatusUpdate, and 20s Spanish heartbeat."
  - id: whatsapp_progress_ux
    env: dev
    files:
      - gateway/progress_narrator.py
      - gateway/run_turn_progress.py
      - gateway/run_turn.py
      - gateway/run_turn_runner.py
      - gateway/platforms/base.py
    summary: "Delayed Spanish progress bubble (15s/25s), live-context qwen4 narrator (4.5s timeout), edit-in-place final reply, and clarify bubble rotation."
  - id: whatsapp_smart_intake_busy
    env: dev
    files:
      - gateway/whatsapp_intake_arbiter.py
      - gateway/platforms/base.py
      - gateway/platforms/helpers.py
      - gateway/run_busy.py
      - gateway/run_config_loaders.py
      - gateway/run_inbound.py
      - gateway/run_turn.py
      - gateway/slash_commands.py
      - plugins/platforms/whatsapp/adapter.py
    summary: "Unified WhatsApp burst collector (5.0/6.5/4.0 presence/20.0, multimodal, _batch_items[]), busy_input_mode smart arbiter (STEER/QUICK_REPLY+reset/QUEUE/ABSORB), and pre-admission idle burst analysis."
  - id: stale_local_session_prune
    env: dev
    files:
      - gateway/run_housekeeping_disk.py
      - gateway/run.py
    summary: "Hourly in-memory prune of inactive :local: routing entries older than 7 days under SessionStore._lock."
  - id: group_social_arbiter
    env: dev
    files:
      - gateway/group_social_arbiter.py
      - gateway/platforms/whatsapp_common.py
      - gateway/platforms/helpers.py
      - gateway/run.py
      - gateway/run_inbound.py
      - plugins/platforms/whatsapp/adapter.py
    summary: "Native gateway group social arbiter (Option C) enabled opt-out by default with root-to-profile inheritance, group_policy: open conservative client default, passive ring-buffer, anti-loop, ESCALATE_DM, fail-closed mention fallback, and bare-number mention fix."
  - id: telegram_ux_intelligence
    env: dev
    files:
      - gateway/group_social_arbiter.py
      - gateway/platforms/helpers.py
      - gateway/run_busy.py
      - gateway/run_inbound.py
      - gateway/run_turn.py
      - plugins/platforms/telegram/adapter.py
      - plugins/platforms/telegram/telegram_batching.py
    summary: "Telegram adaptation of Bloques 1-3: delayed Spanish progress bubble with finalize=True edit-in-place and overflow split, explicit human burst delay without presence, smart busy intake (skipping legacy grace queue), topic-isolated GroupRingBuffer, and free_response_chats bypass for ingest groups."
  - id: discord_ux_intelligence
    env: dev
    files:
      - gateway/group_social_arbiter.py
      - gateway/platforms/helpers.py
      - gateway/run_busy.py
      - gateway/run_inbound.py
      - plugins/platforms/discord/adapter.py
      - plugins/platforms/discord/adapter_hint.py
    summary: "Discord adaptation of Bloques 1-3: delayed Spanish progress with REQUIRES_EDIT_FINALIZE/SPLITS_OVERSIZED_FINAL_EDIT overflow split (>2000 chars), root-inherited batching (4.5/6.0/3.5/18.0 + multimodal) wired to native on_typing, smart busy intake excluding bots, group social arbiter with auto_thread passive-observe guard and reply_to_is_other_bot silence, and native Discord formatting hint."
  - id: whatsapp_bridge_hardening
    env: both
    files:
      - scripts/whatsapp-bridge/bridge.js
      - scripts/whatsapp-bridge/bridge_helpers.js
      - scripts/whatsapp-bridge/bridge_auth.js
      - scripts/whatsapp-bridge/package.json
    summary: "adContext extraction, inbound dedupe, /presence, bridge_auth bearer proof, fetchLatestWaWebVersion, link-preview-js."
  - id: wa_route_tie_and_dsml
    env: both
    files:
      - gateway/run.py
      - agent/dsml_guard.py
    summary: "unambiguous_route_target multi-profile routing, Spanish stall guard, and HERMES-DSML-GUARD."
  - id: killguard
    env: both
    files:
      - agent/deadline.py
      - agent/killguard.py
      - cron/scheduler_script.py
    summary: "Verified-identity process group termination for cron/subagent deadlines."
  - id: prod_docker_overlay
    env: prod
    files:
      - docker-compose.yml
      - nginx-proxy/config/nginx.conf
      - plugins/observability/jev_judge/worker.py
      - tools/uvx
    summary: "PROD Tailscale ports (9119/8646), volumes, client_max_body_size 25m, JEV judge worker, and live jev_guard.js hook in /opt/data/scripts/whatsapp-bridge/bridge.js."
```
