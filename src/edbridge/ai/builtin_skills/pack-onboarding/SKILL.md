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
2. In **ED-Bridge v3.0+**, Core starts domain-neutral with 6 universal connectors. Operators can install self-contained Bridge Packs from the guided **Welcome — Choose Your Bridge Packs** onboarding screen, **Web Studio -> Packs & Clients -> Browse Catalog**, or via CLI (`edbridge install-pack <pack_id> --trust-official-key`). Immediately after installation (or anytime via **Packs & Clients -> Quick Setup**), admins can run **Guided Quick Setup** to save plugin credentials to `.env`, import starter recipes with automatic destination binding, and generate personal companion configs in one step. To check for or apply updates independently of Core releases, use **Packs & Clients -> Check Updates** or `edbridge update-packs [--check]`.
3. Remind users that client companion archives (`.zip`) are **immutable and deterministic** (verifiable via SHA-256), while personal connection configs (`bridge_url`, ingest token, member handle) are generated separately via **Packs & Clients -> Generate Personal Config**.
4. For publisher verification in `plugin_trust_mode: "strict"`, explain that ED-Bridge enforces **zero implicit trust**: admins can explicitly pin the official Ed25519 key via **Trust Official ED-Bridge Key** in Studio or `edbridge trust-key --official`, pin third-party publisher keys with `edbridge trust-key publisher.pub --publisher "<Name>"`, or sign their own pack with `edbridge sign-pack <pack_dir> --key publisher.key --publisher "<Name>"`.
5. When a pack declares `artifacts` with `allowed_hosts`, remind remote-mode administrators to allowlist only required external hosts under **Configuration -> Security & Network**.
