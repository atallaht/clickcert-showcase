#!/usr/bin/env python3
"""Jinja template filters (datetime rendering, source citation links)."""
import re
import time

from markupsafe import Markup, escape

# Matches a leading "<something>.pdf " filename at the start of a citation.
_PDF_LEAD = re.compile(r"^([A-Za-z0-9._-]+\.pdf)(?=\s|$)")
# Printed page numbers/sections cannot imply an offset into the original file.
_PDF_PAGE = re.compile(r"\bPDF\s+(?:pp?\.?|pages?)\s*[:#]?\s*([1-9][0-9]*)\b(?!\.\d)", re.I)


def register(app):
    @app.template_filter("datetime_fmt")
    def datetime_fmt(ts):
        if not ts:
            return "—"
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))

    @app.template_filter("datetime_utc_fmt")
    def datetime_utc_fmt(ts):
        """Explicit UTC for feedback review/export, not legacy local history."""
        if ts is None:
            return "—"
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(float(ts)))

    @app.template_filter("date_fmt")
    def date_fmt(ts):
        """Short date (YYYY-MM-DD) for inputs and the pace pill."""
        if not ts:
            return ""
        return time.strftime("%Y-%m-%d", time.localtime(float(ts)))

    @app.template_filter("study_time")
    def study_time(seconds):
        """Seconds -> compact 'Xh Ym' / 'Ym' / '—'."""
        if not seconds:
            return "—"
        seconds = int(seconds)
        h, m = divmod(seconds // 60, 60)
        if h:
            return f"{h}h {m}m"
        return f"{m}m"

    @app.template_filter("source_link")
    def source_link(ref):
        """Authenticated original-file link, progressively enhanced as a reader.

        url_for preserves root/subpath mounts; outside a request the fallback
        is root-absolute. The href still downloads without JS. Escape *every*
        branch before marking safe: callers historically use |safe and AJAX
        inserts the rendered fragment as HTML.
        """
        ref = str(ref or "")
        m = _PDF_LEAD.match(ref)
        if not m:
            return escape(ref)
        name = m.group(1)
        rest = ref[m.end():]
        pages = _PDF_PAGE.findall(rest)
        page = pages[0] if len(pages) == 1 else ""
        try:
            from flask import url_for
            href = url_for("source_pdf", name=name)
        except RuntimeError:
            href = f"/sources/{name}"
        return Markup(
            f'<a class="source-dl" href="{escape(href)}" '
            f'download="{escape(name)}" title="Read {escape(name)}" '
            f'aria-haspopup="dialog" data-source-citation="{escape(ref)}" '
            f'data-pdf-page="{page}">{escape(name)}</a>'
            f'{escape(rest)}'
        )
