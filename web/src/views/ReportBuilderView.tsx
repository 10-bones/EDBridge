import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  Bell,
  Braces,
  CheckCircle,
  Copy,
  Database,
  Eye,
  Mail,
  MessageSquare,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Send,
  Settings,
  Smartphone,
  Trash2,
  Wand2,
} from "lucide-react";
import {
  api,
  AuthUser,
  Campaign,
  DestinationFormatSpec,
  hasPerm,
  MessageAction,
  ReportTemplate,
} from "../api";
import { FieldAvailability, PinnedFieldInput, RawDataExplorer } from "../components/RawDataExplorer";
import {
  buildEditorRegistry,
  loadSavedEditorId,
  resolveEditorDescriptor,
  saveEditorId,
} from "../editors/registry";
import { PluggableEditor } from "../editors/PluggableEditor";
import type {
  EditorFormatAction,
  EditorHandle,
  PluginEditorManifestEntry,
} from "../editors/types";
import { AggregateBuilder, IfElseBuilder, LoopTableBuilder, STARTER_PRESETS } from "../components/TemplateBlockBuilders";
import { ActionsEditor } from "../components/report_builder/ActionsEditor";
import { EnricherStagePanel } from "../components/report_builder/EnricherStagePanel";
import { FormattingToolbar } from "../components/report_builder/FormattingToolbar";
import { MailMergeFlowBar } from "../components/report_builder/MailMergeFlowBar";
import { PinnedFieldPalette } from "../components/report_builder/PinnedFieldPalette";
import { PreviewOutputCard } from "../components/report_builder/PreviewOutputCard";
import { TemplateSettingsCard } from "../components/report_builder/TemplateSettingsCard";
import {
  BUILTIN_TEMPLATE_VARS,
  DEFAULT_CHIPS,
  EMPTY_TEMPLATE,
  extractTemplateRefs,
  isMultilineSlot,
  loadPinnedChips,
  type PinnedChip,
  previewChipValue,
  resolvePath,
  SEV_COLOR,
  slotLabel,
  STORAGE_KEY,
  synthesizeSample,
} from "../components/report_builder/templateHelpers";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user?: AuthUser | null;
  activeCampaignId?: string;
}

export const ReportBuilderView: React.FC<Props> = ({ notify, user, activeCampaignId }) => {
  const [templates, setTemplates] = useState<Record<string, ReportTemplate>>({});
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [types, setTypes] = useState<any[]>([]);
  const [samples, setSamples] = useState<Record<string, any[]>>({});
  const [fetchedEvents, setFetchedEvents] = useState<
    Record<string, { event: any; label: string }>
  >({});
  const [targets, setTargets] = useState<any[]>([]);
  const [availableEnrichers, setAvailableEnrichers] = useState<string[]>([]);
  const [pluginPresets, setPluginPresets] = useState<Array<{ label: string; description?: string; template: Partial<ReportTemplate> }>>([]);
  const [sampleReplays, setSampleReplays] = useState<Array<{ plugin_id: string; action: string; label: string; default_payload?: Record<string, any> }>>([]);
  const [pluginEditors, setPluginEditors] = useState<PluginEditorManifestEntry[]>([]);
  const [selectedEnrichers, setSelectedEnrichers] = useState<string[]>([]);
  const [enrichedContext, setEnrichedContext] = useState<Record<string, any>>({});
  const [enrichStatus, setEnrichStatus] = useState<Record<string, { mode: "live" | "sample" | "error"; note?: string }>>({});
  const [enriching, setEnriching] = useState<boolean>(false);
  const [stagedSources, setStagedSources] = useState<Record<string, any>>({});
  const [stageAlias, setStageAlias] = useState<string>("");
  const [activeBuilder, setActiveBuilder] = useState<null | "loop" | "agg" | "if">(null);
  const [destinationsList, setDestinationsList] = useState<any[]>([]);
  const [routesList, setRoutesList] = useState<string[]>([]);
  const [timersList, setTimersList] = useState<Array<{ timer_id: string; name?: string }>>([]);
  const [destinationFormats, setDestinationFormats] = useState<Record<string, DestinationFormatSpec>>({});
  const [destinationInstanceFormats, setDestinationInstanceFormats] = useState<Record<string, DestinationFormatSpec>>({});
  const [probingFormat, setProbingFormat] = useState<boolean>(false);
  const [activeEditorId, setActiveEditorId] = useState<string>(loadSavedEditorId);
  const [testDestId, setTestDestId] = useState<string>("");
  const [sendingTest, setSendingTest] = useState<boolean>(false);
  const [draft, setDraft] = useState<ReportTemplate>({ ...EMPTY_TEMPLATE, template_id: "new_report" });
  const [selectedSampleKey, setSelectedSampleKey] = useState<string>("");
  const [preview, setPreview] = useState<any>(null);
  const [previewTab, setPreviewTab] = useState<"discord" | "input" | "raw" | "plain">("discord");
  const [customJson, setCustomJson] = useState<string>("");
  const [customJsonError, setCustomJsonError] = useState<string>("");
  const [showSettings, setShowSettings] = useState<boolean>(false);
  const [pinnedChips, setPinnedChips] = useState<PinnedChip[]>(loadPinnedChips);
  const [activeSlot, setActiveSlot] = useState<string>("body");

  const inputRefs = useRef<Record<string, HTMLInputElement | HTMLTextAreaElement | null>>({});
  const editorRefs = useRef<Record<string, EditorHandle | null>>({});
  const selectionRef = useRef<{ slot: string; start: number; end: number }>({ slot: "body", start: 0, end: 0 });
  const rightPaneRef = useRef<HTMLDivElement | null>(null);

  const editorRegistry = useMemo(() => buildEditorRegistry(pluginEditors), [pluginEditors]);
  const activeEditor = useMemo(
    () => resolveEditorDescriptor(editorRegistry, activeEditorId),
    [editorRegistry, activeEditorId],
  );

  const selectEditorPlugin = (nextId: string) => {
    setActiveEditorId(nextId);
    saveEditorId(nextId);
  };

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(pinnedChips));
    } catch {
      // ignore storage errors
    }
  }, [pinnedChips]);

  const pinnedExprSet = useMemo(() => new Set(pinnedChips.map((c) => c.expr)), [pinnedChips]);

  const load = async () => {
    try {
      const [sc, sm, tg, res, rtRes, tmRes] = await Promise.all([
        api("/api/v1/schemas"),
        api("/api/v1/samples").catch(() => ({ samples: {} })),
        api("/api/v1/targets").catch(() => ({ targets: [] })),
        api("/api/v1/resources").catch(() => ({ destinations: [] })),
        api("/api/v1/routes").catch(() => ({ routes: [] })),
        api("/api/v1/timers").catch(() => ({ timers: [] })),
      ]);
      setTemplates(sc.templates || {});
      setCampaigns(sc.campaigns || []);
      const dests: any[] = res.destinations || [];
      setDestinationsList(dests);
      setRoutesList((rtRes.routes || []).map((r: any) => String(r.route_id || "")).filter(Boolean));
      setTimersList(
        (tmRes.timers || [])
          .filter((t: any) => t?.timer_id)
          .map((t: any) => ({ timer_id: String(t.timer_id), name: t.name ? String(t.name) : undefined })),
      );
      const fmts: Record<string, DestinationFormatSpec> = sc.destination_formats || {};
      setDestinationFormats(fmts);
      setDestinationInstanceFormats(sc.destination_instance_formats || {});
      if (!testDestId && dests.length > 0) setTestDestId(dests[0].destination_id);
      // Initialize draft.target_destination with first configured destination or default sink format
      setDraft((prev) => {
        if (prev.target_destination) return prev;
        const initialDest =
          dests[0]?.destination_id ||
          (fmts["discord.webhook"] ? "discord.webhook" : Object.keys(fmts)[0] || "");
        return initialDest ? { ...prev, target_destination: initialDest } : prev;
      });
      const rawTypes: any[] = sc.type_catalog?.types || [];
      const tlist = rawTypes
        .filter((t: any) => t.sample || (t.plugin_id && t.plugin_id !== "core"))
        .map((t: any) => (t.sample ? t : { ...t, sample: synthesizeSample(t) }));
      setTypes(tlist);
      setSamples(sm.samples || {});
      setPluginPresets(sc.studio_ui?.template_presets || []);
      setSampleReplays(sc.studio_ui?.sample_replays || []);
      setPluginEditors(sc.studio_ui?.editors || []);
      const enList: string[] = sc.enrichers || [];
      setAvailableEnrichers(enList);
      setSelectedEnrichers((prev) => (prev.length === 0 ? enList : prev));
      const pollerSet = new Set<string>(sc.pollers || []);
      setTargets((tg.targets || []).filter((t: any) => t.enabled && (pollerSet.size === 0 || pollerSet.has(t.plugin))));
      if (!selectedSampleKey && tlist.length > 0) {
        setSelectedSampleKey(`type:${tlist[0].type_id}`);
      }
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const fetchTargetLive = async (targetId: string) => {
    try {
      notify(`Fetching live data from ${targetId}...`);
      const res = await api(`/api/v1/targets/${encodeURIComponent(targetId)}/poll`, { method: "POST" });
      const evs: any[] = res.events || [];
      if (evs.length === 0) {
        notify(`No events returned from ${targetId}`, true);
        return;
      }
      const next: Record<string, { event: any; label: string }> = { ...fetchedEvents };
      let firstKey = "";
      evs.forEach((ev, idx) => {
        const displayName =
          (typeof ev.data?.name === "string" && ev.data.name.trim()) ||
          (typeof ev.data?.title === "string" && ev.data.title.trim()) ||
          ev.event_type ||
          "event";
        const stableId =
          typeof ev.event_id === "string" && ev.event_id.trim()
            ? ev.event_id.trim()
            : `idx-${idx + 1}`;
        const key = `${targetId}:${stableId}`;
        const label = `${targetId}: ${displayName} (#${idx + 1})`;
        next[key] = { event: ev, label };
        if (!firstKey) firstKey = `fetched:${key}`;
      });
      setFetchedEvents(next);
      setSelectedSampleKey(firstKey);
      notify(`Loaded ${evs.length} live event(s) from ${targetId}`);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const baseSampleEvent = useMemo(() => {
    if (selectedSampleKey === "custom") {
      try {
        return JSON.parse(customJson);
      } catch {
        return null;
      }
    }
    if (selectedSampleKey.startsWith("fetched:")) {
      return fetchedEvents[selectedSampleKey.slice(8)]?.event || null;
    }
    if (selectedSampleKey.startsWith("live:")) {
      const k = selectedSampleKey.slice(5);
      const list = samples[k] || [];
      return list[list.length - 1] || null;
    }
    if (selectedSampleKey.startsWith("type:")) {
      const k = selectedSampleKey.slice(5);
      const found = types.find((t) => t.type_id === k);
      return found?.sample || null;
    }
    return null;
  }, [selectedSampleKey, customJson, fetchedEvents, samples, types]);

  const currentSampleEvent = useMemo(() => {
    if (!baseSampleEvent) return null;
    const hasEnrich = Object.keys(enrichedContext).length > 0;
    const hasStaged = Object.keys(stagedSources).length > 0;
    if (!hasEnrich && !hasStaged) return baseSampleEvent;
    const mergedCtx: Record<string, any> = {
      ...(baseSampleEvent.context || {}),
      ...enrichedContext,
    };
    if (hasStaged) {
      mergedCtx.sources = { ...(mergedCtx.sources || {}), ...stagedSources };
    }
    return { ...baseSampleEvent, context: mergedCtx };
  }, [baseSampleEvent, enrichedContext, stagedSources]);

  const activeTriggerId = draft.target_type || currentSampleEvent?.event_type || "";

  const activeTypeDescriptor = useMemo(
    () => types.find((t) => t.type_id === activeTriggerId) || null,
    [types, activeTriggerId],
  );

  const groupedTriggerTypes = useMemo(() => {
    const groups: Record<string, any[]> = {};
    for (const t of types) {
      const pid = t.plugin_id || "other";
      if (!groups[pid]) groups[pid] = [];
      groups[pid].push(t);
    }
    return groups;
  }, [types]);

  const extraLiveEventTypes = useMemo(() => {
    const known = new Set(types.map((t) => t.type_id));
    return Object.keys(samples).filter((k) => !known.has(k));
  }, [types, samples]);

  const syncSampleToTrigger = useCallback(
    (typeId: string, liveSamples = samples, registeredTypes = types) => {
      if (!typeId) return;
      if (liveSamples[typeId]?.length > 0) {
        setSelectedSampleKey(`live:${typeId}`);
      } else if (registeredTypes.some((t) => t.type_id === typeId)) {
        setSelectedSampleKey(`type:${typeId}`);
      }
    },
    [samples, types],
  );

  const selectTriggerType = (typeId: string) => {
    setDraft((d) => ({ ...d, target_type: typeId }));
    syncSampleToTrigger(typeId);
  };

  const availabilityFor = useCallback(
    (path: string): FieldAvailability => {
      const p = path.toLowerCase();
      if (
        p === "timestamp" ||
        p === "event_type" ||
        p === "event_id" ||
        p === "source_id" ||
        p === "target_id"
      ) {
        return "always";
      }
      if (p.startsWith("traits.")) {
        const traitName = p.split(".")[1];
        if (activeTypeDescriptor?.traits?.includes(traitName)) return "always";
        return "optional";
      }
      if (p.startsWith("context.campaign.") || p.startsWith("context.sources.")) {
        return "always";
      }
      if (
        p.startsWith("context.ed_session.") ||
        p.startsWith("context.session.") ||
        (currentSampleEvent?.event_type === "ed.session.snapshot" && p.startsWith("data."))
      ) {
        return "session";
      }
      if (p.startsWith("context.")) {
        const provider = path.split(".")[1];
        if (provider && (provider in enrichedContext || selectedEnrichers.includes(provider))) {
          return "event";
        }
        return "optional";
      }
      if (
        p.includes("stationname") ||
        p.includes("stationtype") ||
        p.includes("marketid") ||
        p.includes("closestmarket") ||
        p.includes(".notes") ||
        p.includes("timedue") ||
        p.includes("pendingjump")
      ) {
        return "optional";
      }
      if (currentSampleEvent) {
        const val = resolvePath(currentSampleEvent, path);
        if (val === null || val === undefined || val === "") return "optional";
      }
      if (p.startsWith("data.")) return "event";
      return "event";
    },
    [activeTypeDescriptor, currentSampleEvent, enrichedContext, selectedEnrichers],
  );

  const fieldCheck = useMemo(() => {
    const refs = extractTemplateRefs(draft);
    const verified: string[] = [];
    const optionalWarn: string[] = [];
    const missing: string[] = [];
    if (!currentSampleEvent) {
      return { total: refs.length, verified, optionalWarn, missing };
    }
    for (const ref of refs) {
      const val = resolvePath(currentSampleEvent, ref.path);
      if (val === undefined) {
        if (ref.hasDefault) optionalWarn.push(ref.path);
        else missing.push(ref.path);
      } else {
        const av = availabilityFor(ref.path);
        if (av === "optional" && !ref.hasDefault) optionalWarn.push(ref.path);
        else verified.push(ref.path);
      }
    }
    return { total: refs.length, verified, optionalWarn, missing };
  }, [draft, currentSampleEvent, availabilityFor]);

  const activeConfiguredDest = useMemo(
    () => destinationsList.find((d) => d.destination_id === (draft.target_destination || "")) || null,
    [destinationsList, draft.target_destination],
  );

  const activeFormat: DestinationFormatSpec = useMemo(() => {
    const key = (draft.target_destination || "").trim();
    if (key && destinationInstanceFormats[key]) return destinationInstanceFormats[key];
    if (activeConfiguredDest && destinationFormats[activeConfiguredDest.plugin]) {
      return destinationFormats[activeConfiguredDest.plugin];
    }
    if (key && destinationFormats[key]) return destinationFormats[key];
    if (destinationFormats["discord.webhook"]) return destinationFormats["discord.webhook"];
    const first = Object.values(destinationFormats)[0];
    if (first) return first;
    return {
      display_name: "Generic Destination",
      markup: "commonmark",
      preview_style: "embed",
      max_title_chars: 256,
      max_body_chars: 4096,
      max_total_chars: 6000,
      recommended_body_chars: 1800,
      segment_chars: null,
      max_fields: 25,
      max_field_name_chars: 256,
      max_field_value_chars: 1024,
      max_footer_chars: 2048,
      supports_color: true,
      supports_inline_fields: true,
      supports_links: true,
      supports_media: true,
      max_media_items: 1,
      supports_update: true,
      supports_tags: true,
      notes: "",
      source: "default",
    };
  }, [draft.target_destination, activeConfiguredDest, destinationFormats, destinationInstanceFormats]);

  // Keep test-send dropdown aligned when user switches to a configured destination
  useEffect(() => {
    if (activeConfiguredDest) {
      setTestDestId(activeConfiguredDest.destination_id);
    }
  }, [activeConfiguredDest]);

  const probeActiveDestination = async () => {
    if (!activeConfiguredDest) {
      notify("Select a configured destination instance to query its live server limits.", true);
      return;
    }
    setProbingFormat(true);
    try {
      const res = await api(
        `/api/v1/destinations/${encodeURIComponent(activeConfiguredDest.destination_id)}/probe-format`,
        { method: "POST" },
      );
      if (res.format) {
        setDestinationInstanceFormats((prev) => ({
          ...prev,
          [activeConfiguredDest.destination_id]: res.format,
        }));
      }
      if (res.queried) {
        notify(`Queried live format requirements from '${activeConfiguredDest.destination_id}'`);
      } else {
        notify(res.note || "Using plugin manifest format specification");
      }
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setProbingFormat(false);
    }
  };

  const safeTruncateTemplate = (text: string, maxLen: number): string => {
    if (maxLen <= 0) return "";
    if (text.length <= maxLen) return text;
    let cut = Math.max(0, maxLen - 1);
    // Avoid slicing inside a {{ ... }} merge token
    const openIdx = text.lastIndexOf("{{", cut);
    if (openIdx !== -1) {
      const closeIdx = text.indexOf("}}", openIdx);
      if (closeIdx === -1 || closeIdx + 2 > cut) {
        cut = openIdx;
      }
    }
    return text.slice(0, cut).trimEnd() + "…";
  };

  const flattenFieldsIntoBody = () => {
    if (draft.fields.length === 0) return;
    const isPlain = activeFormat.markup === "plain" || activeFormat.markup === "json";
    const lines = draft.fields
      .map((f) => {
        const n = f.name.replace(/\u200b/g, "").trim();
        const v = f.value.replace(/\u200b/g, "").trim();
        if (!n && !v) return "";
        if (!n) return v;
        return isPlain ? `${n}: ${v}` : `**${n}:** ${v}`;
      })
      .filter(Boolean);
    const mergedBody = [draft.body.trim(), ...lines].filter(Boolean).join("\n");
    setDraft((d) => ({ ...d, body: mergedBody, fields: [] }));
    notify(`Flattened ${draft.fields.length} field(s) into Body for ${activeFormat.display_name}`);
  };

  const trimToFitDestination = () => {
    const next = { ...draft, fields: [...draft.fields] };
    const isPlain = activeFormat.markup === "plain" || activeFormat.markup === "json";
    if (activeFormat.max_title_chars && activeFormat.max_title_chars > 0 && next.title.length > activeFormat.max_title_chars) {
      next.title = safeTruncateTemplate(next.title, activeFormat.max_title_chars);
    }
    if (activeFormat.max_fields === 0 && next.fields.length > 0) {
      const extra = next.fields
        .map((f) => {
          const n = f.name.replace(/\u200b/g, "").trim();
          const v = f.value.replace(/\u200b/g, "").trim();
          if (!n && !v) return "";
          if (!n) return v;
          return isPlain ? `${n}: ${v}` : `**${n}:** ${v}`;
        })
        .filter(Boolean)
        .join("\n");
      next.body = [next.body.trim(), extra].filter(Boolean).join("\n");
      next.fields = [];
    } else if (activeFormat.max_fields > 0 && next.fields.length > activeFormat.max_fields) {
      next.fields = next.fields.slice(0, activeFormat.max_fields);
    }
    if (activeFormat.max_footer_chars === 0 && next.footer.trim()) {
      next.footer = "";
    } else if (activeFormat.max_footer_chars && next.footer.length > activeFormat.max_footer_chars) {
      next.footer = safeTruncateTemplate(next.footer, activeFormat.max_footer_chars);
    }
    let bodyLimit = activeFormat.max_body_chars || activeFormat.max_total_chars || 0;
    if (activeFormat.max_total_chars && activeFormat.max_total_chars > 0) {
      const nonBodyLen =
        next.title.length +
        next.footer.length +
        next.fields.reduce((acc, f) => acc + f.name.length + f.value.length, 0);
      const remainingForBody = Math.max(0, activeFormat.max_total_chars - nonBodyLen);
      bodyLimit = bodyLimit > 0 ? Math.min(bodyLimit, remainingForBody) : remainingForBody;
    }
    if (bodyLimit > 0 && next.body.length > bodyLimit) {
      next.body = safeTruncateTemplate(next.body, bodyLimit);
    }
    setDraft(next);
    notify(`Resized template to fit ${activeFormat.display_name} limits`);
  };

  const resolveMergePill = useCallback(
    (expr: string) => {
      const m = expr.match(/^\{\{\s*(.+?)\s*\}\}$/);
      const inner = (m ? m[1] : expr).trim();
      const head = inner.split("|")[0].trim();
      const fnMatch = head.match(/^(sum|count|avg|min|max|join|first|last)\((.+)\)$/);
      const path = (fnMatch ? fnMatch[2].split(",")[0] : head).trim();
      const parts = path.replace(/\[\]/g, "").split(".").filter(Boolean);
      const rawLast = parts[parts.length - 1] || head;
      const pretty = rawLast
        .replace(/_/g, " ")
        .replace(/([a-z])([A-Z])/g, "$1 $2")
        .replace(/\b\w/g, (c) => c.toUpperCase());
      const label = fnMatch ? `${fnMatch[1]}(${pretty})` : pretty;
      const chipPreview = previewChipValue(currentSampleEvent, { label, expr, path });
      const resolved = currentSampleEvent ? resolvePath(currentSampleEvent, path) : undefined;
      const hasDefault = inner.split("|").slice(1).some((f) => f.trim().startsWith("default:"));
      const missing = Boolean(
        currentSampleEvent &&
          resolved === undefined &&
          !hasDefault &&
          !BUILTIN_TEMPLATE_VARS.has(path.split(".")[0]),
      );
      return { label, preview: chipPreview, missing };
    },
    [currentSampleEvent],
  );

  const stageCurrentSource = () => {
    if (!baseSampleEvent) return notify("Select an event to stage first", true);
    const fallback = String(
      baseSampleEvent.target_id ||
        baseSampleEvent.data?.name ||
        baseSampleEvent.data?.title ||
        baseSampleEvent.source_id ||
        `src_${Object.keys(stagedSources).length + 1}`,
    )
      .toLowerCase()
      .replace(/[^a-z0-9_]+/g, "_")
      .replace(/^_|_$/g, "")
      .slice(0, 24);
    const alias = (stageAlias.trim() || fallback || "source").replace(/[^a-zA-Z0-9_]+/g, "_");
    setStagedSources((prev) => ({ ...prev, [alias]: baseSampleEvent }));
    setStageAlias("");
    notify(`Staged as sources.${alias} — switch primary event or inspect Fields & Data`);
  };

  const sendPreviewToDestination = async () => {
    if (!testDestId) return notify("Add a destination in Configuration → Targets first", true);
    if (!preview?.message) return notify("No rendered preview to send", true);
    setSendingTest(true);
    try {
      const res = await api(`/api/v1/destinations/${encodeURIComponent(testDestId)}/test`, {
        method: "POST",
        body: JSON.stringify({ message: preview.message }),
      });
      if (res.success) notify(`Sent preview to destination '${testDestId}'!`);
      else notify(`Destination error: ${res.error || "failed"}`, true);
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setSendingTest(false);
    }
  };

  const enrichAbortRef = useRef<AbortController | null>(null);
  const enrichSeqRef = useRef(0);

  const customKeyToken = selectedSampleKey === "custom" ? customJson : "";
  useEffect(() => {
    // Abort in-flight enrichment and clear previous live context on sample, custom JSON, or campaign change
    if (enrichAbortRef.current) {
      enrichAbortRef.current.abort();
      enrichAbortRef.current = null;
    }
    enrichSeqRef.current += 1;
    setEnrichedContext({});
    setEnrichStatus({});
    setEnriching(false);
  }, [selectedSampleKey, customKeyToken, draft.campaign_id, activeCampaignId]);

  useEffect(() => {
    return () => {
      if (enrichAbortRef.current) {
        enrichAbortRef.current.abort();
        enrichAbortRef.current = null;
      }
      enrichSeqRef.current += 1;
    };
  }, []);

  const toggleEnricher = (id: string) => {
    setSelectedEnrichers((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const runLiveEnrich = async () => {
    if (!baseSampleEvent) return notify("Select a primary event first", true);
    if (selectedEnrichers.length === 0) return notify("Check at least one enricher to combine", true);
    if (enrichAbortRef.current) {
      enrichAbortRef.current.abort();
    }
    const controller = new AbortController();
    enrichAbortRef.current = controller;
    const seq = ++enrichSeqRef.current;
    setEnriching(true);
    try {
      const enrichPayload: Record<string, any> = {
        event: baseSampleEvent,
        enrichers: selectedEnrichers,
      };
      const effectiveCid = (draft.campaign_id || activeCampaignId || "").trim();
      if (effectiveCid) {
        enrichPayload.campaign_id = effectiveCid;
      }
      const res = await api("/api/v1/events/enrich", {
        method: "POST",
        body: JSON.stringify(enrichPayload),
        signal: controller.signal,
      });
      if (seq !== enrichSeqRef.current) return;
      const nextCtx = { ...(res.event?.context || {}) };
      const status: Record<string, { mode: "live" | "sample" | "error"; note?: string }> = {};
      const errs: string[] = [];
      for (const id of selectedEnrichers) {
        const r = res.results?.[id];
        if (r?.ok) {
          status[id] = { mode: "live" };
        } else {
          status[id] = { mode: "error", note: r?.error || "failed" };
          errs.push(`${id}: ${r?.error || "failed"}`);
        }
      }
      setEnrichedContext(nextCtx);
      setEnrichStatus(status);
      if (errs.length > 0) notify(`Enriched with warnings: ${errs.join("; ")}`, true);
      else notify(`Enriched with ${selectedEnrichers.join(", ")} (see context.* in Fields & Data)`);
    } catch (err: any) {
      if (seq !== enrichSeqRef.current || err?.name === "AbortError") return;
      notify(err.message, true);
    } finally {
      if (seq === enrichSeqRef.current) {
        setEnriching(false);
        if (enrichAbortRef.current === controller) {
          enrichAbortRef.current = null;
        }
      }
    }
  };

  const applySampleEnrich = () => {
    if (!baseSampleEvent) return notify("Select a primary event first", true);
    if (selectedEnrichers.length === 0) return notify("Check at least one enricher to combine", true);
    const nextCtx: Record<string, any> = { ...enrichedContext };
    const status: Record<string, { mode: "live" | "sample" | "error"; note?: string }> = { ...enrichStatus };
    for (const id of selectedEnrichers) {
      const match =
        id === "ed_session"
          ? types.find((t) => t.type_id === "ed.session.snapshot" && t.sample?.data)
          : types.find((t) => t.plugin_id === id && t.sample?.data);
      if (match) {
        nextCtx[id] = match.sample.data;
        status[id] = { mode: "sample" };
      } else {
        status[id] = { mode: "error", note: "no sample" };
      }
    }
    setEnrichedContext(nextCtx);
    setEnrichStatus(status);
    notify(`Merged sample context for ${selectedEnrichers.join(", ")} — inspect context.* in Fields & Data`);
  };

  useEffect(() => {
    if (!currentSampleEvent) return;
    let cancelled = false;
    const t = setTimeout(async () => {
      try {
        const res = await api("/api/v1/templates/preview", {
          method: "POST",
          body: JSON.stringify({
            template: draft,
            events: [currentSampleEvent],
            destination: draft.target_destination || "",
          }),
        });
        if (!cancelled) {
          setPreview(res.previews?.[0] || null);
        }
      } catch (err: any) {
        if (!cancelled) {
          notify(err.message, true);
        }
      }
    }, 180);
    return () => {
      cancelled = true;
      clearTimeout(t);
    };
  }, [draft, currentSampleEvent]);

  const trackSelection = (slot: string, el: HTMLInputElement | HTMLTextAreaElement) => {
    setActiveSlot(slot);
    selectionRef.current = {
      slot,
      start: el.selectionStart ?? el.value.length,
      end: el.selectionEnd ?? el.value.length,
    };
  };

  const getSlotValue = (d: ReportTemplate, slot: string): string => {
    if (slot === "title") return d.title;
    if (slot === "body") return d.body;
    if (slot === "footer") return d.footer;
    if (slot === "item_template") return d.item_template;
    if (slot.startsWith("field_name:")) return d.fields[Number(slot.slice(11))]?.name ?? "";
    if (slot.startsWith("field_value:")) return d.fields[Number(slot.slice(12))]?.value ?? "";
    if (slot.startsWith("action_label:")) return (d.actions || [])[Number(slot.slice(13))]?.label ?? "";
    if (slot.startsWith("action_ref:")) return (d.actions || [])[Number(slot.slice(11))]?.ref ?? "";
    return d.body;
  };

  const setSlotValue = (d: ReportTemplate, slot: string, value: string): ReportTemplate => {
    if (slot === "title") return { ...d, title: value };
    if (slot === "body") return { ...d, body: value };
    if (slot === "footer") return { ...d, footer: value };
    if (slot === "item_template") return { ...d, item_template: value };
    if (slot.startsWith("field_name:")) {
      const idx = Number(slot.slice(11));
      const fields = [...d.fields];
      if (fields[idx]) fields[idx] = { ...fields[idx], name: value };
      return { ...d, fields };
    }
    if (slot.startsWith("field_value:")) {
      const idx = Number(slot.slice(12));
      const fields = [...d.fields];
      if (fields[idx]) fields[idx] = { ...fields[idx], value };
      return { ...d, fields };
    }
    if (slot.startsWith("action_label:")) {
      const idx = Number(slot.slice(13));
      const actions = [...(d.actions || [])];
      if (actions[idx]) actions[idx] = { ...actions[idx], label: value };
      return { ...d, actions };
    }
    if (slot.startsWith("action_ref:")) {
      const idx = Number(slot.slice(11));
      const actions = [...(d.actions || [])];
      if (actions[idx]) actions[idx] = { ...actions[idx], ref: value };
      return { ...d, actions };
    }
    return { ...d, body: value };
  };

  const applyEdit = (
    transform: (text: string, start: number, end: number) => { value: string; selStart: number; selEnd: number },
  ) => {
    const slot = selectionRef.current.slot || "body";
    const el = inputRefs.current[slot];
    let nextSelStart = 0;
    let nextSelEnd = 0;

    setDraft((prev) => {
      const cur = getSlotValue(prev, slot);
      const start = el && document.activeElement === el
        ? (el.selectionStart ?? cur.length)
        : Math.min(selectionRef.current.start, cur.length);
      const end = el && document.activeElement === el
        ? (el.selectionEnd ?? start)
        : Math.min(selectionRef.current.end, cur.length);
      const res = transform(cur, start, end);
      nextSelStart = res.selStart;
      nextSelEnd = res.selEnd;
      selectionRef.current = { slot, start: nextSelStart, end: nextSelEnd };
      return setSlotValue(prev, slot, res.value);
    });

    requestAnimationFrame(() => {
      const targetEl = inputRefs.current[slot];
      if (targetEl) {
        targetEl.focus();
        targetEl.setSelectionRange(nextSelStart, nextSelEnd);
      }
    });
  };

  const insertAtCursor = (snippet: string) => {
    const slot = selectionRef.current.slot || activeSlot || "body";
    if (!isMultilineSlot(slot) && snippet.includes("\n")) {
      notify(`${slotLabel(slot)} is single-line. Focus Body or a Field Value for newlines.`);
      return;
    }
    if (editorRefs.current[slot]) {
      editorRefs.current[slot]!.insertSnippet(snippet);
      return;
    }
    applyEdit((text, start, end) => ({
      value: text.slice(0, start) + snippet + text.slice(end),
      selStart: start + snippet.length,
      selEnd: start + snippet.length,
    }));
  };

  const applyToolbarFormat = (action: EditorFormatAction) => {
    const slot = selectionRef.current.slot || activeSlot || "body";
    if (editorRefs.current[slot]) {
      editorRefs.current[slot]!.applyFormat(action);
      return;
    }
    if (action === "bold") wrapSelection("**", "**", "bold");
    else if (action === "italic") wrapSelection("*", "*", "italic");
    else if (action === "underline") wrapSelection("__", "__", "underline");
    else if (action === "strike") wrapSelection("~~", "~~", "strike");
    else if (action === "code") wrapSelection("`", "`", "code");
    else if (action === "codeblock") wrapSelection("\n```\n", "\n```\n", "code");
    else if (action === "spoiler") wrapSelection("||", "||", "spoiler");
    else if (action === "h1") prefixLines("# ");
    else if (action === "h2") prefixLines("## ");
    else if (action === "h3") prefixLines("### ");
    else if (action === "subtext") prefixLines("-# ");
    else if (action === "ul") prefixLines("- ");
    else if (action === "ol") prefixLines("1. ", true);
    else if (action === "quote") prefixLines("> ");
    else if (action === "hr") insertAtCursor("\n---\n");
    else if (action === "newline") insertAtCursor("\n");
    else if (action === "gap") insertAtCursor("\n\n");
    else if (action === "link") wrapSelection("[", "](https://)", "label");
  };

  const wrapSelection = (before: string, after: string, placeholder: string) => {
    applyEdit((text, start, end) => {
      const selected = text.slice(start, end);
      if (selected) {
        // Toggle off if already wrapped identically
        if (
          start >= before.length &&
          text.slice(start - before.length, start) === before &&
          text.slice(end, end + after.length) === after
        ) {
          return {
            value: text.slice(0, start - before.length) + selected + text.slice(end + after.length),
            selStart: start - before.length,
            selEnd: end - before.length,
          };
        }
        return {
          value: text.slice(0, start) + before + selected + after + text.slice(end),
          selStart: start + before.length,
          selEnd: end + before.length,
        };
      }
      return {
        value: text.slice(0, start) + before + placeholder + after + text.slice(end),
        selStart: start + before.length,
        selEnd: start + before.length + placeholder.length,
      };
    });
  };

  const prefixLines = (prefix: string, numbered = false) => {
    const slot = selectionRef.current.slot || "body";
    if (!isMultilineSlot(slot)) {
      notify(`${slotLabel(slot)} is single-line. Focus Body or a Field Value for block formatting.`);
      return;
    }
    applyEdit((text, start, end) => {
      const lineStart = text.lastIndexOf("\n", Math.max(0, start - 1)) + 1;
      const lineEndIdx = text.indexOf("\n", end);
      const lineEnd = lineEndIdx === -1 ? text.length : lineEndIdx;
      const block = text.slice(lineStart, lineEnd);
      const lines = block.split("\n");
      const allPrefixed = numbered
        ? lines.every((l) => /^\d+\.\s/.test(l))
        : lines.every((l) => l.startsWith(prefix));
      const updated = lines
        .map((l, i) => {
          if (allPrefixed) return numbered ? l.replace(/^\d+\.\s/, "") : l.slice(prefix.length);
          return numbered ? `${i + 1}. ${l}` : `${prefix}${l}`;
        })
        .join("\n");
      return {
        value: text.slice(0, lineStart) + updated + text.slice(lineEnd),
        selStart: lineStart,
        selEnd: lineStart + updated.length,
      };
    });
  };

  const handleShortcut = (e: React.KeyboardEvent) => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    const key = e.key.toLowerCase();
    if (key === "b") {
      e.preventDefault();
      wrapSelection("**", "**", "bold");
    } else if (key === "i") {
      e.preventDefault();
      wrapSelection("*", "*", "italic");
    } else if (key === "u") {
      e.preventDefault();
      wrapSelection("__", "__", "underline");
    } else if (key === "e") {
      e.preventDefault();
      wrapSelection("`", "`", "code");
    }
  };

  const togglePin = (entry: PinnedFieldInput) => {
    setPinnedChips((prev) => {
      if (prev.some((c) => c.expr === entry.expr)) {
        notify(`Removed '${entry.label}' from Insert palette`);
        return prev.filter((c) => c.expr !== entry.expr);
      }
      notify(`Pinned '${entry.label}' to Insert palette`);
      return [...prev, { label: entry.label, expr: entry.expr, path: entry.path }];
    });
  };

  const openFieldBrowser = () => {
    setPreviewTab("input");
    rightPaneRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  const addField = () =>
    setDraft((d) => ({ ...d, fields: [...d.fields, { name: "Field", value: "", inline: false }] }));

  const addSpacerField = () =>
    setDraft((d) => ({ ...d, fields: [...d.fields, { name: "\u200b", value: "\u200b", inline: false }] }));

  const duplicateField = (idx: number) =>
    setDraft((d) => {
      const fields = [...d.fields];
      fields.splice(idx + 1, 0, { ...fields[idx] });
      return { ...d, fields };
    });

  const moveField = (idx: number, dir: -1 | 1) =>
    setDraft((d) => {
      const next = idx + dir;
      if (next < 0 || next >= d.fields.length) return d;
      const fields = [...d.fields];
      [fields[idx], fields[next]] = [fields[next], fields[idx]];
      return { ...d, fields };
    });

  const removeField = (idx: number) => {
    setDraft((d) => ({ ...d, fields: d.fields.filter((_, i) => i !== idx) }));
    const curSlot = selectionRef.current.slot || activeSlot;
    if (curSlot.startsWith("field_name:") || curSlot.startsWith("field_value:")) {
      const slotIdx = Number(curSlot.split(":")[1]);
      if (Number.isFinite(slotIdx) && slotIdx >= idx) {
        setActiveSlot("body");
        selectionRef.current = { slot: "body", start: 0, end: 0 };
      }
    }
    delete editorRefs.current[`field_value:${idx}`];
    delete inputRefs.current[`field_name:${idx}`];
  };

  const addAction = () =>
    setDraft((d) => {
      const current = d.actions || [];
      if (current.length >= 25) return d;
      const nextAction: MessageAction = {
        label: "Run Route",
        action: "trigger_route",
        ref: routesList[0] || "",
        style: "primary",
      };
      return { ...d, actions: [...current, nextAction] };
    });

  const updateAction = (idx: number, patch: Partial<MessageAction>) =>
    setDraft((d) => {
      const actions = [...(d.actions || [])];
      if (!actions[idx]) return d;
      const merged: MessageAction = { ...actions[idx], ...patch };
      if (patch.action === "link") {
        merged.style = "link";
      } else if (patch.action && merged.style === "link") {
        merged.style = "primary";
      }
      actions[idx] = merged;
      return { ...d, actions };
    });

  const moveAction = (idx: number, dir: -1 | 1) =>
    setDraft((d) => {
      const actions = [...(d.actions || [])];
      const next = idx + dir;
      if (next < 0 || next >= actions.length) return d;
      [actions[idx], actions[next]] = [actions[next], actions[idx]];
      return { ...d, actions };
    });

  const removeAction = (idx: number) => {
    setDraft((d) => ({ ...d, actions: (d.actions || []).filter((_, i) => i !== idx) }));
    const curSlot = selectionRef.current.slot || activeSlot;
    if (curSlot.startsWith("action_label:") || curSlot.startsWith("action_ref:")) {
      const slotIdx = Number(curSlot.split(":")[1]);
      if (Number.isFinite(slotIdx) && slotIdx >= idx) {
        setActiveSlot("body");
        selectionRef.current = { slot: "body", start: 0, end: 0 };
      }
    }
    delete inputRefs.current[`action_label:${idx}`];
    delete inputRefs.current[`action_ref:${idx}`];
  };

  useEffect(() => {
    if (draft.batch_mode !== "summary_list" && (activeSlot === "item_template" || selectionRef.current.slot === "item_template")) {
      setActiveSlot("body");
      selectionRef.current = { slot: "body", start: 0, end: 0 };
    }
  }, [draft.batch_mode, activeSlot]);

  const save = async () => {
    const id = draft.template_id.trim().replace(/\s+/g, "_");
    if (!id) {
      setShowSettings(true);
      return notify("Template ID is required (open Settings)", true);
    }
    try {
      await api(`/api/v1/templates/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ ...draft, template_id: id }),
      });
      notify(`Saved template '${id}'`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const remove = async (id: string) => {
    try {
      await api(`/api/v1/templates/${encodeURIComponent(id)}`, { method: "DELETE" });
      notify(`Deleted template '${id}'`);
      setDraft({ ...EMPTY_TEMPLATE, template_id: "new_report" });
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const embedColor =
    draft.color !== null ? `#${draft.color.toString(16).padStart(6, "0")}` : SEV_COLOR[draft.severity] || "#58a6ff";

  const totalChars =
    draft.title.length +
    draft.body.length +
    draft.footer.length +
    draft.fields.reduce((acc, f) => acc + f.name.length + f.value.length, 0);

  const keepFocus = (e: React.MouseEvent) => e.preventDefault();

  const bindSlot = (slot: string) => ({
    ref: (el: HTMLInputElement | HTMLTextAreaElement | null) => {
      inputRefs.current[slot] = el;
    },
    onFocus: (e: React.FocusEvent<HTMLInputElement | HTMLTextAreaElement>) => trackSelection(slot, e.currentTarget),
    onClick: (e: React.MouseEvent<HTMLInputElement | HTMLTextAreaElement>) => trackSelection(slot, e.currentTarget),
    onKeyUp: (e: React.KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>) => trackSelection(slot, e.currentTarget),
    onSelect: (e: React.SyntheticEvent<HTMLInputElement | HTMLTextAreaElement>) => trackSelection(slot, e.currentTarget),
    onKeyDown: handleShortcut,
  });

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Report & Post Builder</h1>
          <p>Compose your card directly, inspect live event fields, and pin them for one-click inline insertion.</p>
        </div>
        <div className="row">
          <select
            style={{ width: 200 }}
            value={templates[draft.template_id] ? draft.template_id : ""}
            onChange={(e) => {
              const id = e.target.value;
              if (id && templates[id]) {
                const loaded = { ...EMPTY_TEMPLATE, ...templates[id], template_id: id };
                setDraft(loaded);
                if (loaded.target_type) syncSampleToTrigger(loaded.target_type);
              }
            }}
          >
            <option value="">-- Load saved template --</option>
            {Object.keys(templates)
              .filter((id) => {
                if (!activeCampaignId) return true;
                const camp = campaigns.find((c) => c.campaign_id === activeCampaignId);
                return templates[id].campaign_id === activeCampaignId || Boolean(camp?.templates?.includes(id));
              })
              .map((id) => (
                <option key={id} value={id}>{templates[id].name || id}</option>
              ))}
          </select>
          <button
            disabled={!hasPerm(user, "card.create", activeCampaignId || null)}
            onClick={() =>
              setDraft({
                ...EMPTY_TEMPLATE,
                template_id: `report_${Date.now().toString().slice(-4)}`,
                campaign_id: activeCampaignId || null,
              })
            }
          >
            <Plus size={14} /> New
          </button>
          <button
            className="primary"
            onClick={save}
            disabled={
              !hasPerm(
                user,
                templates[draft.template_id] ? "card.edit" : "card.create",
                draft.campaign_id || activeCampaignId || null,
              )
            }
          >
            <Save size={14} /> Save Template
          </button>
          {templates[draft.template_id] && (
            <button
              className="danger"
              title="Delete template"
              disabled={!hasPerm(user, "card.delete", draft.campaign_id || activeCampaignId || null)}
              onClick={() => remove(draft.template_id)}
            >
              <Trash2 size={14} />
            </button>
          )}
        </div>
      </div>

      <div className="split">
        <div>
          {/* 1. CARD EDITOR FIRST */}
          <div className="card-editor" style={{ borderLeftColor: embedColor }}>
            <div className="card-editor-chrome">
              <input
                type="text"
                className="card-editor-name"
                value={draft.name}
                onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                placeholder={draft.template_id || "Untitled Card Template"}
                title="Display name"
              />
              <div className="row" style={{ gap: "0.4rem" }}>
                <input
                  type="color"
                  className="color-swatch"
                  title={activeFormat.supports_color ? "Card accent color" : `Accent color is not supported by ${activeFormat.display_name}`}
                  style={activeFormat.supports_color ? undefined : { opacity: 0.45 }}
                  disabled={!activeFormat.supports_color}
                  value={embedColor}
                  onChange={(e) => setDraft({ ...draft, color: parseInt(e.target.value.slice(1), 16) })}
                />
                {draft.color !== null && (
                  <button type="button" className="sm" title="Reset color to severity" onClick={() => setDraft({ ...draft, color: null })}>
                    <RotateCcw size={11} />
                  </button>
                )}
                <select
                  style={{ width: 96, padding: "0.24rem 0.4rem", fontSize: "0.76rem" }}
                  value={draft.severity}
                  title="Severity"
                  onChange={(e) => setDraft({ ...draft, severity: e.target.value as any })}
                >
                  <option value="info">Info</option>
                  <option value="success">Success</option>
                  <option value="warning">Warning</option>
                  <option value="error">Error</option>
                </select>
                <select
                  style={{ width: 120, padding: "0.24rem 0.4rem", fontSize: "0.74rem" }}
                  value=""
                  title="Load a starter card preset"
                  onChange={(e) => {
                    const allPresets = [...pluginPresets, ...STARTER_PRESETS];
                    const idx = Number(e.target.value);
                    const preset = allPresets[idx];
                    if (preset) {
                      setDraft((d) => ({
                        ...EMPTY_TEMPLATE,
                        ...preset.template,
                        template_id: d.template_id || `preset_${Date.now().toString().slice(-4)}`,
                        campaign_id: d.campaign_id ?? (activeCampaignId || null),
                      }));
                      notify(`Loaded preset '${preset.label}'`);
                    }
                  }}
                >
                  <option value="">Presets...</option>
                  {[...pluginPresets, ...STARTER_PRESETS].map((p, i) => (
                    <option key={`${p.label}-${i}`} value={i}>{p.label}</option>
                  ))}
                </select>
                <span className="tag" title="Currently focused card field for inline inserts">
                  Cursor: {slotLabel(activeSlot)}
                </span>
                <button
                  type="button"
                  className={`sm ${showSettings ? "primary" : ""}`}
                  onClick={() => setShowSettings((s) => !s)}
                >
                  <Settings size={12} /> Settings
                </button>
              </div>
            </div>

            <MailMergeFlowBar
              draft={draft}
              groupedTriggerTypes={groupedTriggerTypes}
              extraLiveEventTypes={extraLiveEventTypes}
              destinationsList={destinationsList}
              destinationFormats={destinationFormats}
              activeConfiguredDest={activeConfiguredDest}
              activeTypeDescriptor={activeTypeDescriptor}
              currentSampleEvent={currentSampleEvent}
              activeFormat={activeFormat}
              preview={preview}
              totalChars={totalChars}
              probingFormat={probingFormat}
              onSelectTriggerType={selectTriggerType}
              onSelectTargetDestination={(dest) =>
                setDraft((d) => ({ ...d, target_destination: dest }))
              }
              onProbeDestination={probeActiveDestination}
              onBindFromSample={(eventType) =>
                setDraft((d) => ({ ...d, target_type: eventType }))
              }
              onTrimToFit={trimToFitDestination}
            />

            <FormattingToolbar
              activeEditor={activeEditor}
              editorRegistry={editorRegistry}
              activeBuilder={activeBuilder}
              onKeepFocus={keepFocus}
              onSelectEditor={selectEditorPlugin}
              onFormat={applyToolbarFormat}
              onInsertTimestamp={() => insertAtCursor("{{timestamp | relative}}")}
              onToggleBuilder={(kind) =>
                setActiveBuilder((b) => (b === kind ? null : kind))
              }
            />

            {activeBuilder === "loop" && (
              <LoopTableBuilder data={currentSampleEvent} onInsert={insertAtCursor} onClose={() => setActiveBuilder(null)} />
            )}
            {activeBuilder === "agg" && (
              <AggregateBuilder data={currentSampleEvent} onInsert={insertAtCursor} onClose={() => setActiveBuilder(null)} />
            )}
            {activeBuilder === "if" && (
              <IfElseBuilder data={currentSampleEvent} onInsert={insertAtCursor} onClose={() => setActiveBuilder(null)} />
            )}

            {/* Card Title */}
            <div style={{ marginBottom: "0.7rem" }}>
              <div className="card-editor-meta">
                <span>
                  {activeFormat.preview_style === "email"
                    ? "Email Subject *"
                    : activeFormat.max_title_chars === 0
                      ? "Headline (prepended to body) *"
                      : "Title *"}{" "}
                  {draft.url && <span className="tag" style={{ marginLeft: 4 }}>linked</span>}
                </span>
                <span
                  style={{
                    color:
                      activeFormat.max_title_chars && activeFormat.max_title_chars > 0 && draft.title.length > activeFormat.max_title_chars
                        ? "var(--err)"
                        : undefined,
                  }}
                >
                  {draft.title.length}
                  {activeFormat.max_title_chars && activeFormat.max_title_chars > 0 ? `/${activeFormat.max_title_chars}` : " chars"}
                </span>
              </div>
              <PluggableEditor
                ref={(el) => { editorRefs.current["title"] = el; }}
                descriptor={activeEditor}
                singleLine
                value={draft.title}
                onChange={(v) => setDraft((prev) => ({ ...prev, title: v }))}
                onFocus={() => {
                  setActiveSlot("title");
                  selectionRef.current.slot = "title";
                }}
                placeholder="Card headline or subject..."
                style={{ fontWeight: 600 }}
                resolvePreview={resolveMergePill}
                formatSpec={activeFormat}
              />
            </div>

            {/* Card Body */}
            <div style={{ marginBottom: "0.75rem" }}>
              <div className="card-editor-meta">
                <span>
                  Description / Body
                  {activeFormat.markup === "plain" && (
                    <span className="tag" style={{ marginLeft: 6, color: "var(--warn)" }}>plain text on delivery</span>
                  )}
                </span>
                <span
                  style={{
                    color:
                      activeFormat.max_body_chars && draft.body.length > activeFormat.max_body_chars
                        ? "var(--err)"
                        : activeFormat.recommended_body_chars && draft.body.length > activeFormat.recommended_body_chars
                          ? "var(--warn)"
                          : undefined,
                  }}
                >
                  {draft.body.length}
                  {activeFormat.max_body_chars ? `/${activeFormat.max_body_chars}` : " chars"}
                </span>
              </div>
              <PluggableEditor
                ref={(el) => { editorRefs.current["body"] = el; }}
                descriptor={activeEditor}
                value={draft.body}
                minHeight={135}
                onChange={(v) => setDraft((prev) => ({ ...prev, body: v }))}
                onFocus={() => {
                  setActiveSlot("body");
                  selectionRef.current.slot = "body";
                }}
                placeholder="Compose your post. Use toolbar buttons or click any Insert Field chip below to drop live mail-merge pills..."
                resolvePreview={resolveMergePill}
                formatSpec={activeFormat}
              />
            </div>

            {/* Card Fields */}
            <div className="row-between" style={{ marginBottom: "0.45rem" }}>
              <h3 style={{ margin: 0, fontSize: "0.86rem", color: "var(--muted)", textTransform: "uppercase", letterSpacing: "0.04em" }}>
                Card Fields ({draft.fields.length}/{activeFormat.max_fields})
                {activeFormat.max_fields === 0 && (
                  <span className="tag" style={{ marginLeft: 6, textTransform: "none", fontWeight: 400 }}>
                    flattened into body on {activeFormat.display_name}
                  </span>
                )}
              </h3>
              <div className="row" style={{ gap: "0.35rem" }}>
                {activeFormat.max_fields === 0 && draft.fields.length > 0 && (
                  <button type="button" className="sm" title="Merge all fields directly into the message body" onClick={flattenFieldsIntoBody}>
                    <Wand2 size={11} /> Flatten to Body
                  </button>
                )}
                <button
                  type="button"
                  className="sm"
                  title="Add invisible blank spacer row"
                  onClick={addSpacerField}
                  disabled={activeFormat.max_fields === 0 || draft.fields.length >= activeFormat.max_fields}
                >
                  + Spacer
                </button>
                <button
                  type="button"
                  className="sm"
                  onClick={addField}
                  disabled={activeFormat.max_fields === 0 || draft.fields.length >= activeFormat.max_fields}
                >
                  <Plus size={12} /> Add Field
                </button>
              </div>
            </div>
            {draft.fields.map((f, idx) => (
              <div className="field-row" key={idx}>
                <div className="row-between" style={{ marginBottom: "0.35rem", gap: "0.35rem" }}>
                  <input
                    type="text"
                    {...bindSlot(`field_name:${idx}`)}
                    style={{ flex: 1, fontWeight: 600 }}
                    placeholder="Field heading"
                    value={f.name}
                    onChange={(e) => {
                      const val = e.target.value;
                      setDraft((prev) => {
                        const fields = [...prev.fields];
                        if (fields[idx]) fields[idx] = { ...fields[idx], name: val };
                        return { ...prev, fields };
                      });
                    }}
                  />
                  <label
                    className="check"
                    style={{ margin: 0, fontSize: "0.78rem", opacity: activeFormat.supports_inline_fields ? 1 : 0.45 }}
                    title={activeFormat.supports_inline_fields ? "Display side-by-side" : `Inline columns are stacked on ${activeFormat.display_name}`}
                  >
                    <input
                      type="checkbox"
                      checked={f.inline}
                      disabled={!activeFormat.supports_inline_fields}
                      onChange={(e) => {
                        const checked = e.target.checked;
                        setDraft((prev) => {
                          const fields = [...prev.fields];
                          if (fields[idx]) fields[idx] = { ...fields[idx], inline: checked };
                          return { ...prev, fields };
                        });
                      }}
                    />
                    Inline
                  </label>
                  <button type="button" className="sm" title="Move up" onClick={() => moveField(idx, -1)} disabled={idx === 0}><ArrowUp size={12} /></button>
                  <button type="button" className="sm" title="Move down" onClick={() => moveField(idx, 1)} disabled={idx === draft.fields.length - 1}><ArrowDown size={12} /></button>
                  <button
                    type="button"
                    className="sm"
                    title="Duplicate field"
                    onClick={() => duplicateField(idx)}
                    disabled={activeFormat.max_fields === 0 || draft.fields.length >= activeFormat.max_fields}
                  >
                    <Copy size={11} />
                  </button>
                  <button type="button" className="sm danger" title="Remove field" onClick={() => removeField(idx)}><Trash2 size={12} /></button>
                </div>
                <PluggableEditor
                  ref={(el) => { editorRefs.current[`field_value:${idx}`] = el; }}
                  descriptor={activeEditor}
                  value={f.value}
                  minHeight={62}
                  onChange={(v) => {
                    setDraft((prev) => {
                      const fields = [...prev.fields];
                      if (fields[idx]) fields[idx] = { ...fields[idx], value: v };
                      return { ...prev, fields };
                    });
                  }}
                  onFocus={() => {
                    setActiveSlot(`field_value:${idx}`);
                    selectionRef.current.slot = `field_value:${idx}`;
                  }}
                  placeholder="Field value (supports CommonMark and inline {{fields}})"
                  resolvePreview={resolveMergePill}
                  formatSpec={activeFormat}
                />
                <div
                  className="muted"
                  style={{
                    fontSize: "0.7rem",
                    textAlign: "right",
                    marginTop: 2,
                    color:
                      activeFormat.max_field_value_chars && f.value.length > activeFormat.max_field_value_chars
                        ? "var(--err)"
                        : undefined,
                  }}
                >
                  {f.value.length}
                  {activeFormat.max_field_value_chars ? `/${activeFormat.max_field_value_chars}` : " chars"}
                </div>
              </div>
            ))}

            {/* Summary Item Template (when batch_mode === summary_list) */}
            {draft.batch_mode === "summary_list" && (
              <div style={{ marginTop: "0.65rem" }}>
                <div className="card-editor-meta">
                  <span>Summary Item Template (rendered per event in batch as <code>{"{{items_rendered}}"}</code>)</span>
                </div>
                <textarea
                  {...bindSlot("item_template")}
                  rows={2}
                  style={{ minHeight: 48 }}
                  value={draft.item_template}
                  onChange={(e) => setDraft({ ...draft, item_template: e.target.value })}
                />
              </div>
            )}

            {/* Card Footer */}
            <div style={{ marginTop: "0.65rem" }}>
              <div className="card-editor-meta">
                <span>Footer</span>
                <span
                  style={{
                    color:
                      activeFormat.max_footer_chars && draft.footer.length > activeFormat.max_footer_chars
                        ? "var(--err)"
                        : undefined,
                  }}
                >
                  {draft.footer.length}
                  {activeFormat.max_footer_chars ? `/${activeFormat.max_footer_chars}` : " chars"}
                </span>
              </div>
              <PluggableEditor
                ref={(el) => { editorRefs.current["footer"] = el; }}
                descriptor={activeEditor}
                singleLine
                value={draft.footer}
                onChange={(v) => setDraft((prev) => ({ ...prev, footer: v }))}
                onFocus={() => {
                  setActiveSlot("footer");
                  selectionRef.current.slot = "footer";
                }}
                placeholder="Footer text..."
                style={{ fontSize: "0.8rem" }}
                resolvePreview={resolveMergePill}
                formatSpec={activeFormat}
              />
            </div>

            <ActionsEditor
              actions={draft.actions || []}
              routesList={routesList}
              timersList={timersList}
              bindSlot={bindSlot}
              onAdd={addAction}
              onUpdate={updateAction}
              onMove={moveAction}
              onRemove={removeAction}
            />

            {fieldCheck.total > 0 && currentSampleEvent && (
              <div
                style={{
                  marginTop: "0.6rem",
                  padding: "0.42rem 0.6rem",
                  borderRadius: 6,
                  background: "var(--bg-elev)",
                  border: `1px solid ${fieldCheck.missing.length > 0 ? "var(--warn)" : "var(--border)"}`,
                  fontSize: "0.74rem",
                }}
              >
                <div className="row-between" style={{ gap: "0.4rem" }}>
                  <div className="row" style={{ gap: "0.45rem" }}>
                    {fieldCheck.missing.length === 0 ? (
                      <span className="badge b-ok" style={{ fontSize: "0.68rem" }}>
                        <CheckCircle size={11} /> {fieldCheck.verified.length + fieldCheck.optionalWarn.length} field{fieldCheck.total === 1 ? "" : "s"} available
                      </span>
                    ) : (
                      <span className="badge b-warn" style={{ fontSize: "0.68rem" }}>
                        <AlertTriangle size={11} /> {fieldCheck.missing.length} missing on {currentSampleEvent.event_type || "sample"}
                      </span>
                    )}
                    {fieldCheck.optionalWarn.length > 0 && (
                      <span
                        className="muted"
                        title={`Optional fields without default: ${fieldCheck.optionalWarn.join(", ")}. Consider adding | default:... or {{#if}}`}
                      >
                        {fieldCheck.optionalWarn.length} optional
                      </span>
                    )}
                  </div>
                  {fieldCheck.missing.length > 0 && (
                    <button type="button" className="sm" onClick={openFieldBrowser}>
                      <Database size={11} /> Inspect Fields
                    </button>
                  )}
                </div>
                {fieldCheck.missing.length > 0 && (
                  <div className="row" style={{ gap: 4, marginTop: "0.35rem" }}>
                    {fieldCheck.missing.map((p) => (
                      <code key={p} className="tag" style={{ color: "var(--warn)", fontSize: "0.7rem" }}>
                        {p}
                      </code>
                    ))}
                  </div>
                )}
              </div>
            )}

            <div className="row-between muted" style={{ fontSize: "0.72rem", marginTop: "0.6rem", paddingTop: "0.45rem", borderTop: "1px solid var(--border)" }}>
              <span>
                {activeEditor.label} · Ctrl+B/I/U/E to format · Click any Insert Field chip to{" "}
                {activeEditor.supportsMergePills ? "drop a live pill" : "insert inline"}
              </span>
              <span
                style={{
                  color:
                    activeFormat.max_total_chars && totalChars > activeFormat.max_total_chars
                      ? "var(--err)"
                      : activeFormat.recommended_body_chars && totalChars > activeFormat.recommended_body_chars
                        ? "var(--warn)"
                        : undefined,
                }}
              >
                {totalChars}
                {activeFormat.max_total_chars ? `/${activeFormat.max_total_chars}` : ""} template chars
              </span>
            </div>
          </div>

          <PinnedFieldPalette
            pinnedChips={pinnedChips}
            currentSampleEvent={currentSampleEvent}
            onOpenFieldBrowser={openFieldBrowser}
            onResetChips={() => {
              setPinnedChips(DEFAULT_CHIPS);
              notify("Restored default Insert palette");
            }}
            onInsertExpr={insertAtCursor}
            onRemoveChip={(expr) =>
              setPinnedChips((prev) => prev.filter((c) => c.expr !== expr))
            }
            onKeepFocus={keepFocus}
          />

          {(showSettings || !draft.template_id.trim()) && (
            <TemplateSettingsCard
              draft={draft}
              campaigns={campaigns}
              onChange={setDraft}
              onHide={() => setShowSettings(false)}
            />
          )}
        </div>

        {/* RIGHT PANE: LIVE PREVIEW & FIELD BROWSER */}
        <div ref={rightPaneRef} style={{ position: "sticky", top: "1rem", minWidth: 0 }}>
          <div className="card">
            <h2>
              <span><Eye size={14} style={{ verticalAlign: "middle" }} /> Trigger Event &amp; Preview</span>
              <div className="row" style={{ flex: "1 1 200px", minWidth: 0, flexWrap: "nowrap" }}>
                <select
                  style={{ flex: 1, minWidth: 0, maxWidth: "100%", textOverflow: "ellipsis" }}
                  value={selectedSampleKey}
                  onChange={(e) => {
                    const v = e.target.value;
                    if (v.startsWith("replay:")) {
                      const idx = Number(v.slice(7));
                      const spec = sampleReplays[idx];
                      if (!spec) return;
                      (async () => {
                        try {
                          const res = await api(
                            `/api/v1/plugins/${encodeURIComponent(spec.plugin_id)}/actions/${encodeURIComponent(spec.action)}`,
                            {
                              method: "POST",
                              body: JSON.stringify(spec.default_payload || { limit: 15 }),
                            },
                          );
                          const evs: any[] = res.events || [];
                          if (evs.length === 0) {
                            notify(res.error || "No recent events found to replay", true);
                            return;
                          }
                          const next: Record<string, { event: any; label: string }> = {
                            ...fetchedEvents,
                          };
                          let lastKey = "";
                          evs.forEach((ev, i) => {
                            const stableId =
                              typeof ev.event_id === "string" && ev.event_id.trim()
                                ? ev.event_id.trim()
                                : `idx-${i + 1}`;
                            const key = `${spec.plugin_id}:${stableId}`;
                            const displayName =
                              (typeof ev.data?.name === "string" && ev.data.name.trim()) ||
                              (typeof ev.data?.event === "string" && ev.data.event.trim()) ||
                              ev.event_type ||
                              "event";
                            next[key] = {
                              event: ev,
                              label: `${spec.plugin_id}: ${displayName} (#${i + 1})`,
                            };
                            lastKey = `fetched:${key}`;
                          });
                          setFetchedEvents(next);
                          setSelectedSampleKey(lastKey);
                          notify(`Loaded ${evs.length} recent event(s) from ${spec.plugin_id}`);
                        } catch (err: any) {
                          notify(err.message, true);
                        }
                      })();
                      return;
                    }
                    if (v.startsWith("poll:")) {
                      fetchTargetLive(v.slice(5));
                      return;
                    }
                    if (v === "custom" && !customJson) {
                      setCustomJson(JSON.stringify(baseSampleEvent || { event_type: "custom.test", source_id: "manual", traits: {}, data: {} }, null, 2));
                    }
                    setSelectedSampleKey(v);
                  }}
                >
                  {Object.keys(fetchedEvents).length > 0 && (
                    <optgroup label="Loaded Live / Journal Events">
                      {Object.entries(fetchedEvents).map(([k, entry]) => (
                        <option key={k} value={`fetched:${k}`}>{entry.label}</option>
                      ))}
                    </optgroup>
                  )}
                  {sampleReplays.length > 0 && (
                    <optgroup label="Plugin Event Replay">
                      {sampleReplays.map((sp, idx) => (
                        <option key={`${sp.plugin_id}:${sp.action}`} value={`replay:${idx}`}>
                          {sp.label}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {targets.length > 0 && (
                    <optgroup label="Pull Live From Data Source...">
                      {targets.map((t) => (
                        <option key={t.target_id} value={`poll:${t.target_id}`}>
                          Pull: {t.label || t.target_id}{t.auto ? " (auto)" : ""}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  <optgroup label="Documented Plugin Samples">
                    {types.map((t) => (
                      <option key={t.type_id} value={`type:${t.type_id}`}>{t.type_id}</option>
                    ))}
                  </optgroup>
                  {Object.keys(samples).length > 0 && (
                    <optgroup label="Live Captured Events">
                      {Object.keys(samples).map((k) => (
                        <option key={k} value={`live:${k}`}>{k} ({samples[k].length})</option>
                      ))}
                    </optgroup>
                  )}
                  <option value="custom">Paste Custom JSON...</option>
                </select>
                <button type="button" className="sm" title="Refresh live samples" onClick={load}><RefreshCw size={12} /></button>
              </div>
            </h2>

            {selectedSampleKey === "custom" && (
              <div style={{ marginBottom: "0.75rem" }}>
                <textarea
                  style={{ minHeight: 140, fontFamily: "ui-monospace, Consolas, monospace", fontSize: "0.78rem" }}
                  value={customJson}
                  onChange={(e) => {
                    setCustomJson(e.target.value);
                    try {
                      JSON.parse(e.target.value);
                      setCustomJsonError("");
                    } catch (err: any) {
                      setCustomJsonError(err.message);
                    }
                  }}
                  placeholder='{"event_type": "ed.journal.Docked", "source_id": "test", "traits": {}, "data": {}}'
                />
                {customJsonError && <div className="muted" style={{ color: "var(--err)", fontSize: "0.76rem" }}>{customJsonError}</div>}
              </div>
            )}

            <EnricherStagePanel
              availableEnrichers={availableEnrichers}
              selectedEnrichers={selectedEnrichers}
              enriching={enriching}
              enrichedContext={enrichedContext}
              enrichStatus={enrichStatus}
              stageAlias={stageAlias}
              stagedSources={stagedSources}
              onApplySampleEnrich={applySampleEnrich}
              onRunLiveEnrich={runLiveEnrich}
              onClearEnriched={() => {
                setEnrichedContext({});
                setEnrichStatus({});
              }}
              onToggleEnricher={toggleEnricher}
              onChangeStageAlias={setStageAlias}
              onStageCurrentSource={stageCurrentSource}
              onRemoveStagedSource={(alias) =>
                setStagedSources((prev) => {
                  const next = { ...prev };
                  delete next[alias];
                  return next;
                })
              }
            />

            <div className="tabs">
              <button className={`tab sm ${previewTab === "discord" ? "active" : ""}`} onClick={() => setPreviewTab("discord")}>
                {activeFormat.preview_style === "email" ? (
                  <><Mail size={12} style={{ verticalAlign: "middle", marginRight: 3 }} />Email Preview</>
                ) : activeFormat.preview_style === "sms" ? (
                  <><Smartphone size={12} style={{ verticalAlign: "middle", marginRight: 3 }} />SMS Preview</>
                ) : activeFormat.preview_style === "push" ? (
                  <><Bell size={12} style={{ verticalAlign: "middle", marginRight: 3 }} />Push Preview</>
                ) : activeFormat.preview_style === "json" ? (
                  <><Braces size={12} style={{ verticalAlign: "middle", marginRight: 3 }} />JSON Payload</>
                ) : (
                  <><MessageSquare size={12} style={{ verticalAlign: "middle", marginRight: 3 }} />{activeFormat.display_name || "Card Preview"}</>
                )}
              </button>
              <button className={`tab sm ${previewTab === "input" ? "active" : ""}`} onClick={() => setPreviewTab("input")}>Fields &amp; Data</button>
              <button className={`tab sm ${previewTab === "raw" ? "active" : ""}`} onClick={() => setPreviewTab("raw")}>Structured JSON</button>
              <button className={`tab sm ${previewTab === "plain" ? "active" : ""}`} onClick={() => setPreviewTab("plain")}>Plain Text</button>
            </div>

            {previewTab === "input" ? (
              <RawDataExplorer
                data={currentSampleEvent}
                onInsert={insertAtCursor}
                onTogglePin={togglePin}
                pinnedExprs={pinnedExprSet}
                availabilityFor={availabilityFor}
                maxHeight={520}
              />
            ) : !preview ? (
              <p className="muted">Select a sample event (or paste valid JSON) to preview.</p>
            ) : previewTab === "discord" ? (
              <div>
                <PreviewOutputCard
                  preview={preview}
                  activeFormat={activeFormat}
                  activeDestinationId={activeConfiguredDest?.destination_id}
                  embedColor={embedColor}
                />

                {destinationsList.length > 0 && hasPerm(user, "card.send", draft.campaign_id || activeCampaignId || null) && (
                  <div className="row-between" style={{ marginTop: "0.6rem", paddingTop: "0.5rem", borderTop: "1px solid var(--border)" }}>
                    <span className="muted" style={{ fontSize: "0.74rem" }}>Send rendered preview to target:</span>
                    <div className="row" style={{ gap: 6 }}>
                      <select style={{ width: 175, fontSize: "0.76rem", padding: "0.22rem 0.4rem" }} value={testDestId} onChange={(e) => setTestDestId(e.target.value)}>
                        {destinationsList.map((d) => (
                          <option key={d.destination_id} value={d.destination_id}>
                            {d.destination_id} ({d.plugin})
                          </option>
                        ))}
                      </select>
                      <button type="button" className="sm primary" disabled={sendingTest} onClick={sendPreviewToDestination}>
                        <Send size={11} /> {sendingTest ? "Sending..." : "Send Preview"}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ) : previewTab === "raw" ? (
              <pre className="code-box" style={{ maxHeight: 500 }}>
                {JSON.stringify(activeFormat.preview_style === "embed" ? preview.discord : preview.message, null, 2)}
              </pre>
            ) : (
              <pre className="code-box" style={{ maxHeight: 500, whiteSpace: "pre-wrap" }}>{preview.plain}</pre>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
