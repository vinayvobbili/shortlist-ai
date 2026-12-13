#!/usr/bin/env python3
"""Build eval/resumes/c08_jordan_blake.pdf, the two-column text PDF in the eval set.

    python scripts/make_jordan_blake_pdf.py [OUTPUT]

The person, employers and contact details are made up. Needs PyMuPDF (the dev extra).
"""

import sys
from pathlib import Path

import pymupdf

TARGET = Path(__file__).resolve().parents[1] / "eval" / "resumes" / "c08_jordan_blake.pdf"

HEADER = [
    "Jordan Blake",
    "London, UK | jordan@blakemarketing.example | +44 20 7946 0958 | blakemarketing.example/work",
]
LEFT = [
    "EDUCATION",
    "BA Economics, University of",
    "Manchester, 2016",
    "SKILLS",
    "SEO, Google Ads, marketing",
    "automation, GA4, SQL,",
    "copywriting",
    "CERTIFICATIONS",
    "Google Ads Search Certification",
    "LANGUAGES",
    "English, French (B2)",
]
RIGHT = [
    "SUMMARY",
    "Growth marketer with B2B SaaS experience across paid, lifecycle, and content.",
    "EXPERIENCE",
    "Head of Growth - Relecloud, London, UK (Feb 2022 - Present)",
    "- Grew qualified pipeline 3x in 18 months via paid LinkedIn and SEO",
    "- Built lifecycle email programs in a marketing automation platform",
    "Marketing Manager - Alpine Ski House, Manchester, UK (Mar 2019 - Jan 2022)",
    "- Managed a £1.2M annual paid-media budget across Google Ads and TikTok",
    "- Ran A/B tests on landing pages with Optimizely",
]


def build(output: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    for i, line in enumerate(HEADER):
        page.insert_text((50, 52.5 + 16.5 * i), line, fontname="helv", fontsize=11)
    # The whole left column is written before the right one, so text extraction reads them in turn.
    for x, lines in ((50, LEFT), (233.5, RIGHT)):
        for i, line in enumerate(lines):
            page.insert_text((x, 111 + 13.5 * i), line, fontname="helv", fontsize=9)
    doc.save(output, garbage=3, deflate=True, no_new_id=True)


if __name__ == "__main__":
    build(Path(sys.argv[1]) if len(sys.argv) > 1 else TARGET)
