"""Lightweight SMTP email destination plugin (stdlib smtplib, HTML + plain text)."""

from __future__ import annotations

import asyncio
import html
import smtplib
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlparse

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import DestinationFormatSpec, PluginManifest, PluginProvides
from edbridge.core.markup import render_html, render_plain
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry


def _safe_href(raw_url: str) -> str | None:
    parsed = urlparse(raw_url.strip())
    if parsed.scheme.lower() in {"https", "http", "mailto"}:
        return raw_url.strip()
    return None


def _build_email(message: OutboundMessage, *, sender: str, recipients: list[str]) -> EmailMessage:
    plain_parts = [render_plain(message.description)] if message.description else []
    html_parts = [render_html(message.description)] if message.description else []
    table_rows: list[str] = []
    for fld in message.fields:
        if fld.name.strip("\u200b ") or fld.value.strip("\u200b "):
            plain_parts.append(f"{fld.name}: {render_plain(fld.value)}")
            safe_name = html.escape(fld.name, quote=True)
            table_rows.append(
                f'<tr><td style="padding:4px 8px;border-top:1px solid #e6ebf1;">'
                f"<strong>{safe_name}</strong></td>"
                f'<td style="padding:4px 8px;border-top:1px solid #e6ebf1;">'
                f"{render_html(fld.value)}</td></tr>"
            )
    if table_rows:
        html_parts.append(
            '<table style="width:100%;border-collapse:collapse;margin-top:8px;">'
            + "".join(table_rows)
            + "</table>"
        )
    if message.url:
        plain_parts.append(message.url)
        safe_link = _safe_href(message.url)
        if safe_link:
            esc_url = html.escape(safe_link, quote=True)
            html_parts.append(f'<p><a href="{esc_url}">{esc_url}</a></p>')
    if message.footer:
        plain_parts.append(f"-- {message.footer}")
        esc_footer = html.escape(message.footer, quote=True)
        html_parts.append(f'<p style="color:#666;font-size:12px;">{esc_footer}</p>')

    safe_subject = " ".join(message.title.replace("\r", " ").replace("\n", " ").split())
    esc_title = html.escape(safe_subject, quote=True)

    em = EmailMessage()
    em["Subject"] = safe_subject
    em["From"] = sender
    em["To"] = ", ".join(recipients)
    em.set_content("\n\n".join(plain_parts) or safe_subject)
    em.add_alternative("\n".join(html_parts) or f"<p>{esc_title}</p>", subtype="html")
    return em


def _send_smtp_sync(
    *,
    host: str,
    port: int,
    use_ssl: bool,
    use_tls: bool,
    username: str,
    password: str,
    email_msg: EmailMessage,
) -> None:
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15) as srv:
            if username:
                srv.login(username, password)
            srv.send_message(email_msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as srv:
            if use_tls:
                srv.starttls()
            if username:
                srv.login(username, password)
            srv.send_message(email_msg)


class SmtpEmailSink(EventSink):
    """Sends HTML + plain-text emails via standard SMTP (STARTTLS or SSL)."""

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        host = str(settings.get("smtp_host") or "").strip()
        port = int(settings.get("smtp_port") or 587)
        sender = str(settings.get("from_address") or settings.get("username") or "").strip()
        raw_to = str(settings.get("to_addresses") or "").strip()
        recipients = [a.strip() for a in raw_to.split(",") if a.strip()]
        if not (host and sender and recipients):
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="SMTP requires smtp_host, from_address, and to_addresses",
            )
        em = _build_email(message, sender=sender, recipients=recipients)
        try:
            await asyncio.to_thread(
                _send_smtp_sync,
                host=host,
                port=port,
                use_ssl=bool(settings.get("use_ssl", False)),
                use_tls=bool(settings.get("use_tls", True)),
                username=str(settings.get("username") or "").strip(),
                password=str(settings.get("smtp_password") or ""),
                email_msg=em,
            )
            return DeliveryReceipt(destination_id=destination_id, success=True)
        except Exception as exc:
            return DeliveryReceipt(destination_id=destination_id, success=False, error=str(exc))


class EmailSmtpPlugin(BridgePlugin):
    """Provides the optional ``email.smtp`` destination sink (best for digests/non-gaming)."""

    plugin_id = "email_smtp"
    version = "0.1.0"
    description = "Optional SMTP email sink (HTML + plain text; best for digests & non-gaming)"
    manifest = PluginManifest(
        plugin_id="email_smtp",
        name="Email (SMTP)",
        version="0.1.0",
        description=(
            "Lightweight stdlib SMTP email destination for scheduled digests or non-gaming "
            "reports. Supports STARTTLS and SSL."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        tags=["destination", "email", "smtp", "optional"],
        group="servers_email",
        provides=PluginProvides(sinks=["email.smtp"]),
        destination_formats={
            "email.smtp": DestinationFormatSpec(
                display_name="HTML Email (SMTP)",
                markup="html",
                preview_style="email",
                max_title_chars=200,
                max_body_chars=None,
                max_total_chars=None,
                recommended_body_chars=4000,
                max_fields=50,
                max_field_name_chars=200,
                max_field_value_chars=2000,
                max_footer_chars=1000,
                supports_color=True,
                supports_inline_fields=False,
                supports_links=True,
                supports_media=True,
                max_media_items=10,
                supports_update=False,
                supports_tags=True,
                notes=(
                    "Renders rich HTML + plain-text multipart email. Subject line should stay "
                    "under 78–200 characters for clean inbox display; fields render as a table."
                ),
            )
        },
    )

    def __init__(self) -> None:
        self._sink: SmtpEmailSink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._sink = SmtpEmailSink()

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("email.smtp", self._sink)

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "email.smtp": {
                    "type": "object",
                    "x-category": "email",
                    "title": "Email (SMTP — optional / digests)",
                    "required": ["smtp_host", "from_address", "to_addresses"],
                    "properties": {
                        "smtp_host": {"type": "string", "title": "SMTP Host (e.g. smtp.gmail.com)"},
                        "smtp_port": {"type": "integer", "title": "SMTP Port", "default": 587},
                        "use_tls": {"type": "boolean", "title": "Use STARTTLS", "default": True},
                        "use_ssl": {
                            "type": "boolean",
                            "title": "Use SSL (port 465)",
                            "default": False,
                        },
                        "username": {"type": "string", "title": "SMTP Username (optional)"},
                        "smtp_password": {
                            "type": "string",
                            "title": "SMTP Password / App Password",
                            "format": "password",
                        },
                        "from_address": {"type": "string", "title": "From Address"},
                        "to_addresses": {
                            "type": "string",
                            "title": "To Addresses (comma-separated)",
                        },
                    },
                }
            }
        }
