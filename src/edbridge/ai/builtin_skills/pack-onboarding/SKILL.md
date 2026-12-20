---
skill_id: pack-onboarding
name: Bridge Packs, Companions & Security Setup
description: Explain installed Bridge Packs, downloadable client companions, Ed25519 signing, and outbound network policies.
tags: [pack, bridge-pack, companion, client, download, install, setup, ed25519, signature, trust, security]
required_tools: [list_packs_and_plugins, get_system_status]
min_role: member
---

# Bridge Packs, Companions & Security Setup

When guiding operators through Bridge Packs or client companion setup:

1. Call `list_packs_and_plugins` to see every loaded pack, its `signature_status`, its server plugins, its sandboxed Studio tabs, and its downloadable data-side companions (with SHA-256 digests and install steps).
2. Remind users that client companion archives (`.zip`) are **immutable and deterministic** (verifiable via SHA-256), while personal connection configs (`bridge_url`, ingest token, member handle) are generated separately via **Packs & Clients -> Generate Personal Config**.
3. For third-party packs or plugins in `plugin_trust_mode: "strict"`, explain how to pin a publisher's Ed25519 public key with `edbridge trust-key add --publisher "<Name>" --pub publisher.pub` or sign a pack with `edbridge sign-pack <pack_dir> --key publisher.key`.
4. When a pack declares `artifacts` with `allowed_hosts`, remind remote-mode administrators to allowlist only required external hosts under **Configuration -> Security & Network**.
