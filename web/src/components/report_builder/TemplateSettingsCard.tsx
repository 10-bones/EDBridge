import React from "react";
import type { Campaign, ReportTemplate } from "../../api";

interface Props {
  draft: ReportTemplate;
  campaigns: Campaign[];
  onChange: (next: ReportTemplate) => void;
  onHide: () => void;
}

export const TemplateSettingsCard: React.FC<Props> = ({
  draft,
  campaigns,
  onChange,
  onHide,
}) => (
  <div className="card">
    <h2>
      <span>Template Settings</span>
      <button type="button" className="sm" onClick={onHide}>
        Hide
      </button>
    </h2>
    <div className="row">
      <label className="field" style={{ flex: 1 }}>
        <span>Template ID *</span>
        <input
          type="text"
          value={draft.template_id}
          onChange={(e) => onChange({ ...draft, template_id: e.target.value })}
        />
      </label>
      {campaigns.length > 0 && (
        <label className="field" style={{ flex: 0.9 }}>
          <span>Campaign</span>
          <select
            value={draft.campaign_id || ""}
            onChange={(e) => onChange({ ...draft, campaign_id: e.target.value || null })}
          >
            <option value="">(None / Global)</option>
            {campaigns.map((c) => (
              <option key={c.campaign_id} value={c.campaign_id}>
                {c.name || c.campaign_id}
              </option>
            ))}
          </select>
        </label>
      )}
      <label className="field" style={{ flex: 1.2 }}>
        <span>Title Link URL (optional)</span>
        <input
          type="url"
          value={draft.url}
          onChange={(e) => onChange({ ...draft, url: e.target.value })}
          placeholder="https://example.com/status"
        />
      </label>
    </div>
    <div className="row">
      <label className="field" style={{ flex: 1.4 }}>
        <span>Attachment Image URL (optional — Discord, ntfy, MMS, Social)</span>
        <input
          type="url"
          value={draft.media?.[0]?.url || ""}
          onChange={(e) => {
            const u = e.target.value;
            onChange({
              ...draft,
              media: u ? [{ url: u, alt_text: draft.media?.[0]?.alt_text || "", kind: "image" }] : [],
            });
          }}
          placeholder="https://example.com/image.png"
        />
      </label>
      <label className="field" style={{ flex: 1 }}>
        <span>Tags / Hashtags (comma-separated)</span>
        <input
          type="text"
          value={(draft.tags || []).join(", ")}
          onChange={(e) =>
            onChange({
              ...draft,
              tags: e.target.value
                .split(",")
                .map((s) => s.trim().replace(/^#/, ""))
                .filter(Boolean),
            })
          }
          placeholder="ops, alert"
        />
      </label>
    </div>
    <div className="row">
      <label className="field" style={{ flex: 1 }}>
        <span>Post Mode</span>
        <select
          value={draft.post_mode}
          onChange={(e) => onChange({ ...draft, post_mode: e.target.value as any })}
        >
          <option value="create">Create new message</option>
          <option value="update_or_create">Update existing message (PATCH)</option>
        </select>
      </label>
      <label className="field" style={{ flex: 1 }}>
        <span>Update Key (for PATCH)</span>
        <input
          type="text"
          value={draft.update_key}
          onChange={(e) => onChange({ ...draft, update_key: e.target.value })}
          placeholder="status:{{data.buildId}}"
        />
      </label>
      <label className="field" style={{ flex: 1 }}>
        <span>Batch Mode</span>
        <select
          value={draft.batch_mode}
          onChange={(e) => onChange({ ...draft, batch_mode: e.target.value as any })}
        >
          <option value="latest">Latest + Aggregates</option>
          <option value="per_event">One post per event</option>
          <option value="summary_list">Summary list</option>
        </select>
      </label>
    </div>
    <label className="field" style={{ marginBottom: 0 }}>
      <span>Notes / Description</span>
      <input
        type="text"
        value={draft.description}
        onChange={(e) => onChange({ ...draft, description: e.target.value })}
        placeholder="Short description of when this template is used"
      />
    </label>
  </div>
);
