from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Dict, Optional, Tuple
from app.core.config import supabase_client
from app.core.auth_utils import get_current_user, User
from app.core.storage import storage_upload, ensure_user_owns_document, FINAL_BUCKET
from app.core.storage import create_signed_url, storage_download
from datetime import datetime
from fpdf import FPDF
from starlette.responses import StreamingResponse
import io
import uuid
import urllib.parse
import unicodedata
import base64, binascii
import tempfile, os
import re

# Pillow is optional; used for chevron fallback if vector polygons unavailable
try:
    from PIL import Image, ImageDraw
    _PIL_OK = True
except Exception:
    _PIL_OK = False

router = APIRouter()

# ===================== Request models (frontend unchanged) =====================

class FinalizeRequest(BaseModel):
    document_id: int
    document_type: str                 # "pdf" | "docx" (we output pdf)
    edited_answers: Dict[str, str]

    brand_hex: Optional[str] = "#0A66C2"
    add_cover: Optional[bool] = True
    title_text: Optional[str] = "Project Proposal"
    subtitle_text: Optional[str] = "Generated responses for your RFP"

    client_logo_base64: Optional[str] = None  # data URL or base64; not stored

class SignedUrlRequest(BaseModel):
    final_document_id: Optional[str] = None
    storage_path: Optional[str] = None
    expires_in: Optional[int] = 900

# ============================= Text safety & cleanup =============================

REPLACEMENTS = {
    "\u2018": "'", "\u2019": "'",
    "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-",
    "\u2022": "*", "\u00A0": " ",
}

def _latin_safe(text: str) -> str:
    if text is None:
        return ""
    for k, v in REPLACEMENTS.items():
        text = text.replace(k, v)
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch if ord(ch) <= 255 else "?" for ch in text)

_md_link_re = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_md_code_re = re.compile(r"`+([^`]+)`+")
_md_emph_re = re.compile(r"(\*\*|__|\*|_)+")
_md_hash_re = re.compile(r"^#{1,6}\s*", re.MULTILINE)
_md_img_re = re.compile(r"!\[[^\]]*\]\([^)]+\)")

def _normalize_bullets(s: str) -> str:
    lines = [ln.strip() for ln in s.splitlines()]
    out = []
    for ln in lines:
        if ln.startswith(("- ", "* ", "• ")):
            ln = "– " + ln[2:].strip()
        out.append(ln)
    return "\n".join(out)

def _strip_markdown(s: str) -> str:
    if not s:
        return ""
    s = _normalize_bullets(s)
    s = _md_img_re.sub("", s)
    s = _md_link_re.sub(r"\1", s)
    s = _md_code_re.sub(r"\1", s)
    s = _md_hash_re.sub("", s)
    s = _md_emph_re.sub("", s)
    s = s.replace("> ", "")  # blockquote
    return s

def _clean(s: str) -> str:
    return _latin_safe(_strip_markdown(s)).strip()

# Strip a single leading enumeration/label like "13. ", "13) ", "J. ", "Q1: ", "A) ", etc.
_enum_re = re.compile(
    r"^\s*(?:"
    r"(?:Q|A)\s*\d+\s*[\.\):-]\s*"     # Q12.  / A3)  / Q 7:  / A-10:
    r"|"
    r"\d+\s*[\.\):-]\s*"               # 13.  / 8)  / 4:  / 1-
    r"|"
    r"[A-Za-z]\s*[\.\):-]\s*"          # J.  / C)  / A:
    r")"
)

def _strip_leading_enumeration(s: str) -> str:
    if not s:
        return ""
    return _enum_re.sub("", s, count=1).strip()


# =================================== Color utils ===================================

def _clamp(v, lo=0.0, hi=1.0): return max(lo, min(hi, v))

def _rgb_to_hsl(rgb):
    r, g, b = [x/255.0 for x in rgb]
    mx, mn = max(r,g,b), min(r,g,b)
    l = (mx+mn)/2
    if mx == mn:
        h = s = 0.0
    else:
        d = mx - mn
        s = d/(2 - mx - mn) if l > 0.5 else d/(mx + mn)
        if mx == r:   h = (g - b)/d + (6 if g < b else 0)
        elif mx == g: h = (b - r)/d + 2
        else:         h = (r - g)/d + 4
        h /= 6
    return (h, s, l)

def _hsl_to_rgb(hsl):
    h, s, l = hsl
    def hue2rgb(p,q,t):
        if t < 0: t += 1
        if t > 1: t -= 1
        if t < 1/6: return p + (q - p) * 6 * t
        if t < 1/2: return q
        if t < 2/3: return p + (q - p) * (2/3 - t) * 6
        return p
    if s == 0:
        r = g = b = l
    else:
        q = l*(1+s) if l < 0.5 else l + s - l*s
        p = 2*l - q
        r = hue2rgb(p,q,h + 1/3)
        g = hue2rgb(p,q,h)
        b = hue2rgb(p,q,h - 1/3)
    return (int(round(r*255)), int(round(g*255)), int(round(b*255)))

def _mix(a_rgb, b_rgb, t):
    return tuple(int(round(a*(1-t) + b*t)) for a, b in zip(a_rgb, b_rgb))

def _lighten(rgb, amt):  # amt in [0..1]
    h,s,l = _rgb_to_hsl(rgb)
    l = _clamp(l + amt*(1 - l))
    return _hsl_to_rgb((h,s,l))

def _darken(rgb, amt):
    h,s,l = _rgb_to_hsl(rgb)
    l = _clamp(l*(1 - amt))
    return _hsl_to_rgb((h,s,l))

def _desaturate(rgb, amt):
    h,s,l = _rgb_to_hsl(rgb)
    s = _clamp(s*(1 - amt))
    return _hsl_to_rgb((h,s,l))

def _perceived_luma(rgb):
    r,g,b = [c/255.0 for c in rgb]
    return 0.2126*r + 0.7152*g + 0.0722*b

def _on_color(bg_rgb):
    return (0,0,0) if _perceived_luma(bg_rgb) > 0.6 else (255,255,255)

def _hex_to_rgb255(h: Optional[str]) -> Tuple[int, int, int]:
    try:
        if not h: return (10, 102, 194)
        h = h.lstrip("#")
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except Exception:
        return (10, 102, 194)

def _soft_pair_from_brand(brand_rgb):
    """
    Tasteful cover palette from brand:
      - top: near-white with a hint of brand
      - bottom: brand slightly desaturated & darkened
      - chevrons: deep/mid/light derived from bottom
    """
    base   = _desaturate(brand_rgb, 0.25)
    top    = _mix((255,255,255), base, 0.12)
    bottom = _darken(_desaturate(base, 0.15), 0.12)
    deep   = _darken(bottom, 0.18)
    mid    = _mix(bottom, (255,255,255), 0.15)
    light  = _mix(bottom, (255,255,255), 0.32)
    return top, bottom, (deep, mid, light)

# =================================== Image utils ===================================

def _strip_data_url(b64: str) -> str:
    if "," in b64 and ";base64" in b64[:100]:
        return b64.split(",", 1)[1]
    return b64

def _logo_bytes_from_base64(b64: Optional[str]) -> Optional[bytes]:
    if not b64: return None
    try:
        raw = _strip_data_url(b64.strip())
        return base64.b64decode(raw)
    except (binascii.Error, ValueError):
        return None

def _sniff_img_type(img_bytes: bytes) -> str:
    if len(img_bytes) >= 8 and img_bytes[:8] == b"\x89PNG\r\n\x1a\n": return "PNG"
    if len(img_bytes) >= 3 and img_bytes[:3] == b"\xff\xd8\xff": return "JPEG"
    if len(img_bytes) >= 2 and img_bytes[:2] == b"BM": return "BMP"
    return "PNG"

def _embed_image(pdf: FPDF, img_bytes: bytes, *, x: float, y: float,
                 w: float = 0, h: float = 0, img_type: Optional[str] = None):
    if not img_bytes: return
    try:
        pdf.image(name=io.BytesIO(img_bytes), x=x, y=y, w=w, h=h, type=img_type)
        return
    except Exception:
        pass
    tmp = None
    try:
        ext = (img_type or "PNG").lower()
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}")
        tmp.write(img_bytes); tmp.flush(); tmp.close()
        pdf.image(name=tmp.name, x=x, y=y, w=w, h=h, type=img_type)
    finally:
        if tmp and os.path.exists(tmp.name):
            try: os.unlink(tmp.name)
            except Exception: pass

# =================================== Company utils ===================================

def _company_name(profile: dict) -> str:
    for k in ("company_name","company","organization","org_name","name"):
        v = (profile.get(k) or "").strip()
        if v: return v
    return "Your Company"

def _company_overview(profile: dict) -> str:
    name = _company_name(profile)
    website = (profile.get("website") or "").strip()
    industry = (profile.get("industry") or profile.get("domain") or "").strip()
    hq = (profile.get("head_office_address") or profile.get("address") or "").strip()
    contact = (profile.get("contact_name") or profile.get("contact_person") or "").strip()

    parts = []
    parts.append(f"{name} is a {('leader in ' + industry) if industry else 'customer-focused organization'} delivering reliable solutions and responsive support.")
    if hq: parts.append(f"Headquartered at {hq}.")
    if website: parts.append(f"Learn more at {website}.")
    if contact: parts.append(f"Primary contact: {contact}.")
    return " ".join(parts)

# =================================== Gradient & Chevrons ===================================

def _draw_vertical_gradient(pdf: FPDF, top_rgb, bottom_rgb, steps=220):
    # smoother ease for nicer blend
    def ease(t): return 2*t*t if t < 0.5 else -1 + (4 - 2*t)*t
    w, h = pdf.w, pdf.h
    for i in range(steps):
        t = ease(i / max(1, steps - 1))
        r = int(top_rgb[0] + (bottom_rgb[0] - top_rgb[0]) * t)
        g = int(top_rgb[1] + (bottom_rgb[1] - top_rgb[1]) * t)
        b = int(top_rgb[2] + (bottom_rgb[2] - top_rgb[2]) * t)
        pdf.set_fill_color(r, g, b)
        y = (h / steps) * i
        # +0.8 height & -0.5 x offset give us a whisper of overdraw to hide hairline seams
        pdf.rect(-0.5, y, w + 1.0, h / steps + 0.8, "F")

def _draw_v_chevrons(pdf: FPDF, deep, mid, light):
    """
    V chevrons at bottom of cover with NO outlines:
      • Vector polygons: no stroke, slight overlaps, opaque
      • Pillow fallback: draw at 2x and downsample; extend beyond edges
      • Bands fallback: extended rectangles, no outlines
    """
    w, h = pdf.w, pdf.h

    # ---- Vector polygons (fpdf2) ----
    if hasattr(pdf, "polygon"):
        # No transparency -> avoids blend fringes
        try: pdf.set_alpha(1.0)
        except Exception: pass

        # Ensure no border is visible even if a viewer draws hairlines
        pdf.set_line_width(0.0)

        def chev(color, y_top, lip, overlap=1.2):
            pdf.set_fill_color(*color)
            pdf.set_draw_color(*color)  # if a stroke is drawn by viewer, it matches fill
            # Extend slightly (-1, +1) and add 'overlap' to the tip so layers overlap each other
            pdf.polygon([
                (-1, y_top),
                (w * 0.5, y_top + lip + overlap),
                (w + 1, y_top),
                (w + 1, h + 1),
                (-1, h + 1),
            ], "F")

        chev(deep,  h * 0.70, 26)
        chev(mid,   h * 0.78, 22)
        chev(light, h * 0.86, 18)
        return

    # ---- Pillow overlay (hi-res, anti-aliased) ----
    if _PIL_OK:
        SCALE = 2  # supersample
        PX_W = 1600 * SCALE
        PX_H = int(0.36 * PX_W)
        img = Image.new("RGBA", (PX_W, PX_H), (0, 0, 0, 0))
        drw = ImageDraw.Draw(img)

        def rgba(rgb, a=255): return (rgb[0], rgb[1], rgb[2], a)

        def chev(color, y_top_px, lip_px):
            # extend beyond edges to avoid fringe
            drw.polygon([
                (-4, y_top_px),
                (int(PX_W * 0.5), y_top_px + lip_px + 8),
                (PX_W + 4, y_top_px),
                (PX_W + 4, PX_H + 4),
                (-4, PX_H + 4),
            ], fill=rgba(color, 255))

        chev(deep,  int(PX_H * 0.10), int(PX_H * 0.22))
        chev(mid,   int(PX_H * 0.26), int(PX_H * 0.18))
        chev(light, int(PX_H * 0.42), int(PX_H * 0.14))

        # downsample for anti-alias
        img = img.resize((PX_W // SCALE, PX_H // SCALE), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png = buf.getvalue()

        target_w_mm = w
        target_h_mm = target_w_mm * ((PX_H // SCALE) / (PX_W // SCALE))
        _embed_image(pdf, png, x=0, y=h - target_h_mm, w=target_w_mm, img_type="PNG")
        return

    # ---- Last resort: soft bands (extended, no outlines) ----
    pdf.set_line_width(0.0)
    pdf.set_fill_color(*deep);  pdf.rect(-0.5, h * 0.78, w + 1.0, h * 0.22 + 1.0, "F")
    pdf.set_fill_color(*mid);   pdf.rect(-0.5, h * 0.82, w + 1.0, h * 0.18 + 1.0, "F")
    pdf.set_fill_color(*light); pdf.rect(-0.5, h * 0.86, w + 1.0, h * 0.14 + 1.0, "F")

# ========================= Slim header/footer (no crowding) =========================

class SlimPDF(FPDF):
    """
    Compact header with client logo + company name.
    Footer shows copyright on left and page numbers on right.
    Specific pages (e.g., cover/contact) can be marked as 'full-bleed'
    so their header/footer is skipped, without affecting other pages.
    """
    def __init__(self, company_name: str, client_logo: Optional[bytes] = None):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.company_name = company_name
        self.client_logo = client_logo
        self.client_logo_type = _sniff_img_type(client_logo) if client_logo else None

        # Header geometry (tighter spacing)
        self.header_h = 14
        self.logo_h = 8         # mm
        self.logo_gap = 3       # mm gap between logo and text

        # Track pages that should NOT render header/footer
        self._skip_header_pages: set[int] = set()
        self._skip_footer_pages: set[int] = set()

        # Page geometry
        self.set_margins(left=15, top=self.header_h + 10, right=15)
        self.set_auto_page_break(auto=True, margin=18)

    # Helper to add a page that skips header/footer (for cover, contact, etc.)
    def add_fullbleed_page(self):
        super().add_page()
        n = self.page_no()
        self._skip_header_pages.add(n)
        self._skip_footer_pages.add(n)

    def header(self):
        # Respect per-page skip
        if self.page_no() in self._skip_header_pages:
            return

        y_top = 6

        # Logo (flush-left)
        if self.client_logo:
            _embed_image(
                self, self.client_logo,
                x=15, y=y_top - 1, h=self.logo_h,
                img_type=self.client_logo_type
            )

        # Company name next to logo
        self.set_font("Arial", "", 9)
        self.set_text_color(90, 90, 90)
        x_text = 15 + (self.logo_h + self.logo_gap if self.client_logo else 0)
        self.set_xy(x_text, y_top)
        self.cell(0, 5, _latin_safe(self.company_name), ln=0, align="L")

        # Divider
        self.set_draw_color(230, 230, 230)
        self.set_line_width(0.2)
        self.line(15, self.header_h + 6, self.w - 15, self.header_h + 6)

        # Cursor below header
        self.set_text_color(0, 0, 0)
        self.set_y(self.header_h + 10)

    def footer(self):
        # Respect per-page skip
        if self.page_no() in self._skip_footer_pages:
            return

        # Divider above footer
        self.set_draw_color(230, 230, 230)
        self.set_line_width(0.2)
        self.line(15, self.h - 15, self.w - 15, self.h - 15)

        # Footer text row
        self.set_y(-12)
        self.set_font("Arial", "", 9)
        self.set_text_color(100, 100, 100)

        # Left: copyright
        year = datetime.utcnow().year
        left_text = f"{self.company_name} © {year}. All rights reserved."
        y0 = self.get_y()
        self.set_xy(15, y0)
        self.cell(self.w - 30, 10, _latin_safe(left_text), 0, 0, "L")

        # Right: page number
        self.set_xy(15, y0)
        self.cell(self.w - 30, 10, f"{self.page_no()} / {{nb}}", 0, 0, "R")

        self.set_text_color(0, 0, 0)

# ========================= Cover & Contact (full-bleed) =========================

def _add_gradient_cover(pdf: SlimPDF, company: str, title: str, subtitle: str,
                        brand_rgb: Tuple[int,int,int], client_logo_bytes: Optional[bytes]):
    pdf.add_fullbleed_page()

    top_rgb, bottom_rgb, (deep, mid, light) = _soft_pair_from_brand(brand_rgb)
    _draw_vertical_gradient(pdf, top_rgb, bottom_rgb, steps=220)
    _draw_v_chevrons(pdf, deep, mid, light)

    if client_logo_bytes:
        img_type = _sniff_img_type(client_logo_bytes)
        target_w = 70.0
        x = (pdf.w - target_w)/2.0
        y = 58.0
        _embed_image(pdf, client_logo_bytes, x=x, y=y, w=target_w, img_type=img_type)

    pdf.set_xy(15, 122)
    pdf.set_text_color(0,0,0)
    pdf.set_font("Arial", "B", 26)
    pdf.cell(0, 12, _latin_safe(title or "Project Proposal"), ln=True, align="C")

    if subtitle and subtitle.strip():
        pdf.set_font("Arial", "", 12)
        pdf.ln(2)
        pdf.cell(0, 8, _latin_safe(subtitle.strip()), ln=True, align="C")

    pdf.ln(4)
    pdf.set_text_color(90,90,90)
    pdf.set_font("Arial", "", 11)
    pdf.cell(0, 7, _latin_safe(f"Prepared for: {company}"), ln=True, align="C")
    pdf.set_text_color(0,0,0)

def _add_contact_page(pdf: SlimPDF, company: str, brand_rgb: Tuple[int,int,int],
                      profile: dict, title: str = "Contact Us"):
    pdf.add_fullbleed_page()
    top_rgb, bottom_rgb, _ = _soft_pair_from_brand(brand_rgb)
    _draw_vertical_gradient(pdf, top_rgb, bottom_rgb, steps=220)

    pdf.set_xy(18, 40)
    pdf.set_text_color(20,20,20)
    pdf.set_font("Arial", "B", 34)
    pdf.multi_cell(0, 18, _latin_safe(title.upper()))

    pdf.set_text_color(0,0,0)
    right_x = pdf.w * 0.55
    y = 120

    def row(label: str, value: str):
        nonlocal y
        if not value: return
        pdf.set_xy(right_x, y); pdf.set_font("Arial", "", 12)
        pdf.cell(0, 7, _latin_safe(label), ln=1); y += 7
        pdf.set_xy(right_x, y); pdf.set_font("Arial", "B", 12)
        pdf.set_text_color(30,30,30); pdf.cell(0, 8, _latin_safe(value))
        pdf.set_text_color(0,0,0); y += 14

    phone   = (profile.get("phone") or profile.get("contact_phone") or "").strip()
    email   = (profile.get("email") or profile.get("contact_email") or "").strip()
    website = (profile.get("website") or "").strip()
    row("Phone", phone); row("Email", email); row("Website", website)

    pdf.set_font("Arial", "", 11)
    pdf.set_xy(18, pdf.h - 28)
    pdf.cell(0, 8, _latin_safe(company))

# ========================= Section blocks & items =========================

def _section_title(pdf: SlimPDF, text: str):
    pdf.set_font("Arial", "B", 15)
    pdf.cell(0, 10, _latin_safe(text), ln=True)
    pdf.ln(1)

def _chip(pdf: SlimPDF, label: str, brand_rgb: Tuple[int,int,int]):
    # softened brand background + auto-contrast text so it's never too loud or too faint
    bg = _mix(brand_rgb, (255,255,255), 0.25)
    fg = _on_color(bg)

    pdf.set_fill_color(*bg)
    pdf.set_text_color(*fg)
    pdf.set_font("Arial", "B", 10)
    y = pdf.get_y()
    pdf.set_xy(15, y)
    pdf.cell(w=38, h=6, txt=_latin_safe(label), ln=1, align="C", fill=True)
    pdf.set_text_color(0,0,0)
    pdf.ln(0.5)

def _divider(pdf: SlimPDF):
    pdf.set_draw_color(230,230,230)
    pdf.set_line_width(0.2)
    x1, x2 = 15, pdf.w - 15
    pdf.line(x1, pdf.get_y()+2, x2, pdf.get_y()+2)
    pdf.ln(5)

def _render_item(pdf: "SlimPDF", idx: int, requirement: str, response: str, brand_rgb: Tuple[int,int,int]):
    # Clean the question & strip numbering like "13. " or "J. "
    question = _clean(_strip_leading_enumeration(requirement))

    pre_page = pdf.page_no()

    # Question (bold, no "Requirement N", no bullet, no label)
    pdf.set_font("Arial", "B", 11)
    pdf.multi_cell(0, 7.2, question)

    # Answer (plain, no "Our Response" label)
    resp = _clean(response)
    if resp and resp.strip().lower() == question.strip().lower():
        resp = "(No response provided)"

    pdf.ln(0.8)
    pdf.set_font("Arial", "", 11)
    pdf.multi_cell(0, 7.2, resp if resp else "(No response provided)")

    # Divider only if we didn’t page-break during rendering
    post_page = pdf.page_no()
    if pre_page == post_page:
        _divider(pdf)
    else:
        pdf.ln(2)

def _as_bytes(obj):
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj)
    if isinstance(obj, str):
        return obj.encode("latin-1", "replace")
    return bytes(obj)

# ========================= PDF builder =========================

def build_summary_pdf(profile, original_storage_path, questions, answers_map,
                      brand_hex: Optional[str],
                      client_logo_bytes: Optional[bytes],
                      add_cover: bool,
                      title_text: str,
                      subtitle_text: str) -> bytes:

    answers = {int(k): v for k, v in (answers_map or {}).items()}
    brand_rgb = _hex_to_rgb255(brand_hex)
    company = _company_name(profile)

    pdf = SlimPDF(company_name=company, client_logo=client_logo_bytes)
    pdf.alias_nb_pages()

    # Cover
    if add_cover:
        _add_gradient_cover(pdf, company, title_text, subtitle_text, brand_rgb, client_logo_bytes)

    setattr(pdf, "_skip_header_once", False)
    setattr(pdf, "_skip_footer_once", False)
    # Company Overview
    pdf.add_page()
    _section_title(pdf, "Company Overview")
    pdf.set_font("Arial", "", 11)
    overview = _clean(_company_overview(profile))
    pdf.multi_cell(0, 7.2, overview)
    pdf.ln(2)

    # Proposal Responses
    _section_title(pdf, "Proposal Responses")
    for idx, q in enumerate(questions, start=1):
        requirement = (q.get("question") or "")
        response = answers.get(q["id"], "")
        _render_item(pdf, idx, requirement, response, brand_rgb)

    # End Contact page (only if profile has useful info)
    has_contact_info = any(
        (profile.get("phone"), profile.get("contact_phone"),
         profile.get("email"), profile.get("contact_email"),
         profile.get("website"))
    )
    if has_contact_info:
        _add_contact_page(pdf, company, brand_rgb, profile, title="Contact Us")

    raw = pdf.output(dest="S")
    return _as_bytes(raw)

# ========================= Endpoints =========================

@router.post("/finalize/upload")
async def finalize_document(payload: FinalizeRequest, user: User = Depends(get_current_user)):
    try:
        user_id = user.id
        doc = ensure_user_owns_document(document_id=payload.document_id, user_id=user_id)

        qres = (supabase_client.table("questions")
                .select("id, question")
                .eq("document_id", payload.document_id)
                .order("id", desc=False)
                .execute())
        questions = qres.data or []
        if not questions:
            raise HTTPException(status_code=404, detail="Questions not found.")

        profile_res = (supabase_client.table("user_profiles")
                       .select("*")
                       .eq("user_id", user_id)
                       .limit(1)
                       .execute())
        profile_rows = profile_res.data or []
        if not profile_rows:
            raise HTTPException(status_code=404, detail="User profile not found.")
        profile = profile_rows[0]

        client_logo_bytes = _logo_bytes_from_base64(payload.client_logo_base64)

        original_path = doc.get("file_url", "")
        final_bytes = build_summary_pdf(
            profile=profile,
            original_storage_path=original_path,
            questions=questions,
            answers_map=payload.edited_answers,
            brand_hex=payload.brand_hex,
            client_logo_bytes=client_logo_bytes,
            add_cover=bool(payload.add_cover),
            title_text=payload.title_text,
            subtitle_text=payload.subtitle_text,
        )

        filename = f"final_{uuid.uuid4()}.pdf"
        path = f"{user_id}/{filename}"
        stored = storage_upload(FINAL_BUCKET, path, final_bytes, "application/pdf")

        supabase_client.table("final_documents").insert({
            "user_id": user_id,
            "document_id": payload.document_id,
            "final_pdf_url": stored
        }).execute()

        return {"status": "success", "final_document_url": stored}
    except HTTPException:
        raise
    except Exception as e:
        print("Finalize Error:", str(e))
        raise HTTPException(status_code=500, detail="Failed to finalize document.")

@router.post("/finalize/signed-url")
def get_signed_url(payload: SignedUrlRequest, user: User = Depends(get_current_user)):
    storage_ref = payload.storage_path
    if not storage_ref and payload.final_document_id:
        row = (supabase_client.table("final_documents")
               .select("user_id, final_pdf_url")
               .eq("id", payload.final_document_id)
               .single()
               .execute()).data
        if not row:
            raise HTTPException(status_code=404, detail="Final document not found")
        if row["user_id"] != user.id:
            raise HTTPException(status_code=403, detail="Not allowed")
        storage_ref = row["final_pdf_url"]

    if not storage_ref or "/" not in storage_ref:
        raise HTTPException(status_code=400, detail="Invalid storage path")

    bucket, path = storage_ref.split("/", 1)
    if not path.startswith(f"{user.id}/"):
        raise HTTPException(status_code=403, detail="Ownership mismatch")

    url = create_signed_url(bucket, path, payload.expires_in or 900)
    return {"url": url, "expires_in": payload.expires_in or 900}

@router.get("/finalize/download/{final_document_id}")
def download_final(final_document_id: str, user: User = Depends(get_current_user)):
    row = (supabase_client.table("final_documents")
           .select("user_id, final_pdf_url")
           .eq("id", final_document_id)
           .single()
           .execute()).data
    if not row:
        raise HTTPException(status_code=404, detail="Final document not found")
    if row["user_id"] != user.id:
        raise HTTPException(status_code=403, detail="Not allowed")

    storage_ref = row["final_pdf_url"]
    bucket, path = storage_ref.split("/", 1)
    if not path.startswith(f"{user.id}/"):
        raise HTTPException(status_code=403, detail="Ownership mismatch")

    pdf_bytes = storage_download(bucket, path)
    filename = urllib.parse.quote(path.split("/")[-1])
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )
