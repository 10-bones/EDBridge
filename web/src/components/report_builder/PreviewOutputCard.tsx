import React from "react";
import { Bell, ExternalLink } from "lucide-react";
import type { DestinationFormatSpec, MessageAction } from "../../api";
import { DISCORD_BTN_BG, safeExternalUrl, safeHttpUrl } from "./templateHelpers";

interface Props {
  preview: any;
  activeFormat: DestinationFormatSpec;
  activeDestinationId?: string;
  embedColor: string;
}

export const PreviewOutputCard: React.FC<Props> = ({
  preview,
  activeFormat,
  activeDestinationId,
  embedColor,
}) => (
  <>
    {activeFormat.preview_style === "email" ? (
      <div className="email-preview">
        <div className="email-preview-hdr" style={{ borderTop: `4px solid ${embedColor}` }}>
          <div className="email-preview-subj">{preview.html.title}</div>
          <div className="email-preview-meta">
            Destination: {activeDestinationId || activeFormat.display_name} · HTML + Plain Multipart
          </div>
        </div>
        <div className="email-preview-body">
          {preview.html.description && (
            <div dangerouslySetInnerHTML={{ __html: preview.html.description }} />
          )}
          {preview.html.fields?.length > 0 && (
            <table className="email-preview-table">
              <tbody>
                {preview.html.fields.map((f: any, i: number) => (
                  <tr key={i}>
                    <td style={{ fontWeight: 600, width: "32%" }}>{f.name}</td>
                    <td dangerouslySetInnerHTML={{ __html: f.value_html }} />
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {safeHttpUrl(preview.html.media?.[0]?.url) && (
            <img
              src={safeHttpUrl(preview.html.media?.[0]?.url)!}
              alt={preview.html.media[0].alt_text || "attachment"}
              style={{
                maxWidth: "100%",
                maxHeight: 220,
                borderRadius: 4,
                marginTop: "0.6rem",
                display: "block",
              }}
            />
          )}
        </div>
        {preview.html.footer && <div className="email-preview-footer">{preview.html.footer}</div>}
      </div>
    ) : activeFormat.preview_style === "sms" ? (
      <div className="sms-preview">
        <div className="sms-preview-hdr">
          <span>SMS / MMS · {activeDestinationId || "sms.twilio"}</span>
          <span>
            {preview.format_check?.counts?.total ?? preview.plain.length} chars
            {preview.format_check?.counts?.segments
              ? ` · ${preview.format_check.counts.segments} seg`
              : ""}
          </span>
        </div>
        {safeHttpUrl(preview.html.media?.[0]?.url) && (
          <img
            src={safeHttpUrl(preview.html.media?.[0]?.url)!}
            alt={preview.html.media[0].alt_text || "MMS attachment"}
            style={{
              maxWidth: "100%",
              maxHeight: 180,
              borderRadius: 10,
              marginBottom: "0.45rem",
              display: "block",
            }}
          />
        )}
        <div className="sms-bubble">{preview.format_check?.fitted_plain || preview.plain}</div>
      </div>
    ) : activeFormat.preview_style === "push" ? (
      <div className="push-preview">
        <div className="push-preview-hdr">
          <span>
            <Bell size={11} style={{ verticalAlign: "middle", marginRight: 3 }} />
            {activeDestinationId || activeFormat.display_name}
          </span>
          <span>now</span>
        </div>
        <div className="push-preview-title">
          {safeExternalUrl(preview.html.url) ? (
            <a href={safeExternalUrl(preview.html.url)!} target="_blank" rel="noreferrer">
              {preview.html.title}
            </a>
          ) : (
            preview.html.title
          )}
        </div>
        <div className="push-preview-body">
          {preview.html.description && (
            <div dangerouslySetInnerHTML={{ __html: preview.html.description }} />
          )}
          {preview.html.fields?.length > 0 && (
            <div
              style={{
                marginTop: "0.4rem",
                paddingTop: "0.35rem",
                borderTop: "1px solid var(--border)",
                fontSize: "0.78rem",
              }}
            >
              {preview.html.fields.map((f: any, i: number) => (
                <div key={i}>
                  <strong>{f.name}:</strong>{" "}
                  <span dangerouslySetInnerHTML={{ __html: f.value_html }} />
                </div>
              ))}
            </div>
          )}
        </div>
        {preview.html.tags?.length > 0 && (
          <div className="row" style={{ gap: 4, marginTop: "0.45rem" }}>
            {preview.html.tags.map((t: string) => (
              <span key={t} className="tag" style={{ fontSize: "0.68rem" }}>
                #{t}
              </span>
            ))}
          </div>
        )}
      </div>
    ) : activeFormat.preview_style === "json" ? (
      <pre className="code-box" style={{ maxHeight: 500 }}>
        {JSON.stringify(preview.message, null, 2)}
      </pre>
    ) : (
      <div className="discord-embed" style={{ borderLeftColor: embedColor }}>
        <div className="discord-embed-title">
          {safeExternalUrl(preview.html.url) ? (
            <a href={safeExternalUrl(preview.html.url)!} target="_blank" rel="noreferrer">
              {preview.html.title}
            </a>
          ) : (
            preview.html.title
          )}
        </div>
        {preview.html.description && (
          <div
            className="discord-embed-desc"
            dangerouslySetInnerHTML={{ __html: preview.html.description }}
          />
        )}
        {preview.html.fields?.length > 0 && (
          <div className="discord-embed-fields">
            {preview.html.fields.map((f: any, i: number) => (
              <div key={i} className={`discord-field ${f.inline ? "inline" : ""}`}>
                <div className="discord-field-name">{f.name}</div>
                <div
                  className="discord-field-val"
                  dangerouslySetInnerHTML={{ __html: f.value_html }}
                />
              </div>
            ))}
          </div>
        )}
        {safeHttpUrl(preview.html.media?.[0]?.url) && (
          <img
            src={safeHttpUrl(preview.html.media?.[0]?.url)!}
            alt={preview.html.media[0].alt_text || "attachment"}
            style={{
              maxWidth: "100%",
              maxHeight: 240,
              borderRadius: 4,
              marginTop: "0.6rem",
              display: "block",
            }}
          />
        )}
        {preview.html.tags?.length > 0 && (
          <div className="row" style={{ gap: 4, marginTop: "0.45rem" }}>
            {preview.html.tags.map((t: string) => (
              <span key={t} className="tag" style={{ fontSize: "0.68rem" }}>
                #{t}
              </span>
            ))}
          </div>
        )}
        {preview.html.footer && <div className="discord-embed-footer">{preview.html.footer}</div>}
      </div>
    )}

    {activeFormat.preview_style === "embed" &&
      (() => {
        const previewActions: MessageAction[] =
          preview.discord?.actions || preview.message?.actions || [];
        if (!previewActions.length) return null;
        const supportsActions = Boolean(activeFormat.supports_actions);
        const rows: MessageAction[][] = [];
        for (let i = 0; i < Math.min(previewActions.length, 25); i += 5) {
          rows.push(previewActions.slice(i, i + 5));
        }
        return (
          <div
            style={{
              marginTop: "0.5rem",
              display: "flex",
              flexDirection: "column",
              gap: "0.35rem",
              ...(supportsActions
                ? {}
                : {
                    padding: "0.45rem 0.55rem",
                    border: "1px dashed var(--warn)",
                    borderRadius: 6,
                  }),
            }}
          >
            {!supportsActions && (
              <div style={{ fontSize: "0.72rem", color: "var(--warn)" }}>
                <strong>Not delivered on {activeFormat.display_name}:</strong> plain webhooks ignore
                action buttons. Select a <code>discord.app</code> destination to send these buttons.
              </div>
            )}
            {rows.map((row, rIdx) => (
              <div
                key={rIdx}
                className="row"
                style={{ gap: "0.4rem", flexWrap: "wrap", opacity: supportsActions ? 1 : 0.45 }}
              >
                {row.map((act, aIdx) => {
                  const bg =
                    DISCORD_BTN_BG[act.action === "link" ? "link" : act.style] ||
                    DISCORD_BTN_BG.secondary;
                  const href = act.action === "link" ? safeExternalUrl(act.ref) : null;
                  const btnStyle: React.CSSProperties = {
                    display: "inline-flex",
                    alignItems: "center",
                    gap: "0.3rem",
                    padding: "0.32rem 0.72rem",
                    borderRadius: 4,
                    background: bg,
                    color: "#ffffff",
                    fontSize: "0.78rem",
                    fontWeight: 600,
                    border: "none",
                    textDecoration: "none",
                    cursor: href ? "pointer" : "default",
                  };
                  const tooltip =
                    act.action === "link" ? `Link → ${act.ref}` : `${act.action} → ${act.ref}`;
                  return href ? (
                    <a
                      key={aIdx}
                      href={href}
                      target="_blank"
                      rel="noreferrer"
                      style={btnStyle}
                      title={tooltip}
                    >
                      <span>{act.label || act.ref}</span>
                      <ExternalLink size={12} />
                    </a>
                  ) : (
                    <span key={aIdx} style={btnStyle} title={tooltip}>
                      <span>{act.label || act.ref}</span>
                      {act.action === "link" && <ExternalLink size={12} />}
                    </span>
                  );
                })}
              </div>
            ))}
          </div>
        );
      })()}
  </>
);
