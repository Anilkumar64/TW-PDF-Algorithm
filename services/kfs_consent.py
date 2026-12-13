"""Add the three localized consent captions to the calibrated first-page gap."""
import pymupdf as fitz
from services.errors import DocumentError

LABELS = {
    "assamese": ("আই পি ঠিকনা", "অ’টিপি সন্মতিৰ তাৰিখ আৰু সময়", "ম’বাইল নম্বৰ"),
    "bengali": ("আইপি ঠিকানা", "ওটিপি সম্মতির তারিখ ও সময়", "মোবাইল নম্বর"),
    "gujarati": ("આઈપી સરનામું", "ઓટીપી સંમતિની તારીખ અને સમય", "મોબાઇલ નંબર"),
    "hindi": ("आईपी पता", "ओटीपी सहमति की तारीख और समय", "मोबाइल नंबर"),
    "kannada": ("ಐಪಿ ವಿಳಾಸ", "ಒಟಿಪಿ ಸಮ್ಮತಿಯ ದಿನಾಂಕ ಮತ್ತು ಸಮಯ", "ಮೊಬೈಲ್ ಸಂಖ್ಯೆ"),
    "malayalam": ("ഐപി വിലാസം", "ഒടിപി സമ്മത തീയതിയും സമയവും", "മൊബൈൽ നമ്പർ"),
    "marathi": ("आयपी पत्ता", "ओटीपी संमतीची तारीख आणि वेळ", "मोबाइल क्रमांक"),
    "odia": ("ଆଇପି ଠିକଣା", "ଓଟିପି ସମ୍ମତିର ତାରିଖ ଓ ସମୟ", "ମୋବାଇଲ ନମ୍ବର"),
    "tamil": ("ஐபி முகவரி", "ஓடிபி ஒப்புதல் தேதி மற்றும் நேரம்", "கைபேசி எண்"),
    "telugu": ("ఐపీ చిరునామా", "ఓటీపీ సమ్మతి తేదీ మరియు సమయం", "మొబైల్ నంబర్"),
}


def add_consent_captions(source, language, layout, font_dir):
    """Make room for localized consent captions without shifting the Part 1 table."""
    box = fitz.Rect(layout["bounds"])
    split = layout["heading_top"]
    bottom = layout["table_end"]
    shift = bottom - box.y0
    with fitz.open(stream=source, filetype="pdf") as doc:
        page = doc[0]
        width, height = page.rect.width, page.rect.height
        # Retain Part 1 at its original coordinates. Move the General Details
        # table up intact and fit the logo in the remaining header space.
        page.clip_to_rect(fitz.Rect(0, bottom, width, height))
        for clip, target in (
            (fitz.Rect(0, 0, width, split), fitz.Rect(0, 0, width, split - shift)),
            (fitz.Rect(0, split, width, bottom), fitz.Rect(0, split-shift, width, bottom-shift)),
        ):
            with fitz.open(stream=source, filetype="pdf") as part:
                part[0].clip_to_rect(clip)
                page.show_pdf_page(target, part, 0, clip=clip)

        # Clipping may retain a whole text object if one glyph crosses the cut.
        # Clear the reserved rows before drawing their grid and captions.
        page.add_redact_annot(box, fill=(1, 1, 1))
        page.apply_redactions(images=0, graphics=0)
        number_end, label_end = layout["number_end"], layout["label_end"]
        row_height = box.height / 3
        page.draw_rect(box, width=.5)
        for x in (number_end, label_end):
            page.draw_line((x, box.y0), (x, box.y1), width=.5)
        for i, label in enumerate(LABELS[language]):
            y = box.y0 + i * row_height
            if i:
                page.draw_line((box.x0, y), (box.x1, y), width=.5)
            number = str(5+i)
            num_width = fitz.get_text_length(number, fontname="helv", fontsize=8)
            page.insert_text(((box.x0 + number_end - num_width)/2, y+8.85),
                             number, fontname="helv", fontsize=8)
            font_file = layout["font"] + ".ttf"
            css = (f"@font-face {{font-family:caption;src:url({font_file});font-weight:normal}}"
                   "* {margin:0;padding:0;font-family:caption;font-size:9pt;font-weight:normal;line-height:1}")
            rect = fitz.Rect(number_end+2, y+.5, label_end-2, y+row_height-.5)
            spare, _ = page.insert_htmlbox(rect, label, css=css, scale_low=.83,
                                           archive=fitz.Archive(str(font_dir)))
            if spare < 0:
                raise DocumentError("MAPPING_INVALID", "KFS consent caption exceeds its cell.", 409)
            ref = page.get_contents()[-1]
            actual = ("\ufeff" + label).encode("utf-16-be").hex()
            doc.update_stream(ref, f"/Span <</ActualText <{actual}>>> BDC\n".encode()
                              + doc.xref_stream(ref) + b"\nEMC")
        return doc.tobytes(garbage=4, deflate=True, no_new_id=True)
