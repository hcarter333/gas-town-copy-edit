#!/usr/bin/env python3
"""Extract chapters from a Google Doc at Heading 2 boundaries.

Produces paired files in an output directory:
  - chNN.md             — readable markdown (heading + paragraph text)
  - chNN.structure.json — raw API structural elements for reassembly
  - manifest.json       — index of all chapters with metadata

Also creates named ranges in the Google Doc to bookmark chapter boundaries.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/documents"]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def get_credentials(credentials_path: str) -> Credentials:
    """Obtain valid OAuth2 credentials, refreshing or running consent flow as needed."""
    token_path = os.path.join(os.path.dirname(credentials_path), "token.json")
    creds = None

    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w") as f:
            f.write(creds.to_json())

    return creds


# ---------------------------------------------------------------------------
# API interaction
# ---------------------------------------------------------------------------

def fetch_document(service, doc_id: str) -> dict:
    """Fetch the full Google Doc via the Docs API."""
    return service.documents().get(documentId=doc_id).execute()


def create_named_ranges(service, doc_id: str, chapters: list[dict]) -> dict:
    """Create named ranges in the Google Doc for each chapter.

    Returns a mapping of chapter label -> namedRangeId.
    """
    requests = []
    for ch in chapters:
        label = ch["named_range_label"]
        requests.append({
            "createNamedRange": {
                "name": label,
                "range": {
                    "startIndex": ch["start_index"],
                    "endIndex": ch["end_index"],
                },
            }
        })

    if not requests:
        return {}

    response = service.documents().batchUpdate(
        documentId=doc_id,
        body={"requests": requests},
    ).execute()

    range_ids = {}
    for reply in response.get("replies", []):
        nr = reply.get("createNamedRange", {})
        if nr.get("namedRangeId"):
            range_ids[nr["namedRangeId"]] = True

    # Re-fetch to get name->id mapping reliably
    doc = service.documents().get(documentId=doc_id).execute()
    named_ranges = doc.get("namedRanges", {})
    result = {}
    for ch in chapters:
        label = ch["named_range_label"]
        if label in named_ranges:
            ranges = named_ranges[label].get("namedRanges", [])
            if ranges:
                result[label] = ranges[0]["namedRangeId"]

    return result


# ---------------------------------------------------------------------------
# Pure parsing logic
# ---------------------------------------------------------------------------

def _extract_text_from_paragraph(paragraph: dict) -> str:
    """Extract plain text from a paragraph's elements."""
    parts = []
    for elem in paragraph.get("elements", []):
        text_run = elem.get("textRun")
        if text_run:
            parts.append(text_run.get("content", ""))
    return "".join(parts)


def _is_heading2(paragraph: dict) -> bool:
    """Check if a paragraph is styled as HEADING_2."""
    style = paragraph.get("paragraphStyle", {})
    return style.get("namedStyleType") == "HEADING_2"


def split_into_chapters(document: dict) -> list[dict]:
    """Split a Google Doc into chapters at Heading 2 boundaries.

    Args:
        document: The raw Google Docs API response dict.

    Returns:
        A list of chapter dicts, each containing:
          - number: int (0 for frontmatter, 1+ for chapters)
          - heading: str (the heading text, or "Frontmatter" for ch00)
          - markdown: str (readable markdown content)
          - structural_elements: list (raw API elements for this chapter)
          - start_index: int (character index in the doc)
          - end_index: int (character index in the doc)
          - named_range_label: str (e.g. "chapter-01")
    """
    # Navigate to body content — handle tabs structure if present
    body = None
    tabs = document.get("tabs", [])
    if tabs:
        body = tabs[0].get("documentTab", {}).get("body", {})
    if not body:
        body = document.get("body", {})

    content = body.get("content", [])

    chapters = []
    current_elements = []
    current_heading = "Frontmatter"
    current_start = None
    chapter_num = 0  # 0 = frontmatter

    for element in content:
        paragraph = element.get("paragraph")
        start_idx = element.get("startIndex", 0)
        end_idx = element.get("endIndex", start_idx)

        if current_start is None:
            current_start = start_idx

        if paragraph and _is_heading2(paragraph):
            # Save the previous chapter (if it has content)
            if current_elements:
                chapters.append(_make_chapter(
                    chapter_num, current_heading, current_elements,
                    current_start, current_elements[-1].get("endIndex", end_idx),
                ))

            # Start a new chapter
            chapter_num = len(chapters)  # next sequential number
            if chapter_num == 0:
                chapter_num = 1  # skip 0 if frontmatter was empty
            else:
                chapter_num = chapters[-1]["number"] + 1
            current_heading = _extract_text_from_paragraph(paragraph).strip()
            current_elements = [element]
            current_start = start_idx
        else:
            current_elements.append(element)

    # Save the last chapter
    if current_elements:
        chapters.append(_make_chapter(
            chapter_num, current_heading, current_elements,
            current_start,
            current_elements[-1].get("endIndex", current_start),
        ))

    # If the first chapter has number > 0 and heading "Frontmatter", it means
    # there was no content before the first H2 — that's fine, no frontmatter.
    # If the first chapter is number 0 (frontmatter) but empty markdown, drop it.
    if chapters and chapters[0]["number"] == 0:
        if not chapters[0]["markdown"].strip():
            chapters.pop(0)

    return chapters


def _make_chapter(number: int, heading: str, elements: list,
                  start_index: int, end_index: int) -> dict:
    """Build a chapter dict from its components."""
    md_lines = []
    if number == 0:
        # Frontmatter — no heading prefix
        pass
    else:
        md_lines.append(f"## {heading}")
        md_lines.append("")

    for elem in elements:
        paragraph = elem.get("paragraph")
        if paragraph:
            text = _extract_text_from_paragraph(paragraph)
            # Skip re-adding the heading if it was the first element of a chapter
            if _is_heading2(paragraph) and md_lines and md_lines[0].startswith("## "):
                continue
            md_lines.append(text.rstrip())
        table = elem.get("table")
        if table:
            md_lines.append("[table omitted]")
        toc = elem.get("tableOfContents")
        if toc:
            md_lines.append("[table of contents omitted]")
        section_break = elem.get("sectionBreak")
        if section_break:
            pass  # ignore section breaks

    label = f"chapter-{number:02d}" if number > 0 else "chapter-00-frontmatter"

    return {
        "number": number,
        "heading": heading,
        "markdown": "\n".join(md_lines).rstrip() + "\n",
        "structural_elements": elements,
        "start_index": start_index,
        "end_index": end_index,
        "named_range_label": label,
    }


# ---------------------------------------------------------------------------
# File writing
# ---------------------------------------------------------------------------

def write_chapter_files(chapters: list[dict], output_dir: str,
                        named_range_ids: dict | None = None) -> None:
    """Write .md, .structure.json, and manifest.json for each chapter."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    manifest_entries = []

    for ch in chapters:
        if ch["number"] == 0:
            base = "ch00-frontmatter"
        else:
            base = f"ch{ch['number']:02d}"

        md_path = out / f"{base}.md"
        struct_path = out / f"{base}.structure.json"

        md_path.write_text(ch["markdown"], encoding="utf-8")

        struct_data = {
            "chapter_number": ch["number"],
            "heading": ch["heading"],
            "start_index": ch["start_index"],
            "end_index": ch["end_index"],
            "structural_elements": ch["structural_elements"],
        }
        struct_path.write_text(
            json.dumps(struct_data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        nr_label = ch["named_range_label"]
        manifest_entries.append({
            "chapter_number": ch["number"],
            "heading": ch["heading"],
            "md_file": f"{base}.md",
            "structure_file": f"{base}.structure.json",
            "named_range_label": nr_label,
            "named_range_id": (named_range_ids or {}).get(nr_label),
            "start_index": ch["start_index"],
            "end_index": ch["end_index"],
        })

    manifest_path = out / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_entries, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Extract chapters from a Google Doc at Heading 2 boundaries."
    )
    parser.add_argument("--doc-id", required=True, help="Google Doc ID")
    parser.add_argument("--credentials", required=True,
                        help="Path to OAuth2 credentials.json")
    parser.add_argument("--output-dir", default="chapters/",
                        help="Output directory for chapter files (default: chapters/)")
    parser.add_argument("--skip-named-ranges", action="store_true",
                        help="Skip creating named ranges in the Google Doc")
    args = parser.parse_args()

    # Authenticate
    creds = get_credentials(args.credentials)
    service = build("docs", "v1", credentials=creds)

    # Fetch document
    print(f"Fetching document {args.doc_id}...")
    document = fetch_document(service, args.doc_id)
    title = document.get("title", "(untitled)")
    print(f"Document: {title}")

    # Split into chapters
    chapters = split_into_chapters(document)
    print(f"Found {len(chapters)} chapter(s)")

    if not chapters:
        print("No chapters found. Nothing to write.")
        sys.exit(0)

    # Create named ranges (unless skipped)
    named_range_ids = {}
    if not args.skip_named_ranges:
        print("Creating named ranges...")
        named_range_ids = create_named_ranges(service, args.doc_id, chapters)
        print(f"Created {len(named_range_ids)} named range(s)")

    # Write output files
    write_chapter_files(chapters, args.output_dir, named_range_ids)
    print(f"Wrote chapter files to {args.output_dir}")

    # Summary
    for ch in chapters:
        label = f"ch{ch['number']:02d}" if ch["number"] > 0 else "ch00-frontmatter"
        print(f"  {label}: {ch['heading']}")


if __name__ == "__main__":
    main()
